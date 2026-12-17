"""Process pool tests (design section 5.1) using the fake Pi on PATH.

PiProcessPool.acquire() spawns `pi` from PATH, so these tests copy
tests/fake_pi.py to <tmp>/bin/pi and prepend that directory to PATH. No
real Pi binary or homeserver is involved.
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_matrix_bridge as bridge_mod  # noqa: E402

FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"


class PiProcessPoolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pi-pool-test-")
        self.bin = Path(self.tmp) / "bin"
        self.bin.mkdir()
        self.pi_bin = self.bin / "pi"
        shutil.copy(FAKE_PI, self.pi_bin)
        self.pi_bin.chmod(0o755)
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(self.bin) + os.pathsep + self.old_path
        self.workspace = Path(self.tmp) / "workspace"
        self.workspace.mkdir()
        self.pool = bridge_mod.PiProcessPool(self.workspace, model_id="fake-model", max_processes=2)

    def tearDown(self) -> None:
        self.pool.close_all()
        os.environ["PATH"] = self.old_path
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_acquire_reuses_room_process(self) -> None:
        first = self.pool.acquire("!roomA:x.com", "team")
        second = self.pool.acquire("!roomA:x.com", "team")
        self.assertIs(first, second)
        self.assertEqual(len(self.pool.rooms), 1)

    def test_acquire_spawns_one_process_per_room(self) -> None:
        a = self.pool.acquire("!roomA:x.com", "team")
        b = self.pool.acquire("!roomB:x.com", "team")
        self.assertEqual(len(self.pool.rooms), 2)
        # same room shape, different session ids (room id -> session id is injective here)
        self.assertNotEqual(a.session_id, b.session_id)

    def test_full_turn_through_pool(self) -> None:
        entry = self.pool.acquire("!roomA:x.com", "team")
        generation = entry.proc.settled_generation
        data = entry.proc.prompt("do the task", timeout=10)
        self.assertEqual(data.get("disposition"), "started")
        settled = entry.proc.wait_settled(timeout=10, after_generation=generation)
        self.assertIsNotNone(settled)
        self.assertIs(settled.get("aborted"), False)
        self.assertEqual(entry.proc.get_last_assistant_text(timeout=10), "hello final")

    def test_pool_max_reaps_lru_idle_room(self) -> None:
        # cap = 2: two settled (idle) rooms + a third acquire must reap the
        # least-recently-active idle room (design section 5.1 LRU rule).
        a = self.pool.acquire("!roomA:x.com", "team")
        b = self.pool.acquire("!roomB:x.com", "team")
        for entry in (a, b):
            entry.proc.prompt("t", timeout=10)
            entry.proc.wait_settled(timeout=10)
        time.sleep(0.1)
        b.last_activity = time.time()  # make B clearly the most recent
        c = self.pool.acquire("!roomC:x.com", "team")
        self.assertEqual(len(self.pool.rooms), 2)
        self.assertNotIn("!roomA:x.com", self.pool.rooms)
        self.assertIn("!roomC:x.com", self.pool.rooms)
        self.assertIsNotNone(c.proc.pid)

    def test_crashed_process_respawns_on_next_acquire(self) -> None:
        first = self.pool.acquire("!roomA:x.com", "team")
        first.proc._proc.kill()  # test-only direct child kill
        deadline = time.time() + 10
        while not first.proc.is_dead() and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(first.proc.is_dead())
        second = self.pool.acquire("!roomA:x.com", "team")
        self.assertIsNot(first, second)
        self.assertFalse(second.proc.is_dead())
        # the respawned process answers get_state (session file resume point)
        state = second.proc.get_state(timeout=10)
        self.assertEqual(state["sessionId"], "fake-session-1")

    def test_reap_idle_collects_dead_processes(self) -> None:
        entry = self.pool.acquire("!roomA:x.com", "team")
        entry.proc._proc.kill()
        deadline = time.time() + 10
        while not entry.proc.is_dead() and time.time() < deadline:
            time.sleep(0.05)
        reaped = self.pool.reap_idle(0.0)
        self.assertIn("!roomA:x.com", reaped)
        self.assertEqual(len(self.pool.rooms), 0)


if __name__ == "__main__":
    unittest.main()