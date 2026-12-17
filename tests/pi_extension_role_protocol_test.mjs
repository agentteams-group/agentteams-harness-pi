// Behavioral test for the teamharness-pi role protocol injection
// (2026-12-07, #1781 acceptance gap): the extension must append
// prompts/team/TEAMS.md + prompts/agent/<role>.md from the baked TeamHarness
// plugin directory to the Pi system prompt, exactly like the QwenPaw adapter
// and the DeepSeek Harness context extension do, so a Pi Worker/Leader model
// knows its Task begin/verify/submit obligations instead of exploring source.
// Run: node --test tests/pi_extension_role_protocol_test.mjs
import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import test from "node:test";

import factory from "../plugins/teamharness/adapters/pi/extension.js";

const TEAMS_FILE = join("prompts", "team", "TEAMS.md");
const ROLE_FILES = {
  leader: join("prompts", "agent", "leader.md"),
  worker: join("prompts", "agent", "worker.md"),
  remote: join("prompts", "agent", "remote-member.md"),
};
const MARKERS = {
  teams: "TEAMS_CONTRACT_MARKER",
  leader: "LEADER_PROTOCOL_MARKER",
  worker: "WORKER_PROTOCOL_MARKER",
  remote: "REMOTE_MEMBER_PROTOCOL_MARKER",
};

function write(path, text) {
  mkdirSync(join(path, ".."), { recursive: true });
  writeFileSync(path, text);
}

function makePluginDir(root, { withPrompts = true } = {}) {
  const pluginDir = join(root, "teamharness-plugin");
  if (withPrompts) {
    write(join(pluginDir, TEAMS_FILE), "# Team Coordination Contract\n\n" + MARKERS.teams + "\n");
    write(join(pluginDir, ROLE_FILES.leader), "# Leader Role\n\n" + MARKERS.leader + "\nPlan, dispatch, review submitted candidates, accept the exact submission, complete the main Task.\n");
    write(join(pluginDir, ROLE_FILES.worker), "# Worker Role\n\n" + MARKERS.worker + "\nBegin the assigned execution, do the work, submit output files, report the result once.\n");
    write(join(pluginDir, ROLE_FILES.remote), "# Remote Member Role\n\n" + MARKERS.remote + "\n");
  } else {
    mkdirSync(pluginDir, { recursive: true });
  }
  return pluginDir;
}

function installFactory({ role = "worker", envRole, withPrompts = true, withPluginDir = true } = {}) {
  const root = mkdtempSync(join(tmpdir(), "teamharness-pi-role-"));
  const workspace = join(root, "workspace");
  mkdirSync(workspace, { recursive: true });
  const pluginDir = makePluginDir(root, { withPrompts });
  const configPath = join(root, "runtime.yaml");
  const memberRole = role === null ? "" : "  role: " + role;
  const config = [
    "team:",
    "  name: Test Team",
    "member:",
    "  name: pi-agent",
    "  runtimeName: pi-agent",
    memberRole,
    "  matrixUserId: \"@pi-agent:hs.example\"",
    "  personalRoomId: \"!personal:hs.example\"",
  ].filter(Boolean).join("\n") + "\n";
  writeFileSync(configPath, config);
  const saved = {
    TEAMHARNESS_WORKSPACE: process.env.TEAMHARNESS_WORKSPACE,
    TEAMHARNESS_RUNTIME_CONFIG: process.env.TEAMHARNESS_RUNTIME_CONFIG,
    AGENTTEAMS_PLUGIN_DIR: process.env.AGENTTEAMS_PLUGIN_DIR,
    AGENTTEAMS_AGENT_ROLE: process.env.AGENTTEAMS_AGENT_ROLE,
  };
  process.env.TEAMHARNESS_WORKSPACE = workspace;
  process.env.TEAMHARNESS_RUNTIME_CONFIG = configPath;
  if (withPluginDir) process.env.AGENTTEAMS_PLUGIN_DIR = pluginDir;
  else delete process.env.AGENTTEAMS_PLUGIN_DIR;
  if (envRole) process.env.AGENTTEAMS_AGENT_ROLE = envRole;
  else delete process.env.AGENTTEAMS_AGENT_ROLE;
  const handlers = {};
  factory({
    on: (name, handler) => { handlers[name] = handler; },
    registerMcpServer: () => {},
    appendEntry: () => {},
  });
  const turn = () => {
    const event = { systemPromptOptions: { appendSystemPrompt: "" } };
    handlers["before_agent_start"](event);
    return event.systemPromptOptions.appendSystemPrompt;
  };
  return {
    handlers,
    turn,
    restore: () => {
      for (const [key, value] of Object.entries(saved)) {
        if (value === undefined) delete process.env[key];
        else process.env[key] = value;
      }
      rmSync(root, { recursive: true, force: true });
    },
  };
}

function start(handlers) {
  handlers["session_start"]({ reason: "startup" });
}

test("leader role receives TEAMS.md plus leader.md in the system prompt", (t) => {
  const state = installFactory({ role: "team_leader" });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.match(prompt, /# TeamHarness Role Protocol/);
  assert.ok(prompt.includes(MARKERS.teams));
  assert.ok(prompt.includes(MARKERS.leader));
  assert.ok(!prompt.includes(MARKERS.worker));
  assert.match(prompt, /# TeamHarness Runtime Context/);
  assert.ok(prompt.includes("member.role: team_leader"));
});

test("worker role receives the worker Task lifecycle protocol", (t) => {
  const state = installFactory({ role: "worker" });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.ok(prompt.includes(MARKERS.worker));
  assert.ok(!prompt.includes(MARKERS.leader));
  assert.match(prompt, /Begin the assigned execution/);
});

test("adapter note maps the Task lifecycle onto the Pi MCP surface", (t) => {
  const state = installFactory({ role: "worker" });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.match(prompt, /# Pi MCP Task Surface/);
  assert.ok(prompt.includes("mcp__teamharness__task"));
  assert.ok(prompt.includes("mcp__teamharness__taskflow"));
  assert.ok(prompt.includes("review_task"));
  assert.ok(prompt.includes("review_missing"));
  assert.ok(prompt.includes("action `begin`"));
  assert.ok(prompt.includes("Do not inspect framework source"));
});

test("remote-member role receives the remote member protocol", (t) => {
  const state = installFactory({ role: "remote_member" });
  t.after(state.restore);
  start(state.handlers);
  assert.ok(state.turn().includes(MARKERS.remote));
});

test("injection is idempotent across turns of one process", (t) => {
  const state = installFactory({ role: "worker" });
  t.after(state.restore);
  start(state.handlers);
  const event = { systemPromptOptions: { appendSystemPrompt: "" } };
  state.handlers["before_agent_start"](event);
  state.handlers["before_agent_start"](event);
  const prompt = event.systemPromptOptions.appendSystemPrompt;
  assert.equal(prompt.split("# TeamHarness Role Protocol").length - 1, 1);
  assert.equal(prompt.split("# TeamHarness Runtime Context").length - 1, 1);
});

test("controller-issued env role is the fallback when runtime.yaml omits it", (t) => {
  const state = installFactory({ role: null, envRole: "worker" });
  t.after(state.restore);
  start(state.handlers);
  assert.ok(state.turn().includes(MARKERS.worker));
});

test("missing prompt assets keep the runtime context and do not crash", (t) => {
  const state = installFactory({ role: "worker", withPrompts: false });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.ok(!prompt.includes("# TeamHarness Role Protocol"));
  assert.match(prompt, /# TeamHarness Runtime Context/);
});

test("unset AGENTTEAMS_PLUGIN_DIR keeps the runtime context and does not crash", (t) => {
  const state = installFactory({ role: "team_leader", withPluginDir: false });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.ok(!prompt.includes("# TeamHarness Role Protocol"));
  assert.match(prompt, /# TeamHarness Runtime Context/);
});

test("manager role is not bound to a worker/leader role prompt", (t) => {
  const state = installFactory({ role: "manager" });
  t.after(state.restore);
  start(state.handlers);
  const prompt = state.turn();
  assert.ok(!prompt.includes("# TeamHarness Role Protocol"));
  assert.match(prompt, /# TeamHarness Runtime Context/);
});

test("existing appendSystemPrompt text is preserved before the injected blocks", (t) => {
  const state = installFactory({ role: "worker" });
  t.after(state.restore);
  start(state.handlers);
  const event = { systemPromptOptions: { appendSystemPrompt: "CUSTOM_PREFIX" } };
  state.handlers["before_agent_start"](event);
  const prompt = event.systemPromptOptions.appendSystemPrompt;
  assert.ok(prompt.startsWith("CUSTOM_PREFIX"));
  assert.ok(prompt.includes(MARKERS.worker));
});
