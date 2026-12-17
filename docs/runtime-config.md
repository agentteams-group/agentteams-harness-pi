# runtime.yaml contract (AT ⇄ Pi image)

The controller projects `runtime.yaml` into the worker storage tree at
`agents/<worker>/runtime/runtime.yaml` (and re-projects it on reconcile). The
Pi harness consumes only these keys; everything else in the document belongs to
other runtimes or to the controller.

| Key | Consumer | Effect | Timing |
|---|---|---|---|
| `desired.model.model` | `scripts/pi_agent_config.py` (`.pi/models.json`); `scripts/runtime_env.py model` (`TEAMHARNESS_PI_MODEL`) | model id written into `.pi/models.json`; the entrypoint also exports `TEAMHARNESS_PI_MODEL` from the same key | container start |
| `desired.model.gatewayUrl` | same | provider `baseUrl` in `.pi/models.json` (with `/v1` appended when absent) | container start |
| `desired.model.wire` | same | `models.json` `api` family: `openai-completions` (default) or `openai-responses` | container start |
| `desired.model.input` | same | `models.json` model `input` modalities (controller model catalog) | container start |
| `desired.model.contextWindow` | same | optional per-worker override of the model context window | container start |
| `desired.model.catalogContextWindow` | same | catalog-default context window used when no override is set | container start |
| `desired.model.maxTokens` | same | `models.json` `maxTokens` output budget (default 16384) | container start |
| `desired.model.reasoning` | same | `models.json` `reasoning` capability flag (default false) | container start |
| `desired.pi.settings.*` | same | managed `settings.json` keys: `defaultTools`, `defaultThinkingLevel`, `compaction.{enabled,reserveTokens,keepRecentTokens}`, `retry.{enabled,maxRetries,baseDelayMs}` | container start |
| `desired.mcpServers` | same | `.pi/mcp.json` `mcpServers` (gateway-origin entries get `Authorization: Bearer ${AGENTTEAMS_WORKER_GATEWAY_KEY}`) | container start |
| `desired.pi.{maxRoomProcesses,idleReapMinutes,turnTimeoutSeconds,mirrorIntervalSeconds}` | `scripts/pi_matrix_bridge.py` | bridge runtime limits | container start |
| `desired.pi.packageOpTimeoutSeconds` | bridge env `AGENTTEAMS_PI_PACKAGE_OP_TIMEOUT_SECONDS` | package operation timeout | container start |
| `packagePolicy.allowedSources` | `scripts/pi_matrix_bridge.py` | allowlist for package install/enable sources | next request |

The model id stays a Worker field (`PUT /api/v1/workers/{name}`) in
AgentTeams; the unified model selector picks the provider/model. The controller
runtime config surface (`/api/members/{name}/config`) declares the Pi-native
settings/mcp/model-capability keys above; every write applies on worker
restart.

`scripts/pi_agent_config.py` is the single materialisation path for all three
agentDir files. It writes atomic 0600 JSON, preserves the bridge-owned
`settings.json` `packages` declaration and unknown keys, removes stale managed
settings keys, and writes the gateway credential only as the environment
reference `"$AGENTTEAMS_WORKER_GATEWAY_KEY"` (models.json) or
`"Bearer ${AGENTTEAMS_WORKER_GATEWAY_KEY}"` (mcp.json). It never calls the
network and never prints credential values.

## Environment knobs

The bridge reads these process environment variables (AgentTeams projects them
from the Worker spec env; defaults in parentheses):

| Variable | Default | Meaning |
|---|---|---|
| `AGENTTEAMS_PI_MAX_ROOM_PROCESSES` | 16 | soft cap on the per-room Pi RPC pool (LRU reaps idle processes) |
| `AGENTTEAMS_PI_IDLE_REAP_MINUTES` | 30 | idle minutes before a room process is reaped |
| `AGENTTEAMS_PI_TURN_TIMEOUT_SECONDS` | 1800 | per-turn settle timeout (minimum 60) |
| `AGENTTEAMS_PI_MIRROR_INTERVAL_SECONDS` | 60 | workspace mirror interval (minimum 5) |
| `AGENTTEAMS_PI_PACKAGE_OP_TIMEOUT_SECONDS` | 600 | package install/update/remove command timeout |
| `AGENTTEAMS_MATRIX_ATTACHMENT_MAX_BYTES` | 25 MiB | inbound attachment materialisation cap |
| `AGENTTEAMS_MATRIX_EVENT_MAX_ATTEMPTS` | 3 | Matrix event retry attempts |
| `AGENTTEAMS_MATRIX_RETRY_BASE_SECONDS` | 2 | retry backoff base |

## Package channel

The controller drives `GET /v1/packages` and
`POST /v1/packages/{install,remove,update,enable,disable}` through the bridge.
`settings.json` `packages` is the declaration store; enable/disable only edits
that array and never deletes package files.
