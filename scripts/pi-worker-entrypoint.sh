#!/bin/bash
# agentteams-pi-worker entrypoint.
#
# Design: 03-harness-pi design (2026-12-01) §4, 15 steps. Skeleton shape follows
# SC/harness-deepseek/scripts/deepseek-harness-worker-entrypoint.sh; Pi-specific
# steps are marked [Pi].
#
# Log prefix convention: [agentteams-pi-worker] (DSH analog: [agentteams-dsh-worker]).

# Step 1 (design §4 step 1): supervisor re-exec guard. Must run before pipefail so
# the supervisor log capture sees this pass.
if [ "${AGENTTEAMS_LOG_CAPTURED:-}" != "1" ]; then
    exec python3 "${AGENTTEAMS_LOG_LIB_DIR:-/opt/agentteams/scripts/lib}/runtime_supervisor.py" --runtime pi -- bash "$0" "$@"
fi

# Step 2 (design §4 step 2): observability bootstrap (status.json / boot_id surface
# consumed by the harness-health readiness probe).
python3 "${AGENTTEAMS_LOG_LIB_DIR:-/opt/agentteams/scripts/lib}/runtime_observability.py" bootstrap

set -euo pipefail

# Step 3 [Pi] (design §4 step 3): E2EE single veto — Pi has no Matrix E2EE support
# (D5 two-layer defense, entrypoint layer).
if [ "${AGENTTEAMS_MATRIX_E2EE:-0}" = "1" ] || [ "${AGENTTEAMS_MATRIX_E2EE:-0}" = "true" ]; then
    echo "[agentteams-pi-worker] ERROR: Pi does not support Matrix E2EE; unset AGENTTEAMS_MATRIX_E2EE or choose another runtime" >&2
    exit 1
fi

# Step 4 (design §4 step 4): credential two-choice. The Controller-issued gateway key
# wins; otherwise the native key PI_NATIVE_KEY. Empty && no Controller URL -> fail closed.
PI_GATEWAY_KEY="${AGENTTEAMS_WORKER_GATEWAY_KEY:-${PI_NATIVE_KEY:-}}"
if [ -z "${PI_GATEWAY_KEY}" ] && [ -z "${AGENTTEAMS_CONTROLLER_URL:-}" ]; then
    echo "[agentteams-pi-worker] ERROR: no LLM credential available; set AGENTTEAMS_WORKER_GATEWAY_KEY or PI_NATIVE_KEY" >&2
    exit 1
fi

source /opt/agentteams/scripts/lib/agentteams-env.sh

# Step 6 (design §4 step 6): worker variable resolution (DSH shape).
WORKER_NAME="${AGENTTEAMS_WORKER_NAME:?AGENTTEAMS_WORKER_NAME is required}"
WORKER_HOME="${AGENTTEAMS_WORKER_HOME:-/root/agentteams-fs/agents/${WORKER_NAME}}"
RUNTIME_DIR="${WORKER_HOME}/runtime"
RUNTIME_CONFIG="${RUNTIME_DIR}/runtime.yaml"
REMOTE_WORKER="${AGENTTEAMS_STORAGE_PREFIX%/}/agents/${WORKER_NAME}"
# mc resolves its alias configuration from $HOME/.mc. Step 7 may create an
# alias (self-hosted storage branch) and step 9 onward reads it back, so both
# sides must run under the same HOME before any mc invocation.
export HOME="${WORKER_HOME}"

log() {
    echo "[agentteams-pi-worker $(date "+%Y-%m-%d %H:%M:%S")] $1"
}

# Step 7 (design §4 step 7): object-storage credentials (controller-issued vs
# self-hosted mc alias).
if ensure_mc_credentials && agentteams_mc_host_configured; then
    log "Using controller-issued storage credentials"
else
    if [ "${AGENTTEAMS_STORAGE_PROVIDER:-minio}" = "oss" ]; then
        log "ERROR: OSS storage credentials are unavailable"
        exit 1
    fi
    mc alias set "${AGENTTEAMS_STORAGE_ALIAS}" \
        "${AGENTTEAMS_FS_ENDPOINT:?AGENTTEAMS_FS_ENDPOINT is required}" \
        "${AGENTTEAMS_FS_ACCESS_KEY:?AGENTTEAMS_FS_ACCESS_KEY is required}" \
        "${AGENTTEAMS_FS_SECRET_KEY:?AGENTTEAMS_FS_SECRET_KEY is required}" >/dev/null
fi

# Step 8 [Pi] (design §4 step 8, F4/D6): fixed shared workspace cwd for every room
# process; it must exist before the first pi --mode rpc launch (Pi exits(1) when the
# non-interactive stored cwd is missing). Also lay down the per-worker agentDir.
PI_AGENT_DIR="${WORKER_HOME}/.pi"
mkdir -p "${WORKER_HOME}" "${RUNTIME_DIR}" "${WORKER_HOME}/workspace" "${PI_AGENT_DIR}/sessions"
export HOME="${WORKER_HOME}"
export TEAMHARNESS_RUNTIME_CONFIG="${RUNTIME_CONFIG}"
export TEAMHARNESS_WORKSPACE="${WORKER_HOME}/workspace"
export TEAMHARNESS_SHARED_DIR="${WORKER_HOME}/shared"
export TEAMHARNESS_PYTHON="${TEAMHARNESS_PYTHON:-/opt/venv/agentteams/bin/python3}"
export AGENTTEAMS_PLUGIN_DIR="/opt/agentteams/plugins/teamharness"
export AGENTTEAMS_MATRIX_USER_ID="@${WORKER_NAME}:${AGENTTEAMS_MATRIX_DOMAIN}"

# Step 9 (design §4 step 9): pull the Controller-projected runtime state (DSH loop
# shape; runtime_env.py validate gates the download).
log "Pulling controller-projected runtime state"
RETRY=0
RUNTIME_DOWNLOAD="${RUNTIME_CONFIG}.download"
until mc mirror "${REMOTE_WORKER}/runtime/" "${RUNTIME_DIR}/" --overwrite --exclude "runtime.yaml" >/dev/null 2>&1 \
    && (umask 077; mc cat "${REMOTE_WORKER}/runtime/runtime.yaml" > "${RUNTIME_DOWNLOAD}") \
    && "${TEAMHARNESS_PYTHON}" /opt/agentteams/scripts/runtime_env.py validate "${RUNTIME_DOWNLOAD}"; do
    RETRY=$((RETRY + 1))
    if [ "${RETRY}" -ge 12 ]; then
        rm -f "${RUNTIME_DOWNLOAD}"
        log "ERROR: runtime state is unavailable after ${RETRY} attempts"
        exit 1
    fi
    sleep 5
done
mv -f "${RUNTIME_DOWNLOAD}" "${RUNTIME_CONFIG}"

# Step 10 [Pi] (design §4 step 10 + §4.1): prepare the per-worker agentDir
# ($PI_CODING_AGENT_DIR) from the template baked at build time (extensions/
# teamharness-pi) plus a models.json bound to the AgentTeams gateway provider.
cp -a /opt/agentteams/pi-template/. "${PI_AGENT_DIR}/"
export PI_CODING_AGENT_DIR="${PI_AGENT_DIR}"
# F8: never consult pi.dev for the startup version check or model catalog refresh.
export PI_OFFLINE=1

PI_PROJECTION="$("${TEAMHARNESS_PYTHON}" - "${RUNTIME_CONFIG}" <<PY
import sys
from pathlib import Path

sys.path.insert(0, "/opt/agentteams/scripts")
from runtime_env import _unquote, desired_model

record = Path(sys.argv[1])
model, gateway = desired_model(record)
wire = ""
in_desired = False
in_model = False
for raw in record.read_text(encoding="utf-8").splitlines():
    if raw == "desired:":
        in_desired, in_model = True, False
        continue
    if in_desired and raw and not raw.startswith(" "):
        break
    if not in_desired:
        continue
    if raw == "  model:":
        in_model = True
        continue
    if in_model and raw.startswith("  ") and not raw.startswith("    "):
        in_model = False
    if not in_model or not raw.startswith("    "):
        continue
    key, separator, value = raw.strip().partition(":")
    if separator and key == "wire":
        wire = _unquote(value)
print(model)
print(gateway)
print(wire)
PY
)"
PI_PROJECTED_MODEL="$(printf "%s\n" "${PI_PROJECTION}" | sed -n 1p)"
PI_GATEWAY_URL="$(printf "%s\n" "${PI_PROJECTION}" | sed -n 2p)"
PI_MODEL_WIRE="$(printf "%s\n" "${PI_PROJECTION}" | sed -n 3p)"

# The OpenAI SDK appends "/chat/completions" to models.json baseUrl, while the
# AgentTeams gateway convention is a bare host:port AIGatewayURL that consumers
# extend with "/v1" (the controller generator.go does this for the other
# runtimes' models.json). Normalize here so the pi provider base URL hits the
# OpenAI-compatible route (2026-12-03 roundtrip failure: bare URL produced
# POST /chat/completions on a gateway that only serves /v1/*).
case "${PI_GATEWAY_URL}" in
    */v1) : ;;
    *) PI_GATEWAY_URL="${PI_GATEWAY_URL%/}/v1" ;;
esac

# Gateway environment for the models.json $ENV references (design §4 step 10; the
# process environment must be in place because Pi interpolates $NAME refs at
# request time, all-or-nothing). Normalizing the two-choice credential into
# AGENTTEAMS_WORKER_GATEWAY_KEY mirrors the DSH DEEPSEEK_API_KEY normalization so the
# template reference always resolves.
export AGENTTEAMS_GATEWAY_URL="${PI_GATEWAY_URL}"
export AGENTTEAMS_WORKER_GATEWAY_KEY="${PI_GATEWAY_KEY}"

# Wire -> models.json api (design §7 point 3: models.json v1 uses the first two wires;
# anything else falls back to the D2 default).
PI_MODEL_API="${PI_MODEL_WIRE:-openai-completions}"
case "${PI_MODEL_API}" in
    openai-completions|openai-responses) ;;
    *) PI_MODEL_API="openai-completions" ;;
esac

# models.json (design §4.1 template; the top-level "providers" key is REQUIRED — Pi
# 1.7.0 refuses to start without it). Note: design §4 step 10 also mentions a
# settings.json (defaultProjectTrust), but design §6 closes it: under constant
# --no-approve there is no consumption scenario, so v1 ships no settings.json.
cat > "${PI_AGENT_DIR}/models.json" <<MODELS_EOF
{
  "\$schema": "https://pi.dev/schemas/models.schema.json",
  "providers": {
    "agentteams-gateway": {
      "api": "${PI_MODEL_API}",
      "baseUrl": "$AGENTTEAMS_GATEWAY_URL",
      "apiKey": "$AGENTTEAMS_WORKER_GATEWAY_KEY",
      "models": [
        {
          "id": "${PI_PROJECTED_MODEL}",
          "name": "AgentTeams Gateway Model",
          "input": ["text"],
          "reasoning": false,
          "cost": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0}
        }
      ]
    }
  }
}
MODELS_EOF

# Step 11 (design §4 step 11, DSH shape): resolve the model name for the room process
# --model flag; the runtime.yaml projection wins, fallback keeps the DSH default face.
# (If runtime.yaml projects no model, models.json carries an empty id and the gateway
# model is unavailable; the W4 bridge surfaces that condition.)
TEAMHARNESS_PI_MODEL="$("${TEAMHARNESS_PYTHON}" /opt/agentteams/scripts/runtime_env.py model "${RUNTIME_CONFIG}" "${TEAMHARNESS_PI_MODEL:-deepseek-v4-flash}")"
export TEAMHARNESS_PI_MODEL

# Step 12 [Pi] (design §4 step 12): session recovery from remote object storage.
# Remote prefix .pi-sessions/ maps onto the Pi default session layout
# <agentDir>/sessions/--<encoded-cwd>--/ (no --session-dir; design §5.1). The
# strict/best-effort condition branches verbatim from DSH (task_recovery enabled
# && matrix-bridge-state.json holds a ready room).
if PYTHONPATH=/opt/agentteams/scripts/lib "${TEAMHARNESS_PYTHON}" -c "from task_recovery import enabled; raise SystemExit(not enabled())" && jq -e "any((.rooms // {})[]; .ready == true)" "${RUNTIME_DIR}/matrix-bridge-state.json" >/dev/null 2>&1; then
    log "Restoring required Pi sessions"
    RETRY=0
    until mc mirror "${REMOTE_WORKER}/.pi-sessions/" "${PI_AGENT_DIR}/sessions/" --overwrite >/dev/null 2>&1; do
        RETRY=$((RETRY + 1))
        if [ "${RETRY}" -ge 12 ]; then
            log "ERROR: persisted Pi sessions are unavailable after ${RETRY} attempts"
            exit 1
        fi
        sleep 5
    done
else
    mc mirror "${REMOTE_WORKER}/.pi-sessions/" "${PI_AGENT_DIR}/sessions/" --overwrite >/dev/null 2>&1 || true
fi

# Step 13 (design §4 step 13): receipts service.
# The bridge marks each Matrix event handed to Pi with a file under
# $WORKSPACE/.agentteams/pi-receipt-pending/; the in-process extension commits
# it as a custom session entry at turn start (design §6 row 5) and the
# scan_inputs pi branch re-reads the entries from $PI_CODING_AGENT_DIR/sessions/
# (exported above for this process).
python3 /opt/agentteams/scripts/lib/agentteams_receipts.py serve --runtime pi --workspace "${WORKER_HOME}" &

# Step 14 (design §4 step 14): health sidecar (DSH guard shape).
if [ -n "${AGENTTEAMS_STORAGE_PREFIX:-}" ]; then
    python3 /opt/agentteams/scripts/lib/harness_health.py --runtime pi --member "${AGENTTEAMS_WORKER_NAME}" --parent "$$" &
fi

# Step 15 (design §4 step 15): hand over to the Matrix bridge (W4 implemented:
# legacy DSH-shaped loop + per-room Pi RPC process pool, design §5).
# Python puts the script directory first on sys.path, so the bridge's sibling
# imports (bridge_state / matrix_channel / pi_rpc_client) resolve from
# /opt/agentteams/scripts; PYTHONPATH carries the shared/lib surface.
export PYTHONPATH="/opt/agentteams/scripts/lib${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 /opt/agentteams/scripts/pi_matrix_bridge.py
