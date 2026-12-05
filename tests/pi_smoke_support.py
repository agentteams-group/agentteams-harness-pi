"""Shared helpers for W7 real-pi smoke tests (design section 9.1.3).

The smoke suites exercise the real `pi` binary against an in-process mock
OpenAI-completions SSE gateway. `make test` does not run them (no pi
guarantee on the host); `make smoke` / tests/live-gate.sh do (in-image,
where /usr/local/bin/pi is guaranteed).
"""

from __future__ import annotations

import http.server
import json
import os
import re
import shutil
import threading
from typing import Any

GATEWAY_KEY = "w7-smoke-key-001"
PROVIDER_NAME = "agentteams-gateway"
MODEL_ID = "probe-model"


def find_pi_binary() -> str | None:
    """Locate the real pi binary: $PI_SMOKE_PI_BIN override, else PATH."""
    override = os.environ.get("PI_SMOKE_PI_BIN")
    if override:
        return override if os.path.exists(override) else None
    return shutil.which("pi")


def encode_cwd_dirname(cwd: str) -> str:
    """Default session-dir name for `cwd` (pi session-manager.ts:595):
    strip one leading separator, then map [/\\:] to "-"."""
    stripped = re.sub(r"^[/\\]", "", cwd)
    encoded = stripped.replace("/", "-").replace("\\", "-").replace(":", "-")
    return "--" + encoded + "--"


def session_dir_for(agent_dir: str, cwd: str) -> str:
    return os.path.join(agent_dir, "sessions", encode_cwd_dirname(cwd))


def write_models_json(agent_dir: str, base_url: str) -> str:
    """Write models.json with $ENV apiKey interpolation (design 4.1)."""
    models = {
        "providers": {
            PROVIDER_NAME: {
                "api": "openai-completions",
                "baseUrl": base_url,
                "apiKey": "$AGENTTEAMS_WORKER_GATEWAY_KEY",
                "models": [{
                    "id": MODEL_ID,
                    "name": "Probe",
                    "input": ["text"],
                    "reasoning": False,
                    "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
                }],
            }
        }
    }
    path = os.path.join(agent_dir, "models.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(models, handle)
    return path


def env_for(agent_dir: str) -> dict[str, str]:
    env = dict(os.environ)
    env.update({
        "PI_CODING_AGENT_DIR": agent_dir,
        "PI_OFFLINE": "1",
        "AGENTTEAMS_WORKER_GATEWAY_KEY": GATEWAY_KEY,
    })
    return env


def build_argv(pi_bin: str, session_id: str) -> list[str]:
    return [
        pi_bin, "--mode", "rpc",
        "--session-id", session_id,
        "--provider", PROVIDER_NAME,
        "--model", MODEL_ID,
        "--no-approve",
    ]


class MockSseGateway:
    """In-process mock of the AgentTeams gateway SSE surface.

    The openai-completions wire of pi always speaks streaming SSE
(design section 9.2 empirical record), so the mock emits the standard
chunk sequence for `POST /v1/chat/completions` regardless of
`stream` in the request body. Records every request path and its
Authorization header for assertions.
    """

    def __init__(self, reply_text: str = "Reply ok") -> None:
        self.reply_text = reply_text
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._server: http.server.ThreadingHTTPServer | None = None
        self._port = 0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0) or 0)
                body_raw = self.rfile.read(length) if length else b""
                try:
                    body = json.loads(body_raw) if body_raw else {}
                except json.JSONDecodeError:
                    body = {}
                with outer._lock:
                    outer.requests.append({
                        "path": self.path,
                        "authorization": self.headers.get("Authorization"),
                        "stream": body.get("stream"),
                    })
                chunks = [
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                     "model": MODEL_ID,
                     "choices": [{"index": 0, "delta": {"role": "assistant"},
                                  "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                     "model": MODEL_ID,
                     "choices": [{"index": 0, "delta": {"content": outer.reply_text},
                                  "finish_reason": None}]},
                    {"id": "c1", "object": "chat.completion.chunk", "created": 1,
                     "model": MODEL_ID,
                     "choices": [{"index": 0, "delta": {},
                                  "finish_reason": "stop"}]},
                ]
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                for chunk in chunks:
                    self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.wfile.flush()

            def log_message(self, *args: Any) -> None:
                pass

        self._server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self._port}/v1"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
