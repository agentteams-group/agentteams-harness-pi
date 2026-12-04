#!/usr/bin/env python3
"""Pi RPC protocol primitives for the AgentTeams Pi worker bridge.

Design: 03-harness-pi design (2026-12-01) section 5.3.
Protocol facts: 02-PiRPC protocol and Worker-mode deep research (2026-12-01) section 1.

Frame contract (02 section 1.2):
- Strict JSONL: one complete JSON object per record, LF-terminated.
- stdout carries only protocol records; diagnostics go to stderr and are
  never parsed as protocol data (02 section 1.6#26).
- The client must keep reading stdout continuously: Pi honors stdout
  backpressure, so a client that stops reading stalls the process
  (02 section 1.2#10).
- A malformed stdin JSON record produces a response with `command:"parse"`
  and no request id; the process keeps running (02 section 1.4#16).
- Responses correlate to commands by the client-supplied `id`, never by
  order (02 section 1.4#14).
- Closing the process stdin requests ordered shutdown: Pi disposes the
  runtime, waits for pending work, then exits (02 section 1.6#24).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable

__all__ = [
    "PiRpcError",
    "PiRpcProcess",
    "complete_jsonl_prefix",
    "sanitize_session_id",
]

_SESSION_ID_INVALID = re.compile(r"[^A-Za-z0-9._-]")


class PiRpcError(RuntimeError):
    """Protocol or transport failure on one Pi RPC process."""

    def __init__(self, phase: str, message: str) -> None:
        super().__init__(f"{phase}: {message}")
        self.phase = phase


def sanitize_session_id(room_id: str, limit: int = 64) -> str:
    """Map a Matrix room id to a Pi `--session-id` value (design section 5.1).

    Non-`[A-Za-z0-9._-]` characters become `-`; leading/trailing dashes
    and dots are stripped; the result is capped at `limit` characters
    ("room" when nothing remains). The room id is deterministic, so the
    same room always maps to the same session file (one session file per
    room).
    """
    cleaned = _SESSION_ID_INVALID.sub("-", room_id).strip("-.")
    if not cleaned:
        cleaned = "room"
    return cleaned[:limit]


def complete_jsonl_prefix(data: bytes) -> bytes:
    """Longest prefix of `data` ending on a complete JSONL line boundary.

    Half-line tolerance (design section 5.3): if a process was killed while
    appending a session entry, the last line may be a truncated JSON
    object. Every retained line must parse as a JSON value; the first
    unparseable line (and everything after it) is dropped. Returns the
    sanitized bytes (original input is never modified).
    """
    kept: list[bytes] = []
    for index, line in enumerate(data.split(b"\n")):
        is_final_segment = index == len(data.split(b"\n")) - 1
        if is_final_segment and line == b"":
            break  # trailing newline artifact
        try:
            json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            break
        kept.append(line)
    if not kept:
        return b""
    return b"\n".join(kept) + b"\n"


class _PendingCommand:
    """Slot for one in-flight command response, correlated by id."""

    __slots__ = ("done", "response", "error")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.response: dict[str, Any] | None = None
        self.error: str | None = None


class PiRpcProcess:
    """One long-lived `pi --mode rpc` subprocess with correlated command I/O.

    stdout is drained continuously by a reader thread (backpressure rule,
    02 section 1.2#10). Commands get a client-assigned `req-<n>` id; the
    response carrying that id resolves the caller. Session events are
    broadcast to subscribers; `agent_settled` additionally advances a
    monotonic generation counter consumed by `wait_settled()`.
    """

    def __init__(
        self,
        argv: list[str],
        cwd: str | Path,
        environment: dict[str, str] | None = None,
        label: str = "",
    ) -> None:
        self._argv = list(argv)
        self._label = label or str(argv[0] or "pi")
        self._proc = subprocess.Popen(
            self._argv,
            cwd=str(cwd),
            env=environment,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        self._lock = threading.RLock()
        self._pending: dict[str, _PendingCommand] = {}
        self._subscribers: list[Callable[[dict[str, Any]], None]] = []
        self._next_request = 0
        self._settled_generation = 0
        self._settled_record: dict[str, Any] | None = None
        self._settled_signal = threading.Event()
        self._header: dict[str, Any] | None = None
        self._protocol_errors: deque[dict[str, Any]] = deque(maxlen=64)
        self._stderr_tail: deque[str] = deque(maxlen=200)
        self._closed = False
        self._stdout_eof = False
        self._reader = threading.Thread(
            target=self._reader_loop, daemon=True, name=f"pi-rpc-stdout-{self._label}")
        self._stderr_drain = threading.Thread(
            target=self._stderr_loop, daemon=True, name=f"pi-rpc-stderr-{self._label}")
        self._reader.start()
        self._stderr_drain.start()

    # ------------------------------------------------------------------ #
    # Properties
    # ------------------------------------------------------------------ #

    @property
    def pid(self) -> int | None:
        return self._proc.pid

    @property
    def header(self) -> dict[str, Any] | None:
        """First `session` header record (version/id/timestamp/cwd)."""
        with self._lock:
            return dict(self._header) if isinstance(self._header, dict) else None

    @property
    def settled_generation(self) -> int:
        """Number of `agent_settled` records observed so far."""
        with self._lock:
            return self._settled_generation

    @property
    def protocol_errors(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(record) for record in self._protocol_errors]

    # ------------------------------------------------------------------ #
    # Transport
    # ------------------------------------------------------------------ #

    def _reader_loop(self) -> None:
        assert self._proc.stdout is not None
        try:
            for line in self._proc.stdout:
                line = line.rstrip("\n")
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    self._record_protocol_error(
                        "stdout-frame", f"unparseable stdout frame: {line[:512]}")
                    continue
                if isinstance(record, dict):
                    self._dispatch(record)
        finally:
            self._mark_transport_dead("stdout-EOF")

    def _stderr_loop(self) -> None:
        assert self._proc.stderr is not None
        for line in self._proc.stderr:
            line = line.rstrip("\n")
            if not line:
                continue
            with self._lock:
                self._stderr_tail.append(line)

    def _dispatch(self, record: dict[str, Any]) -> None:
        record_type = str(record.get("type") or "")
        if record_type == "response":
            self._deliver_response(record)
            return
        if record_type == "session":
            with self._lock:
                if self._header is None:
                    self._header = record
            return
        if record_type == "extension_ui_request":
            # v1 policy (design section 5.3): never answer extension UI
            # requests. teamharness-pi extensions are designed not to emit
            # them (all interaction goes through the Matrix room).
            self._record_protocol_error(
                "extension-ui-request-unanswered",
                f"method={record.get('method')} id={record.get('id')} payload={json.dumps(record, ensure_ascii=False)[:512]}",
            )
            return
        # Session event (agent_start / message_update / agent_settled / ...).
        if record_type == "agent_settled":
            with self._lock:
                self._settled_generation += 1
                self._settled_record = record
            self._settled_signal.set()
        for callback in list(self._subscribers):
            try:
                callback(record)
            except Exception as error:  # subscriber failures must not stall the reader
                print(f"[pi-rpc] event subscriber failed: {error}", file=sys.stderr, flush=True)

    def _deliver_response(self, record: dict[str, Any]) -> None:
        request_id = record.get("id")
        if not isinstance(request_id, str) or not request_id:
            # `command:"parse"` failure responses carry no request id
            # (02 section 1.4#16). The process stays alive.
            self._record_protocol_error(
                "idless-response",
                f"command={record.get('command')} error={record.get('error')} success={record.get('success')}",
            )
            return
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            self._record_protocol_error("unknown-id", f"response for untracked id={request_id}")
            return
        if record.get("success") is False:
            pending.error = str(record.get("error") or "unknown command error")
        else:
            data = record.get("data")
            pending.response = data if isinstance(data, dict) else {"data": data}
        pending.done.set()

    def _record_protocol_error(self, kind: str, detail: str) -> None:
        with self._lock:
            self._protocol_errors.append({"kind": kind, "detail": detail[:1024], "at": int(time.time())})
        print(f"[pi-rpc] protocol error kind={kind} detail={detail[:512]}", file=sys.stderr, flush=True)

    def _mark_transport_dead(self, reason: str) -> None:
        with self._lock:
            if self._stdout_eof:
                return
            self._stdout_eof = True
            pending = list(self._pending.items())
            self._pending.clear()
        error = f"Pi RPC transport closed ({reason}); in-flight commands cannot complete"
        for _request_id, item in pending:
            if item.error is None:
                item.error = error
            item.done.set()

    # ------------------------------------------------------------------ #
    # Command API
    # ------------------------------------------------------------------ #

    def subscribe(self, callback: Callable[[dict[str, Any]], None]) -> None:
        """Register a session-event subscriber (called from the reader thread)."""
        with self._lock:
            self._subscribers.append(callback)

    def send(self, record: dict[str, Any]) -> str:
        """Write one command record to stdin with an assigned `req-<n>` id."""
        if self._closed or self._proc.poll() is not None:
            raise PiRpcError("transport", f"process is not running (label={self._label})")
        with self._lock:
            self._next_request += 1
            request_id = f"req-{self._next_request}"
            command = {**record, "id": request_id}
            self._pending[request_id] = _PendingCommand()
        payload = json.dumps(command, ensure_ascii=True) + "\n"
        try:
            assert self._proc.stdin is not None
            self._proc.stdin.write(payload)
            self._proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as error:
            with self._lock:
                pending = self._pending.pop(request_id, None)
            if pending is not None and pending.error is None:
                pending.error = f"stdin write failed: {error}"
                pending.done.set()
            raise PiRpcError("transport", f"stdin write failed for {request_id}: {error}") from error
        return request_id

    def response_for(self, request_id: str, timeout: float | None = None) -> dict[str, Any]:
        """Wait for the response carrying `request_id` and return its data object."""
        with self._lock:
            pending = self._pending.get(request_id)
        if pending is None:
            raise PiRpcError("correlation", f"no pending command with id={request_id}")
        if not pending.done.wait(timeout):
            with self._lock:
                self._pending.pop(request_id, None)
            raise PiRpcError("timeout", f"command {request_id} had no response within {timeout}s")
        if pending.error is not None:
            raise PiRpcError("command-failed", pending.error)
        return pending.response or {}

    def command(self, name: str, timeout: float | None = None, **fields: Any) -> Any:
        """Send one named command and return its response data object."""
        request_id = self.send({"type": name, **fields})
        return self.response_for(request_id, timeout)

    def prompt(self, message: str, images: list[str] | None = None,
               timeout: float | None = None) -> dict[str, Any]:
        """Issue a `prompt` command; returns its preflight response data.

        The response carries `disposition` (02 section 1.4#15):
        `"started"` = the run is underway, wait for `agent_settled`;
        `"handled"` = no run started, no settlement is coming.
        """
        fields: dict[str, Any] = {"message": message}
        if images:
            fields["images"] = list(images)
        data = self.command("prompt", timeout=timeout, **fields)
        return data if isinstance(data, dict) else {"data": data}

    def get_state(self, timeout: float = 10.0) -> dict[str, Any]:
        """`get_state` command (02 section 5.5): synchronous snapshot, no LLM."""
        data = self.command("get_state", timeout=timeout)
        return data if isinstance(data, dict) else {}

    def get_last_assistant_text(self, timeout: float = 10.0) -> str:
        """`get_last_assistant_text` command (02 section 1.3#31)."""
        data = self.command("get_last_assistant_text", timeout=timeout)
        if isinstance(data, dict):
            text = data.get("text")
            if isinstance(text, str):
                return text
        return ""

    @staticmethod
    def is_idle_state(state: dict[str, Any]) -> bool:
        """Idle predicate (design section 5.1): not streaming, not compacting,
        and nothing queued."""
        return (
            state.get("isStreaming") is False
            and state.get("isCompacting") is False
            and int(state.get("pendingMessageCount") or 0) == 0
        )

    def wait_settled(self, timeout: float | None = None,
                     after_generation: int | None = None) -> dict[str, Any] | None:
        """Wait for the next `agent_settled` after `after_generation`.

        Returns the settled record (`{"aborted": bool}`) or `None` on
        timeout. Callers capture `settled_generation` before issuing the
        prompt that starts the run so they wait for that run's settlement
        (02 section 1.5#19: `agent_settled`, not `agent_end`).
        """
        if after_generation is None:
            after_generation = self.settled_generation
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            with self._lock:
                if self._settled_generation > after_generation:
                    record = self._settled_record
                    return dict(record) if isinstance(record, dict) else {"aborted": False}
            remaining = None if deadline is None else deadline - time.monotonic()
            if deadline is not None and remaining <= 0:
                return None
            if self._settled_signal.wait(timeout=remaining):
                self._settled_signal.clear()

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #

    def is_dead(self) -> bool:
        """Process exited or stdout reached EOF."""
        return self._proc.poll() is not None or self._stdout_eof

    def wait(self, timeout: float | None = None) -> int | None:
        """Wait for process exit; returns returncode or `None` on timeout."""
        try:
            return self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None

    def stderr_tail(self, lines: int = 40) -> str:
        with self._lock:
            tail = list(self._stderr_tail)[-lines:]
        return "\n".join(tail)

    def close(self, timeout: float = 30.0) -> int | None:
        """Ordered shutdown (02 section 1.6#24): close stdin, wait for the
        process to finish, then escalate SIGTERM -> SIGKILL."""
        with self._lock:
            if self._closed:
                return self._proc.poll()
            self._closed = True
        try:
            if self._proc.stdin is not None:
                self._proc.stdin.close()
        except OSError:
            pass
        try:
            self._proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self._proc.kill()
                self._proc.wait()
        # Release the pipe file objects once the child is gone.
        for pipe in (self._proc.stdout, self._proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
        return self._proc.poll()
