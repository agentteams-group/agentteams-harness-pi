# agentteams-teamharness-pi

TeamHarness adapter for the **Pi** runtime (`@earendil-works/pi-coding-agent`).
State: W2 skeleton + W5 receipts consumption; the design is 03-harness-pi
design (2026-12-01) §6 and §11.

This is a **Pi extension package**: Pi auto-discovers it from
`<agentDir>/extensions/teamharness-pi/` (the agentDir is the per-worker
`$PI_CODING_AGENT_DIR` prepared from `/opt/agentteams/pi-template/` by the
entrypoint step 10). The manifest key is `"pi": { "extensions": ["./extension.js"] }`
— see `pi-manifest.ts` RESOURCE_FIELDS in SC/pi.

## What extension.js does

| Design §6 row | Implementation in `extension.js` | Pi 1.7.0 API anchor |
|---|---|---|
| startup event reads `TEAMHARNESS_RUNTIME_CONFIG` | `pi.on("session_start")` re-reads `team.name` + `member.*` scalars on every session start (startup/resume/reload all re-project) | `SessionStartEvent`, types.ts:779-786 |
| team/role/room context into the system prompt ("extension append > default") | `pi.on("before_agent_start")` appends to `event.systemPromptOptions.appendSystemPrompt` (idempotent against double-append) | system-prompt.ts; types.ts:963-966 |
| receipts / task handoff markers | `before_agent_start` consumes the bridge's marker files (`$TEAMHARNESS_WORKSPACE/.agentteams/pi-receipt-pending/*.json`, one per Matrix event) and commits each as `pi.appendEntry("teamharness_receipt", {room_id, event_id})` — a custom session entry, not sent to the LLM; malformed identities are dropped. The serve-side `scan_inputs` pi branch reads the entries back into Matrix receipts (design §6 row 5, W5) | types.ts:1804; session-manager.ts:128-132 |
| MCP server mount | `pi.registerMcpServer("teamharness", {type: "stdio", command: TEAMHARNESS_PYTHON, args: [${AGENTTEAMS_PLUGIN_DIR}/mcp/server.py], env})` at factory start, `AGENTTEAMS_*`/`TEAMHARNESS_*` env passthrough; tools surface as `mcp__teamharness__<tool>` | types.ts:1951; packages/mcp/src/config-schema.ts, naming.ts:23 |
| native source binding (Task create; 2026-12-07 Pi Leader fix) | `before_agent_start` reads `$TEAMHARNESS_WORKSPACE/.agentteams/pi-native-source.json` (bridge-written before every prompt, atomically replaced) into an in-process current-turn value; the `tool_call` hook drops model-supplied `_nativeSource`/`_nativeRunId` and injects `{eventId, roomId, userId}` into `mcp__teamharness__task` action=create. Missing/malformed identity stays unbound (fail closed). This is the QwenPaw `on_acting` equivalent for a runtime without an in-process Task bridge; per-turn process env would be stale because the per-room Pi RPC process and its stdio MCP server are long-lived | `ToolCallEventResult` doc: "to modify arguments, mutate `event.input` in place"; packages/agent/src/agent-loop.ts `prepareToolCall` -> `executePreparedToolCall` (validated pre-hook, mutated args executed) |
| role protocol injection (Task begin/verify/submit; 2026-12-07 Pi role prompt fix) | `session_start` reads `$AGENTTEAMS_PLUGIN_DIR/prompts/team/TEAMS.md` plus `prompts/agent/<role>.md` (leader variants -> leader.md, worker/standalone -> worker.md, remote -> remote-member.md) and `before_agent_start` appends them to `appendSystemPrompt` as the `# TeamHarness Role Protocol` block, independently idempotent from the runtime-context block. Mirrors QwenPaw `_team_prompt` / DSH `context.js`. A short `# Pi MCP Task Surface` adapter note follows the role prompt: it maps the generic Task protocol onto `mcp__teamharness__task` / `taskflow`, states the review-before-accept contract (review_task then accept with the exact submissionId) and the worker begin/submit sequence; missing assets or unset plugin dir fail open. Fixes the Pi model exploring framework source instead of knowing its Task obligations | qwenpaw/adapters/teamharness/plugin.py `_team_prompt`; deepseek-harness adapter `context.js` `rolePromptName` |
| tool gating (design §11 D7, v1 minimal = workspace write boundary) | `pi.on("tool_call")` blocks `write`/`edit` whose `path` resolves outside `$TEAMHARNESS_WORKSPACE` | `ToolCallEventResult {block, reason}`, types.ts:1483 |

## Design text vs actual API (noted in comments)

- The design "startup event" is the real `session_start` event (reason `startup`).
- The design "extension append > default" precedence is the
  `appendSystemPrompt` option mutation, per `examples/extensions/prompt-customizer.ts`.
- `pi install <local tgz>` from design §3 line 87 does not exist in Pi 1.7.0
  (`package-manager.ts` `parseSource()` only accepts npm/git/http(s)/ssh sources;
  a local path is only *registered* with a settings.json-relative path that
  breaks when the agentDir moves). The image therefore bakes the package into
  the template agentDir `extensions/` directory instead (Dockerfile layer
  "Pi adapter package bake"); the two files are `cmp`-checked against the repo
  source and `node --check`ed at build time.

## v1 boundaries (deliberate)

- No npm dependencies inside the package: the extension directory gets no
  `npm install` from Pi, so `extension.js` uses only `node:` builtins and a
  line-based parse of the `team:`/`member:` scalar blocks (the
  `team.members` list is skipped).
- Tool gating is path-checked on `write`/`edit` only. Bash command content is
  **not** parsed (G6/v2), and symlink targets are not resolved (documented
  boundary).
- `--no-approve` only disables project-local trust/resources; the user-level
  `$PI_CODING_AGENT_DIR/settings.json` and `mcp.json` are still consumed. The
  entrypoint materialises the managed settings/mcp surfaces (v8) through
  `scripts/pi_agent_config.py` while preserving the bridge-owned `packages`
  declaration.

## Development

```bash
node --check extension.js   # ESM syntax gate used by the Dockerfile
```

Behavioral tests (`tests/pi_extension_receipts_test.mjs` and
`tests/pi_extension_native_source_test.mjs`, run by the repo `make test`):
import the factory with a fake `pi` object, write marker/source
files into a temporary workspace, fire `before_agent_start`, and assert the
custom-entry commit / malformed drop / no-pending no-op; a second case
re-fires `session_start` + `before_agent_start` with a runtime.yaml to assert
the team-context prompt injection. The native-source cases assert that create
gets the current turn's origin, model-forged private fields are dropped,
non-create calls never carry a binding, a missing/malformed file fails closed,
and a reused process sees each turn's source replace the previous one.