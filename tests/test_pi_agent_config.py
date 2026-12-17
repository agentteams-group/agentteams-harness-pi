"""Unit tests for the v8 Pi agent configuration renderer.

The renderer is the single entrypoint-side path that turns the controller
runtime.yaml projection into models.json, settings.json and mcp.json. These
tests pin three properties: models.json carries the gateway key only as an
environment reference, settings.json merges managed keys while preserving
packages/unknown keys, and mcp.json is generated from desired.mcpServers with
a ${ENV} bearer header on the gateway origin.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import stat
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_agent_config as renderer  # noqa: E402

RUNTIME = """apiVersion: agentteams.io/v1beta1
kind: MemberRuntimeConfig
desired:
  model:
    providerId: agentteams-gateway
    model: qwen3.6-27b-fp8
    gatewayUrl: http://192.168.54.107:6867
    wire: openai-completions
    input:
    - text
    catalogContextWindow: 150000
    maxTokens: 8192
  pi:
    settings:
      defaultTools:
      - read
      - +codemode
      defaultThinkingLevel: high
      compaction:
        enabled: false
        reserveTokens: 4096
        keepRecentTokens: 12000
      retry:
        enabled: true
        maxRetries: 5
        baseDelayMs: 1500
  mcpServers:
  - name: docs
    url: http://192.168.54.107:6867/mcp
    transport: streamable-http
  - name: external
    url: https://mcp.example.com/mcp
"""


class RendererTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.agent_dir = self.root / "agent"
        self.agent_dir.mkdir()
        self.runtime = self.root / "runtime.yaml"

    def render(self, text: str) -> None:
        self.runtime.write_text(text, encoding="utf-8")
        rc = renderer.main([str(self.runtime), str(self.agent_dir)])
        self.assertEqual(rc, 0)

    def read_json(self, name: str) -> dict:
        return json.loads((self.agent_dir / name).read_text(encoding="utf-8"))

    def test_models_json_uses_env_reference_and_capabilities(self) -> None:
        # A real credential may be present in the process env; the file must
        # never contain it.
        previous = os.environ.get("AGENTTEAMS_WORKER_GATEWAY_KEY")
        os.environ["AGENTTEAMS_WORKER_GATEWAY_KEY"] = "super-secret-gateway-key"
        try:
            self.render(RUNTIME)
        finally:
            if previous is None:
                os.environ.pop("AGENTTEAMS_WORKER_GATEWAY_KEY", None)
            else:
                os.environ["AGENTTEAMS_WORKER_GATEWAY_KEY"] = previous
        raw = (self.agent_dir / "models.json").read_text(encoding="utf-8")
        self.assertNotIn("super-secret-gateway-key", raw)
        models = json.loads(raw)
        provider = models["providers"]["agentteams-gateway"]
        self.assertEqual(provider["apiKey"], "$AGENTTEAMS_WORKER_GATEWAY_KEY")
        self.assertEqual(provider["api"], "openai-completions")
        self.assertEqual(provider["baseUrl"], "http://192.168.54.107:6867/v1")
        entry = provider["models"][0]
        self.assertEqual(entry["id"], "qwen3.6-27b-fp8")
        self.assertEqual(entry["input"], ["text"])
        self.assertFalse(entry["reasoning"])
        self.assertEqual(entry["contextWindow"], 150000)
        self.assertEqual(entry["maxTokens"], 8192)
        mode = stat.S_IMODE((self.agent_dir / "models.json").stat().st_mode)
        self.assertEqual(mode, 0o600)

    def test_model_capability_override_wins_over_catalog(self) -> None:
        runtime = RUNTIME.replace(
            "    catalogContextWindow: 150000\n",
            "    catalogContextWindow: 150000\n    contextWindow: 200000\n    reasoning: true\n",
        )
        self.render(runtime)
        entry = self.read_json("models.json")["providers"]["agentteams-gateway"]["models"][0]
        self.assertEqual(entry["contextWindow"], 200000)
        self.assertTrue(entry["reasoning"])

    def test_settings_json_merges_preserving_packages_and_unknown_keys(self) -> None:
        existing = {
            "packages": ["extensions/teamharness-pi", "npm:@example/pi-tool"],
            "theme": "dark",
            "defaultTools": ["read"],
            "defaultThinkingLevel": "off",
            "compaction": {"enabled": True, "modelOverrides": {"gateway/x": {"reserveTokens": 1}}},
            "retry": {"enabled": False, "maxRetries": 1},
        }
        (self.agent_dir / "settings.json").write_text(json.dumps(existing), encoding="utf-8")
        self.render(RUNTIME)
        settings = self.read_json("settings.json")
        self.assertEqual(settings["packages"], existing["packages"])
        self.assertEqual(settings["theme"], "dark")
        self.assertEqual(settings["defaultTools"], ["read", "+codemode"])
        self.assertEqual(settings["defaultThinkingLevel"], "high")
        self.assertEqual(settings["compaction"]["enabled"], False)
        self.assertEqual(settings["compaction"]["reserveTokens"], 4096)
        self.assertEqual(settings["compaction"]["keepRecentTokens"], 12000)
        self.assertEqual(settings["compaction"]["modelOverrides"], {"gateway/x": {"reserveTokens": 1}})
        self.assertEqual(settings["retry"], {"enabled": True, "maxRetries": 5, "baseDelayMs": 1500})

    def test_settings_removes_stale_managed_keys_only(self) -> None:
        existing = {
            "packages": ["extensions/teamharness-pi"],
            "defaultTools": ["read", "write"],
            "defaultThinkingLevel": "high",
            "compaction": {"enabled": False, "reserveTokens": 4096, "unknown": "keep"},
            "retry": {"maxRetries": 9},
        }
        (self.agent_dir / "settings.json").write_text(json.dumps(existing), encoding="utf-8")
        runtime = """apiVersion: agentteams.io/v1beta1
kind: MemberRuntimeConfig
desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
"""
        self.render(runtime)
        settings = self.read_json("settings.json")
        self.assertEqual(settings["packages"], existing["packages"])
        self.assertNotIn("defaultTools", settings)
        self.assertNotIn("defaultThinkingLevel", settings)
        self.assertEqual(settings["compaction"], {"unknown": "keep"})
        self.assertNotIn("retry", settings)

    def test_settings_file_not_created_without_managed_values(self) -> None:
        runtime = """desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
"""
        self.render(runtime)
        self.assertFalse((self.agent_dir / "settings.json").exists())

    def test_mcp_json_generates_servers_and_gateway_auth_reference(self) -> None:
        self.render(RUNTIME)
        mcp = self.read_json("mcp.json")
        self.assertEqual(set(mcp["mcpServers"]), {"docs", "external"})
        docs = mcp["mcpServers"]["docs"]
        self.assertEqual(docs["url"], "http://192.168.54.107:6867/mcp")
        self.assertEqual(docs["type"], "http")
        self.assertEqual(docs["headers"], {"Authorization": "Bearer ${AGENTTEAMS_WORKER_GATEWAY_KEY}"})
        external = mcp["mcpServers"]["external"]
        self.assertEqual(external, {"url": "https://mcp.example.com/mcp"})

    def test_mcp_json_forwards_controller_supplied_headers(self) -> None:
        runtime = """desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
  mcpServers:
  - name: reme
    url: http://service.example:18080/internal/v1/reme/agent-a/mcp
    transport: http
    headers:
      Authorization: Bearer tok-123
      X-Custom: v1
  - name: docs
    url: http://gateway.example:8080/mcp
    headers:
      Authorization: Bearer custom-token
  - name: broken
    url: https://mcp.example.com/mcp
    headers:
      "bad:name": x
"""
        self.render(runtime)
        mcp = self.read_json("mcp.json")
        reme = mcp["mcpServers"]["reme"]
        self.assertEqual(reme["url"], "http://service.example:18080/internal/v1/reme/agent-a/mcp")
        self.assertEqual(reme["type"], "http")
        self.assertEqual(reme["headers"], {"Authorization": "Bearer tok-123", "X-Custom": "v1"})
        # An explicit Authorization on the gateway origin wins over the
        # automatic gateway-key reference.
        self.assertEqual(
            mcp["mcpServers"]["docs"]["headers"],
            {"Authorization": "Bearer custom-token"},
        )
        # A header with an invalid name is dropped without failing startup.
        self.assertNotIn("headers", mcp["mcpServers"]["broken"])

    def test_mcp_json_skips_invalid_entries_and_clears_when_empty(self) -> None:
        runtime = """desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
  mcpServers:
  - name: bad.name
    url: https://mcp.example.com/mcp
  - name: legacy
    url: https://mcp.example.com/sse
    transport: sse
  - name: good
    url: https://mcp.example.com/mcp
"""
        self.render(runtime)
        self.assertEqual(set(self.read_json("mcp.json")["mcpServers"]), {"good"})
        runtime = """desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
"""
        self.render(runtime)
        self.assertEqual(self.read_json("mcp.json")["mcpServers"], {})

    def test_mcp_json_skips_malformed_port_without_failing_startup(self) -> None:
        # The controller only checks that an MCP url is non-empty, so a bad
        # port reaches this renderer. It must drop the broken server (as any
        # other invalid url) rather than abort the whole worker startup.
        runtime = """desired:
  model:
    model: qwen-test
    gatewayUrl: http://gateway.example:8080
  mcpServers:
  - name: nonnumeric
    url: http://mcp.example.com:bad/mcp
  - name: outofrange
    url: https://mcp.example.com:99999/mcp
  - name: good
    url: https://mcp.example.com:8443/mcp
"""
        self.render(runtime)
        self.assertEqual(set(self.read_json("mcp.json")["mcpServers"]), {"good"})
        # The rest of the agentDir is still rendered, not aborted.
        self.assertTrue((self.agent_dir / "models.json").exists())
        self.assertEqual(
            self.read_json("models.json")["providers"]["agentteams-gateway"]["baseUrl"],
            "http://gateway.example:8080/v1",
        )

    def test_render_is_idempotent(self) -> None:
        (self.agent_dir / "settings.json").write_text(json.dumps({"packages": ["npm:x"]}), encoding="utf-8")
        self.render(RUNTIME)
        first = {name: (self.agent_dir / name).read_bytes() for name in ("models.json", "settings.json", "mcp.json")}
        self.render(RUNTIME)
        second = {name: (self.agent_dir / name).read_bytes() for name in ("models.json", "settings.json", "mcp.json")}
        self.assertEqual(first, second)

    def test_existing_malformed_settings_is_preserved_and_regenerated(self) -> None:
        (self.agent_dir / "settings.json").write_text("{not json", encoding="utf-8")
        self.runtime.write_text(RUNTIME, encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = renderer.main([str(self.runtime), str(self.agent_dir)])
        self.assertEqual(rc, 0)
        # The unreadable bytes are preserved for recovery, not overwritten.
        backup = self.agent_dir / "settings.json.invalid"
        self.assertEqual(backup.read_text(encoding="utf-8"), "{not json")
        self.assertIn("preserved it at settings.json.invalid", stderr.getvalue())
        # The renderer still produces a valid managed settings file.
        settings = self.read_json("settings.json")
        self.assertEqual(settings["defaultTools"], ["read", "+codemode"])
        self.assertEqual(settings["defaultThinkingLevel"], "high")
        self.assertNotIn("packages", settings)
        # A later render does not quarantine the now-valid file again.
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(
                renderer.main([str(self.runtime), str(self.agent_dir)]), 0
            )
        self.assertFalse((self.agent_dir / "settings.json.invalid.1").exists())

    def test_existing_non_object_settings_is_quarantined(self) -> None:
        (self.agent_dir / "settings.json").write_text("[]", encoding="utf-8")
        self.runtime.write_text(RUNTIME, encoding="utf-8")
        with contextlib.redirect_stderr(io.StringIO()):
            rc = renderer.main([str(self.runtime), str(self.agent_dir)])
        self.assertEqual(rc, 0)
        self.assertEqual(
            (self.agent_dir / "settings.json.invalid").read_text(encoding="utf-8"),
            "[]",
        )
        self.assertIsInstance(self.read_json("settings.json"), dict)


if __name__ == "__main__":
    unittest.main()
