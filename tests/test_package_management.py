"""W8 package management surface tests (design section 8).

Unit level: stack view assembly (baked-in manifest + settings.json
declared packages), runtime.yaml whitelist parsing and matching, and the
HTTP management endpoints (GET /v1/packages, POST /v1/packages/{install,
remove,update,enable,disable}) driven against a live ThreadingHTTPServer with a fake pi
CLI executable on PATH. The fake emulates the measured pi 1.7.0 contract
(2026-12-03, in-worker probes): install appends the source string to
$PI_CODING_AGENT_DIR/settings.json "packages"; remove pops it; list
prints "User packages:" / "No packages installed."; update is a no-op
success. No real pi binary, homeserver, or network involved.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import pi_matrix_bridge as bridge_mod  # noqa: E402

TEST_TOKEN = "unit-test-management-token"

FAKE_PI_CLI = """#!/usr/bin/env python3
import json, os, sys
agent_dir = os.environ.get("PI_CODING_AGENT_DIR", "")
settings = os.path.join(agent_dir, "settings.json")


def load():
    if os.path.isfile(settings):
        with open(settings) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            data = {}
    else:
        data = {}
    return data


def save(data):
    os.makedirs(os.path.dirname(settings) or ".", exist_ok=True)
    with open(settings, "w") as f:
        json.dump(data, f, indent=2)


cmd = sys.argv[1] if len(sys.argv) > 1 else ""
if cmd == "install" and len(sys.argv) >= 3:
    src = sys.argv[2]
    data = load()
    pkgs = data.get("packages")
    if not isinstance(pkgs, list):
        pkgs = []
    if src not in pkgs:
        pkgs.append(src)
    data["packages"] = pkgs
    save(data)
    print("Installing " + src + "...")
    print("Installed " + src)
elif cmd == "remove" and len(sys.argv) >= 3:
    src = sys.argv[2]
    data = load()
    pkgs = data.get("packages")
    if not isinstance(pkgs, list):
        pkgs = []
    if src in pkgs:
        pkgs.remove(src)
    data["packages"] = pkgs
    save(data)
    print("Removing " + src + "...")
    print("Removed " + src)
elif cmd == "list":
    data = load()
    pkgs = data.get("packages") or []
    if not pkgs:
        print("No packages installed.")
    else:
        print("User packages:")
        for p in pkgs:
            print("  " + p)
elif cmd == "update":
    print("Extensions up to date.")
else:
    sys.stderr.write("fake-pi: unsupported argv " + str(sys.argv[1:]) + "\\n")
    sys.exit(1)
"""


class FakePool:
    """Duck-typed PiProcessPool: rooms dict + close_all (the only surface
    the management op touches)."""

    def __init__(self, n_rooms: int = 0) -> None:
        self.rooms = {"!room%d:test.local" % i: object() for i in range(n_rooms)}
        self.close_calls = 0

    def close_all(self) -> None:
        self.close_calls += 1
        self.rooms.clear()


class PackageViewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pi-pkg-view-"))
        self.agent_dir = self.tmp / "agent"
        self.agent_dir.mkdir()
        self.manifest = self.tmp / "pi-baked-in.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write_manifest(self, packages):
        self.manifest.write_text(json.dumps({"bakedAt": "test", "packages": packages}), encoding="utf-8")

    def test_no_manifest_no_settings(self) -> None:
        entries = bridge_mod.package_stack(self.agent_dir, self.manifest)
        self.assertEqual(entries, [])

    def test_baked_in_only(self) -> None:
        self._write_manifest([{"name": "agentteams-teamharness-pi", "location": "extensions/teamharness-pi", "origin": "image-build"}])
        entries = bridge_mod.package_stack(self.agent_dir, self.manifest)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["origin"], "baked-in")
        self.assertEqual(entries[0]["id"], "agentteams-teamharness-pi")

    def test_mixed_stack(self) -> None:
        self._write_manifest([{"name": "baked-pkg", "location": "extensions/baked-pkg"}])
        (self.agent_dir / "settings.json").write_text(json.dumps({"packages": ["npm:@agentteams/x", "extensions/local-pkg"]}), encoding="utf-8")
        (self.agent_dir / "extensions" / "local-pkg").mkdir(parents=True)
        (self.agent_dir / "extensions" / "local-pkg" / "package.json").write_text(json.dumps({"name": "local-pkg", "version": "2.1.0"}), encoding="utf-8")
        entries = bridge_mod.package_stack(self.agent_dir, self.manifest)
        origins = [e["origin"] for e in entries]
        self.assertEqual(origins, ["baked-in", "runtime-installed", "runtime-installed"])
        self.assertEqual(entries[2]["version"], "2.1.0")
        self.assertEqual(entries[1]["id"], "npm:@agentteams/x")

    def test_stale_declared_source_reported_without_version(self) -> None:
        (self.agent_dir / "settings.json").write_text(json.dumps({"packages": ["extensions/gone-pkg"]}), encoding="utf-8")
        entries = bridge_mod.package_stack(self.agent_dir, self.manifest)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["id"], "extensions/gone-pkg")
        self.assertNotIn("version", entries[0])

    def test_corrupt_manifest_yields_empty(self) -> None:
        self.manifest.write_text("{not-json", encoding="utf-8")
        entries = bridge_mod.package_stack(self.agent_dir, self.manifest)
        self.assertEqual(entries, [])


class WhitelistTests(unittest.TestCase):
    def test_none_policy_allows_everything(self) -> None:
        self.assertTrue(bridge_mod.source_allowed("npm:@anything/evil", None))

    def test_exact_match(self) -> None:
        allowed = ["npm:@agentteams/core", "git:https://intranet.example/repo"]
        self.assertTrue(bridge_mod.source_allowed("npm:@agentteams/core", allowed))
        self.assertFalse(bridge_mod.source_allowed("npm:@agentteams/core-evil", allowed))
        self.assertFalse(bridge_mod.source_allowed("npm:@other/x", allowed))

    def test_prefix_star_match(self) -> None:
        allowed = ["npm:@agentteams/*"]
        self.assertTrue(bridge_mod.source_allowed("npm:@agentteams/anything", allowed))
        self.assertFalse(bridge_mod.source_allowed("npm:@agentteamsX/other", allowed))

    def test_runtime_yaml_policy_parsing(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="pi-pkg-policy-"))
        try:
            runtime = tmp / "runtime.yaml"
            runtime.write_text("member:\n  name: w1\n", encoding="utf-8")
            self.assertIsNone(bridge_mod._load_allowed_sources(runtime))
            runtime.write_text(
                "member:\n  name: w1\npackagePolicy:\n  allowedSources:\n    - npm:@agentteams/*\n    - git:https://intranet.example/repo\nteam:\n  name: t1\n",
                encoding="utf-8")
            sources = bridge_mod._load_allowed_sources(runtime)
            self.assertEqual(sources, ["npm:@agentteams/*", "git:https://intranet.example/repo"])
            self.assertIsNone(bridge_mod._load_allowed_sources(tmp / "nope.yaml"))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class ManagementHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="pi-pkg-http-"))
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.pi_bin = self.bin / "pi"
        self.pi_bin.write_text(FAKE_PI_CLI, encoding="utf-8")
        self.pi_bin.chmod(0o755)

        self.agent_dir = self.tmp / "agent"
        self.agent_dir.mkdir()
        self.workspace = self.tmp / "workspace"
        self.workspace.mkdir()

        self.pool = FakePool(n_rooms=1)

        class TestHandler(bridge_mod.HealthHandler):
            _mgmt_pool = self.pool

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

        self.old_env = {}
        for name in ("PATH", "AGENTTEAMS_WORKER_GATEWAY_KEY", "PI_CODING_AGENT_DIR",
                    "TEAMHARNESS_RUNTIME_CONFIG", "TEAMHARNESS_WORKSPACE", "PI_BAKED_IN_MANIFEST"):
            self.old_env[name] = os.environ.get(name)
        os.environ["PATH"] = str(self.bin) + os.pathsep + os.environ.get("PATH", "")
        os.environ["AGENTTEAMS_WORKER_GATEWAY_KEY"] = TEST_TOKEN
        os.environ["PI_CODING_AGENT_DIR"] = str(self.agent_dir)
        os.environ["TEAMHARNESS_WORKSPACE"] = str(self.workspace)
        os.environ.pop("TEAMHARNESS_RUNTIME_CONFIG", None)
        # Pin the baked-in manifest to a missing fixture path: the handler
        # falls back to the image default (/opt/agentteams/pi-baked-in.json)
        # when the variable is absent, which would make these HTTP fixtures
        # depend on the image they run in.
        os.environ["PI_BAKED_IN_MANIFEST"] = str(self.tmp / "no-baked-in.json")

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        for name, value in self.old_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _request(self, method, path, body=None, token=TEST_TOKEN):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        headers = {"Content-Type": "application/json"}
        if token is not None:
            headers["Authorization"] = "Bearer " + token
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                code = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as err:
            code = err.code
            raw = err.read()
        payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        return code, payload

    def test_healthz_still_open(self) -> None:
        code, payload = self._request("GET", "/healthz", token=None)
        self.assertEqual(code, 200)
        self.assertTrue(payload.get("ok"))

    def test_unknown_path_404(self) -> None:
        code, _ = self._request("GET", "/v1/nope", token=None)
        self.assertEqual(code, 404)

    def test_get_packages_unauthorized(self) -> None:
        code, payload = self._request("GET", "/v1/packages", token=None)
        self.assertEqual(code, 401)
        self.assertEqual(payload.get("error"), "unauthorized")
        code, payload = self._request("GET", "/v1/packages", token="wrong-token")
        self.assertEqual(code, 401)

    def test_get_packages_ok(self) -> None:
        (self.agent_dir / "settings.json").write_text(json.dumps({"packages": ["npm:@agentteams/x"]}), encoding="utf-8")
        code, payload = self._request("GET", "/v1/packages")
        self.assertEqual(code, 200)
        self.assertEqual(payload.get("runtime"), "pi")
        self.assertEqual(len(payload["packages"]), 1)
        self.assertEqual(payload["packages"][0]["origin"], "runtime-installed")

    def test_write_disabled_without_gateway_key_env(self) -> None:
        os.environ.pop("AGENTTEAMS_WORKER_GATEWAY_KEY", None)
        code, payload = self._request("POST", "/v1/packages/install", {"source": "npm:@agentteams/x"})
        self.assertEqual(code, 503)
        self.assertEqual(payload.get("error"), "management_auth_not_configured")

    def test_install_ok_appends_settings(self) -> None:
        code, payload = self._request("POST", "/v1/packages/install", {"source": "npm:@agentteams/alpha"})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload.get("action"), "install")
        self.assertEqual(payload.get("restarted"), 1)
        self.assertEqual(self.pool.close_calls, 1)
        settings = json.loads((self.agent_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["packages"], ["npm:@agentteams/alpha"])

    def test_install_rejected_by_whitelist(self) -> None:
        runtime = self.tmp / "runtime.yaml"
        runtime.write_text("packagePolicy:\n  allowedSources:\n    - npm:@agentteams/*\n", encoding="utf-8")
        os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = str(runtime)
        code, payload = self._request("POST", "/v1/packages/install", {"source": "npm:@other/evil"})
        self.assertEqual(code, 403)
        self.assertEqual(payload.get("error"), "source_not_allowed")
        self.assertFalse((self.agent_dir / "settings.json").exists())
        self.assertEqual(self.pool.close_calls, 0)

    def test_install_allowed_by_whitelist(self) -> None:
        runtime = self.tmp / "runtime.yaml"
        runtime.write_text("packagePolicy:\n  allowedSources:\n    - npm:@agentteams/*\n", encoding="utf-8")
        os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = str(runtime)
        code, payload = self._request("POST", "/v1/packages/install", {"source": "npm:@agentteams/ok"})
        self.assertEqual(code, 200, payload)

    def test_install_missing_source_400(self) -> None:
        code, payload = self._request("POST", "/v1/packages/install", {})
        self.assertEqual(code, 400)
        self.assertEqual(payload.get("error"), "source_required")

    def test_remove_ok(self) -> None:
        (self.agent_dir / "settings.json").write_text(json.dumps({"packages": ["extensions/gone"]}), encoding="utf-8")
        code, payload = self._request("POST", "/v1/packages/remove", {"source": "extensions/gone"})
        self.assertEqual(code, 200, payload)
        settings = json.loads((self.agent_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["packages"], [])

    def test_update_ok(self) -> None:
        code, payload = self._request("POST", "/v1/packages/update", {})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload.get("action"), "update")

    def test_install_unauthorized_write(self) -> None:
        code, _ = self._request("POST", "/v1/packages/install", {"source": "npm:x"}, token=None)
        self.assertEqual(code, 401)

    def test_disable_ok_removes_declaration(self) -> None:
        (self.agent_dir / "settings.json").write_text(
            json.dumps({"packages": ["npm:@agentteams/alpha", "extensions/local"], "theme": "dark"}),
            encoding="utf-8")
        code, payload = self._request("POST", "/v1/packages/disable", {"source": "npm:@agentteams/alpha"})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload.get("action"), "disable")
        self.assertEqual(payload.get("restarted"), 1)
        self.assertEqual(self.pool.close_calls, 1)
        settings = json.loads((self.agent_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["packages"], ["extensions/local"])
        self.assertEqual(settings["theme"], "dark")  # unrelated keys preserved

    def test_disable_unknown_source_404(self) -> None:
        (self.agent_dir / "settings.json").write_text(
            json.dumps({"packages": ["extensions/local"]}), encoding="utf-8")
        code, payload = self._request("POST", "/v1/packages/disable", {"source": "npm:@never/declared"})
        self.assertEqual(code, 404)
        self.assertEqual(payload.get("error"), "source_not_configured")
        self.assertEqual(self.pool.close_calls, 0)
        settings = json.loads((self.agent_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["packages"], ["extensions/local"])  # unchanged

    def test_disable_missing_settings_404(self) -> None:
        code, payload = self._request("POST", "/v1/packages/disable", {"source": "npm:@agentteams/x"})
        self.assertEqual(code, 404)
        self.assertEqual(payload.get("error"), "source_not_configured")

    def test_disable_missing_source_400(self) -> None:
        code, payload = self._request("POST", "/v1/packages/disable", {})
        self.assertEqual(code, 400)
        self.assertEqual(payload.get("error"), "source_required")

    def test_enable_ok_adds_declaration(self) -> None:
        code, payload = self._request("POST", "/v1/packages/enable", {"source": "npm:@agentteams/beta"})
        self.assertEqual(code, 200, payload)
        self.assertEqual(payload.get("action"), "enable")
        self.assertEqual(payload.get("restarted"), 1)
        settings = json.loads((self.agent_dir / "settings.json").read_text(encoding="utf-8"))
        self.assertEqual(settings["packages"], ["npm:@agentteams/beta"])

    def test_enable_already_enabled_idempotent(self) -> None:
        (self.agent_dir / "settings.json").write_text(
            json.dumps({"packages": ["npm:@agentteams/beta"]}), encoding="utf-8")
        code, payload = self._request("POST", "/v1/packages/enable", {"source": "npm:@agentteams/beta"})
        self.assertEqual(code, 200, payload)
        self.assertTrue(payload.get("already_enabled"))
        self.assertEqual(payload.get("restarted"), 0)
        self.assertEqual(self.pool.close_calls, 0)

    def test_enable_rejected_by_whitelist(self) -> None:
        runtime = self.tmp / "runtime.yaml"
        runtime.write_text("packagePolicy:\n  allowedSources:\n    - npm:@agentteams/*\n", encoding="utf-8")
        os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = str(runtime)
        code, payload = self._request("POST", "/v1/packages/enable", {"source": "npm:@other/evil"})
        self.assertEqual(code, 403)
        self.assertEqual(payload.get("error"), "source_not_allowed")
        self.assertFalse((self.agent_dir / "settings.json").exists())
        self.assertEqual(self.pool.close_calls, 0)

    def test_enable_unauthorized_write(self) -> None:
        code, _ = self._request("POST", "/v1/packages/enable", {"source": "npm:x"}, token=None)
        self.assertEqual(code, 401)


if __name__ == "__main__":
    unittest.main()