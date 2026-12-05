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
| `scripts/pi_matrix_bridge.py` | Matrix bridge: legacy DSH-shaped loop + per-room Pi RPC process pool + turn lifecycle + session mirror uplink + receipt marker handoff (design §5, W4; §6 row 5, W5) |
| `scripts/pi_rpc_client.py` | Pi RPC protocol primitives: `PiRpcProcess` (correlated command I/O, event subscribers, `wait_settled`, ordered close), `sanitize_session_id`, half-line mirror truncation (design §5.3) |
| `scripts/bridge_state.py` | Durable Matrix cursor / event dedup (structural copy of harness-deepseek, design §5.4) |
| `scripts/matrix_channel.py` | Matrix transport + event parsing (structural copy of harness-deepseek, `pi-` transaction prefix, design §5.4) |
| `plugins/teamharness/adapters/pi/` | Pi extension package (`package.json` + `extension.js` + README) — baked into `/opt/agentteams/pi-template/extensions/teamharness-pi/` at build time |
| `tests/test_health_adapter.py` | Health adapter contract tests (consumed by the health-contract CI job) |
| `tests/fake_pi.py` + `tests/test_pi_rpc_client.py` | Mock-JSONL Pi RPC protocol suite (design §9.1.1 subset; run by `make test`) |
| `tests/pi_extension_receipts_test.mjs` | Extension receipt-marker behavioral test (node:test, design §6 row 5; run by `make test`) |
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
- Gateway binding comes from `runtime.yaml` (`desired.model.{gatewayUrl,model,wire}`)
  projected into `$PI_CODING_AGENT_DIR/models.json` with the fixed
  `agentteams-gateway` provider and `$ENV` references resolved at request time
  (F6; design §4.1).

## Known skeleton limitations

- `agentteams_receipts.py serve --runtime pi` requires the L1 runtime-enum
  extension (10 → 11, design §2.2) in the AgentTeams core repo (implemented in
  branch `feat/1681-external-agent-join`); the pinned `AT_REF bb7901c`
  predates it, so build against a core ref that carries the L1 change.
- `harness_health.py --runtime pi` works today (free-string parameter).
- Matrix bridge W4 is implemented in-repo (protocol unit suite green); the
  W7 smoke suite verifies the protocol layer against the **real** pi binary
  on a host/in-image basis (3/3 PASS, 2026-12-03); the remaining
  in-container end-to-end path (built image + homeserver round-trip +
  mc mirror + receipts closure) is the next runtime-line milestone.
- The W5 worker receipt chain is implemented in-repo (bridge marker file →
  extension custom-entry commit → serve-side `scan_inputs` pi branch, design
  §6 row 5); its in-container end-to-end path is covered by the same
  runtime-line milestone.
