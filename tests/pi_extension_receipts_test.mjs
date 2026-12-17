// Behavioral test for the teamharness-pi extension receipt-marker
// consumption (design section 6 row 5): the bridge leaves one marker file
// per Matrix event in $TEAMHARNESS_WORKSPACE/.agentteams/pi-receipt-pending/
// and the before_agent_start handler persists each as a custom session
// entry via pi.appendEntry("teamharness_receipt", {room_id, event_id}).
// Run: node --test tests/pi_extension_receipts_test.mjs
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { mkdirSync, mkdtempSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import factory from "../plugins/teamharness/adapters/pi/extension.js";

function markerName(roomId, eventId) {
  return createHash("sha256").update(`${roomId}|${eventId}`).digest("hex") + ".json";
}

function writeMarker(workspace, roomId, eventId) {
  const pendingDir = join(workspace, ".agentteams", "pi-receipt-pending");
  mkdirSync(pendingDir, { recursive: true });
  writeFileSync(join(pendingDir, markerName(roomId, eventId)),
    JSON.stringify({ room_id: roomId, event_id: eventId }));
}

function installFactory() {
  const workspace = mkdtempSync(join(tmpdir(), "teamharness-pi-receipts-"));
  const saved = {
    TEAMHARNESS_WORKSPACE: process.env.TEAMHARNESS_WORKSPACE,
    TEAMHARNESS_RUNTIME_CONFIG: process.env.TEAMHARNESS_RUNTIME_CONFIG,
    AGENTTEAMS_PLUGIN_DIR: process.env.AGENTTEAMS_PLUGIN_DIR,
  };
  process.env.TEAMHARNESS_WORKSPACE = workspace;
  delete process.env.TEAMHARNESS_RUNTIME_CONFIG;
  delete process.env.AGENTTEAMS_PLUGIN_DIR;
  const handlers = {};
  const entries = [];
  factory({
    on: (name, handler) => { handlers[name] = handler; },
    registerMcpServer: () => {},
    appendEntry: (type, data) => { entries.push({ type, data }); },
  });
  return {
    handlers,
    entries,
    workspace,
    restore: () => {
      for (const [key, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      rmSync(workspace, { recursive: true, force: true });
    },
  };
}

test("valid marker is committed as a custom entry and consumed", (t) => {
  const { handlers, entries, workspace, restore } = installFactory();
  t.after(restore);
  writeMarker(workspace, "!room:hs", "$evt1");
  handlers["before_agent_start"]({ systemPromptOptions: {} });
  assert.deepEqual(entries, [
    { type: "teamharness_receipt", data: { room_id: "!room:hs", event_id: "$evt1" } },
  ]);
  assert.equal(readdirSync(join(workspace, ".agentteams", "pi-receipt-pending")).length, 0);
});

test("malformed marker is dropped without an entry", (t) => {
  const { handlers, entries, workspace, restore } = installFactory();
  t.after(restore);
  const pendingDir = join(workspace, ".agentteams", "pi-receipt-pending");
  mkdirSync(pendingDir, { recursive: true });
  writeFileSync(join(pendingDir, "malformed.json"),
    JSON.stringify({ room_id: "not-a-room", event_id: "not-an-event" }));
  handlers["before_agent_start"]({ systemPromptOptions: {} });
  assert.equal(entries.length, 0);
  assert.equal(readdirSync(pendingDir).length, 0);
});

test("missing pending directory is a no-op", (t) => {
  const { handlers, entries, restore } = installFactory();
  t.after(restore);
  handlers["before_agent_start"]({ systemPromptOptions: {} });
  assert.equal(entries.length, 0);
});

test("team context injection still happens on before_agent_start", (t) => {
  const { handlers, workspace, restore } = installFactory();
  t.after(restore);
  const configPath = join(workspace, "runtime.yaml");
  writeFileSync(configPath, [
    "team:",
    "  name: Test Team",
    "member:",
    "  name: worker-a",
    "  role: worker",
    '  matrixUserId: "@worker-a:hs.example"',
    '  personalRoomId: "!personal:hs.example"',
    "",
  ].join("\n"));
  process.env.TEAMHARNESS_RUNTIME_CONFIG = configPath;
  t.after(() => { delete process.env.TEAMHARNESS_RUNTIME_CONFIG; });
  handlers["session_start"]({ reason: "startup" });
  const event = { systemPromptOptions: { appendSystemPrompt: "" } };
  handlers["before_agent_start"](event);
  assert.ok(event.systemPromptOptions.appendSystemPrompt
    .includes("TeamHarness Runtime Context"));
});
