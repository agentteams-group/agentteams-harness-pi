"""W7 smoke item 3: G4 half-line session-entry tolerance (design section 9.2 G4).

G4 asked whether pi tolerates a truncated final line in a session file at
first launch. Empirical record (2026-12-03, pi 1.7.0 host probe): the
process starts normally, `get_state` responds, `get_entries` returns the
complete valid entry and silently drops the truncated line, and ordered
shutdown exits 0. This test pins that behavior so a future pi release
changing it fails loudly instead of corrupting mirrored sessions.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.dirname(__file__))

from pi_rpc_client import PiRpcProcess  # noqa: E402
from pi_smoke_support import (  # noqa: E402
    build_argv,
    env_for,
    find_pi_binary,
    session_dir_for,
    write_models_json,
)

PI_BIN = find_pi_binary()
SESSION_ID = "g4-half-line"
MARKER_TEXT = "first entry survives"


def preseed_with_half_line(agent_dir: str, cwd: str) -> str:
    session_dir = session_dir_for(agent_dir, cwd)
    os.makedirs(session_dir, exist_ok=True)
    path = os.path.join(session_dir, f"2026-12-01T00-00-00-000Z_{SESSION_ID}.jsonl")
    header = {"type": "session", "version": 3, "id": SESSION_ID,
              "timestamp": "2026-12-01T00:00:00.000Z", "cwd": cwd}
    entry = {"type": "message", "id": "aaaa0001", "parentId": None,
             "timestamp": "2026-12-01T00:00:01.000Z",
             "message": {"role": "user", "content": [{"type": "text", "text": MARKER_TEXT}],
                         "timestamp": 1760000001000}}
    half_line = json.dumps(entry)[:40]  # guaranteed invalid JSON fragment
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(header) + "\n")
        handle.write(json.dumps(entry) + "\n")
        handle.write(half_line)  # no trailing newline: a torn write
    return path


class TestPiHalfLineTolerance(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        if PI_BIN is None:
            raise unittest.SkipTest("real pi binary required (set PI_SMOKE_PI_BIN or put pi on PATH)")

    def test_half_line_tolerated_on_first_launch(self) -> None:
        agent_dir = tempfile.mkdtemp(prefix="pi-smoke-agent3-")
        workspace = tempfile.mkdtemp(prefix="pi-smoke-ws3-")
        write_models_json(agent_dir, "http://127.0.0.1:9/v1")
        preseed_with_half_line(agent_dir, workspace)
        proc = PiRpcProcess(build_argv(PI_BIN, SESSION_ID), workspace,
                           environment=env_for(agent_dir), label="smoke-g4")
        try:
            state = proc.get_state(timeout=90.0)  # process must be responsive
            self.assertEqual(state.get("sessionId"), SESSION_ID)
            data = proc.command("get_entries", timeout=30.0)
            entries = data.get("entries") or []
            message_entries = [e for e in entries
                               if isinstance(e, dict) and e.get("type") == "message"]
            # pi resumes from the pre-seeded entry; the torn fragment
            # must not resurrect as a second message entry.
            self.assertEqual(len(message_entries), 1,
                            f"expected exactly 1 message entry, got: {entries!r}")
            blocks = (message_entries[0].get("message", {}).get("content") or [])
            texts = [b.get("text") for b in blocks if isinstance(b, dict)]
            self.assertIn(MARKER_TEXT, texts, f"valid entry content lost: {entries!r}")
        finally:
            rc = proc.close(timeout=60.0)
            self.assertEqual(rc, 0, f"ordered shutdown rc={rc}; stderr: {proc.stderr_tail(40)!r}")


if __name__ == "__main__":
    unittest.main()
