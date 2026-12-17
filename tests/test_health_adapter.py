"""Health adapter contract tests for the Pi runtime (design §7, §9.1).

Pi-specific vs the DSH suite: no openclaw/native.json fallback (design §7 point
5) — a missing gateway binding reports unknown/configuration directly; the
wire vocabulary test covers runtime.yaml `wire: openai-responses` (design D2).
"""
import contextlib
import hashlib
import http.server
import io
import json
import os
import sys
import tempfile
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import health_adapter as adapter


def write_runtime_yaml(directory, body):
    path = os.path.join(directory, "runtime.yaml")
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(body)
    return path


def model_yaml(port, wire):
    return (
        "desired:\n"
        "  model:\n"
        "    model: probe-model\n"
        f"    gatewayUrl: http://127.0.0.1:{port}/v1\n"
        f"    wire: {wire}\n"
        "credentials:\n"
        "  gatewayKeyEnv: AGENTTEAMS_WORKER_GATEWAY_KEY\n"
    )


def make_gateway_handler(response, status):
    class GatewayHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.server.last_path = self.path
            if isinstance(self.response, dict):
                body = json.dumps(self.response).encode()
            else:
                body = str(self.response).encode()
            if self.status in (301, 302, 307) and not isinstance(self.response, dict):
                self.send_response(self.status)
                self.send_header("Location", "http://127.0.0.1:1/")
                self.end_headers()
                return
            self.send_response(self.status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    GatewayHandler.response = response
    GatewayHandler.status = status
    return GatewayHandler


@contextlib.contextmanager
def gateway(response, status=200):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), make_gateway_handler(response, status))
    server.last_path = None
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


class HealthAdapterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        os.environ["AGENTTEAMS_WORKER_GATEWAY_KEY"] = "probe-key"
        os.environ["AGENTTEAMS_WORKER_HOME"] = self.temp.name
        os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = os.path.join(self.temp.name, "runtime.yaml")

    def tearDown(self):
        self.temp.cleanup()

    def config(self, port, wire="openai-completions"):
        write_runtime_yaml(self.temp.name, model_yaml(port, wire))
        return adapter.configuration()

    def test_chat_wire_ok(self):
        with gateway({"choices": [{"message": {"content": "ok"}}]}) as server:
            port = server.server_address[1]
            result = adapter.check(self.config(port))
        self.assertEqual(result, {"status": "ok", "reason": "ok"})
        self.assertEqual(server.last_path, "/v1/chat/completions")

    def test_error_status_map(self):
        cases = {
            401: "authentication",
            429: "rate_limit_or_quota",
            503: "upstream_unavailable",
            404: "model_or_endpoint",
        }
        for status, reason in cases.items():
            with gateway({"error": "boom"}, status=status) as server:
                port = server.server_address[1]
                result = adapter.check(self.config(port))
            self.assertEqual(result, {"status": "failed", "reason": reason}, f"{status} -> {reason}")

    def test_redirect_is_configuration(self):
        with gateway("redirect", status=302) as server:
            port = server.server_address[1]
            result = adapter.check(self.config(port))
        self.assertEqual(result, {"status": "failed", "reason": "configuration"})

    def test_quota_error_body(self):
        with gateway({"error": {"message": "insufficient quota (1008)"}}) as server:
            port = server.server_address[1]
            result = adapter.check(self.config(port))
        self.assertEqual(result, {"status": "failed", "reason": "billing_or_quota"})

    def test_empty_choices_invalid(self):
        with gateway({"choices": []}) as server:
            port = server.server_address[1]
            result = adapter.check(self.config(port))
        self.assertEqual(result, {"status": "failed", "reason": "invalid_response"})

    def test_responses_wire_from_runtime_yaml(self):
        with gateway({"status": "completed", "output": [{"content": [{"type": "output_text", "text": "ok"}]}]}) as server:
            port = server.server_address[1]
            result = adapter.check(self.config(port, wire="openai-responses"))
        self.assertEqual(result["status"], "ok")
        self.assertEqual(server.last_path, "/v1/responses")

    def test_missing_config_reports_unknown(self):
        os.environ["TEAMHARNESS_RUNTIME_CONFIG"] = os.path.join(self.temp.name, "absent.yaml")
        self.assertIsNone(adapter.configuration())

    def test_configuration_digest(self):
        self.config(12345)
        config = adapter.configuration()
        expected = hashlib.sha256(json.dumps(config).encode()).hexdigest()
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            sys.argv = ["health_adapter.py", "--configuration"]
            adapter.main()
        self.assertEqual(buffer.getvalue().strip(), expected)

    def test_readiness_ready_and_starting(self):
        log_dir = os.path.join(self.temp.name, "logs")
        os.makedirs(log_dir, exist_ok=True)
        with open(os.path.join(log_dir, "status.json"), "w", encoding="utf-8") as handle:
            json.dump({"boot_id": "boot-1", "state": "ready", "evidence": "native"}, handle)
        os.environ["AGENTTEAMS_LOG_DIR"] = log_dir
        os.environ["AGENTTEAMS_BOOT_ID"] = "boot-1"
        self.assertEqual(adapter.readiness()["status"], "ready")
        os.environ["AGENTTEAMS_BOOT_ID"] = "boot-2"
        self.assertEqual(adapter.readiness()["status"], "starting")


if __name__ == "__main__":
    unittest.main()
