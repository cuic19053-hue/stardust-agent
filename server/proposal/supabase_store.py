from __future__ import annotations

import json
from copy import deepcopy
import hashlib
import hmac
import os
import re
import shutil
import urllib.error
import urllib.parse
import urllib.request
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .storage import DOCUMENT_HEADER_COLUMNS, CreditRateLimitError, InsufficientCreditsError, PendingUsageError, new_id
from . import cloud_business
from .billing_policy import normalize_trial_wallet
from .deepseek_fallback import switch_cloud_hold
from .supabase_http import supabase_urlopen


request_identity: ContextVar[dict[str, str] | None] = ContextVar(
    "stardust_supabase_request_identity", default=None
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _cloud_version_id(key: str) -> bool:
    return re.fullmatch(r"[0-9]{1,19}", key) is not None and int(key) <= 2**63 - 1


def _version_second(created_at: str) -> str:
    instant = datetime.fromisoformat(created_at)
    if instant.tzinfo is not None:
        instant = instant.astimezone(timezone.utc)
    return instant.replace(tzinfo=None).isoformat(timespec="seconds")


class DocumentRegistrationRejected(RuntimeError):
    """The metadata insert was rejected and its uploaded object is eligible for cleanup."""


class SupabaseStore:
    """Supabase REST + private Storage adapter, scoped to the request JWT."""

    bucket = "stardust-project-files"

    def __init__(
        self,
        project_url: str,
        publishable_key: str,
        data_dir: str | Path | None = None,
        service_role_key: str | None = None,
    ):
        self.project_url = project_url.rstrip("/")
        self.publishable_key = publishable_key
        self.service_role_key = (
            service_role_key
            if service_role_key is not None
            else os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
        ).strip()
        self.backend_secret = os.environ.get("WORKBENCH_BACKEND_SECRET", "").strip()
        configured = data_dir or os.environ.get("PROPOSAL_AGENT_TEMP_DIR", "/tmp/stardust-agent")
        self.data_dir = Path(configured).expanduser().resolve()
        self.files_dir = self.data_dir / "projects"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        from .storage import Store
        self._job_store = Store(self.data_dir / "jobs_store.db", require_local_project=False)

    @staticmethod
    def _json(value: Any, fallback: Any) -> Any:
        if isinstance(value, str):
            try:
                return json.loads(value)
            except json.JSONDecodeError:
                return fallback
        return value if value is not None else fallback

    def _identity(self) -> dict[str, str]:
        identity = request_identity.get()
        if not identity or not identity.get("access_token") or not identity.get("user_id"):
            raise PermissionError("需要先登录，才能访问项目数据。")
        return identity

    def get_model_config(self):
        owner = self._identity()["user_id"]
        rows = self._rest("user_model_configs", params={
            "owner_id": f"eq.{owner}", "select": "ciphertext,updated_at",
        })
        if not rows:
            return None
        from .model_config_security import decrypt_config
        return decrypt_config(owner, rows[0]["ciphertext"])

    def save_model_config(self, config):
        owner = self._identity()["user_id"]
        from .model_config_security import encrypt_config
        payload = {
            "owner_id": owner, "ciphertext": encrypt_config(owner, config),
            "updated_at": utc_now(),
        }
        # 单条 upsert 原子替换，不先删后插，避免失败时丢失旧凭据。
        url = f"{self.project_url}/rest/v1/user_model_configs?on_conflict=owner_id"
        request = urllib.request.Request(
            url, data=json.dumps(payload).encode(), method="POST",
            headers=self._headers({
                "Content-Type": "application/json",
                "Prefer": "resolution=merge-duplicates,return=minimal",
            }),
        )
        try:
            with supabase_urlopen(request, timeout=20):
                pass
        except (urllib.error.URLError, OSError):
            raise RuntimeError("云端模型配置保存失败，请稍后重试。") from None

    def delete_model_config(self):
        self._rest("user_model_configs", "DELETE", {"owner_id": f"eq.{self._identity()['user_id']}"})

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        identity = self._identity()
        headers = {
            "apikey": self.publishable_key,
            "Authorization": f"Bearer {identity['access_token']}",
        }
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _query(params: list[tuple[str, str]] | dict[str, str] | None) -> str:
        if not params:
            return ""
        return urllib.parse.urlencode(params, doseq=True, safe="(),!*:")

    def _rest(
        self,
        table: str,
        method: str = "GET",
        params: list[tuple[str, str]] | dict[str, str] | None = None,
        payload: Any = None,
    ) -> Any:
        from .direct_engine import engine_only
        if engine_only() and method != "GET" and (method != "POST" or table not in {
                "rpc/rag_project_search", "rpc/rag_search_public_knowledge",
                "rpc/workbench_membership_project_admission"}):
            raise PermissionError("引擎仅可查询资料，业务写入需通过 Spring。")
        url = f"{self.project_url}/rest/v1/{table}"
        query = self._query(params)
        if query:
            url += f"?{query}"
        body = None if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers = self._headers({"Content-Type": "application/json"})
        if method in {"POST", "PATCH"}:
            headers["Prefer"] = "return=representation"
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with supabase_urlopen(request, timeout=20) as response:
                data = response.read()
            return json.loads(data.decode("utf-8")) if data else []
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"云端数据请求失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("无法连接 Supabase 云端数据库。") from exc

    @staticmethod
    def _sealed_billing_rpc(function: str) -> bool:
        from .direct_engine import engine_only
        if not engine_only():
            return False
        from .direct_billing_broker import allows_ledger_rpc
        if not allows_ledger_rpc(function):
            raise PermissionError("引擎的账务命令需通过 Spring。")
        return True

    def _service_rpc(self, function: str, payload: dict[str, Any]) -> Any:
        sealed = self._sealed_billing_rpc(function)
        payment = function == "workbench_grant_payment_credits"
        card = sealed and not payment
        if card:
            owner = self._identity()["user_id"]
            if payload.get("p_user_id", owner) != owner:
                raise PermissionError("用户身份不匹配。")
        if function == "workbench_record_model_interaction":
            if not self.backend_secret:
                raise RuntimeError("云端对话留存未配置服务端密钥。")
            headers = self._headers({
                "Content-Type": "application/json",
                "Content-Profile": "public",
                "Accept-Profile": "public",
            })
            payload = {**payload, "p_server_secret": self.backend_secret}
            function = "workbench_backend_record_model_interaction"
        elif self.service_role_key and not (card and self.backend_secret):
            headers = {
                "apikey": self.service_role_key,
                "Authorization": f"Bearer {self.service_role_key}",
                "Content-Type": "application/json",
                "Content-Profile": "public",
                "Accept-Profile": "public",
            }
        elif self.backend_secret and function in {
            "workbench_lookup_paired_voucher", "workbench_begin_card_redemption",
            "workbench_complete_paired_voucher", "workbench_set_card_redemption_status",
            "workbench_complete_card_redemption",
            "workbench_reserve_usage", "workbench_settle_usage", "workbench_refund_usage",
            "workbench_get_intent",
            "workbench_consume_free_chat", "workbench_refund_free_chat",
        }:
            headers = self._headers({
                "Content-Type": "application/json",
                "Content-Profile": "public",
                "Accept-Profile": "public",
            })
            payload = {**payload, "p_server_secret": self.backend_secret}
            function = function.replace("workbench_", "workbench_backend_", 1)
        else:
            raise RuntimeError("云端积分账本未配置服务端密钥。")
        url = f"{self.project_url}/rest/v1/rpc/{urllib.parse.quote(function, safe='')}"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            timeout = (
                2 if function.endswith("settle_usage")
                and os.environ.get("BILLING_BACKGROUND_RECONCILIATION", "").lower() == "true"
                else 20
            )
            with supabase_urlopen(request, timeout=timeout) as response:
                data = response.read()
            return json.loads(data.decode("utf-8")) if data else None
        except urllib.error.HTTPError as exc:
            try:
                error_data = json.loads(exc.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                error_data = {}
            error_code = error_data.get("code") if isinstance(error_data, dict) else None
            if function.endswith("_lookup_paired_voucher"):
                if error_code == "P0002":
                    raise ValueError("未找到这张卡密。请核对店铺发放的完整卡密。") from exc
                if error_code == "55000" and error_data.get("message") == "voucher not ready":
                    raise ValueError("这张卡密暂不能兑换。请保留订单并联系店铺。") from exc
            if error_code == "54000":
                raise CreditRateLimitError("卡密兑换过于频繁，请一小时后再试。") from exc
            if error_code == "23514":
                raise InsufficientCreditsError("积分不足。请兑换卡密或切换自带 API Key。") from exc
            if (error_code == "55000"
                    and "reserve_usage" in function
                    and error_data.get("message") == "prior model charge pending review"):
                raise PendingUsageError("有一笔模型用量正在核对，请稍后重试。") from exc
            if error_code == "42501":
                raise PermissionError("登录身份或服务端授权无效。") from exc
            raise RuntimeError(f"云端积分账本请求失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("无法连接 Supabase 积分账本。") from exc

    @staticmethod
    def _rpc_result(result: Any) -> dict[str, Any]:
        if isinstance(result, list) and result:
            result = result[0]
        if not isinstance(result, dict):
            raise RuntimeError("云端积分账本返回格式无法识别。")
        return result

    def grant_workbench_payment_credits(
        self, user_id: str, event_id: str, amount_micro_cny: int
    ) -> dict[str, Any]:
        return self._rpc_result(
            self._service_rpc(
                "workbench_grant_payment_credits",
                {
                    "p_user_id": user_id,
                    "p_event_id": event_id,
                    "p_amount_micro_cny": int(amount_micro_cny),
                },
            )
        )

    def _storage(
        self,
        method: str,
        path: str,
        content: bytes | None = None,
        content_type: str = "application/octet-stream",
        upsert: bool = False,
    ) -> bytes:
        url = f"{self.project_url}/storage/v1/object/{self.bucket}/{urllib.parse.quote(path, safe='/')}"
        headers = self._headers({"Content-Type": content_type})
        if method == "POST":
            headers["x-upsert"] = "true" if upsert else "false"
        request = urllib.request.Request(url, data=content, headers=headers, method=method)
        try:
            with supabase_urlopen(request, timeout=45) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"云端材料存储请求失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("无法连接 Supabase 材料存储。") from exc

    def _delete_storage(self, paths: list[str]) -> None:
        if not paths:
            return
        url = f"{self.project_url}/storage/v1/object/{self.bucket}"
        request = urllib.request.Request(
            url,
            data=json.dumps({"prefixes": paths}).encode("utf-8"),
            headers=self._headers({"Content-Type": "application/json"}),
            method="DELETE",
        )
        try:
            with supabase_urlopen(request, timeout=45):
                pass
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"删除云端材料失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError("无法连接 Supabase 材料存储。") from exc

    def _project_row(self, row: dict[str, Any]) -> dict[str, Any]:
        result = dict(row)
        result["state"] = self._json(result.pop("state_json", None), {})
        result["outline"] = self._json(result.pop("outline_json", None), [])
        result["sections"] = self._json(result.pop("sections_json", None), {})
        result["diagrams"] = self._json(result.pop("diagrams_json", None), [])
        from .materials import attach_material
        return attach_material(result)

    def _document_row(self, row: dict[str, Any], download: bool = False) -> dict[str, Any]:
        result = dict(row)
        if result.get("kind") != "template" and result.get("confirmation_origin") != "user":
            result["confirmed"] = False
        path = self.files_dir / str(result["project_id"]) / Path(result["storage_path"]).name
        path.parent.mkdir(parents=True, exist_ok=True)
        result["stored_path"] = str(path)
        if download and not path.is_file():
            data = self._storage("GET", result["storage_path"])
            path.write_bytes(data)
        return result

    def create_project(
        self,
        title: str = "我的大创项目",
        level: str = "",
        discipline: str = "",
        school: str = "",
    ) -> dict[str, Any]:
        identity = self._identity()
        if cloud_business.enabled():
            row = self._cloud_projects("create", {
                "title": str(title), "level": str(level), "discipline": str(discipline), "school": str(school),
            })["project"]
            project_id = row["id"]
        else:
            project_id = new_id()
            row = self._rest("projects", "POST", payload={
                "id": project_id,
                "owner_id": identity["user_id"],
                "title": str(title).strip()[:160] or "我的大创项目",
                "level": str(level).strip()[:40],
                "discipline": str(discipline).strip()[:100],
                "school": str(school).strip()[:120],
            })[0]
        (self.files_dir / project_id).mkdir(parents=True, exist_ok=True)
        return self._project_row(row)

    def _cloud_projects(self, action: str, body: dict[str, Any]) -> dict:
        return cloud_business.call(f"/v1/projects/{action}", body, token=self._identity()["access_token"])

    def _cloud_revision_patch(self, action: str, body: dict[str, Any]) -> dict | None:
        try:
            return self._cloud_projects(action, body)["project"]
        except cloud_business.CloudBusinessError as exc:
            if exc.status == 409:
                return {"conflict": True}
            raise

    def list_projects(self) -> list[dict[str, Any]]:
        if cloud_business.enabled():
            rows = self._cloud_projects("list", {})["projects"]
        else:
            rows = self._rest("projects", params=[("select", "*"), ("order", "updated_at.desc")])
        return [self._project_row(row) for row in rows]

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        if cloud_business.enabled():
            row = self._cloud_projects("get", {"project_id": project_id})["project"]
        else:
            rows = self._rest(
                "projects",
                params=[("select", "*"), ("id", f"eq.{project_id}"), ("limit", "1")],
            )
            row = rows[0] if rows else None
        return self._project_row(row) if row else None

    def update_project(self, project_id: str, **fields: Any) -> dict[str, Any] | None:
        from .direct_engine import engine_only
        from .materials import MaterialConflict, enabled, prepare_update
        expected = fields.pop("expected_revision", None)
        if engine_only():
            if type(expected) is not int or expected < 0:
                raise MaterialConflict("引擎更新项目必须携带读取时的版本。")
            if not cloud_business.enabled():
                raise cloud_business.CloudBusinessError(503)
        allowed = {
            "title", "level", "discipline", "school", "state", "outline",
            "sections", "diagrams", "template_document_id",
        }
        fields = {key: value for key, value in fields.items() if key in allowed}
        if os.environ.get("MATERIAL_PIPELINE_ENABLED", "").lower() == "true" or expected is not None:
            previous = self.get_project(project_id)
            if not previous:
                return None
            if enabled(previous) or enabled({**previous, **fields}) or expected is not None:
                revision = previous.get("material_revision", 0)
                if expected is not None and expected != revision:
                    raise MaterialConflict("项目已变化，请刷新后重试")
                prepared = prepare_update(previous, fields)
                if cloud_business.enabled():
                    result = self._cloud_revision_patch("update", {
                        "project_id": project_id, "expected_revision": revision, "fields": prepared,
                    })
                else:
                    result = self._rest("rpc/material_patch", "POST", payload={
                        "p_project_id": project_id, "p_revision": revision, "p_fields": prepared,
                    })
                if result and result.get("conflict"):
                    raise MaterialConflict("项目已变化，请刷新后重试")
                return self._project_row(result) if result else None
        if not fields:
            return self.get_project(project_id)
        if cloud_business.enabled():
            result = self._cloud_projects("update", {"project_id": project_id, "fields": fields})["project"]
            return self._project_row(result) if result else None
        payload: dict[str, Any] = {"updated_at": utc_now()}
        for key, value in fields.items():
            column = {
                "state": "state_json",
                "outline": "outline_json",
                "sections": "sections_json",
                "diagrams": "diagrams_json",
            }.get(key, key)
            payload[column] = value
        rows = self._rest(
            "projects",
            "PATCH",
            params=[("id", f"eq.{project_id}"), ("select", "*")],
            payload=payload,
        )
        return self._project_row(rows[0]) if rows else None

    def apply_amendment(self, project_id: str, *, expected_revision: int,
                        document_versions: dict[str, int], sections: dict[str, str],
                        receipt: dict) -> dict[str, Any] | None:
        from .materials import MaterialConflict, prepare_update
        from .storage import state_with_amendment
        project = self.get_project(project_id)
        if not project:
            return None
        if expected_revision != project["material_revision"]:
            raise MaterialConflict("项目已变化，请重新预览。")
        prepared = prepare_update(project, {"sections": sections, "state": state_with_amendment(project["state"], receipt)})
        if cloud_business.enabled():
            result = self._cloud_revision_patch("amend", {
                "project_id": project_id, "expected_revision": expected_revision,
                "document_versions": document_versions, "fields": prepared,
            })
        else:
            result = self._rest("rpc/apply_notice_amendment", "POST", payload={
                "p_project_id": project_id, "p_revision": expected_revision,
                "p_documents": document_versions, "p_fields": prepared,
            })
        if result and result.get("conflict"):
            raise MaterialConflict("项目或通知已变化，请重新预览。")
        return self._project_row(result) if result else None

    def add_document(
        self,
        project_id: str,
        original_name: str,
        stored_path: str,
        kind: str,
        content_type: str,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        identity = self._identity()
        document_id = document_id or new_id()
        path = Path(stored_path)
        storage_path = f"{identity['user_id']}/{project_id}/{document_id}{path.suffix.lower()}"
        self._storage("POST", storage_path, path.read_bytes(), content_type or "application/octet-stream")
        metadata = {
            "id": document_id, "project_id": project_id, "original_name": Path(original_name).name,
            "storage_path": storage_path, "kind": kind, "content_type": content_type,
        }

        def matches_upload(rows):
            return (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], dict)
                    and all(rows[0].get(key) == value for key, value in metadata.items()))

        try:
            rows = self._rest("documents", "POST", payload={**metadata, "created_at": utc_now()})
            if not matches_upload(rows):
                raise RuntimeError("未收到云端材料登记回执。")
        except Exception as exc:
            response = exc.__cause__
            status = response.code if isinstance(response, urllib.error.HTTPError) else None
            if status not in {400, 401, 403, 404, 405, 413, 415, 422}:
                # A constraint conflict can also mean another row already references this unique path.
                lookup = {"storage_path": f"eq.{storage_path}"} if status == 409 else {"id": f"eq.{document_id}"}
                try:
                    rows = self._rest("documents", params={**lookup, "select": "*", "limit": "1"})
                except Exception:
                    rows = None
                if matches_upload(rows):
                    return self._document_row(rows[0])
                # An empty read after a timeout can precede the insert's commit.
                if status != 409 or rows != []:
                    raise

            try:
                self._delete_storage([storage_path])
            except Exception as cleanup_error:
                # Cleanup can fail independently of the already rejected insert.
                raise DocumentRegistrationRejected(str(cleanup_error)) from cleanup_error
            raise DocumentRegistrationRejected(str(exc)) from exc
        return self._document_row(rows[0])

    def register_document(
        self,
        project_id: str,
        document_id: str,
        original_name: str,
        storage_path: str,
        kind: str,
        content_type: str,
        download: bool = True,
    ) -> dict[str, Any]:
        identity = self._identity()
        required_prefix = f"{identity['user_id']}/{project_id}/"
        if (
            not storage_path.startswith(required_prefix)
            or ".." in Path(storage_path).parts
            or Path(storage_path).name.split(".", 1)[0] != document_id
        ):
            raise PermissionError("上传路径与当前账号/项目不匹配。")
        project = self.get_project(project_id)
        if not project:
            raise PermissionError("项目不存在或不属于当前账号。")
        existing = self.get_document(document_id, download=False)
        if existing:
            if (existing["project_id"] != project_id or existing["storage_path"] != storage_path
                    or existing["kind"] != kind):
                raise PermissionError("材料编号已被其他上传使用。")
            return self._document_row(existing, download=download)
        # Check that upload finished before creating a material record; no file body
        # needs to pass through the registration request.
        self._storage("HEAD", storage_path)
        rows = self._rest(
            "documents",
            "POST",
            payload={
                "id": document_id,
                "project_id": project_id,
                "original_name": Path(original_name).name,
                "storage_path": storage_path,
                "kind": kind,
                "content_type": content_type,
                "created_at": utc_now(),
            },
        )
        return self._document_row(rows[0], download=download)

    def get_document(self, document_id: str, download: bool = True) -> dict[str, Any] | None:
        rows = self._rest(
            "documents",
            params=[("select", "*"), ("id", f"eq.{document_id}"), ("limit", "1")],
        )
        return self._document_row(rows[0], download=download) if rows else None

    def list_documents(self, project_id: str, download: bool = False) -> list[dict[str, Any]]:
        rows = self._project_rows("documents", {"select": "*", "project_id": f"eq.{project_id}",
                                                "order": "created_at.asc,id.asc"})
        return [self._document_row(row, download=download) for row in rows]

    def _project_rows(self, table, params):
        # PostgREST caps individual responses. Keep an explicit, unique order
        # and advance by the number actually returned (including smaller caps).
        offset = 0
        while True:
            rows = self._rest(table, params={**params, "limit": "500", "offset": str(offset)})
            if not rows:
                return
            yield from rows
            offset += len(rows)

    def document_headers(self, project_id: str) -> list[dict[str, Any]]:
        rows = self._project_rows("documents", {"select": ",".join(DOCUMENT_HEADER_COLUMNS),
                                  "project_id": f"eq.{project_id}", "order": "created_at.asc,id.asc"})
        return [{**row, "confirmed": bool(row["confirmed"] and (
            row["kind"] == "template" or row["confirmation_origin"] == "user"))} for row in rows]

    def _confirmed_chunk_filters(self, project_id, columns):
        return {
            "select": columns + ",documents!inner(confirmed,kind)", "project_id": f"eq.{project_id}",
            "documents.project_id": f"eq.{project_id}", "documents.confirmed": "eq.true",
            "documents.confirmation_origin": "eq.user", "documents.kind": "neq.template", "order": "id.asc",
        }

    def _confirmed_chunks(self, project_id, columns):
        return self._project_rows("chunks", self._confirmed_chunk_filters(project_id, columns))

    def confirmed_pdf_window(self, project_id: str, document_id: str, number: int):
        """Fetch at most three complete pages under the same user and document filters."""
        self._identity()
        refs = ",".join(f'"第 {n} 页"' for n in (number - 1, number, number + 1) if n > 0)
        rows = self._rest("chunks", params={
            **self._confirmed_chunk_filters(project_id, "id,document_id,source_name,source_ref,content"),
            "document_id": f"eq.{document_id}", "source_ref": f"in.({refs})", "limit": "4",
        })
        return rows if len(rows) <= 3 else []

    def confirmed_chunk_ids(self, project_id: str) -> list[str]:
        return [r["id"] for r in self._confirmed_chunks(project_id, "id")]

    def chunks_for_project(self, project_id: str) -> list[dict[str, Any]]:
        return self.turn_chunks(project_id)

    def turn_chunks(self, project_id: str) -> list[dict[str, Any]]:
        results = []
        for row in self._confirmed_chunks(project_id, "*"):
            item = dict(row)
            item["embedding"] = self._json(item.pop("embedding_json", None), [])
            item.pop("documents", None)
            results.append(item)
        return results

    def materialize_project_documents(self, project_id: str, *, template_document_id: str | None = None) -> list[dict[str, str]]:
        """Fetch only files the Word renderer actually embeds or opens.

        Confirmed text/OCR is already in document metadata. Downloading every
        source file adds latency and makes an unrelated missing attachment
        prevent students from exporting their saved sections.
        """
        missing = []
        for document in self.list_documents(project_id, download=False):
            if document.get("kind") == "photo" or document.get("id") == template_document_id:
                try:
                    found = self.get_document(document["id"], download=True)
                except RuntimeError as exc:
                    # A known missing object may be omitted with a visible
                    # warning. Permission and network failures stay errors.
                    if not isinstance(exc.__cause__, urllib.error.HTTPError) or exc.__cause__.code != 404:
                        raise
                    found = None
                if not found:
                    missing.append({"kind": str(document.get("kind") or ""),
                                    "name": str(document.get("original_name") or "附件")})
        return missing

    def persist_generated_file(
        self, project_id: str, filename: str, local_path: str | Path, content_type: str
    ) -> str:
        identity = self._identity()
        # Keep storage object keys ASCII-only. Supabase Storage rejects some
        # non-ASCII object keys (e.g. the Chinese "申报书草稿.docx") as InvalidKey.
        # The user-facing download name is set separately in download_docx.
        safe_name = (filename if re.fullmatch(r"export-[a-f0-9]{32}\.docx", filename)
                     else "generated-" + Path(filename).suffix.lower().lstrip("."))
        storage_path = f"{identity['user_id']}/{project_id}/_generated/{safe_name}"
        self._storage(
            "POST",
            storage_path,
            Path(local_path).read_bytes(),
            content_type,
            upsert=True,
        )
        return storage_path

    def read_generated_file(self, storage_path: str) -> bytes:
        return self._storage("GET", storage_path)

    def discard_generated_export(self, project_id: str, storage_path: str) -> None:
        prefix = f"{self._identity()['user_id']}/{project_id}/_generated/"
        if (storage_path.startswith(prefix)
                and re.fullmatch(r"export-[a-f0-9]{32}\.docx", storage_path[len(prefix):])):
            self._delete_storage([storage_path])

    def project_for_export(self, project_id: str) -> dict[str, Any] | None:
        project = self.get_project(project_id)
        if not project:
            return None
        source_project = deepcopy(project)
        missing = self.materialize_project_documents(project_id, template_document_id=project.get("template_document_id"))
        project = dict(project)
        # Export receipts bind the actual database snapshot, before remote
        # diagram paths are translated to this instance's temporary files.
        project["_export_source_project"] = source_project
        project["_missing_export_documents"] = missing
        project["diagrams"] = [dict(item) for item in project.get("diagrams", [])]
        for diagram in project["diagrams"]:
            preview = diagram.get("preview", "")
            if isinstance(preview, str) and preview.startswith("storage://"):
                storage_path = preview.removeprefix("storage://")
                local_path = self.files_dir / project_id / Path(storage_path).name
                local_path.parent.mkdir(parents=True, exist_ok=True)
                if not local_path.exists():
                    try:
                        local_path.write_bytes(self.read_generated_file(storage_path))
                    except RuntimeError as exc:
                        if not isinstance(exc.__cause__, urllib.error.HTTPError) or exc.__cause__.code != 404:
                            raise
                        missing.append({"kind": "figure", "name": str(diagram.get("title") or "图表")})
                diagram["preview"] = str(local_path)
        return project

    def update_document_extraction(
        self,
        document_id: str,
        text: str,
        status: str,
        warning: str = "",
        low_confidence_count: int = 0,
        confirmed: bool = False,
        confirmed_by_user: bool = False,
        *,
        only_unprocessed: bool = False,
        expected_revision: int | None = None,
    ) -> bool:
        params = [("id", f"eq.{document_id}")]
        if only_unprocessed:
            params.extend([("confirmed", "eq.false"), ("extraction_status", "neq.ready")])
        if expected_revision is not None:
            params.append(("review_revision", f"eq.{expected_revision}"))
        rows = self._rest(
            "documents",
            "PATCH",
            params=params,
            payload={
                "extracted_text": text,
                "extraction_status": status,
                "extraction_warning": warning,
                "low_confidence_count": low_confidence_count,
                "confirmed": confirmed,
                "confirmation_origin": "user" if confirmed and confirmed_by_user else "",
            },
        )
        if not rows:
            return False
        from .materials import touch_document
        if os.environ.get("MATERIAL_PIPELINE_ENABLED", "").lower() == "true":
            document = self.get_document(document_id, download=False)
            if document:
                touch_document(self, document)
        return True

    def set_template_document(self, project_id: str, document_id: str | None) -> None:
        self.update_project(project_id, template_document_id=document_id)

    @staticmethod
    def _review_chunk_rows(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows = []
        for item in chunks:
            row = {"id": new_id(), "source_ref": item["source_ref"], "content": item["content"]}
            embedding = item.get("embedding", [])
            revision = item.get("embedding_revision", "")
            if item.get("embedding_model") == "bge-m3" and revision and len(embedding) == 1024:
                row.update(embedding=embedding, embedding_model="bge-m3", embedding_revision=revision)
            rows.append(row)
        return rows

    def apply_document_review(self, document_id: str, revision: int, text: str, status: str,
                              confirmed: bool, chunks: list[dict[str, Any]]) -> dict[str, Any]:
        from .document_review import DocumentReviewUnavailable
        from .materials import MaterialConflict, touch_document
        try:
            row = self._rest("rpc/rag_apply_document_review", "POST", payload={
                "p_document_id": document_id, "p_expected_revision": revision,
                "p_text": text, "p_status": status, "p_confirmed": confirmed,
                "p_chunks": self._review_chunk_rows(chunks),
            })
        except RuntimeError as exc:
            response = exc.__cause__
            if isinstance(response, urllib.error.HTTPError):
                if response.code == 409:
                    raise MaterialConflict("材料已更新或移除，请重新核对。") from None
                if response.code == 404:
                    raise DocumentReviewUnavailable("材料校对暂时不可用，请稍后重试。") from None
            raise
        saved = self._document_row(row)
        if os.environ.get("MATERIAL_PIPELINE_ENABLED", "").lower() == "true":
            current = self.get_document(document_id, download=False)
            if current:
                try:
                    touch_document(self, current)
                except MaterialConflict:
                    pass
        return saved

    def replace_chunks(
        self, document_id: str, chunks: list[dict[str, Any]], *,
        expected_text: str | None = None, expected_revision: int | None = None,
    ) -> None:
        """Publish under the document lock. Pass the pre-index review revision to detect ABA."""
        if chunks and expected_text is None:
            raise ValueError("云端索引需要提供已确认材料的原始文字。")
        digest = hashlib.sha256(expected_text.encode("utf-8")).hexdigest() if expected_text is not None else None
        payload = {
            "p_document_id": document_id,
            "p_expected_sha256": digest,
            "p_chunks": self._review_chunk_rows(chunks),
        }
        # Omit the fourth name entirely for callers supported by the original RPC.
        if not chunks or expected_revision is not None:
            payload["p_expected_revision"] = expected_revision
        try:
            self._rest("rpc/rag_replace_project_chunks", "POST", payload=payload)
        except RuntimeError as exc:
            if isinstance(exc.__cause__, urllib.error.HTTPError) and exc.__cause__.code == 409:
                from .materials import MaterialConflict
                raise MaterialConflict("材料在索引期间发生变化，请重新核对后确认。") from None
            raise

    def search_project_chunks(
        self, project_id: str, terms: list[str], embedding: list[float] | None, model: str, model_revision: str = ""
    ) -> list[dict[str, Any]]:
        """Run under the request JWT, never the privileged service role."""
        self._identity()
        return self._rest(
            "rpc/rag_project_search",
            "POST",
            payload={
                "p_project_id": project_id,
                "p_terms": terms[:80],
                "p_embedding": embedding if embedding and len(embedding) == 1024 else None,
                "p_model": model,
                "p_model_revision": model_revision,
                "p_limit": 30,
            },
        )

    def search_public_knowledge(
        self, skill_id: str, school: str, year: int | None,
        terms: list[str], embedding: list[float] | None, embedding_revision: str = "", variant: str = "",
        filters: dict[str, str] | None = None, official_only: bool = False, include_examples: bool = False,
    ) -> list[dict[str, Any]]:
        """Read only published public sources under the current user's JWT."""
        self._identity()
        return self._rest(
            "rpc/rag_search_public_knowledge",
            "POST",
            payload={
                "p_skill_id": skill_id,
                "p_school": school,
                "p_year": year,
                "p_terms": terms[:80],
                "p_embedding": embedding if embedding and len(embedding) == 1024 else None,
                "p_embedding_revision": embedding_revision,
                "p_variant": variant,
                "p_filters": filters or {},
                "p_official_only": official_only,
                "p_include_examples": include_examples,
                "p_limit": 30,
            },
        )

    def add_message(self, project_id: str, role: str, content: str) -> None:
        from .direct_engine import engine_only
        if engine_only():
            cloud_business.call("/v1/engine/messages", {"project_id": project_id, "role": role, "content": content},
                                token=self._identity()["access_token"])
            return
        self._rest(
            "messages",
            "POST",
            payload={
                "id": new_id(),
                "project_id": project_id,
                "role": role,
                "content": content,
                "created_at": datetime.now(timezone.utc).isoformat(timespec="microseconds"),
            },
        )
        self._rest(
            "projects",
            "PATCH",
            params=[("id", f"eq.{project_id}")],
            payload={"updated_at": utc_now()},
        )

    def messages(self, project_id: str, limit: int = 30, *, stable_order: bool = False) -> list[dict[str, str]]:
        rows = self._rest(
            "messages",
            params=[
                ("select", "role,content"),
                ("project_id", f"eq.{project_id}"),
                ("order", "created_at.desc,id.desc" if stable_order else "created_at.desc"),
                ("limit", str(limit)),
            ],
        )
        return [dict(row) for row in reversed(rows)]

    def delete_document(self, document_id: str) -> dict[str, Any] | None:
        document = self.get_document(document_id, download=False)
        if not document:
            return None
        self._delete_storage([document["storage_path"]])
        self._rest("documents", "DELETE", params=[("id", f"eq.{document_id}")])
        folder = self.files_dir / document["project_id"]
        (folder / Path(document["stored_path"]).name).unlink(missing_ok=True)
        from .materials import touch_document
        touch_document(self, document, deleted=True)
        return document

    def delete_project(self, project_id: str) -> bool:
        project = self.get_project(project_id)
        if not project:
            return False
        if project_id in {"", ".", ".."} or Path(project_id).name != project_id:
            raise RuntimeError("项目附件目录无效。")
        folder = self.files_dir / project_id
        documents = self.list_documents(project_id, download=False)
        storage_paths = [doc["storage_path"] for doc in documents]
        # The presence of job records cannot be inferred from project state:
        # older projects may have queued work before tracking was installed.
        # Check every project and ask the restricted RPC only for storage paths.
        from .material_jobs import MaterialJobs
        queue = MaterialJobs(self)
        has_jobs = queue.call("has_jobs", project_id=project_id)
        if has_jobs is None:
            # The pre-hardening RPC does not know has_jobs and returns null.
            # Its project-owned, RLS-scoped list lets us prove only absence.
            # Existing jobs may reference artifacts we cannot safely inspect
            # under the new protocol: fail closed rather than lose them.
            legacy_jobs = queue.call("list", project_id=project_id)
            if not isinstance(legacy_jobs, list) or legacy_jobs:
                raise RuntimeError("该项目的历史材料任务需要先安全迁移或清理，暂不能删除。")
            has_jobs = False
        if not isinstance(has_jobs, bool):
            raise RuntimeError("材料任务状态暂不可用，请稍后重试。")
        if has_jobs:
            offset = 0
            prefix = f"{self._identity()['user_id']}/{project_id}/_material/"
            while True:
                rows = queue.call("cleanup_paths", project_id=project_id, offset=offset, limit=500)
                if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
                    raise RuntimeError("材料文件清理暂不可用，请稍后重试。")
                storage_paths.extend(value for row in rows for key in ("output_path", "image_path")
                    if isinstance(value := row.get(key), str) and value.startswith(prefix)
                    and re.fullmatch(r"[0-9a-f]{32}(?:\.zip|-image\.png)", value[len(prefix):]))
                if len(rows) < 500:
                    break
                offset += 500
        storage_paths.extend(
            [
                value.removeprefix("storage://")
                for value in [
                    project.get("state", {}).get("exported_docx_storage_path", ""),
                    *[
                        diagram.get("preview", "")
                        for diagram in project.get("diagrams", [])
                        if isinstance(diagram, dict)
                    ],
                ]
                if isinstance(value, str) and value.startswith("storage://")
                or isinstance(value, str) and value.startswith(f"{self._identity()['user_id']}/{project_id}/_generated/")
            ]
        )
        project_prefix = f"{self._identity()['user_id']}/{project_id}/"
        self._delete_storage([path for path in storage_paths if path.startswith(project_prefix)])
        if cloud_business.enabled():
            if not self._cloud_projects("delete", {"project_id": project_id})["deleted"]:
                return False
        else:
            self._rest("projects", "DELETE", params=[("id", f"eq.{project_id}")])
        if folder.is_symlink():
            folder.unlink(missing_ok=True)
        elif folder.is_dir():
            shutil.rmtree(folder)
        return True

    def record_token_usage(
        self,
        project_id: str,
        task_type: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int = 0,
        key_fingerprint: str = "user-provided",
    ) -> None:
        from .direct_engine import engine_only
        usage = {
            "project_id": project_id,
            "task_type": task_type,
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": total_tokens or prompt_tokens + completion_tokens,
            "latency_ms": latency_ms,
            "key_fingerprint": key_fingerprint,
        }
        try:
            if engine_only():
                cloud_business.call("/v1/engine/token-usage", usage, token=self._identity()["access_token"])
            else:
                self._rest("token_usages", "POST", payload={**usage, "id": new_id(), "created_at": utc_now()})
        except Exception:
            # Usage recording must not break project work.
            return

    def get_token_stats(self, project_id: str | None = None) -> dict[str, Any]:
        params = [("select", "task_type,model,prompt_tokens,completion_tokens,total_tokens,latency_ms")]
        if project_id:
            params.append(("project_id", f"eq.{project_id}"))
        rows = self._rest("token_usages", params=params)
        summary = {
            "call_count": len(rows),
            "total_prompt_tokens": sum(row["prompt_tokens"] for row in rows),
            "total_completion_tokens": sum(row["completion_tokens"] for row in rows),
            "grand_total_tokens": sum(row["total_tokens"] for row in rows),
            "avg_latency_ms": (
                sum(row["latency_ms"] for row in rows) / len(rows) if rows else 0
            ),
        }
        by_task: dict[str, dict[str, int]] = {}
        for row in rows:
            item = by_task.setdefault(row["task_type"], {"count": 0, "tokens": 0})
            item["count"] += 1
            item["tokens"] += row["total_tokens"]
        summary["by_task"] = [
            {"task_type": key, **value} for key, value in by_task.items()
        ]
        by_model: dict[str, dict[str, int]] = {}
        for row in rows:
            item = by_model.setdefault(row.get("model") or "未知", {"count": 0, "tokens": 0})
            item["count"] += 1
            item["tokens"] += row["total_tokens"]
        summary["by_model"] = [{"model": key, **value} for key, value in by_model.items()]
        return summary

    def get_detailed_usage_logs(
        self, limit: int = 50, offset: int = 0, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        # The request JWT and RLS continue to scope the report to visible rows;
        # an application admin token is not a database privilege escalation.
        params = [("select", "*,projects(title)"), ("order", "created_at.desc"),
                  ("limit", str(max(1, min(200, int(limit))))), ("offset", str(max(0, int(offset))))]
        if project_id:
            params.append(("project_id", f"eq.{project_id}"))
        rows = self._rest("token_usages", params=params)
        return [{**{key: value for key, value in row.items() if key != "projects"},
                 "project_title": (row.get("projects") or {}).get("title", "")}
                for row in rows]

    def get_workbench_credit_balance(self, user_id: str | None = None) -> dict[str, Any]:
        identity = self._identity()
        owner_id = user_id or identity["user_id"]
        if owner_id != identity["user_id"]:
            raise PermissionError("不能查看其他用户的积分余额。")
        rows = self._rest(
            "workbench_credit_wallets",
            params=[
                ("select", "user_id,balance_micro_cny,total_credited_micro_cny,total_spent_micro_cny,free_chat_count,created_at,updated_at"),
                ("user_id", f"eq.{owner_id}"),
                ("limit", "1"),
            ],
        )
        if rows:
            return normalize_trial_wallet(
                rows[0], registered_at=identity.get("registered_at"), require_registration=True,
            )
        return {
            "user_id": owner_id,
            "balance_micro_cny": 0,
            "total_credited_micro_cny": 0,
            "total_spent_micro_cny": 0,
            # Only the signup trigger grants trials; a missing wallet is not a new user.
            "free_chat_count": 0,
            "trial_eligible": False,
            "updated_at": None,
        }

    def _user_meter(self, action: str, **fields) -> Any:
        identity = self._identity()
        message = "\n".join(["user-meter-v1", action, identity["user_id"],
                             *(f"{key}={fields[key]}" for key in sorted(fields))])
        proof = hmac.new(os.environ.get("STARDUST_BUSINESS_SECRET", "").encode(),
                         message.encode(), hashlib.sha256).hexdigest()
        timeout = 4 if action == "switch" else 20
        if action == "settle" and os.environ.get("BILLING_BACKGROUND_RECONCILIATION", "").lower() == "true":
            timeout = 2
        try:
            return cloud_business.call(f"/v1/accounts/meter/{action}", {**fields, "proof": proof},
                                       token=identity["access_token"], timeout=timeout)
        except cloud_business.CloudBusinessError as exc:
            if action == "reserve" and exc.status == 402:
                if fields.get("project_id") and os.getenv("MEMBERSHIP_CHECKOUT_ENABLED", "").lower() == "true":
                    raise InsufficientCreditsError("当前项目尚未解锁，请购买套餐或兑换卡密。") from exc
                raise InsufficientCreditsError("积分不足。请兑换卡密或切换自带 API Key。") from exc
            raise

    def consume_free_chat(self, user_id: str, operation_id: str | None = None) -> int:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        if cloud_business.enabled():
            # The request identity is shared with its streaming continuation.
            if operation_id is None:
                operation_id = identity.setdefault("trial_operation_id", new_id())
            remaining = self._user_meter("consume-trial", operation_id=operation_id)
            if type(remaining) is not int or not -1 <= remaining <= 3:
                raise RuntimeError("云端试用额度回执无效。")
            return remaining
        if self.get_workbench_credit_balance(user_id)["free_chat_count"] <= 0:
            return -1
        res = self._service_rpc("workbench_consume_free_chat", {"p_user_id": user_id})
        return int(res) if res is not None else -1

    def refund_free_chat(self, user_id: str, operation_id: str | None = None) -> int:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        if cloud_business.enabled():
            if operation_id is None:
                operation_id = identity.get("trial_operation_id")
            if operation_id is None:
                raise RuntimeError("未找到本次试用扣次记录。")
            remaining = self._user_meter("refund-trial", operation_id=operation_id)
            if type(remaining) is not int or not 0 <= remaining <= 3:
                raise RuntimeError("云端试用额度回执无效。")
            return remaining
        if not self.get_workbench_credit_balance(user_id).get("trial_eligible"):
            return 0
        res = self._service_rpc("workbench_refund_free_chat", {"p_user_id": user_id})
        return int(res) if res is not None else 0

    def finish_membership_trial(self, operation_id: str) -> None:
        self._user_meter("consume-trial", operation_id=operation_id, stage="done")

    def membership_project_admission(self, project_id: str) -> bool:
        res = self._rest("rpc/workbench_membership_project_admission", method="POST",
                         payload={"p_project_id": project_id})
        if type(res) is not bool:
            raise RuntimeError("项目权益状态未确认。")
        return res

    def get_workbench_credit_transactions(self, user_id: str, limit: int = 30) -> list[dict[str, Any]]:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("不能查看其他用户的积分流水。")
        return self._rest(
            "workbench_credit_transactions",
            params=[
                ("select", "id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,model,request_id,created_at"),
                ("user_id", f"eq.{user_id}"),
                ("order", "created_at.desc"),
                ("limit", str(max(1, min(100, int(limit))))),
            ],
        )

    def redeem_workbench_voucher(self, user_id: str, code: str) -> dict[str, Any]:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        request = urllib.request.Request(
            f"{self.project_url}/rest/v1/rpc/workbench_redeem_voucher",
            data=json.dumps({"p_code": code}, ensure_ascii=False).encode("utf-8"),
            headers=self._headers(
                {"Content-Type": "application/json", "Accept-Profile": "public"}
            ),
            method="POST",
        )
        try:
            with supabase_urlopen(request, timeout=20) as response:
                return self._rpc_result(json.loads(response.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                body = {}
            code_name = body.get("code") if isinstance(body, dict) else None
            if code_name in {"P0002", "22023", "23505", "55000"}:
                raise ValueError("卡密无效、尚未启用或已被兑换。") from exc
            if code_name == "42501" or exc.code in {401, 403}:
                raise PermissionError("登录已失效，请重新登录。") from exc
            raise RuntimeError(f"云端卡密兑换失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("暂时无法连接工作台卡密账本，请稍后查询余额。") from exc

    def lookup_paired_voucher(self, code_hash: bytes) -> dict[str, Any]:
        result = self._rpc_result(self._service_rpc(
            "workbench_lookup_paired_voucher", {"p_code_hash": "\\x" + code_hash.hex()}
        ))
        if result.get("status") == "redeemed":
            owner = self._identity()["user_id"]
            mine = result.get("redeemed_by_me")
            if "redeemed_by_me" not in result:  # During rollout, before the new migration.
                mine = str(result.get("redeemed_by")) == owner
            elif mine is None and self.service_role_key:
                # A service-role request has no auth.uid(). Null ciphertext is lookup-only.
                intent = self.find_workbench_card_redemption(owner, code_hash)
                mine = intent.get("status") == "credited"
            return {"status": "redeemed", "redeemed_by_me": mine is True}
        result["provider_code_ciphertext"] = bytes.fromhex(result["provider_code_ciphertext"])
        return result

    def complete_paired_voucher(
        self, intent_id: str, face_value_micro_cny: int, provider_user_id: int
    ) -> dict[str, Any]:
        return self._rpc_result(self._service_rpc(
            "workbench_complete_paired_voucher",
            {"p_intent_id": intent_id, "p_face_value_micro_cny": face_value_micro_cny,
             "p_provider_user_id": provider_user_id},
        ))

    def find_workbench_card_redemption(self, user_id: str, code_hash: bytes) -> dict[str, Any]:
        # The existing capability RPC performs only an owner-scoped lookup
        # when no ciphertext is supplied.
        return self._workbench_card_intent(user_id, code_hash, None)

    def begin_workbench_card_redemption(
        self, user_id: str, code_hash: bytes, code_ciphertext: bytes
    ) -> dict[str, Any]:
        return self._workbench_card_intent(user_id, code_hash, code_ciphertext)

    def _workbench_card_intent(
        self, user_id: str, code_hash: bytes, code_ciphertext: bytes | None
    ) -> dict[str, Any]:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        result = self._rpc_result(
            self._service_rpc(
                "workbench_begin_card_redemption",
                {
                    "p_user_id": user_id,
                    "p_code_hash": "\\x" + code_hash.hex(),
                    "p_code_ciphertext": None if code_ciphertext is None else "\\x" + code_ciphertext.hex(),
                },
            )
        )
        # The SQL RPC returns `intent_id`; keep the storage contract identical
        # to SQLite, whose callers use the canonical `id` field.
        if "id" not in result and result.get("intent_id"):
            result["id"] = result["intent_id"]
        return result

    def get_workbench_redemption_intent(self, intent_id: str, user_id: str) -> dict[str, Any] | None:
        sealed = self._sealed_billing_rpc("workbench_get_intent")
        if sealed and user_id != self._identity()["user_id"]:
            raise PermissionError("用户身份不匹配。")
        if self.backend_secret and (sealed or not self.service_role_key):
            row = self._rpc_result(self._service_rpc(
                "workbench_get_intent",
                {"p_intent_id": intent_id, "p_user_id": user_id},
            ))
            if not row:
                return None
            encoded = row.get("code_ciphertext")
            if isinstance(encoded, str):
                row["code_ciphertext"] = bytes.fromhex(encoded.removeprefix("\\x"))
            return row
        if not self.service_role_key:
            raise RuntimeError("云端积分账本未配置服务端密钥。")
        url = (
            f"{self.project_url}/rest/v1/workbench_card_redemptions"
            f"?select=id,user_id,code_ciphertext,status,face_value_micro_cny,safe_message,created_at"
            f"&id=eq.{urllib.parse.quote(intent_id)}&user_id=eq.{urllib.parse.quote(user_id)}&limit=1"
        )
        request = urllib.request.Request(
            url,
            headers={
                "apikey": self.service_role_key,
                "Authorization": f"Bearer {self.service_role_key}",
                "Accept-Profile": "public",
            },
            method="GET",
        )
        try:
            with supabase_urlopen(request, timeout=15) as response:
                rows = json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"兑换请求查询失败（HTTP {exc.code}）。") from exc
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("无法查询云端兑换记录。") from exc
        if not rows:
            return None
        row = rows[0]
        encoded = row.get("code_ciphertext")
        if isinstance(encoded, str) and encoded.startswith("\\x"):
            row["code_ciphertext"] = bytes.fromhex(encoded[2:])
        return row

    def complete_workbench_card_redemption(
        self, intent_id: str, face_value_micro_cny: int, provider_user_id: int | None = None
    ) -> dict[str, Any]:
        return self._rpc_result(
            self._service_rpc(
                "workbench_complete_card_redemption",
                {
                    "p_intent_id": intent_id,
                    "p_face_value_micro_cny": int(face_value_micro_cny),
                    "p_provider_user_id": provider_user_id,
                },
            )
        )

    def set_workbench_card_redemption_status(
        self, intent_id: str, status: str, safe_message: str
    ) -> None:
        self._service_rpc(
            "workbench_set_card_redemption_status",
            {"p_intent_id": intent_id, "p_status": status, "p_safe_message": safe_message[:240]},
        )

    def capture_direct_receipt(self, user_id, request_id, amount, provider_id, review_only):
        from .direct_receipt_recovery import capture_cloud
        identity = self._identity()
        if user_id != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        return capture_cloud(self.project_url, self.publishable_key, user_id, request_id, amount,
                             provider_id, review_only, token=identity["access_token"])

    def switch_workbench_to_direct(self, user_id, request_id, key_id):
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        if cloud_business.enabled():
            return self._user_meter("switch", request_id=request_id, api_key_id=key_id) is True
        return switch_cloud_hold(user_id, request_id, key_id, token=identity["access_token"])

    def reserve_workbench_usage(
        self, user_id: str, request_id: str, model: str, reserve_micro_cny: int,
        api_key_id: int | None = None,
    ) -> dict[str, Any]:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        if cloud_business.enabled():
            result = self._rpc_result(self._user_meter(
                "reserve", request_id=request_id, model=model, api_key_id=api_key_id,
                reserved_micro_cny=reserve_micro_cny,
            ))
            if result.get("status") != "reserved" or result.get("duplicate") is not False:
                raise RuntimeError("云端积分预留未确认。")
            return result
        return self._rpc_result(
            self._service_rpc(
                "workbench_reserve_usage",
                {
                    "p_user_id": user_id,
                    "p_request_id": request_id,
                    "p_model": model,
                    "p_reserved_micro_cny": int(reserve_micro_cny),
                    "p_api_key_id": api_key_id,
                },
            )
        )

    def reserve_workbench_project_image(
        self, user_id: str, project_id: str, request_id: str, api_key_id: int | None,
    ) -> dict[str, Any]:
        if str(user_id) != self._identity()["user_id"]:
            raise PermissionError("用户身份不匹配。")
        result = self._rpc_result(self._user_meter(
            "reserve", request_id=request_id, model="gpt-image-2", api_key_id=api_key_id,
            reserved_micro_cny=2_000_000, project_id=project_id,
        ))
        if result.get("status") != "reserved" or result.get("duplicate") is not False:
            raise RuntimeError("项目配图预留未确认。")
        return result

    def reserve_workbench_project_text(
        self, user_id: str, project_id: str, request_id: str, model: str, api_key_id: int | None,
    ) -> dict[str, Any]:
        if str(user_id) != self._identity()["user_id"]:
            raise PermissionError("用户身份不匹配。")
        result = self._rpc_result(self._user_meter(
            "reserve", request_id=request_id, model=model, api_key_id=api_key_id,
            reserved_micro_cny=200_000, project_id=project_id,
        ))
        if result.get("status") != "reserved" or result.get("duplicate") is not False:
            raise RuntimeError("项目文本预留未确认。")
        return result

    def settle_workbench_usage(
        self, request_id: str, actual_micro_cny: int, provider_request_id: str = ""
    ) -> dict[str, Any]:
        if cloud_business.enabled():
            return self._rpc_result(self._user_meter(
                "settle", request_id=request_id, actual_micro_cny=actual_micro_cny,
                provider_request_id=provider_request_id,
            ))
        return self._rpc_result(
            self._service_rpc(
                "workbench_settle_usage",
                {
                    "p_request_id": request_id,
                    "p_actual_micro_cny": int(actual_micro_cny),
                    "p_provider_request_id": provider_request_id or None,
                },
            )
        )

    def record_workbench_interaction(
        self, user_id: str, project_id: str, request_id: str, model: str,
        *, input_text: str = "", output_text: str = "", status: str = "started",
        error_code: str | None = None,
    ) -> None:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        from .direct_engine import engine_only
        if engine_only():
            cloud_business.call("/v1/engine/interaction", {
                "project_id": project_id, "request_id": request_id, "model": model, "status": status,
                "input_text": input_text[:200000], "output_text": output_text[:200000], "error_code": error_code,
            }, token=identity["access_token"])
            return
        self._service_rpc(
            "workbench_record_model_interaction",
            {
                "p_user_id": user_id,
                "p_project_id": project_id,
                "p_request_id": request_id,
                "p_model": model,
                "p_input_text": input_text[:200000],
                "p_output_text": output_text[:200000],
                "p_status": status,
                "p_error_code": error_code,
            },
        )

    def list_workbench_interactions(self, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        self._identity()
        return self._rest("workbench_model_interactions", params=[
            ("select", "request_id,model,input_text,output_text,status,error_code,created_at,updated_at"),
            ("project_id", f"eq.{project_id}"),
            ("order", "created_at.desc"),
            ("limit", str(max(1, min(int(limit), 100)))),
        ])

    def pending_workbench_usage(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        identity = self._identity()
        if str(user_id) != identity["user_id"]:
            raise PermissionError("用户身份不匹配。")
        return self._rest("workbench_usage_events", params=[
            ("select", "request_id,model,api_key_id"),
            ("user_id", f"eq.{user_id}"),
            ("status", "eq.reserved"),
            ("order", "created_at.asc"),
            ("limit", str(max(1, min(limit, 20)))),
        ])

    def get_workbench_usage_event(self, request_id: str) -> dict[str, Any] | None:
        self._identity()
        rows = self._rest("workbench_usage_events", params=[
            ("select", "request_id,model,reserved_micro_cny"),
            ("request_id", f"eq.{request_id}"),
            ("limit", "1"),
        ])
        return rows[0] if rows else None

    def refund_workbench_usage(self, request_id: str, reason: str = "provider_error") -> dict[str, Any]:
        if cloud_business.enabled():
            return self._rpc_result(self._user_meter("refund", request_id=request_id, reason=reason))
        return self._rpc_result(
            self._service_rpc(
                "workbench_refund_usage",
                {"p_request_id": request_id, "p_reason": reason[:120]},
            )
        )

    # ------------------------------------------------------------------
    # 异步生成任务 (Generation Jobs) 与版本保护代理
    # ------------------------------------------------------------------

    def _legacy_section_job(self, action: str, **args: Any) -> Any:
        identity = self._identity()
        payload = {"p_action": action, "p_args": args}
        if self.service_role_key:
            return self._service_rpc("legacy_section_job", {**payload, "p_owner_id": identity["user_id"]})
        return self._rest("rpc/legacy_section_job", "POST", payload={
            **payload, "p_server_secret": self.backend_secret,
        })

    def create_generation_job(self, project_id: str, section_id: str, idempotency_key: str = "", base_version: str = "") -> dict[str, Any]:
        job = self._legacy_section_job("create", id=new_id(), project_id=project_id, section_id=section_id,
                                       idempotency_key=idempotency_key, base_version=base_version)
        if not job:
            raise ValueError("找不到这个项目")
        return job

    def get_generation_job(self, job_id: str) -> dict[str, Any] | None:
        return self._legacy_section_job("get", id=job_id) or self._job_store.get_generation_job(job_id)

    def find_job_by_idempotency_key(self, project_id: str, idempotency_key: str) -> dict[str, Any] | None:
        return self._legacy_section_job("find_key", project_id=project_id, idempotency_key=idempotency_key) or (
            self._job_store.find_job_by_idempotency_key(project_id, idempotency_key)
        )

    def find_active_job(self, project_id: str, section_id: str) -> dict[str, Any] | None:
        return self._legacy_section_job("find_active", project_id=project_id, section_id=section_id) or (
            self._job_store.find_active_job(project_id, section_id)
        )

    def update_generation_job(self, job_id: str, status: str, step: str | None = None, result: dict[str, Any] | None = None, error: str | None = None) -> dict[str, Any] | None:
        return self._legacy_section_job("update", id=job_id, status=status, step=step, error=error)

    def cancel_generation_job(self, job_id: str) -> bool:
        return bool(self._legacy_section_job("cancel", id=job_id)) or self._job_store.cancel_generation_job(job_id)

    def complete_generation_job(
        self, job_id: str, project: dict[str, Any], section_id: str, result: dict[str, Any], *,
        apply: bool = False, save_version: bool = True,
    ) -> None:
        from .materials import MaterialConflict, prepare_update

        fields = {}
        if apply:
            fields = prepare_update(project, {"sections": {**project["sections"], section_id: result.get("content", "")}})
        outcome = self._legacy_section_job(
            "finish", id=job_id, project_id=project["id"], section_id=section_id,
            revision=project["material_revision"] if apply else None, state=fields.get("state"),
            result=result, save_version=save_version,
        )
        if outcome == "conflict":
            raise MaterialConflict("项目已变化，请刷新后重试")

    def save_section_version(self, project_id: str, section_id: str, content: str, source: str = "user_edit", review_card: dict[str, Any] | None = None) -> dict[str, Any]:
        rows = self._rest("material_revisions", "POST", payload={
            "project_id": project_id, "section_id": section_id,
            "content": content, "source": source, "review_card": review_card,
        })
        return rows[0]

    def _cloud_section_version_page(
        self, filters: dict[str, str], limit: int, cursor: tuple[datetime, int] | None,
    ) -> list[dict[str, Any]]:
        rows = []
        # PostgREST may enforce a smaller db-max-rows than our requested limit.
        while len(rows) < limit:
            remaining = limit - len(rows)
            params = {**filters, "order": "created_at.desc,id.desc", "limit": str(remaining)}
            if cursor is not None:
                stamp = cursor[0].isoformat()
                params["or"] = f'(created_at.lt."{stamp}",and(created_at.eq."{stamp}",id.lt.{cursor[1]}))'
            batch = self._rest("material_revisions", params=params)
            if not batch:
                break
            for row in batch[:remaining]:
                key = datetime.fromisoformat(row["created_at"]), int(row["id"])
                if cursor is not None and key >= cursor:
                    return rows  # The response repeated or crossed the exclusive boundary.
                rows.append(row)
                cursor = key
        return rows

    def list_section_versions(
        self, project_id: str, section_id: str, limit: int = 10, *, before: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return the next merged history page after its last displayed version ID."""
        limit = max(1, min(limit, 101))
        filters = {"project_id": f"eq.{project_id}", "section_id": f"eq.{section_id}"}
        cloud_cursor = None
        local_before = through_second = None
        if before is not None:
            if _cloud_version_id(before):
                anchor = self._rest("material_revisions", params={
                    **filters, "id": f"eq.{before}", "select": "created_at", "limit": "1",
                })
                if not anchor:
                    return []
                stamp = anchor[0]["created_at"]
                cloud_cursor = datetime.fromisoformat(stamp), int(before)
                through_second = _version_second(stamp)
            else:
                # SQLite has no owner column; check visibility before resolving a local cursor.
                if not self.get_project(project_id):
                    return []
                with self._job_store.connect() as db:
                    local = db.execute(
                        "SELECT created_at FROM section_versions WHERE project_id=? AND section_id=? AND id=?",
                        (project_id, section_id, before),
                    ).fetchone()
                if local is None:
                    return []
                local_before = before
                filters["created_at"] = "lt." + _version_second(local["created_at"]) + "Z"

        legacy = self._job_store.list_section_versions(
            project_id, section_id, limit, before=local_before, through_second=through_second,
        )
        if legacy and local_before is None and not self.get_project(project_id):
            return []
        rows = self._cloud_section_version_page(filters, limit, cloud_cursor)
        if not legacy:
            return rows
        # Stable sort keeps cloud first within each UTC second, and preserves both database tie-breakers.
        return sorted([*rows, *legacy], key=lambda row: _version_second(row["created_at"]), reverse=True)[:limit]

    def get_section_version(self, version_id: str) -> dict[str, Any] | None:
        key = str(version_id)
        if re.fullmatch(r"[0-9a-f]{32}", key):
            legacy = self._job_store.get_section_version(key)
            return legacy if legacy and self.get_project(legacy["project_id"]) else None
        if not _cloud_version_id(key):
            return None
        rows = self._rest("material_revisions", params={"id": f"eq.{key}", "limit": "1"})
        return rows[0] if rows else None
