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
- No `settings.json` in v1: with constant `--no-approve` (D8) there is no
  `defaultProjectTrust` consumption scenario (design §6).

## Development

```bash
node --check extension.js   # ESM syntax gate used by the Dockerfile
```

Behavioral tests (`tests/pi_extension_receipts_test.mjs`, run by the repo
`make test`): import the factory with a fake `pi` object, write marker
files into a temporary workspace, fire `before_agent_start`, and assert the
custom-entry commit / malformed drop / no-pending no-op; a second case
re-fires `session_start` + `before_agent_start` with a runtime.yaml to assert
the team-context prompt injection.
