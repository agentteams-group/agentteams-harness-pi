# agentteams-harness-pi

AgentTeams **L3 harness image** for the **Pi** runtime
(`@earendil-works/pi-coding-agent`, pinned `PI_VERSION`). Sibling of
`agentteams-harness-deepseek` (the DSH harness image) in the same L3 family:
immutable image = Pi runtime + TeamHarness adapter + Matrix bridge contract +
mc-mirror round-trip + health contract.

Design: `03-harness-pi design (2026-12-01)` (§2.1 family placement, §3 image
contract, §4 entrypoint, §6 extension mapping, §7 health, §8 baked-in manifest,
§9 CI, §10 work items).

> **W4 bridge + W5 receipts + W7 smoke suite implemented.** The image
> layout, entrypoint, health adapter, and Pi extension are complete; the
> Matrix bridge is the per-room Pi RPC process pool
> (`scripts/pi_matrix_bridge.py` + `scripts/pi_rpc_client.py`, design §5)
> with a mock-JSONL unit suite (`tests/test_pi_rpc_client.py` +
> `tests/fake_pi.py`). Worker receipts are the three-side chain: bridge
> marker file → extension custom session entry → serve-side `scan_inputs`
> pi branch (design §6 row 5). The W7 smoke suite (`make smoke` →
> `tests/live-gate.sh`, design §9.1.3) exercises the **real** pi binary
> against an in-process mock SSE gateway: RPC full-turn, session recovery,
> and G4 half-line tolerance; it is not part of CI (no pi guarantee on the
> host) and runs in-image (`make smoke-image`) or with `PI_SMOKE_PI_BIN` set.
> The in-container end-to-end path is complete: the image boots as a
> Controller-managed Worker (`runtime: pi`), reaches `runtime.ready` on a
> real homeserver, and the controller-side package management surface
> drives `GET/POST /v1/packages{,/{install,remove,update,enable,disable}}`
> through the bridge.

## Runtime config contract

The controller-projected runtime.yaml keys and the bridge environment knobs are
documented in [docs/runtime-config.md](docs/runtime-config.md).

## Repository layout

| Path | Purpose |
|---|---|
| `Dockerfile` | Build context assembly (mc/controller/public-cli stages) + Pi npm global install + adapter bake + entrypoint wiring (design §3) |
| `versions.env` | Pins: `PI_VERSION`, `AT_REF` (AgentTeams core pin) |
| `Makefile` | `test` / `build` / `push` / `smoke` / `smoke-image` targets; image name `agentteams-harness-pi` |
| `health_adapter.py` | Harness-owned model probe (design §7; no Agent turn/Task/tool/session) |
| `pi-baked-in.json` | Baked-in manifest copied to `/opt/agentteams/pi-baked-in.json` (design §8) |
| `harness-health` wrapper | — generated inside the Dockerfile (`RUN printf`), not a repo file |
| `scripts/pi-worker-entrypoint.sh` | 15-step worker entrypoint (design §4) |
| `scripts/runtime_env.py` | Repo-local runtime-env helpers (DSH Dockerfile line-69 precedent; not in `shared/lib` at AT_REF) |
| `scripts/pi_matrix_bridge.py` | Matrix bridge: legacy DSH-shaped loop + per-room Pi RPC process pool + turn lifecycle + session mirror uplink + receipt marker handoff + per-turn native-source publication for Task create + native recovery claim before task begin (design §5, W4; §6 row 5, W5; 2026-12-07 Pi Leader + Pi worker fixes) |
| `scripts/pi_rpc_client.py` | Pi RPC protocol primitives: `PiRpcProcess` (correlated command I/O, event subscribers, `wait_settled`, ordered close), `sanitize_session_id`, half-line mirror truncation (design §5.3) |
| `scripts/bridge_state.py` | Durable Matrix cursor / event dedup (structural copy of harness-deepseek, design §5.4) |
| `scripts/matrix_channel.py` | Matrix transport + event parsing (structural copy of harness-deepseek, `pi-` transaction prefix, design §5.4) |
| `plugins/teamharness/adapters/pi/` | Pi extension package (`package.json` + `extension.js` + README) — baked into `/opt/agentteams/pi-template/extensions/teamharness-pi/` at build time |
| `tests/test_health_adapter.py` | Health adapter contract tests (consumed by the health-contract CI job) |
| `tests/fake_pi.py` + `tests/test_pi_rpc_client.py` | Mock-JSONL Pi RPC protocol suite (design §9.1.1 subset; run by `make test`) |
| `tests/test_pi_native_source.py` | Native-source publication tests: atomic per-turn file write, malformed identity fail-closed, write-before-prompt ordering, reused-process replacement, handled-disposition retraction (2026-12-07 Pi Leader fix) |
| `tests/test_pi_recovery_claim.py` | Native Task recovery claim tests: verified assignment -> claim gate, idempotent same-process claims, replacement-process generation fencing, startup recoverable sweep, claim-before-prompt ordering, fail-open logging (2026-12-07 Pi worker fix) |
| `tests/pi_extension_receipts_test.mjs` | Extension receipt-marker behavioral test (node:test, design §6 row 5; run by `make test`) |
| `tests/pi_extension_native_source_test.mjs` | Extension native-source binding tests: create gets the current Human turn's origin, model-supplied private fields are dropped, non-create stays unbound, stale/malformed sources fail closed (2026-12-07 Pi Leader fix) |
| `tests/pi_extension_role_protocol_test.mjs` | Extension role-protocol injection tests: team_leader/worker/remote_member get TEAMS.md + the matching agent prompt from the baked TeamHarness assets, idempotent append, env-role fallback, missing assets/plugin dir fail open with the runtime context intact (2026-12-07 Pi role prompt fix) |
| `tests/pi_smoke_support.py` | W7 smoke helpers (mock SSE gateway, models.json writer, pi binary discovery, session-dir encoding) |
| `tests/test_pi_rpc_smoke.py` | W7 smoke item 1: real-pi RPC full-turn against the mock gateway (design §9.1.3) |
| `tests/test_pi_session_recovery_smoke.py` | W7 smoke item 2: pre-seeded session resume by id + entry visibility (design §9.1.3) |
| `tests/test_pi_half_line_smoke.py` | W7 smoke item 3: G4 torn-final-line tolerance pin (design §9.2 G4) |
| `tests/live-gate.sh` | Real-pi smoke gate invoked by `make smoke` (design §9.2 empirical run mode; CI does not run it) |
| `.github/workflows/build-harness-pi.yml` | Build/push workflow (design §9.1) |
| `.github/workflows/health-contract.yml` | Health contract test job |

## Build

```bash
source versions.env        # PI_VERSION / AT_REF
make test                  # syntax gates + health contract unit tests
make build                 # multi-arch image (requires buildx + the AgentTeams build contexts)
make push VERSION=vX.Y.Z   # publish to ghcr.io/agentteams-group/agentteams-harness-pi
```

Multi-arch build requires the BuildKit build contexts exposed by the Makefile
(`agentteams` = full core repo at `AT_REF`, `shared` = `:shared/lib`,
`teamharness` = `:plugins/teamharness`).

## Runtime contract (design §3 env contract row)

- `PI_OFFLINE=1` (image ENV): no startup pi.dev version check, no model catalog
  refresh; `pi update` is never run by the entrypoint (F8).
- `PI_CODING_AGENT_DIR=$WORKER_HOME/.pi` is per-worker, exported by the
  entrypoint (step 10) — deliberately **not** an image ENV (F3).
- The entrypoint renders `runtime.yaml` through one path (`scripts/pi_agent_config.py`)
  into `$PI_CODING_AGENT_DIR/models.json`, `settings.json` and `mcp.json`. The
  gateway binding stays the fixed `agentteams-gateway` provider; models.json
  carries model capability metadata and the literal `$AGENTTEAMS_WORKER_GATEWAY_KEY`
  credential reference (resolved by Pi at request time, never expanded on disk).
  settings.json merges the managed Pi 1.7.0 keys while preserving the package
  declaration; mcp.json is generated from `desired.mcpServers`.

## Native source binding for Task create (Pi Leader fix, 2026-12-07)

The TeamHarness MCP server binds Task creation to the original Human Matrix
turn (`_nativeSource` = eventId/roomId/userId -> `agt task create` env). Pi has
no native in-process Task bridge (QwenPaw injects the source in its adapter
`on_acting` hook), and the Pi worker reuses long-lived per-room RPC processes:
a per-turn environment injection from the bridge would be frozen at process
spawn and stale on reused sessions, and the stdio MCP server is a child of
that process. The v1 mechanism is therefore a per-turn trusted file plus the
in-process `tool_call` hook:

1. `execute_turn` atomically writes `$TEAMHARNESS_WORKSPACE/.agentteams/pi-native-source.json`
   (`room_id`, `event_id`, `sender`) immediately **before** `prompt`. Matrix
   events are processed sequentially, so exactly one current turn exists per
   worker; every turn replaces the file, so a reused/resumed process cannot
   replay a stale origin. A handled/no-run prompt retracts it.
2. At `before_agent_start` the extension reads the file into an in-process
   current-turn value (missing/malformed identity clears it).
3. The `tool_call` hook deletes any model-supplied `_nativeSource`/`_nativeRunId`
   and, for `mcp__teamharness__task` `action=create`, injects the trusted
   value. Pi validates tool arguments before the hook and executes the
   hook-mutated object without revalidation, so the private field never
   appears in the model-facing schema and the model cannot choose the origin.

Residual boundary: the file lives in the agent-writable workspace. A model
that deliberately overwrites it via the `bash` tool could attempt to forge an
origin; the Controller still verifies the origin event, and the same
model-can-run-commands boundary already applies to the QwenPaw shell path
(`creation_command_input` binding) — the file is not a new privilege, but it is
not model-proof. Bash tool-call interception is v2 scope (G6).

## Native Task recovery claim for task begin (Pi worker fix, 2026-12-07)

The Controller fences a Worker's `task begin`/`submit` on the native
execution owner (`execution.instance_id/process_id/generation`). QwenPaw and
DSH claim the dispatched execution before the model begins; the Pi bridge only
registered its runtime start, so the execution record stayed unowned and
`mcp__teamharness__task action=begin` failed with HTTP 409
`task execution changed`.

The bridge now runs the same claim semantics through the shared
`shared/lib/task_recovery.py` `Recovery` contract
(no duplicated HTTP logic):

1. On a verified `task_assigned` coordination notification, `execute_turn`
   claims the Task **before** prompting the model:
   `POST /api/v1/tasks/{id}/execution {action: claim, instance_id, process_id}`
   with the bridge process identity. The TeamHarness MCP child inherits
   `AGENTTEAMS_PROCESS_ID`, so the model's `begin` then matches the owner
   fence.
2. At bridge startup (after runtime-start registration, before
   `report-ready`) it sweeps `GET /api/v1/tasks/recoverable` and claims every
   recoverable Task already assigned to this worker. This covers a dispatch
   made while the worker was starting/restarting.
3. Claims are idempotent for the same process (no generation bump). A
   replacement bridge process (restart) claims with the new identity; the
   Controller bumps the generation and retires the previous run, which is the
   recovery fence. Claim failures are logged and fail open: the Controller
   still rejects an unowned begin, and the Matrix turn is not replayed.

Boundary: the claim sweep establishes ownership only; re-prompting an
interrupted turn still follows Matrix delivery (the task-assigned notification)
— autonomous wake from a purely controller-side scan is a follow-up.

## TeamHarness role protocol injection (Pi role prompt fix, 2026-12-07)

TeamHarness binds a shared team contract (`prompts/team/TEAMS.md`) plus one
role contract (`prompts/agent/{leader,worker,remote-member}.md`) into the
native system prompt. QwenPaw (`_team_prompt`) and DeepSeek Harness
(`context.js`) load them from the plugin asset tree. The Pi image carries the
same tree at `/opt/agentteams/plugins/teamharness/prompts/` (teamharness build
context), but the extension only injected the runtime team/member scalars, so a
Pi Worker/Leader model did not know the Task begin/verify/submit obligations
and explored framework source instead.

`session_start` now loads `TEAMS.md` + the role prompt matching `member.role`
(leader variants -> `leader.md`, worker/standalone -> `worker.md`, remote ->
`remote-member.md`; manager is not a supported Pi runtime role and stays
unbound), and `before_agent_start` appends them as a
`# TeamHarness Role Protocol` block together with the runtime context. The two
blocks are independently idempotent: a resumed process upgraded to a new image
gets the role protocol without duplicating the runtime context. Missing plugin
assets or an unset `AGENTTEAMS_PLUGIN_DIR` fail open (no crash; pre-fix prompt
remains).

The role block also carries a short Pi adapter note (`# Pi MCP Task Surface`)
that maps the generic Task protocol onto this runtime's MCP tool names and
states the review-before-accept contract the managed task service enforces
(`taskflow` `review_task` then `task` `accept` with the exact submissionId; a
worker calls `begin` then `submit`). Without that mapping the shipped role
prompts speak of native tools/skills the Pi runtime does not expose, and a
model falls back to reading framework source.

This is the Pi analogue of the QwenPaw/DSH prompt binding; it is what makes the
standard `task` / `taskflow` MCP actions discoverable as obligations instead of
an invitation to read the framework sources. No Dockerfile change is needed:
the asset tree is already part of the teamharness build context copied into
the image.

## Known limitations and resolved skeleton items

- `agentteams_receipts.py serve --runtime pi` is supported by the pinned
  `AT_REF`: the L1 runtime enum includes `pi`, and `task_coordination.py`
  carries the `metadata_json` overlay (asserted at image build time).
  Re-check both when bumping the pin.
- `harness_health.py --runtime pi` works today (free-string parameter).
- Matrix bridge W4 and the W5 worker receipt chain are implemented in-repo
  (protocol unit suite green), and the in-container end-to-end path (built
  image + homeserver round-trip + mc mirror + receipts closure) is complete.
  The W7 smoke suite verifies the protocol layer against the **real** pi binary
  on a host/in-image basis (3/3 PASS, 2026-12-03).
