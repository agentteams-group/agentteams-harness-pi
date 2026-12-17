#!/usr/bin/env python3
"""Matrix channel + Pi RPC process pool for an AgentTeams-managed Pi worker.

Design: 03-harness-pi design (2026-12-01) sections 4 and 5 (W4 bridge RPC
driver layer). The Matrix loop follows the harness-deepseek matrix_bridge.py
legacy path structurally (room cursor / event dedup / receipts skeleton,
design section 5.4: copy structure, do not share code). The per-room Pi
process pool and turn lifecycle are new (design sections 5.1-5.3).

Per-room process model (design section 5.1):
    Matrix room id -> sanitized --session-id -> one long-lived
    `pi --mode rpc --session-id <id> --name <label>
     --provider agentteams-gateway --model <id> --no-approve` process,
    cwd = $WORKER_HOME/workspace. Constant --no-approve per design D8
    (2026-12-01 measured: RPC mode has no per-call tool approval; the flag
    is the project-local resource trust switch).

Turn lifecycle (design section 5.2):
    targeted Matrix task message -> ensure room process -> `prompt` command
    -> preflight response data.disposition -> wait `agent_settled` (not
    `agent_end`, 02 section 1.5#19) -> `get_last_assistant_text` -> reply to
    the room -> receipts report -> advance the Matrix cursor.

Side loop (daemon thread): session mirror uplink (per settled turn, 60s
timer, and before reaping, design section 5.3) + idle process reaping
(IDLE_REAP_MINUTES) + pool max enforcement (LRU among idle).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pi_agent_config
from bridge_state import BridgeState
from matrix_channel import (
    MatrixClient,
    matrix_events,
    visible_matrix_user_ids,
)
from pi_rpc_client import PiRpcError, PiRpcProcess, complete_jsonl_prefix, sanitize_session_id
from runtime_env import desired_model

STOP = threading.Event()
# design section 8.1: one global gate serializing package operations against
# Pi process spawns. A package op (pi install/remove/update, or the
# settings.json declaration write of enable/disable) rewrites
# $PI_CODING_AGENT_DIR/settings.json while a concurrent spawn would read it
# at process start (extension discovery), so the op runs with all room
# processes already closed and the lock held; acquire() takes the lock for
# the spawn only (lock order pool._lock -> PACKAGE_OP_LOCK; an op never
# holds PACKAGE_OP_LOCK while calling pool.close_all, so no cycle).
PACKAGE_OP_LOCK = threading.Lock()

try:
    from runtime_observability import event as trace_event
except ImportError:
    def trace_event(*args: Any, **kwargs: Any) -> None:  # Standalone test runs.
        pass

# design section 5.1 tunables (env overridable)
PI_MAX_ROOM_PROCESSES = max(1, int(os.getenv("AGENTTEAMS_PI_MAX_ROOM_PROCESSES", "16")))
PI_IDLE_REAP_MINUTES = max(1, int(os.getenv("AGENTTEAMS_PI_IDLE_REAP_MINUTES", "30")))
PI_TURN_TIMEOUT_SECONDS = max(60, int(os.getenv("AGENTTEAMS_PI_TURN_TIMEOUT_SECONDS", "1800")))
PI_MIRROR_INTERVAL_SECONDS = max(5, int(os.getenv("AGENTTEAMS_PI_MIRROR_INTERVAL_SECONDS", "60")))
PI_PROMPT_ACK_TIMEOUT_SECONDS = 60
PI_HEALTH_PORT = int(os.getenv("AGENTTEAMS_CONSOLE_PORT", "8088"))
# design section 8 (W8 management surface): the worker-side package
# endpoints (GET /v1/packages,
# POST /v1/packages/{install,remove,update,enable,disable})
# reuse the health server port. Write ops authenticate against the
# controller-issued worker gateway key already present in the worker env
# (no new credential plumbing); a missing key disables the write surface
# (503) while /healthz stays open.
PI_MANAGEMENT_AUTH_ENV = "AGENTTEAMS_WORKER_GATEWAY_KEY"
PI_MANAGEMENT_MANIFEST_DEFAULT = "/opt/agentteams/pi-baked-in.json"
PI_PACKAGE_OP_TIMEOUT_SECONDS = max(60, int(os.getenv("AGENTTEAMS_PI_PACKAGE_OP_TIMEOUT_SECONDS", "600")))


def required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is required")
    return value


def runtime_section(path: Path, section: str) -> dict[str, str]:
    """Read scalar values from one top-level controller-generated YAML section."""
    values: dict[str, str] = {}
    active = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        # Controller-generated runtime.yaml writes section lines with a colon
        # (sigs.k8s.io/yaml marshal of the Go struct fields); same shape the
        # TeamHarness pi adapter parses (extension.js `raw === "team:"`).
        if raw == section + ":":
            active = True
            continue
        if active and raw and not raw.startswith(" "):
            break
        if not active or not raw.startswith("  ") or raw.startswith("    "):
            continue
        key, separator, value = raw.strip().partition(":")
        if separator:
            values[key] = value.strip().strip("'\u0022")
    return values


def runtime_desired_pi_limits(path: Path) -> dict[str, int]:
    """Read the desired.pi runtime limits from the controller-projected YAML.

    The controller writes these under the top-level desired section
    (desired.pi.{maxRoomProcesses,idleReapMinutes,turnTimeoutSeconds,
    mirrorIntervalSeconds}); the bridge applies them over the environment
    defaults at start, so a written runtime-config value is really consumed.
    Hand-rolled section read in the style of runtime_section() (no PyYAML
    dependency in the bridge).
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    values: dict[str, int] = {}
    in_desired = False
    in_pi = False
    for raw in lines:
        if raw == "desired:":
            in_desired = True
            in_pi = False
            continue
        if in_desired and raw and not raw.startswith(" "):
            break
        if not in_desired:
            continue
        if raw == "  pi:":
            in_pi = True
            continue
        if not in_pi:
            continue
        if raw and not raw.startswith("    "):
            in_pi = False
            continue
        key, separator, value = raw.strip().partition(":")
        if not separator:
            continue
        try:
            values[key] = int(value.strip().strip("'\""))
        except ValueError:
            continue
    return values


def runtime_matrix_context(runtime_path: Path, worker_name: str, matrix_domain: str) -> tuple[str, dict[str, str]]:
    member = runtime_section(runtime_path, "member")
    team = runtime_section(runtime_path, "team")
    own_user_id = member.get("matrixUserId") or f"@{worker_name}:{matrix_domain}"
    room_types: dict[str, str] = {}
    if member.get("personalRoomId"):
        room_types[member["personalRoomId"]] = "personal"
    if team.get("teamRoomId"):
        room_types[team["teamRoomId"]] = "team"
    return own_user_id, room_types


def runtime_agent_user_ids(runtime_path: Path) -> set[str]:
    """Read agent Matrix IDs from the controller-generated team.members list."""
    agent_roles = {"team_leader", "team-leader", "teamleader", "leader", "worker", "remote", "remote-member"}
    members: list[dict[str, str]] = []
    current: dict[str, str] | None = None
    in_team = False
    members_indent: int | None = None
    item_indent: int | None = None

    for raw in runtime_path.read_text(encoding="utf-8").splitlines():
        stripped = raw.strip()
        indent = len(raw) - len(raw.lstrip(" "))
        if raw == "team:":
            in_team = True
            continue
        if in_team and stripped and indent == 0:
            break
        if not in_team:
            continue
        if members_indent is None:
            if stripped == "members:":
                members_indent = indent
            continue

        if stripped.startswith("- ") and indent >= members_indent:
            if current is not None:
                members.append(current)
            current = {}
            item_indent = indent
            field = stripped[2:]
        elif current is not None and item_indent is not None and indent > item_indent:
            field = stripped
        else:
            if current is not None:
                members.append(current)
            break

        key, separator, value = field.partition(":")
        if separator:
            current[key.strip()] = value.strip().strip("'\u0022")
    else:
        if current is not None:
            members.append(current)

    return {
        member["matrixUserId"]
        for member in members
        if member.get("role", "").strip().lower().replace("_", "-") in agent_roles
        and member.get("matrixUserId")
    }


def source_agent_reply_user_id(event: dict[str, object], agent_user_ids: set[str], own_user_id: str) -> str:
    sender = str(event.get("sender") or "").strip()
    if sender != own_user_id and sender in agent_user_ids and event.get("auto_source_mention") is not True:
        return sender
    return ""


def reply_mention_user_ids(
    event: dict[str, object],
    text: str,
    agent_user_ids: set[str],
    own_user_id: str,
) -> list[str]:
    """Target the source Agent, plus any known Agent visibly named in the reply."""
    allowed = agent_user_ids - {own_user_id}
    mentioned = set(visible_matrix_user_ids(text, allowed))
    source_agent = source_agent_reply_user_id(event, agent_user_ids, own_user_id)
    if source_agent:
        mentioned.add(source_agent)
    return sorted(mentioned)


def safe_filename(value: str) -> str:
    leaf = value.replace("\\", "/").rsplit("/", 1)[-1].strip()
    leaf = re.sub(r"[\x00-\x1f<>:\"|?*]", "_", leaf)
    if leaf in ("", ".", ".."):
        leaf = "attachment.bin"
    return leaf[:180]


def workspace_subdirectory(workspace: Path, name: str, *, create: bool = False) -> tuple[Path, Path]:
    workspace_root = workspace.resolve()
    directory_path = workspace_root / name
    if create:
        directory_path.mkdir(parents=True, exist_ok=True)
    directory = directory_path.resolve()
    if not directory.is_relative_to(workspace_root):
        raise RuntimeError(f"Workspace {name} escapes the workspace through a symbolic link")
    return workspace_root, directory


def materialize_attachment(
    event: dict[str, str],
    client: MatrixClient,
    workspace: Path,
    max_bytes: int,
) -> tuple[str, Path]:
    """Save a Matrix attachment into workspace inbox/ and return a text note."""
    data, downloaded_type = client.download_media(event["mxc_url"], max_bytes)
    room_key = hashlib.sha256(event["room_id"].encode("utf-8")).hexdigest()[:16]
    event_key = hashlib.sha256(event["event_id"].encode("utf-8")).hexdigest()[:16]
    workspace_root, inbox = workspace_subdirectory(workspace, "inbox", create=True)
    destination = inbox / room_key / event_key / safe_filename(event.get("filename") or event["body"])
    destination.parent.mkdir(parents=True, exist_ok=True)
    resolved = destination.resolve()
    if not resolved.is_relative_to(inbox) or not resolved.is_relative_to(workspace_root):
        raise RuntimeError("Matrix attachment path escapes the workspace inbox")
    resolved.write_bytes(data)
    relative = resolved.relative_to(workspace_root).as_posix()
    mimetype = event.get("mimetype") or downloaded_type
    label = "图片" if event["kind"] == "image" else "文件"
    note = (
        f"Matrix 用户 {event['sender']} 发来一个{label}。"
        f"它已保存到 Workspace 相对路径 `{relative}`（类型 {mimetype}）。"
        "请读取这个文件并完成用户请求；需要回传的文件请写入 Workspace 的 `outbox/` 目录。"
    )
    return note, resolved


def mc(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["mc", *args], check=check, text=True, capture_output=True)


def push_runtime_state(worker_name: str, state_path: Path) -> None:
    prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
    mc("cp", str(state_path), f"{prefix}/agents/{worker_name}/runtime/{state_path.name}")


def refresh_runtime_config(worker_name: str, runtime_path: Path) -> bool:
    """Pull the controller-projected runtime.yaml; True when changed (DSH shape)."""
    prefix = required_env("AGENTTEAMS_STORAGE_PREFIX").rstrip("/")
    remote = f"{prefix}/agents/{worker_name}/runtime/{runtime_path.name}"
    temporary = runtime_path.with_suffix(runtime_path.suffix + ".remote")
    temporary.unlink(missing_ok=True)
    mc("cp", remote, str(temporary))
    if not temporary.exists() or temporary.stat().st_size == 0:
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"controller runtime config is empty: {remote}")
    if runtime_path.exists() and temporary.read_bytes() == runtime_path.read_bytes():
        temporary.unlink()
        return False
    temporary.replace(runtime_path)
    return True


class RoomProcess:
    """One live Pi process for one Matrix room (design section 5.1)."""

    def __init__(self, room_id: str, session_id: str, proc: PiRpcProcess) -> None:
        self.room_id = room_id
        self.session_id = session_id
        self.proc = proc
        self.last_activity = time.time()


class PiProcessPool:
    """Per-room Pi RPC process pool (design section 5.1).

    Invariants:
    - at most one live Pi process per room (one session file per Pi process;
      concurrent writers to one session file are unsafe, 02 section 2.6#51).
    - a crashed process is detected lazily via is_dead() and respawned on the
      next acquire with the same --session-id, resuming the session file
      (design section 5.1 crash recovery; the in-flight prompt/queue is lost
      = documented boundary).
    - MAX_ROOM_PROCESSES is a soft cap: enforcement reaps the LRU-idle
      process only (get_state idle); if nothing is idle the spawn is
      admitted with transient overflow rather than killing an active turn.
    """

    def __init__(self, workspace: Path, model_id: str, provider: str = "agentteams-gateway",
                 max_processes: int = PI_MAX_ROOM_PROCESSES) -> None:
        self._workspace = workspace
        self._model_id = model_id
        self._provider = provider
        self._max = max_processes
        self._rooms: dict[str, RoomProcess] = {}
        self._lock = threading.Lock()

    def update_model(self, model_id: str, provider: str | None = None) -> None:
        """Apply a controller-refreshed model to future room processes."""
        with self._lock:
            if model_id:
                self._model_id = model_id
            if provider:
                self._provider = provider

    @property
    def rooms(self) -> dict[str, RoomProcess]:
        with self._lock:
            return dict(self._rooms)

    def acquire(self, room_id: str, label: str) -> RoomProcess:
        with self._lock:
            entry = self._rooms.get(room_id)
            if entry is not None and not entry.proc.is_dead():
                entry.last_activity = time.time()
                return entry
            if entry is not None:
                # Unexpected exit: record it, release its pipe handles, and
                # respawn below (design section 5.1 crash recovery).
                returncode = entry.proc.wait(timeout=0)
                entry.proc.close(timeout=5)
                trace_event("pi.process.crashed", room_id=room_id,
                            session_id=entry.session_id, returncode=returncode)
                print(f"[agentteams-pi-worker] pi process crashed room={room_id} session_id={entry.session_id} returncode={returncode}", flush=True)
                del self._rooms[room_id]
            self._enforce_max_locked()
            session_id = sanitize_session_id(room_id)
            # design section 8.1: hold the package-op gate across the spawn
            # (see PACKAGE_OP_LOCK docstring for the lock-ordering rationale).
            with PACKAGE_OP_LOCK:
                argv = [
                    "pi", "--mode", "rpc",
                    "--session-id", session_id,
                    "--name", label,
                    "--provider", self._provider,
                    "--model", self._model_id,
                    # Constant --no-approve (design D8, measured 2026-12-01):
                    # the room workspace must never load project-local
                    # settings/extensions into the harness process.
                    "--no-approve",
                ]
                proc = PiRpcProcess(argv, cwd=str(self._workspace), label=session_id)
                entry = RoomProcess(room_id, session_id, proc)
                self._rooms[room_id] = entry
            print(f"[agentteams-pi-worker] pi process spawned room={room_id} session_id={session_id} pid={proc.pid}", flush=True)
            trace_event("pi.process.spawned", room_id=room_id, session_id=session_id, pid=proc.pid)
            return entry

    def _enforce_max_locked(self) -> None:
        """Reap the LRU-idle process before spawning one past the cap."""
        while len(self._rooms) >= self._max:
            victims: list[tuple[float, str]] = []
            for room_id, entry in self._rooms.items():
                proc = entry.proc
                if proc.is_dead():
                    victims.append((0.0, room_id))
                    continue
                try:
                    state = proc.get_state(timeout=10)
                except PiRpcError:
                    victims.append((0.0, room_id))  # unresponsive = reclaimable
                    continue
                if PiRpcProcess.is_idle_state(state):
                    victims.append((entry.last_activity, room_id))
            if not victims:
                break  # nothing idle; admit transient overflow
            victims.sort()
            self._reap_locked(victims[0][1], "pool-max")

    def reap(self, room_id: str, reason: str) -> None:
        with self._lock:
            self._reap_locked(room_id, reason)

    def _reap_locked(self, room_id: str, reason: str) -> None:
        entry = self._rooms.pop(room_id, None)
        if entry is None:
            return
        print(f"[agentteams-pi-worker] pi process reaped room={room_id} reason={reason}", flush=True)
        trace_event("pi.process.reaped", room_id=room_id, reason=reason)
        entry.proc.close(timeout=30)

    def reap_idle(self, idle_seconds: float) -> list[str]:
        """Reap dead processes always; reap live processes only when idle
        (get_state) for longer than idle_seconds (design section 5.1)."""
        reaped: list[str] = []
        with self._lock:
            for room_id, entry in list(self._rooms.items()):
                proc = entry.proc
                if proc.is_dead():
                    self._reap_locked(room_id, "crashed")
                    reaped.append(room_id)
                    continue
                if time.time() - entry.last_activity < idle_seconds:
                    continue
                try:
                    state = proc.get_state(timeout=10)
                except PiRpcError as error:
                    self._reap_locked(room_id, f"get_state-failed:{error.phase}")
                    reaped.append(room_id)
                    continue
                if PiRpcProcess.is_idle_state(state):
                    self._reap_locked(room_id, "idle")
                    reaped.append(room_id)
        return reaped

    def close_all(self) -> None:
        with self._lock:
            entries = list(self._rooms.items())
            self._rooms.clear()
        for _room_id, entry in entries:
            entry.proc.close(timeout=30)


MIRROR_LOCK = threading.Lock()


def stage_session_files(sessions: Path, staging: Path) -> int:
    """Stage sanitized copies of session files for upload (design section 5.3).

    Session files are append-only JSONL (02 section 2.6#52); a process killed
    mid-append can leave a truncated last line. Each file is staged as a copy
    truncated to the last complete JSON line so the remote copy is always
    parseable. Local files are never modified (Pi owns them).
    """
    count = 0
    for path in sorted(sessions.rglob("*.jsonl")):
        try:
            data = path.read_bytes()
        except OSError:
            continue
        clean = complete_jsonl_prefix(data)
        if not clean:
            continue
        target = staging / path.relative_to(sessions)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(clean)
        count += 1
    return count


def mirror_sessions(worker_name: str, pi_agent_dir: Path, staging_root: Path) -> None:
    """Uplink $WORKER_HOME/.pi/sessions/ -> ${REMOTE_WORKER}/.pi-sessions/
    (design section 5.3). Called per settled turn, on the 60s timer, and
    before process reaping."""
    prefix = os.getenv("AGENTTEAMS_STORAGE_PREFIX", "").strip().rstrip("/")
    if not prefix:
        return
    sessions = pi_agent_dir / "sessions"
    if not sessions.exists():
        return
    staging = staging_root / ".pi-sessions"
    with MIRROR_LOCK:
        if staging.exists():
            subprocess.run(["rm", "-rf", str(staging)], check=False)
        staged = stage_session_files(sessions, staging)
        if not staged:
            return
        result = subprocess.run(
            ["mc", "mirror", str(staging) + "/", f"{prefix}/agents/{worker_name}/.pi-sessions/", "--overwrite"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()[:512]
            trace_event("pi.mirror.failed", stderr=detail)
            print(f"[agentteams-pi-worker] session mirror uplink failed: {detail}", flush=True)


class HealthHandler(BaseHTTPRequestHandler):
    # Bound at serve_health() server construction; None = read endpoints
    # only (package write ops require the live pool reference).
    _mgmt_pool: "PiProcessPool | None" = None

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            body = b'{"ok":true,"runtime":"pi"}\n'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        # design section 8 (W8): read-only package stack view.
        if self.path == "/v1/packages":
            if _authorized(self):
                agent_dir = Path(os.getenv("PI_CODING_AGENT_DIR") or str(Path.home() / ".pi"))
                manifest = Path(os.getenv("PI_BAKED_IN_MANIFEST") or PI_MANAGEMENT_MANIFEST_DEFAULT)
                _send_json(self, 200, {"ok": True, "runtime": "pi",
                                       "packages": package_stack(agent_dir, manifest)})
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        routes = {
            "/v1/packages/install": "install",
            "/v1/packages/remove": "remove",
            "/v1/packages/update": "update",
            "/v1/packages/enable": "enable",
            "/v1/packages/disable": "disable",
        }
        action = routes.get(self.path)
        if action is None:
            self.send_response(404)
            self.end_headers()
            return
        _perform_package_op(self, self._mgmt_pool, action)

    def log_message(self, _format: str, *_args: object) -> None:
        return


def serve_health(pool: "PiProcessPool | None" = None) -> None:
    # The pool reference is bound on the handler class at construction time
    # (ThreadingHTTPServer instantiates one handler per connection); the
    # base class attribute stays None when no pool is supplied (unit tests
    # drive the read endpoints without a pool).
    if pool is None:
        handler_class = HealthHandler
    else:
        class ManagementHandler(HealthHandler):
            _mgmt_pool = pool

        handler_class = ManagementHandler
    server = ThreadingHTTPServer(("0.0.0.0", PI_HEALTH_PORT), handler_class)
    server.timeout = 1
    while not STOP.is_set():
        server.handle_request()
    server.server_close()

def _send_json(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = (json.dumps(payload) + "\n").encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _authorized(handler: BaseHTTPRequestHandler) -> bool:
    """Bearer-token gate for the management surface (design section 8).

    The token is the controller-issued worker gateway key already present
    in the worker env; a missing key disables the management endpoints
    (503 management_auth_not_configured) while /healthz stays open.
    """
    expected = os.getenv(PI_MANAGEMENT_AUTH_ENV, "").strip()
    if not expected:
        _send_json(handler, 503, {"ok": False, "error": "management_auth_not_configured"})
        return False
    header = handler.headers.get("Authorization", "")
    if not header.startswith("Bearer ") or header[7:].strip() != expected:
        _send_json(handler, 401, {"ok": False, "error": "unauthorized"})
        return False
    return True


def _read_json_body(handler: BaseHTTPRequestHandler, cap: int = 64 * 1024) -> dict[str, Any] | None:
    try:
        length = int(handler.headers.get("Content-Length", "0"))
    except ValueError:
        return None
    if length <= 0 or length > cap:
        return None
    try:
        data = json.loads(handler.rfile.read(length).decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _baked_in_entries(manifest_path: Path) -> list[dict[str, Any]]:
    """Baked-in packages (image build-time installs, design section 8.4)."""
    if not manifest_path.is_file():
        return []
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return []
    entries: list[dict[str, Any]] = []
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        name = str(pkg.get("name") or "").strip()
        if not name:
            continue
        entries.append({
            "id": name,
            "name": name,
            "origin": "baked-in",
            "source": str(pkg.get("location") or ""),
            "enabled": True,
        })
    return entries


def _runtime_package_entries(agent_dir: Path) -> list[dict[str, Any]]:
    """Declared packages ($PI_CODING_AGENT_DIR/settings.json "packages").

    Measured contract (2026-12-03, pi 1.7.0 in-worker): pi install <source>
    appends the source string (paths relativized against settings.json's
    location) to that array; pi remove <source-as-declared> pops it; pi list
    renders it ("User packages:" / "No packages installed."). A declared
    source may point at a vanished path (stale entry): the entry is still
    reported, the version lookup is skipped.
    """
    settings_path = agent_dir / "settings.json"
    if not settings_path.is_file():
        return []
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return []
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return []
    entries: list[dict[str, Any]] = []
    for source in packages:
        if not isinstance(source, str) or not source.strip():
            continue
        source = source.strip()
        entry: dict[str, Any] = {
            "id": source,
            "name": source.rsplit("/", 1)[-1] or source,
            "origin": "runtime-installed",
            "source": source,
        }
        if not source.startswith(("/", "npm:", "git:")):
            pkg_json = agent_dir / source / "package.json"
            if pkg_json.is_file():
                try:
                    meta = json.loads(pkg_json.read_text(encoding="utf-8"))
                    if isinstance(meta.get("version"), str) and meta["version"]:
                        entry["version"] = meta["version"]
                except (OSError, json.JSONDecodeError):
                    pass
        entries.append(entry)
    return entries


def package_stack(agent_dir: Path, manifest_path: Path) -> list[dict[str, Any]]:
    """Merged stack view (design section 8.4): baked-in + runtime-installed."""
    return _baked_in_entries(manifest_path) + _runtime_package_entries(agent_dir)


def _load_allowed_sources(runtime_path: Path) -> list[str] | None:
    """packagePolicy.allowedSources from runtime.yaml (design section 8.3).

    Hand-rolled section read in the style of runtime_section() (no PyYAML
    dependency in the bridge). Absent section or unreadable file = None =
    unrestricted (v1 trust gate is the frontend confirmation dialog, not
    the worker); a present list is pinned.
    """
    try:
        lines = runtime_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None
    in_section = False
    in_list = False
    sources: list[str] = []
    found_section = False
    for raw in lines:
        if not raw.startswith(" ") and raw.rstrip(":") == "packagePolicy":
            in_section = True
            found_section = True
            continue
        if in_section and raw and not raw.startswith(" "):
            break
        if not in_section:
            continue
        stripped = raw.strip()
        if stripped.startswith("allowedSources:"):
            in_list = True
            continue
        if in_list:
            if stripped.startswith("- "):
                value = stripped[2:].strip().strip("'\u0022")
                if value:
                    sources.append(value)
            elif stripped and not stripped.startswith("-"):
                in_list = False
    if not found_section:
        return None
    return sources or None


def source_allowed(source: str, allowed: list[str] | None) -> bool:
    """Whitelist match (design section 8.3): exact entry or 'prefix*' entry."""
    if allowed is None:
        return True
    for entry in allowed:
        if entry.endswith("*"):
            if source.startswith(entry[:-1]):
                return True
        elif source == entry:
            return True
    return False


def _read_declared_packages(settings_path: Path) -> list[str] | None:
    """The personal settings.json 'packages' array (the declarations pi
    install/remove manage), or None when the file is absent/unreadable or
    the field is not a string list."""
    if not settings_path.is_file():
        return None
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    packages = data.get("packages") if isinstance(data, dict) else None
    if not isinstance(packages, list):
        return None
    return [p for p in packages if isinstance(p, str)]


def _write_declared_packages(settings_path: Path, packages: list[str]) -> None:
    """Replace the settings.json 'packages' array, preserving every other
    settings key (atomic tmp+replace; the writer side of the single-writer
    discipline shared with the pi CLI's own settings writes)."""
    data: dict[str, Any] = {}
    if settings_path.is_file():
        try:
            loaded = json.loads(settings_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            data = {}
    data["packages"] = packages
    tmp = settings_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, settings_path)


def _perform_declaration_op(handler: BaseHTTPRequestHandler, pool: "PiProcessPool | None", action: str, source: str) -> None:
    """Enable/disable one declared package (issue #1772 section 5).

    Pi has no native enable/disable toggle: a package's resources load
    at room process start iff its declaration sits in the personal
    settings.json 'packages' array. Disable removes the declaration only
    (installed files stay on disk — the 'present but not loaded' middle
    state); enable re-adds the declaration and reconciles with
    'pi update --extensions' (restores pruned files or fetches a package
    that was never installed). Both take effect at room process restart,
    the same restart semantics as install/remove (design section 8.2).
    The settings write runs under PACKAGE_OP_LOCK, serialized against the
    pi CLI which shares the file.
    """
    agent_dir = Path(os.getenv("PI_CODING_AGENT_DIR") or str(Path.home() / ".pi"))
    settings_path = agent_dir / "settings.json"

    if action == "enable":
        runtime_path_env = os.getenv("TEAMHARNESS_RUNTIME_CONFIG", "").strip()
        allowed = _load_allowed_sources(Path(runtime_path_env)) if runtime_path_env else None
        if not source_allowed(source, allowed):
            trace_event("pi.package.enable_rejected", source=source)
            print(f"[agentteams-pi-worker] package enable rejected source={source!r} (not in packagePolicy.allowedSources)", flush=True)
            _send_json(handler, 403, {"ok": False, "error": "source_not_allowed", "source": source})
            return

    declared = _read_declared_packages(settings_path)
    if declared is None:
        if not settings_path.is_file():
            # No personal settings file yet: a disable has nothing to
            # remove; an enable starts from an empty declaration list.
            if action == "disable":
                _send_json(handler, 404, {"ok": False, "error": "source_not_configured", "source": source})
                return
            declared = []
        else:
            # The file exists but is unreadable or malformed; rewriting it
            # would drop settings we cannot parse, so refuse both ops.
            _send_json(handler, 502, {"ok": False, "action": action, "source": source,
                                      "error": "settings_unreadable"})
            return

    if action == "disable":
        if source not in declared:
            _send_json(handler, 404, {"ok": False, "error": "source_not_configured", "source": source})
            return
        new_declared = [p for p in declared if p != source]
    else:
        if source in declared:
            _send_json(handler, 200, {"ok": True, "action": "enable", "source": source,
                                      "already_enabled": True, "restarted": 0, "output": ""})
            return
        new_declared = declared + [source]

    restarted = 0
    if pool is not None:
        restarted = len(pool.rooms)
        pool.close_all()
    cwd = os.getenv("TEAMHARNESS_WORKSPACE", "").strip() or None
    with PACKAGE_OP_LOCK:
        _write_declared_packages(settings_path, new_declared)
        output = ""
        if action == "enable":
            try:
                completed = subprocess.run(
                    ["pi", "update", "--extensions"], capture_output=True, text=True,
                    timeout=PI_PACKAGE_OP_TIMEOUT_SECONDS, cwd=cwd or None)
            except subprocess.TimeoutExpired:
                trace_event("pi.package.operation_timeout", action=action, source=source)
                _send_json(handler, 504, {"ok": False, "error": f"{action}_timeout"})
                return
            output = ((completed.stdout or "") + (completed.stderr or "")).strip()[-400:]
            ok = completed.returncode == 0
        else:
            ok = True
    trace_event("pi.package.operation", action=action, source=source, ok=ok, restarted=restarted)
    print(f"[agentteams-pi-worker] package {action} source={source!r} ok={ok} restarted={restarted}", flush=True)
    if ok:
        _send_json(handler, 200, {"ok": True, "action": action, "source": source,
                                  "restarted": restarted, "output": output})
    else:
        _send_json(handler, 502, {"ok": False, "action": action, "source": source,
                                  "restarted": restarted, "error": "command_failed",
                                  "output": output})


def _perform_package_op(handler: BaseHTTPRequestHandler, pool: "PiProcessPool | None", action: str) -> None:
    """Execute one bridge-bypass package operation (design section 8.1-8.2).

    Sequence: auth -> body -> whitelist (install only) -> close_all room
    processes (design section 8.2: a runtime-installed package takes effect
    at room process restart; session files persist, the next Matrix message
    re-spawns the process with fresh extension discovery) -> run pi <action>
    under PACKAGE_OP_LOCK -> report the restarted-process count.
    """
    if not _authorized(handler):
        return
    if action == "update":
        source = ""
        argv = ["pi", "update", "--extensions"]
    else:
        body = _read_json_body(handler)
        source = str((body or {}).get("source") or "").strip()
        if not source:
            _send_json(handler, 400, {"ok": False, "error": "source_required"})
            return
        if action in ("enable", "disable"):
            _perform_declaration_op(handler, pool, action, source)
            return
        argv = ["pi", action, source]
    if action == "install":
        runtime_path_env = os.getenv("TEAMHARNESS_RUNTIME_CONFIG", "").strip()
        allowed = _load_allowed_sources(Path(runtime_path_env)) if runtime_path_env else None
        if not source_allowed(source, allowed):
            trace_event("pi.package.install_rejected", source=source)
            print(f"[agentteams-pi-worker] package install rejected source={source!r} (not in packagePolicy.allowedSources)", flush=True)
            _send_json(handler, 403, {"ok": False, "error": "source_not_allowed", "source": source})
            return
    restarted = 0
    if pool is not None:
        restarted = len(pool.rooms)
        pool.close_all()
    cwd = os.getenv("TEAMHARNESS_WORKSPACE", "").strip() or None
    with PACKAGE_OP_LOCK:
        try:
            completed = subprocess.run(
                argv, capture_output=True, text=True,
                timeout=PI_PACKAGE_OP_TIMEOUT_SECONDS, cwd=cwd or None)
        except subprocess.TimeoutExpired:
            trace_event("pi.package.operation_timeout", action=action, source=source)
            _send_json(handler, 504, {"ok": False, "error": f"{action}_timeout"})
            return
    ok = completed.returncode == 0
    output = ((completed.stdout or "") + (completed.stderr or "")).strip()[-400:]
    trace_event("pi.package.operation", action=action, source=source, ok=ok, restarted=restarted)
    print(f"[agentteams-pi-worker] package {action} source={source!r} ok={ok} restarted={restarted}", flush=True)
    if ok:
        _send_json(handler, 200, {"ok": True, "action": action, "source": source,
                                  "restarted": restarted, "output": output})
    else:
        _send_json(handler, 502, {"ok": False, "action": action, "source": source,
                                  "restarted": restarted, "error": "command_failed",
                                  "output": output})


def write_receipt_pending(workspace: Path, room_id: str, event_id: str) -> Path:
    """Persist the handoff marker the in-process extension consumes.

    design section 6 row 5: the worker receipt marker is a custom session
    entry written by the Pi extension at turn start (pi.appendEntry, not
    sent to LLM). The extension cannot see Matrix event identity, so the
    bridge leaves one file per (room_id, event_id) in the workspace pending
    directory; the extension consumes every file on before_agent_start.
    serve --runtime pi scans the resulting custom entries back into Matrix
    receipts (agentteams_receipts.scan_inputs pi branch).
    """
    pending_dir = workspace / ".agentteams" / "pi-receipt-pending"
    pending_dir.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(f"{room_id}|{event_id}".encode()).hexdigest()
    target = pending_dir / f"{key}.json"
    tmp = pending_dir / f"{key}.json.tmp"
    tmp.write_text(json.dumps({"room_id": room_id, "event_id": event_id}))
    os.replace(tmp, target)
    return target


def write_native_source(workspace: Path, room_id: str, event_id: str, sender: str) -> Path | None:
    """Publish the current turn's trusted Matrix origin for the Pi extension.

    The Pi extension cannot see Matrix event identity, and the per-room Pi RPC
    process (and the TeamHarness stdio MCP server it mounts) is long-lived, so
    process environment captured at spawn would be stale for reused sessions.
    The bridge therefore persists the exact event identity immediately before
    each prompt; the in-process extension reads it at turn start and binds it
    to Task creation from the tool-call hook (the QwenPaw on_acting equivalent
    for a runtime that has no native in-process Task bridge).

    The file is deterministic (one current turn per worker: the bridge
    processes Matrix events sequentially) and atomically replaced, so a
    reused Pi process can never observe a previous turn's source. Identity is
    validated here so a malformed event yields no binding (fail closed).
    """
    if not (room_id.startswith("!") and event_id.startswith("$") and sender.startswith("@")):
        return None
    state_dir = workspace / ".agentteams"
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / "pi-native-source.json"
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps({"room_id": room_id, "event_id": event_id, "sender": sender}))
    os.replace(tmp, target)
    return target


def execute_turn(
    pool: PiProcessPool,
    client: MatrixClient,
    event: dict[str, Any],
    room_label: str,
    workspace: Path,
    attachment_max_bytes: int,
    *,
    claimer: "TaskRecoveryClaimer | None" = None,
) -> str:
    """Run one Matrix task through the room's Pi process (design section 5.2).

    Claims the assigned Task execution before prompting when the event is a
    verified task-assigned notification, so the model's task begin satisfies
    the Controller execution-owner fence (native recovery claim, 2026-12-07).

    Publishes the turn's Matrix origin (room/event/sender) to the extension
    before prompting, so a Pi Leader can create a Task from the Human turn even
    though its MCP server env is frozen at process start (native-source fix,
    2026-12-07).

    Returns the final assistant text to reply with.
    """
    if claimer is not None:
        claimer.claim_event(event)
    room_id = event["room_id"]
    entry = pool.acquire(room_id, room_label)
    proc = entry.proc
    task_text = str(event.get("body") or "")
    if event.get("kind") not in (None, "text") and event.get("mxc_url"):
        task_text = materialize_attachment(event, client, workspace, attachment_max_bytes)[0]
    # Capture the settlement baseline before the prompt so wait_settled()
    # waits for this run's agent_settled specifically (02 section 1.5#19).
    generation = proc.settled_generation
    marker = write_receipt_pending(workspace, room_id, str(event.get("event_id") or ""))
    # Per-turn trusted origin for Task create; overwritten atomically before
    # every prompt so session/process reuse cannot replay a stale source.
    native_source = write_native_source(
        workspace, room_id, str(event.get("event_id") or ""), str(event.get("sender") or ""))
    data = proc.prompt(task_text, timeout=PI_PROMPT_ACK_TIMEOUT_SECONDS)
    disposition = str(data.get("disposition") or "")
    if disposition == "handled":
        # No run started (02 section 1.4#15): the input never entered the
        # session, so retract the marker the extension would otherwise
        # attribute to the next turn's consumption.
        marker.unlink(missing_ok=True)
        if native_source is not None:
            native_source.unlink(missing_ok=True)
        entry.last_activity = time.time()
        return "已收到（本次未启动运行）"
    if disposition != "started":
        raise PiRpcError("disposition", f"unexpected prompt disposition: {disposition!r}")
    settled = proc.wait_settled(timeout=PI_TURN_TIMEOUT_SECONDS, after_generation=generation)
    if settled is None:
        raise PiRpcError("timeout", f"turn in room {room_id} did not settle within {PI_TURN_TIMEOUT_SECONDS}s")
    final_text = proc.get_last_assistant_text(timeout=30)
    entry.last_activity = time.time()
    if settled.get("aborted") is True:
        if final_text:
            return final_text + "\n\n（Pi 报告本次运行被中止）"
        return "（Pi 报告本次运行被中止，无最终文本）"
    return final_text or "（Pi 未产生最终助手文本）"


def handle_control_event(pool: PiProcessPool, event: dict[str, Any], own_user_id: str) -> str | None:
    """Map a targeted com.agentteams.control packet onto the Pi RPC command
    surface (design section 5.2 mid-run control table). Returns a short room
    acknowledgement, or None when the control is not applicable to a live
    room process (the caller marks the event completed without a reply)."""
    control = event.get("execution_control")
    if not isinstance(control, dict) or control.get("agent_id") != own_user_id:
        return None
    room_id = str(event.get("room_id") or "")
    entry = pool.rooms.get(room_id)
    if entry is None or entry.proc.is_dead():
        return None
    action = str(control.get("action") or "")
    body = str(event.get("body") or "")
    proc = entry.proc
    if action == "steer":
        # Steer continues inside the in-flight run (02 section 1.3#2).
        try:
            proc.command("steer", timeout=15, message=body)
        except PiRpcError as error:
            return f"转向指令未能送达 Pi（{error.phase}）"
        return None
    if action == "stop":
        # Abort the active run (02 section 1.3#3); settlement follows via
        # agent_settled{aborted} inside the executing turn.
        try:
            proc.command("abort", timeout=15)
        except PiRpcError as error:
            return f"停止指令未能送达 Pi（{error.phase}）"
        return None
    return None


def coordination_task_id(event: dict[str, Any]) -> str:
    """Task ID of a verified task-assigned notification, or "".

    matrix_channel keeps the authenticated coordination channel metadata on the
    event (a Task notification is only admitted after task_coordination
    verified the receipt against the Controller). Only an assignment makes this
    worker the native execution owner; other Task notifications are lifecycle
    messages for a Leader, not work this process may begin.
    """
    meta = event.get("_task_protocol_meta")
    if not isinstance(meta, dict):
        return ""
    coordination = meta.get("teamharness_coordination")
    if not isinstance(coordination, dict) or coordination.get("kind") != "task_assigned":
        return ""
    task_id = str(coordination.get("task_id") or "").strip()
    return task_id if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", task_id) else ""


class TaskRecoveryClaimer:
    """Claim native Task executions for this bridge process (recovery contract).

    QwenPaw and DSH claim a dispatched execution before the model calls
    task begin: the Controller fences begin/submit on the execution owner
    (process_id/instance_id/generation), and an unowned record is rejected with
    HTTP 409 "task execution changed". The Pi bridge only registered its
    runtime start, so Task execution ownership stayed empty and Pi workers
    could never begin a Task.

    Recovery.claim posts
    POST /api/v1/tasks/{id}/execution {action: claim, instance_id, process_id}
    with the bridge process identity (the TeamHarness MCP child inherits the
    same AGENTTEAMS_PROCESS_ID, so task begin satisfies the owner fence).
    Claims are idempotent for the same process (no generation bump); after a
    restart the new process identity bumps the generation and retires the
    previous run, which is the recovery fence.

    Integration points (minimal, delivery-driven):
    - execute_turn claims the assigned Task before prompting the model, so
      task begin in that turn is admitted;
    - claim_recoverable sweeps tasks already recoverable for this worker at
      bridge startup (claim/fencing only; re-prompting an interrupted turn
      remains Matrix-delivery driven).
    Failures are logged and not retried here: a claim is an admission gate and
    the Controller still fails begin closed, so a transient error must not
    duplicate the Matrix turn.
    """

    def __init__(self, recovery: Any = None) -> None:
        self._recovery = recovery
        self._claimed: set[str] = set()

    @property
    def recovery(self) -> Any:
        if self._recovery is None:
            try:
                from task_recovery import Recovery, enabled
            except ImportError:
                return None
            if not enabled():
                return None
            self._recovery = Recovery()
        return self._recovery

    def claim_event(self, event: dict[str, Any]) -> dict[str, Any] | None:
        task_id = coordination_task_id(event)
        if not task_id:
            return None
        return self.claim(task_id)

    def claim(self, task_id: str, *, snapshot: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """Claim one assigned execution; returns the claimed task or None."""
        if task_id in self._claimed:
            return None
        recovery = self.recovery
        if recovery is None:
            return None
        try:
            snapshot = snapshot or recovery.discover(include_waiting=True)
            entry = next((entry for entry in snapshot.get("tasks") or []
                          if (entry.get("task") or {}).get("task_id") == task_id), None)
            if entry is None:
                print(f"[agentteams-pi-worker] recovery claim skipped task={task_id}: not recoverable", flush=True)
                trace_event("pi.recovery.claim_skipped", task_id=task_id, reason="not_recoverable")
                return None
            claimed = recovery.claim(snapshot, entry)
            task = claimed.get("task") or {}
            execution = task.get("execution") or {}
            self._claimed.add(task_id)
            print(f"[agentteams-pi-worker] recovery claim task={task_id} state={execution.get('state')} "
                  f"generation={execution.get('generation')}", flush=True)
            trace_event("pi.recovery.claimed", task_id=task_id, state=execution.get("state"),
                        generation=execution.get("generation"))
            return task
        except Exception as error:
            # A conflict or transient Controller error keeps the Matrix turn;
            # begin/submit fails closed at the Controller instead of replaying.
            print(f"[agentteams-pi-worker] recovery claim skipped task={task_id}: "
                  f"{type(error).__name__}: {error}", flush=True)
            trace_event("pi.recovery.claim_failed", task_id=task_id,
                        error_type=type(error).__name__, error=str(error)[:1024])
            return None

    def claim_recoverable(self) -> list[str]:
        """Claim every Task already recoverable for this worker (startup sweep)."""
        recovery = self.recovery
        if recovery is None:
            return []
        try:
            snapshot = recovery.discover(include_waiting=True)
        except Exception as error:
            print(f"[agentteams-pi-worker] recovery scan skipped: {type(error).__name__}: {error}", flush=True)
            trace_event("pi.recovery.scan_failed", error_type=type(error).__name__, error=str(error)[:1024])
            return []
        claimed: list[str] = []
        for entry in snapshot.get("tasks") or []:
            task_id = str((entry.get("task") or {}).get("task_id") or "").strip()
            if task_id and self.claim(task_id, snapshot=snapshot) is not None:
                claimed.append(task_id)
        if claimed:
            trace_event("pi.recovery.scanned", claimed=claimed)
        return claimed


class PiWorkerBridge:
    """Wires the Matrix loop, process pool, mirror uplink and receipts."""

    def __init__(
        self,
        client: MatrixClient,
        state: BridgeState,
        pool: PiProcessPool,
        worker_name: str,
        runtime_path: Path,
        workspace: Path,
        pi_agent_dir: Path,
        own_user_id: str,
        room_types: dict[str, str],
        agent_user_ids: set[str],
    ) -> None:
        self.client = client
        self.state = state
        self.pool = pool
        self.worker_name = worker_name
        self.runtime_path = runtime_path
        self.workspace = workspace
        self.pi_agent_dir = pi_agent_dir
        self.own_user_id = own_user_id
        self.room_types = room_types
        self.agent_user_ids = agent_user_ids
        self.state_path = runtime_path.parent / "matrix-bridge-state.json"
        # Native Task recovery claim (2026-12-07): the bridge owns the process
        # identity the Controller fences begin/submit on, so it claims the
        # assigned execution before the model turn. QwenPaw/DSH parity.
        self.claimer = TaskRecoveryClaimer()
        try:
            from agentteams_receipts import Receipts
            role = runtime_section(runtime_path, "member").get("role")
            self.manager_receipts = Receipts(workspace.parent) if role == "manager" else None
        except ImportError:
            self.manager_receipts = None

    def uplink_sessions(self) -> None:
        mirror_sessions(self.worker_name, self.pi_agent_dir, self.workspace.parent)

    def apply_runtime_config(self) -> None:
        """Re-render models/settings/mcp and recycle idle room processes.

        The entrypoint renders once at container start; this is the hot path
        for a controller runtime.yaml update. Active turns keep their current
        process; idle processes are reaped and the next turn spawns with the
        new materialised files. Runtime limits (maxRoomProcesses etc.) still
        require a container restart because the bridge reads them at start.
        """
        try:
            pi_agent_config.render(self.runtime_path, self.pi_agent_dir)
            model_id, _ = desired_model(self.runtime_path)
            if model_id:
                self.pool.update_model(model_id)
            reaped = self.pool.reap_idle(0.0)
            print(
                f"[agentteams-pi-worker] runtime config applied model={model_id or 'unknown'} reaped_idle={len(reaped)}",
                flush=True,
            )
            trace_event("runtime.config.applied", model=model_id, reaped=len(reaped))
        except Exception as error:  # noqa: BLE001 - a malformed projection must not kill the bridge
            print(
                f"[agentteams-pi-worker] runtime config apply failed: {type(error).__name__}: {error}",
                flush=True,
            )
            trace_event("runtime.config.apply_failed", error_type=type(error).__name__, error=str(error)[:1024])



    def run(self, since: str | None) -> int:
        max_attempts = max(1, int(os.getenv("AGENTTEAMS_MATRIX_EVENT_MAX_ATTEMPTS", "3")))
        retry_base_seconds = max(1, int(os.getenv("AGENTTEAMS_MATRIX_RETRY_BASE_SECONDS", "2")))
        attachment_max_bytes = int(os.getenv("AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES", str(25 * 1024 * 1024)))
        initial: dict[str, Any] | None = None
        while not STOP.is_set():
            try:
                if refresh_runtime_config(self.worker_name, self.runtime_path):
                    self.own_user_id, self.room_types = runtime_matrix_context(
                        self.runtime_path, self.worker_name, os.getenv("AGENTTEAMS_MATRIX_DOMAIN", ""))
                    self.agent_user_ids = runtime_agent_user_ids(self.runtime_path)
                    if not self.room_types:
                        raise RuntimeError("updated runtime.yaml contains no personalRoomId or teamRoomId")
                    self.apply_runtime_config()
                    print("[agentteams-pi-worker] runtime config refreshed", flush=True)
                payload = initial if initial is not None else self.client.sync(since, 30_000)
                initial = None
                # Task rooms are created after runtime projection, so the
                # projected personal/team room list cannot name them. Treat
                # every other joined room as a dispatch surface; agent
                # messages there still need an explicit mention, which keeps
                # unrelated room chatter out of the worker loop.
                for room_id in (payload.get("rooms", {}).get("join") or {}):
                    self.room_types.setdefault(room_id, "team")
                self.client.fill_timeline_gaps(payload, since, self.room_types)
                events = matrix_events(payload, self.room_types, self.own_user_id, self.agent_user_ids)
                batch_complete = True
                for event in events:
                    reply_event_id = self.process_event(event, max_attempts, retry_base_seconds, attachment_max_bytes)
                    if reply_event_id is None:
                        batch_complete = False
                if not batch_complete:
                    continue
                next_batch = str(payload.get("next_batch") or "")
                if next_batch and next_batch != since:
                    since = next_batch
                    self.state.next_batch = since
                    self.state.save()
                    push_runtime_state(self.worker_name, self.state_path)
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                RuntimeError,
                ValueError,
                json.JSONDecodeError,
                subprocess.SubprocessError,
            ) as error:
                trace_event("matrix.failed", error_type=type(error).__name__, error=str(error)[:4096])
                print(f"[agentteams-pi-worker] channel error: {error}", flush=True)
                STOP.wait(2)
        return 0

    def process_event(self, event: dict[str, Any], max_attempts: int, retry_base_seconds: int, attachment_max_bytes: int) -> str | None:
        """Handle one targeted Matrix event. Returns None when the batch must
        be re-fetched (retry path); otherwise the reply event id (empty string
        when the event completed without a reply)."""
        event_id = event["event_id"]
        room_id = event["room_id"]
        if self.manager_receipts and self.manager_receipts.was_completed(room_id, event_id):
            return ""
        if self.state.is_completed(event_id):
            return ""
        control = event.get("execution_control")
        if isinstance(control, dict) and control.get("action") in ("steer", "stop"):
            ack = handle_control_event(self.pool, event, self.own_user_id)
            self.state.mark_completed(event_id, "")
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            if ack:
                self.client.send_text(room_id, ack, event_id, f"{event_id}:control-ack")
            return ""
        if control is not None:
            # Non-steer/stop control packets are not part of the Pi v1 surface.
            self.state.mark_completed(event_id, "")
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            return ""
        attempts = self.state.begin_event(event_id, room_id)
        self.state.save()
        push_runtime_state(self.worker_name, self.state_path)
        try:
            cached = self.state.answer_for(event_id)
            answer = ""
            if cached is None:
                room_label = "personal" if self.room_types.get(room_id) == "personal" else "team"
                answer = execute_turn(self.pool, self.client, event, room_label, self.workspace,
                                      attachment_max_bytes, claimer=self.claimer)
                self.state.mark_answer(event_id, answer, [])
                self.state.save()
                push_runtime_state(self.worker_name, self.state_path)
                # Settled turn -> session mirror uplink (design section 5.3).
                self.uplink_sessions()
            else:
                answer, _outputs = cached
            source_agent = source_agent_reply_user_id(event, self.agent_user_ids, self.own_user_id)
            reply_mentions = reply_mention_user_ids(event, answer, self.agent_user_ids, self.own_user_id)
            reply_event_id = self.client.send_text(
                room_id,
                answer,
                event_id,
                f"{event_id}:reply",
                reply_mentions,
                bool(source_agent),
            )
            trace_event("message.sent", room_id=room_id, event_id=event_id, reply_event_id=reply_event_id)
            self.state.mark_completed(event_id, reply_event_id)
            if self.manager_receipts:
                self.manager_receipts.enqueue(room_id, event_id, "completed")
                self.manager_receipts.flush(self.client.request)
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            return reply_event_id
        except InterruptedError:
            self.state.mark_completed(event_id, "")
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            return ""
        except Exception as error:
            trace_event("turn.failed", room_id=room_id, event_id=event_id,
                        error_type=type(error).__name__, error=str(error)[:4096])
            print(f"[agentteams-pi-worker] turn failed room={room_id} event={event_id}: {error}", flush=True)
            self.state.mark_failure(event_id, str(error))
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            if self.state.should_retry(event_id, max_attempts):
                delay = min(30, retry_base_seconds * (2 ** (attempts - 1)))
                print(f"[agentteams-pi-worker] event retry event={event_id} attempt={attempts}/{max_attempts} delay={delay}s", flush=True)
                STOP.wait(delay)
                return None
            failure = f"Pi 任务执行失败（已重试 {attempts} 次）：{error}"
            source_agent = source_agent_reply_user_id(event, self.agent_user_ids, self.own_user_id)
            failure_event_id = self.client.send_text(
                room_id, failure, event_id, f"{event_id}:failure",
                reply_mention_user_ids(event, failure, self.agent_user_ids, self.own_user_id),
                bool(source_agent),
            )
            self.state.mark_completed(event_id, failure_event_id)
            self.state.save()
            push_runtime_state(self.worker_name, self.state_path)
            return failure_event_id


def reaper_loop(bridge: PiWorkerBridge, interval_seconds: float) -> None:
    """Daemon thread: mirror uplink on the 60s cadence + idle reaping +
    dead-process cleanup (design sections 5.1 and 5.3)."""
    last_mirror = time.time()
    while not STOP.is_set():
        if STOP.wait(interval_seconds):
            break
        now = time.time()
        if now - last_mirror >= PI_MIRROR_INTERVAL_SECONDS:
            bridge.uplink_sessions()
            last_mirror = now
        reaped = bridge.pool.reap_idle(PI_IDLE_REAP_MINUTES * 60.0)
        if reaped:
            # The reaped process's session file stays on disk; the next
            # mirror cycle covers any bytes written before the close.
            bridge.uplink_sessions()


def main() -> int:
    worker_name = required_env("AGENTTEAMS_WORKER_NAME")
    runtime_path = Path(required_env("TEAMHARNESS_RUNTIME_CONFIG"))
    homeserver = required_env("AGENTTEAMS_MATRIX_URL")
    token = required_env("AGENTTEAMS_WORKER_MATRIX_TOKEN")
    workspace = Path(required_env("TEAMHARNESS_WORKSPACE"))
    workspace.mkdir(parents=True, exist_ok=True)
    matrix_domain = required_env("AGENTTEAMS_MATRIX_DOMAIN")
    pi_agent_dir = Path(os.getenv("PI_CODING_AGENT_DIR") or str(Path.home() / ".pi"))

    # Runtime limits: a written runtime-config value lands in desired.pi and is
    # applied over the environment defaults here, before the pool/reaper start.
    global PI_MAX_ROOM_PROCESSES, PI_IDLE_REAP_MINUTES, PI_TURN_TIMEOUT_SECONDS, PI_MIRROR_INTERVAL_SECONDS
    limits = runtime_desired_pi_limits(runtime_path)
    PI_MAX_ROOM_PROCESSES = max(1, limits.get("maxRoomProcesses", PI_MAX_ROOM_PROCESSES))
    PI_IDLE_REAP_MINUTES = max(1, limits.get("idleReapMinutes", PI_IDLE_REAP_MINUTES))
    PI_TURN_TIMEOUT_SECONDS = max(60, limits.get("turnTimeoutSeconds", PI_TURN_TIMEOUT_SECONDS))
    PI_MIRROR_INTERVAL_SECONDS = max(5, limits.get("mirrorIntervalSeconds", PI_MIRROR_INTERVAL_SECONDS))
    print(
        f"[agentteams-pi-worker] runtime limits max_room_processes={PI_MAX_ROOM_PROCESSES} "
        f"idle_reap_minutes={PI_IDLE_REAP_MINUTES} turn_timeout_seconds={PI_TURN_TIMEOUT_SECONDS} "
        f"mirror_interval_seconds={PI_MIRROR_INTERVAL_SECONDS}",
        flush=True,
    )

    own_user_id, room_types = runtime_matrix_context(runtime_path, worker_name, matrix_domain)
    agent_user_ids = runtime_agent_user_ids(runtime_path)
    if not room_types:
        raise RuntimeError("runtime.yaml contains no personalRoomId or teamRoomId")

    # Model for the --model flag (entrypoint step 11 already resolved the
    # runtime.yaml projection with fallback into TEAMHARNESS_PI_MODEL).
    model_id = os.getenv("TEAMHARNESS_PI_MODEL", "").strip()
    if not model_id:
        # Surface the entrypoint-documented "no projected model" condition:
        # Pi will report model-not-found at prompt time and the error lands in
        # the room as a failure reply.
        print("[agentteams-pi-worker] WARNING: no resolved model id (TEAMHARNESS_PI_MODEL empty); room turns will fail until the controller projects desired.model", flush=True)
        model_id = "unknown-model"

    client = MatrixClient(homeserver, token)
    state_path = runtime_path.parent / "matrix-bridge-state.json"
    state = BridgeState.load(state_path)
    pool = PiProcessPool(workspace, model_id=model_id, max_processes=PI_MAX_ROOM_PROCESSES)
    bridge = PiWorkerBridge(client, state, pool, worker_name, runtime_path, workspace, pi_agent_dir, own_user_id, room_types, agent_user_ids)

    threading.Thread(target=serve_health, kwargs={"pool": pool}, name="health", daemon=True).start()
    threading.Thread(target=reaper_loop, args=(bridge, 30.0), name="reaper", daemon=True).start()

    print(f"[agentteams-pi-worker] bridge up worker={worker_name} rooms={len(room_types)} model={model_id}", flush=True)
    if os.getenv("AGENTTEAMS_CONTROLLER_URL"):
        # Register this native start so a pending handoff can move from
        # creating to recovering. The shared WorkerMatrix helper refuses a
        # start while the snapshot still names the source Harness, which is
        # exactly the handoff window; report the start directly instead.
        try:
            from task_recovery import Recovery
            recovery = Recovery()
            snapshot, etag = recovery.request("GET", "runtime/matrix", response_etag=True)
            start = {"action": "start", "instance_id": snapshot["instance_id"],
                     "process_id": recovery.process}
            if etag:
                recovery.request("POST", "runtime/matrix", start, etag)
            else:
                recovery.request("POST", "runtime/matrix", start, create=True)
        except Exception as error:
            print(f"[agentteams-pi-worker] runtime start registration failed: {type(error).__name__}: {error}", flush=True)
        # Native recovery claim sweep: claim Tasks already assigned to this
        # worker before readiness, so a Controller dispatch made while the
        # worker was starting/restarting already has a live execution owner.
        # (QwenPaw/DSH scan their recoverable Tasks before report-ready.)
        claimed = bridge.claimer.claim_recoverable()
        if claimed:
            print(f"[agentteams-pi-worker] recovery claimed={claimed}", flush=True)
        try:
            from worker_handoff import recovery_scanned
            recovery_scanned()
        except Exception as error:
            print(f"[agentteams-pi-worker] handoff readiness marker failed: {type(error).__name__}: {error}", flush=True)
        subprocess.run(["agt", "worker", "report-ready", "--name",
                        os.getenv("AGENTTEAMS_WORKER_CR_NAME", worker_name)], check=True)
    print(f"[agentteams-pi-worker] ready worker={worker_name} rooms={len(room_types)} model={model_id}", flush=True)
    trace_event("runtime.ready", evidence="matrix_sync_and_task_scan")

    since = state.next_batch
    return bridge.run(since)


def stop(_signum: int, _frame: object) -> None:
    STOP.set()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    raise SystemExit(main())
