"""W7 smoke item 2 (design section 9.1.3): session recovery self-test.

Pre-write a known session file into the default session dir
(`<agent_dir>/sessions/--<encoded-cwd>--/`, encoding rule =
CA:src/core/session-manager.ts:595), then start a fresh pi process with
`--session-id <id>` and assert the session is resumed (not re-created):
get_state reports the pre-seeded file, and get_entries shows the marker
entry. No LLM round-trip involved, so no mock gateway is needed.

Empirical facts (2026-12-03, pi 1.7.0): resume lookup is by exact session
id via SessionManager.findById (CA:src/main.ts:479,285-292) reading session
headers, so the pre-seeded file name is not significant; the header
`id` field is what must match `--session-id`. When no session matches,
pi prints the "creating a new session with that id" warning to stderr
(CA:src/main.ts:483-488).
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
SESSION_ID = "recovery-smoke"
MARKER_TEXT = "recovery marker"


def preseed_session(agent_dir: str, cwd: str) -> str:
    """Write a known two-line session file and return its path."""
    session_dir = session_dir_for(agent_dir, cwd)
    os.makedirs(session_dir, exist_ok=True)
    path = os.path.join(session_dir, f"2026-12-01T00-00-00-000Z_{SESSION_ID}.jsonl")
    header = {"type": "session", "version": 3, "id": SESSION_ID,
              "timestamp": "2026-12-01T00:00:00.000Z", "cwd": cwd}
    entry = {"type": "message", "id": "aaaa0001", "parentId": None,
             "timestamp": "2026-12-01T00:00:01.000Z",
             "message": {"role": "user", "content": [{"type": "text", "text": MARKER_TEXT}],
                         "timestamp": 1760000001000}}
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(header) + "\n")
        handle.write(json.dumps(entry) + "\n")
    return path


class TestPiSessionRecovery(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        if PI_BIN is None:
            raise unittest.SkipTest("real pi binary required (set PI_SMOKE_PI_BIN or put pi on PATH)")

    def test_resume_by_session_id(self) -> None:
        agent_dir = tempfile.mkdtemp(prefix="pi-smoke-agent2-")
        workspace = tempfile.mkdtemp(prefix="pi-smoke-ws2-")
        write_models_json(agent_dir, "http://127.0.0.1:9/v1")
        seeded_path = preseed_session(agent_dir, workspace)
        proc = PiRpcProcess(build_argv(PI_BIN, SESSION_ID), workspace,
                           environment=env_for(agent_dir), label="smoke-recovery")
        try:
            state = proc.get_state(timeout=90.0)
            self.assertEqual(state.get("sessionId"), SESSION_ID)
            session_file = str(state.get("sessionFile") or "")
            self.assertEqual(os.path.realpath(session_file), os.path.realpath(seeded_path),
                             "pi did not resume the pre-seeded session file")
            stderr = proc.stderr_tail(20)
            self.assertNotIn("creating a new session", stderr,
                             "pi re-created the session instead of resuming it")

            data = proc.command("get_entries", timeout=30.0)
            entries = data.get("entries") or []
            marker_entries = [
                e for e in entries
                if isinstance(e, dict) and e.get("type") == "message"
                and any(isinstance(block, dict) and block.get("text") == MARKER_TEXT
                        for block in (e.get("message", {}).get("content") or []))
            ]
            self.assertEqual(len(marker_entries), 1,
                             f"marker entry missing from resumed entries: {entries!r}")
        finally:
            rc = proc.close(timeout=60.0)
            self.assertEqual(rc, 0, f"ordered shutdown rc={rc}; stderr: {proc.stderr_tail(40)!r}")


if __name__ == "__main__":
    unittest.main()
