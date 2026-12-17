// Behavioral test for the teamharness-pi extension native-source binding
// (2026-12-07 Pi Leader fix): the bridge publishes the current Matrix turn at
// $TEAMHARNESS_WORKSPACE/.agentteams/pi-native-source.json before prompting;
// before_agent_start records it in-process and the tool_call hook injects
// {eventId, roomId, userId} as _nativeSource into mcp__teamharness__task
// action=create, while dropping every model-supplied private field.
// Run: node --test tests/pi_extension_native_source_test.mjs
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import factory from "../plugins/teamharness/adapters/pi/extension.js";

const SOURCE_FILE = join(".agentteams", "pi-native-source.json");

function writeSource(workspace, source) {
  const directory = join(workspace, ".agentteams");
  mkdirSync(directory, { recursive: true });
  writeFileSync(join(workspace, SOURCE_FILE), JSON.stringify(source));
}

function removeSource(workspace) {
  rmSync(join(workspace, SOURCE_FILE), { force: true });
}

function installFactory() {
  const workspace = mkdtempSync(join(tmpdir(), "teamharness-pi-native-source-"));
  const saved = {
    TEAMHARNESS_WORKSPACE: process.env.TEAMHARNESS_WORKSPACE,
    TEAMHARNESS_RUNTIME_CONFIG: process.env.TEAMHARNESS_RUNTIME_CONFIG,
    AGENTTEAMS_PLUGIN_DIR: process.env.AGENTTEAMS_PLUGIN_DIR,
  };
  process.env.TEAMHARNESS_WORKSPACE = workspace;
  delete process.env.TEAMHARNESS_RUNTIME_CONFIG;
  delete process.env.AGENTTEAMS_PLUGIN_DIR;
  const handlers = {};
  factory({
    on: (name, handler) => { handlers[name] = handler; },
    registerMcpServer: () => {},
    appendEntry: () => {},
  });
  return {
    handlers,
    workspace,
    turnStart: () => handlers["before_agent_start"]({ systemPromptOptions: {} }),
    taskCall: (input) => {
      const event = { toolName: "mcp__teamharness__task", input };
      handlers["tool_call"](event);
      return event.input;
    },
    toolCall: (event) => handlers["tool_call"](event),
    restore: () => {
      for (const [key, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      rmSync(workspace, { recursive: true, force: true });
    },
  };
}

const HUMAN_SOURCE = {
  room_id: "!personal:hs.example",
  event_id: "$human-event-1",
  sender: "@admin:hs.example",
};

test("create gets the trusted native source of the current Human turn", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, HUMAN_SOURCE);
  turnStart();
  const input = taskCall({ action: "create", leader: "pi-lead", title: "fib squad" });
  assert.deepEqual(input._nativeSource, {
    eventId: "$human-event-1",
    roomId: "!personal:hs.example",
    userId: "@admin:hs.example",
  });
});

test("model-supplied private fields are dropped and cannot choose the origin", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, HUMAN_SOURCE);
  turnStart();
  const input = taskCall({
    action: "create",
    leader: "pi-lead",
    title: "fib squad",
    _nativeSource: { eventId: "$forged", roomId: "!other:hs.example", userId: "@someone:hs.example" },
    _nativeRunId: "forged-run",
  });
  assert.deepEqual(input._nativeSource, {
    eventId: "$human-event-1",
    roomId: "!personal:hs.example",
    userId: "@admin:hs.example",
  });
  assert.equal("_nativeRunId" in input, false);
});

test("non-create Task calls never carry a model-chosen private binding", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, HUMAN_SOURCE);
  turnStart();
  const input = taskCall({
    action: "plan",
    taskId: "main",
    nodes: [],
    _nativeSource: { eventId: "$forged", roomId: "!other", userId: "@x:y" },
    _nativeRunId: "forged-run",
  });
  assert.equal("_nativeSource" in input, false);
  assert.equal("_nativeRunId" in input, false);
});

test("missing source leaves create unbound (fail closed, no stale reuse)", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, HUMAN_SOURCE);
  turnStart();
  assert.deepEqual(taskCall({ action: "create", leader: "pi-lead", title: "one" })._nativeSource, {
    eventId: "$human-event-1",
    roomId: "!personal:hs.example",
    userId: "@admin:hs.example",
  });
  removeSource(workspace);
  turnStart();
  assert.equal("_nativeSource" in taskCall({ action: "create", leader: "pi-lead", title: "two" }), false);
});

test("each turn replaces the previous source (reused process cannot replay an old turn)", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, { room_id: "!personal:hs.example", event_id: "$first", sender: "@admin:hs.example" });
  turnStart();
  writeSource(workspace, { room_id: "!personal:hs.example", event_id: "$second", sender: "@admin:hs.example" });
  turnStart();
  assert.equal(taskCall({ action: "create", leader: "pi-lead", title: "next" })._nativeSource.eventId, "$second");
});

test("malformed published identity is never injected", (t) => {
  const { workspace, turnStart, taskCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, { room_id: "!personal:hs.example", event_id: "$event", sender: "not-a-matrix-user" });
  turnStart();
  assert.equal("_nativeSource" in taskCall({ action: "create", leader: "pi-lead", title: "x" }), false);
  writeSource(workspace, { room_id: "not-a-room", event_id: "$event", sender: "@admin:hs.example" });
  turnStart();
  assert.equal("_nativeSource" in taskCall({ action: "create", leader: "pi-lead", title: "x" }), false);
});

test("other TeamHarness tools keep their input untouched", (t) => {
  const { workspace, turnStart, toolCall, restore } = installFactory();
  t.after(restore);
  writeSource(workspace, HUMAN_SOURCE);
  turnStart();
  const event = {
    toolName: "mcp__teamharness__message",
    input: { target: "room:!r", message: "hi", _nativeSource: { keep: true } },
  };
  assert.equal(toolCall(event), undefined);
  assert.deepEqual(event.input._nativeSource, { keep: true });
});

test("workspace write boundary still blocks and allows as before", (t) => {
  const factoryState = installFactory();
  t.after(factoryState.restore);
  const outside = factoryState.toolCall({ toolName: "write", input: { path: "/tmp/outside.txt" } });
  assert.equal(outside.block, true);
  assert.match(outside.reason, /must stay inside the workspace/);
  const inside = factoryState.toolCall({
    toolName: "write",
    input: { path: join(factoryState.workspace, "notes.txt") },
  });
  assert.equal(inside, undefined);
});