// TeamHarness Pi adapter extension (agentteams-teamharness-pi).
//
// Design: 03-harness-pi design (2026-12-01) §6 mapping table, row by row.
// Design text vs Pi 1.7.0 actual API (verified against SC/pi source):
// - The design "startup event" is the `session_start` event with reason
//   "startup" (types.ts:781 SessionStartEvent; there is no event named
//   "startup" in the API).
// - The "extension append > default" system prompt precedence maps to the
//   `before_agent_start` handler mutating
//   `event.systemPromptOptions.appendSystemPrompt` (types.ts:963-966,
//   system-prompt.ts "Text appended from user configuration before project
//   context, skills, and cwd").
// - The MCP mount is `pi.registerMcpServer(name, config)` (types.ts:1951);
//   the stdio config shape is {type, command, args, env} (packages/mcp/src/
//   config-schema.ts mcpStdioServerProperties). Tools surface as
//   mcp__teamharness__<tool> (packages/mcp/src/naming.ts).
// - Receipt markers persist as custom session entries via
//   `pi.appendEntry(customType, data)` (types.ts:1804; "not sent to LLM").
//   The W4 bridge leaves one marker file per Matrix event in
//   $TEAMHARNESS_WORKSPACE/.agentteams/pi-receipt-pending/; the
//   before_agent_start handler consumes every file and appends the marker
//   as a custom entry (design section 6 row 5). `serve --runtime pi` scans
//   the entries back into Matrix receipts
//   (agentteams_receipts.scan_inputs pi branch).
// - Tool gating (design §11 D7, v1 minimal = workspace write boundary) is the
//   `tool_call` handler returning {block, reason} (ToolCallEventResult,
//   types.ts:1483). "Ask" semantics stay v2 per design G6.
import { readdirSync, readFileSync, unlinkSync } from "node:fs";
import { isAbsolute, join, resolve } from "node:path";

const log = (message) => {
  try {
    process.stderr.write(`[teamharness-pi] ${message}\n`);
  } catch {
    // stderr must never crash the host process
  }
};

let teamContext = "";

// Minimal line-based parse of the top-level team:/member: scalar blocks of
// runtime.yaml (same no-YAML-dependency strategy as
// scripts/runtime_env.py desired_model(); the package directory in
// <agentDir>/extensions/ gets no npm dependency install from Pi). List items
// (team.members) are intentionally skipped in v1.
function loadRuntimeContext() {
  const configPath = process.env.TEAMHARNESS_RUNTIME_CONFIG;
  if (!configPath) {
    log("TEAMHARNESS_RUNTIME_CONFIG unset; no team context injected");
    return "";
  }
  let text;
  try {
    text = readFileSync(configPath, "utf8");
  } catch (error) {
    log(`runtime config unreadable at ${configPath}: ${error.message}`);
    return "";
  }
  const scalars = {};
  let section = "";
  for (const raw of text.split("\n")) {
    if (raw === "team:" || raw === "member:") {
      section = raw.slice(0, -1);
      continue;
    }
    if (section && raw.length > 0 && !raw.startsWith(" ") && !raw.startsWith("\t") && !raw.startsWith("#")) {
      section = "";
      continue;
    }
    if (!section || !raw.startsWith("  ") || raw.startsWith("    ") || raw.trimStart().startsWith("- ")) {
      continue;
    }
    const index = raw.trim().indexOf(":");
    if (index <= 0) continue;
    const key = raw.trim().slice(0, index);
    let value = raw.trim().slice(index + 1).trim();
    if ((value.startsWith("'") && value.endsWith("'")) || (value.startsWith('"') && value.endsWith('"'))) {
      value = value.slice(1, -1);
    }
    if (value) scalars[`${section}.${key}`] = value;
  }
  const lines = [];
  if (scalars["team.name"]) lines.push(`team.name: ${scalars["team.name"]}`);
  for (const field of ["name", "runtimeName", "role", "matrixUserId", "personalRoomId"]) {
    const value = scalars[`member.${field}`];
    if (value) lines.push(`member.${field}: ${value}`);
  }
  if (lines.length === 0) {
    log("runtime config has no team/member scalars; no team context injected");
    return "";
  }
  return [
    "# TeamHarness Runtime Context",
    "",
    ...lines,
    "",
    "# Matrix File Exchange",
    "",
    "Files received from Matrix arrive in the workspace `inbox/` directory.",
    "Write deliverables for the room under the workspace `outbox/` directory;",
    "the bridge delivers outbox files to the same Matrix room after the",
    "turn settles.",
  ].join("\n");
}

// design section 6 row 5: consume every pending receipt marker file left by
// the bridge (one file per Matrix event, $WORKSPACE/.agentteams/
// pi-receipt-pending/) and persist each as a custom session entry. The
// entry carries the Matrix event identity the Pi process cannot know on its
// own; serve --runtime pi re-reads the entries from the session files
// ($PI_CODING_AGENT_DIR/sessions/*.jsonl) and enqueues the Matrix receipts.
// Malformed files are dropped without an entry; an unreadable file stays
// for the next turn's consumption attempt.
function consumeReceiptMarkers(pi) {
  const workspace = process.env.TEAMHARNESS_WORKSPACE;
  if (!workspace) return;
  const pendingDir = join(workspace, ".agentteams", "pi-receipt-pending");
  let names = [];
  try {
    names = readdirSync(pendingDir);
  } catch {
    return;
  }
  for (const name of names) {
    if (!name.endsWith(".json")) continue;
    const markerPath = join(pendingDir, name);
    let data = {};
    try {
      data = JSON.parse(readFileSync(markerPath, "utf8"));
    } catch {
      try { unlinkSync(markerPath); } catch { /* unparseable; drop it */ }
      continue;
    }
    const room = typeof data.room_id === "string" ? data.room_id : "";
    const event = typeof data.event_id === "string" ? data.event_id : "";
    if (!room.startsWith("!") || !event.startsWith("$")) {
      log(`skipped receipt marker with malformed identity: ${name}`);
      try { unlinkSync(markerPath); } catch { /* malformed identity; drop it */ }
      continue;
    }
    try {
      pi.appendEntry("teamharness_receipt", { room_id: room, event_id: event });
      log(`committed receipt marker ${name} as custom entry`);
    } catch (error) {
      log(`receipt marker append failed: ${error instanceof Error ? error.message : String(error)}`);
    }
    try { unlinkSync(markerPath); } catch { /* consumed entry wins */ }
  }
}

export default function (pi) {
  // design §6 row 2: read TEAMHARNESS_RUNTIME_CONFIG at session start and carry
  // team/role/room context into the system prompt. Re-read on every session_start
  // (cheap and idempotent) so a resumed room process (reason "resume") carries
  // the current projection too.
  pi.on("session_start", (event) => {
    teamContext = loadRuntimeContext();
    log(`session_start (${event.reason}): team context ${teamContext ? "loaded" : "absent"}`);
  });

  // design §6 row 2 + "extension append > default" precedence.
  pi.on("before_agent_start", (event) => {
    consumeReceiptMarkers(pi);
    if (!teamContext) return;
    const options = event.systemPromptOptions;
    if (options.appendSystemPrompt.includes("TeamHarness Runtime Context")) return;
    options.appendSystemPrompt = options.appendSystemPrompt
      ? `${options.appendSystemPrompt}\n\n${teamContext}`
      : teamContext;
  });

  // design §6 row 4: mount the TeamHarness stdio MCP server (mcp/server.py,
  // runtime-agnostic AGENTTEAMS_* env contract) from the baked shared plugin
  // directory at process start.
  const pluginDir = process.env.AGENTTEAMS_PLUGIN_DIR;
  if (pluginDir) {
    const env = {};
    for (const [name, value] of Object.entries(process.env)) {
      if ((name.startsWith("AGENTTEAMS_") || name.startsWith("TEAMHARNESS_")) && typeof value === "string") {
        // Pi resolves MCP server env values with its config-value syntax, where a
        // leading "!" marks a shell command (packages/coding-agent/src/core/
        // resolve-config-value.ts: parseConfigValueReference). Matrix room IDs
        // start with "!", so prefix them with the documented dollar-bang escape
        // to keep the literal room ID (2026-12-03 roundtrip failure: env
        // AGENTTEAMS_WORKER_ROOM_ID failed resolution and the teamharness MCP
        // server never started).
        env[name] = value.startsWith("!") ? "$!" + value.slice(1) : value;
      }
    }
    pi.registerMcpServer("teamharness", {
      type: "stdio",
      command: process.env.TEAMHARNESS_PYTHON || "/opt/venv/agentteams/bin/python3",
      args: [`${pluginDir}/mcp/server.py`],
      env,
    });
    log("registered TeamHarness stdio MCP server");
  } else {
    log("AGENTTEAMS_PLUGIN_DIR unset; TeamHarness MCP server not registered");
  }

  // design §11 D7: v1 minimal tool gating = workspace write boundary. Blocks
  // write/edit targets outside the fixed shared workspace (F4). v1 scope is
  // path-checked file tools only; bash command content is not parsed (G6/v2),
  // and symlink targets are not resolved (documented boundary).
  const workspaceRoot = resolve(process.env.TEAMHARNESS_WORKSPACE || process.cwd());
  pi.on("tool_call", (event) => {
    if (event.toolName !== "write" && event.toolName !== "edit") return;
    const target = String((event.input && event.input.path) || "");
    if (!target) return;
    const absolute = isAbsolute(target) ? resolve(target) : resolve(process.cwd(), target);
    if (absolute === workspaceRoot || absolute.startsWith(workspaceRoot + "/")) return;
    log(`blocked ${event.toolName} outside workspace: ${target}`);
    return {
      block: true,
      reason: `TeamHarness worker contract: ${event.toolName} target must stay inside the workspace (${workspaceRoot})`,
    };
  });
}
