#!/usr/bin/env python3
"""Fake Pi RPC process for harness-pi unit tests (tests only, not shipped).

Speaks the protocol surface that scripts/pi_rpc_client.py exercises:
session header on startup, correlated responses, the prompt/abort event
sequence (02-PiRPC section 1.5 order), and stdin EOF = clean exit 0
(02 section 1.6#24). Commands with the `fake_` prefix steer test behavior.
"""

import json
import os
import sys
import time

FAKE_SESSION_ID = "fake-session-1"


def emit(record: dict) -> None:
    sys.stdout.write(json.dumps(record) + "\n")
    sys.stdout.flush()


def main() -> int:
    emit({
        "type": "session",
        "version": 3,
        "id": FAKE_SESSION_ID,
        "timestamp": "2026-12-03T00:00:00.000Z",
        "cwd": os.getcwd(),
    })
    state = {
        "model": "fake-model",
        "thinkingLevel": "none",
        "isStreaming": False,
        "isCompacting": False,
        "steeringMode": "default",
        "followUpMode": "default",
        "sessionFile": "/tmp/fake-session.jsonl",
        "sessionId": FAKE_SESSION_ID,
        "sessionName": "fake",
        "autoCompactionEnabled": True,
        "messageCount": 0,
        "pendingMessageCount": 0,
    }
    disposition = os.environ.get("FAKE_PI_DISPOSITION", "started")
    last_text = ""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            cmd = json.loads(line)
        except json.JSONDecodeError:
            # malformed stdin = parse failure response WITHOUT request id
            # (02 section 1.4#16); the process keeps running.
            emit({"type": "response", "command": "parse", "success": False, "error": "invalid json"})
            continue
        cid = cmd.get("id")
        name = str(cmd.get("type") or "")
        if name == "get_state":
            out = {"id": cid, "type": "response", "command": "get_state", "success": True, "data": dict(state)}
        elif name == "prompt":
            disposition = os.environ.get("FAKE_PI_DISPOSITION", disposition)
            emit({"id": cid, "type": "response", "command": "prompt", "success": True, "data": {"disposition": disposition}})
            if disposition == "started":
                last_text = "hello final"
                state["messageCount"] += 1
                emit({"type": "agent_start"})
                emit({"type": "turn_start"})
                emit({"type": "message_start", "role": "assistant"})
                emit({"type": "message_update", "assistantMessageEvent": {"type": "text_delta", "textDelta": "hello"}})
                emit({"type": "message_end", "role": "assistant"})
                emit({"type": "turn_end"})
                emit({"type": "agent_end", "messages": [], "willRetry": False})
                emit({"type": "agent_settled", "aborted": False})
            continue
        elif name == "get_last_assistant_text":
            out = {"id": cid, "type": "response", "command": "get_last_assistant_text", "success": True, "data": {"text": last_text}}
        elif name == "abort":
            emit({"id": cid, "type": "response", "command": "abort", "success": True, "data": {}})
            emit({"type": "agent_settled", "aborted": True})
            continue
        elif name == "steer":
            out = {"id": cid, "type": "response", "command": "steer", "success": True, "data": {}}
        elif name == "fake_set_disposition":
            disposition = str(cmd.get("value") or "started")
            out = {"id": cid, "type": "response", "command": "fake_set_disposition", "success": True, "data": {}}
        elif name == "fake_set_state_field":
            state[str(cmd.get("field"))] = cmd.get("value")
            out = {"id": cid, "type": "response", "command": "fake_set_state_field", "success": True, "data": {}}
        elif name == "fake_log_stderr":
            sys.stderr.write(str(cmd.get("value") or "fake-stderr-line") + "\n")
            sys.stderr.flush()
            out = {"id": cid, "type": "response", "command": "fake_log_stderr", "success": True, "data": {}}
        elif name == "fake_emit_extension_ui":
            emit({"id": cid, "type": "response", "command": "fake_emit_extension_ui", "success": True, "data": {}})
            emit({"type": "extension_ui_request", "method": "input", "id": "ext-1"})
            continue
        elif name == "fake_freeze":
            emit({"id": cid, "type": "response", "command": "fake_freeze", "success": True, "data": {}})
            while True:
                time.sleep(1)  # stop reading stdin so close() must escalate to SIGTERM
            continue
        elif name == "fake_exit_now":
            sys.exit(0)
        elif name == "fake_ignore":
            continue  # consume without responding -> client-side timeout
        else:
            out = {"id": cid, "type": "response", "command": name, "success": False, "error": "unknown command " + name}
        emit(out)
    # stdin EOF = clean shutdown request handled (02 section 1.6#24).
    return 0


if __name__ == "__main__":
    sys.exit(main())