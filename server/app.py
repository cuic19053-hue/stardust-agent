from __future__ import annotations

import base64
import json
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from decimal import Decimal, InvalidOperation
from pathlib import Path
from contextlib import asynccontextmanager
from typing import Any, Callable, Literal, TypeVar

from cryptography.exceptions import InvalidTag
from fastapi import FastAPI, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
import mimetypes
from pydantic import BaseModel, Field
from fastapi.exceptions import RequestValidationError

ROOT = Path(__file__).resolve().parents[1]
SERVER_DIR = Path(__file__).resolve().parent
STATIC_DIR = SERVER_DIR / "static"
ASSET_VERSIONS = {
    name: hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:16]
    for name in ("auth-entry.js", "file-transfer.js", "app.js", "app.css", "material.js", "review.js", "amendment-agents.js", "material-upload.js", "draft-recovery.js", "section-edits.js", "fact-edits.js", "word-export.js",
                 "student-intake-demo.js", "student-intake-demo.css", "student-intake-demo.json",
                 "student-intake-local.js", "student-intake-worker.js", "student-intake-local.css",
                 "intake-0p5b-v1/model.json")
}
LOCAL_INTAKE_SCRIPT_SRI = "sha256-" + base64.b64encode(
    hashlib.sha256((STATIC_DIR / "student-intake-local.js").read_bytes()).digest()
).decode("ascii")
MICRO_CNY_PER_CREDIT = 100_000  # 1 CNY = 10 workbench credits
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(SERVER_DIR) not in sys.path:
    sys.path.insert(0, str(SERVER_DIR))

from proposal import cloud_business, deepseek_fallback, material_acceptance, review_standby
from proposal.agent import (DEFINITE_HTTP_REJECTIONS, LOCAL_MODEL_TIMEOUT_MESSAGE, ModelRequestRejected,
                            ModelUnavailable, OllamaAgent, _http_model_error, _watch_stream_deadline)
from proposal.agent_journal import JournalConflict
from proposal.document_selection import document_removal_fields
from proposal.notice_citations import document_citation
from proposal.documents import ALLOWED_EXTENSIONS, MAX_REVIEW_CHARS, MAX_UPLOAD_BYTES, Extraction, extract_file
from proposal.export_api import register_export_api
from proposal import fact_updates, observability, student_intake_workbench as intake
from proposal.ops_api import register_ops_api
from proposal.chat_drafts import register_chat_drafts
from proposal.credit_security import (
    CreditSecurityConfigError,
    card_code_digest,
    decrypt_card_code,
    encrypt_card_code,
    extract_workbench_voucher_code,
    normalize_card_code,
    workbench_voucher_digest,
)
from proposal.retrieval import ProjectRetriever
from proposal.private_embeddings import (
    CloudPrivateEmbedder, private_embedding_configured, private_embedding_consent, private_embedding_project,
)
from utils.skill_cards import build_skill_cards, infer_honor_variant, infer_task_type
from proposal.storage import (CreditRateLimitError, DocumentFileCleanupPending, InsufficientCreditsError, PendingUsageError,
                              ProjectFileCleanupPending, ProjectRemovedError, Store, prepare_project_folder)
from proposal.supabase_store import DocumentRegistrationRejected, SupabaseStore, request_identity
from proposal.workbench_metering import WorkbenchMeter
from proposal.workbench_models import text_model
from proposal import bailian
from proposal.workbench_images import generate_image, generate_image_deferred, generate_custom_image, image_credentials
from proposal.wopally_usage import UsageUnavailable, WopallyUsage
from proposal.official_pricing import official_v1_charge, official_2x_charge
from proposal.wopally_transport import wopally_urlopen
from proposal.tools import ProposalTools
from proposal.jobs import GenerationJobRunner
from proposal.local_chat_api import LocalChatAPI, register_local_chat_api
from proposal.sections import (
    MAX_MANUAL_SECTION_LENGTH, SECTION_LENGTH_NOTICE, SectionProjectMissing,
    check_section_revision, save_manual_section, write_section,
)
from proposal.materials import MaterialConflict, enabled as material_enabled, worker_ready as material_worker_ready
from proposal.skills import normalize_skill_id, registry as skill_registry, valid_fact_key
from proposal.wopally_client import WopallyCardRejected, WopallyClient, WopallyUnavailable
from proposal.material_worker_proxy import (
    MaterialWorkerBridge,
    MaterialWorkerBridgeError,
    MaterialWorkerMeterStore,
)
from proposal.model_config_security import decrypt_config
from proposal.material_network import safe_urlopen
from proposal.material_figures import FigureSpec

try:
    from utils.dispatcher import Dispatcher
except Exception:  # pragma: no cover - runtime diagnostic endpoint only
    Dispatcher = None  # type: ignore[assignment,misc]


class CreateProject(BaseModel):
    title: str = Field(default="", max_length=160)
    level: str = Field(default="", max_length=40)
    discipline: str = Field(default="", max_length=100)
    school: str = Field(default="", max_length=120)
    has_template: bool | None = None
    skill_id: str = Field(default="", max_length=100)
    initial_request: str = Field(default="", max_length=4000)


class RouteRequest(BaseModel):
    query: str = Field(min_length=1, max_length=4000)


class PaperSearchInput(BaseModel):
    query: str = ""
    limit: int = 5


class ConversationSkillInput(BaseModel):
    skill_id: str = Field(min_length=1, max_length=100)


class LLMConfigInput(BaseModel):
    provider: Literal["ollama", "openai_compatible", "preset"] = "preset"
    model: str = Field(default="deepseek-chat", max_length=160)
    base_url: str = Field(default="", max_length=500)
    api_key: str = Field(default="", max_length=1000)
    image_model: str = Field(default="", max_length=160)
    image_base_url: str = Field(default="", max_length=500)
    image_api_key: str = Field(default="", max_length=1000)
    image_reuse_text: bool = False


class MaterialWorkerProxyInput(BaseModel):
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    lease: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_body: dict[str, Any]


class MaterialWorkerImageInput(BaseModel):
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    lease: str = Field(pattern=r"^[a-f0-9]{32}$")
    prompt: str = Field(min_length=1, max_length=2000)


class MaterialWorkerSettleInput(BaseModel):
    job_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    lease: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_id: str = Field(pattern=r"^o(?:2x1|90v1)_[a-f0-9]{32}$")
    model: Literal["deepseek-v4-flash", "deepseek-v4.1-flash", "gpt-image-2"]


class MaterialSwitchInput(BaseModel):
    id: str = Field(pattern=r"^[a-f0-9]{32}$")
    lease: str = Field(pattern=r"^[a-f0-9]{32}$")
    request_id: str = Field(pattern=r"^o2x1_[a-f0-9]{32}$")
    owner_id: str = Field(pattern=r"^[a-f0-9-]{36}$")
    api_key_id: int = Field(gt=0, strict=True)


class TrialChatConfig(BaseModel):
    # An explicit selector keeps an older engine from treating a trial as the paid preset.
    provider: Literal["platform_trial"]


class ChatInput(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    llm_config: LLMConfigInput | TrialChatConfig | None = None
    stream: bool = False
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=160)
    resume_turn_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")


class BillingReceiptInput(BaseModel):
    request_id: str = Field(pattern=r"^(?:o2x1_|o90v1_|m12_)?[a-f0-9]{32}$")


class LLMRequest(BaseModel):
    llm_config: LLMConfigInput | None = None


class StorageDocumentInput(BaseModel):
    document_id: str = Field(min_length=12, max_length=80)
    original_name: str = Field(min_length=1, max_length=255)
    storage_path: str = Field(min_length=8, max_length=600)
    kind: Literal["source", "template", "photo", "official"] = "source"
    content_type: str = Field(default="", max_length=150)
    is_leader: bool = False
    process_now: bool = True


class AuthLoginInput(BaseModel):
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=1, max_length=200)


class AuthSignupInput(BaseModel):
    email: str = Field(min_length=3, max_length=120)
    password: str = Field(min_length=8, max_length=200)
    captcha_token: str | None = None


class DiagramProposalInput(BaseModel):
    title: str = Field(default="技术路线图", max_length=100)
    llm_config: LLMConfigInput | None = None


class GenerateImageInput(BaseModel):
    prompt: str = Field(min_length=5, max_length=2000)
    llm_config: LLMConfigInput | None = None


class ConfirmDocument(BaseModel):
    confirmed: bool
    corrected_text: str | None = Field(default=None, max_length=MAX_REVIEW_CHARS)
    expected_revision: int | None = Field(default=None, ge=0)


class ProjectUpdate(BaseModel):
    title: str | None = Field(default=None, max_length=160)
    level: str | None = Field(default=None, max_length=40)
    discipline: str | None = Field(default=None, max_length=100)
    school: str | None = Field(default=None, max_length=120)


class FactFormBase(BaseModel):
    facts: dict[str, str] = Field(max_length=100)
    project: dict[str, str] = Field(max_length=4)


class ProjectFactForm(BaseModel):
    project: ProjectUpdate
    facts: dict[str, str]
    expected_revision: int = Field(ge=0)
    base: FactFormBase | None = None
    supersedes_pending_save: bool = False


class OutlineUpdate(BaseModel):
    outline: list[dict[str, str]]
    base_outline: list[dict[str, str]] | None = None
    expected_revision: int | None = Field(default=None, ge=0)


class SectionPrecondition(BaseModel):
    expected_revision: int | None = Field(default=None, ge=0)
    # Older generated chapters can exceed the current limit for new edits.
    base_content: str | None = None


class SectionUpdate(SectionPrecondition):
    content: str = Field(max_length=MAX_MANUAL_SECTION_LENGTH)


class CreateJobInput(BaseModel):
    idempotency_key: str = Field(default="", max_length=120)
    llm_config: LLMConfigInput | None = None


class FactConfirm(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    value: str = Field(min_length=1, max_length=2000)
    source_quote: str = Field(min_length=4, max_length=600)


class DiagramInput(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    nodes: list[str] = Field(min_length=2, max_length=12)
    diagram_id: str = Field(default="", max_length=80)


class ReferenceConfirm(BaseModel):
    title: str = Field(min_length=3, max_length=500)
    authors: list[str] = Field(default_factory=list)
    year: int | None = None
    venue: str = Field(default="", max_length=300)
    doi: str = Field(default="", max_length=200)
    url: str = Field(default="", max_length=1000)
    abstract: str = Field(default="", max_length=5000)
    source_type: str = Field(default="paper", max_length=40)
    published_at: str = Field(default="", max_length=80)


class OfficialURLInput(BaseModel):
    url: str = Field(min_length=12, max_length=2000)


SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_PUBLISHABLE_KEY = os.environ.get("SUPABASE_PUBLISHABLE_KEY", "")
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
CLOUD_MODE = bool(SUPABASE_URL and SUPABASE_PUBLISHABLE_KEY)
from proposal.material_release_gate import gate_cloud_material_api, platform_material_jobs_ready
gate_cloud_material_api(CLOUD_MODE)
store = (
    SupabaseStore(SUPABASE_URL, SUPABASE_PUBLISHABLE_KEY)
    if CLOUD_MODE
    else Store()
)
retriever = ProjectRetriever(store, CloudPrivateEmbedder() if CLOUD_MODE else None)
tools = ProposalTools(store, retriever)
agent = OllamaAgent(store, tools)
job_runner = GenerationJobRunner(store)


def _current_job_runner() -> GenerationJobRunner:
    global job_runner
    if job_runner.store is not store:
        job_runner = GenerationJobRunner(store)
    return job_runner
dispatcher = Dispatcher() if Dispatcher else None

@asynccontextmanager
async def lifespan(application):
    import httpx
    async with httpx.AsyncClient(
        timeout=15, follow_redirects=False,
        headers={"Cookie": ""},
        limits=httpx.Limits(max_connections=40, max_keepalive_connections=10, keepalive_expiry=30),
    ) as client:
        application.state.auth_http = client
        yield
        application.state.auth_http = None
        local_chat_service.close()


@asynccontextmanager
async def auth_http():
    client = getattr(app.state, "auth_http", None)
    if client is not None:
        yield client
    else:
        # 兼容禁用 ASGI lifespan 的运行器和单元测试。
        import httpx
        async with httpx.AsyncClient(timeout=15, follow_redirects=False, headers={"Cookie": ""}) as client:
            yield client


app = FastAPI(
    lifespan=lifespan,
    title="大学生申报材料 Agent",
    description="本地优先的申报材料工作台：Skill 自动路由、资料识别、项目内检索、章节写作与 Word 草稿。",
    version="0.1.0",
    docs_url=None if CLOUD_MODE else "/docs",
    redoc_url=None if CLOUD_MODE else "/redoc",
    openapi_url=None if CLOUD_MODE else "/openapi.json",
)
logger = logging.getLogger("proposal_agent.credits")
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
observability.configure(lambda: store)
register_ops_api(app)
local_chat_service = LocalChatAPI(
    lambda: store,
    lambda: OllamaAgent(store, tools, base_url=agent.base_url, model=agent.model),
    lambda: CLOUD_MODE,
)
register_local_chat_api(app, local_chat_service)
from proposal.amendment_api import register_amendment_api
from proposal.review_api import register_review_api
register_review_api(app, lambda: store, lambda: CLOUD_MODE, lambda: _platform_bundle_ready(require_ledger=False))

register_amendment_api(
    app, lambda: store, lambda project_id: _safe_project(project_id), LLMConfigInput,
    lambda *args: _metered_invoke(*args),
)

@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    # Pydantic 默认把 input 回显；凭据接口不能回显 Key、密码或 token。
    detail = "请求字段格式不正确，请检查输入。"
    if getattr(request.scope.get("route"), "name", None) == "update_section" and any(
        e["loc"] == ("body", "content") and e["type"] == "string_too_long" for e in exc.errors()
    ):
        detail = SECTION_LENGTH_NOTICE
    return JSONResponse({"detail": detail}, status_code=422,
                        headers={"Cache-Control": "no-store"})


@app.middleware("http")
async def require_supabase_session(request: Request, call_next):
    from proposal.direct_engine import ai_policy_path, authorize
    from proposal.direct_billing_broker import billing_policy_path
    if request.url.hostname == "stardust-agent.vercel.app":
        if request.method in {"GET", "HEAD"}:
            return RedirectResponse(request.url.replace(scheme="https", netloc="agent.stardust.website"))
        return JSONResponse({"detail": "请在 agent.stardust.website 使用工作台。"}, status_code=410)
    rejection = authorize(request)
    if rejection is not None:
        return rejection
    gateway_token = os.environ.get("STARDUST_LOCAL_GATEWAY_TOKEN")
    if not CLOUD_MODE and gateway_token:
        if not secrets.compare_digest(
            request.headers.get("x-stardust-gateway", "").encode(), gateway_token.encode()
        ):
            return JSONResponse({"detail": "请从本地 Java 工作台进入。"}, status_code=403)
    path = (ai_policy_path(request.method, request.url.path)
            or billing_policy_path(request.method, request.url.path) or request.url.path)
    request.state.policy_path = path
    allowed_path = bool(
        request.method == "PATCH" and re.fullmatch(r"/api/documents/[a-f0-9]{32}/confirm", path)
        or request.method == "POST" and re.fullmatch(
            r"/api/projects/[a-f0-9]{32}/(?:chat|outline/generate|sections/[^/]+/generate|"
            r"diagrams/propose|material/jobs|search/materials)", path)
    )
    consent_project = request.headers.get("x-private-rag-project", "")
    consent = bool(
        CLOUD_MODE and allowed_path and re.fullmatch(r"[a-f0-9]{32}", consent_project)
        and (not path.startswith("/api/projects/") or path.startswith(f"/api/projects/{consent_project}/"))
        and request.headers.get("x-private-rag-consent") == "cloudflare-bge-m3-v1"
    )
    consent_token = private_embedding_consent.set(consent)
    project_token = private_embedding_project.set(consent_project if consent else "")
    try:
        response = await _require_supabase_session(request, call_next)
    finally:
        private_embedding_project.reset(project_token)
        private_embedding_consent.reset(consent_token)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "private, no-store"
        response.headers["Pragma"] = "no-cache"
    elif request.url.path.startswith("/static/"):
        name = request.url.path.removeprefix("/static/")
        if (
            name.startswith("vendor/")
            or (name in ASSET_VERSIONS and request.query_params.get("v") == ASSET_VERSIONS[name])
        ):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=0, must-revalidate"
    return response


@app.exception_handler(ProjectRemovedError)
async def project_was_removed(request: Request, exc: ProjectRemovedError):
    return JSONResponse({"detail": "项目已删除"}, status_code=404)


@app.exception_handler(ProjectFileCleanupPending)
async def project_cleanup_pending(request: Request, exc: ProjectFileCleanupPending):
    return JSONResponse({"code": "project_cleanup_pending", "detail": "项目记录已删除，附件清理尚未完成，请重试删除。"},
                        status_code=503)


@app.exception_handler(DocumentFileCleanupPending)
async def document_cleanup_pending(request: Request, exc: DocumentFileCleanupPending):
    return JSONResponse({"code": "document_cleanup_pending", "detail": "材料原件清理尚未完成，请重试删除。"},
                        status_code=503)


@app.exception_handler(cloud_business.CloudBusinessError)
async def cloud_business_failure(_request: Request, exc: cloud_business.CloudBusinessError):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status)


@app.exception_handler(MaterialConflict)
async def material_conflict(request: Request, exc: MaterialConflict):
    return JSONResponse({"detail": str(exc)}, status_code=409)


async def _require_supabase_session(request: Request, call_next):
    if not CLOUD_MODE:
        return await call_next(request)
    from proposal.direct_operations_broker import WORKER_PATHS
    path = getattr(request.state, "policy_path", request.url.path)
    if (
        path in {"/", "/student-intake", "/student-intake/local", "/student-intake/local/rules"}
        or path in {
            "/health", "/api/health", "/api/config", "/api/skills", "/api/skill-cards", "/api/route",
            "/api/models/preset", "/api/pay/notify", "/api/admin/provider-health",
            "/api/admin/provider-usage",
            "/api/admin/reconcile-usage",
            "/api/admin/configure-reconcile-scheduler",
            "/api/admin/configure-review-scheduler", "/api/reviews/internal/tick",
            "/api/auth/login", "/api/auth/signup",
            "/api/ping", "/internal/direct/engine-capabilities", "/internal/direct/review-tick",
            "/internal/direct/account-audit-append",
        }
        or path in WORKER_PATHS
        or path.startswith("/static/")
        or path.startswith("/api/auth/proxy/")
        or path.startswith("/api/material/internal/")
        or path.startswith("/api/ops/logs")
    ):
        return await call_next(request)

    authorization = request.headers.get("authorization", "")
    scheme, _, access_token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not access_token.strip():
        return JSONResponse({"detail": "请先登录后继续。"}, status_code=401)
    try:
        if cloud_business.enabled():
            verified_user = await cloud_business.async_call("/v1/session", {}, token=access_token.strip())
        else:
            async with auth_http() as client:
                response = await client.get(
                    f"{SUPABASE_URL}/auth/v1/user",
                    headers={"apikey": SUPABASE_PUBLISHABLE_KEY, "Authorization": f"Bearer {access_token.strip()}"},
                    timeout=10,
                )
            if response.status_code != 200:
                return JSONResponse({"detail": "登录已过期，请重新登录。"}, status_code=401)
            verified_user = response.json()
        user_id = verified_user.get("id")
        if not user_id:
            return JSONResponse({"detail": "无法确认登录用户。"}, status_code=401)
        observability.bind(owner_id=str(user_id))
    except cloud_business.CloudBusinessError as exc:
        return JSONResponse({"detail": str(exc)}, status_code=exc.status)
    except Exception:
        return JSONResponse({"detail": "暂时无法验证登录状态，请稍后重试。"}, status_code=503)

    context_token = request_identity.set(
        {
            "access_token": access_token.strip(), "user_id": str(user_id),
            # Auth server-owned field, never client metadata or a request header.
            "registered_at": str(verified_user.get("created_at") or ""),
        }
    )
    try:
        response = await call_next(request)
        if cloud_business.enabled():
            response.headers["X-Stardust-Business-Runtime"] = "spring-boot"
        return response
    finally:
        request_identity.reset(context_token)


class CreatePayOrderInput(BaseModel):
    plan_id: str
    pay_type: Literal["alipay", "wxpay"] = "alipay"


class RedeemCodeInput(BaseModel):
    code: str = Field(min_length=1, max_length=512)


class Sub2PaymentNotification(BaseModel):
    event_id: str = Field(min_length=8, max_length=160)
    workbench_user_id: str = Field(min_length=1, max_length=128)
    amount_cny: Decimal
    currency: Literal["CNY"] = "CNY"
    status: Literal["paid"]


def _membership_checkout_enabled() -> bool:
    return CLOUD_MODE and os.getenv("MEMBERSHIP_CHECKOUT_ENABLED", "").lower() == "true"


def _agent_for_config(
    config: LLMConfigInput | None, request: Request | None = None, project_id: str = ""
) -> OllamaAgent:
    if config is None:
        return agent
    if config.provider == "openai_compatible" and not config.api_key.strip():
        from proposal import direct_model_broker
        if direct_model_broker._enabled() and request_identity.get():
            # After refresh the browser has public metadata only. Resolve the entire saved
            # profile inside its authenticated account so the destination stays bound to the key.
            saved = store.get_model_config()
            if (not saved or saved.get("provider") != config.provider
                    or saved.get("model") != config.model
                    or saved.get("base_url", "").rstrip("/") != config.base_url.rstrip("/")):
                raise HTTPException(422, "当前模型配置与云端不一致，请同步或重新保存。")
            config = LLMConfigInput(**saved)
    model = config.model.strip()
    if config.provider == "preset":
        if not _platform_bundle_ready():
            raise HTTPException(status_code=503, detail="工作台服务账户与实际用量结算尚未接通")
        key_id = bailian.platform_text_key_id()
        meter = WorkbenchMeter(store, _current_user_id(request), key_id, project_id)
        if _membership_checkout_enabled():
            if not project_id or not store.membership_project_admission(project_id):
                raise HTTPException(402, "当前项目尚未解锁，请购买套餐或兑换卡密。")
            meter.purchase_project_text = True
        return OllamaAgent(store, tools, model=text_model(), meter=meter, **bailian.platform_text_options())
    if config.provider == "ollama":
        if CLOUD_MODE:
            raise HTTPException(
                status_code=422,
                detail="Vercel 云端版不能连接用户电脑上的 Ollama；请选择自定义 API。Ollama 可用于本机自托管版。",
            )
        if not model:
            model = agent.model
        return OllamaAgent(store, tools, base_url=agent.base_url, model=model)
    if not model or not config.api_key.strip() or not config.base_url.strip():
        raise HTTPException(status_code=422, detail="自定义 API 需要填写 API 地址、模型名称和 API Key。")
    parsed = urllib.parse.urlparse(config.base_url.strip())
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or hostname in {"localhost", "localhost.localdomain"}
        or hostname.endswith(".local")
    ):
        raise HTTPException(status_code=422, detail="自定义 API 地址必须是 HTTPS 根地址，不能包含账号、查询参数或片段。")
    try:
        address = ipaddress.ip_address(hostname)
        if not address.is_global:
            raise HTTPException(status_code=422, detail="自定义 API 地址不能指向本机或私有网络。")
    except ValueError:
        pass
    return OllamaAgent(
        store,
        tools,
        base_url=config.base_url.strip().rstrip("/"),
        model=model,
        provider="openai_compatible",
        api_key=config.api_key.strip(),
    )


def _public_document(document: dict[str, Any]) -> dict[str, Any]:
    result = {
        key: document.get(key)
        for key in (
            "id",
            "original_name",
            "kind",
            "content_type",
            "extracted_text",
            "extraction_status",
            "extraction_warning",
            "low_confidence_count",
            "confirmed",
            "confirmation_origin",
            "review_revision",
            "created_at",
            "storage_path",
        )
    }
    result["confirmed"] = bool(result.get("confirmed"))
    return result


def _safe_project(project_id: str) -> dict[str, Any]:
    project = store.get_project(project_id)
    if not project:
        raise HTTPException(status_code=404, detail="项目不存在")
    observability.bind(project_id=project_id)
    return project


@app.get("/", response_class=HTMLResponse)
def home() -> str:
    index = STATIC_DIR / "index.html"
    if not index.exists():
        return "<h1>大创 Agent</h1><p>前端正在初始化，请稍后重试。</p>"
    html = index.read_text(encoding="utf-8")
    for filename, digest in ASSET_VERSIONS.items():
        html = html.replace(f'/static/{filename}"', f'/static/{filename}?v={digest}"')
    return HTMLResponse(html, headers={"Cache-Control": "no-cache, must-revalidate"})


def _intake_page(filename, *, local_input=False):
    html = (STATIC_DIR / filename).read_text(encoding="utf-8")
    for name, digest in ASSET_VERSIONS.items():
        html = html.replace(f'/static/{name}"', f'/static/{name}?v={digest}"')
    headers = {"Cache-Control": "no-cache, must-revalidate", "Referrer-Policy": "no-referrer"}
    if local_input:
        # Only the application's UI may read this DOM. The isolated worker has
        # its own resource loader and accepts the transcript after sealing it.
        # The edge can copy a page nonce onto its own script. Bind execution to
        # the exact UI bytes; a different script cannot reuse their integrity.
        html = html.replace("data-intake-script", f'integrity="{LOCAL_INTAKE_SCRIPT_SRI}"', 1)
        headers["Cache-Control"] += ", no-transform"
        headers["Content-Security-Policy"] = (
            f"default-src 'self'; script-src '{LOCAL_INTAKE_SCRIPT_SRI}'; style-src 'self'; img-src 'self' data:; "
            "connect-src 'none'; worker-src 'self'; object-src 'none'; base-uri 'none'; form-action 'none'"
        )
    return HTMLResponse(html, headers=headers)


@app.get("/student-intake", response_class=HTMLResponse)
def student_intake_demo():
    return _intake_page("student-intake.html")


@app.get("/student-intake/local", response_class=HTMLResponse)
def student_intake_local():
    return _intake_page("student-intake-local.html", local_input=True)


@app.get("/student-intake/local/rules")
def student_intake_local_rules():
    # This GET ships the same data-free reviewer imported by the workbench.
    modules = ("source_contacts", "student_intake", "student_intake_guard",
               "student_intake_review", "student_intake_browser")
    directory = SERVER_DIR / "proposal"
    return JSONResponse({name: (directory / f"{name}.py").read_text(encoding="utf-8") for name in modules},
                        headers={"Cache-Control": "public, no-cache"})


@app.post("/internal/direct/review-tick")
def engine_review_delivery(payload: dict):
    from proposal.direct_operations_broker import enabled as broker_enabled
    if broker_enabled():
        raise HTTPException(404, "未找到操作")
    from proposal.cloud_review import cloud_review_enabled, run_delivery
    if not cloud_review_enabled():
        raise HTTPException(404, "检查服务未启用")
    delivery = payload.get("delivery_id")
    if not isinstance(delivery, str) or not re.fullmatch(r"[0-9a-f-]{36}", delivery):
        raise HTTPException(422, "检查任务无效")
    return run_delivery(store, delivery)


@app.post("/internal/direct/engine-capabilities")
def direct_engine_capabilities():
    from proposal.direct_billing_broker import billing_capabilities
    return {**billing_capabilities(app_config()), "private_embedding_configured": private_embedding_configured()}


@app.get("/api/config")
def app_config() -> dict[str, Any]:
    redemption_enabled = _card_redemption_enabled() or _voucher_redemption_enabled()
    raw_shop_url = os.environ.get("WOPALLY_CARD_SHOP_URL", "").strip()
    parsed_shop_url = urllib.parse.urlparse(raw_shop_url)
    shop_url = (
        raw_shop_url
        if redemption_enabled
        and os.environ.get("WORKBENCH_SHOW_SHOP_LINK", "").lower() == "true"
        and parsed_shop_url.scheme == "https" and parsed_shop_url.hostname
        else ""
    )
    return {
        "cloud_mode": CLOUD_MODE,
        **({"java_chapters": True, "java_chapter_model": agent.model}
           if not CLOUD_MODE and os.environ.get("STARDUST_LOCAL_GATEWAY_TOKEN") else {}),
        "supabase_url": SUPABASE_URL if CLOUD_MODE else "",
        "supabase_publishable_key": SUPABASE_PUBLISHABLE_KEY if CLOUD_MODE else "",
        "turnstile_site_key": TURNSTILE_SITE_KEY,
        "payment_enabled": False,
        "card_redemption_enabled": redemption_enabled,
        "voucher_redemption_enabled": _voucher_redemption_enabled(),
        "card_shop_url": shop_url,
        "preset_enabled": _platform_bundle_ready(),
        # Enable only after the Cloudflare route, secrets and bucket limit are verified.
        "storage_upload_endpoint": "/uploads/resumable"
        if CLOUD_MODE and os.environ.get("STORAGE_UPLOAD_PROXY_ENABLED", "").lower() == "true" else "",
        "max_upload_bytes": MAX_UPLOAD_BYTES,
        "private_embedding_configured": bool(CLOUD_MODE and private_embedding_configured()),
    }


def _friendly_auth_error(msg: str) -> str:
    m = msg.lower()
    if "invalid login credentials" in m:
        return "邮箱或密码错误，请重新核对。"
    if "user already registered" in m:
        return "该邮箱已被注册，请直接登录。"
    if "password should be at least" in m:
        return "密码长度至少需要 8 个字符。"
    if "email not confirmed" in m:
        return "该账号邮箱尚未激活，请查收验证邮件。"
    if "rate limit" in m:
        return "操作过于频繁，请稍后再试。"
    return msg or "认证服务请求失败，请稍后重试。"


@app.post("/api/auth/login")
async def auth_login(payload: AuthLoginInput, request: Request) -> dict[str, Any]:
    if not CLOUD_MODE:
        raise HTTPException(status_code=400, detail="本地自托管模式无需登录。")
    email = payload.email.strip().lower()
    req_headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Content-Type": "application/json",
    }

    if cloud_business.enabled():
        from proposal import cloud_accounts
        resp = await cloud_accounts.exchange(
            "POST", "token", {"grant_type": "password"}, {"email": email, "password": payload.password},
        )
    else:
        async with auth_http() as client:
            try:
                resp = await client.post(
                    f"{SUPABASE_URL}/auth/v1/token?grant_type=password",
                    headers=req_headers,
                    json={"email": email, "password": payload.password},
                )
            except Exception as exc:
                raise HTTPException(status_code=503, detail="无法连接云端认证服务，请稍后重试。") from exc

    if not 200 <= resp.status_code < 300:
        try:
            err_data = resp.json()
            raw_msg = err_data.get("msg") or err_data.get("error_description") or err_data.get("message") or ""
        except Exception:
            raw_msg = ""
        retry = getattr(resp, "headers", {}).get("retry-after")
        raise HTTPException(status_code=resp.status_code, detail=_friendly_auth_error(raw_msg),
                            headers={"Retry-After": retry} if retry else None)
    result = resp.json()
    observability.identify_auth(result)
    return result


@app.post("/api/auth/signup")
async def auth_signup(payload: AuthSignupInput, request: Request) -> dict[str, Any]:
    if not CLOUD_MODE:
        raise HTTPException(status_code=400, detail="本地自托管模式无需注册。")
    email = payload.email.strip().lower()
    body: dict[str, Any] = {"email": email, "password": payload.password}
    if payload.captcha_token:
        body["gotrue_meta_security"] = {"captcha_token": payload.captcha_token}

    req_headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Content-Type": "application/json",
    }

    if cloud_business.enabled():
        from proposal import cloud_accounts
        resp = await cloud_accounts.exchange("POST", "signup", {}, body)
    else:
        async with auth_http() as client:
            try:
                resp = await client.post(
                    f"{SUPABASE_URL}/auth/v1/signup",
                    headers=req_headers,
                    json=body,
                )
            except Exception as exc:
                raise HTTPException(status_code=503, detail="无法连接云端认证服务，请稍后重试。") from exc

    if not 200 <= resp.status_code < 300:
        try:
            err_data = resp.json()
            raw_msg = err_data.get("msg") or err_data.get("error_description") or err_data.get("message") or ""
        except Exception:
            raw_msg = ""
        retry = getattr(resp, "headers", {}).get("retry-after")
        raise HTTPException(status_code=resp.status_code, detail=_friendly_auth_error(raw_msg),
                            headers={"Retry-After": retry} if retry else None)
    result = resp.json()
    observability.identify_auth(result)
    return result


@app.api_route("/api/auth/proxy/{path:path}", methods=["GET", "POST", "PUT"])
async def auth_proxy(path: str, request: Request):
    """SDK 会话刷新、验证和退出也走同源，而不只是首次密码登录。"""
    import httpx
    allowed = {
        "token": {"POST"}, "signup": {"POST"}, "user": {"GET", "PUT"},
        "logout": {"POST"}, "verify": {"POST"}, "recover": {"POST"},
        "resend": {"POST"}, "settings": {"GET"},
        ".well-known/jwks.json": {"GET"},
    }
    if not CLOUD_MODE or request.method not in allowed.get(path, set()):
        raise HTTPException(404, "认证接口不存在。")
    body = await request.body()
    if len(body) > 16384:
        raise HTTPException(413, "请求过大。")
    if path == "signup" or (path == "user" and request.method == "PUT"):
        try:
            fields = json.loads(body) if body else {}
        except (ValueError, RecursionError):
            raise HTTPException(400, "认证请求无效。") from None
        if isinstance(fields, dict) and "password" in fields:
            password = fields["password"]
            if not isinstance(password, str) or len(password) < 8:
                raise HTTPException(422, "密码长度至少需要 8 个字符。")
    headers = {"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"}
    authorization = request.headers.get("authorization", "")
    if authorization:
        headers["Authorization"] = authorization
    try:
        if cloud_business.enabled():
            from proposal import cloud_accounts
            upstream = await cloud_accounts.sdk_response(request, path, body)
        else:
            async with auth_http() as client:
                upstream = await client.request(
                    request.method, f"{SUPABASE_URL}/auth/v1/{path}",
                    params=list(request.query_params.multi_items()),
                    content=body, headers=headers,
                )
        if upstream.is_success and path in {"token", "signup", "verify", "user"}:
            try:
                identity = upstream.json()
                observability.identify_auth(identity)
            except (ValueError, AttributeError, TypeError):
                pass
        return Response(
            upstream.content, status_code=upstream.status_code,
            media_type="application/json",
            headers={"Cache-Control": "no-store", **(
                {"Retry-After": upstream.headers["retry-after"]}
                if "retry-after" in upstream.headers else {}
            )},
        )
    except httpx.HTTPError:
        return JSONResponse({"msg": "认证服务暂不可用，请稍后重试。"}, status_code=503)


def _cloud_config_store():
    if not CLOUD_MODE:
        raise HTTPException(400, "本地模式不启用云端凭据同步。")
    return store


@app.api_route("/api/storage/proxy/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def storage_proxy(path: str, request: Request):
    """材料存储请求代理：走同源连接，避免国内浏览器直连 Supabase Storage 遭遇阻断。"""
    if not CLOUD_MODE:
        raise HTTPException(404, "云端存储代理仅在云端模式启用。")
    ident = request_identity.get()
    if not ident or not ident.get("access_token"):
        raise HTTPException(401, "请先登录后操作材料存储。")

    user_id = str(ident["user_id"])
    clean_path = path.lstrip("/")
    expected_prefix = f"object/stardust-project-files/{user_id}/"
    # 严格校验：防越权读写他人目录
    if clean_path.startswith("object/stardust-project-files/") and not clean_path.startswith(expected_prefix):
        raise HTTPException(403, "无权操作其他用户的存储对象。")

    import httpx
    headers = {
        "apikey": SUPABASE_PUBLISHABLE_KEY,
        "Authorization": f"Bearer {ident['access_token']}",
    }
    content_type = request.headers.get("content-type")
    if content_type:
        headers["Content-Type"] = content_type
    x_upsert = request.headers.get("x-upsert")
    if x_upsert:
        headers["x-upsert"] = x_upsert

    body = await request.body()
    try:
        async with auth_http() as client:
            upstream = await client.request(
                request.method,
                f"{SUPABASE_URL}/storage/v1/{clean_path}",
                params=list(request.query_params.multi_items()),
                content=body,
                headers=headers,
                timeout=45,
            )
        return Response(
            upstream.content,
            status_code=upstream.status_code,
            media_type=upstream.headers.get("content-type", "application/json"),
            headers={"Cache-Control": "private, no-store"},
        )
    except httpx.HTTPError:
        return JSONResponse({"message": "材料存储服务暂不可用，请稍后重试。"}, status_code=503)


@app.get("/api/user/llm-config")
def get_user_model_config():
    try:
        config = _cloud_config_store().get_model_config()
        return {"config": config}
    except RuntimeError:
        raise HTTPException(503, "云端配置读取失败，请稍后重试。") from None


@app.post("/api/user/llm-config")
def save_user_model_config(payload: LLMConfigInput):
    if payload.provider not in {"openai_compatible", "preset"}:
        raise HTTPException(422, "云端仅支持平台模型或自定义 API。")
    if payload.provider == "openai_compatible":
        # 沿用推理端点的 HTTPS 与私网校验，但不发起模型调用或扣费。
        _agent_for_config(payload)
    config = payload.model_dump()
    if payload.provider == "preset":
        config = {"provider": "preset", "model": "workbench-bundle",
                  "base_url": "", "api_key": "", "image_api_key": ""}
    try:
        _cloud_config_store().save_model_config(config)
    except RuntimeError:
        raise HTTPException(503, "云端配置保存失败，请稍后重试。") from None
    return {"saved": True}


@app.delete("/api/user/llm-config")
def delete_user_model_config():
    try:
        _cloud_config_store().delete_model_config()
    except RuntimeError:
        raise HTTPException(503, "云端配置删除失败，请稍后重试。") from None
    return {"deleted": True}


# 凡涉及排版或导出行为的改动 +1，供旧版发布检查继续使用。
LAYOUT_REV = 3
PUBLIC_SOURCE_REPO = "https://github.com/cuic19053-hue/stardust-agent"


@app.get("/api/ping")
def ping():
    # 只验证服务存活，不探测 Ollama、数据库或模型，不触发扣费。
    payload = {"status": "ok", "layout_rev": LAYOUT_REV}
    for name in ("VERCEL_GIT_COMMIT_SHA", "STARDUST_SOURCE_COMMIT"):
        sha = os.environ.get(name, "")
        if re.fullmatch(r"[0-9a-f]{40}", sha):
            payload.update(commit=sha[:7], commit_sha=sha, commit_url=f"{PUBLIC_SOURCE_REPO}/commit/{sha}")
            break
    return payload


@app.get("/api/skills")
def list_skills() -> dict[str, Any]:
    return {"total": len(skill_registry.skills), "skills": skill_registry.list()}


@app.get("/api/skill-cards")
def list_skill_cards() -> dict[str, Any]:
    """Routing metadata; authoritative eligibility remains in official notices."""
    cards = build_skill_cards(dispatcher.skills) if dispatcher else []
    return {"total": len(cards), "cards": cards}


@app.post("/api/route")
def route_skill(payload: RouteRequest) -> dict[str, Any]:
    """Match a natural-language request to a skill, asking for clarification when weak."""
    if not dispatcher:
        raise HTTPException(status_code=503, detail="Skill 路由器不可用")
    routing = dispatcher.route(payload.query, top_n=5)
    matches = routing["candidates"]
    candidates = []
    for item in matches:
        skill = skill_registry.get(item.get("name", ""))
        if not skill:
            continue
        candidates.append(
            {
                "id": skill["id"],
                "name": skill.get("display_name") or skill.get("name", ""),
                "description": skill.get("description", ""),
                "category": skill.get("category", ""),
                "score": int(item.get("score", 0)),
                "matched": item.get("matched", []),
            }
        )
    if not candidates:
        return {
            "selected": None,
            "needs_clarification": True,
            "candidates": [],
            "task_type": infer_task_type(payload.query),
            "method": routing["method"],
            "message": "我还不能确定你要准备哪类材料，请选择赛道，或补充材料名称/用途。",
        }
    selected_id = routing["selected"]
    selected = next((item for item in candidates if item["id"] == selected_id), None)
    return {
        "selected": selected,
        "needs_clarification": selected is None,
        "candidates": candidates[:5],
        "task_type": infer_task_type(payload.query),
        "method": routing["method"],
        "message": "" if selected else "我找到几个可能的赛道，请确认最符合你需求的一项。",
    }


def _extract_uploaded_document(name: str, content: bytes, kind: str) -> Extraction:
    if CLOUD_MODE and kind == "photo":
        return Extraction(
            text="",
            warning="云端版保留照片原图，暂不对照片执行 OCR。",
            status="ready",
        )
    return extract_file(name, content)


def _document_extraction_error(exc: Exception) -> str:
    if CLOUD_MODE and any(
        marker in str(exc).lower()
        for marker in ("pypdfium2", "rapidocr", "onnxruntime", "no module named")
    ):
        return "云端测试版暂不支持扫描件 OCR。请上传可复制文字的 Word/PDF，或粘贴识别后的文字。"
    return str(exc)


@app.get("/health")
def health() -> dict[str, Any]:
    skills_loaded = 35
    if dispatcher:
        skills_loaded = len(dispatcher.skills)
    model_status = agent.status()
    return {
        "status": "ok",
        "skills_loaded": skills_loaded,
        "ollama_available": model_status["running"],
        "ollama_model": model_status["model"],
        "ollama_model_installed": model_status["model_installed"],
        "ollama_local": model_status["local"],
    }


def _current_user_id(request: Request | None) -> str:
    ident = request_identity.get()
    if ident and ident.get("user_id"):
        return str(ident["user_id"])
    # Local-only single-user development mode; never trust a client-supplied identity.
    return "local_user"


def _require_admin(request: Request) -> None:
    expected = os.environ.get("ADMIN_DASHBOARD_TOKEN", "")
    if not expected:
        raise HTTPException(status_code=503, detail="管理员报表未配置")
    import hmac
    provided = request.headers.get("x-admin-token", "")
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(status_code=403, detail="无权查看管理员报表")


def _allowed_wopally_card_values() -> set[Decimal]:
    raw = os.environ.get("WOPALLY_ALLOWED_CARD_VALUES_CNY", "")
    values: set[Decimal] = set()
    for item in raw.split(","):
        try:
            value = Decimal(item.strip()).quantize(Decimal("0.000001"))
            if value > 0:
                values.add(value)
        except (InvalidOperation, ValueError):
            continue
    return values


def _card_redemption_enabled() -> bool:
    required = (
        os.environ.get("WORKBENCH_CARD_REDEMPTION_APPROVED", "").lower() == "true"
        and os.environ.get("WORKBENCH_CARD_REDEMPTION_PAUSED", "").lower() != "true"
        and os.environ.get("WOPALLY_REDEEM_API_VERIFIED", "").lower() == "true"
        and bool(
            os.environ.get("WOPALLY_SERVICE_ACCESS_TOKEN", "").strip()
            or (os.environ.get("WOPALLY_SERVICE_EMAIL", "").strip()
                and os.environ.get("WOPALLY_SERVICE_PASSWORD", ""))
        )
        and os.environ.get("WOPALLY_CARD_REDEEM_PATH", "").strip().startswith("/")
        and os.environ.get("WOPALLY_CARD_REDEEM_HISTORY_PATH", "").strip().startswith("/")
        and bool(os.environ.get("WOPALLY_CARD_SHOP_URL", "").strip())
        and bool(os.environ.get("WORKBENCH_REDEEM_ENCRYPTION_KEY", "").strip())
        and bool(_allowed_wopally_card_values())
    )
    if CLOUD_MODE:
        return required and bool(
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
            or os.environ.get("WORKBENCH_BACKEND_SECRET", "").strip()
        )
    return required and os.environ.get("WORKBENCH_LOCAL_CARD_REDEMPTION", "").lower() == "true"


def _platform_bundle_ready(*, require_ledger: bool = True) -> bool:
    from proposal.direct_engine import has_business_service
    # Explicit operator gate: a credential alone never opens paid inference.
    if bailian.enabled():
        try:
            bailian.platform_client()
        except ValueError:
            return False
        return (
            _membership_checkout_enabled()
            and has_business_service()
            and os.environ.get("WORKBENCH_MODEL_BUNDLE_READY", "").lower() == "true"
            and os.environ.get("WORKBENCH_MODEL_BUNDLE_PAUSED", "true").lower() == "false"
            and os.environ.get("BILLING_BACKGROUND_RECONCILIATION", "").lower() == "true"
        )
    url = urllib.parse.urlparse(os.environ.get("WOPALLY_MODEL_BASE_URL", ""))
    key_id = os.environ.get("WOPALLY_WORKBENCH_API_KEY_ID", "")
    return (
        os.environ.get("WORKBENCH_MODEL_BUNDLE_READY", "").lower() == "true"
        and os.environ.get("WORKBENCH_MODEL_BUNDLE_PAUSED", "true").lower() == "false"
        and bool(os.environ.get("WOPALLY_WORKBENCH_API_KEY", "").strip())
        and bool(
            os.environ.get("WOPALLY_SERVICE_ACCESS_TOKEN", "").strip()
            or (os.environ.get("WOPALLY_SERVICE_EMAIL", "").strip()
                and os.environ.get("WOPALLY_SERVICE_PASSWORD", ""))
        )
        and key_id.isdigit() and int(key_id) > 0
        and url.scheme == "https" and bool(url.hostname)
        and (not require_ledger or not CLOUD_MODE or has_business_service() or bool(
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
            or os.environ.get("WORKBENCH_BACKEND_SECRET", "").strip()
        ))
    )


def _voucher_redemption_enabled() -> bool:
    approved = (
        os.environ.get("WORKBENCH_VOUCHERS_APPROVED", "").lower() == "true"
        and os.environ.get("WORKBENCH_VOUCHERS_PAUSED", "true").lower() == "false"
        and os.environ.get("WORKBENCH_MODEL_BUNDLE_READY", "").lower() == "true"
        and os.environ.get("WOPALLY_REDEEM_API_VERIFIED", "").lower() == "true"
        and bool(os.environ.get("WOPALLY_CARD_SHOP_URL", "").strip())
        and bool(os.environ.get("WORKBENCH_REDEEM_ENCRYPTION_KEY", "").strip())
        and bool(os.environ.get("WOPALLY_SERVICE_USER_ID", "").strip())
        and bool(os.environ.get("WOPALLY_CARD_REDEEM_PATH", "").strip())
        and bool(os.environ.get("WOPALLY_CARD_REDEEM_HISTORY_PATH", "").strip())
        and (not CLOUD_MODE or bool(
            os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "").strip()
            or os.environ.get("WORKBENCH_BACKEND_SECRET", "").strip()
        ))
    )
    return approved and _platform_bundle_ready() and (
        CLOUD_MODE or os.environ.get("WORKBENCH_LOCAL_VOUCHERS", "").lower() == "true"
    )


def _maybe_deduct_credits(
    config: LLMConfigInput | None, request: Request | None, action: str, project_id: str = ""
) -> dict[str, Any] | None:
    # Each upstream request (including tool-call turns) is reserved inside the
    # model transport, not here at the enclosing HTTP action boundary.
    return None


T = TypeVar("T")


def _metered_invoke(
    config: LLMConfigInput | None,
    request: Request | None,
    action: str,
    project_id: str,
    invoke: Callable[[OllamaAgent], T],
) -> T:
    candidate = (
        _agent_for_config(config, request, project_id)
        if config is not None and config.provider == "preset"
        else _agent_for_config(config)
    )
    if action in {"student_intake", "amendment"} and candidate.meter is not None:
        # This preset agent and meter are request-scoped. Keep the ledger, but
        # keep unconfirmed student quotes and predictions out of interaction logs.
        candidate.meter.record_interaction_text = False
    reservation = _maybe_deduct_credits(config, request, action, project_id)
    observability.emit("model.execution", stage="invoke", status="started")
    try:
        result = invoke(candidate)
        observability.emit("model.execution", stage="result_returned")
        return result
    except InsufficientCreditsError as exc:
        observability.emit("model.execution", stage="invoke", status="failed", level="warning", code="INSUFFICIENT_CREDITS")
        detail = str(exc) if _membership_checkout_enabled() or action != "chat" else "积分不足，请充值后继续，或使用自带 API Key。"
        raise HTTPException(status_code=402, detail=detail) from exc
    except PendingUsageError as exc:
        observability.emit("model.execution", stage="invoke", status="pending", level="warning", code="BILLING_RECONCILIATION_PENDING")
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except BaseException:
        observability.emit("model.execution", stage="invoke", status="failed", level="error", code="MODEL_EXECUTION_FAILED")
        if reservation:
            store.add_credits(
                reservation["user_id"], reservation["deducted"],
                action=f"refund:{action}", model=config.model, project_id=project_id,
            )
        raise


@app.get("/api/health")
def api_health() -> dict[str, Any]:
    return health()


@app.post("/api/model-config/test")
def test_model_config(payload: LLMConfigInput) -> dict[str, Any]:
    if payload.provider == "preset":
        if not _platform_bundle_ready():
            raise HTTPException(status_code=503, detail="平台模型暂未开通")
        return {
            "success": True, "provider": "preset", "model": "workbench-bundle",
            "message": "平台配置就绪；实际生成时按积分结算。",
        }
    candidate = _agent_for_config(payload)
    try:
        result = candidate.test_connection()
    except ModelUnavailable as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    # Never echo the submitted API key back to the browser.
    return {
        "success": True,
        "provider": result.get("provider"),
        "model": result.get("model"),
        "message": "连接成功",
    }


@app.get("/api/models/preset")
def get_preset_models() -> dict[str, Any]:
    if not _platform_bundle_ready():
        return {"models": [], "plans": []}
    return {
        "models": [{
            "id": "workbench-bundle", "name": "平台写作与配图",
            "available": True, "description": "按任务提供材料写作和配图",
        }],
        "plans": [],
    }


@app.get("/api/user/balance")
def get_user_balance(request: Request) -> dict[str, Any]:
    user_id = _current_user_id(request)
    try:
        # Keep the old on-demand retry as a rollback path until the independent
        # worker has been deployed and verified in this environment.
        background_ready = (
            CLOUD_MODE
            and os.environ.get("BILLING_BACKGROUND_RECONCILIATION", "").lower() == "true"
        )
        if not CLOUD_MODE:
            store.replay_direct_receipts(user_id)
        if _platform_bundle_ready() and not bailian.enabled() and not background_ready:
            for pending in store.pending_workbench_usage(user_id):
                allowed_key_ids = {int(os.environ["WOPALLY_WORKBENCH_API_KEY_ID"])}
                if pending.get("model") == "gpt-image-2":
                    try:
                        allowed_key_ids.add(image_credentials()[1])
                    except ModelUnavailable:
                        pass
                if pending.get("api_key_id") not in allowed_key_ids:
                    continue
                try:
                    WorkbenchMeter(store, user_id, int(pending["api_key_id"])).settle(
                        pending["request_id"], pending["model"]
                    )
                except (RuntimeError, ValueError):
                    logger.exception("Pending usage reconciliation failed")
        if CLOUD_MODE and cloud_business.enabled():
            from proposal import cloud_accounts
            return cloud_accounts.balance(request_identity.get()["access_token"])
        bal = store.get_workbench_credit_balance(user_id)
        txs = store.get_workbench_credit_transactions(user_id, limit=20)
    except cloud_business.CloudBusinessError:
        raise
    except (RuntimeError, PermissionError) as exc:
        raise HTTPException(status_code=503, detail="云端积分账本尚未配置") from exc
    balance_units = int(bal["balance_micro_cny"])
    credited_units = int(bal.get("total_credited_micro_cny", 0))
    spent_units = int(bal.get("total_spent_micro_cny", 0))
    free_chats = int(bal.get("free_chat_count", 0))
    return {
        "user_id": user_id,
        "credits": round(balance_units / MICRO_CNY_PER_CREDIT, 4),
        "total_credited": round(credited_units / MICRO_CNY_PER_CREDIT, 4),
        "total_consumed": round(spent_units / MICRO_CNY_PER_CREDIT, 4),
        "free_chats_remaining": free_chats,
        "billing_mode": "trial" if bal.get("trial_eligible") else "credits",
        "transactions": txs,
    }


@app.get("/api/pay/orders/{order_id}")
def get_payment_order(order_id: str, request: Request) -> dict[str, Any]:
    if CLOUD_MODE:
        raise HTTPException(status_code=503, detail="云端支付账本尚未接通")
    order = store.get_order(order_id)
    if not order or order["user_id"] != _current_user_id(request):
        raise HTTPException(status_code=404, detail="订单不存在")
    return {"order_id": order_id, "status": order["status"], "credits_added": order["credits_added"]}


@app.post("/api/pay/create")
def create_payment_order(payload: CreatePayOrderInput, request: Request) -> dict[str, Any]:
    raise HTTPException(status_code=410, detail="已切换为卡密兑换，直接支付接口已关闭")


@app.post("/api/pay/notify")
async def payment_notify(request: Request) -> Response:
    """Credit a workbench wallet only from a verified, paid Sub2 event.

    The payment provider must sign the exact raw JSON body with HMAC-SHA256
    using SUB2_PAYMENT_WEBHOOK_SECRET and include it as
    ``X-Sub2-Payment-Signature: sha256=<hex>``. Never expose that secret to the
    browser. event_id is globally idempotent to prevent replay across users.
    """
    if not CLOUD_MODE:
        raise HTTPException(status_code=503, detail="云端付款入账未启用")
    secret = os.environ.get("SUB2_PAYMENT_WEBHOOK_SECRET", "").encode("utf-8")
    if not secret:
        raise HTTPException(status_code=503, detail="付款回调尚未配置")
    raw_body = await request.body()
    supplied = request.headers.get("x-sub2-payment-signature", "").strip()
    if supplied.lower().startswith("sha256="):
        supplied = supplied[7:]
    expected = hmac.new(secret, raw_body, hashlib.sha256).hexdigest()
    if not supplied or not hmac.compare_digest(supplied.lower(), expected):
        raise HTTPException(status_code=401, detail="付款回调签名无效")
    try:
        payload = Sub2PaymentNotification.model_validate_json(raw_body)
    except Exception as exc:
        raise HTTPException(status_code=400, detail="付款回调内容无效") from exc

    amount = payload.amount_cny
    max_amount = Decimal(os.environ.get("SUB2_PAYMENT_MAX_CNY", "10000"))
    if amount <= 0 or amount > max_amount:
        raise HTTPException(status_code=400, detail="付款金额超出允许范围")
    amount_micro_cny = int((amount * Decimal(1_000_000)).to_integral_value())
    if Decimal(amount_micro_cny) != amount * Decimal(1_000_000):
        raise HTTPException(status_code=400, detail="付款金额精度无效")

    try:
        result = store.grant_workbench_payment_credits(
            payload.workbench_user_id, payload.event_id, amount_micro_cny
        )
    except (RuntimeError, PermissionError) as exc:
        raise HTTPException(status_code=503, detail="积分账本暂不可用") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return JSONResponse(
        {
            "success": True,
            "duplicate": bool(result.get("duplicate")),
            "workbench_user_id": payload.workbench_user_id,
            "credits_added": round(
                int(result.get("credited_micro_cny", amount_micro_cny)) / MICRO_CNY_PER_CREDIT, 4
            ),
            "balance": round(int(result["balance_micro_cny"]) / MICRO_CNY_PER_CREDIT, 4),
        }
    )


def _begin_card_redemption(
    client: WopallyClient, user_id: str, digest: bytes, ciphertext: bytes
) -> dict[str, Any]:
    existing = store.find_workbench_card_redemption(user_id, digest)
    if existing:
        return existing
    try:
        client.prepare_redemption()
    except WopallyUnavailable as exc:
        raise HTTPException(503, "兑换服务暂时无法连接，本次未提交卡密。请稍后使用原卡重试。") from exc
    # A concurrent request can claim the card while we log in. Only the
    # successful new claim is allowed to submit it to the provider.
    return store.begin_workbench_card_redemption(user_id, digest, ciphertext)


def _previous_card_receipt(client: WopallyClient, code: str, intent_id: str) -> dict[str, Any] | None:
    try:
        return client.find_redeemed_balance_code(code)
    except WopallyUnavailable as exc:
        raise HTTPException(503, f"目前无法查询上次兑换结果。请保留订单号，联系售后时提供核对编号 {intent_id}。") from exc


def _pending_card_response(intent_id: str) -> JSONResponse:
    return JSONResponse({
        "success": False, "pending": True, "reference": intent_id,
        "message": f"上次兑换仍待核对。请保留订单号，联系售后时提供核对编号 {intent_id}。",
    }, status_code=202)


def _already_credited_card(user_id: str) -> dict[str, Any]:
    balance = store.get_workbench_credit_balance(user_id)
    return {
        "success": True, "duplicate": True, "credits_added": 0,
        "balance": round(int(balance["balance_micro_cny"]) / MICRO_CNY_PER_CREDIT, 4),
        "message": "此卡密已兑换到账。",
    }


@app.post("/api/pay/redeem")
def redeem_recharge_code(payload: RedeemCodeInput, request: Request) -> dict[str, Any]:
    if _membership_checkout_enabled():
        raise HTTPException(410, "请前往购买与兑换，使用项目权益兑换码。")
    if "AGT1-" in payload.code.upper():
        try:
            voucher_code = extract_workbench_voucher_code(payload.code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not _voucher_redemption_enabled():
            raise HTTPException(status_code=503, detail="工作台卡密尚未启用")
        user_id = _current_user_id(request)
        try:
            digest = workbench_voucher_digest(voucher_code)
            voucher = store.lookup_paired_voucher(digest)
            if voucher["status"] == "redeemed":
                if voucher.get("redeemed_by_me", str(voucher.get("redeemed_by")) == user_id) is not True:
                    raise ValueError("卡密已被其他用户兑换。")
                return _already_credited_card(user_id)
            ciphertext = voucher["provider_code_ciphertext"]
            if isinstance(ciphertext, str):
                ciphertext = bytes.fromhex(ciphertext)
            provider_code = decrypt_card_code(ciphertext)
            client = WopallyClient()
            intent = _begin_card_redemption(client, user_id, digest, ciphertext)
            intent_id = str(intent["id"])
            if intent.get("status") == "credited":
                return _already_credited_card(user_id)
            if intent.get("duplicate"):
                # Never submit an uncertain provider request twice. Only this
                # service account's confirmed redemption history can recover it.
                previous = _previous_card_receipt(client, provider_code, intent_id)
                if not previous or previous.get("type") != "balance":
                    return _pending_card_response(intent_id)
                provider_face = Decimal(str(previous["value_cny"]))
                provider_user_id = int(os.environ["WOPALLY_SERVICE_USER_ID"])
            else:
                upstream = client.redeem_balance_code(provider_code)
                provider_face = Decimal(str(upstream["value_cny"]))
                provider_user_id = upstream.get("provider_user_id")
            expected_user_id = int(os.environ["WOPALLY_SERVICE_USER_ID"])
            value_micro = int(provider_face * 1_000_000)
            if (
                provider_face * 1_000_000 != value_micro
                or value_micro != int(voucher["face_value_micro_cny"])
                or provider_user_id != expected_user_id
            ):
                store.set_workbench_card_redemption_status(
                    intent_id, "needs_review", "上游面值或接收账户不匹配"
                )
                raise HTTPException(status_code=409, detail="上游兑换结果待人工核对，暂未发放积分。")
            redeemed = store.complete_paired_voucher(intent_id, value_micro, expected_user_id)
        except WopallyCardRejected as exc:
            # The service account may already have redeemed this code. Its own
            # provider receipt is required before the wallet can be credited.
            raise HTTPException(409, f"卡密兑换结果待核对。联系售后时请提供核对编号 {intent_id}。") from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except CreditSecurityConfigError as exc:
            raise HTTPException(status_code=503, detail="卡密加密配置不完整") from exc
        except WopallyUnavailable as exc:
            raise HTTPException(503, f"兑换结果待核对。请保留订单号，联系售后时提供核对编号 {intent_id}。") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        credited = 0 if redeemed.get("duplicate") else value_micro
        balance = int(redeemed["balance_micro_cny"])
        return {
            "success": True,
            "duplicate": bool(redeemed.get("duplicate")),
            "credits_added": round(credited / MICRO_CNY_PER_CREDIT, 4),
            "balance": round(balance / MICRO_CNY_PER_CREDIT, 4),
            "message": "卡密已兑换到账。" if redeemed.get("duplicate")
                else f"兑换成功，到账 {round(credited / MICRO_CNY_PER_CREDIT, 4)} 积分。",
        }
    if not _card_redemption_enabled():
        raise HTTPException(
            status_code=400,
            detail="该卡密暂不能在工作台兑换；请核对店铺发放内容并保留付款订单。",
        )
    user_id = _current_user_id(request)
    client = WopallyClient()
    try:
        normalized = normalize_card_code(payload.code)
        digest = card_code_digest(normalized)
        ciphertext = encrypt_card_code(normalized)
        intent = _begin_card_redemption(client, user_id, digest, ciphertext)
        intent_id = str(intent["id"])
        if intent.get("status") == "credited":
            return _already_credited_card(user_id)
        if intent.get("status") == "rejected":
            raise HTTPException(status_code=400, detail=intent.get("safe_message") or "此卡密无效或已使用")
        if intent.get("duplicate"):
            saved = store.get_workbench_redemption_intent(intent_id, user_id)
            if saved and saved["status"] == "credited":
                return _already_credited_card(user_id)
            if not saved or not saved.get("code_ciphertext"):
                return _pending_card_response(intent_id)
            try:
                recovered_code = decrypt_card_code(bytes(saved["code_ciphertext"]))
            except (ValueError, InvalidTag):
                return _pending_card_response(intent_id)
            previous = _previous_card_receipt(client, recovered_code, intent_id)
            if previous and previous.get("type") == "balance" and previous.get("value_cny") is not None:
                face = Decimal(str(previous["value_cny"])).quantize(Decimal("0.000001"))
            else:
                return _pending_card_response(intent_id)
        else:
            provider_result = client.redeem_balance_code(normalized)
            face = Decimal(str(provider_result["value_cny"])).quantize(Decimal("0.000001"))
        if face not in _allowed_wopally_card_values():
            store.set_workbench_card_redemption_status(
                intent_id, "needs_review", "兑换面值不在已批准范围内"
            )
            logger.error("Wopally card redemption needs review: unapproved face value; intent_id=%s", intent_id)
            raise HTTPException(status_code=409, detail="卡密已在中转站兑换，面值待人工核对。")
        value_micro = int(face * 1_000_000)
        provider_user_id = (
            provider_result.get("provider_user_id")
            if "provider_result" in locals()
            else os.environ.get("WOPALLY_SERVICE_USER_ID")
        )
        completed = store.complete_workbench_card_redemption(
            intent_id, value_micro, int(provider_user_id) if provider_user_id else None
        )
        balance = store.get_workbench_credit_balance(user_id)
        return {
            "success": True,
            "duplicate": bool(completed.get("duplicate")),
            "credits_added": 0 if completed.get("duplicate") else round(value_micro / MICRO_CNY_PER_CREDIT, 4),
            "balance": round(int(balance["balance_micro_cny"]) / MICRO_CNY_PER_CREDIT, 4),
            "message": "此卡密已兑换到账。" if completed.get("duplicate")
                else f"兑换成功，到账 {round(value_micro / MICRO_CNY_PER_CREDIT, 4)} 积分。",
        }
    except CreditSecurityConfigError as exc:
        raise HTTPException(status_code=503, detail="卡密安全配置不完整") from exc
    except WopallyCardRejected as exc:
        try:
            if "intent_id" in locals():
                store.set_workbench_card_redemption_status(intent_id, "rejected", str(exc))
        except Exception:
            pass
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except WopallyUnavailable as exc:
        try:
            if "intent_id" in locals():
                store.set_workbench_card_redemption_status(intent_id, "needs_review", "中转站兑换结果待核对")
                logger.error("Wopally card redemption outcome needs review; intent_id=%s", intent_id)
        except Exception:
            pass
        raise HTTPException(503, f"兑换结果待核对。请保留订单号，联系售后时提供核对编号 {intent_id}。") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except CreditRateLimitError as exc:
        raise HTTPException(status_code=429, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail="云端积分账本暂不可用，请稍后重试。") from exc


@app.post("/api/pay/card-fingerprint")
def card_fingerprint(payload: RedeemCodeInput) -> dict[str, str]:
    """A safe paid-pilot reference: never submit or redeem the bearer code."""
    try:
        digest = workbench_voucher_digest(extract_workbench_voucher_code(payload.code))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"fingerprint": digest.hex()}


@app.get("/api/admin/profit-summary")
def get_profit_summary(request: Request) -> dict[str, Any]:
    _require_admin(request)
    raise HTTPException(status_code=503, detail="真实卡密销售与上游成本对账尚未接通，暂不提供利润结论")


@app.get("/api/admin/usage-details")
def get_admin_usage_details(
    request: Request, limit: int = 50, offset: int = 0, project_id: str | None = None
) -> dict[str, Any]:
    _require_admin(request)
    stats = store.get_token_stats(project_id)
    logs = store.get_detailed_usage_logs(limit=limit, offset=offset, project_id=project_id)
    return {
        "stats": stats,
        "logs": logs,
        "billing_status": "provider_cost_reconciliation_pending",
    }


@app.get("/api/admin/provider-health")
def get_provider_health(request: Request) -> dict[str, Any]:
    """Read-only diagnostics; never invoke a model or return any credential."""
    _require_admin(request)
    key_id = int(os.environ.get("WOPALLY_WORKBENCH_API_KEY_ID", "0") or 0)
    result: dict[str, Any] = {
        "account_login": False, "usage_query": False,
        "key_bound": False, "models_listed": [],
        "preset_enabled": _platform_bundle_ready(),
    }
    try:
        with wopally_urlopen(urllib.request.Request(
            os.environ.get("WOPALLY_API_URL", "").rstrip("/") + "/health"
        ), timeout=5) as upstream:
            result["station_health_http"] = upstream.status
    except urllib.error.HTTPError as exc:
        result["station_health_http"] = exc.code
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        result["station_health_error"] = type(exc).__name__
    try:
        keys = WopallyClient()._request("/api/v1/keys?page=1&page_size=100")
        rows = keys.get("items", []) if isinstance(keys, dict) else []
        result["account_login"] = True
        result["key_bound"] = any(
            isinstance(row, dict) and int(row.get("id") or 0) == key_id
            and int(row.get("group_id") or 0) == 127 and row.get("status") == "active"
            for row in rows
        )
    except (WopallyUnavailable, ValueError) as exc:
        result["error"] = str(exc)
        return result
    try:
        WopallyUsage().find("0" * 32, key_id, "deepseek-v4-flash")
        result["usage_query"] = True
    except UsageUnavailable:
        pass
    # Validate the user-facing usage API's field contract without calling a
    # model, charging a wallet, or exposing any usage records/credentials.
    try:
        sample = WopallyClient()._request(
            f"/api/v1/usage?page=1&page_size=100&api_key_id={key_id}"
        )
        usage_rows = sample if isinstance(sample, list) else sample.get("items", [])
        audit = {m: {"verified": 0, "unverifiable": 0}
                 for m in ("deepseek-v4-flash", "gpt-image-2")}
        for row in usage_rows:
            if not isinstance(row, dict) or row.get("api_key_id") != key_id:
                continue
            model = row.get("model")
            if model not in audit:
                continue
            try:
                official_2x_charge(row, model)
                audit[model]["verified"] += 1
            except (KeyError, ValueError, TypeError, InvalidOperation):
                audit[model]["unverifiable"] += 1
        result["official_price_sample_audit"] = audit
    except (WopallyUnavailable, ValueError, TypeError):
        result["official_price_sample_audit"] = "unavailable"
    base = os.environ.get("WOPALLY_MODEL_BASE_URL", "").rstrip("/")
    if base.startswith("https://") and os.environ.get("WOPALLY_WORKBENCH_API_KEY"):
        model_request = urllib.request.Request(
            base + "/models",
            headers={"Authorization": f"Bearer {os.environ['WOPALLY_WORKBENCH_API_KEY']}"},
        )
        try:
            with wopally_urlopen(model_request, timeout=8) as response:
                models = json.load(response)
            names = {
                item.get("id") for item in models.get("data", [])
                if isinstance(item, dict)
            }
            result["models_listed"] = sorted(
                name for name in ("deepseek-v4-flash", "gpt-image-2") if name in names
            )
        except (urllib.error.URLError, TimeoutError, OSError, ValueError, TypeError):
            pass
    return result


@app.post("/api/admin/provider-usage")
def inspect_provider_receipt(payload: BillingReceiptInput, request: Request):
    # A separate, read-only operator capability. Not a user authentication bypass
    # for projects or any ledger write, and not the provider's account password.
    expected = os.environ.get("BILLING_DIAGNOSTIC_TOKEN", "")
    if not expected:
        raise HTTPException(503, "用量诊断尚未配置")
    if not hmac.compare_digest(request.headers.get("x-billing-probe-token", ""), expected):
        raise HTTPException(403, "无权查看用量诊断")
    from proposal.billing_diagnostics import inspect_receipt
    try:
        key_id = int(os.environ.get("WOPALLY_WORKBENCH_API_KEY_ID", "0") or 0)
        return inspect_receipt(payload.request_id, key_id)
    except WopallyUnavailable:
        raise HTTPException(503, "上游用量暂不可查询") from None
    except ValueError:
        raise HTTPException(503, "用量诊断配置无效") from None


@app.post("/api/admin/reconcile-usage")
def reconcile_usage(request: Request):
    expected = os.environ.get("BILLING_DIAGNOSTIC_TOKEN", "")
    if not expected:
        raise HTTPException(503, "用量对账尚未配置")
    from proposal.billing_reconcile import run_batch, verify_scheduler_tick, worker_rpc
    try:
        operator = hmac.compare_digest(request.headers.get("x-billing-probe-token", ""), expected)
        if operator:
            background = request.headers.get("x-billing-scheduler-mode", "") == "background"
        else:
            timestamp = request.headers.get("x-billing-scheduler-timestamp", "")
            signature = request.headers.get("x-billing-scheduler-signature", "")
            if not verify_scheduler_tick(timestamp, signature, expected):
                raise HTTPException(403, "无权执行用量对账")
            tick = worker_rpc(store, "scheduler_tick", {"timestamp": int(timestamp)})
            if tick.get("status") in ("duplicate", "expired"):
                return {"status": "idle", "processed": 0, "alert_count": 0}
            if tick.get("status") != "accepted":
                raise RuntimeError("Invalid scheduler tick response")
            background = True
        return run_batch(store, include_alerts=not background)
    except RuntimeError:
        logger.exception("Background billing reconciliation failed")
        raise HTTPException(503, "后台对账暂不可用") from None


@app.post("/api/admin/configure-reconcile-scheduler")
def configure_reconcile_scheduler(request: Request):
    expected = os.environ.get("BILLING_DIAGNOSTIC_TOKEN", "")
    if not expected:
        raise HTTPException(503, "用量对账尚未配置")
    if not hmac.compare_digest(request.headers.get("x-billing-probe-token", ""), expected):
        raise HTTPException(403, "无权配置用量对账")
    from proposal.billing_reconcile import worker_rpc
    try:
        return worker_rpc(store, "configure_scheduler")
    except RuntimeError:
        logger.exception("Billing scheduler configuration failed")
        raise HTTPException(503, "后台对账调度暂不可配置") from None


@app.get("/api/projects/{project_id}/chat-runs")
def list_chat_runs(project_id: str, offset: int = 0):
    from proposal.agent_journal import read_turns
    _safe_project(project_id)
    return {"runs": read_turns(store, project_id, offset=max(0, offset))}


@app.get("/api/projects/{project_id}/chat-runs/{turn_id}")
def get_chat_run(project_id: str, turn_id: str):
    from proposal.agent_journal import read_turns
    _safe_project(project_id)
    run = read_turns(store, project_id, turn_id=turn_id)
    if run is None:
        raise HTTPException(404, "未找到这次对话")
    return run


@app.get("/api/projects/{project_id}/usage")
def get_project_usage(project_id: str, limit: int = 50) -> dict[str, Any]:
    _safe_project(project_id)
    stats = store.get_token_stats(project_id)
    logs = store.get_detailed_usage_logs(limit=limit, project_id=project_id)
    return {
        "project_id": project_id,
        "stats": stats,
        "logs": [{k: v for k, v in row.items() if k != "key_fingerprint"} for row in logs],
    }


@app.post("/api/projects")
def create_project(payload: CreateProject) -> dict[str, Any]:
    requested_skill = normalize_skill_id(payload.skill_id) or "innovation-research"
    selected_skill = skill_registry.get(requested_skill)
    if not selected_skill:
        raise HTTPException(status_code=422, detail="未找到该申报赛道")
    project_title = payload.title.strip()
    default_title = (
        "我的大创项目"
        if selected_skill["id"] == "innovation-research"
        else f"我的{selected_skill.get('display_name') or '申报'}项目"
    )
    project = store.create_project(
        title=project_title or default_title,
        level=payload.level,
        discipline=payload.discipline,
        school=payload.school,
    )
    state = dict(project["state"])
    state["skill_id"] = selected_skill["id"]
    state["skill_name"] = selected_skill.get("display_name") or selected_skill.get("name", "")
    if selected_skill["id"] == "outstanding-student":
        variant = infer_honor_variant(payload.initial_request)
        # The manual selector labels this skill as student / three-good-student;
        # retain an explicit ambiguity when the user mentions both variants.
        if not variant and not (
            any(term in payload.initial_request for term in ("优秀团员", "优秀共青团员"))
            and any(term in payload.initial_request for term in ("优秀学生", "三好学生"))
        ):
            variant = "outstanding_student"
        if variant:
            state["skill_variant"] = variant
            if variant == "outstanding_youth_league":
                state["skill_name"] = "优秀团员"
    state["skill_category"] = selected_skill.get("category", "")
    if payload.initial_request.strip():
        state["initial_request"] = payload.initial_request.strip()
    state["template_preference"] = (
        "not_asked"
        if payload.has_template is None
        else "has_template" if payload.has_template else "generic"
    )
    if project_title and project_title != "我的大创项目":
        state["project_name"] = project_title
        state["confirmed_facts"] = {"project_name": project_title}
        state["fact_sources"] = {"project_name": "学生在新建项目表单中填写"}
    store.update_project(project["id"], state=state)
    if payload.initial_request.strip():
        greeting = f"已为你选择「{state['skill_name']}」赛道。接下来我会按该赛道要求收集信息并协助撰写；先从你刚才的需求开始。"
    elif state["template_preference"] == "has_template":
        greeting = f"好，我们按「{state['skill_name']}」赛道和学校模板来。请上传模板，再告诉我你目前准备到哪一步。"
    elif state["template_preference"] == "generic":
        greeting = f"好，我们开始准备「{state['skill_name']}」。没有模板时先使用通用结构，并提醒你提交前核对学校要求。你可以先说说目前已有的材料或想法。"
    else:
        greeting = f"我们先一步一步准备「{state['skill_name']}」。你可以先说说目前的想法，或上传已有材料。"
    store.add_message(project["id"], "assistant", greeting)
    project = store.get_project(project["id"]) or project
    return project


@app.post("/api/projects/conversation")
def create_conversation_project() -> dict[str, Any]:
    """Start a general conversation without silently selecting a Skill."""
    project = store.create_project(title="新对话")
    state = dict(project["state"])
    state.update(skill_id="", skill_name="", skill_category="", template_preference="not_asked")
    store.update_project(project["id"], state=state)
    store.add_message(project["id"], "assistant", "你好！告诉我你想申请什么、需要准备什么材料，或者先说说你的想法。")
    result = store.get_project(project["id"]) or project
    result["messages"] = store.messages(project["id"])
    return result


@app.post("/api/projects/start")
def start_conversation_project() -> dict[str, Any]:
    """Start with a conversational template question instead of a long setup form."""
    project = store.create_project()
    state = dict(project["state"])
    state["template_preference"] = "not_asked"
    store.update_project(project["id"], state=state)
    greeting = (
        "你好！我们先一步一步来。首先想确认：你手头有学校下发的大创申报模板吗？"
        "有的话可以在聊天框下方点“添加材料”，选择“学校模板”上传；没有的话，我会使用通用模板并提醒你提交前核对。"
    )
    store.add_message(project["id"], "assistant", greeting)
    result = store.get_project(project["id"]) or project
    result["messages"] = store.messages(project["id"])
    return result


@app.get("/api/projects")
def list_projects(view: str = "") -> dict[str, Any]:
    projects = store.list_projects()
    if view == "sidebar":
        return {"projects": [
            {
                "id": project["id"],
                "title": project["title"],
                "state": {
                    key: value for key, value in project["state"].items()
                    if key in {"skill_name", "skill_category"} and isinstance(value, str)
                },
            }
            for project in projects
        ]}
    return {"projects": projects}


@app.get("/api/projects/{project_id}")
def get_project(project_id: str, view: str = "") -> dict[str, Any]:
    project = _safe_project(project_id)
    project["messages"] = store.messages(project_id, limit=80)
    if view != "workspace":
        project["documents"] = [_public_document(d) for d in store.list_documents(project_id)]
    return project


@app.get("/api/projects/{project_id}/documents")
def list_project_documents(project_id: str) -> dict[str, Any]:
    _safe_project(project_id)
    return {"documents": [_public_document(d) for d in store.list_documents(project_id)]}


@app.post("/api/projects/{project_id}/skill")
def select_conversation_skill(project_id: str, payload: ConversationSkillInput) -> dict[str, Any]:
    """Let the user resolve ambiguity without overwriting an existing project track."""
    project = _safe_project(project_id)
    state = dict(project["state"])
    if state.get("skill_id") != "":
        raise HTTPException(status_code=409, detail="该项目已有赛道，请新建对话准备其他材料。")
    skill = skill_registry.get(payload.skill_id)
    if not skill:
        raise HTTPException(status_code=422, detail="未找到该申报赛道。")
    state["skill_id"] = skill["id"]
    state["skill_name"] = skill.get("display_name") or skill.get("name", "")
    state["skill_category"] = skill.get("category", "")
    if skill["id"] == "outstanding-student":
        state["skill_variant"] = "outstanding_student"
    return store.update_project(project_id, state=state) or {}


@app.patch("/api/projects/{project_id}")
def update_project(project_id: str, payload: ProjectUpdate) -> dict[str, Any]:
    _safe_project(project_id)
    fields = {k: v for k, v in payload.model_dump().items() if v is not None}
    project = store.update_project(project_id, **fields)
    return project or {}


@app.delete("/api/projects/{project_id}")
def delete_project(project_id: str) -> dict[str, bool]:
    return {"deleted": store.delete_project(project_id)}


def _upload_save_failure(name: str, *, unregistered_file: Path | None = None) -> dict[str, Any]:
    if unregistered_file is not None:
        try:
            unregistered_file.unlink(missing_ok=True)
        except OSError:
            logging.getLogger(__name__).warning("无法清理未登记的上传文件")
    unknown = unregistered_file is None
    return {
        "document": {"original_name": name},
        "error": "保存结果暂不明确，请先查看材料列表，确认后再重试。" if unknown else "文件未保存，请重试。",
        "save_status": "unknown" if unknown else "failed",
        "chunk_count": 0,
        "needs_confirmation": unknown,
    }


@app.post("/api/projects/{project_id}/documents")
async def upload_documents(
    project_id: str,
    files: list[UploadFile] = File(...),
    kind: str = "source",
) -> dict[str, Any]:
    _safe_project(project_id)
    if kind not in {"source", "template", "photo", "official"}:
        raise HTTPException(status_code=400, detail="kind 只能是 source、template、photo 或 official")
    if not files or len(files) > 12:
        raise HTTPException(status_code=400, detail="一次可上传 1–12 个文件")
    # Validate the entire batch before writing any file. A late invalid file
    # must not make an already-saved earlier file look like a failed upload.
    for upload in files:
        name = Path(upload.filename or "upload").name
        ext = Path(name).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(status_code=415, detail=f"不支持文件类型：{ext or '无扩展名'}")
        if kind == "photo" and ext not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise HTTPException(status_code=415, detail="项目照片只支持 PNG/JPG/WebP")
        size = 0
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(status_code=413, detail=f"{name} 超过 50 MB")
        await upload.seek(0)
    project_folder = prepare_project_folder(store, project_id)
    results = []
    for upload in files:
        name = Path(upload.filename or "upload").name
        ext = Path(name).suffix.lower()
        document_id = os.urandom(16).hex()
        stored_path = project_folder / f"{document_id}{ext}"
        try:
            content = await upload.read(MAX_UPLOAD_BYTES + 1)
            stored_path.write_bytes(content)
        except (OSError, ValueError):
            results.append(_upload_save_failure(name, unregistered_file=stored_path))
            continue
        try:
            document = store.add_document(
                project_id,
                name,
                str(stored_path),
                kind,
                mimetypes.guess_type(name)[0] or "application/octet-stream",
                document_id=document_id,
            )
        except DocumentRegistrationRejected:
            results.append(_upload_save_failure(name, unregistered_file=stored_path))
            continue
        except Exception:
            document = None
        if document is None:
            # The remote adapter already reconciles failed receipts against all
            # upload metadata. An empty read can precede a delayed cloud commit.
            if not isinstance(store, Store):
                results.append(_upload_save_failure(name))
                continue
            # An insert can commit before its receipt is lost. Recover by the
            # same ID and finish processing without creating a second document.
            try:
                document = store.get_document(document_id, download=False)
            except Exception:
                results.append(_upload_save_failure(name))
                continue
            if document is None:
                results.append(_upload_save_failure(name, unregistered_file=stored_path))
                continue
        try:
            item = _process_uploaded_document(document, content)["documents"][0]
        except Exception:
            # A storage read or write can fail after recognition was saved.
            # Never overwrite the extracted text just because the receipt was lost.
            try:
                current = store.get_document(document_id, download=False)
            except Exception:
                current = None
            if current and current.get("extraction_status") in {"ready", "needs_review", "error"}:
                item = _document_processing_result(current)["documents"][0]
            else:
                item = {
                    "document": _public_document(current or document),
                    "chunk_count": 0,
                    "needs_confirmation": True,
                    "processing_status": "unknown",
                    "error": "原文件已登记，请刷新材料列表核对识别进度。",
                }
        results.append(item)
    if isinstance(store, Store):
        try:
            if not store.project_exists(project_id):
                raise ProjectRemovedError("项目已删除")
        except (sqlite3.Error, OSError):
            # The final deletion check is independent of the per-file receipts.
            logging.getLogger(__name__).warning("上传结束时无法核对项目状态")
    return {"documents": results, "note": "请逐项查看上传结果；已保存的非模板文字须由你核对确认后才能用于检索。"}


def _check_leader_photo(project: dict[str, Any], request: Request, registration_id: str | None = None) -> None:
    expected = request.headers.get("X-Expected-Leader-Photo")
    current = project["state"].get("leader_photo")
    if expected is None or (registration_id and current == registration_id):
        return
    if expected != (current or "none"):
        raise MaterialConflict("负责人照片已变更，请核对最新照片后再操作。")


def _set_leader_photo(project, document_id):
    state = dict(project["state"])
    if state.get("leader_photo") == document_id:
        return
    state["leader_photo"] = document_id
    state["confirmed_facts"] = {**state.get("confirmed_facts", {}), "leader_photo": document_id}
    state["fact_sources"] = {**state.get("fact_sources", {}), "leader_photo": "用户在网页中上传负责人照片"}
    try:
        updated = store.update_project(project["id"], state=state, expected_revision=project["material_revision"])
    except (RuntimeError, OSError):
        # A remote write may have committed before its response was lost.
        current = store.get_project(project["id"])
        if current and current["state"].get("leader_photo") == document_id:
            return
        raise
    if not updated:
        raise MaterialConflict("项目已变更，请刷新后重试。")


def _discard_photo(project_id: str, document_id: str) -> bool:
    # Only remove a photo owned by this project. IDs in older project state
    # may refer to missing or unrelated documents.
    document = store.get_document(document_id, download=False)
    if document and document["project_id"] == project_id and document["kind"] == "photo":
        return store.delete_document(document_id) is not None
    return False


@app.post("/api/projects/{project_id}/leader-photo")
async def upload_leader_photo(
    project_id: str,
    request: Request,
    file: UploadFile = File(...),
) -> dict[str, Any]:
    project = _safe_project(project_id)
    _check_leader_photo(project, request)
    name = Path(file.filename or "photo.png").name
    ext = Path(name).suffix.lower()
    if ext not in {".png", ".jpg", ".jpeg", ".webp"}:
        raise HTTPException(status_code=415, detail="照片只支持 PNG/JPG/WebP")
    content = await file.read(MAX_UPLOAD_BYTES + 1)
    if not content:
        raise HTTPException(status_code=400, detail="照片文件为空，请重新选择。")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail=f"{name} 超过 50 MB")
    project_folder = prepare_project_folder(store, project_id)
    document_id = os.urandom(16).hex()
    stored_path = project_folder / f"{document_id}{ext}"
    old_photo_id = project.get("state", {}).get("leader_photo")
    registered = False
    publishing = False
    try:
        stored_path.write_bytes(content)
        store.add_document(
            project_id, name, str(stored_path), "photo",
            mimetypes.guess_type(name)[0] or "image/png", document_id=document_id,
        )
        registered = True
        store.update_document_extraction(document_id, "", "ready", "", 0, confirmed=True, confirmed_by_user=True)
        document = store.get_document(document_id)
        if not document or not document.get("confirmed"):
            raise MaterialConflict("新照片未完成登记，请刷新后重试。")
        # Confirmation itself may advance the material revision.
        current = _safe_project(project_id)
        if current["state"].get("leader_photo") != old_photo_id:
            raise MaterialConflict("负责人照片已变更，请刷新后重试。")
        publishing = True
        _set_leader_photo(current, document_id)
    except Exception as exc:
        # An unacknowledged cloud registration or publication can still commit.
        can_discard = registered or isinstance(store, Store)
        if (can_discard and (not publishing or isinstance(exc, MaterialConflict))
                or isinstance(exc, DocumentRegistrationRejected)):
            try:
                if can_discard:
                    _discard_photo(project_id, document_id)
                stored_path.unlink(missing_ok=True)
            except Exception:
                logger.exception("清理未使用的负责人照片失败")
        raise
    if old_photo_id:
        try:
            _discard_photo(project_id, old_photo_id)
        except Exception:
            logger.exception("清理已替换的负责人照片失败")
    return {
        "success": True,
        "document_id": document_id,
        "document": _public_document(document),
        "url": f"/api/documents/{document_id}/file",
    }


@app.delete("/api/projects/{project_id}/leader-photo")
def delete_leader_photo(project_id: str, request: Request) -> dict[str, Any]:
    project = _safe_project(project_id)
    _check_leader_photo(project, request)
    photo_id = project.get("state", {}).get("leader_photo")
    if photo_id:
        # Local deletion clears the matching project selection in the same
        # transaction. Retain it when the original cannot yet be removed.
        if isinstance(store, Store) and _discard_photo(project_id, photo_id):
            return {"success": True}
        state = dict(project["state"])
        state.pop("leader_photo", None)
        confirmed = dict(state.get("confirmed_facts", {}))
        confirmed.pop("leader_photo", None)
        state["confirmed_facts"] = confirmed
        state.get("fact_sources", {}).pop("leader_photo", None)
        if not store.update_project(project_id, state=state, expected_revision=project["material_revision"]):
            raise MaterialConflict("项目已变更，请刷新后重试。")
        _discard_photo(project_id, photo_id)
    return {"success": True}


@app.post("/api/projects/{project_id}/documents/from-storage")
def register_cloud_upload(project_id: str, payload: StorageDocumentInput, request: Request) -> dict[str, Any]:
    project = _safe_project(project_id)
    if payload.is_leader and payload.kind != "photo":
        raise HTTPException(422, "负责人照片须使用照片类型登记。")
    if payload.is_leader:
        _check_leader_photo(project, request, payload.document_id)
    owner = request_identity.get() or {}
    observability.bind(trace_id=observability.correlated("upload", owner.get("user_id", "local"), payload.document_id))
    if not hasattr(store, "register_document"):
        raise HTTPException(status_code=400, detail="此接口仅用于云端直传材料。")
    try:
        document = store.register_document(
            project_id=project_id,
            document_id=payload.document_id,
            original_name=Path(payload.original_name).name,
            storage_path=payload.storage_path,
            kind=payload.kind,
            content_type=payload.content_type or mimetypes.guess_type(payload.original_name)[0] or "",
            download=False,
        )
        if payload.is_leader:
            current = _safe_project(project_id)
            if current["state"].get("leader_photo") not in (project["state"].get("leader_photo"), document["id"]):
                raise MaterialConflict("负责人照片已变更，请刷新后重试。")
            _set_leader_photo(current, document["id"])
        if not payload.process_now:
            return {
                "documents": [{"document": _public_document(document), "chunk_count": 0}],
                "note": "原文件已保存，文字识别单独进行；识别失败不会删除原文件。",
            }
        return _process_uploaded_document(document)
    except (MaterialConflict, HTTPException):
        raise
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=503, detail="暂时无法核实材料登记结果，请先查看项目材料列表。",
        ) from exc


def _document_processing_result(document: dict[str, Any]) -> dict[str, Any]:
    item = {"document": _public_document(document), "chunk_count": 0,
            "needs_confirmation": document["kind"] != "template" and not document.get("confirmed")}
    if document.get("extraction_status") == "error":
        item["error"] = document.get("extraction_warning") or "识别失败，请重试。"
        return {"documents": [item], "note": "原文件已保存，识别失败可单独重试。"}
    return {"documents": [item], "note": "材料已保存；非模板文字须由你核对确认后才能用于检索。"}


def _process_uploaded_document(document: dict[str, Any], content: bytes | None = None) -> dict[str, Any]:
    """Processing is separate from upload/registration, and can be retried by ID."""
    document_id = document["id"]
    project_id = document["project_id"]
    template = document["kind"] == "template"
    if document.get("confirmed") or document.get("extraction_status") == "ready":
        return _document_processing_result(document)
    previous_template = _safe_project(project_id).get("template_document_id") if template else None

    owner = request_identity.get() or {}
    observability.bind(project_id=project_id,
                       trace_id=observability.correlated("upload", owner.get("user_id", "local"), document_id))
    try:
        if content is None:
            loaded = store.get_document(document_id)
            if not loaded:
                raise HTTPException(404, "材料不存在")
            path = Path(loaded["stored_path"])
            if path.stat().st_size > MAX_UPLOAD_BYTES:
                raise ValueError("单个文件最大支持 50 MB。")
            content = path.read_bytes()
        observability.emit("upload.parsing", stage="extract", status="started", metadata={"file_bytes": len(content)})
        extraction = _extract_uploaded_document(document["original_name"], content, document["kind"])
    except HTTPException:
        raise
    except Exception as exc:
        observability.emit("upload.parsing", stage="extract", status="failed", level="error", error=exc)
        extraction = Extraction(text="", warning=_document_extraction_error(exc), status="error")
    else:
        observability.emit("upload.parsing", stage="extract", status="failed" if extraction.status == "error" else "completed",
                           code="MATERIAL_PARSE_FAILED" if extraction.status == "error" else None)

    if template and extraction.status != "error":
        project = _safe_project(project_id)
        active_template = project.get("template_document_id")
        if active_template == previous_template and active_template != document_id:
            # Publish the selection before marking processing complete. A failed
            # project write leaves the material retryable; a lost success response
            # can resume with the selection already in place.
            state = {**project["state"], "template_preference": "has_template",
                     "template_answer": f"已上传模板：{document['original_name']}"}
            if not store.update_project(project_id, template_document_id=document_id, state=state,
                                        expected_revision=project["material_revision"]):
                raise HTTPException(404, "项目不存在")

    # Both a result and a parsing error can arrive after a student's correction.
    # The database evaluates these conditions within the write itself.
    store.update_document_extraction(
        document_id, extraction.text, extraction.status, extraction.warning, extraction.low_confidence_count,
        confirmed=template and extraction.status != "error", only_unprocessed=True,
        expected_revision=document.get("review_revision"),
    )
    current = store.get_document(document_id, download=False)
    if not current:
        raise HTTPException(404, "材料不存在")
    return _document_processing_result(current)


@app.post("/api/documents/{document_id}/process")
def process_cloud_document(document_id: str) -> dict[str, Any]:
    if not CLOUD_MODE:
        raise HTTPException(status_code=400, detail="此接口仅用于云端材料。")
    document = store.get_document(document_id, download=False)
    if not document:
        raise HTTPException(status_code=404, detail="材料不存在")
    _safe_project(document["project_id"])
    return _process_uploaded_document(document)


@app.patch("/api/documents/{document_id}/confirm")
def confirm_document(document_id: str, payload: ConfirmDocument) -> dict[str, Any]:
    document = store.get_document(document_id, download=False)
    if not document:
        raise HTTPException(status_code=404, detail="材料不存在")
    from proposal.document_review import DocumentReviewUnavailable, review_document
    text = payload.corrected_text if payload.corrected_text is not None else document["extracted_text"]
    try:
        reviewed, chunks, index_mode = review_document(store, retriever, document, text, payload.confirmed, payload.expected_revision)
    except MaterialConflict:
        raise
    except DocumentReviewUnavailable as exc:
        raise HTTPException(503, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "document": _public_document(reviewed),
        "indexed_chunks": chunks,
        "index_mode": index_mode,
    }


@app.get("/api/documents/{document_id}/file")
def document_file(document_id: str) -> FileResponse:
    document = store.get_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="材料不存在")
    path = Path(document["stored_path"]).resolve()
    try:
        path.relative_to(store.files_dir.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="材料路径无效") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="材料文件不存在")
    return FileResponse(path, media_type=document["content_type"], filename=document["original_name"])


@app.delete("/api/documents/{document_id}")
def delete_document(document_id: str) -> dict[str, bool]:
    document = store.delete_document(document_id)
    if not document:
        raise HTTPException(status_code=404, detail="材料不存在")
    if not isinstance(store, Store):
        _clear_removed_document_references(document)
    return {"deleted": True}


def _clear_removed_document_references(document: dict[str, Any]) -> None:
    project_id = document["project_id"]
    for _ in range(3):
        project = store.get_project(project_id)
        if not project:
            return
        fields = document_removal_fields(project, document, notice_links_managed=isinstance(store, SupabaseStore))
        if not fields:
            return
        try:
            store.update_project(project_id, expected_revision=project["material_revision"], **fields)
            return
        except MaterialConflict:
            continue
    raise MaterialConflict("材料已删除，项目同时发生变更，未能同步清理材料引用。")


@app.post("/api/projects/{project_id}/chat")
def chat(project_id: str, payload: ChatInput, request: Request) -> dict[str, Any]:
    project = _safe_project(project_id)
    text = payload.message.strip()
    from proposal import material_questions
    prefixes = (material_questions.PREFIX, material_questions.LOCAL_PREFIX, material_questions.DEEPSEEK_PREFIX)
    prefix = next((p for p in prefixes if text.startswith(p)), None)
    if prefix:
        if material_acceptance.enabled(project_id) and (prefix != material_questions.DEEPSEEK_PREFIX
                or os.getenv("STARDUST_CREDENTIAL_BROKER", "").lower() != "true"):
            raise HTTPException(422, "验收项目的材料问答需要使用个人 DeepSeek 凭据代办。")
        from proposal.agent_chat_api import durable_chat
        if prefix != material_questions.PREFIX:
            from proposal.direct_engine import engine_only
            if not engine_only():
                raise HTTPException(503, "Spring 材料问答未启用。")
            if prefix == material_questions.LOCAL_PREFIX and request.headers.get("x-stardust-local-material-qa") != "enabled":
                raise HTTPException(503, "本地材料问答未启用。")
            # Only Spring needs the saved credential. Ignore any config supplied by the browser.
            payload = payload.model_copy(update={"llm_config": None})
        question = text.removeprefix(prefix).strip()
        if not 2 <= len(question) <= 300:
            raise HTTPException(422, "请输入 2–300 字的材料问题。")
        if not (payload.idempotency_key or payload.resume_turn_id):
            raise HTTPException(422, "请携带本次材料问答的请求编号。")
        return durable_chat(store, project_id, payload, request,
                            lambda: _material_question_reply(project, question, payload, request, prefix=prefix))
    if (_membership_checkout_enabled() and payload.llm_config is not None
            and payload.llm_config.provider in {"preset", "platform_trial"} and project["state"].get("skill_id") == ""):
        from proposal.agent_chat_api import durable_chat
        if not (payload.idempotency_key or payload.resume_turn_id):
            raise HTTPException(422, "请携带本次试用对话的请求编号。")
        if len(text.encode("utf-8")) > 3600:
            raise HTTPException(422, "体验对话仅支持短文本，请缩短后重试。")
        if isinstance(payload.llm_config, TrialChatConfig):
            # Both selectors use this free-only handler and must resume the same turn.
            payload = payload.model_copy(update={"llm_config": LLMConfigInput(model="workbench-bundle")})
        return durable_chat(store, project_id, payload, request,
                            lambda: _membership_trial_reply(project_id, payload, request, text))
    state = dict(project["state"])
    fields: dict[str, Any] = {}
    recent_messages = store.messages(project_id, limit=8)
    previous_assistant = next((message["content"] for message in reversed(recent_messages)
                               if message["role"] == "assistant"), "")
    from proposal.track_clarification import INTERNET_TRACK_QUESTION, is_track_choice, should_ask_internet_track
    ask_internet_track = False
    # Only conversations explicitly created without a Skill are eligible for
    # automatic selection. Never switch an existing project's chosen track.
    if state.get("skill_id") == "" and dispatcher:
        # Keep a chat turn from silently invoking a second model just to route;
        # ambiguous requests remain in conversation until clarified.
        route = dispatcher.route(text, top_n=5, allow_model=False)
        if previous_assistant == INTERNET_TRACK_QUESTION and is_track_choice(text):
            route = dispatcher.route("中国国际大学生创新大赛 " + text, top_n=5, allow_model=False)
        ask_internet_track = should_ask_internet_track(text, route)
        selected = skill_registry.get(route.get("selected") or "")
        if selected:
            state["skill_id"] = selected["id"]
            state["skill_name"] = selected.get("display_name") or selected.get("name", "")
            state["skill_category"] = selected.get("category", "")
            prior_request = next((message["content"] for message in reversed(recent_messages)
                                  if message["role"] == "user"), "")
            state["initial_request"] = ((prior_request + "\n" + text) if previous_assistant == INTERNET_TRACK_QUESTION
                                        else text)[:4000]
            if selected["id"] == "outstanding-student":
                variant = infer_honor_variant(text)
                if variant:
                    state["skill_variant"] = variant
                    if variant == "outstanding_youth_league":
                        state["skill_name"] = "优秀团员"
    template_preference = state.get("template_preference", "generic")
    normalized = re.sub(r"\s+", "", text).lower()
    mentions_template = "模板" in normalized
    negative_template = mentions_template and any(
        marker in normalized for marker in ("没有", "没", "无模板", "不需要", "通用模板")
    )
    positive_template = mentions_template and any(
        marker in normalized for marker in ("有", "收到", "已经拿到")
    )
    if template_preference == "not_asked":
        if negative_template or normalized in {"没有", "没", "不用", "没有的"}:
            state["template_preference"] = "generic"
            state["template_answer"] = text[:300]
        elif positive_template or normalized in {"有", "有的", "有学校模板"}:
            state["template_preference"] = "has_template"
            state["template_answer"] = text[:300]
    levels = ("国家级", "省级", "校级")
    level = text.strip()
    if level not in levels or not any(
        marker in previous_assistant for marker in ("申报级别", "项目级别", "哪个级别", "什么级别")
    ):
        match = re.search(
            r"(?:我想申报|我打算申报|我申报|我申请|计划申报|申报级别(?:是|为)?|项目级别(?:是|为)?|级别(?:是|为)?|定为)\s*(国家级|省级|校级)",
            text,
        )
        level = match.group(1) if match else None
    if level:
        fields["level"] = level
    fields.update(intake.initial_project_identity(text, project))
    if isinstance(payload.llm_config, LLMConfigInput):
        cfg = payload.llm_config
        key_hint = f"sk-...{cfg.api_key[-4:]}" if len(cfg.api_key) > 6 else "—"
        state["last_model_config"] = {
            "provider": cfg.provider,
            "model": cfg.model,
            "base_url": cfg.base_url,
            "key_hint": key_hint,
        }
    amendment = fact_updates.amendment({**project, "state": state}, text)
    if amendment:
        state[fact_updates.PENDING] = amendment
    if state != project["state"]:
        fields["state"] = state

    def save_setup():
        if fields:
            if not store.update_project(project_id, expected_revision=project["material_revision"], **fields):
                raise HTTPException(404, "项目不存在。")

    def reply():
        return _chat_reply(project_id, payload, request, project, state, fields, previous_assistant, ask_internet_track, amendment)

    if payload.idempotency_key or payload.resume_turn_id:
        from proposal.agent_chat_api import durable_chat
        return durable_chat(store, project_id, payload, request, reply, save_setup=save_setup)
    save_setup()
    return reply()


def _chat_reply(project_id, payload, request, project, state, fields, previous_assistant, ask_internet_track, amendment=None):
    text = payload.message.strip()
    if ask_internet_track or amendment:
        from proposal.track_clarification import INTERNET_TRACK_QUESTION
        message = INTERNET_TRACK_QUESTION
        if amendment:
            changes = "，".join(f"{fact_updates.LABELS[k]}{v or '撤回'}" for k, v in amendment["changes"].items())
            message = f"已记录待确认的口述：{changes}。请在「材料事实与信息」中点击「预览事实更新」，核对受影响的章节后同步。"
        # Keyed turns persist both messages in the journal's open/complete operations.
        if not (payload.idempotency_key or payload.resume_turn_id):
            store.add_message(project_id, "user", text)
            store.add_message(project_id, "assistant", message)
        stream = bool(payload.stream or (request.headers.get("accept") == "text/event-stream")
                      or (request.query_params.get("stream") == "true"))
        result = {"message": message, "tool_calls": [], "model": "evidence-only",
                  "setup_updated": bool(fields), "free_chat": False}
        if stream:
            def clarification_events():
                for event in ({"type": "delta", "text": message}, {"type": "done", **result}):
                    yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            return StreamingResponse(clarification_events(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        return result
    from proposal.knowledge import is_policy_question, mixed_drafting_request
    from proposal.chat_context import (is_grant_draft_request, is_outstanding_draft_request,
                                       is_scholarship_draft_request, is_scholarship_placeholder_request,
                                       is_scholarship_preparation_request)
    from proposal.transfer_draft import is_transfer_draft_request
    from proposal.motivation_draft import is_motivation_draft_request
    from proposal.graduate_draft import is_graduate_draft_request
    draft_request = mixed_drafting_request(text)
    graduate_local_reply = False
    if state.get("skill_id") == "graduate-recommendation":
        graduate_local_reply = is_graduate_draft_request(
            draft_request or text, {**project, "state": state}, documents=store.list_documents(project_id),
            history=store.messages(project_id, limit=200),
        )
    local_reply = (is_motivation_draft_request(draft_request or text, {**project, "state": state})
                   or is_transfer_draft_request(draft_request or text, {**project, "state": state})
                   or graduate_local_reply
                   or is_outstanding_draft_request(draft_request or text, {**project, "state": state}, previous_assistant)
                   or is_grant_draft_request(draft_request or text, {**project, "state": state})
                   or is_scholarship_placeholder_request(draft_request or text, {**project, "state": state})
                   or (is_scholarship_preparation_request(text, {**project, "state": state})
                       and not is_scholarship_draft_request(draft_request or text, {**project, "state": state})))
    if local_reply or (is_policy_question(text) and not draft_request):
        # Evidence-only answers neither call a model nor consume a free chat or
        # require a paid-model configuration. The project is already authorized.
        policy_stream = bool(payload.stream or (request.headers.get("accept") == "text/event-stream")
                             or (request.query_params.get("stream") == "true"))
        if policy_stream:
            def evidence_events():
                for event in agent.chat_stream(project_id, text):
                    event["setup_updated"] = bool(fields)
                    event["free_chat"] = False
                    yield f"event: {event.get('type', 'message')}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
            return StreamingResponse(evidence_events(), media_type="text/event-stream",
                                     headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
        result = agent.chat(project_id, text)
        result.update(setup_updated=bool(fields), free_chat=False)
        return result
    return _chat_model_response(project_id, payload, request, fields)


def _material_question_reply(project, question, payload, request, *, prefix):
    from proposal import material_questions
    from proposal.agent_journal import active_journal
    project_id = project["id"]
    sources, notice = active_journal.get().execute(
        "tool", {"name": "search_project_materials", "question": question, "project_id": project_id},
        lambda: material_questions.evidence(store, retriever, project, question))
    deepseek = prefix == material_questions.DEEPSEEK_PREFIX
    if deepseek:
        sources = material_questions.deepseek_sources(sources, question)
    if sources and prefix == material_questions.PREFIX:
        return _chat_model_response(project_id, payload, request, {},
                                    material_answer=lambda model: material_questions.answer(model, project_id, question, sources))
    result = {"message": notice, "sources": [], "model": "evidence-only",
              "tool_calls": ["search_project_materials"], "free_chat": False}
    if sources:
        # Retrieval already checked project, user confirmation, source location and privacy choices.
        inputs = {"project_id": project_id, "question": question, "sources": [s["text"] for s in sources]}
        engine = "spring-ai-ollama"
        if deepseek:
            inputs["provider"] = "deepseek"
            engine = "spring-ai-deepseek"

        def ask_spring():
            started = time.monotonic()
            reply = cloud_business.call("/v1/engine/material-answer", inputs, token=store._identity()["access_token"], timeout=70)
            if deepseek:
                usage = reply.pop("usage", {})
                store.record_token_usage(project_id, "chat", reply["model"], prompt_tokens=usage.get("prompt_tokens") or 0,
                                         completion_tokens=usage.get("completion_tokens") or 0, total_tokens=usage.get("total_tokens") or 0,
                                         latency_ms=int((time.monotonic() - started) * 1000), key_fingerprint="user-provided")
            return reply

        try:
            reply = active_journal.get().execute("model", {"engine": engine, **inputs}, ask_spring)
        except cloud_business.CloudBusinessError as exc:
            if deepseek and exc.status == 422:
                raise HTTPException(422, "请在当前账号的模型设置中保存 DeepSeek 官方 API 地址、模型和 Key。") from None
            if deepseek and exc.status == 503:
                raise HTTPException(503, "未能取得 DeepSeek 的回答，请刷新并查看本轮记录。") from None
            if exc.status == 503:
                raise HTTPException(503, "未能取得本地材料模型的回答，请刷新并查看本轮记录。") from None
            raise
        message, refs = material_questions.selected_quotes(json.dumps(reply["selection"]), sources, question)
        result.update(message=message, sources=refs, model=reply["model"])
    if not (payload.stream or request.headers.get("accept") == "text/event-stream"
            or request.query_params.get("stream") == "true"):
        return result

    def events():
        for event in material_questions.reply_events(result):
            yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
    return StreamingResponse(events(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


_CHAT_MODEL_FAILURE = "本次生成未完成，请先查看对话结果和用量记录，再决定是否重试。"
_PAPER_LOOKUP_HINT = " 也可以在「检索学术论文」输入主题关键词直接查 Crossref。"
_CHAT_MODEL_NOTICES = {
    LOCAL_MODEL_TIMEOUT_MESSAGE,
    *(str(_http_model_error(code, True, True)) for code in (400, 401, 403)),
    "本次生成未完成，请稍后查看。",
    "本机 Ollama 拒绝连接，请检查服务是否已启动。",
    "无法连接模型服务，请检查网络或稍后重试。",
    "本轮处理时间已用完，请缩小问题范围后重试。",
    "本轮资料检索时间已用完，回复尚未完成。系统没有自动重试，请缩小检索范围后继续。",
    "模型连接中断，本次回复未完成，请稍后重试。",
    "模型未返回可用正文，本次请求未完成。请稍后重试。",
    "模型未返回可用正文，请查看本次预留积分的用量记录。",
    "模型未返回完整申请书草稿，本次请求未完成；请先查看结果与费用状态，再决定是否重试。",
    "生成内容过长，未能完整返回。预留积分待核对。",
    "本次积分预留状态待核对，请稍后查看积分记录。",
    "本次生成未完成，请查看原任务和积分记录。",
    "本次生成超时，请稍后查看任务状态。",
    "本次生成超时，请稍后重试。",
}


def _chat_model_notice(exc: ModelUnavailable) -> str:
    # Some transports interpolate endpoint URLs or provider diagnostics. Only
    # publish known copy, including the fixed recovery suffix from paper_lookup.
    detail = str(exc)
    message = detail.removesuffix(_PAPER_LOOKUP_HINT)
    suffix = _PAPER_LOOKUP_HINT if message != detail else ""
    if message in _CHAT_MODEL_NOTICES or re.fullmatch(
        r"模型服务返回 HTTP [1-5][0-9]{2}。请检查 API 地址、密钥、模型名和账户额度。", message
    ):
        return message + suffix
    if message.startswith("无法连接本机 Ollama（"):
        return "无法连接本机 Ollama。请先启动 Ollama，并确认已下载所选模型。" + suffix
    if isinstance(exc, ModelRequestRejected):
        return "模型服务暂时拒绝了本次请求。" + suffix
    return _CHAT_MODEL_FAILURE + suffix


def _chat_stream_failure(exc: Exception) -> tuple[str, str, str]:
    if isinstance(exc, InsufficientCreditsError):
        return "INSUFFICIENT_CREDITS", "warning", "积分不足，请充值后继续，或使用自带 API Key。"
    if isinstance(exc, PendingUsageError):
        return "BILLING_RECONCILIATION_PENDING", "warning", "有一笔模型用量正在核对，请稍后重试。"
    if isinstance(exc, ModelUnavailable):
        code = "UPSTREAM_REJECTED" if isinstance(exc, ModelRequestRejected) else "MODEL_EXECUTION_FAILED"
        return code, "error", _chat_model_notice(exc)
    if isinstance(exc, JournalConflict):
        message = str(exc)
        if message not in {
            "本轮执行租约已失效，请查看原任务。", "材料版本已变化，请重新发起。",
            "材料索引已变化，请重新发起。", "材料版本或索引已变化，请重新发起。",
            "本轮对话历史已变化，请重新发起。", "该轮对话仍在执行，请稍后用原请求恢复。",
            "项目、材料或对话已变化，请保留原结果并发起新一轮。",
            "上次调用结果尚未确认，不会自动重发。请查看用量记录。",
            "上次调用结果尚未确认，不会自动重发。请查看已收到的内容和用量记录。",
            "恢复步骤与原请求不一致，已停止执行。", "这一步的执行结果尚未确认，不会自动重发。",
            "恢复步骤与原请求不一致或结果未确认，已停止执行。", "单步结果过大，已停止自动恢复。",
        }:
            message = "本轮状态尚未确认。请保留原输入，稍后恢复原任务；系统不会自动重发未知调用。"
        return "REVISION_CONFLICT", "warning", message
    if isinstance(exc, RuntimeError) and exc.args == ("本次对话无法安全保存，模型请求未发送。",):
        return "OPERATION_FAILED", "error", "本次对话无法安全保存，模型请求未发送。"
    return "OPERATION_FAILED", "error", "本轮对话处理失败，请先查看对话记录，再决定是否重试。"


def _membership_trial_reply(project_id, payload, request, text):
    from proposal.agent_chat_api import trial_operation
    from proposal.agent_journal import active_journal
    from proposal.material_questions import reply_events

    journal = active_journal.get()
    if not _platform_bundle_ready() or not journal or not journal.cloud or not cloud_business.enabled():
        raise HTTPException(503, "体验对话暂不可用。")
    remaining = trial_operation(store, _current_user_id(request))
    if remaining < 0:
        raise HTTPException(402, "体验额度暂不可用，可购买或兑换项目套餐。")
    model = text_model()
    candidate = OllamaAgent(store, tools, model=model, **bailian.platform_text_options())
    if not bailian.enabled():
        candidate.request_opener = wopally_urlopen  # No secondary provider or retry for a trial.
    inputs = {"model": model, "stream": False, "options": {"num_predict": 512}, "messages": [
        {"role": "system", "content": "你是 Stardust Agent。简短回答本轮问题，涉及申报细则时提示核验官方通知。"},
        {"role": "user", "content": text},
    ]}
    try:
        index, operation = journal.begin("model", {"trial": inputs})
        if operation["cached"]:
            message = operation["result"]["message"]
        else:
            try:
                response = candidate._post("/api/chat", inputs, timeout=35)
            except ModelRequestRejected:
                journal.reject_model(index)
                raise
            message = response["message"]["content"].strip()
            if not message:
                raise ModelUnavailable("体验模型未返回文本。")
            journal.record(index, {"message": message})
            try:
                candidate._record_usage(project_id, "membership_trial", response)
            except (ValueError, RuntimeError):
                logger.warning("Unable to record trial token usage")
    except ModelUnavailable as exc:
        logger.warning("Trial model request failed (%s): %s", type(exc).__name__,
                       type(exc.__cause__).__name__ if exc.__cause__ else "no cause")
        raise HTTPException(503, _chat_model_notice(exc)) from None
    finally:
        operation_id = getattr(journal, "membership_trial_id", None)
        if operation_id:
            try:
                store.finish_membership_trial(operation_id)
            except (ValueError, RuntimeError):
                logger.warning("Unable to close trial admission receipt")
    result = {"message": message, "tool_calls": [], "model": model, "setup_updated": False,
              "free_chat": True, "free_chats_remaining": remaining}
    if not (payload.stream or request.headers.get("accept") == "text/event-stream"
            or request.query_params.get("stream") == "true"):
        return result

    def frames():
        for event in reply_events(result):
            yield f"event: {event['type']}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"

    return StreamingResponse(frames(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


def _chat_model_response(project_id, payload, request, fields, *, material_answer=None):
    from proposal.agent_chat_api import trial_operation, refund_legacy_trial
    from proposal.agent_journal import active_journal
    text = payload.message.strip()
    cfg = payload.llm_config
    trial_only = isinstance(cfg, TrialChatConfig)
    user_id = _current_user_id(request)
    is_free = False
    remaining_free = -1
    wallet = None

    if cfg is not None and cfg.provider in {"preset", "platform_trial"} and not _membership_checkout_enabled():
        wallet = store.get_workbench_credit_balance(user_id)
        journal = active_journal.get()
        has_trial = wallet.get("trial_eligible") and wallet["free_chat_count"] > 0
        if (journal and journal.is_new and not has_trial
                and wallet["balance_micro_cny"] < WorkbenchMeter.TEXT_HOLD_MICRO_CNY):
            # Recovered turns may already own a trial or a completed model response.
            # A clarification or a deadline follow-up can also finish without inference.
            from proposal.chat_context import ambiguous_confirmation
            from proposal.policy_evidence import deadline_followup
            history = journal.runtime_history
            if material_answer is not None or (not ambiguous_confirmation(history, text)
                    and deadline_followup(text, history[-6:]) == text):
                raise HTTPException(402, "积分不足，本次模型请求未发送。请充值或切换自带 API Key。")
        if journal or has_trial:
            if not _platform_bundle_ready():
                raise HTTPException(status_code=503, detail="工作台服务账户与实际用量结算尚未接通")
            # The atomic store operation rechecks eligibility in case recharge
            # races this balance read.
            remaining_free = trial_operation(store, user_id)
            if remaining_free >= 0:
                is_free = True

    if trial_only and not is_free:
        raise HTTPException(402, "当前没有可用的免费对话额度。")

    is_stream = bool(payload.stream or (request.headers.get("accept") == "text/event-stream") or (request.query_params.get("stream") == "true"))
    if is_stream:
        # Snapshot once per turn. A cloud wallet RPC on every token can turn a
        # long response into hundreds of round trips and exceed Vercel's limit.
        free_chats_snapshot = remaining_free if is_free else int(
            (wallet if wallet is not None else store.get_workbench_credit_balance(user_id))
            .get("free_chat_count", 0)
        )
        if is_free:
            stream_candidate = OllamaAgent(store, tools, model=text_model(), **bailian.platform_text_options())
        else:
            stream_candidate = (
                _agent_for_config(payload.llm_config, request, project_id)
                if payload.llm_config is not None and payload.llm_config.provider == "preset"
                else _agent_for_config(payload.llm_config)
            )

        def sse_event_generator():
            observability.emit("model.stream", stage="invoke", status="started")
            try:
                if material_answer is not None:
                    from proposal.material_questions import reply_events
                    events = reply_events(material_answer(stream_candidate))
                else:
                    events = stream_candidate.chat_stream(project_id, text)
                for event in events:
                    kind = event["type"]
                    if kind == "error":
                        missing = event.get("error") == "找不到这个项目。"
                        code = "NOT_FOUND" if missing else "MODEL_EXECUTION_FAILED"
                        event = {"type": "error", "error": "找不到这个项目。" if missing else _CHAT_MODEL_FAILURE}
                    event["setup_updated"] = bool(fields)
                    event["free_chat"] = is_free
                    event["free_chats_remaining"] = free_chats_snapshot
                    frame = f"event: {kind}\ndata: {json.dumps(event, ensure_ascii=False)}\n\n"
                    if kind == "done":
                        observability.emit("model.stream", stage="result_returned", status="completed")
                    elif kind == "error":
                        observability.emit("model.stream", stage="result_returned", status="failed", level="error", code=code)
                    yield frame
            except Exception as exc:
                code, level, message = _chat_stream_failure(exc)
                observability.emit("model.stream", stage="invoke", status="failed", level=level, code=code)
                if is_free:
                    refund_legacy_trial(store, user_id)
                err = {"type": "error", "error": message}
                yield f"event: error\ndata: {json.dumps(err, ensure_ascii=False)}\n\n"

        return StreamingResponse(
            sse_event_generator(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
        )

    try:
        if is_free:
            candidate = OllamaAgent(store, tools, model=text_model(), **bailian.platform_text_options())
            observability.emit("model.execution", stage="invoke", status="started", metadata={"billable": False})
            result = material_answer(candidate) if material_answer else candidate.chat(project_id, text)
            observability.emit("model.execution", stage="result_returned", metadata={"billable": False})
            result["free_chat"] = True
            result["free_chats_remaining"] = remaining_free
        else:
            result = _metered_invoke(
                payload.llm_config, request, "chat", project_id,
                material_answer or (lambda model: model.chat(project_id, text)),
            )
            result["free_chat"] = False
            bal = store.get_workbench_credit_balance(user_id)
            result["free_chats_remaining"] = int(bal.get("free_chat_count", 0))
        result["setup_updated"] = bool(fields)
        return result
    except InsufficientCreditsError as exc:
        raise HTTPException(
            status_code=402,
            detail=str(exc) if _membership_checkout_enabled() else "积分不足，请充值后继续，或使用自带 API Key。"
        ) from exc
    except ModelUnavailable as exc:
        if is_free:
            refund_legacy_trial(store, user_id)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except BaseException:
        if is_free:
            refund_legacy_trial(store, user_id)
        raise


@app.get("/api/projects/{project_id}/outline/recommend")
def recommend_outline(project_id: str) -> dict[str, Any]:
    """Suggest an editable starting structure without a model or a write."""
    project = _safe_project(project_id)
    from proposal.outline_fallback import recommended_outline
    outline, notice = recommended_outline(project)
    return {"outline": outline, "warning": notice, "confirmed": False}


@app.post("/api/projects/{project_id}/outline/generate")
def generate_outline(project_id: str, payload: LLMRequest | None = None, request: Request = None) -> dict[str, Any]:
    project = _safe_project(project_id)
    try:
        outline = _metered_invoke(
            payload.llm_config if payload else None, request, "outline", project_id,
            lambda model: model.propose_outline(project_id),
        )
        warning = ""
    except ModelUnavailable as exc:
        from proposal.outline_fallback import recommended_outline
        outline, notice = recommended_outline(project)
        if not outline:
            raise HTTPException(status_code=409, detail=notice) from exc
        warning = f"模型暂不可用，先提供可编辑的起始目录。{notice}"
    return {"outline": outline, "warning": warning, "confirmed": False}


@app.post("/api/projects/{project_id}/sections/{section_id}/jobs")
def create_section_job(
    project_id: str,
    section_id: str,
    payload: CreateJobInput | None = None,
    request: Request = None,
) -> dict[str, Any]:
    project = _safe_project(project_id)
    current_content = (project.get("sections") or {}).get(section_id, "")
    cfg = payload.llm_config if payload else None
    idemp = payload.idempotency_key if payload else ""

    def _run():
        return _metered_invoke(
            cfg, request, f"section:{section_id}", project_id,
            lambda model: model.generate_section(project_id, section_id, persist=False),
        )

    runner = _current_job_runner()
    job = runner.submit_job(
        project_id=project_id,
        section_id=section_id,
        invoke_fn=_run,
        idempotency_key=idemp,
        current_section_content=current_content,
    )
    return job


@app.get("/api/projects/{project_id}/sections/{section_id}/jobs/{job_id}")
def get_section_job(project_id: str, section_id: str, job_id: str) -> dict[str, Any]:
    _safe_project(project_id)
    runner = _current_job_runner()
    job = runner.get_job_status(job_id)
    if not job or job.get("project_id") != project_id or job.get("section_id") != section_id:
        raise HTTPException(status_code=404, detail="任务不存在")
    return job


@app.post("/api/projects/{project_id}/sections/{section_id}/jobs/{job_id}/cancel")
def cancel_section_job(project_id: str, section_id: str, job_id: str) -> dict[str, Any]:
    _safe_project(project_id)
    runner = _current_job_runner()
    job = runner.get_job_status(job_id)
    if not job or job.get("project_id") != project_id or job.get("section_id") != section_id:
        raise HTTPException(404, "任务不存在")
    cancelled = runner.cancel_job(job_id)
    return {"cancelled": cancelled}


@app.get("/api/projects/{project_id}/sections/{section_id}/versions")
def list_section_versions(project_id: str, section_id: str, limit: int = 10, before: str | None = None) -> dict[str, Any]:
    _safe_project(project_id)
    page_size = max(1, min(limit, 100))
    rows = store.list_section_versions(project_id, section_id, limit=page_size + 1, before=before)
    versions = rows[:page_size]
    # A cloud bigint outside JavaScript's safe range must reach the restore URL intact.
    for version in versions:
        if isinstance(version["id"], int) and version["id"] >= 2**53:
            version["id"] = str(version["id"])
    cursor = str(versions[-1]["id"]) if len(rows) > page_size else None
    return {"versions": versions, "next_cursor": cursor}


@app.post("/api/projects/{project_id}/sections/{section_id}/versions/{version_id}/restore")
def restore_section_version(project_id: str, section_id: str, version_id: str,
                            payload: SectionPrecondition | None = None) -> dict[str, Any]:
    project = _safe_project(project_id)
    ver = store.get_section_version(version_id)
    if not ver or ver.get("project_id") != project_id or ver.get("section_id") != section_id:
        raise HTTPException(status_code=404, detail="版本不存在")
    content = ver["content"]
    current = project["sections"].get(section_id)
    result = {"restored": True, "version_id": version_id, "content": content,
              "material_revision": project["material_revision"]}
    if current == content:
        return result
    if payload:
        check_section_revision(project, section_id, payload.expected_revision, payload.base_content)
    if current is not None:
        try:
            store.save_section_version(project_id, section_id, current, source="before_restore")
        except ProjectRemovedError:
            raise
        except Exception as exc:
            raise HTTPException(503, "当前正文暂时无法备份，请稍后重试恢复。") from exc
    try:
        result["material_revision"] = write_section(store, project, section_id, content)
    except SectionProjectMissing as exc:
        raise HTTPException(404, str(exc)) from exc
    try:
        store.save_section_version(project_id, section_id, content, source="restore")
    except ProjectRemovedError:
        raise
    except Exception:
        result["notice"] = "正文已恢复，恢复记录暂未写入历史版本。"
    return result


@app.post("/api/projects/{project_id}/sections/{section_id}/generate")
def generate_section(
    project_id: str, section_id: str, payload: LLMRequest | None = None, request: Request = None
) -> dict[str, Any]:
    project = _safe_project(project_id)
    try:
        result = _metered_invoke(
            payload.llm_config if payload else None, request, f"section:{section_id}", project_id,
            lambda model: model.generate_section(project_id, section_id, persist=False))
        from proposal.generation_safety import persist_generated_section
        persist_generated_section(store, project, section_id, result)
        if result.get("material_applied"):
            from proposal.review_workflow import after_draft_saved
            result["review"] = after_draft_saved(store, project_id, "section_generation")
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.put("/api/projects/{project_id}/outline")
def update_outline(project_id: str, payload: OutlineUpdate) -> dict[str, Any]:
    project = _safe_project(project_id)
    if not 1 <= len(payload.outline) <= 20:
        raise HTTPException(status_code=400, detail="章节数须为 1–20")
    outline = []
    seen: set[str] = set()
    for index, item in enumerate(payload.outline):
        section_id = re.sub(r"[^a-zA-Z0-9_-]", "_", item.get("id", ""))[:80] or f"section_{index+1}"
        if section_id in seen:
            raise HTTPException(status_code=400, detail="章节标识不能重复")
        seen.add(section_id)
        title = item.get("title", "").strip()
        if not title:
            raise HTTPException(status_code=400, detail="章节标题不能为空")
        outline.append({"id": section_id, "title": title[:100]})
    if payload.base_outline is not None:
        current = [{"id": item["id"], "title": item["title"]} for item in project["outline"]]
        if payload.base_outline != current and outline != current:
            raise HTTPException(409, "目录已在其他页面修改，请核对两个版本后再保存。")
    existing_sections = dict(project["sections"])
    confirmed_state = dict(project["state"])
    confirmed_state["outline_confirmed"] = True
    archived = {
        item["id"]: item for item in confirmed_state.get("_archived_outline", [])
        if item["id"] not in seen
    }
    archived.update({item["id"]: item for item in project["outline"]
                     if item["id"] not in seen})
    if archived or "_archived_outline" in confirmed_state:
        confirmed_state["_archived_outline"] = list(archived.values())
    if outline == project["outline"] and confirmed_state == project["state"] and payload.expected_revision is None:
        return {"outline": outline, "material_revision": project["material_revision"],
                "archived_outline": list(archived.values())}
    for item in outline:
        existing_sections.setdefault(item["id"], "")
    updated = store.update_project(
        project_id,
        expected_revision=(payload.expected_revision if payload.expected_revision is not None
                           else project.get("material_revision", 0)),
        outline=outline,
        sections=existing_sections,
        state=confirmed_state,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="找不到这个项目。")
    return {"outline": outline, "material_revision": updated.get("material_revision", 0),
            "archived_outline": list(archived.values())}


@app.put("/api/projects/{project_id}/sections/{section_id}")
def update_section(project_id: str, section_id: str, payload: SectionUpdate) -> dict[str, Any]:
    project = _safe_project(project_id)
    if payload.expected_revision is not None or payload.base_content is not None:
        if section_id not in {s["id"] for s in project["outline"]}:
            raise HTTPException(422, "章节不存在")
    try:
        return save_manual_section(store, project, section_id, payload.content,
                                   payload.expected_revision, payload.base_content)
    except MaterialConflict:
        raise
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    except SectionProjectMissing as exc:
        raise HTTPException(404, str(exc)) from exc


@app.delete("/api/projects/{project_id}/diagrams/{diagram_id}")
def delete_diagram(project_id: str, diagram_id: str) -> dict[str, Any]:
    project = _safe_project(project_id)
    diagrams = [dict(d) for d in project.get("diagrams", []) if d.get("id") != diagram_id]
    store.update_project(project_id, diagrams=diagrams)
    return {"ok": True, "diagram_id": diagram_id}


@app.post("/api/projects/{project_id}/diagrams")
def save_diagram(project_id: str, payload: DiagramInput) -> dict[str, Any]:
    _safe_project(project_id)
    result = tools.save_diagram(project_id, payload.title, payload.nodes, payload.diagram_id)
    if result.get("error"):
        raise HTTPException(status_code=400, detail=result["error"])
    diagram = result["diagram"]
    if diagram.get("preview") and hasattr(store, "persist_generated_file"):
        storage_path = store.persist_generated_file(
            project_id, f"{diagram['id']}.png", diagram["preview"], "image/png"
        )
        project = _safe_project(project_id)
        diagrams = [dict(item) for item in project["diagrams"]]
        for item in diagrams:
            if item.get("id") == diagram["id"]:
                item["preview"] = f"storage://{storage_path}"
                diagram["preview"] = item["preview"]
        store.update_project(project_id, diagrams=diagrams)
    if diagram.get("preview"):
        diagram["preview_url"] = f"/api/projects/{project_id}/diagrams/{diagram['id']}/preview"
    return result


@app.post("/api/projects/{project_id}/diagrams/propose")
def propose_diagram(project_id: str, payload: DiagramProposalInput, request: Request = None) -> dict[str, Any]:
    _safe_project(project_id)
    title = payload.title.strip() or "技术路线图"
    try:
        return _metered_invoke(
            payload.llm_config, request, "diagram", project_id,
            lambda model: model.propose_diagram(project_id, title),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


def _generate_image_bytes(
    project_id: str, payload: GenerateImageInput, request: Request, *, purchase_project: bool = False,
):
    cfg = payload.llm_config
    use_custom_image = bool(
        cfg and cfg.provider == "openai_compatible" and (
            cfg.image_model.strip() or cfg.image_base_url.strip() or cfg.image_reuse_text
        )
    )

    if use_custom_image:
        effective_base = (
            cfg.base_url.strip()
            if cfg.image_reuse_text or not cfg.image_base_url.strip()
            else cfg.image_base_url.strip()
        )
        effective_key = (
            cfg.api_key.strip()
            if cfg.image_reuse_text or not cfg.image_api_key.strip()
            else cfg.image_api_key.strip()
        )
        effective_model = cfg.image_model.strip() or "dall-e-3"
        if not effective_base.startswith("https://") or not effective_key:
            raise HTTPException(status_code=422, detail="自定义生图需配置有效的 HTTPS API 地址和 API Key。")
        try:
            content = generate_custom_image(
                payload.prompt.strip(),
                effective_base,
                effective_model,
                effective_key,
            )
        except ModelUnavailable as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"自定义生图失败：{str(exc)}") from exc
    else:
        if not _platform_bundle_ready():
            raise HTTPException(
                status_code=503,
                detail="未配置自定义生图模型，且平台融合生图未开通。请在「模型配置」中配置生图 API（如硅基流动 FLUX / OpenAI DALL-E）。"
            )
        try:
            meter = WorkbenchMeter(store, _current_user_id(request), image_credentials()[1], project_id)
            meter.purchase_project_images = purchase_project and cloud_business.enabled()
            content = generate_image(payload.prompt.strip(), meter)
        except InsufficientCreditsError as exc:
            raise HTTPException(status_code=402, detail=str(exc)) from exc
        except PendingUsageError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ModelUnavailable as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    return content


def _image_mime(content):
    if content.startswith(bytes([255, 216, 255])):
        return "image/jpeg"
    return "image/webp" if content.startswith(b"RIFF") else "image/png"


class EngineProjectImage(BaseModel):
    project_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    request: GenerateImageInput


@app.post("/internal/direct/project-image")
def direct_project_image(payload: EngineProjectImage, request: Request):
    content = _generate_image_bytes(payload.project_id, payload.request, request, purchase_project=True)
    return {"mime": _image_mime(content), "content_base64": base64.b64encode(content).decode("ascii")}


@app.post("/api/projects/{project_id}/images/generate")
def generate_project_image(
    project_id: str, payload: GenerateImageInput, request: Request
) -> dict[str, Any]:
    project = _safe_project(project_id)
    content = _generate_image_bytes(project_id, payload, request)
    mime = _image_mime(content)
    ext = {"image/jpeg": ".jpg", "image/webp": ".webp", "image/png": ".png"}[mime]
    image_id = os.urandom(16).hex()
    image_dir = prepare_project_folder(store, project_id)
    image_path = image_dir / f"{image_id}{ext}"
    image_path.write_bytes(content)
    preview = str(image_path)
    if hasattr(store, "persist_generated_file"):
        try:
            preview = "storage://" + store.persist_generated_file(
                project_id, image_path.name, image_path, mime
            )
        finally:
            image_path.unlink(missing_ok=True)
    diagram = {
        "id": image_id, "title": payload.prompt.strip()[:80],
        "nodes": [], "preview": preview, "kind": "generated_image",
    }
    diagrams = [*project["diagrams"], diagram]
    store.update_project(project_id, diagrams=diagrams)
    diagram["preview_url"] = f"/api/projects/{project_id}/diagrams/{image_id}/preview"
    return {"diagram": diagram}


@app.post("/api/projects/{project_id}/search/papers")
def search_papers(project_id: str, payload: PaperSearchInput) -> dict[str, Any]:
    _safe_project(project_id)
    query = payload.query.strip()
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="请输入论文主题关键词")
    return tools.search_papers(query, payload.limit)

@app.post("/api/projects/{project_id}/search/knowledge")
def search_public_knowledge(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    _safe_project(project_id)
    query = str(payload.get("query", "")).strip()
    if not 2 <= len(query) <= 300:
        raise HTTPException(status_code=400, detail="请输入 2–300 字的检索问题")
    return tools.search_public_knowledge_user(
        project_id, query, external_query_consent=payload.get("external_query_consent") is True,
        include_examples=payload.get("include_examples") is True,
    )


@app.post("/api/projects/{project_id}/search/materials")
def search_private_materials(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    _safe_project(project_id)
    query = str(payload.get("query", "")).strip()
    if not 2 <= len(query) <= 300:
        raise HTTPException(status_code=400, detail="请输入 2–300 字的检索问题")
    return retriever.search(project_id, query)


@app.post("/api/projects/{project_id}/search/official")
def search_official(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    project = _safe_project(project_id)
    query = str(payload.get("query", "")).strip()
    if len(query) < 2:
        raise HTTPException(status_code=400, detail="请输入要查询的官方要求")
    return tools.search_official_notices(query, project["school"])


@app.post("/api/projects/{project_id}/official/preview")
def preview_official_source(project_id: str, payload: OfficialURLInput) -> dict[str, Any]:
    _safe_project(project_id)
    result = tools.fetch_official_notice(payload.url)
    if result.get("error"):
        raise HTTPException(status_code=422, detail=result["error"])
    return result


@app.post("/api/projects/{project_id}/official/import")
def import_official_source(project_id: str, payload: OfficialURLInput) -> dict[str, Any]:
    _safe_project(project_id)
    result = tools.fetch_official_notice(payload.url)
    if result.get("error"):
        raise HTTPException(status_code=422, detail=result["error"])
    project_folder = prepare_project_folder(store, project_id)
    document_id = os.urandom(16).hex()
    stored_path = project_folder / f"{document_id}.txt"
    content = (
        f"[官方通知：{result['title']}]\n"
        f"[来源链接] {result['url']}\n"
        f"[页面发布日期] {result.get('published_at') or '页面未提供'}\n"
        f"[抓取时间 UTC] {result['retrieved_at_utc']}\n\n"
        f"{result['content']}"
    )
    stored_path.write_text(content, encoding="utf-8")
    document = store.add_document(
        project_id,
        f"{result['title'][:120]}.txt",
        str(stored_path),
        "official",
        "text/plain",
        document_id=document_id,
    )
    store.update_document_extraction(
        document_id,
        content,
        "ready",
        "请核对官方页面内容后，确认加入当前项目 RAG。",
        0,
        confirmed=False,
    )
    return {
        "document": _public_document(store.get_document(document_id) or document),
        "note": "通知已读取但尚未索引；核对文字并确认后，Agent 才能引用。",
    }


def _same_paper(saved: dict, reference: dict) -> bool:
    if reference["doi"] or saved.get("doi"):
        return reference["doi"].casefold() == str(saved.get("doi", "")).casefold()
    if reference["url"] or saved.get("url"):
        # Several papers can share a proceedings or issue page.
        return (reference["url"].strip() == (saved.get("url") or "").strip()
                and reference["title"].strip() == (saved.get("title") or "").strip())
    return (reference["title"] == saved.get("title") and str(reference.get("year") or "") == str(saved.get("year") or "")
            and reference["authors"] == (saved.get("authors") or []) and reference["venue"] == (saved.get("venue") or ""))


@app.post("/api/projects/{project_id}/references/confirm")
def confirm_reference(project_id: str, payload: ReferenceConfirm) -> dict[str, Any]:
    project = _safe_project(project_id)
    ref = payload.model_dump()
    ref["authors"] = [str(a)[:160] for a in payload.authors[:12]]
    if ref["doi"]:
        doi = ref["doi"].removeprefix("https://doi.org/").removeprefix("http://doi.org/")
        ref["doi"] = doi
        request = urllib.request.Request(
            f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='')}",
            headers={"User-Agent": "AwesomeStudentAIProposalAgent/0.1"},
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                verified = json.loads(response.read().decode("utf-8")).get("message", {})
            verified_title = (verified.get("title") or [""])[0]
            normalize_title = lambda text: re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", text.casefold())
            if (
                verified_title
                and normalize_title(verified_title) != normalize_title(payload.title)
            ):
                raise HTTPException(status_code=422, detail=f"DOI 对应标题为“{verified_title}”，与输入标题不一致。")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=422, detail=f"无法核验该 DOI：{exc}") from exc
    official = ref["source_type"] in {"official", "policy", "school_notice"}
    if official:
        from proposal.tools import _official_url
        if not _official_url(ref.get("url", "")):
            raise HTTPException(status_code=422, detail="官方通知只接受 edu.cn 或 gov.cn 来源链接。")
    key = "official_sources" if official else "references"
    for attempt in range(3):
        state = project["state"]
        previous = state.get(key, [])
        refs = list(previous) if isinstance(previous, list) else [previous]
        for index, saved in enumerate(refs):
            if not isinstance(saved, dict):
                continue
            if official and saved.get("url") == ref["url"]:
                # An explicit selection must survive revocation of the notice
                # that originally supplied the same URL.
                if document_citation(saved, ref["url"]):
                    refs[index] = ref
                break
            if not official and _same_paper(saved, ref):
                break
        else:
            refs.append(ref)
        if refs != previous:
            try:
                updated = store.update_project(project_id, state={**state, key: refs},
                                               expected_revision=project["material_revision"])
            except MaterialConflict:
                if attempt == 2:
                    raise
                project = _safe_project(project_id)
                continue
            if not updated:
                raise HTTPException(404, "项目不存在")
            refs = updated["state"].get(key, [])
        return {"references": refs, "confirmed": True, "source_type": ref["source_type"]}


@app.put("/api/projects/{project_id}/facts/form")
def save_project_fact_form(project_id: str, form: ProjectFactForm) -> dict[str, Any]:
    return _save_project_facts(project_id, form.facts, form.project.model_dump(exclude_none=True), form.expected_revision,
                               base=form.base, supersedes_pending_save=form.supersedes_pending_save)


@app.put("/api/projects/{project_id}/facts")
def update_project_facts(project_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    return _save_project_facts(project_id, payload, {}, None)


def _check_fact_form_base(
    project: dict[str, Any], facts: dict[str, str], fields: dict[str, Any], base: FactFormBase,
) -> None:
    confirmed = project["state"].get("confirmed_facts", {})
    metadata_keys = set(fields)
    project_name = facts.get("project_name", "").strip()
    if project_name and project_name != str(confirmed.get("project_name", "")):
        metadata_keys.add("title")
    if not set(facts) <= base.facts.keys() or not metadata_keys <= base.project.keys():
        raise HTTPException(422, "缺少本次编辑的原始值，请重新打开表单。")

    def normalize(value: Any) -> str:
        return str(value if value is not None else "").replace("\r\n", "\n").replace("\r", "\n").strip()

    if (any(normalize(confirmed.get(key)) != base.facts[key] for key in facts)
            or any(normalize(project.get(key)) != base.project[key] for key in metadata_keys)):
        raise MaterialConflict("部分字段在其他页面有更新，请核对后保存。")


def _save_project_facts(
    project_id: str, payload: dict[str, Any], project_fields: dict[str, Any], expected_revision: int | None,
    *, base: FactFormBase | None = None, supersedes_pending_save: bool = False,
) -> dict[str, Any]:
    project = _safe_project(project_id)
    if expected_revision is not None and expected_revision != project["material_revision"]:
        raise MaterialConflict("项目已变化，请刷新后重试")
    if base is not None:
        _check_fact_form_base(project, payload, project_fields, base)
    if len(payload) > 100:
        raise HTTPException(status_code=413, detail="一次最多保存 100 个信息字段")
    year_value = str(payload.get("application_year", "")).strip()
    if "application_year" in payload and year_value and not re.fullmatch(r"(?:19|20|21)\d{2}", year_value):
        raise HTTPException(status_code=422, detail="申报年度须为四位年份，或留空。")
    education_level = str(payload.get("education_level", "")).strip()
    if "education_level" in payload and education_level not in {"", "本科", "硕士", "博士"}:
        raise HTTPException(status_code=422, detail="学历阶段须为本科、硕士、博士，或留空。")
    political_stage = str(payload.get("political_stage", "")).strip()
    if "political_stage" in payload and political_stage not in {"", "入党积极分子", "预备党员"}:
        raise HTTPException(status_code=422, detail="党组织考察阶段无效。")
    form_save = expected_revision is not None
    state = dict(project["state"])
    confirmed = dict(state.get("confirmed_facts", {}))
    sources = dict(state.get("fact_sources", {}))
    fields = {k: v for k, v in project_fields.items() if v != project.get(k)}
    changed = False
    for key, raw in payload.items():
        if not valid_fact_key(key):
            if form_save:
                raise HTTPException(422, "表单含无效字段，请核对后重新保存。")
            continue
        value = str(raw).strip()
        if form_save and value == str(confirmed.get(key, "")):
            continue
        if value:
            if form_save and len(value) > 2000:
                raise HTTPException(422, "单项事实最多可保存 2000 字，请缩短后再保存。")
            confirmed[key] = state[key] = value[:2000]
            sources[key] = "学生在网页中手动确认"
            if key == "project_name":
                fields["title"] = confirmed[key]
        elif (form_save and key in confirmed) or key in ("application_year", "education_level", "college", "political_stage"):
            confirmed.pop(key, None)
            state.pop(key, None)
            sources.pop(key, None)
        else:
            continue
        changed = True
    if changed:
        state["confirmed_facts"] = confirmed
        state["fact_sources"] = sources
        fields["state"] = state
    if supersedes_pending_save and not fields:
        # Advance the revision even when the chosen values are unchanged, so an earlier save cannot land later.
        fields["state"] = state
    saved = store.update_project(project_id, expected_revision=project["material_revision"], **fields) if fields else project
    if not saved:
        raise HTTPException(status_code=404, detail="项目不存在")
    return {
        "confirmed_facts": confirmed,
        "fact_sources": sources,
        "material_revision": saved["material_revision"],
        "project": {key: saved.get(key) for key in ("title", "level", "discipline", "school")},
    }


class FactUpdateConfirmation(BaseModel):
    token: str = Field(pattern="^[0-9a-f]{64}$")


@app.get("/api/projects/{project_id}/fact-update")
def preview_fact_update(project_id: str):
    plan, _ = fact_updates.build_plan(_safe_project(project_id))
    return {"plan": plan}


@app.post("/api/projects/{project_id}/fact-update")
def confirm_fact_update(project_id: str, payload: FactUpdateConfirmation):
    return fact_updates.apply_plan(store, _safe_project(project_id), payload.token)


@app.post("/api/projects/{project_id}/intake/propose")
def propose_student_intake(project_id: str, request: Request, payload: LLMRequest | None = None) -> dict[str, Any]:
    _safe_project(project_id)
    config = payload.llm_config if payload else None
    if CLOUD_MODE and config is None:
        config = LLMConfigInput(provider="preset")
    try:
        turns, revision = intake.read_sources(store, project_id)
        return _metered_invoke(config, request, "student_intake", project_id,
                               lambda model: intake.preview(model, turns, revision))
    except ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/intake/confirm")
def confirm_student_intake(project_id: str, payload: intake.IntakeConfirmation) -> dict[str, Any]:
    project = _safe_project(project_id)
    try:
        return intake.confirm(store, project, payload)
    except MaterialConflict:
        raise
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/facts/propose")
def propose_project_facts(project_id: str, payload: LLMRequest | None = None, request: Request = None) -> dict[str, Any]:
    _safe_project(project_id)
    try:
        return _metered_invoke(
            payload.llm_config if payload else None, request, "facts", project_id,
            lambda model: model.propose_facts(project_id),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ModelUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/facts/confirm")
def confirm_project_fact(project_id: str, payload: FactConfirm) -> dict[str, Any]:
    project = _safe_project(project_id)
    if not valid_fact_key(payload.key):
        raise HTTPException(status_code=400, detail="事实字段标识无效")
    if payload.value != payload.source_quote:
        raise HTTPException(
            status_code=422,
            detail="候选事实必须与原文保持一致；如需规范化，请在事实面板中手动修改。",
        )
    supported = any(
        payload.source_quote in message["content"]
        for message in store.messages(project_id, limit=40)
        if message["role"] == "user"
    )
    if not supported:
        supported = any(
            doc["confirmed"]
            and payload.source_quote in doc["extracted_text"]
            for doc in store.list_documents(project_id)
        )
    if not supported:
        raise HTTPException(status_code=422, detail="来源原文已找不到，请重新提取或手动填写事实")
    value_numbers = re.findall(r"\d+(?:\.\d+)?", payload.value)
    quote_numbers = re.findall(r"\d+(?:\.\d+)?", payload.source_quote)
    if any(number not in quote_numbers for number in value_numbers):
        raise HTTPException(status_code=422, detail="候选事实的数字与来源原文不一致，请手动核对")
    state = dict(project["state"])
    confirmed = dict(state.get("confirmed_facts", {}))
    sources = dict(state.get("fact_sources", {}))
    confirmed[payload.key] = payload.value.strip()
    sources[payload.key] = payload.source_quote
    state.update(
        {
            "confirmed_facts": confirmed,
            "fact_sources": sources,
            payload.key: payload.value.strip(),
        }
    )
    if not store.update_project(project_id, state=state, expected_revision=project["material_revision"]):
        raise HTTPException(404, "项目不存在")
    return {"confirmed": True, "key": payload.key, "value": payload.value.strip(), "source_quote": payload.source_quote}


@app.get("/api/projects/{project_id}/diagrams/{diagram_id}/preview")
def diagram_preview(project_id: str, diagram_id: str) -> Response:
    project = _safe_project(project_id)
    diagram = next((d for d in project["diagrams"] if d.get("id") == diagram_id), None)
    if not diagram or not diagram.get("preview"):
        raise HTTPException(status_code=404, detail="图表预览不存在")
    if diagram["preview"].startswith("storage://") and hasattr(store, "read_generated_file"):
        return Response(
            content=store.read_generated_file(diagram["preview"].removeprefix("storage://")),
            media_type="image/png",
        )
    path = Path(diagram["preview"]).resolve()
    try:
        path.relative_to((store.files_dir / project_id).resolve())
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="图表路径无效") from exc
    if not path.is_file():
        raise HTTPException(status_code=404, detail="图表文件不存在")
    return FileResponse(path, media_type="image/png")


@app.post("/api/projects/{project_id}/validate")
def validate_project(project_id: str) -> dict[str, Any]:
    _safe_project(project_id)
    return tools.validate_project(project_id)


@app.post("/api/projects/{project_id}/review")
def simulate_review(project_id: str) -> dict[str, Any]:
    _safe_project(project_id)
    return tools.simulate_review(project_id)


@app.get("/api/projects/{project_id}/model-interactions")
def list_model_interactions(project_id: str, limit: int = 50) -> dict[str, Any]:
    _safe_project(project_id)
    if not hasattr(store, "list_workbench_interactions"):
        return {"items": []}
    return {"items": store.list_workbench_interactions(project_id, limit=limit)}


register_export_api(app, lambda: store, _safe_project, lambda project_id: tools.validate_project(project_id))


# Compatibility endpoints for the repository's previous service tests/clients.
@app.get("/types")
def legacy_types() -> dict[str, Any]:
    if not dispatcher:
        raise HTTPException(status_code=503, detail="Dispatcher 不可用")
    return {"total": len(dispatcher.skills), "skills": dispatcher.skills}


@app.post("/route")
def legacy_route(payload: dict[str, Any]) -> dict[str, Any]:
    if not dispatcher:
        raise HTTPException(status_code=503, detail="Dispatcher 不可用")
    query = str(payload.get("query", ""))
    top_n = max(1, min(int(payload.get("top_n", 3)), 10))
    candidates = dispatcher.dispatch(query, top_n=top_n)
    for item in candidates:
        if isinstance(item.get("name"), str):
            item["name"] = item["name"].replace("-", "_")
    return {"query": query, "candidates": candidates}


@app.get("/fields")
def legacy_fields(skill_id: str) -> dict[str, Any]:
    if not dispatcher:
        raise HTTPException(status_code=503, detail="Dispatcher 不可用")
    normalized = skill_id.replace("_", "-")
    info = dispatcher.info(normalized) or dispatcher.info(skill_id)
    if not info:
        raise HTTPException(status_code=404, detail="未找到该赛道")
    path = ROOT / info["skill_md_path"]
    if not path.is_file():
        raise HTTPException(status_code=404, detail="赛道指南文件不存在")
    field_names: list[str] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.lstrip().startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if len(cells) >= 2 and cells[0] not in {"字段", "项目"} and not set(cells[0]) <= {"-", ":"}:
            field_names.append(cells[0])
    return {"skill_id": skill_id, "info_fields": field_names[:80], "skill_info": info}


@app.post("/generate")
def legacy_generate(payload: dict[str, Any]) -> dict[str, Any]:
    skill_name = str(payload.get("skill_id", "")).replace("_", "-")
    if skill_name not in {
        skill.get("name") for skill in (dispatcher.skills if dispatcher else [])
    }:
        raise HTTPException(status_code=404, detail="未找到该赛道")
    if not os.environ.get("LLM_API_KEY"):
        raise HTTPException(status_code=503, detail="LLM_API_KEY 未配置；请使用网页 Agent 的本地 Ollama 流程")
    raise HTTPException(status_code=410, detail="请改用 /api/projects 工作流，避免跳过事实确认和草稿检查")

@app.get("/api/projects/{project_id}/token-stats")
def get_project_token_stats(project_id: str) -> dict[str, Any]:
    project = _safe_project(project_id)
    stats = store.get_token_stats(project_id)
    return {"project_id": project_id, "title": project.get("title", ""), "stats": stats}


@app.get("/api/token-stats")
def get_global_token_stats() -> dict[str, Any]:
    return {"stats": store.get_token_stats()}


from proposal.material_api import register_material_api
def _validate_material_config(config):
    normalized = LLMConfigInput(**config)
    _agent_for_config(normalized)
    return normalized.model_dump()

from proposal.direct_document_engine import router as direct_document_router, stored_document_router
from proposal.direct_material_engine import material_engine_router
from proposal.direct_project_engine import router as direct_project_router

from proposal.direct_workbench_engine import router as direct_workbench_router, draft_engine_router

app.include_router(direct_workbench_router)
from proposal.direct_engine import register_ai_operations
from proposal.direct_billing_broker import register_billing_operations
from proposal.direct_model_broker import model_broker_router
from proposal.direct_operations_broker import operations_router
register_ai_operations(app)
from proposal.direct_audit_broker import register_account_audit
register_billing_operations(app)
register_account_audit(app)
app.include_router(model_broker_router(lambda: store))
app.include_router(operations_router(lambda: store, lambda: _platform_bundle_ready(require_ledger=False)))
app.include_router(draft_engine_router(lambda: store))
app.include_router(direct_document_router)
app.include_router(stored_document_router(lambda: store))
app.include_router(direct_project_router)
app.include_router(material_engine_router(lambda: store, _validate_material_config, lambda: retriever))
register_material_api(app, lambda: store, _validate_material_config, lambda: retriever)
register_chat_drafts(app, lambda: store)


def _material_worker_bridge(request: Request, job_id: str, lease: str):
    if not CLOUD_MODE:
        raise HTTPException(404, "Worker 内部接口不可用")
    if (
        os.environ.get("MATERIAL_PIPELINE_ENABLED", "").lower() != "true"
        or not material_worker_ready()
    ):
        raise HTTPException(503, "材料 Worker 尚未启用")
    scheme, _, secret = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or len(secret.strip()) < 32:
        raise HTTPException(401, "Worker 凭据无效")
    try:
        bridge = MaterialWorkerBridge(secret.strip(), job_id, lease)
        context = bridge.context()
    except MaterialWorkerBridgeError as exc:
        raise HTTPException(exc.status_code, str(exc)) from None
    observability.bind(owner_id=context.get("owner_id"), project_id=context.get("project_id"), job_id=job_id,
                       trace_id=observability.correlated("job", context.get("owner_id"), job_id))
    return bridge, context


@app.post("/api/material/internal/business-switch")
def business_switch(payload: MaterialSwitchInput, request: Request) -> bool:
    # The existing direct-provider database capability stays on its original inference relay.
    expected = os.environ.get("STARDUST_BUSINESS_SECRET", "")
    supplied = request.headers.get("x-stardust-business", "")
    if (not CLOUD_MODE or len(expected) < 32 or
            not secrets.compare_digest(expected.encode(), supplied.encode())):
        raise HTTPException(403, "服务身份无效")
    _, context = _material_worker_bridge(request, payload.id, payload.lease)
    if (context.get("owner_id") != payload.owner_id or context.get("kind") not in {"section", "outline", "plan"}
            or _worker_context_payload(context).get("platform") is not True
            or str(payload.api_key_id) != os.environ.get("WOPALLY_WORKBENCH_API_KEY_ID")):
        raise HTTPException(403, "模型用量与任务不匹配")
    try:
        return deepseek_fallback.switch_cloud_hold(
            payload.owner_id, payload.request_id, payload.api_key_id, job_kind="material",
            job_id=payload.id, lease=payload.lease,
        )
    except (OSError, KeyError, ValueError):
        raise HTTPException(503, "模型用量服务暂不可用") from None


def _worker_context_payload(context: dict[str, Any]) -> dict[str, Any]:
    payload = context.get("payload")
    if not isinstance(payload, dict) or payload.get("paid") is not True:
        raise HTTPException(403, "此任务未确认模型调用")
    return payload


def _worker_saved_model(context: dict[str, Any]) -> LLMConfigInput:
    payload = _worker_context_payload(context)
    if payload.get("config") == {"provider": "saved_byok"}:
        from proposal.direct_model_broker import worker_model_config
        config = worker_model_config(store, context)
    else:
        config = decrypt_config(context["owner_id"], payload["config_ciphertext"])
    return LLMConfigInput(**config)


def _worker_storage_url(url: str, *, path: str, upload: bool = False) -> str:
    try:
        target = urllib.parse.urlsplit(url)
        origin = urllib.parse.urlsplit(SUPABASE_URL)
        decoded_path = urllib.parse.unquote(target.path)
        expected_route = "/storage/v1/object/"
        if (
            target.scheme != "https"
            or (target.scheme, target.netloc) != (origin.scheme, origin.netloc)
            or target.username
            or target.password
            or target.fragment
            or not target.path.startswith(expected_route)
            or path not in decoded_path
            or (upload and "/upload/sign/" not in decoded_path)
        ):
            raise ValueError
        return url
    except Exception:
        raise HTTPException(503, "材料存储签名地址无效") from None


def _upload_worker_image(url: str, image: bytes) -> None:
    request = urllib.request.Request(
        url,
        data=image,
        headers={"Content-Type": "image/png"},
        method="PUT",
    )
    try:
        from proposal.supabase_http import supabase_urlopen
        with supabase_urlopen(request, timeout=15):
            pass
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError):
        raise HTTPException(502, "图片已生成但暂时无法写入项目存储，请重试导出") from None


def _worker_openai_endpoint(base_url: str) -> str:
    endpoint = base_url.rstrip("/")
    return endpoint if endpoint.endswith("/chat/completions") else endpoint + "/chat/completions"


@app.post("/api/material/internal/model")
def material_worker_model_proxy(payload: MaterialWorkerProxyInput, request: Request):
    """Relay one active, user-confirmed model call without exporting Vercel secrets."""
    # The existing worker waits at most 55 seconds for this relay.
    deadline = time.monotonic() + 50
    bridge, context = _material_worker_bridge(request, payload.job_id, payload.lease)
    if context.get("kind") not in {"section", "outline", "plan"}:
        raise HTTPException(403, "任务类型不能调用文本模型")
    body = dict(payload.request_body)
    if body.get("stream") is True or not isinstance(body.get("messages"), list):
        raise HTTPException(422, "模型请求格式不支持")
    try:
        body_bytes = json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (TypeError, ValueError):
        raise HTTPException(422, "模型请求格式不支持") from None
    if len(body_bytes) > 4_000_000:
        raise HTTPException(413, "本轮模型上下文过大，请减少材料后重试")

    job_payload = _worker_context_payload(context)
    platform = job_payload.get("platform") is True
    limited = material_acceptance.enabled(context.get("project_id"))
    if limited and job_payload.get("platform") is not False:
        raise HTTPException(422, "验收项目的文本推理需要个人 BYOK。")
    acceptance_data = None
    meter = None
    request_id = ""
    bailian_client = None
    if platform:
        if not platform_material_jobs_ready():
            raise HTTPException(503, "平台材料模型任务暂不可用，正在核对账务。")
        if not _platform_bundle_ready(require_ledger=False):
            raise HTTPException(503, "平台模型通道尚未就绪")
        model = text_model()
        text_options = bailian.platform_text_options()
        bailian_client = text_options["bailian_client"]
        base_url = text_options["base_url"].rstrip("/")
        api_key = text_options["api_key"]
        api_key_id = bailian.platform_text_key_id()
        body["model"] = model
        body["thinking"] = {"type": "disabled"}
        try:
            max_tokens = int(body.get("max_tokens") or 2048)
        except (TypeError, ValueError):
            raise HTTPException(422, "模型请求参数无效") from None
        if max_tokens < 1:
            raise HTTPException(422, "模型请求参数无效")
        body["max_tokens"] = min(max_tokens, 2048)
        meter = WorkbenchMeter(
            MaterialWorkerMeterStore(bridge), context["owner_id"], api_key_id, context["project_id"]
        )
        opener = safe_urlopen if bailian_client else wopally_urlopen
    else:
        ciphertext = job_payload.get("config_ciphertext")
        if not ciphertext:
            raise HTTPException(503, "用户模型配置不可用")
        try:
            config = _worker_saved_model(context)
            if config.provider != "openai_compatible":
                raise ValueError
            candidate = _agent_for_config(config, project_id=context["project_id"])
        except Exception:
            raise HTTPException(503, "用户模型配置无法在云端安全读取，请重新保存配置") from None
        model = candidate.model
        base_url = candidate.base_url.rstrip("/")
        api_key = candidate.api_key
        body["model"] = model
        opener = safe_urlopen
        if limited:
            acceptance_data = material_acceptance.encode(base_url, body, output_limit=2048)
        try:
            bridge.authorize_byok(secrets.token_hex(16), "text")
        except MaterialWorkerBridgeError as exc:
            raise HTTPException(
                409 if exc.status_code == 403 else 503,
                "BYOK 本轮调用未获授权或已达到任务调用上限",
            ) from None

    if not isinstance(body.get("messages"), list) or len(body["messages"]) > 200:
        raise HTTPException(422, "模型消息数量超出限制")
    upstream = urllib.request.Request(
        _worker_openai_endpoint(base_url),
        data=acceptance_data or json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
            **({"User-Agent": "StardustWorkbench/settlement-pending"} if meter else {}),
        },
        method="POST",
    )
    if bailian_client:
        upstream = bailian_client.chat_request(body)
    if meter:
        try:
            request_id = meter.reserve(model)
            if bailian_client and not meter.store.switch_workbench_to_direct(meter.user_id, request_id, api_key_id):
                raise HTTPException(409, "用量预留未确认，本次模型请求未发送。")
            upstream.add_header("User-Agent", f"StardustWorkbench/{request_id}")
        except MaterialWorkerBridgeError as exc:
            if exc.status_code == 402:
                raise HTTPException(402, "积分不足，本次模型请求未发送。") from None
            raise HTTPException(409, "无法预留本次工作台模型额度，请核对后重试") from None
        except Exception:
            raise HTTPException(409, "无法预留本次工作台模型额度，请检查余额或稍后重试") from None
    observability.emit("model.worker_relay", stage="invoke", status="started", usage_request_id=request_id)
    direct = False
    direct_key = deepseek_fallback.configured_key(model, platform and not bailian_client)

    def read_response(response, read_deadline):
        with response, _watch_stream_deadline(response, read_deadline):
            raw = response.read(4_000_001)
            if len(raw) <= 4_000_000 and (not raw or getattr(response, "length", 0)):
                raise EOFError("incomplete completion")
            return raw, getattr(response, "status", 200)

    try:
        try:
            primary_timeout = min(deepseek_fallback.PRIMARY_TIMEOUT if direct_key else 45,
                                  max(1, deadline - time.monotonic()))
            primary_deadline = min(deadline, time.monotonic() + primary_timeout)
            raw, status = read_response(opener(upstream, timeout=primary_timeout), primary_deadline)
        except deepseek_fallback.TRANSPORT_ERRORS as primary_error:
            if direct_key and deepseek_fallback.can_replace_primary(primary_error):
                if isinstance(primary_error, urllib.error.HTTPError):
                    primary_error.close()
                direct = True
                raw, status = read_response(deepseek_fallback.open_official(body, direct_key, meter, request_id, deadline), deadline)
            else:
                standby_id = review_standby.configured_key_id()
                standby_key = os.environ.get("WOPALLY_REVIEW_STANDBY_KEY")
                if not (meter and not bailian_client and isinstance(primary_error, urllib.error.HTTPError) and primary_error.code == 503
                        and standby_id and standby_key and review_standby.is_section_review(context, body)
                        and review_standby.confirmed_routing_rejection(request_id, api_key_id, model)):
                    raise
                primary_error.close()
                try:
                    refund = meter.refund(request_id)
                    if not isinstance(refund, dict) or refund.get("status") != "refunded":
                        raise RuntimeError("unconfirmed refund")
                except Exception:
                    raise HTTPException(502, "本次积分退回状态待核对，请稍后查看积分记录。") from None
                meter.fail_interaction(request_id, model, "GATEWAY_FALLBACK")
                if deadline - time.monotonic() < 8:
                    raise HTTPException(503, "本次评审未完成，已退回预留积分。")
                meter = WorkbenchMeter(MaterialWorkerMeterStore(bridge), context["owner_id"], standby_id, context["project_id"])
                try:
                    request_id = meter.reserve(model)
                except Exception:
                    raise HTTPException(409, "评审积分预留状态待核对，请稍后查看积分记录。") from None
                timeout = min(45, deadline - time.monotonic())
                if timeout < 1:
                    meter.refund(request_id)
                    raise HTTPException(503, "本次评审超时，已退回预留积分。")
                upstream.add_header("Authorization", f"Bearer {standby_key}")
                upstream.add_header("User-Agent", f"StardustWorkbench/{request_id}")
                raw, status = read_response(opener(upstream, timeout=timeout), deadline)
        if len(raw) > 4_000_000:
            # A successful provider response may have been billable. Keep the
            # reservation for reconciliation instead of blindly refunding it.
            observability.emit("model.worker_relay", stage="invoke", status="pending", level="warning",
                               usage_request_id=request_id, code="MODEL_RESULT_UNCONFIRMED")
            if meter and request_id:
                meter.fail_interaction(request_id, model, "UPSTREAM_UNCONFIRMED", status="unknown")
            raise HTTPException(502, "模型响应过大，费用状态需核对")
    except deepseek_fallback.DirectRouteUnavailable as exc:
        raise HTTPException(503, str(exc)) from None
    except urllib.error.HTTPError as exc:
        observability.emit("model.worker_relay", stage="invoke", status="failed", level="error",
                           usage_request_id=request_id, http_status=exc.code, code="UPSTREAM_FAILED")
        rejected = exc.code in DEFINITE_HTTP_REJECTIONS or (direct and exc.code == 402)
        if meter and request_id and rejected:
            try:
                meter.refund(request_id)
            except Exception:
                pass
        if meter and request_id:
            meter.fail_interaction(request_id, model, "UPSTREAM_REJECTED" if rejected
                                   else "UPSTREAM_UNCONFIRMED",
                                   status="failed" if rejected else "unknown")
        raise HTTPException(502, "模型服务暂时拒绝了本次请求") from None
    except (*deepseek_fallback.TRANSPORT_ERRORS, ValueError):
        observability.emit("model.worker_relay", stage="invoke", status="pending", level="warning",
                           usage_request_id=request_id, code="MODEL_RESULT_UNCONFIRMED")
        if meter and request_id:
            meter.fail_interaction(request_id, model, "UPSTREAM_UNCONFIRMED", status="unknown")
        # A timeout can happen after the provider accepted the request; keep the
        # hold so the existing reconciliation path can verify its real charge.
        raise HTTPException(502, "模型请求结果暂未确认，费用正在核对") from None

    decoded = None
    try:
        decoded = json.loads(raw)
        if not isinstance(decoded, dict):
            raise ValueError
        choices = decoded.get("choices") or []
        if not isinstance(choices, list):
            raise ValueError
        if choices and not isinstance(choices[0], dict):
            raise ValueError
        message = (choices[0].get("message") or {}) if choices else {}
        if not isinstance(message, dict):
            raise ValueError
        if not choices or not (
            (isinstance(message.get("content"), str) and message["content"].strip())
            or message.get("tool_calls")
        ):
            raise ValueError
    except (TypeError, ValueError, IndexError, json.JSONDecodeError):
        observability.emit("model.worker_relay", stage="upstream_validated", status="failed", level="error",
                           usage_request_id=request_id, code="MODEL_EMPTY_RESULT")
        if meter and request_id:
            meter.record_unusable_response(request_id, model, decoded if direct and isinstance(decoded, dict) else None)
        raise HTTPException(502, "模型未返回可用正文，请稍后重试") from None

    if bailian_client:
        try:
            charge = bailian.text_charge(decoded)
        except (KeyError, TypeError, ValueError):
            observability.emit("billing.reconciliation_pending", stage="direct_receipt", status="pending",
                               level="warning", usage_request_id=request_id, code="DIRECT_USAGE_UNCONFIRMED")
        else:
            meter.settle_verified_receipt(request_id, *charge)
    elif direct:
        meter.settle_direct(request_id, decoded)
    observability.record_model_usage(decoded, request_id)
    observability.emit("model.worker_relay", stage="upstream_validated", usage_request_id=request_id)
    if meter and request_id:
        content = message.get("content")
        meter.complete_interaction(request_id, model, content if isinstance(content, str) else "")
    headers = {"Cache-Control": "private, no-store"}
    if meter and request_id and not direct and not bailian_client:
        # The Worker immediately calls the separate settlement endpoint after
        # receiving the deliverable response; this keeps each Vercel request
        # comfortably inside the Hobby plan's execution window.
        headers["X-Material-Usage-Request-ID"] = request_id
        headers["X-Material-Usage-Model"] = model
    return Response(raw, status_code=status, media_type="application/json", headers=headers)


@app.post("/api/material/internal/settle")
def material_worker_settle_proxy(payload: MaterialWorkerSettleInput, request: Request):
    bridge, context = _material_worker_bridge(request, payload.job_id, payload.lease)
    job_payload = _worker_context_payload(context)
    if job_payload.get("platform") is not True:
        raise HTTPException(403, "此任务不使用平台额度")
    if (payload.model in {"deepseek-v4-flash", "deepseek-v4.1-flash"} and context.get("kind") not in {"section", "outline", "plan"}
        or payload.model == "gpt-image-2" and context.get("kind") != "figure"):
        raise HTTPException(403, "模型与任务类型不匹配")
    try:
        meter = WorkbenchMeter(
            MaterialWorkerMeterStore(bridge),
            context["owner_id"],
            image_credentials()[1] if payload.model == "gpt-image-2" else int(os.environ["WOPALLY_WORKBENCH_API_KEY_ID"]),
            context["project_id"],
        )
        if payload.model == "gpt-image-2":
            legacy_id = int(os.environ["WOPALLY_WORKBENCH_API_KEY_ID"])
            result = meter.settle(payload.request_id, payload.model, alternate_key_id=legacy_id)
        elif context.get("kind") == "section" and (standby_id := review_standby.configured_key_id()):
            result = meter.settle(payload.request_id, payload.model, alternate_key_id=standby_id)
        else:
            result = meter.settle(payload.request_id, payload.model)
    except Exception:
        # Keep the existing reserved amount; provider usage can be reconciled
        # later without issuing a second inference request.
        return {"settled": False, "status": "needs_review"}
    return {
        "settled": bool(result and result.get("status") == "settled"),
        "status": (result or {}).get("status", "pending"),
    }


@app.post("/api/material/internal/image")
def material_worker_image_proxy(payload: MaterialWorkerImageInput, request: Request):
    bridge, context = _material_worker_bridge(request, payload.job_id, payload.lease)
    job_payload = _worker_context_payload(context)
    spec_data = job_payload.get("spec") or {}
    if (
        context.get("kind") != "figure"
        or not isinstance(spec_data, dict)
        or spec_data.get("renderer") != "gpt"
    ):
        raise HTTPException(403, "此任务未确认 GPT 图片生成")
    try:
        spec = FigureSpec.model_validate(spec_data)
    except Exception:
        raise HTTPException(422, "图片配置无效") from None
    expected_path = (
        f"{context['owner_id']}/{context['project_id']}/_material/{context['id']}-image.png"
    )
    image_path = job_payload.get("image_path")
    if image_path != expected_path:
        raise HTTPException(403, "图片资产路径与任务不匹配")
    upload_url = _worker_storage_url(
        str(job_payload.get("image_upload_url") or ""), path=expected_path, upload=True
    )
    download_url = _worker_storage_url(
        str(job_payload.get("image_download_url") or ""), path=expected_path
    )

    request_id = ""
    if job_payload.get("platform") is True:
        if not platform_material_jobs_ready():
            raise HTTPException(503, "平台材料模型任务暂不可用，正在核对账务。")
        if not _platform_bundle_ready(require_ledger=False):
            raise HTTPException(503, "平台图片通道尚未就绪")
        try:
            meter = WorkbenchMeter(
                MaterialWorkerMeterStore(bridge), context["owner_id"], image_credentials()[1], context["project_id"]
            )
            image, request_id = generate_image_deferred(
                payload.prompt, meter, request_timeout=35
            )
        except ModelUnavailable as exc:
            raise HTTPException(502, str(exc)) from None
    else:
        ciphertext = job_payload.get("config_ciphertext")
        if not ciphertext:
            raise HTTPException(503, "用户图片模型配置不可用")
        try:
            config = _worker_saved_model(context)
            if config.provider != "openai_compatible":
                raise ValueError
            try:
                bridge.authorize_byok(secrets.token_hex(16), "image")
            except MaterialWorkerBridgeError as exc:
                raise HTTPException(
                    409 if exc.status_code == 403 else 503,
                    "BYOK 图片调用未获授权或已达到任务调用上限",
                ) from None
            reuse = config.image_reuse_text
            image = generate_custom_image(
                payload.prompt,
                config.base_url if reuse else (config.image_base_url or config.base_url),
                config.image_model or "gpt-image-2",
                config.api_key if reuse else (config.image_api_key or config.api_key),
                opener=safe_urlopen,
                timeout=40,
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(502, "用户图片模型调用失败，请检查配置后重试") from None

    _upload_worker_image(upload_url, image)
    observability.emit("model.image", stage="artifact_stored", usage_request_id=request_id)
    return {
        "download_url": download_url,
        "request_id": request_id,
    }


# Last registration makes tracing wrap authentication failures as well as successful responses.
app.add_middleware(observability.ObservabilityMiddleware)
