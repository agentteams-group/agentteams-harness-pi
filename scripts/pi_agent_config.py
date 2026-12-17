#!/usr/bin/env python3
"""Materialise the controller-projected runtime.yaml into the Pi agentDir.

One renderer writes all three files the managed Pi worker consumes:

  models.json   gateway provider + model capability metadata (apiKey is the
                literal "$AGENTTEAMS_WORKER_GATEWAY_KEY" reference, resolved
                by Pi at request time; no credential is written to disk)
  settings.json merge of the managed Pi 1.7.0 settings keys, preserving the
                bridge-owned "packages" declaration and unknown keys
  mcp.json      assigned MCP servers (desired.mcpServers); servers on the
                gateway origin get the worker gateway key as a ${ENV} header
                reference

The script is local and offline: it never calls the network and never prints
credential values. It runs once from the entrypoint after the runtime.yaml
download and before the Matrix bridge starts.
"""

from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

PROVIDER_ID = "agentteams-gateway"
GATEWAY_KEY_ENV = "AGENTTEAMS_WORKER_GATEWAY_KEY"
MODELS_SCHEMA = "https://pi.dev/schemas/models.schema.json"
MCP_SCHEMA = "https://pi.dev/schemas/mcp.schema.json"
DEFAULT_MAX_TOKENS = 16384
THINKING_LEVELS = {"off", "minimal", "low", "medium", "high", "xhigh", "max"}
MCP_NAME = re.compile(r"^[A-Za-z0-9_-]+$")
# Managed settings paths (dot = nested settings.json key). Only the
# headless-consumed Pi 1.7 settings are managed; unknown leaves (for example
# compaction.modelOverrides) are preserved by merge_settings.
MANAGED_SETTINGS_PATHS = {
    "defaultTools": "tools",
    "defaultThinkingLevel": "thinking",
    "enableSkillCommands": "bool",
    "steeringMode": ("enum", {"all", "one-at-a-time"}),
    "followUpMode": ("enum", {"all", "one-at-a-time"}),
    "compaction.enabled": "bool",
    "compaction.reserveTokens": "int",
    "compaction.keepRecentTokens": "int",
    "retry.enabled": "bool",
    "retry.maxRetries": "int",
    "retry.baseDelayMs": "int",
    "retry.maxAgentDelayMs": "int",
    "retry.provider.maxRetryDelayMs": "int",
    "branchSummary.reserveTokens": "int",
    "branchSummary.skipPrompt": "bool",
    "codemode.mode": ("enum", {"on", "only"}),
    "codemode.inlineBudget": "int",
}


def _warning(message: str) -> None:
    print(f"[pi-agent-config] WARN: {message}", file=sys.stderr)


def _as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return None


def load_runtime_config(path: Path) -> dict[str, Any]:
    record = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise ValueError("runtime.yaml is not a mapping")
    desired = record.get("desired")
    if not isinstance(desired, dict):
        raise ValueError("runtime.yaml has no desired section")
    return desired


def normalize_gateway_url(raw: str) -> str:
    """The gateway convention is a bare host:port; OpenAI clients append /v1."""
    gateway = raw.strip().rstrip("/")
    if not gateway:
        return ""
    if gateway.endswith("/v1"):
        return gateway
    return f"{gateway}/v1"


def _origin(raw: str) -> str:
    try:
        parts = urlsplit(raw.strip())
        hostname = parts.hostname
        # .port parses and range-checks the port; malformed ports such as
        # "host:bad" or "host:99999" raise ValueError here. Treat them like
        # any other unparseable URL instead of aborting the whole renderer.
        port = parts.port
    except ValueError:
        return ""
    if parts.scheme not in {"http", "https"} or not hostname:
        return ""
    if port is None:
        port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{hostname.lower()}:{port}"


def build_models(desired: dict[str, Any]) -> dict[str, Any]:
    model = desired.get("model") if isinstance(desired.get("model"), dict) else {}
    model_id = str(model.get("model") or "").strip()
    wire = str(model.get("wire") or "").strip()
    if wire not in {"openai-completions", "openai-responses"}:
        wire = "openai-completions"
    raw_input = model.get("input")
    modalities = [item.strip() for item in raw_input if isinstance(item, str) and item.strip()] if isinstance(raw_input, list) else []
    if not modalities:
        modalities = ["text"]
    # The controller projects the catalog default into catalogContextWindow and
    # an optional per-worker override into contextWindow; the override wins.
    context_window = _as_int(model.get("contextWindow"))
    if not context_window or context_window <= 0:
        context_window = _as_int(model.get("catalogContextWindow"))
    max_tokens = _as_int(model.get("maxTokens"))
    if not max_tokens or max_tokens <= 0:
        max_tokens = DEFAULT_MAX_TOKENS
    reasoning = model.get("reasoning") if isinstance(model.get("reasoning"), bool) else False

    entry: dict[str, Any] = {
        "id": model_id,
        "name": "AgentTeams Gateway Model",
        "input": modalities,
        "reasoning": reasoning,
        "maxTokens": max_tokens,
        "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0},
    }
    if context_window and context_window > 0:
        entry["contextWindow"] = context_window
    return {
        "$schema": MODELS_SCHEMA,
        "providers": {
            PROVIDER_ID: {
                "api": wire,
                "baseUrl": normalize_gateway_url(str(model.get("gatewayUrl") or "")),
                # Literal env reference (not a credential): Pi resolves "$NAME"
                # from the process environment at request time.
                "apiKey": f"${GATEWAY_KEY_ENV}",
                "models": [entry],
            }
        },
    }


def _get_path(root: dict[str, Any], path: str) -> Any:
    cur: Any = root
    for seg in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(seg)
    return cur


def _set_path(root: dict[str, Any], path: str, value: Any) -> None:
    segs = path.split(".")
    cur = root
    for seg in segs[:-1]:
        child = cur.get(seg)
        if not isinstance(child, dict):
            child = {}
            cur[seg] = child
        cur = child
    cur[segs[-1]] = value


def _delete_path(root: dict[str, Any], path: str) -> None:
    segs = path.split(".")
    stack: list[tuple[dict[str, Any], str]] = []
    cur: Any = root
    for seg in segs[:-1]:
        if not isinstance(cur, dict) or seg not in cur:
            return
        stack.append((cur, seg))
        cur = cur[seg]
    if isinstance(cur, dict):
        cur.pop(segs[-1], None)
    # prune now-empty parent objects (section containers), never non-empty ones
    for parent, seg in reversed(stack):
        child = parent.get(seg)
        if isinstance(child, dict) and not child:
            parent.pop(seg, None)


def build_managed_settings(desired: dict[str, Any]) -> dict[str, Any]:
    """Select the managed settings.json subset from desired.pi.settings."""
    pi = desired.get("pi") if isinstance(desired.get("pi"), dict) else {}
    settings = pi.get("settings") if isinstance(pi.get("settings"), dict) else {}
    managed: dict[str, Any] = {}
    for path, spec in MANAGED_SETTINGS_PATHS.items():
        value = _get_path(settings, path)
        kind = spec if isinstance(spec, str) else spec[0]
        if kind == "tools":
            if not isinstance(value, list):
                continue
            names = [item.strip() for item in value if isinstance(item, str) and item.strip()]
            managed_path = names
        elif kind == "thinking":
            if not isinstance(value, str) or value.strip() not in THINKING_LEVELS:
                continue
            managed_path = value.strip()
        elif kind == "bool":
            if not isinstance(value, bool):
                continue
            managed_path = value
        elif kind == "int":
            number = _as_int(value)
            if number is None or number < 0:
                continue
            managed_path = number
        elif kind == "enum":
            allowed = spec[1] if not isinstance(spec, str) else set()
            if not isinstance(value, str) or value not in allowed:
                continue
            managed_path = value
        else:
            continue
        _set_path(managed, path, managed_path)
    return managed


def merge_settings(existing: dict[str, Any], managed: dict[str, Any]) -> dict[str, Any]:
    """Apply managed keys, removing stale managed leaves, preserving the rest.

    The bridge owns the top-level "packages" declaration and users/extensions
    may own other keys; neither is touched. Unknown leaves under managed
    sections (for example compaction.modelOverrides) are preserved.
    """
    merged = copy.deepcopy(existing)
    for path in MANAGED_SETTINGS_PATHS:
        _delete_path(merged, path)
    for path in MANAGED_SETTINGS_PATHS:
        value = _get_path(managed, path)
        if value is not None:
            _set_path(merged, path, copy.deepcopy(value))
    return merged

def load_settings(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"existing {path.name} is unreadable: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"existing {path.name} is not a JSON object")
    return data


def _quarantine_settings(path: Path) -> Path:
    """Move an unreadable settings.json aside so it can be recovered by hand."""
    candidate = path.with_name(path.name + ".invalid")
    suffix = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.invalid.{suffix}")
        suffix += 1
    os.replace(path, candidate)
    return candidate


def build_mcp(desired: dict[str, Any]) -> dict[str, Any]:
    model = desired.get("model") if isinstance(desired.get("model"), dict) else {}
    gateway_origin = _origin(str(model.get("gatewayUrl") or ""))
    servers: dict[str, Any] = {}
    raw_servers = desired.get("mcpServers")
    if not isinstance(raw_servers, list):
        raw_servers = []
    for item in raw_servers:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("url") or "").strip()
        if not MCP_NAME.match(name):
            _warning(f"skipping MCP server with invalid Pi name {name!r}")
            continue
        origin = _origin(url)
        if not origin:
            _warning(f"skipping MCP server {name!r} without an http(s) url")
            continue
        transport = str(item.get("transport") or "").strip().lower()
        if transport == "sse":
            _warning(f"skipping MCP server {name!r}: Pi 1.7.0 does not support the legacy sse transport")
            continue
        if transport == "stdio":
            _warning(f"skipping MCP server {name!r}: managed Pi MCP entries carry a url, not a stdio command")
            continue
        entry: dict[str, Any] = {"url": url}
        if transport in {"http", "streamable-http"}:
            entry["type"] = "http"
        headers = _mcp_headers(item.get("headers"))
        if gateway_origin and origin == gateway_origin and "Authorization" not in headers:
            headers["Authorization"] = f"Bearer ${{{GATEWAY_KEY_ENV}}}"
        if headers:
            entry["headers"] = headers
        servers[name] = entry
    return {"$schema": MCP_SCHEMA, "mcpServers": servers}


def _mcp_headers(value: Any) -> dict[str, str]:
    """Controller-supplied MCP headers (for example a bearer token for a
    gateway-fronted endpoint). Invalid names or values are skipped so one bad
    header cannot abort the whole worker startup."""
    if not isinstance(value, dict):
        return {}
    headers: dict[str, str] = {}
    for key, raw in value.items():
        name = str(key).strip()
        text = raw.strip() if isinstance(raw, str) else ""
        if not name or not text or any(ch in name for ch in "\r\n:") or any(ch in text for ch in "\r\n"):
            _warning(f"skipping invalid MCP header {name!r}")
            continue
        headers[name] = text
    return headers


def write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=str(path.parent))
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2, ensure_ascii=False)
            handle.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def render(runtime_config: Path, agent_dir: Path) -> dict[str, Any]:
    desired = load_runtime_config(runtime_config)
    models = build_models(desired)
    managed_settings = build_managed_settings(desired)
    mcp = build_mcp(desired)

    settings_path = agent_dir / "settings.json"
    try:
        existing_settings = load_settings(settings_path)
    except ValueError as exc:
        # A corrupt settings.json is worker state, not a reason to abort the
        # whole start. Preserve the bytes for recovery and regenerate from the
        # controller projection instead of leaving a raw traceback in the log.
        try:
            backup = _quarantine_settings(settings_path)
        except OSError as backup_exc:
            raise ValueError(
                f"{exc}; could not preserve it for recovery: {backup_exc}"
            ) from exc
        _warning(
            f"{exc}; preserved it at {backup.name} and regenerated settings.json"
        )
        existing_settings = None
    merged_settings = merge_settings(existing_settings or {}, managed_settings)

    write_json_atomic(agent_dir / "models.json", models)
    if existing_settings is None:
        if merged_settings:
            write_json_atomic(settings_path, merged_settings)
    elif merged_settings != existing_settings:
        write_json_atomic(settings_path, merged_settings)
    write_json_atomic(agent_dir / "mcp.json", mcp)

    model_entry = models["providers"][PROVIDER_ID]["models"][0]
    print(
        f"[pi-agent-config] model={model_entry['id']!r} wire={models['providers'][PROVIDER_ID]['api']} "
        f"contextWindow={model_entry.get('contextWindow', 'default')} maxTokens={model_entry['maxTokens']} "
        f"managedSettings={sorted(managed_settings)} mcpServers={len(mcp['mcpServers'])}",
        file=sys.stderr,
    )
    return models


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Render Pi agent configuration from runtime.yaml")
    parser.add_argument("runtime_config", help="controller-projected runtime.yaml")
    parser.add_argument("agent_dir", help="PI_CODING_AGENT_DIR to materialise")
    args = parser.parse_args(argv)
    try:
        render(Path(args.runtime_config), Path(args.agent_dir))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        print(f"[pi-agent-config] ERROR: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
