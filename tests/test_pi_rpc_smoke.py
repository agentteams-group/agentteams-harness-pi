"""W7 smoke item 1 (design section 9.1.3): RPC protocol self-test against the
real `pi` binary.

Short-lived `pi --mode rpc` process + in-process mock OpenAI-completions SSE
gateway (no external gateway dependency, so this runs in-image). Sequence:
get_state -> prompt "Reply ok" -> agent_settled -> get_last_assistant_text ->
close stdin for ordered shutdown (assert exit code).

Unlike tests/fake_pi.py, this exercises the real binary, so it doubles as
verification of scripts/pi_rpc_client.py against the real protocol.

Empirical protocol facts encoded here (2026-12-03, pi 1.7.0 host probes):
- RPC mode emits no session header record at startup
  (CA:docs/json.md:29); the first record on stdout is the response to the
  first command.
- `prompt` response data carries `disposition` ("started" / "handled").
- `agent_settled` record = {"type": "agent_settled", "aborted": bool}
  (CA:src/core/agent-session.ts:217).
- Closing stdin triggers ordered shutdown with exit code 0
  (CA:src/modes/rpc/rpc-mode.ts:817-820).
- New `--session-id` prints a stderr warning that the session was created;
  stdout stays strict JSONL.
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
sys.path.insert(0, os.path.dirname(__file__))

from pi_rpc_client import PiRpcProcess  # noqa: E402
from pi_smoke_support import (  # noqa: E402
    GATEWAY_KEY,
    MODEL_ID,
    PROVIDER_NAME,
    MockSseGateway,
    build_argv,
    env_for,
    find_pi_binary,
    write_models_json,
)

PI_BIN = find_pi_binary()


class TestPiRpcFullTurn(unittest.TestCase):
    """One real pi process driving one full prompt round-trip."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.skipReason = "real pi binary required (set PI_SMOKE_PI_BIN or put pi on PATH)"
        if PI_BIN is None:
            raise unittest.SkipTest(cls.skipReason)

    def test_full_turn_and_ordered_shutdown(self) -> None:
        agent_dir = tempfile.mkdtemp(prefix="pi-smoke-agent-")
        workspace = tempfile.mkdtemp(prefix="pi-smoke-ws-")
        gateway = MockSseGateway(reply_text="Reply ok")
        gateway.start()
        try:
            write_models_json(agent_dir, gateway.base_url)
            proc = PiRpcProcess(build_argv(PI_BIN, "smoke-rpc-full"), workspace,
                               environment=env_for(agent_dir), label="smoke-full")
            try:
                state = proc.get_state(timeout=90.0)
                model = state.get("model") or {}
                self.assertEqual(model.get("id"), MODEL_ID)
                self.assertEqual(model.get("provider"), PROVIDER_NAME)
                self.assertEqual(state.get("sessionId"), "smoke-rpc-full")
                session_file = str(state.get("sessionFile") or "")
                self.assertTrue(session_file.startswith(os.path.join(agent_dir, "sessions")),
                                f"sessionFile not under agent dir: {session_file!r}")

                generation = proc.settled_generation
                data = proc.prompt("Reply ok", timeout=60.0)
                self.assertEqual(data.get("disposition"), "started")

                record = proc.wait_settled(timeout=120.0, after_generation=generation)
                self.assertIsNotNone(record, "agent_settled did not arrive")
                self.assertEqual(record.get("type"), "agent_settled")
                self.assertFalse(record.get("aborted"))

                self.assertEqual(proc.get_last_assistant_text(timeout=30.0), "Reply ok")

                self.assertEqual(len(gateway.requests), 1)
                self.assertEqual(gateway.requests[0]["path"], "/v1/chat/completions")
                # $ENV apiKey interpolation from models.json reached the wire.
                self.assertEqual(gateway.requests[0]["authorization"],
                                 f"Bearer {GATEWAY_KEY}")
            finally:
                rc = proc.close(timeout=60.0)
                self.assertEqual(rc, 0,
                                 f"ordered shutdown rc={rc}; stderr: {proc.stderr_tail(40)!r}")
        finally:
            gateway.stop()


if __name__ == "__main__":
    unittest.main()
