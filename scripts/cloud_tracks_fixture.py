"""Disposable PostgreSQL/PostgREST, synthetic Auth/Storage and the local Spring Boot jar."""
import base64
import json
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import ExitStack, contextmanager
from http.client import HTTPConnection, HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from test_material_postgres import UID, OTHER, SUBMIT_SECRET
from scripts.test_rag_postgrest import jwt, SECRET

ROOT = Path(__file__).resolve().parents[1]
OWNER = jwt(UID, lifetime=3600)
VISITOR = jwt(OTHER, lifetime=3600)
THIRD_UID = "00000000-0000-0000-0000-000000000003"
THIRD_TOKEN = jwt(THIRD_UID, lifetime=3600)
FIXTURE_USERS = {"Bearer " + token: uid for token, uid in (
    (OWNER, UID), (VISITOR, OTHER), (THIRD_TOKEN, THIRD_UID))}
ANON = jwt(OTHER, "anon", lifetime=3600)
BUSINESS = secrets.token_hex(32)
JAVA_SUBMIT = secrets.token_hex(32)
WORKER_TRANSPORT = secrets.token_hex(32)
WORKER = secrets.token_hex(32)
BACKEND = secrets.token_hex(32)
MIGRATIONS = [
    "stardust_agent_core", "encrypted_user_model_config", "workbench_credit_ledger", "workbench_credit_ledger_hardening",
    "workbench_backend_capability", "workbench_free_chats_policy", "workbench_registration_trial_cutoff",
    "workbench_vouchers", "workbench_paired_redemption", "workbench_existing_balance_codes",
    "lookup_card_before_provider_login", "harden_direct_switch_and_voucher_lookup",
    "material_pipeline", "enable_worker_capability_rls", "material_worker_context",
    "authorize_worker_byok_calls", "workbench_nonblocking_reconciliation", "billing_reconciliation_worker",
    "billing_reconciliation_scheduler", "billing_scheduler_signed_tick", "material_pipeline_all_skills",
    "harden_material_job_authority",
    "workbench_model_interactions", "langgraph_cloud_review", "review_scheduler_safe_update", "agent_review_evidence_and_turn_recovery",
    "restrict_worker_to_trusted_material_jobs",
    "restore_worker_interaction_capability", "agent_turn_version_references", "release_rejected_chat_trial",
    "chapter_review", "restore_workbench_user_rpc_dispatch", "workbench_direct_fallback", "retain_replaced_section_text",
    "innovation_task_admission", "java_submission_capability", "innovation_request_recovery",
    "registered_material_task_scope", "java_user_meter_capability", "java_material_worker_meter",
    "java_user_meter_receipts", "direct_receipt_recovery", "confirm_chat_draft", "direct_scheduler_origins", "project_image_intents",
    "prepare_purchase_entitlements", "grant_purchase_entitlements", "meter_purchased_project_generation",
]


def command(args, **kw):
    res = subprocess.run(args, text=True, capture_output=True, timeout=35, **kw)
    if res.returncode:
        raise RuntimeError(res.stderr[-1600:])
    return res.stdout.strip()


def http(port, path, data=None, headers=None, method=None):
    conn = HTTPConnection("127.0.0.1", port, timeout=22)
    try:
        raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        conn.request(method or ("POST" if raw is not None else "GET"), path, raw,
                     {"Content-Type": "application/json", **(headers or {})})
        res = conn.getresponse()
        body = res.read()
        return res.status, json.loads(body) if body else None
    finally:
        conn.close()


def expect(pair, status=200):
    code, data = pair
    assert code == status, (code, data)
    return data


class Stack:
    def __init__(self):
        suffix = uuid.uuid4().hex[:10]
        self.network = "cloud-tracks-" + suffix
        self.db = self.network + "-db"
        self.rest = self.network + "-rest"
        self.diagnostics = []
        self.objects = {}
        self.signed = {}
        self.java_writes = set()

    def sql(self, query):
        return command(["docker", "exec", "-i", self.db, "psql", "-Atq", "-U", "postgres",
                        "-v", "ON_ERROR_STOP=1"], input=query)

    def schema(self, *, before_scheduler=None):
        self.sql("""
        create role anon; create role authenticated; create role service_role bypassrls;
        create role authenticator login noinherit password 'fixture'; grant anon,authenticated to authenticator;
        create schema auth; create table auth.users(id uuid primary key,email text,created_at timestamptz default now());
        create function auth.uid() returns uuid language sql stable as $$
          select nullif(current_setting('request.jwt.claims',true)::jsonb->>'sub','')::uuid $$;
        grant usage on schema auth to anon,authenticated;
        create schema storage; create table storage.buckets(id text primary key,name text,public boolean,file_size_limit bigint,allowed_mime_types text[]);
        create table storage.objects(name text,bucket_id text);
        create function storage.foldername(text) returns text[] language sql immutable as $$select string_to_array($1,'/')$$;
        """)
        self.sql((ROOT / "tests/sql/offline_scheduler_extensions.sql").read_text())
        self.sql("create schema extensions; create extension pgcrypto with schema extensions")
        paths = []
        for name in MIGRATIONS:
            path, = (ROOT / "supabase/migrations").glob(f"*_{name}.sql")
            paths.append(path)
        versions = [path.name.split("_", 1)[0] for path in paths]
        if len(set(versions)) != len(paths):
            raise RuntimeError("Duplicate migration version in fixture")
        for path in sorted(paths):
            name = path.stem.split("_", 1)[1]
            if name == "direct_scheduler_origins" and before_scheduler:
                before_scheduler()

            # The pilot fixture supplies document review metadata without installing
            # the optional pgvector index. The journal migration needs these columns.
            if name == "langgraph_cloud_review":
                self.sql("alter table documents add column confirmation_origin text not null default '', "
                         "add column review_revision bigint not null default 0")
            ddl = path.read_text()
            if name == "billing_reconciliation_scheduler":
                ddl = ddl.replace("create extension if not exists pg_cron;", "").replace("create extension if not exists pg_net;", "")
            if not ddl.strip():
                raise RuntimeError(f"Empty fixture migration: {path.name}")
            try:
                self.sql(ddl)
            except RuntimeError as exc:
                raise RuntimeError(f"{path.name}: {exc}") from None
        self.sql(f"""
        insert into auth.users(id,email) values('{UID}','owner@example.invalid'),('{OTHER}','other@example.invalid'),
            ('{THIRD_UID}','third@example.invalid');
        insert into material_private.worker_capability values(true,sha256(convert_to('{WORKER}','UTF8')));
        insert into material_private.java_submission_capability values(true,sha256(convert_to('{JAVA_SUBMIT}','UTF8')));
        insert into material_private.submit_capability values(true,sha256(convert_to('{SUBMIT_SECRET}','UTF8')));
        update public.workbench_backend_capability set secret_hash=sha256(convert_to('{BACKEND}','UTF8'));
        """)

    def auth_user(self, authorization):
        owner = FIXTURE_USERS.get(authorization)
        return (200, {"id": owner, "created_at": "2026-01-01T00:00:00Z"}) if owner else (401, {})

    def java(self, path, body, token=OWNER, service=None):
        auth = service or (WORKER_TRANSPORT if path.startswith("worker/") else BUSINESS)
        return http(self.port, "/v1/" + path, body, {"Authorization": "Bearer " + token, "X-Stardust-Business": auth})

    def start(self, stack, engine_port=None, *, direct_env=None, broker=False):
        # DOCKER_CONTEXT takes precedence over DOCKER_HOST in the Docker CLI.
        context = os.environ.get("DOCKER_CONTEXT")
        endpoint = None if context else os.environ.get("DOCKER_HOST")
        if not endpoint:
            endpoint = command(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"])
        if not endpoint.startswith("unix://"):
            raise RuntimeError("A local Docker Unix socket is required")
        command(["docker", "network", "create", "--internal", self.network])
        stack.callback(command, ["docker", "network", "rm", self.network])

        def container(name, args):
            command(["docker", "run", "-d", "--rm", "--pull=never", "--network", self.network, "--name", name, *args])
            stack.callback(command, ["docker", "rm", "-f", name])

        container(self.db, ["-e", "POSTGRES_PASSWORD=fixture", "postgres:15-alpine"])
        for _ in range(60):
            ready = subprocess.run(["docker", "exec", self.db, "pg_isready", "-h", "127.0.0.1", "-U", "postgres"],
                                   capture_output=True, timeout=4)
            if ready.returncode == 0:
                break
            time.sleep(.15)
        else:
            raise RuntimeError("Fixture PostgreSQL did not start")
        self.schema()
        container(self.rest, [
            "-e", f"PGRST_DB_URI=postgres://authenticator:fixture@{self.db}:5432/postgres",
            "-e", "PGRST_DB_SCHEMAS=public", "-e", "PGRST_DB_ANON_ROLE=anon",
            "-e", "PGRST_JWT_SECRET=" + SECRET, "postgrest/postgrest:v13.0.7",
        ])

        # PostgREST stays unpublished on the internal network. Relay one HTTP
        # connection through the fixture's database container, also on that network.
        outer = self

        class LoopbackREST(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def request_once(self):
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                headers = [(k, v) for k, v in self.headers.items() if k.lower() not in {"host", "connection"}]
                wire = [f"{self.command} {self.path} HTTP/1.1", "Host: fixture", "Connection: close"]
                wire.extend(f"{k}: {v}" for k, v in headers)
                request = ("\r\n".join(wire) + "\r\n\r\n").encode() + body
                call = subprocess.run(["docker", "exec", "-i", outer.db, "nc", "-w", "15", outer.rest, "3000"],
                                      input=request, capture_output=True, timeout=20)
                if not call.stdout:
                    self.send_error(503)
                    return
                self.connection.sendall(call.stdout)

            do_GET = do_POST = do_PATCH = do_DELETE = request_once

        relay = ThreadingHTTPServer(("127.0.0.1", 0), LoopbackREST)
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        stack.callback(relay.server_close)
        stack.callback(relay.shutdown)
        restport = self.restport = relay.server_port
        self.wait(restport, "/projects", {"Authorization": "Bearer " + OWNER})
        temp = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        cert, key = temp / "cert.pem", temp / "key.pem"
        command(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=127.0.0.1", "-addext", "subjectAltName=IP:127.0.0.1",
                 "-keyout", str(key), "-out", str(cert)])
        users = FIXTURE_USERS

        class Gateway(BaseHTTPRequestHandler):
            # Match the persistent, length-delimited responses expected by the
            # JVM's pooled HTTP client, including for successive RPC writes.
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def reply(self, status, obj):
                if status == 204:
                    self.send_response(status)
                    self.end_headers()
                    return
                data = obj if isinstance(obj, bytes) else json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Content-Type", "application/octet-stream" if isinstance(obj, bytes) else "application/json")
                self.end_headers()
                self.wfile.write(data)

            def handle_call(self):
                data = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                owner = users.get(self.headers.get("Authorization"))
                if self.path == "/auth/v1/user":
                    return self.reply(*outer.auth_user(self.headers.get("Authorization")))
                if self.path.startswith("/rest/v1/"):
                    path = self.path.removeprefix("/rest/v1")
                    headers = {k: self.headers[k] for k in ("Authorization", "Range", "Prefer") if k in self.headers}
                    params = json.loads(data) if data else None
                    status, obj = http(restport, path, params, headers, self.command)
                    if (status == 200 and owner and isinstance(params, dict)
                            and params.get("p_secret") == JAVA_SUBMIT):
                        job_id = params.get("p_args", {}).get("id")
                        outer.java_writes.add((owner, path, job_id))
                    if status >= 400:
                        outer.diagnostics.append((path.split("?")[0], status, (obj or {}).get("code")))
                    return self.reply(status, obj)
                prefix = "/storage/v1/object/"
                if self.path in outer.signed:
                    verb, key = outer.signed[self.path]
                    if self.command == verb == "PUT":
                        outer.objects[key] = data
                        return self.reply(200, {})
                    if self.command == verb == "GET" and key in outer.objects:
                        return self.reply(200, outer.objects[key])
                    return self.reply(403, {})
                if self.path.startswith(prefix) and owner:
                    path = self.path.removeprefix(prefix)
                    for sign, verb in [("upload/sign/", "PUT"), ("sign/", "GET")]:
                        if self.command == "POST" and path.startswith(sign):
                            key = path.removeprefix(sign)
                            if not key.startswith(f"stardust-project-files/{owner}/"):
                                return self.reply(403, {})
                            ticket = prefix + sign + key + "?token=" + secrets.token_hex(24)
                            outer.signed[ticket] = (verb, key)
                            return self.reply(200, {"url": outer.storage + ticket})
                    if path.startswith(f"stardust-project-files/{owner}/"):
                        if self.command == "GET" and path in outer.objects:
                            return self.reply(200, outer.objects[path])
                        if self.command in {"PUT", "POST"}:
                            outer.objects[path] = data
                            return self.reply(200, {"Key": path})
                        if self.command == "DELETE" and path in outer.objects:
                            del outer.objects[path]
                            return self.reply(200, {})
                return self.reply(404, {})

            do_GET = do_POST = do_PATCH = do_PUT = do_DELETE = handle_call

        def gateway(tls=False):
            server = ThreadingHTTPServer(("127.0.0.1", 0), Gateway)
            if tls:
                ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ctx.load_cert_chain(cert, key)
                server.socket = ctx.wrap_socket(server.socket, server_side=True)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            stack.callback(server.server_close)
            stack.callback(server.shutdown)
            return ("https" if tls else "http") + f"://127.0.0.1:{server.server_port}"

        self.storage = gateway(tls=True)
        origin = gateway()
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        env = {"STARDUST_JAVA_SUBMISSION_SECRET": JAVA_SUBMIT, "SUPABASE_URL": origin,
               "SUPABASE_PUBLISHABLE_KEY": ANON, "STARDUST_BUSINESS_PORT": str(self.port),
               "STARDUST_BUSINESS_SECRET": BUSINESS, "STARDUST_BUSINESS_WORKER_SECRET": WORKER_TRANSPORT,
               "WOPALLY_WORKBENCH_API_KEY_ID": "17", "WORKBENCH_BACKEND_SECRET": BACKEND}
        jar = Path(os.environ.get("STARDUST_TEST_CLOUD_JAR", ROOT / "cloud-business/target/cloud-business.jar"))
        if not jar.is_file():
            raise RuntimeError("Build cloud-business with mvn -f cloud-business/pom.xml package")
        # Other tasks in this worktree can repackage target while Spring is still
        # loading nested classes and static assets for a long acceptance run.
        jar = Path(shutil.copyfile(jar, temp / jar.name))
        executable = shutil.which("java")
        if not executable:
            raise RuntimeError("Install JDK 17+ and add its bin directory to PATH")
        config_key = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
        jvm_args = []
        app_args = []
        self.java_log = temp / "java.log"
        log = stack.enter_context(self.java_log.open("w+"))
        if engine_port is not None:
            # The worker accepts only signed URLs on its configured HTTPS storage origin.
            # Trust the fixture certificate for this JVM alone.
            truststore = temp / "fixture.p12"
            keytool = Path(executable).resolve().with_name("keytool")
            command([str(keytool), "-importcert", "-noprompt", "-alias", "fixture", "-file", str(cert),
                     "-keystore", str(truststore), "-storepass", "fixture"])
            jvm_args = [f"-Djavax.net.ssl.trustStore={truststore}", "-Djavax.net.ssl.trustStorePassword=fixture"]
            env.update(SUPABASE_URL=self.storage,
                       STARDUST_AI_ENGINE_URL=f"http://127.0.0.1:{engine_port}",
                       MATERIAL_SUBMIT_SECRET=SUBMIT_SECRET, MATERIAL_PIPELINE_ENABLED="true",
                       MATERIAL_WORKER_READY="true", MATERIAL_HARDENED_READY="true",
                       MATERIAL_PLATFORM_JOBS_READY="true", USER_CONFIG_ENCRYPTION_KEY=config_key)
            env.update(direct_env or {})
            app_args = ["--stardust.direct=true",
                        "--logging.level.org.springframework.web.servlet.mvc.method.annotation.RequestMappingHandlerMapping=TRACE"]
        java_env = env
        if broker:
            if engine_port is None or direct_env:
                raise ValueError("The broker fixture owns its complete direct-mode environment")
            from runpy import run_path
            base = run_path(str(ROOT / "infra/cloud-business/start.py"))["BASE"]
            assert set(base) == {"SUPABASE_URL", "SUPABASE_PUBLISHABLE_KEY", "STARDUST_BUSINESS_SECRET",
                                 "STARDUST_BUSINESS_WORKER_SECRET", "STARDUST_JAVA_SUBMISSION_SECRET"}
            credentials = temp / "credentials"
            credentials.mkdir(mode=0o700)
            for name in base:
                file = credentials / name
                file.touch(mode=0o600)
                file.write_text(env[name])
            assert len(list(credentials.iterdir())) == 5
            java_env = {key: env[key] for key in ("STARDUST_BUSINESS_PORT", "STARDUST_AI_ENGINE_URL",
                        "MATERIAL_PIPELINE_ENABLED", "MATERIAL_HARDENED_READY", "MATERIAL_WORKER_READY",
                        "MATERIAL_PLATFORM_JOBS_READY")}
            java_env.update(SPRING_CONFIG_IMPORT=f"configtree:{credentials}/", STARDUST_CREDENTIAL_BROKER="true")
            env["STARDUST_CREDENTIAL_BROKER"] = "true"
        self.broker = broker
        java = subprocess.Popen([executable, *jvm_args, "-jar", str(jar), *app_args], cwd=ROOT,
                                env=java_env, stdout=log, stderr=log)

        def stop():
            java.terminate()
            try:
                java.wait(8)
            except subprocess.TimeoutExpired:
                java.kill()
                java.wait()

        stack.callback(stop)
        try:
            self.wait(self.port, "/health", {}, startup=java)
        except RuntimeError:
            log.seek(0)
            raise RuntimeError(log.read()[-2000:]) from None
        self.env = {**env, "SUPABASE_URL": self.storage, "SSL_CERT_FILE": str(cert),
                    "STARDUST_BUSINESS_URL": f"http://127.0.0.1:{self.port}", "MATERIAL_API_URL": origin,
                    "MATERIAL_SUBMIT_SECRET": SUBMIT_SECRET, "MATERIAL_WORKER_SECRET": WORKER,
                    "MATERIAL_PIPELINE_ENABLED": "true", "MATERIAL_WORKER_READY": "true", "MATERIAL_HARDENED_READY": "true",
                    "USER_CONFIG_ENCRYPTION_KEY": config_key,
                    "PROPOSAL_AGENT_TEMP_DIR": str(temp / "cache"), "PROPOSAL_AGENT_DATA_DIR": str(temp / "data")}
        # The web process uses its legacy raw reader. Only the JVM starts with
        # the capability accepted by the observed admission and apply RPCs.
        del self.env["STARDUST_JAVA_SUBMISSION_SECRET"]

    @staticmethod
    def wait(port, path, headers, *, startup=None):
        deadline = time.monotonic() + (120 if startup else 30)
        while time.monotonic() < deadline:
            if startup is not None and startup.poll() is not None:
                raise RuntimeError("Fixture JVM exited during startup")
            try:
                if http(port, path, headers=headers)[0] == 200:
                    return
            except (OSError, HTTPException, ValueError):
                pass
            time.sleep(.15)
        raise RuntimeError("Fixture never ready: " + path)


class RegisteredUserStack(Stack):
    def schema(self):
        super().schema()
        # The loopback Auth protocol adapter returns the real principal and signup
        # date. PostgREST verifies the JWT before auth.uid() can select that row.
        self.sql("""
            create function public.fixture_identity() returns jsonb language sql
            security definer set search_path='' as $$
              select jsonb_build_object('id',id,'created_at',created_at) from auth.users where id=auth.uid()
            $$;
            revoke all on function public.fixture_identity() from public, anon;
            grant execute on function public.fixture_identity() to authenticated;
        """)

    def auth_user(self, authorization):
        status, user = http(self.restport, "/rpc/fixture_identity", {},
                            {"Authorization": authorization or ""})
        return (200, user) if status == 200 and user else (401, {})


@contextmanager
def local(*, engine_port=None, broker=False):
    with ExitStack() as stack:
        fixture = RegisteredUserStack() if broker else Stack()
        fixture.start(stack, engine_port=engine_port, broker=broker)
        yield fixture
