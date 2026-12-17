"""Per-turn native-source publication tests (2026-12-07 Pi Leader fix).

The bridge cannot inject Matrix event identity through the long-lived Pi
process environment (the per-room RPC process and the TeamHarness MCP server
it mounts are spawned once), so it publishes the current turn to
$WORKSPACE/.agentteams/pi-native-source.json immediately before prompting.
These tests pin the writer and the execute_turn ordering with the fake Pi RPC
process from the existing unit suite (no real Pi binary or homeserver).
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_matrix_bridge as bridge_mod  # noqa: E402

FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"
SOURCE_RELATIVE_PATH = Path(".agentteams") / "pi-native-source.json"


class WriteNativeSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pi-native-source-write-")
        self.workspace = Path(self.tmp) / "workspace"
        self.workspace.mkdir()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_valid_identity_is_written_atomically(self) -> None:
        target = bridge_mod.write_native_source(
            self.workspace, "!personal:hs.example", "$human-event-1", "@admin:hs.example")
        self.assertIsNotNone(target)
        self.assertEqual(target, self.workspace / SOURCE_RELATIVE_PATH)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {
            "room_id": "!personal:hs.example",
            "event_id": "$human-event-1",
            "sender": "@admin:hs.example",
        })
        # The atomic-replace temp file never survives a successful write.
        self.assertEqual(list(target.parent.glob("*.tmp")), [])

    def test_partial_or_malformed_identity_is_rejected(self) -> None:
        cases = [
            ("not-a-room", "$event", "@admin:hs.example"),
            ("!room:hs.example", "not-an-event", "@admin:hs.example"),
            ("!room:hs.example", "$event", "admin"),
            ("", "$event", "@admin:hs.example"),
        ]
        for room, event, sender in cases:
            with self.subTest(room=room, event=event, sender=sender):
                self.assertIsNone(bridge_mod.write_native_source(
                    self.workspace, room, event, sender))
        self.assertFalse((self.workspace / SOURCE_RELATIVE_PATH).exists())

    def test_each_write_replaces_the_previous_turn(self) -> None:
        bridge_mod.write_native_source(self.workspace, "!room:hs.example", "$first", "@a:hs.example")
        bridge_mod.write_native_source(self.workspace, "!room:hs.example", "$second", "@b:hs.example")
        data = json.loads((self.workspace / SOURCE_RELATIVE_PATH).read_text(encoding="utf-8"))
        self.assertEqual((data["event_id"], data["sender"]), ("$second", "@b:hs.example"))


class ExecuteTurnNativeSourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="pi-native-source-turn-")
        self.bin = Path(self.tmp) / "bin"
        self.bin.mkdir()
        shutil.copy(FAKE_PI, self.bin / "pi")
        (self.bin / "pi").chmod(0o755)
        self.old_path = os.environ.get("PATH", "")
        os.environ["PATH"] = str(self.bin) + os.pathsep + self.old_path
        self.old_disposition = os.environ.get("FAKE_PI_DISPOSITION")
        self.workspace = Path(self.tmp) / "workspace"
        self.workspace.mkdir()
        self.pool = bridge_mod.PiProcessPool(self.workspace, model_id="fake-model")

    def tearDown(self) -> None:
        self.pool.close_all()
        os.environ["PATH"] = self.old_path
        if self.old_disposition is None:
            os.environ.pop("FAKE_PI_DISPOSITION", None)
        else:
            os.environ["FAKE_PI_DISPOSITION"] = self.old_disposition
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _event(self, event_id: str, sender: str = "@admin:hs.example") -> dict[str, object]:
        return {
            "room_id": "!personal:hs.example",
            "event_id": event_id,
            "sender": sender,
            "body": "create the fib squad task",
            "kind": "text",
        }

    def _run_turn(self, event: dict[str, object]) -> str:
        return bridge_mod.execute_turn(
            self.pool, None, event, "personal", self.workspace, 1024)

    def test_source_is_published_before_the_prompt(self) -> None:
        entry = self.pool.acquire("!personal:hs.example", "personal")
        observed: dict[str, object] = {}
        original_prompt = entry.proc.prompt

        def prompt(message: str, timeout: float = 60):
            path = self.workspace / SOURCE_RELATIVE_PATH
            observed["source"] = json.loads(path.read_text(encoding="utf-8"))
            observed["message"] = message
            return original_prompt(message, timeout=timeout)

        entry.proc.prompt = prompt
        answer = self._run_turn(self._event("$human-event-1"))
        self.assertEqual(answer, "hello final")
        self.assertEqual(observed["message"], "create the fib squad task")
        self.assertEqual(observed["source"], {
            "room_id": "!personal:hs.example",
            "event_id": "$human-event-1",
            "sender": "@admin:hs.example",
        })

    def test_reused_process_turn_replaces_the_source(self) -> None:
        self._run_turn(self._event("$first"))
        first = json.loads((self.workspace / SOURCE_RELATIVE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(first["event_id"], "$first")
        self._run_turn(self._event("$second", sender="@second-human:hs.example"))
        second = json.loads((self.workspace / SOURCE_RELATIVE_PATH).read_text(encoding="utf-8"))
        self.assertEqual(second["event_id"], "$second")
        self.assertEqual(second["sender"], "@second-human:hs.example")

    def test_handled_disposition_retracts_source_and_receipt_marker(self) -> None:
        os.environ["FAKE_PI_DISPOSITION"] = "handled"
        answer = self._run_turn(self._event("$never-entered"))
        self.assertIn("已收到", answer)
        self.assertFalse((self.workspace / SOURCE_RELATIVE_PATH).exists())
        pending = self.workspace / ".agentteams" / "pi-receipt-pending"
        self.assertEqual(list(pending.glob("*.json")) if pending.exists() else [], [])


if __name__ == "__main__":
    unittest.main()
