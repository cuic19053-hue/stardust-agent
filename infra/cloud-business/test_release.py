import base64
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from hashlib import sha256
from io import BytesIO
import os
import runpy
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import package
import start


def archive(entries):
    buf = BytesIO()
    with ZipFile(buf, "w") as jar:
        for name, data in entries.items():
            jar.writestr(name, data)
    return buf.getvalue()


HEADER = bytes.fromhex("cafebabe0000003d")
MANIFEST = ("Start-Class: website.stardust.cloud.CloudApplication\n"
            "Main-Class: org.springframework.boot.loader.launch.JarLauncher\n")
BASE_ENTRIES = {
    "META-INF/MANIFEST.MF": MANIFEST,
    package.APP + "CloudApplication.class": HEADER,
    package.APP + "CloudIdentity.class": HEADER + b"STARDUST_BUSINESS_WORKER_SECRET",
    package.APP + "CloudDatabaseBroker.class": HEADER + b"STARDUST_JAVA_SUBMISSION_SECRET",
    package.APP + "CloudWorkerMeter.class": HEADER + b"material_java_worker_meter",
}
# Independent expectations for the systemd/JVM boundary.
COMPAT = {"SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "STARDUST_BUSINESS_SECRET",
          "STARDUST_BUSINESS_WORKER_SECRET", "STARDUST_JAVA_SUBMISSION_SECRET"}
GRANTS = {"MATERIAL_SUBMIT_SECRET", "WORKBENCH_BACKEND_SECRET", "USER_CONFIG_ENCRYPTION_KEY",
          "WOPALLY_WORKBENCH_API_KEY_ID", "WOPALLY_WORKBENCH_API_KEY", "WOPALLY_SERVICE_ACCESS_TOKEN",
          "WORKBENCH_REDEEM_ENCRYPTION_KEY", "REVIEW_WORKER_SECRET", "REVIEW_CONFIGURE_SECRET"}
CARD_GRANTS = {"WORKBENCH_BACKEND_SECRET", "WOPALLY_SERVICE_ACCESS_TOKEN", "WORKBENCH_REDEEM_ENCRYPTION_KEY"}
FLAGS = {
    "WOPALLY_REDEEM_API_VERIFIED": "true", "WOPALLY_CARD_SHOP_URL": "https://shop.example.test",
    "WOPALLY_CARD_REDEEM_PATH": "/redeem", "WOPALLY_CARD_REDEEM_HISTORY_PATH": "/history",
    "WOPALLY_MODEL_BASE_URL": "https://models.example.test", "WOPALLY_SERVICE_USER_ID": "99",
    "WOPALLY_ALLOWED_CARD_VALUES_CNY": "12", "WORKBENCH_SHOW_SHOP_LINK": "true",
    "WORKBENCH_VOUCHERS_APPROVED": "true", "WORKBENCH_VOUCHERS_PAUSED": "false",
    "WORKBENCH_MODEL_BUNDLE_READY": "true", "WORKBENCH_MODEL_BUNDLE_PAUSED": "false",
    "WORKBENCH_CARD_REDEMPTION_APPROVED": "true", "WORKBENCH_CARD_REDEMPTION_PAUSED": "false",
    "STARDUST_SCHEDULER_PUBLIC_ORIGIN": "https://workbench.example.test", "CLOUD_REVIEW_ENABLED": "true",
    "BILLING_BACKGROUND_RECONCILIATION": "true", "STARDUST_MATERIAL_QA_PROVIDER": "deepseek",
}


class ReleaseTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)

    def test_scan_is_mandatory_in_both_modes(self):
        for mode in ("compat", "direct"):
            for name, data in {
                package.APP + "CloudIdentity.class": HEADER + b"STARDUST_BUSINESS_WORKER_SECRET WORKBENCH_BACKEND_SECRET",
                package.APP + "DirectProjectFiles.class": HEADER + b"WOPALLY_REVIEW_STANDBY_KEY_ID",
                package.CLASSES + "other.properties": b"reader=${material.submit-secret:}",
                "BOOT-INF/lib/extra.jar": archive({"helper.class": HEADER + b"SUPABASE_SERVICE_ROLE_KEY"}),
            }.items():
                with self.subTest(mode=mode, entry=name), self.assertRaisesRegex(SystemExit, "Unapproved dependency"):
                    package.verify_jar(BytesIO(archive({**BASE_ENTRIES, name: data})), mode)

    def test_grants_cannot_bypass_scanning_or_require_an_optional_credential(self):
        self.assertTrue(start.DIRECT_SECRETS.issubset(package.DIRECT_READERS))
        with patch.object(sys, "argv", ["package.py", "--credential", "MATERIAL_SUBMIT_SECRET"]), \
                self.assertRaises(SystemExit):
            package.main()
        for mode in ("compat", "direct"):
            entry = {package.APP + "DirectProjectFiles.class": HEADER + b"${MATERIAL_SUBMIT_SECRET}"}
            with self.subTest(mode=mode), self.assertRaisesRegex(SystemExit, "optional credential"):
                package.verify_jar(BytesIO(archive({**BASE_ENTRIES, **entry})), mode)

    def test_required_artifact_contract(self):
        package.verify_jar(BytesIO(archive(BASE_ENTRIES)))
        with self.assertRaisesRegex(SystemExit, "missing required classes"):
            package.verify_jar(BytesIO(archive(BASE_ENTRIES)), "direct")
        for name, data, error in [
            ("META-INF/MANIFEST.MF", "", "executable Spring Boot"),
            (package.APP + "CloudWorkerMeter.class", HEADER, "material_java_worker_meter"),
            (package.APP + "Other.class", bytes.fromhex("cafebabe00000041"), "Java-17"),
        ]:
            with self.subTest(entry=name), self.assertRaisesRegex(SystemExit, error):
                package.verify_jar(BytesIO(archive({**BASE_ENTRIES, name: data})))

    def test_only_a_runtime_class_condition_can_authorize_a_reader(self):
        annotation = self.temp / "ConditionalOnProperty.java"
        annotation.write_text("""
            package org.springframework.boot.autoconfigure.condition;
            import java.lang.annotation.*;
            @Retention(RetentionPolicy.RUNTIME) @Target({ElementType.TYPE, ElementType.METHOD})
            public @interface ConditionalOnProperty {
                String[] name(); String havingValue(); boolean matchIfMissing() default false;
            }""")
        guard = '@ConditionalOnProperty(name="stardust.direct-workbench",havingValue="true")'
        forms = {"Good": (guard, ""), "Method": ("", guard), "Ungated": ("", ""),
                 "DefaultOn": (guard[:-1] + ",matchIfMissing=true)", ""),
                 "False": (guard.replace('="true"', '="false"'), "")}
        sources = [annotation]
        for bean, (on_class, on_method) in forms.items():
            source = self.temp / (bean + ".java")
            source.write_text("import org.springframework.boot.autoconfigure.condition.ConditionalOnProperty;\n"
                              + f"{on_class} class {bean} {{ {on_method} String read()"
                              + ' { return "MATERIAL_SUBMIT_SECRET"; } }')
            sources.append(source)
        jdk = os.environ.get("JAVA_HOME")
        subprocess.run([Path(jdk) / "bin/javac" if jdk else "javac", "--release", "17",
                        "-d", self.temp, *sources], check=True)
        for bean in forms:
            data = (self.temp / (bean + ".class")).read_bytes()
            if bean == "Good":
                package.verify_direct_conditions({bean: data})
            else:
                with self.subTest(bean=bean), self.assertRaisesRegex(SystemExit, "must be conditional"):
                    package.verify_direct_conditions({bean: data})

    def test_packaged_units_and_launcher_agree(self):
        jar = self.temp / "candidate.jar"
        jar.write_bytes(archive(BASE_ENTRIES))
        stage = self.temp / "infra"
        shutil.copytree(package.HERE, stage, ignore=shutil.ignore_patterns("dist", "__pycache__"))
        with patch.object(sys, "argv", ["package.py"]), patch.object(package, "ARTIFACT", jar), \
                patch.object(package, "HERE", stage):
            package.main()
        release, = (stage / "dist").iterdir()
        self.assert_unit(release, "compat", COMPAT)

    def assert_unit(self, release, mode, expected):
        service = "stardust-cloud-business" if mode == "compat" else "stardust-cloud-business-direct"
        self.assertEqual(list(release.glob("*.service")), [release / (service + ".service")])
        lines = (release / (service + ".service")).read_text().splitlines()
        self.assertIn(f"WorkingDirectory=/opt/{service}/current", lines)
        self.assertIn(f"LogNamespace={service}", lines)
        self.assertIn(f"EnvironmentFile=/opt/{service}/current/release.env", lines)
        mounts = [s.removeprefix("LoadCredential=") for s in lines if s.startswith("LoadCredential=")]
        self.assertCountEqual(mounts, [f"{k}:/etc/stardust-cloud-business/{'direct' if k not in COMPAT else 'runtime'}/{k}"
                                       for k in expected])
        self.assertIn(f"ExecStart=/usr/bin/python3 -I start.py {mode}", lines)
        sums = (release / "SHA256SUMS").read_bytes()
        self.assertEqual(sha256(sums).hexdigest(), release.name)
        for line in sums.decode().splitlines():
            digest, name = line.split("  ")
            self.assertEqual(sha256((release / name).read_bytes()).hexdigest(), digest)

    def test_real_releases(self):
        jar = Path(os.environ.get("STARDUST_TEST_CLOUD_JAR", package.ARTIFACT))
        if "STARDUST_TEST_CLOUD_JAR" not in os.environ and not jar.exists():
            self.skipTest("Build the cloud-business Maven JAR for the release integration test.")
        for mode, extra in (("compat", set()), ("direct", set()), ("direct", CARD_GRANTS), ("direct", GRANTS)):
            with self.subTest(mode=mode, grants=sorted(extra)):
                stage = self.temp / f"{mode}-{len(extra)}"
                shutil.copytree(package.HERE, stage, ignore=shutil.ignore_patterns("dist", "__pycache__"))
                options = [arg for name in sorted(extra) for arg in ("--credential", name)]
                with patch.object(sys, "argv", ["package.py", "--mode", mode, *options]), patch.object(package, "ARTIFACT", jar), \
                        patch.object(package, "HERE", stage):
                    package.main()
                release, = (stage / "dist").iterdir()
                self.assert_unit(release, mode, COMPAT | extra)
                self.probe_runtime(release, mode, COMPAT | extra)

    def probe_runtime(self, release, mode, names):
        credentials = release.parent / "synthetic-credentials"
        credentials.mkdir()
        for name in names:
            value = sha256(("fixture-" + name).encode()).hexdigest()
            if name == "SUPABASE_URL":
                value = "https://127.0.0.1:1"
            if name == "WOPALLY_WORKBENCH_API_KEY_ID":
                value = "17"
            if name in ("USER_CONFIG_ENCRYPTION_KEY", "WORKBENCH_REDEEM_ENCRYPTION_KEY"):
                value = base64.urlsafe_b64encode(sha256(name.encode()).digest()).decode()
            (credentials / name).write_text(value)
        enabled = "WOPALLY_WORKBENCH_API_KEY" in names
        primary = (credentials / "STARDUST_BUSINESS_SECRET").read_text()

        engine_calls = []

        class Engine(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                valid = self.path == "/internal/direct/engine-capabilities" and self.headers.get("X-Stardust-Engine") == primary
                engine_calls.append((self.path, valid))
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                body = json.dumps({"preset_enabled": enabled}).encode()
                self.send_response(200 if valid else 403)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        engine = ThreadingHTTPServer(("127.0.0.1", 0), Engine)
        Thread(target=engine.serve_forever, daemon=True).start()
        self.addCleanup(engine.server_close)
        self.addCleanup(engine.shutdown)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        launch = runpy.run_path(str(release / "start.py"))["launch"]
        args, env = launch(mode, {"CREDENTIALS_DIRECTORY": str(credentials), **FLAGS,
                                  "STARDUST_SOURCE_COMMIT": "fixture", "STARDUST_BUSINESS_PORT": str(port),
                                  "STARDUST_AI_ENGINE_URL": f"http://127.0.0.1:{engine.server_port}"})
        # The compatibility unit normally owns 18091. Keep the test local to its port.
        if mode == "compat":
            env["STARDUST_BUSINESS_PORT"] = str(port)
        jdk = os.environ.get("JAVA_HOME")
        args[0] = str(Path(jdk) / "bin/java") if jdk else shutil.which("java")

        def request(method, route, credential=None):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=4)
            try:
                headers = {"X-Stardust-Business": (credentials / credential).read_text()} if credential else {}
                conn.request(method, route, headers=headers)
                response = conn.getresponse()
                return response.status, json.loads(response.read())
            finally:
                conn.close()

        with tempfile.TemporaryFile() as log:
            jvm = subprocess.Popen(args, env=env, cwd=release, stdout=log, stderr=subprocess.STDOUT)
            try:
                deadline = time.monotonic() + 90
                while time.monotonic() < deadline and jvm.poll() is None:
                    try:
                        if request("GET", "/health")[1]["commit"] == "fixture":
                            break
                    except (OSError, http.client.HTTPException):
                        time.sleep(0.2)
                else:
                    self.fail(f"{mode} JVM failed to become ready")
                status, config = request("GET", "/api/config")
                self.assertEqual(status, 200 if mode == "direct" else 403)
                if mode == "direct":
                    self.assertTrue(config["direct_spring"])
                    self.assertIn(("/internal/direct/engine-capabilities", True), engine_calls)
                    self.assertEqual(config["preset_enabled"], enabled)
                    self.assertEqual(config["voucher_redemption_enabled"], enabled)
                    self.assertEqual(config["card_redemption_enabled"], CARD_GRANTS <= names)
                    self.assertEqual(config["card_shop_url"], FLAGS["WOPALLY_CARD_SHOP_URL"] if CARD_GRANTS <= names else "")
                    self.assertEqual(config["supabase_publishable_key"], (credentials / "SUPABASE_PUBLISHABLE_KEY").read_text())
                    for name in names - {"SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY"}:
                        self.assertNotIn((credentials / name).read_text(), json.dumps(config))
                self.assertEqual(request("POST", "/v1/session", "STARDUST_BUSINESS_SECRET")[0], 401)
                self.assertEqual(request("POST", "/v1/session", "STARDUST_BUSINESS_WORKER_SECRET")[0], 403)
                self.assertEqual(request("POST", "/v1/worker/heartbeat", "STARDUST_BUSINESS_WORKER_SECRET")[0], 401)
            finally:
                jvm.terminate()
                try:
                    jvm.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    jvm.kill()
                    jvm.wait()

    def test_explicit_grants_and_settings_are_isolated_by_mode(self):
        ambient = {"CREDENTIALS_DIRECTORY": str(self.temp), "STARDUST_SOURCE_COMMIT": "fixture", **FLAGS,
                   "STARDUST_DIRECT_WORKBENCH": "true", "SUPABASE_SERVICE_ROLE_KEY": "ambient",
                   "JAVA_TOOL_OPTIONS": "-Dstardust.direct=true", "SPRING_APPLICATION_JSON": "polluted",
                   "STARDUST_BUSINESS_PORT": "19100", "WOPALLY_SERVICE_PASSWORD": "ambient-fixture"}
        for name in COMPAT:
            (self.temp / name).write_text("fixture")
        args, env = start.launch("compat", ambient)
        self.assertEqual(args[-1], "--stardust.direct-workbench=false")
        self.assertEqual(env["STARDUST_BUSINESS_PORT"], "18091")
        self.assertEqual(set(env), {"SPRING_CONFIG_IMPORT", "STARDUST_SOURCE_COMMIT", "STARDUST_LISTEN_ADDRESS",
                                    "STARDUST_BUSINESS_PORT"})
        self.assertEqual(start.launch("direct", {k: v for k, v in ambient.items()
                                                if k != "STARDUST_BUSINESS_PORT"})[1]["STARDUST_BUSINESS_PORT"], "18092")
        for name in GRANTS:
            (self.temp / name).write_text("fixture")
        args, env = start.launch("direct", ambient)
        self.assertEqual(args[-1], "--stardust.direct-workbench=true")
        self.assertEqual(env["STARDUST_BUSINESS_PORT"], "19100")
        self.assertEqual({k: env[k] for k in FLAGS}, FLAGS)
        self.assertTrue(set(env).isdisjoint(COMPAT | GRANTS | {"JAVA_TOOL_OPTIONS", "SPRING_APPLICATION_JSON",
                                                               "WOPALLY_SERVICE_PASSWORD", "SUPABASE_SERVICE_ROLE_KEY"}))
        with self.assertRaisesRegex(SystemExit, "credentials do not match"):
            start.launch("compat", ambient)
        (self.temp / "SUPABASE_SERVICE_ROLE_KEY").write_text("fixture")
        with self.assertRaisesRegex(SystemExit, "credentials do not match"):
            start.launch("direct", ambient)
        (self.temp / "SUPABASE_SERVICE_ROLE_KEY").unlink()
        (self.temp / "STARDUST_BUSINESS_WORKER_SECRET").unlink()
        with self.assertRaisesRegex(SystemExit, "credentials do not match"):
            start.launch("direct", ambient)
