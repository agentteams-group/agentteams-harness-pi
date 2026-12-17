"""Unit tests for scripts/pi_rpc_client.py against a fake Pi RPC process.

Coverage (design section 9.1.1 mock-JSONL suite): frame parsing, id
correlation, event routing + agent_settled generations, disposition
semantics, close/shutdown semantics, stderr ring buffer, protocol-error
resilience, and the half-line mirror truncation helper.
"""

from __future__ import annotations

import sys
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from pi_rpc_client import (  # noqa: E402
    PiRpcError,
    PiRpcProcess,
    complete_jsonl_prefix,
    sanitize_session_id,
)

FAKE_PI = Path(__file__).resolve().parent / "fake_pi.py"


def start_fake() -> PiRpcProcess:
    import os

    env = dict(os.environ)
    env.pop("FAKE_PI_DISPOSITION", None)
    proc = PiRpcProcess([sys.executable, str(FAKE_PI)], cwd="/tmp", environment=env, label="fake-pi")
    deadline = time.time() + 10
    while proc.header is None and time.time() < deadline:
        time.sleep(0.05)
    if proc.header is None:
        proc.close(timeout=5)
        raise AssertionError("fake pi did not emit a session header within 10s")
    return proc


class PiRpcProcessTests(unittest.TestCase):
    def setUp(self) -> None:
        self.proc: PiRpcProcess | None = None

    def tearDown(self) -> None:
        if self.proc is not None:
            try:
                self.proc.close(timeout=5)
            except Exception:
                pass
            self.proc = None

    def test_session_header_recorded(self) -> None:
        self.proc = start_fake()
        header = self.proc.header
        self.assertEqual(header["version"], 3)
        self.assertEqual(header["id"], "fake-session-1")
        self.assertIn("cwd", header)

    def test_get_state_response_correlated(self) -> None:
        self.proc = start_fake()
        state = self.proc.get_state(timeout=10)
        self.assertEqual(state["sessionId"], "fake-session-1")
        self.assertIs(state["isStreaming"], False)
        self.assertEqual(state["pendingMessageCount"], 0)
        # a second correlated call still resolves its own id
        text = self.proc.get_last_assistant_text(timeout=10)
        self.assertEqual(text, "")

    def test_prompt_started_settles_and_advances_generation(self) -> None:
        self.proc = start_fake()
        generation_before = self.proc.settled_generation
        data = self.proc.prompt("do the thing", timeout=10)
        self.assertEqual(data.get("disposition"), "started")
        settled = self.proc.wait_settled(timeout=10, after_generation=generation_before)
        self.assertIsNotNone(settled)
        self.assertIs(settled.get("aborted"), False)
        self.assertEqual(self.proc.settled_generation, generation_before + 1)
        self.assertEqual(self.proc.get_last_assistant_text(timeout=10), "hello final")

    def test_prompt_handled_does_not_settle(self) -> None:
        self.proc = start_fake()
        self.proc.command("fake_set_disposition", timeout=10, value="handled")
        generation_before = self.proc.settled_generation
        data = self.proc.prompt("hello", timeout=10)
        self.assertEqual(data.get("disposition"), "handled")
        # no run started -> no agent_settled arrives (02 section 1.4#15)
        settled = self.proc.wait_settled(timeout=0.5, after_generation=generation_before)
        self.assertIsNone(settled)
        self.assertEqual(self.proc.settled_generation, generation_before)

    def test_wait_settled_timeout_returns_none(self) -> None:
        self.proc = start_fake()
        self.assertIsNone(self.proc.wait_settled(timeout=0.3))

    def test_abort_settles_aborted(self) -> None:
        self.proc = start_fake()
        generation_before = self.proc.settled_generation
        self.proc.command("abort", timeout=10)
        settled = self.proc.wait_settled(timeout=10, after_generation=generation_before)
        self.assertIsNotNone(settled)
        self.assertIs(settled.get("aborted"), True)

    def test_is_idle_state_predicate(self) -> None:
        idle = {"isStreaming": False, "isCompacting": False, "pendingMessageCount": 0}
        self.assertIs(PiRpcProcess.is_idle_state(idle), True)
        busy = dict(idle, isStreaming=True)
        self.assertIs(PiRpcProcess.is_idle_state(busy), False)
        queued = dict(idle, pendingMessageCount=1)
        self.assertIs(PiRpcProcess.is_idle_state(queued), False)

    def test_stderr_ring_buffer(self) -> None:
        self.proc = start_fake()
        self.proc.command("fake_log_stderr", timeout=10, value="diagnostic-line-77")
        deadline = time.time() + 5
        while "diagnostic-line-77" not in self.proc.stderr_tail() and time.time() < deadline:
            time.sleep(0.05)
        self.assertIn("diagnostic-line-77", self.proc.stderr_tail())

    def test_malformed_stdin_records_protocol_error_and_stays_alive(self) -> None:
        self.proc = start_fake()
        stdin = self.proc._proc.stdin  # test-only direct pipe access
        assert stdin is not None
        stdin.write("this is not json\n")
        stdin.flush()
        deadline = time.time() + 5
        while not any(e["kind"] == "idless-response" for e in self.proc.protocol_errors) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(any(e["kind"] == "idless-response" for e in self.proc.protocol_errors))
        # the process must still answer commands afterwards
        state = self.proc.get_state(timeout=10)
        self.assertEqual(state["sessionId"], "fake-session-1")

    def test_extension_ui_request_is_logged_not_answered(self) -> None:
        self.proc = start_fake()
        self.proc.command("fake_emit_extension_ui", timeout=10)
        deadline = time.time() + 5
        while not any(e["kind"] == "extension-ui-request-unanswered" for e in self.proc.protocol_errors) and time.time() < deadline:
            time.sleep(0.05)
        self.assertTrue(any(e["kind"] == "extension-ui-request-unanswered" for e in self.proc.protocol_errors))
        self.assertFalse(self.proc.is_dead())

    def test_unresponsive_command_raises_timeout(self) -> None:
        self.proc = start_fake()
        request_id = self.proc.send({"type": "fake_ignore"})
        with self.assertRaises(PiRpcError) as ctx:
            self.proc.response_for(request_id, timeout=0.5)
        self.assertEqual(ctx.exception.phase, "timeout")

    def test_close_is_clean_ordered_exit(self) -> None:
        self.proc = start_fake()
        self.assertEqual(self.proc.close(timeout=10), 0)
        self.assertTrue(self.proc.is_dead())

    def test_close_escalates_to_sigterm_when_frozen(self) -> None:
        self.proc = start_fake()
        self.proc.command("fake_freeze", timeout=10)
        returncode = self.proc.close(timeout=2)
        # Python reports signal-killed children with a negative returncode.
        self.assertEqual(returncode, -15)

    def test_transport_eof_fails_pending_commands(self) -> None:
        self.proc = start_fake()
        request_id = self.proc.send({"type": "fake_ignore"})
        self.proc._proc.kill()  # force stdout EOF with a pending command
        with self.assertRaises(PiRpcError) as ctx:
            self.proc.response_for(request_id, timeout=5)
        self.assertEqual(ctx.exception.phase, "command-failed")


class PureHelperTests(unittest.TestCase):
    def test_sanitize_session_id_maps_room_to_session(self) -> None:
        # leading "!" -> "-" -> stripped; ":" -> "-"; "." is allowed
        self.assertEqual(sanitize_session_id("!room:example.com"), "room-example.com")
        self.assertEqual(sanitize_session_id("Room_42.x-y"), "Room_42.x-y")

    def test_sanitize_session_id_caps_length(self) -> None:
        long_room = "r" * 200
        self.assertEqual(len(sanitize_session_id(long_room)), 64)

    def test_sanitize_session_id_all_special_chars(self) -> None:
        self.assertEqual(sanitize_session_id("!!!"), "room")

    def test_complete_jsonl_prefix_keeps_full_lines(self) -> None:
        data = b'{"a":1}\n{"b":2}\n'
        self.assertEqual(complete_jsonl_prefix(data), data)

    def test_complete_jsonl_prefix_truncates_half_line(self) -> None:
        data = b'{"a":1}\n{"b":2}\n{"c": truncated'
        self.assertEqual(complete_jsonl_prefix(data), b'{"a":1}\n{"b":2}\n')

    def test_complete_jsonl_prefix_drops_trailing_garbage_line(self) -> None:
        data = b'{"a":1}\nnot-json-at-all\n{"b":2}\n'
        self.assertEqual(complete_jsonl_prefix(data), b'{"a":1}\n')

    def test_complete_jsonl_prefix_empty(self) -> None:
        self.assertEqual(complete_jsonl_prefix(b""), b"")
        self.assertEqual(complete_jsonl_prefix(b"{garbage"), b"")

    def test_complete_jsonl_prefix_invalid_utf8_line(self) -> None:
        data = b'{"a":1}\n\xff\xfe-bad-bytes\n'
        self.assertEqual(complete_jsonl_prefix(data), b'{"a":1}\n')


if __name__ == "__main__":
    unittest.main()