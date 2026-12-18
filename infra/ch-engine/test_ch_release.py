"""Offline release checks. These credentials are meaningless outside this fixture."""
import base64
import json
import os
from pathlib import Path
from http.server import BaseHTTPRequestHandler
import socketserver
import sys
import threading
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(1, str(Path(__file__).resolve().parents[2] / "server"))
from engine import HOST, SETTINGS, FLAGS, command
from start import clear_inactive_socket, container_args, read_credentials, wait_ready
from ops import PUBLIC_SETTINGS, public_settings


def fixture():
    data = {k: "synthetic-" + k for k in SETTINGS | HOST}
    data.update({k: "false" for k in FLAGS})
    for key in ("SUPABASE_URL", "WOPALLY_MODEL_BASE_URL", "WOPALLY_API_URL", "WOPALLY_CARD_SHOP_URL"):
        data[key] = "https://test.invalid"
    for key in ("WOPALLY_SERVICE_USER_ID", "WOPALLY_WORKBENCH_API_KEY_ID", "WOPALLY_REVIEW_STANDBY_KEY_ID"):
        data[key] = "1"
    data.update(STARDUST_BUSINESS_SECRET="1"*64, WORKBENCH_BACKEND_SECRET="2"*64,
                REVIEW_WORKER_SECRET="3"*64, REVIEW_CONFIGURE_SECRET="4"*64, MATERIAL_SUBMIT_SECRET="5"*64,
                WORKBENCH_REDEEM_ENCRYPTION_KEY=base64.urlsafe_b64encode(b"6"*32).decode(),
                USER_CONFIG_ENCRYPTION_KEY=base64.urlsafe_b64encode(b"7"*32).decode().rstrip("="),
                WOPALLY_REVIEW_STANDBY_KEY_ID="2", WOPALLY_ORIGIN_IP="1.1.1.1",
                WOPALLY_API_URL="https://api.wopally.cn", WOPALLY_MODEL_BASE_URL="https://api.wopally.cn/v1",
                WOPALLY_CARD_REDEEM_PATH="/api/v1/redeem", WOPALLY_CARD_REDEEM_HISTORY_PATH="/api/v1/history")
    return data


class TestEngineRelease(unittest.TestCase):
    def test_only_private_socket(self):
        argv, env = command(fixture(), "a"*40)
        self.assertEqual(argv[argv.index("--uds")+1], "/run/ch-engine/engine.sock")
        self.assertEqual(env["STARDUST_CH_CALLBACK"], "1")
        self.assertEqual(env["STARDUST_BUSINESS_URL"], "http://127.0.0.1:18192")
        self.assertEqual(env["STARDUST_ENGINE_ONLY"], "true")
        for name in ("VERCEL", "STARDUST_CH_QUEUE", "HTTP_PROXY", "SUPABASE_SERVICE_ROLE_KEY"):
            self.assertNotIn(name, env)
        self.assertFalse(any("vercel.app" in v for v in env.values()))
        self.assertNotIn(env["STARDUST_BUSINESS_SECRET"], str(argv))

    def test_placeholders_and_unexpected_overrides_are_refused(self):
        for key in HOST | SETTINGS:
            with self.subTest(key=key), self.assertRaises(ValueError):
                command({**fixture(), key: "[SENSITIVE]"}, "a"*40)
        for key in ("STARDUST_BUSINESS_URL", "STARDUST_ENGINE_ONLY", "PYTHONPATH", "STARDUST_AI_ENGINE_URL"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                command({**fixture(), key: "unexpected"}, "a"*40)
        with self.assertRaises(ValueError):
            command({**fixture(), "WOPALLY_API_URL": "http://test.invalid"}, "a"*40)

    def test_settings_must_be_usable_by_the_corresponding_adapters(self):
        for key, value in [
            ("WOPALLY_WORKBENCH_API_KEY_ID", "2"), ("WOPALLY_REVIEW_STANDBY_KEY_ID", "0"),
            ("WOPALLY_REVIEW_STANDBY_KEY", fixture()["WOPALLY_WORKBENCH_API_KEY"]),
            ("WOPALLY_SERVICE_PASSWORD", ""), ("WOPALLY_ORIGIN_IP", "127.0.0.1"),
            ("WOPALLY_API_URL", "https://test.invalid"), ("WOPALLY_CARD_REDEEM_PATH", "//test.invalid"),
            ("WOPALLY_CARD_REDEEM_HISTORY_PATH", "/../other"), ("MATERIAL_WORKER_READY", "yes"),
            ("USER_CONFIG_ENCRYPTION_KEY", "invalid"), ("WORKBENCH_REDEEM_ENCRYPTION_KEY", "1"*44),
            ("REVIEW_WORKER_SECRET", "short"), ("STARDUST_BUSINESS_SECRET", " "*10 + "1"*64),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                command({**fixture(), key: value}, "a"*40)

    def test_independent_host_keys(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = fixture()
            for key in HOST:
                (root / key).write_text(data[key])
            config = root / "engine.json"
            config.write_text(json.dumps({key: data[key] for key in SETTINGS}))
            self.assertEqual(read_credentials(root), data)
            config.write_text(json.dumps(data))
            with self.assertRaises(ValueError):
                read_credentials(root)
            config.write_text(json.dumps({key: data[key] for key in SETTINGS if key != "WOPALLY_SERVICE_PASSWORD"}))
            with self.assertRaises(ValueError):
                read_credentials(root)

    def test_isolated_launch(self):
        for role in ("ops", "engine"):
            args = container_args("sha256:" + "a"*64, "b"*40, role)
            self.assertIn("--read-only", args)
            self.assertIn("--pull=never", args)
            self.assertEqual(args[args.index("--user")+1], "10001:10001")
            self.assertIn("/boot-" + role + ".py", args)
            self.assertFalse(set(args) & {"--publish", "-p", "-e", "--env", "--env-file", "--privileged"})
            self.assertNotIn("docker.sock", str(args))
            self.assertEqual("/run/ch-callback" in str(args), role == "engine")
            self.assertIn("/run/ch-" + role, str(args))
        with self.assertRaises(ValueError):
            container_args("sha256:" + "a"*64, "b"*40, "other")

    def test_operations_need_no_model_or_business_identity(self):
        details = {k: fixture()[k] for k in PUBLIC_SETTINGS}
        self.assertEqual(public_settings(details), details)
        for settings in [fixture(), {**details, "STARDUST_BUSINESS_SECRET":"forbidden"},
                         {**details, "SUPABASE_URL":"http://test.invalid"},
                         {**details, "SUPABASE_PUBLISHABLE_KEY":"[REDACTED]"}]:
            with self.assertRaises(ValueError):
                public_settings(settings)

    def test_readiness_uses_the_right_identity_and_route(self):
        calls = []
        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                calls.append((self.path, self.headers.get("X-Stardust-Engine")))
                ops = self.path == "/api/ops/logs"
                self.send_response(403 if ops else 200)
                self.end_headers()
                self.wfile.write(b'{"detail":"no access"}' if ops else b'{"status":"ok","skills_loaded":35}')

            def log_message(self, *args):
                pass

        with TemporaryDirectory(dir="/tmp") as tmp:
            sock = Path(tmp) / "trial.sock"
            with self.assertRaises(SystemExit):
                wait_ready("engine", sock, fixture(), timeout=.01)
            with socketserver.UnixStreamServer(str(sock), Handler) as server:
                thread = threading.Thread(target=server.serve_forever, args=(.01,), daemon=True)
                thread.start()
                try:
                    wait_ready("engine", sock, fixture(), timeout=1)
                    wait_ready("ops", sock, {}, timeout=1)
                finally:
                    server.shutdown()
                    thread.join(1)
            self.assertEqual(calls, [("/internal/direct/ai/health", "1"*64), ("/api/ops/logs", None)])
            sock.unlink()
            sock.write_text("not a socket")
            with self.assertRaises(SystemExit):
                clear_inactive_socket("invalid", sock)
            self.assertTrue(sock.is_file())

    def test_operations_api_is_separate_and_checks_capability(self):
        try:
            from fastapi.testclient import TestClient
        except ModuleNotFoundError:
            self.skipTest("run with the project environment or the release image")
        from proposal import observability
        from ops import application
        details = {k: fixture()[k] for k in PUBLIC_SETTINGS}
        with patch.dict(os.environ, {"OBSERVABILITY_ENABLED": "true"}), \
                patch.object(observability, "_get_store", lambda: None), \
                patch.object(observability, "rpc", return_value={"events":[]}) as rpc, \
                TestClient(application(details)) as client:
            for path in ("/", "/api/projects", "/api/ops/logs/unrecognized", "/openapi.json",
                         "/docs", "/internal/direct/ai/health"):
                self.assertEqual(client.get(path).status_code, 404)
            self.assertEqual(client.get("/api/ops/logs").status_code, 403)
            self.assertEqual(client.post("/api/ops/logs/archive/purge").status_code, 403)
            rpc.assert_not_called()
            response = client.get("/api/ops/logs/events?limit=7", headers={"Authorization":"Bearer " + "t"*48})
            self.assertEqual(response.json(), {"events": []})
            rpc.assert_called_once_with("t"*48, "list", {"limit":7})


if __name__ == "__main__":
    unittest.main()
