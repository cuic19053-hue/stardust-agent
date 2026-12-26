from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .credit_security import workbench_voucher_digest
from .models_config import DEFAULT_INITIAL_CREDITS
from .billing_policy import TRIAL_REGISTRATION_CUTOFF, normalize_trial_wallet
from .notice_citations import notice_citation_state


class CreditRateLimitError(RuntimeError):
    """Raised when an account exceeds the card-redemption safety limit."""


class InsufficientCreditsError(ValueError):
    """The user's own workbench wallet cannot cover the model reservation."""


class PendingUsageError(ValueError):
    """An earlier upstream charge must be reconciled before another call."""


class ProjectFileCleanupPending(OSError):
    """The project was removed and its local files still need cleanup."""


class DocumentFileCleanupPending(OSError):
    """The local document deletion could not finish and may be retried."""


class ProjectRemovedError(LookupError):
    """The project was removed while its files were being prepared."""


def prepare_project_folder(store, project_id: str) -> Path:
    folder = store.files_dir / project_id
    if folder.is_dir():
        return folder
    if isinstance(store, Store):
        # Serialize creation with deletion. Late uploads must never recreate a deleted project.
        with store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone():
                raise ProjectRemovedError("项目已删除")
            folder.mkdir(parents=True, exist_ok=True)
    else:
        folder.mkdir(parents=True, exist_ok=True)
    return folder


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex


# Fields safe to expose to turn snapshots, without text, files or storage paths.
DOCUMENT_HEADER_COLUMNS = (
    "id", "project_id", "original_name", "kind", "content_type", "extraction_status",
    "confirmed", "confirmation_origin", "extraction_warning", "low_confidence_count", "review_revision",
)


def state_with_amendment(state: dict, receipt: dict) -> dict:
    history = state.get("notice_amendments", [])
    previous = history[-15:] if isinstance(history, list) else []
    return {**state, "notice_amendments": [*previous, {**receipt, "saved_at": utc_now()}]}


class Store:
    """Small local SQLite store. Uploaded files are kept outside the repository."""

    def __init__(self, data_dir: str | Path | None = None, *, require_local_project: bool = True):
        # Only the cloud adapter's job/history cache has projects owned by another database.
        self.require_local_project = require_local_project
        configured = data_dir or os.environ.get("PROPOSAL_AGENT_DATA_DIR")
        self.data_dir = Path(configured or (Path(__file__).resolve().parents[2] / ".agent-data"))
        self.data_dir = self.data_dir.expanduser().resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir = self.data_dir / "projects"
        self.files_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "agent.sqlite3"
        self._init_db()
        with self.connect() as db:
            pending = db.execute("SELECT project_id FROM pending_project_file_deletions").fetchall()
            documents = db.execute("SELECT document_id FROM pending_document_deletions").fetchall()
        for row in pending:
            try:
                self._finish_file_deletion(row["project_id"])
            except ProjectFileCleanupPending:
                logging.getLogger(__name__).warning("项目附件清理仍需重试")
        for row in documents:
            try:
                self._finish_document_deletion(row["document_id"])
            except (DocumentFileCleanupPending, sqlite3.OperationalError):
                logging.getLogger(__name__).warning("材料原件清理仍需重试")

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA busy_timeout = 30000")
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _init_db(self) -> None:
        with self.connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS projects (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    level TEXT NOT NULL DEFAULT '',
                    discipline TEXT NOT NULL DEFAULT '',
                    school TEXT NOT NULL DEFAULT '',
                    state_json TEXT NOT NULL DEFAULT '{}',
                    outline_json TEXT NOT NULL DEFAULT '[]',
                    sections_json TEXT NOT NULL DEFAULT '{}',
                    diagrams_json TEXT NOT NULL DEFAULT '[]',
                    template_document_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS documents (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    original_name TEXT NOT NULL,
                    stored_path TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'source',
                    content_type TEXT NOT NULL DEFAULT '',
                    extracted_text TEXT NOT NULL DEFAULT '',
                    extraction_status TEXT NOT NULL DEFAULT 'pending',
                    extraction_warning TEXT NOT NULL DEFAULT '',
                    low_confidence_count INTEGER NOT NULL DEFAULT 0,
                    confirmed INTEGER NOT NULL DEFAULT 0,
                    confirmation_origin TEXT NOT NULL DEFAULT '',
                    review_revision INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pending_project_file_deletions (
                    project_id TEXT PRIMARY KEY
                );
                CREATE TABLE IF NOT EXISTS pending_document_deletions (
                    document_id TEXT PRIMARY KEY REFERENCES documents(id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS chunks (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    document_id TEXT NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
                    source_name TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding_json TEXT NOT NULL DEFAULT '[]',
                    embedding_model TEXT NOT NULL DEFAULT '',
                    embedding_revision TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_chunks_project ON chunks(project_id);
                CREATE INDEX IF NOT EXISTS idx_chunks_document ON chunks(document_id);
                CREATE TABLE IF NOT EXISTS messages (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_project ON messages(project_id, created_at);
                CREATE TABLE IF NOT EXISTS token_usages (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    task_type TEXT NOT NULL DEFAULT "chat",
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    latency_ms INTEGER NOT NULL DEFAULT 0,
                    key_fingerprint TEXT NOT NULL DEFAULT "local",
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_token_usages_project ON token_usages(project_id, created_at);
                CREATE TABLE IF NOT EXISTS user_balances (
                    user_id TEXT PRIMARY KEY,
                    credits INTEGER NOT NULL DEFAULT 0 CHECK (credits >= 0),
                    total_consumed INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS credit_transactions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    amount INTEGER NOT NULL,
                    balance_after INTEGER NOT NULL,
                    model TEXT NOT NULL,
                    action TEXT NOT NULL,
                    project_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_credit_tx_user ON credit_transactions(user_id, created_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_credit_tx_order
                    ON credit_transactions(action) WHERE action LIKE 'order_payment:%';
                CREATE TABLE IF NOT EXISTS orders (
                    order_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    plan_id TEXT NOT NULL,
                    amount_cny REAL NOT NULL,
                    credits_added INTEGER NOT NULL,
                    pay_type TEXT NOT NULL DEFAULT 'alipay',
                    status TEXT NOT NULL DEFAULT 'pending',
                    trade_no TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    paid_at TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id, created_at);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_trade_no
                    ON orders(trade_no) WHERE trade_no <> '';
                CREATE TABLE IF NOT EXISTS recharge_codes (
                    code TEXT PRIMARY KEY,
                    credits INTEGER NOT NULL,
                    plan_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    used_by TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    used_at TEXT NOT NULL DEFAULT ''
                );
                CREATE TABLE IF NOT EXISTS workbench_credit_wallets (
                    user_id TEXT PRIMARY KEY,
                    balance_micro_cny INTEGER NOT NULL DEFAULT 0 CHECK (balance_micro_cny >= 0),
                    total_credited_micro_cny INTEGER NOT NULL DEFAULT 0 CHECK (total_credited_micro_cny >= 0),
                    total_spent_micro_cny INTEGER NOT NULL DEFAULT 0 CHECK (total_spent_micro_cny >= 0),
                    free_chat_count INTEGER NOT NULL DEFAULT 3 CHECK (free_chat_count >= 0),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workbench_credit_transactions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    delta_micro_cny INTEGER NOT NULL CHECK (delta_micro_cny <> 0),
                    balance_after_micro_cny INTEGER NOT NULL CHECK (balance_after_micro_cny >= 0),
                    kind TEXT NOT NULL,
                    reference_id TEXT NOT NULL,
                    model TEXT NOT NULL DEFAULT '',
                    request_id TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    UNIQUE(user_id, kind, reference_id)
                );
                CREATE TABLE IF NOT EXISTS workbench_model_interactions (
                    request_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    project_id TEXT NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
                    model TEXT NOT NULL,
                    input_text TEXT NOT NULL DEFAULT '',
                    output_text TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'started'
                        CHECK (status IN ('started','completed','failed','unknown')),
                    error_code TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_workbench_model_interactions_project
                    ON workbench_model_interactions(project_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_workbench_credit_tx_user
                    ON workbench_credit_transactions(user_id, created_at DESC);
                CREATE UNIQUE INDEX IF NOT EXISTS idx_workbench_payment_event
                    ON workbench_credit_transactions(reference_id)
                    WHERE kind = 'payment_credit';
                CREATE TABLE IF NOT EXISTS workbench_card_redemptions (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    code_hash BLOB NOT NULL UNIQUE,
                    code_ciphertext BLOB,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending','credited','rejected','needs_review')),
                    face_value_micro_cny INTEGER,
                    provider_user_id INTEGER,
                    transaction_id TEXT,
                    safe_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS workbench_vouchers (
                    id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL,
                    code_hash BLOB NOT NULL UNIQUE CHECK (length(code_hash) = 32),
                    face_value_micro_cny INTEGER NOT NULL CHECK (face_value_micro_cny > 0),
                    provider_code_ciphertext BLOB,
                    status TEXT NOT NULL DEFAULT 'draft'
                        CHECK (status IN ('draft','active','redeemed','revoked')),
                    redeemed_by TEXT,
                    redeemed_at TEXT,
                    transaction_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_workbench_vouchers_batch_status
                    ON workbench_vouchers(batch_id, status);
                CREATE TABLE IF NOT EXISTS workbench_usage_events (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    request_id TEXT NOT NULL UNIQUE,
                    api_key_id INTEGER,
                    model TEXT NOT NULL,
                    reserved_micro_cny INTEGER NOT NULL CHECK (reserved_micro_cny > 0),
                    actual_micro_cny INTEGER,
                    provider_request_id TEXT,
                    status TEXT NOT NULL DEFAULT 'reserved'
                        CHECK (status IN ('reserved','settled','refunded','needs_review')),
                    created_at TEXT NOT NULL,
                    settled_at TEXT
                );
                CREATE TABLE IF NOT EXISTS workbench_direct_receipts (
                    request_id TEXT PRIMARY KEY REFERENCES workbench_usage_events(request_id) ON DELETE CASCADE,
                    provider_id TEXT NOT NULL UNIQUE,
                    actual_micro_cny INTEGER NOT NULL CHECK (actual_micro_cny BETWEEN 0 AND 999999999999),
                    review_only INTEGER NOT NULL CHECK (review_only IN (0,1))
                );
                CREATE INDEX IF NOT EXISTS idx_workbench_usage_user_created
                    ON workbench_usage_events(user_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS generation_jobs (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    step TEXT NOT NULL DEFAULT 'queued',
                    attempt INTEGER NOT NULL DEFAULT 1,
                    idempotency_key TEXT NOT NULL DEFAULT '',
                    base_version TEXT NOT NULL DEFAULT '',
                    result_json TEXT NOT NULL DEFAULT '{}',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_gen_jobs_project_section
                    ON generation_jobs(project_id, section_id, status);
                CREATE INDEX IF NOT EXISTS idx_gen_jobs_idempotency
                    ON generation_jobs(project_id, idempotency_key);
                CREATE TABLE IF NOT EXISTS section_versions (
                    id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    section_id TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'user_edit',
                    content TEXT NOT NULL,
                    review_card_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_section_versions_proj_sec
                    ON section_versions(project_id, section_id, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_section_versions_history_page
                    ON section_versions(project_id, section_id, replace(substr(created_at,1,19),' ','T'));
                CREATE TRIGGER IF NOT EXISTS retain_replaced_section_text
                AFTER UPDATE OF sections_json ON projects
                WHEN OLD.sections_json IS NOT NEW.sections_json
                BEGIN
                    INSERT INTO section_versions(id,project_id,section_id,source,content,created_at)
                    SELECT lower(hex(randomblob(16))), OLD.id, prior.key, 'before_replacement', prior.value, OLD.updated_at
                    FROM json_each(OLD.sections_json) AS prior
                    LEFT JOIN json_each(NEW.sections_json) AS current ON current.key=prior.key
                    WHERE prior.type='text' AND trim(prior.value)!='' AND prior.value IS NOT current.value
                      AND NOT EXISTS (SELECT 1 FROM section_versions AS v
                                      WHERE v.project_id=OLD.id AND v.section_id=prior.key AND v.content=prior.value);
                END;
                """
            )
            usage_columns = {row[1] for row in db.execute("PRAGMA table_info(workbench_usage_events)")}
            if "direct_fallback" not in usage_columns:
                db.execute("ALTER TABLE workbench_usage_events ADD COLUMN direct_fallback INTEGER NOT NULL DEFAULT 0")
            chunk_columns = {row[1] for row in db.execute("PRAGMA table_info(chunks)")}
            if "embedding_model" not in chunk_columns:
                db.execute("ALTER TABLE chunks ADD COLUMN embedding_model TEXT NOT NULL DEFAULT ''")
            if "embedding_revision" not in chunk_columns:
                db.execute("ALTER TABLE chunks ADD COLUMN embedding_revision TEXT NOT NULL DEFAULT ''")
            doc_columns = {row[1] for row in db.execute("PRAGMA table_info(documents)")}
            if "confirmation_origin" not in doc_columns:
                db.execute("ALTER TABLE documents ADD COLUMN confirmation_origin TEXT NOT NULL DEFAULT ''")
            if "review_revision" not in doc_columns:
                db.execute("ALTER TABLE documents ADD COLUMN review_revision INTEGER NOT NULL DEFAULT 0")
            columns = {row[1] for row in db.execute("PRAGMA table_info(workbench_vouchers)")}
            if "provider_code_ciphertext" not in columns:
                db.execute("ALTER TABLE workbench_vouchers ADD COLUMN provider_code_ciphertext BLOB")
            wallet_cols = {row[1] for row in db.execute("PRAGMA table_info(workbench_credit_wallets)")}
            if "free_chat_count" not in wallet_cols:
                # Upgrading an old wallet is not a new registration.
                db.execute("ALTER TABLE workbench_credit_wallets ADD COLUMN free_chat_count INTEGER NOT NULL DEFAULT 0")
            # Apply to all credit-grant paths (payment, vouchers, paired codes),
            # not just one HTTP endpoint. A late free-request refund cannot
            # re-enable trials after payment.
            guard = f"""
                NEW.free_chat_count > 0 AND (
                    NEW.total_credited_micro_cny > 0 OR NEW.balance_micro_cny > 0
                    OR NEW.total_spent_micro_cny > 0
                    OR julianday(NEW.created_at) <= julianday('{TRIAL_REGISTRATION_CUTOFF}')
                )
            """
            for operation, name in (("INSERT", "insert"), ("UPDATE", "update")):
                db.execute(f"""
                    CREATE TRIGGER IF NOT EXISTS workbench_trial_guard_{name}
                    AFTER {operation} ON workbench_credit_wallets
                    WHEN {guard}
                    BEGIN
                        UPDATE workbench_credit_wallets SET free_chat_count = 0
                        WHERE user_id = NEW.user_id;
                    END
                """)
            db.execute(
                """UPDATE workbench_credit_wallets SET free_chat_count = 0
                   WHERE free_chat_count > 0 AND (
                       total_credited_micro_cny > 0 OR balance_micro_cny > 0
                       OR total_spent_micro_cny > 0
                       OR julianday(created_at) <= julianday(?)
                   )""",
                (TRIAL_REGISTRATION_CUTOFF,),
            )

        with self.connect() as db:
            if "material_revision" not in {r["name"] for r in db.execute("PRAGMA table_info(projects)")}:
                db.execute("ALTER TABLE projects ADD COLUMN material_revision INTEGER NOT NULL DEFAULT 0")
            db.execute("""CREATE INDEX IF NOT EXISTS idx_confirmed_official_project
                          ON documents(project_id, created_at, id)
                          WHERE kind='official' AND confirmed=1 AND confirmation_origin='user'""")
            db.execute("CREATE TABLE IF NOT EXISTS local_schema_migrations (name TEXT PRIMARY KEY)")
            db.execute("""CREATE TRIGGER IF NOT EXISTS invalidate_reviewed_document_chunks
                          AFTER UPDATE OF extracted_text, confirmed, confirmation_origin, kind, project_id ON documents
                          WHEN OLD.extracted_text IS NOT NEW.extracted_text OR OLD.confirmed IS NOT NEW.confirmed
                            OR OLD.confirmation_origin IS NOT NEW.confirmation_origin OR OLD.kind IS NOT NEW.kind
                            OR OLD.project_id IS NOT NEW.project_id
                          BEGIN DELETE FROM chunks WHERE document_id=NEW.id; END""")
            if db.execute("INSERT OR IGNORE INTO local_schema_migrations VALUES ('invalidate_stale_chunks')").rowcount:
                # Older chunkers folded paragraph whitespace and retained verbatim spans.
                db.create_function("normalized_passage", 1, lambda text: " ".join(text.split()), deterministic=True)
                db.execute("""WITH reviewed AS MATERIALIZED (
                                  SELECT id, project_id, normalized_passage(extracted_text) AS body FROM documents d
                                  WHERE confirmed=1 AND confirmation_origin='user' AND kind!='template'
                                    AND EXISTS (SELECT 1 FROM chunks c WHERE c.document_id=d.id)
                              )
                              DELETE FROM chunks WHERE NOT EXISTS (
                                  SELECT 1 FROM documents legacy WHERE legacy.id=chunks.document_id
                                    AND legacy.project_id=chunks.project_id AND legacy.confirmed=1
                                    AND legacy.confirmation_origin IS NOT 'user'
                              ) AND NOT EXISTS (
                                  SELECT 1 FROM reviewed d WHERE d.id=chunks.document_id AND d.project_id=chunks.project_id
                                    AND instr(d.body, nullif(normalized_passage(chunks.content), ''))>0
                              )""")
            if db.execute("INSERT OR IGNORE INTO local_schema_migrations VALUES ('reviewed_notice_sources')").rowcount:
                projects = db.execute("""SELECT id FROM projects WHERE state_json LIKE '%"official_sources"%'
                                         UNION SELECT project_id FROM documents WHERE kind='official' AND confirmed=1""").fetchall()
                for project in projects:
                    self._refresh_notice_citations(db, project["id"], "")

    @staticmethod
    def _decode_json(value: str, fallback: Any) -> Any:
        try:
            return json.loads(value)
        except (TypeError, json.JSONDecodeError):
            return fallback

    def create_project(
        self,
        title: str = "我的大创项目",
        level: str = "",
        discipline: str = "",
        school: str = "",
    ) -> dict[str, Any]:
        project_id = new_id()
        now = utc_now()
        title = str(title).strip()[:160] or "我的大创项目"
        level = str(level).strip()[:40]
        discipline = str(discipline).strip()[:100]
        school = str(school).strip()[:120]
        with self.connect() as db:
            db.execute(
                """INSERT INTO projects
                (id,title,level,discipline,school,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)""",
                (project_id, title, level, discipline, school, now, now),
            )
            (self.files_dir / project_id).mkdir(parents=True, exist_ok=True)
        return self.get_project(project_id)

    def list_projects(self) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute("SELECT * FROM projects ORDER BY updated_at DESC").fetchall()
        return [self._project_row(row) for row in rows]

    def project_exists(self, project_id: str) -> bool:
        with self.connect() as db:
            return db.execute("SELECT 1 FROM projects WHERE id=?", (project_id,)).fetchone() is not None

    def get_project(self, project_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._project_row(row) if row else None

    def _project_row(self, row: sqlite3.Row) -> dict[str, Any]:
        result = dict(row)
        for field, fallback in (
            ("state_json", {}),
            ("outline_json", []),
            ("sections_json", {}),
            ("diagrams_json", []),
        ):
            result[field.removesuffix("_json")] = self._decode_json(result.pop(field), fallback)
        from .materials import attach_material
        return attach_material(result)

    def update_project(self, project_id: str, **fields: Any) -> dict[str, Any] | None:
        return self._update_project(project_id, fields)

    def apply_amendment(self, project_id: str, *, expected_revision: int,
                        document_versions: dict[str, int], sections: dict[str, str],
                        receipt: dict) -> dict[str, Any] | None:
        return self._update_project(project_id, {"expected_revision": expected_revision, "sections": sections},
                                    document_versions=document_versions, receipt=receipt)

    def _update_project(self, project_id: str, fields: dict[str, Any],
                        document_versions: dict[str, int] | None = None, receipt: dict | None = None) -> dict[str, Any] | None:
        from .materials import MaterialConflict
        expected = fields.pop("expected_revision", None)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
            if not row:
                return None
            previous = self._project_row(row)
            if expected is not None and previous["material_revision"] != expected:
                raise MaterialConflict("项目已变化，请刷新后重试")
            if document_versions is not None:
                if len(document_versions) != 2:
                    raise MaterialConflict("需要两份不同且已确认的通知。")
                rows = db.execute(
                    """SELECT id, review_revision FROM documents WHERE project_id=? AND id IN (?,?)
                       AND confirmed=1 AND confirmation_origin='user' AND extraction_status='ready'
                       AND kind = 'official'""", (project_id, *document_versions),
                )
                if {row["id"]: row["review_revision"] for row in rows} != document_versions:
                    raise MaterialConflict("通知已变化，请重新预览。")
                fields["state"] = state_with_amendment(previous["state"], receipt)
            self._write_project_fields(db, previous, fields)
            row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        return self._project_row(row)

    @staticmethod
    def _write_project_fields(db: sqlite3.Connection, previous: dict, fields: dict, *, previous_notice_text=None) -> bool:
        from .materials import enabled, prepare_update
        state = fields.get("state", previous["state"])
        if previous_notice_text is not None or ("state" in fields and
                (state.get("official_sources") or previous["state"].get("official_sources"))):
            notices = db.execute("""SELECT id, original_name, extracted_text FROM documents WHERE project_id=?
                                    AND kind='official' AND confirmed=1 AND confirmation_origin='user'
                                    ORDER BY created_at, id""", (previous["id"],))
            reconciled = notice_citation_state(state, notices, previous_notice_text)
            if reconciled is not state:
                fields = {**fields, "state": reconciled}
            if not fields:
                return False
        if enabled(previous) or enabled({**previous, **fields}):
            fields = prepare_update(previous, fields)
        allowed = {"title", "level", "discipline", "school", "state", "outline", "sections",
                   "diagrams", "template_document_id"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if fields:
            updates, values = [], []
            for key, value in fields.items():
                column = f"{key}_json" if key in {"state", "outline", "sections", "diagrams"} else key
                updates.append(f"{column}=?")
                values.append(json.dumps(value, ensure_ascii=False) if column.endswith("_json") else value)
            db.execute(
                f"UPDATE projects SET {','.join(updates)}, material_revision=material_revision+1, updated_at=? WHERE id=?",
                [*values, utc_now(), previous["id"]],
            )
            return True
        return False

    def _refresh_notice_citations(self, db, project_id, previous_text):
        row = db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone()
        if row:
            self._write_project_fields(db, self._project_row(row), {}, previous_notice_text=previous_text)

    def add_document(
        self,
        project_id: str,
        original_name: str,
        stored_path: str,
        kind: str,
        content_type: str,
        document_id: str | None = None,
    ) -> dict[str, Any]:
        document_id = document_id or new_id()
        with self.connect() as db:
            db.execute(
                """INSERT INTO documents
                (id,project_id,original_name,stored_path,kind,content_type,created_at)
                VALUES (?,?,?,?,?,?,?)""",
                (document_id, project_id, original_name, stored_path, kind, content_type, utc_now()),
            )
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (utc_now(), project_id))
        return self.get_document(document_id)  # type: ignore[return-value]

    def get_document(self, document_id: str, download: bool = True) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
        return self._document_row(row) if row else None

    @staticmethod
    def _document_row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        # Legacy uploads could have been automatically marked confirmed. Keep
        # their content intact, but require a new explicit confirmation.
        if item.get("kind") != "template" and item.get("confirmation_origin") != "user":
            item["confirmed"] = 0
        return item

    def list_documents(self, project_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                "SELECT * FROM documents WHERE project_id=? ORDER BY created_at",
                (project_id,),
            ).fetchall()
        return [self._document_row(row) for row in rows]

    def document_headers(self, project_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                f"SELECT {','.join(DOCUMENT_HEADER_COLUMNS)} FROM documents WHERE project_id=? ORDER BY created_at,id",
                (project_id,),
            ).fetchall()
        return [self._document_row(row) for row in rows]

    def confirmed_chunk_ids(self, project_id: str) -> list[str]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT c.id FROM chunks c JOIN documents d ON d.id=c.document_id AND d.project_id=c.project_id
                   WHERE c.project_id=? AND d.confirmed=1 AND d.confirmation_origin='user'
                     AND d.kind!='template' ORDER BY c.id""", (project_id,),
            )
            return [row["id"] for row in rows]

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
        condition = " AND confirmed=0 AND extraction_status!='ready'" if only_unprocessed else ""
        values = [text, status, warning, low_confidence_count, int(confirmed),
                  "user" if confirmed and confirmed_by_user else "", document_id]
        if expected_revision is not None:
            condition += " AND review_revision=?"
            values.append(expected_revision)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            notice = db.execute("""SELECT project_id, extracted_text FROM documents WHERE id=? AND kind='official'
                                   AND (confirmed=1 OR ?)""", (document_id, confirmed and confirmed_by_user)).fetchone()
            changed = db.execute(
                """UPDATE documents SET extracted_text=?, extraction_status=?,
                extraction_warning=?, low_confidence_count=?, confirmed=?, confirmation_origin=?,
                review_revision=review_revision+1 WHERE id=?""" + condition,
                values,
            ).rowcount
            if changed and notice:
                self._refresh_notice_citations(db, notice["project_id"], notice["extracted_text"])
        if not changed:
            return False
        from .materials import touch_document
        document = self.get_document(document_id)
        if document:
            touch_document(self, document)
        return True

    def set_template_document(self, project_id: str, document_id: str | None) -> None:
        self.update_project(project_id, template_document_id=document_id)

    def apply_document_review(self, document_id: str, revision: int, text: str, status: str,
                              confirmed: bool, chunks: list[dict[str, Any]]) -> dict[str, Any]:
        from .materials import MaterialConflict, touch_document
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            doc = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            if not doc or doc["review_revision"] != revision or doc["kind"] == "template":
                raise MaterialConflict("材料已更新或移除，请重新核对。")
            db.execute(
                """UPDATE documents SET extracted_text=?, extraction_status=?, confirmed=?,
                confirmation_origin=?, review_revision=review_revision+1 WHERE id=?""",
                (text, status, int(confirmed), "user" if confirmed else "", document_id),
            )
            self._write_document_chunks(db, doc, chunks)
            if doc["kind"] == "official":
                self._refresh_notice_citations(db, doc["project_id"], doc["extracted_text"])
            saved = self._document_row(db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone())
        # Use the latest row for material tracking if another review committed after this transaction.
        current = self.get_document(document_id)
        if current:
            try:
                touch_document(self, current)
            except MaterialConflict:
                pass
        return saved

    def replace_chunks(self, document_id: str, chunks: list[dict[str, Any]], *,
                       expected_text: str | None = None, expected_revision: int | None = None) -> None:
        from .materials import MaterialConflict
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            doc = db.execute("SELECT * FROM documents WHERE id=?", (document_id,)).fetchone()
            guarded = expected_text is not None or expected_revision is not None
            if not doc:
                if guarded:
                    raise MaterialConflict("材料已移除，请重新核对。")
                return
            if guarded and (not doc["confirmed"] or doc["confirmation_origin"] != "user" or doc["kind"] == "template"
                            or (expected_text is not None and doc["extracted_text"] != expected_text)
                            or (expected_revision is not None and doc["review_revision"] != expected_revision)):
                raise MaterialConflict("材料已更改或未确认，请重新核对后索引。")
            self._write_document_chunks(db, doc, chunks)

    @staticmethod
    def _write_document_chunks(db, doc, chunks):
        db.execute("DELETE FROM chunks WHERE document_id=?", (doc["id"],))
        for chunk in chunks:
            db.execute(
                """INSERT INTO chunks
                (id,project_id,document_id,source_name,source_ref,content,embedding_json,embedding_model,embedding_revision,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (
                    new_id(),
                    doc["project_id"],
                    doc["id"],
                    doc["original_name"],
                    chunk["source_ref"],
                    chunk["content"],
                    json.dumps(chunk.get("embedding", [])),
                    chunk.get("embedding_model", ""),
                    chunk.get("embedding_revision", ""),
                    utc_now(),
                ),
            )

    def chunks_for_project(self, project_id: str) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT c.* FROM chunks c
                JOIN documents d ON d.id=c.document_id AND d.project_id=c.project_id
                WHERE c.project_id=? AND d.confirmed=1 AND d.confirmation_origin='user'
                  AND d.kind != 'template'""",
                (project_id,),
            ).fetchall()
        results = []
        for row in rows:
            item = dict(row)
            item["embedding"] = self._decode_json(item.pop("embedding_json"), [])
            results.append(item)
        return results

    def add_message(self, project_id: str, role: str, content: str) -> None:
        with self.connect() as db:
            db.execute(
                "INSERT INTO messages(id,project_id,role,content,created_at) VALUES (?,?,?,?,?)",
                (new_id(), project_id, role, content,
                 datetime.now(timezone.utc).isoformat(timespec="microseconds")),
            )
            db.execute("UPDATE projects SET updated_at=? WHERE id=?", (utc_now(), project_id))

    def messages(self, project_id: str, limit: int = 30) -> list[dict[str, str]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT role,content FROM messages WHERE project_id=?
                ORDER BY created_at DESC, rowid DESC LIMIT ?""",
                (project_id, limit),
            ).fetchall()
        return [dict(row) for row in reversed(rows)]

    def delete_document(self, document_id: str) -> dict[str, Any] | None:
        try:
            with self.connect() as db:
                db.execute("""INSERT OR IGNORE INTO pending_document_deletions
                              SELECT id FROM documents WHERE id=?""", (document_id,))
            return self._finish_document_deletion(document_id)
        except sqlite3.OperationalError as exc:
            raise DocumentFileCleanupPending("材料删除尚未完成") from exc

    def _finish_document_deletion(self, document_id: str) -> dict[str, Any] | None:
        from .document_selection import document_removal_fields
        from .materials import enabled
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""SELECT d.* FROM documents d JOIN pending_document_deletions p
                                ON p.document_id=d.id WHERE d.id=?""", (document_id,)).fetchone()
            if not row:
                return None
            doc = self._document_row(row)
            project_id = doc["project_id"]
            project = self._project_row(db.execute("SELECT * FROM projects WHERE id=?", (project_id,)).fetchone())
            db.execute("DELETE FROM documents WHERE id=?", (document_id,))
            fields = document_removal_fields(project, doc, notice_links_managed=True)
            state = fields.get("state", project["state"])
            sources = dict(state.get("_material_sources", {}))
            if enabled(project) or document_id in sources:
                sources.pop(document_id, None)
                fields["state"] = {**state, "_material_sources": sources}
            previous_text = doc["extracted_text"] if doc["kind"] == "official" else None
            if not self._write_project_fields(db, project, fields, previous_notice_text=previous_text):
                db.execute("UPDATE projects SET updated_at=? WHERE id=?", (utc_now(), project_id))
            shared = db.execute("SELECT 1 FROM documents WHERE stored_path=? LIMIT 1", (doc["stored_path"],)).fetchone()
            if not shared:
                path = Path(doc["stored_path"])
                folder = self.files_dir / project_id
                try:
                    if (folder.parent == self.files_dir and folder.resolve() == folder
                            and path.parent.resolve().is_relative_to(folder)):
                        path.unlink(missing_ok=True)
                except OSError as exc:
                    # A rollback keeps the document, its references and its pending intent.
                    raise DocumentFileCleanupPending("材料原件清理尚未完成") from exc
        return doc

    def delete_project(self, project_id: str) -> bool:
        with self.connect() as db:
            deleted = db.execute("DELETE FROM projects WHERE id=?", (project_id,)).rowcount
            if deleted:
                db.execute("INSERT OR IGNORE INTO pending_project_file_deletions VALUES (?)", (project_id,))
                db.execute("DELETE FROM section_versions WHERE project_id=?", (project_id,))
                db.execute("DELETE FROM generation_jobs WHERE project_id=?", (project_id,))
            elif not db.execute("SELECT 1 FROM pending_project_file_deletions WHERE project_id=?", (project_id,)).fetchone():
                return False
        self._finish_file_deletion(project_id)
        return True

    def _finish_file_deletion(self, project_id: str) -> None:
        folder = self.files_dir / project_id
        if not project_id or project_id in {".", ".."} or Path(project_id).name != project_id:
            raise ProjectFileCleanupPending("项目附件目录无效")

        def ignore_missing_file(function, path, error):
            # Concurrent retries can remove different children of the same tree.
            if not isinstance(error, FileNotFoundError):
                raise error

        try:
            if folder.is_symlink():
                folder.unlink(missing_ok=True)
            else:
                shutil.rmtree(folder, onexc=ignore_missing_file)
        except OSError as exc:
            raise ProjectFileCleanupPending("项目资料清理尚未完成") from exc
        with self.connect() as db:
            db.execute("DELETE FROM pending_project_file_deletions WHERE project_id=?", (project_id,))

    def record_token_usage(
        self,
        project_id: str,
        task_type: str,
        model: str,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        latency_ms: int = 0,
        key_fingerprint: str = "local",
    ) -> None:
        if total_tokens <= 0:
            total_tokens = prompt_tokens + completion_tokens
        try:
            with self.connect() as db:
                db.execute(
                    """
                    INSERT INTO token_usages (id, project_id, task_type, model, prompt_tokens, completion_tokens, total_tokens, latency_ms, key_fingerprint, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (new_id(), project_id, task_type, model, prompt_tokens, completion_tokens, total_tokens, latency_ms, key_fingerprint, utc_now()),
                )
        except Exception:
            pass

    def get_token_stats(self, project_id: str | None = None) -> dict[str, Any]:
        with self.connect() as db:
            if project_id:
                cursor = db.execute(
                    """
                    SELECT
                        COUNT(*) as call_count,
                        COALESCE(SUM(prompt_tokens), 0) as total_prompt_tokens,
                        COALESCE(SUM(completion_tokens), 0) as total_completion_tokens,
                        COALESCE(SUM(total_tokens), 0) as grand_total_tokens,
                        COALESCE(AVG(latency_ms), 0) as avg_latency_ms
                    FROM token_usages WHERE project_id = ?
                    """,
                    (project_id,),
                )
                by_task = db.execute(
                    """
                    SELECT task_type, COUNT(*) as count, SUM(total_tokens) as tokens
                    FROM token_usages WHERE project_id = ?
                    GROUP BY task_type
                    """,
                    (project_id,),
                ).fetchall()
                by_model = db.execute(
                    """
                    SELECT model, COUNT(*) as count, SUM(total_tokens) as tokens
                    FROM token_usages WHERE project_id = ?
                    GROUP BY model
                    """,
                    (project_id,),
                ).fetchall()
            else:
                cursor = db.execute(
                    """
                    SELECT
                        COUNT(*) as call_count,
                        COALESCE(SUM(prompt_tokens), 0) as total_prompt_tokens,
                        COALESCE(SUM(completion_tokens), 0) as total_completion_tokens,
                        COALESCE(SUM(total_tokens), 0) as grand_total_tokens,
                        COALESCE(AVG(latency_ms), 0) as avg_latency_ms
                    FROM token_usages
                    """
                )
                by_task = db.execute(
                    """
                    SELECT task_type, COUNT(*) as count, SUM(total_tokens) as tokens
                    FROM token_usages GROUP BY task_type
                    """
                ).fetchall()
                by_model = db.execute(
                    """
                    SELECT model, COUNT(*) as count, SUM(total_tokens) as tokens
                    FROM token_usages GROUP BY model
                    """
                ).fetchall()
            summary = dict(cursor.fetchone() or {})
            summary["by_task"] = [dict(row) for row in by_task]
            summary["by_model"] = [dict(row) for row in by_model]
            return summary

    def get_detailed_usage_logs(
        self, limit: int = 50, offset: int = 0, project_id: str | None = None
    ) -> list[dict[str, Any]]:
        limit = max(1, min(200, int(limit)))
        offset = max(0, int(offset))
        with self.connect() as db:
            if project_id:
                rows = db.execute(
                    """
                    SELECT u.*, p.title as project_title
                    FROM token_usages u
                    LEFT JOIN projects p ON u.project_id = p.id
                    WHERE u.project_id = ?
                    ORDER BY u.created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (project_id, limit, offset),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT u.*, p.title as project_title
                    FROM token_usages u
                    LEFT JOIN projects p ON u.project_id = p.id
                    ORDER BY u.created_at DESC
                    LIMIT ? OFFSET ?
                    """,
                    (limit, offset),
                ).fetchall()
            return [dict(r) for r in rows]

    def get_user_balance(self, user_id: str, default_credits: int = DEFAULT_INITIAL_CREDITS) -> dict[str, Any]:
        user_id = str(user_id or "default_user").strip()
        now = utc_now()
        with self.connect() as db:
            db.execute(
                "INSERT OR IGNORE INTO user_balances (user_id, credits, total_consumed, updated_at) VALUES (?, ?, 0, ?)",
                (user_id, default_credits, now),
            )
            row = db.execute("SELECT * FROM user_balances WHERE user_id = ?", (user_id,)).fetchone()
            return dict(row)

    def deduct_credits(
        self, user_id: str, cost: int, model: str, action: str = "chat", project_id: str = ""
    ) -> dict[str, Any]:
        user_id = str(user_id or "default_user").strip()
        cost = max(0, int(cost))
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM user_balances WHERE user_id = ?", (user_id,)).fetchone()
            if row is None:
                credits = DEFAULT_INITIAL_CREDITS
                consumed = 0
            else:
                credits = row["credits"]
                consumed = row["total_consumed"]

            if credits < cost:
                raise ValueError(f"积分余额不足（当前剩余 {credits} 点，本次需要 {cost} 点）。请充值积分或使用自带 API Key。")

            new_balance = credits - cost
            new_consumed = consumed + cost
            db.execute(
                """
                INSERT INTO user_balances (user_id, credits, total_consumed, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    credits = excluded.credits,
                    total_consumed = excluded.total_consumed,
                    updated_at = excluded.updated_at
                """,
                (user_id, new_balance, new_consumed, now),
            )
            tx_id = new_id()
            db.execute(
                """
                INSERT INTO credit_transactions (id, user_id, amount, balance_after, model, action, project_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tx_id, user_id, -cost, new_balance, model, action, project_id, now),
            )
            return {"user_id": user_id, "credits": new_balance, "total_consumed": new_consumed, "deducted": cost}

    def add_credits(
        self, user_id: str, amount: int, action: str = "recharge", model: str = "system", project_id: str = ""
    ) -> dict[str, Any]:
        user_id = str(user_id or "default_user").strip()
        amount = max(0, int(amount))
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM user_balances WHERE user_id = ?", (user_id,)).fetchone()
            credits = (row["credits"] if row else DEFAULT_INITIAL_CREDITS) + amount
            consumed = row["total_consumed"] if row else 0
            db.execute(
                """
                INSERT INTO user_balances (user_id, credits, total_consumed, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    credits = excluded.credits,
                    updated_at = excluded.updated_at
                """,
                (user_id, credits, consumed, now),
            )
            tx_id = new_id()
            db.execute(
                """
                INSERT INTO credit_transactions (id, user_id, amount, balance_after, model, action, project_id, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (tx_id, user_id, amount, credits, model, action, project_id, now),
            )
            return {"user_id": user_id, "credits": credits, "added": amount}

    def get_credit_transactions(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        user_id = str(user_id or "default_user").strip()
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT * FROM credit_transactions
                WHERE user_id = ?
                ORDER BY created_at DESC
                LIMIT ?
                """,
                (user_id, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def create_order(
        self, user_id: str, plan_id: str, amount_cny: float, credits_added: int, pay_type: str = "alipay"
    ) -> dict[str, Any]:
        order_id = "ORD" + new_id()[:16].upper()
        now = utc_now()
        with self.connect() as db:
            db.execute(
                """
                INSERT INTO orders (order_id, user_id, plan_id, amount_cny, credits_added, pay_type, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?)
                """,
                (order_id, user_id, plan_id, float(amount_cny), int(credits_added), pay_type, now),
            )
            return {
                "order_id": order_id,
                "user_id": user_id,
                "plan_id": plan_id,
                "amount_cny": amount_cny,
                "credits_added": credits_added,
                "pay_type": pay_type,
                "status": "pending",
                "created_at": now,
            }

    def get_order(self, order_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            return dict(row) if row else None

    def complete_order(self, order_id: str, trade_no: str = "") -> dict[str, Any] | None:
        """Verified gateway callbacks only. Payment and credit grant commit together."""
        if not trade_no:
            raise ValueError("支付平台交易号不能为空")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
            if not row:
                return None
            if row["status"] == "paid":
                if row["trade_no"] != trade_no:
                    raise ValueError("已支付订单的交易号不匹配")
                return dict(row)
            if row["status"] != "pending":
                raise ValueError("订单状态不允许入账")
            balance = db.execute(
                "SELECT credits, total_consumed FROM user_balances WHERE user_id = ?",
                (row["user_id"],),
            ).fetchone()
            credits = (balance["credits"] if balance else 0) + row["credits_added"]
            consumed = balance["total_consumed"] if balance else 0
            db.execute(
                "UPDATE orders SET status = 'paid', trade_no = ?, paid_at = ? WHERE order_id = ? AND status = 'pending'",
                (trade_no, now, order_id),
            )
            db.execute(
                """
                INSERT INTO user_balances(user_id, credits, total_consumed, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET credits = excluded.credits, updated_at = excluded.updated_at
                """,
                (row["user_id"], credits, consumed, now),
            )
            db.execute(
                """
                INSERT INTO credit_transactions(id, user_id, amount, balance_after, model, action, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_id(), row["user_id"], row["credits_added"], credits,
                    row["pay_type"], f"order_payment:{order_id}", now,
                ),
            )
            return dict(db.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone())

    def create_recharge_code(self, credits: int, plan_id: str = "") -> str:
        from server.proposal.payment import generate_recharge_code
        code = generate_recharge_code()
        now = utc_now()
        with self.connect() as db:
            db.execute(
                "INSERT INTO recharge_codes (code, credits, plan_id, status, created_at) VALUES (?, ?, ?, 'active', ?)",
                (code, int(credits), plan_id, now),
            )
        return code

    def redeem_recharge_code(self, user_id: str, code: str) -> dict[str, Any]:
        code = str(code).strip().upper()
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM recharge_codes WHERE code = ?", (code,)).fetchone()
            if not row:
                raise ValueError("卡密无效或不存在。")
            if row["status"] != "active":
                raise ValueError("该卡密已被使用或已失效。")
            db.execute(
                "UPDATE recharge_codes SET status = 'used', used_by = ?, used_at = ? WHERE code = ?",
                (user_id, now, code),
            )
            credits = row["credits"]
            balance = db.execute(
                "SELECT credits, total_consumed FROM user_balances WHERE user_id = ?", (user_id,)
            ).fetchone()
            new_balance = (balance["credits"] if balance else DEFAULT_INITIAL_CREDITS) + credits
            db.execute(
                """
                INSERT INTO user_balances(user_id, credits, total_consumed, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET credits = excluded.credits, updated_at = excluded.updated_at
                """,
                (user_id, new_balance, balance["total_consumed"] if balance else 0, now),
            )
            db.execute(
                """
                INSERT INTO credit_transactions(id, user_id, amount, balance_after, model, action, created_at)
                VALUES (?, ?, ?, ?, 'code', ?, ?)
                """,
                (new_id(), user_id, credits, new_balance, f"redeem_code:{code}", now),
            )
            return {"code": code, "credits_added": credits, "balance": new_balance}

    def get_profit_summary(self) -> dict[str, Any]:
        from server.proposal.payment import calculate_profit_share
        with self.connect() as db:
            row_rev = db.execute("SELECT COALESCE(SUM(amount_cny), 0) as total FROM orders WHERE status = 'paid'").fetchone()
            gross = float(row_rev["total"]) if row_rev else 0.0
            row_tok = db.execute(
                "SELECT COALESCE(SUM(prompt_tokens), 0) as p, COALESCE(SUM(completion_tokens), 0) as c FROM token_usages"
            ).fetchone()
            p = int(row_tok["p"]) if row_tok else 0
            c = int(row_tok["c"]) if row_tok else 0
            order_count = db.execute("SELECT COUNT(*) as c FROM orders WHERE status = 'paid'").fetchone()["c"]
        summary = calculate_profit_share(gross_revenue=gross, total_prompt_tokens=p, total_completion_tokens=c)
        summary["paid_orders_count"] = order_count
        return summary

    def grant_workbench_payment_credits(
        self, user_id: str, event_id: str, amount_micro_cny: int
    ) -> dict[str, Any]:
        """Grant credits from one verified payment event exactly once."""
        user_id = str(user_id or "").strip()
        event_id = str(event_id or "").strip()
        amount_micro_cny = int(amount_micro_cny)
        if not user_id or not event_id or amount_micro_cny <= 0:
            raise ValueError("付款入账参数无效。")

        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                """
                SELECT balance_after_micro_cny FROM workbench_credit_transactions
                WHERE kind = 'payment_credit' AND reference_id = ?
                """,
                (event_id,),
            ).fetchone()
            if existing:
                existing_user = db.execute(
                    """
                    SELECT user_id FROM workbench_credit_transactions
                    WHERE kind = 'payment_credit' AND reference_id = ?
                    """,
                    (event_id,),
                ).fetchone()["user_id"]
                if str(existing_user) != user_id:
                    raise ValueError("付款事件已关联到其他工作台账户。")
                balance = db.execute(
                    "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id = ?",
                    (user_id,),
                ).fetchone()
                return {
                    "duplicate": True,
                    "balance_micro_cny": int(balance["balance_micro_cny"]) if balance else 0,
                    "credited_micro_cny": amount_micro_cny,
                }

            db.execute(
                """
                INSERT OR IGNORE INTO workbench_credit_wallets
                    (user_id, balance_micro_cny, total_credited_micro_cny,
                     total_spent_micro_cny, created_at, updated_at)
                VALUES (?, 0, 0, 0, ?, ?)
                """,
                (user_id, now, now),
            )
            db.execute(
                """
                UPDATE workbench_credit_wallets
                SET balance_micro_cny = balance_micro_cny + ?,
                    total_credited_micro_cny = total_credited_micro_cny + ?,
                    updated_at = ?
                WHERE user_id = ?
                """,
                (amount_micro_cny, amount_micro_cny, now, user_id),
            )
            balance = db.execute(
                "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id = ?",
                (user_id,),
            ).fetchone()["balance_micro_cny"]
            db.execute(
                """
                INSERT INTO workbench_credit_transactions
                    (id, user_id, delta_micro_cny, balance_after_micro_cny,
                     kind, reference_id, created_at)
                VALUES (?, ?, ?, ?, 'payment_credit', ?, ?)
                """,
                (new_id(), user_id, amount_micro_cny, balance, event_id, now),
            )
            return {
                "duplicate": False,
                "balance_micro_cny": int(balance),
                "credited_micro_cny": amount_micro_cny,
            }

    def get_workbench_credit_balance(self, user_id: str) -> dict[str, Any]:
        user_id = str(user_id or "").strip()
        now = utc_now()
        with self.connect() as db:
            db.execute(
                """
                INSERT OR IGNORE INTO workbench_credit_wallets
                    (user_id, balance_micro_cny, total_credited_micro_cny, total_spent_micro_cny, free_chat_count, created_at, updated_at)
                VALUES (?, 0, 0, 0, 3, ?, ?)
                """,
                (user_id, now, now),
            )
            row = db.execute(
                "SELECT * FROM workbench_credit_wallets WHERE user_id = ?", (user_id,)
            ).fetchone()
            return normalize_trial_wallet(dict(row))

    def consume_free_chat(self, user_id: str) -> int:
        user_id = str(user_id or "").strip()
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT OR IGNORE INTO workbench_credit_wallets
                    (user_id, balance_micro_cny, total_credited_micro_cny, total_spent_micro_cny, free_chat_count, created_at, updated_at)
                VALUES (?, 0, 0, 0, 3, ?, ?)
                """,
                (user_id, now, now),
            )
            row = db.execute(
                "SELECT * FROM workbench_credit_wallets WHERE user_id = ?", (user_id,)
            ).fetchone()
            current = normalize_trial_wallet(dict(row))["free_chat_count"] if row else 0
            if current <= 0:
                return -1
            remaining = current - 1
            db.execute(
                "UPDATE workbench_credit_wallets SET free_chat_count = ?, updated_at = ? WHERE user_id = ?",
                (remaining, now, user_id),
            )
            return remaining

    def refund_free_chat(self, user_id: str) -> int:
        user_id = str(user_id or "").strip()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            return self.refund_free_chat_in(db, user_id)

    @staticmethod
    def refund_free_chat_in(db, user_id: str) -> int:
        row = db.execute("SELECT * FROM workbench_credit_wallets WHERE user_id=?", (user_id,)).fetchone()
        if not row or not normalize_trial_wallet(dict(row))["trial_eligible"]:
            return 0
        row = db.execute(
            "UPDATE workbench_credit_wallets SET free_chat_count=MIN(3,free_chat_count+1), updated_at=? "
            "WHERE user_id=? RETURNING free_chat_count", (utc_now(), user_id),
        ).fetchone()
        return int(row["free_chat_count"])

    def get_workbench_credit_transactions(self, user_id: str, limit: int = 30) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """
                SELECT * FROM workbench_credit_transactions
                WHERE user_id = ? ORDER BY created_at DESC LIMIT ?
                """,
                (str(user_id), max(1, min(100, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def record_workbench_interaction(
        self, user_id: str, project_id: str, request_id: str, model: str,
        *, input_text: str = "", output_text: str = "", status: str = "started",
        error_code: str | None = None,
    ) -> None:
        if status not in {"started", "completed", "failed", "unknown"}:
            raise ValueError("无效的模型调用状态。")
        if len(input_text) > 200000 or len(output_text) > 200000:
            raise ValueError("模型对话记录过长。")
        now = utc_now()
        with self.connect() as db:
            db.execute(
                """INSERT INTO workbench_model_interactions
                   (request_id,user_id,project_id,model,input_text,output_text,status,error_code,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(request_id) DO UPDATE SET
                     input_text=CASE WHEN excluded.input_text<>'' THEN excluded.input_text ELSE input_text END,
                     output_text=CASE WHEN excluded.output_text<>'' THEN excluded.output_text ELSE output_text END,
                     status=excluded.status,error_code=excluded.error_code,updated_at=excluded.updated_at
                   WHERE user_id=excluded.user_id AND project_id=excluded.project_id AND model=excluded.model""",
                (request_id,user_id,project_id,model,input_text,output_text,status,error_code,now,now),
            )

    def list_workbench_interactions(self, project_id: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT request_id,model,input_text,output_text,status,error_code,created_at,updated_at
                   FROM workbench_model_interactions WHERE project_id=?
                   ORDER BY created_at DESC LIMIT ?""",
                (project_id, max(1, min(int(limit), 100))),
            ).fetchall()
        return [dict(row) for row in rows]

    def import_workbench_voucher_drafts(
        self, batch_id: str, entries: list[tuple[bytes, int]]
    ) -> int:
        """Local admin/test import only; never expose this through a public route."""
        if not batch_id or not entries:
            raise ValueError("卡密批次不能为空。")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            for digest, face_value_micro_cny in entries:
                if len(digest) != 32 or face_value_micro_cny <= 0:
                    raise ValueError("卡密面值或摘要无效。")
                db.execute(
                    """
                    INSERT INTO workbench_vouchers
                        (id,batch_id,code_hash,face_value_micro_cny,status,created_at,updated_at)
                    VALUES (?,?,?,?,'draft',?,?)
                    """,
                    (new_id(), batch_id, digest, face_value_micro_cny, now, now),
                )
        return len(entries)

    def activate_workbench_voucher_batch(self, batch_id: str) -> int:
        """Explicit local admin/test activation; callers must verify shop funding."""
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            result = db.execute(
                """
                UPDATE workbench_vouchers SET status='active', updated_at=?
                WHERE batch_id=? AND status='draft' AND provider_code_ciphertext IS NOT NULL
                """,
                (utc_now(), batch_id),
            )
            return result.rowcount

    def pair_workbench_voucher(self, code_hash: bytes, provider_code_ciphertext: bytes) -> None:
        if len(code_hash) != 32 or len(provider_code_ciphertext) < 29:
            raise ValueError("卡密配对数据无效。")
        with self.connect() as db:
            cur = db.execute(
                """UPDATE workbench_vouchers SET provider_code_ciphertext=?,updated_at=?
                   WHERE code_hash=? AND status='draft' AND provider_code_ciphertext IS NULL""",
                (provider_code_ciphertext, utc_now(), code_hash),
            )
            if cur.rowcount != 1:
                raise ValueError("卡密不存在、已配对或不再是草稿。")

    def lookup_paired_voucher(self, code_hash: bytes) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                """SELECT id,status,face_value_micro_cny,redeemed_by,provider_code_ciphertext
                   FROM workbench_vouchers WHERE code_hash=?""", (code_hash,),
            ).fetchone()
            if not row or row["status"] not in {"active", "redeemed"} or not row["provider_code_ciphertext"]:
                raise ValueError("工作台卡密无效或尚未启用。")
            return dict(row)

    def complete_paired_voucher(
        self, intent_id: str, face_value_micro_cny: int, provider_user_id: int
    ) -> dict[str, Any]:
        """Local equivalent of the atomic Supabase wrapper."""
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            intent = db.execute(
                "SELECT * FROM workbench_card_redemptions WHERE id=?", (intent_id,),
            ).fetchone()
            if not intent:
                raise ValueError("兑换请求不存在。")
            voucher = db.execute(
                "SELECT * FROM workbench_vouchers WHERE code_hash=?", (intent["code_hash"],),
            ).fetchone()
            if (
                not voucher or not voucher["provider_code_ciphertext"]
                or voucher["face_value_micro_cny"] != face_value_micro_cny
                or voucher["status"] not in {"active", "redeemed"}
                or (voucher["status"] == "redeemed" and voucher["redeemed_by"] != intent["user_id"])
                or not provider_user_id
            ):
                raise ValueError("卡密与上游面值或账户不匹配。")
            wallet = db.execute(
                "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id=?",
                (intent["user_id"],),
            ).fetchone()
            balance = wallet["balance_micro_cny"] if wallet else 0
            if intent["status"] == "credited":
                return {"duplicate": True, "balance_micro_cny": balance}
            if intent["status"] not in {"pending", "needs_review"}:
                raise ValueError("兑换请求已关闭。")
            balance += face_value_micro_cny
            db.execute(
                """INSERT INTO workbench_credit_wallets
                   (user_id,balance_micro_cny,total_credited_micro_cny,total_spent_micro_cny,created_at,updated_at)
                   VALUES (?,?,?,0,?,?)
                   ON CONFLICT(user_id) DO UPDATE SET
                   balance_micro_cny=balance_micro_cny+excluded.balance_micro_cny,
                   total_credited_micro_cny=total_credited_micro_cny+excluded.total_credited_micro_cny,
                   updated_at=excluded.updated_at""",
                (intent["user_id"], face_value_micro_cny, face_value_micro_cny, now, now),
            )
            tx_id = new_id()
            db.execute(
                """INSERT INTO workbench_credit_transactions
                   (id,user_id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,created_at)
                   VALUES (?,?,?,?,'card_redeem',?,?)""",
                (tx_id, intent["user_id"], face_value_micro_cny, balance, intent_id, now),
            )
            db.execute(
                """UPDATE workbench_card_redemptions
                   SET status='credited',face_value_micro_cny=?,provider_user_id=?,
                       transaction_id=?,code_ciphertext=NULL,updated_at=? WHERE id=?""",
                (face_value_micro_cny, provider_user_id, tx_id, now, intent_id),
            )
            db.execute(
                """UPDATE workbench_vouchers
                   SET status='redeemed',redeemed_by=?,redeemed_at=?,
                       transaction_id=?,updated_at=? WHERE id=?""",
                (intent["user_id"], now, tx_id, now, voucher["id"]),
            )
            return {"duplicate": False, "balance_micro_cny": balance}

    def redeem_workbench_voucher(self, user_id: str, code: str) -> dict[str, Any]:
        digest = workbench_voucher_digest(code)
        user_id = str(user_id or "").strip()
        if not user_id:
            raise ValueError("需要先登录才能兑换卡密。")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            voucher = db.execute(
                "SELECT * FROM workbench_vouchers WHERE code_hash = ?", (digest,)
            ).fetchone()
            if not voucher:
                raise ValueError("卡密无效。")
            if voucher["status"] == "redeemed":
                if voucher["redeemed_by"] != user_id:
                    raise ValueError("卡密已被兑换。")
                wallet = db.execute(
                    "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id=?",
                    (user_id,),
                ).fetchone()
                return {
                    "duplicate": True,
                    "credited_micro_cny": voucher["face_value_micro_cny"],
                    "balance_micro_cny": wallet["balance_micro_cny"] if wallet else 0,
                }
            if voucher["status"] != "active":
                raise ValueError("卡密尚未启用。")
            db.execute(
                """
                INSERT OR IGNORE INTO workbench_credit_wallets
                    (user_id,balance_micro_cny,total_credited_micro_cny,
                     total_spent_micro_cny,created_at,updated_at)
                VALUES (?,0,0,0,?,?)
                """,
                (user_id, now, now),
            )
            db.execute(
                """
                UPDATE workbench_credit_wallets
                SET balance_micro_cny=balance_micro_cny+?,
                    total_credited_micro_cny=total_credited_micro_cny+?,
                    updated_at=?
                WHERE user_id=?
                """,
                (voucher["face_value_micro_cny"], voucher["face_value_micro_cny"], now, user_id),
            )
            balance = db.execute(
                "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id=?",
                (user_id,),
            ).fetchone()["balance_micro_cny"]
            transaction_id = new_id()
            db.execute(
                """
                INSERT INTO workbench_credit_transactions
                    (id,user_id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,created_at)
                VALUES (?,?,?,?,'card_redeem',?,?)
                """,
                (
                    transaction_id, user_id, voucher["face_value_micro_cny"],
                    balance, voucher["id"], now,
                ),
            )
            db.execute(
                """
                UPDATE workbench_vouchers
                SET status='redeemed',redeemed_by=?,redeemed_at=?,transaction_id=?,updated_at=?
                WHERE id=? AND status='active'
                """,
                (user_id, now, transaction_id, now, voucher["id"]),
            )
            return {
                "duplicate": False,
                "credited_micro_cny": voucher["face_value_micro_cny"],
                "balance_micro_cny": balance,
            }

    def find_workbench_card_redemption(self, user_id: str, code_hash: bytes) -> dict[str, Any]:
        with self.connect() as db:
            row = db.execute(
                "SELECT id, status, safe_message FROM workbench_card_redemptions "
                "WHERE user_id = ? AND code_hash = ?", (user_id, code_hash),
            ).fetchone()
        return {**dict(row), "duplicate": True} if row else {}

    def begin_workbench_card_redemption(
        self, user_id: str, code_hash: bytes, code_ciphertext: bytes
    ) -> dict[str, Any]:
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT * FROM workbench_card_redemptions WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            if existing:
                if existing["user_id"] != user_id:
                    raise ValueError("此卡密已由其他工作台账户提交。")
                result = dict(existing)
                result["duplicate"] = True
                return result

            cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(timespec="seconds")
            recent_count = db.execute(
                """
                SELECT COUNT(*) FROM workbench_card_redemptions
                WHERE user_id = ? AND created_at >= ?
                """,
                (user_id, cutoff),
            ).fetchone()[0]
            if recent_count >= 10:
                raise CreditRateLimitError("卡密兑换过于频繁，请一小时后再试。")

            inserted = db.execute(
                """
                INSERT OR IGNORE INTO workbench_card_redemptions
                    (id, user_id, code_hash, code_ciphertext, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, 'pending', ?, ?)
                """,
                (new_id(), user_id, code_hash, code_ciphertext, now, now),
            ).rowcount
            row = db.execute(
                "SELECT * FROM workbench_card_redemptions WHERE code_hash = ?", (code_hash,)
            ).fetchone()
            if row["user_id"] != user_id:
                raise ValueError("此卡密已由其他工作台账户提交。")
            result = dict(row)
            result["duplicate"] = inserted == 0
            return result

    def get_workbench_redemption_intent(self, intent_id: str, user_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM workbench_card_redemptions WHERE id = ? AND user_id = ?",
                (intent_id, user_id),
            ).fetchone()
            return dict(row) if row else None

    def complete_workbench_card_redemption(
        self, intent_id: str, face_value_micro_cny: int, provider_user_id: int | None = None
    ) -> dict[str, Any]:
        if face_value_micro_cny <= 0:
            raise ValueError("卡密面值无效。")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            intent = db.execute(
                "SELECT * FROM workbench_card_redemptions WHERE id = ?", (intent_id,)
            ).fetchone()
            if not intent:
                raise ValueError("找不到卡密兑换请求。")
            wallet = db.execute(
                "SELECT * FROM workbench_credit_wallets WHERE user_id = ?", (intent["user_id"],)
            ).fetchone()
            balance = wallet["balance_micro_cny"] if wallet else 0
            if intent["status"] == "credited":
                return {"status": "credited", "duplicate": True, "balance_micro_cny": balance}
            if intent["status"] not in {"pending", "needs_review"}:
                raise ValueError("此卡密兑换请求已关闭。")
            balance += face_value_micro_cny
            db.execute(
                """
                INSERT INTO workbench_credit_wallets
                    (user_id, balance_micro_cny, total_credited_micro_cny, total_spent_micro_cny, created_at, updated_at)
                VALUES (?, ?, ?, 0, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    balance_micro_cny = excluded.balance_micro_cny,
                    total_credited_micro_cny = workbench_credit_wallets.total_credited_micro_cny + excluded.total_credited_micro_cny,
                    updated_at = excluded.updated_at
                """,
                (intent["user_id"], balance, face_value_micro_cny, now, now),
            )
            tx_id = new_id()
            db.execute(
                """
                INSERT INTO workbench_credit_transactions
                    (id, user_id, delta_micro_cny, balance_after_micro_cny, kind, reference_id, created_at)
                VALUES (?, ?, ?, ?, 'card_redeem', ?, ?)
                """,
                (tx_id, intent["user_id"], face_value_micro_cny, balance, intent_id, now),
            )
            db.execute(
                """
                UPDATE workbench_card_redemptions
                SET status='credited', face_value_micro_cny=?, provider_user_id=?,
                    transaction_id=?, code_ciphertext=NULL, safe_message='', updated_at=?
                WHERE id=?
                """,
                (face_value_micro_cny, provider_user_id, tx_id, now, intent_id),
            )
            return {"status": "credited", "duplicate": False, "balance_micro_cny": balance}

    def set_workbench_card_redemption_status(
        self, intent_id: str, status: str, safe_message: str
    ) -> None:
        if status not in {"pending", "rejected", "needs_review"}:
            raise ValueError("invalid redemption state")
        with self.connect() as db:
            cur = db.execute(
                """
                UPDATE workbench_card_redemptions
                SET status=?, safe_message=?, code_ciphertext=CASE WHEN ?='rejected' THEN NULL ELSE code_ciphertext END,
                    updated_at=?
                WHERE id=? AND status <> 'credited'
                """,
                (status, safe_message[:240], status, utc_now(), intent_id),
            )
            if cur.rowcount != 1:
                raise ValueError("兑换请求不存在或已完成。")

    def reserve_workbench_usage(
        self, user_id: str, request_id: str, model: str, reserve_micro_cny: int, api_key_id: int | None = None
    ) -> dict[str, Any]:
        if reserve_micro_cny <= 0:
            raise ValueError("本次预留金额无效。")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            prior = db.execute(
                "SELECT * FROM workbench_usage_events WHERE request_id = ?", (request_id,)
            ).fetchone()
            if prior:
                if prior["user_id"] != user_id:
                    raise ValueError("请求标识已由其他用户使用。")
                return {"status": prior["status"], "duplicate": True}
            # Pending reconciliation is not an account-wide execution lock.
            # BEGIN IMMEDIATE and the balance check below still prevent
            # concurrent reservations from spending the same available funds.
            wallet = db.execute(
                "SELECT balance_micro_cny FROM workbench_credit_wallets WHERE user_id = ?", (user_id,)
            ).fetchone()
            balance = wallet["balance_micro_cny"] if wallet else 0
            if balance < reserve_micro_cny:
                raise InsufficientCreditsError("积分不足。请兑换卡密或切换自带 API Key。")
            balance -= reserve_micro_cny
            db.execute(
                "UPDATE workbench_credit_wallets SET balance_micro_cny=?, updated_at=? WHERE user_id=?",
                (balance, now, user_id),
            )
            db.execute(
                """
                INSERT INTO workbench_usage_events
                    (id,user_id,request_id,api_key_id,model,reserved_micro_cny,status,created_at)
                VALUES (?,?,?,?,?,?,'reserved',?)
                """,
                (new_id(), user_id, request_id, api_key_id, model, reserve_micro_cny, now),
            )
            db.execute(
                """
                INSERT INTO workbench_credit_transactions
                    (id,user_id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,model,request_id,created_at)
                VALUES (?,?,?,?,'usage_reserve',?,?,?,?)
                """,
                (new_id(), user_id, -reserve_micro_cny, balance, request_id, model, request_id, now),
            )
            return {"status": "reserved", "duplicate": False, "balance_micro_cny": balance}

    def capture_direct_receipt(self, user_id, request_id, amount, provider_id, review_only):
        if not re.fullmatch(r"deepseek_[A-Za-z0-9_-]{1,100}", provider_id):
            raise ValueError("无效的官方回执。")
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute(
                """SELECT status,actual_micro_cny,provider_request_id FROM workbench_usage_events
                   WHERE request_id=? AND user_id=? AND direct_fallback=1 AND api_key_id IS NULL
                   AND model='deepseek-v4-flash'""", (request_id, user_id),
            ).fetchone()
            if event is None:
                raise PermissionError("找不到本人直连预留。")
            if event["status"] != "reserved" and (
                event["status"] not in {"settled", "needs_review"}
                or (event["actual_micro_cny"], event["provider_request_id"]) != (amount, provider_id)
            ):
                return "conflict"
            db.execute(
                """INSERT INTO workbench_direct_receipts
                   (request_id,provider_id,actual_micro_cny,review_only) VALUES (?,?,?,?)
                   ON CONFLICT DO NOTHING""", (request_id, provider_id, amount, review_only),
            )
            saved = db.execute(
                "SELECT provider_id,actual_micro_cny,review_only FROM workbench_direct_receipts WHERE request_id=?",
                (request_id,),
            ).fetchone()
            return "saved" if saved and tuple(saved) == (provider_id, amount, review_only) else "conflict"

    def replay_direct_receipts(self, user_id, limit=20):
        with self.connect() as db:
            rows = db.execute(
                """SELECT d.request_id,d.actual_micro_cny,d.provider_id FROM workbench_direct_receipts d
                   JOIN workbench_usage_events e USING(request_id)
                   WHERE e.user_id=? AND e.status='reserved' AND d.review_only=0
                   ORDER BY e.created_at LIMIT ?""", (user_id, max(1, min(limit, 20))),
            ).fetchall()
        for row in rows:
            try:
                self.settle_workbench_usage(*row)
            except (RuntimeError, ValueError, sqlite3.Error):
                logging.getLogger(__name__).warning("Local direct receipt pending request_id=%s", row["request_id"])

    def switch_workbench_to_direct(self, user_id, request_id, key_id):
        with self.connect() as db:
            return db.execute(
                """UPDATE workbench_usage_events SET api_key_id=NULL,direct_fallback=1
                   WHERE user_id=? AND request_id=? AND api_key_id=? AND api_key_id>0
                   AND model='deepseek-v4-flash' AND status='reserved' AND direct_fallback=0""",
                (user_id, request_id, key_id),
            ).rowcount == 1

    def settle_workbench_usage(
        self, request_id: str, actual_micro_cny: int, provider_request_id: str = ""
    ) -> dict[str, Any]:
        if actual_micro_cny < 0:
            raise ValueError("模型实际费用无效。")
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute(
                "SELECT * FROM workbench_usage_events WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not event:
                raise ValueError("找不到模型用量预留。")
            wallet = db.execute(
                "SELECT * FROM workbench_credit_wallets WHERE user_id = ?", (event["user_id"],)
            ).fetchone()
            balance = wallet["balance_micro_cny"] if wallet else 0
            if event["status"] == "settled":
                return {"status": "settled", "duplicate": True, "balance_micro_cny": balance}
            if event["status"] != "reserved":
                raise ValueError("模型用量状态需人工核对。")
            if event["direct_fallback"] and not re.fullmatch(r"deepseek_[A-Za-z0-9_-]{1,100}", provider_request_id or ""):
                raise ValueError("此请求仅接受 DeepSeek 官方用量回执。")
            if actual_micro_cny > event["reserved_micro_cny"]:
                db.execute(
                    """
                    UPDATE workbench_usage_events SET status='needs_review',
                        actual_micro_cny=?, provider_request_id=? WHERE id=?
                    """,
                    (actual_micro_cny, provider_request_id, event["id"]),
                )
                return {"status": "needs_review", "balance_micro_cny": balance}
            refund = event["reserved_micro_cny"] - actual_micro_cny
            balance += refund
            db.execute(
                """
                UPDATE workbench_credit_wallets
                SET balance_micro_cny=?, total_spent_micro_cny=total_spent_micro_cny+?, updated_at=?
                WHERE user_id=?
                """,
                (balance, actual_micro_cny, now, event["user_id"]),
            )
            if refund:
                db.execute(
                    """
                    INSERT INTO workbench_credit_transactions
                        (id,user_id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,model,request_id,created_at)
                    VALUES (?,?,?,?,'usage_settle',?,?,?,?)
                    """,
                    (new_id(), event["user_id"], refund, balance, request_id, event["model"], request_id, now),
                )
            db.execute(
                """
                UPDATE workbench_usage_events SET status='settled', actual_micro_cny=?,
                    provider_request_id=?, settled_at=? WHERE id=?
                """,
                (actual_micro_cny, provider_request_id, now, event["id"]),
            )
            return {"status": "settled", "duplicate": False, "balance_micro_cny": balance}

    def pending_workbench_usage(self, user_id: str, limit: int = 20) -> list[dict[str, Any]]:
        with self.connect() as db:
            rows = db.execute(
                """SELECT request_id,model,api_key_id FROM workbench_usage_events
                   WHERE user_id=? AND status='reserved' ORDER BY created_at LIMIT ?""",
                (user_id, max(1, min(limit, 20))),
            ).fetchall()
            return [dict(row) for row in rows]

    def get_workbench_usage_event(self, request_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                "SELECT request_id,model,reserved_micro_cny FROM workbench_usage_events WHERE request_id = ?",
                (request_id,),
            ).fetchone()
            return dict(row) if row else None

    def refund_workbench_usage(self, request_id: str, reason: str = "provider_error") -> dict[str, Any]:
        now = utc_now()
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            event = db.execute(
                "SELECT * FROM workbench_usage_events WHERE request_id = ?", (request_id,)
            ).fetchone()
            if not event:
                raise ValueError("找不到模型用量预留。")
            wallet = db.execute(
                "SELECT * FROM workbench_credit_wallets WHERE user_id = ?", (event["user_id"],)
            ).fetchone()
            balance = wallet["balance_micro_cny"] if wallet else 0
            if event["status"] == "refunded":
                return {"status": "refunded", "duplicate": True, "balance_micro_cny": balance}
            if event["status"] != "reserved":
                raise ValueError("该模型用量不能退款，需人工核对。")
            balance += event["reserved_micro_cny"]
            db.execute(
                """
                UPDATE workbench_credit_wallets
                SET balance_micro_cny=?, updated_at=? WHERE user_id=?
                """,
                (balance, now, event["user_id"]),
            )
            db.execute(
                """
                INSERT INTO workbench_credit_transactions
                    (id,user_id,delta_micro_cny,balance_after_micro_cny,kind,reference_id,model,request_id,created_at)
                VALUES (?,?,?,?,'usage_refund',?,?,?,?)
                """,
                (
                    new_id(), event["user_id"], event["reserved_micro_cny"], balance,
                    request_id, event["model"], request_id, now,
                ),
            )
            db.execute(
                "UPDATE workbench_usage_events SET status='refunded', settled_at=? WHERE id=?",
                (now, event["id"]),
            )
            return {"status": "refunded", "duplicate": False, "balance_micro_cny": balance}

    # ------------------------------------------------------------------
    # 异步生成任务 (Generation Jobs) 与版本保护
    # ------------------------------------------------------------------

    def create_generation_job(
        self, project_id: str, section_id: str, idempotency_key: str = "", base_version: str = ""
    ) -> dict[str, Any]:
        with self.connect() as db:
            job_id = new_id()
            now = utc_now()
            row = db.execute(
                """INSERT INTO generation_jobs
                (id, project_id, section_id, status, step, attempt, idempotency_key, base_version, result_json, error_message, created_at, updated_at)
                SELECT ?, ?, ?, 'pending', 'queued', 1, ?, ?, '{}', '', ?, ?
                WHERE NOT ? OR EXISTS (SELECT 1 FROM projects WHERE id=?)
                RETURNING *""",
                (job_id, project_id, section_id, idempotency_key or "", base_version or "", now, now,
                 self.require_local_project, project_id),
            ).fetchone()
            if row is None:
                raise ProjectRemovedError("项目已删除")
        job = dict(row)
        job["result"] = self._decode_json(job.pop("result_json"), {})
        return job

    def get_generation_job(self, job_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
        if not row:
            return None
        res = dict(row)
        res["result"] = self._decode_json(res.pop("result_json", "{}"), {})
        return res

    def find_job_by_idempotency_key(self, project_id: str, idempotency_key: str) -> dict[str, Any] | None:
        if not idempotency_key:
            return None
        with self.connect() as db:
            row = db.execute(
                "SELECT * FROM generation_jobs WHERE project_id=? AND idempotency_key=? ORDER BY created_at DESC LIMIT 1",
                (project_id, idempotency_key),
            ).fetchone()
        if not row:
            return None
        res = dict(row)
        res["result"] = self._decode_json(res.pop("result_json", "{}"), {})
        return res

    def find_active_job(self, project_id: str, section_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute(
                """SELECT * FROM generation_jobs
                WHERE project_id=? AND section_id=? AND status IN ('pending', 'running')
                ORDER BY created_at DESC LIMIT 1""",
                (project_id, section_id),
            ).fetchone()
        if not row:
            return None
        res = dict(row)
        res["result"] = self._decode_json(res.pop("result_json", "{}"), {})
        return res

    def update_generation_job(
        self,
        job_id: str,
        status: str,
        step: str | None = None,
        result: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT status FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if not row:
                return None
            cur_status = row["status"]
            # 终态防重入保护：已取消或已终态的任务不能被非对应终态覆盖
            if cur_status == "cancelled" and status != "cancelled":
                return self.get_generation_job(job_id)
            if cur_status in {"completed", "failed"} and status in {"pending", "running"}:
                return self.get_generation_job(job_id)
            updates = ["status=?", "updated_at=?"]
            params: list[Any] = [status, utc_now()]
            if step is not None:
                updates.append("step=?")
                params.append(step)
            if result is not None:
                updates.append("result_json=?")
                params.append(json.dumps(result, ensure_ascii=False))
            if error is not None:
                updates.append("error_message=?")
                params.append(error)
            params.append(job_id)
            where_clauses = ["WHERE id=?"]
            if status != "cancelled":
                where_clauses.append("AND status != 'cancelled'")
            if status in {"pending", "running"}:
                where_clauses.append("AND status NOT IN ('completed', 'failed')")
            db.execute(f"UPDATE generation_jobs SET {', '.join(updates)} {' '.join(where_clauses)}", params)
        return self.get_generation_job(job_id)

    def cancel_generation_job(self, job_id: str) -> bool:
        with self.connect() as db:
            row = db.execute("SELECT status FROM generation_jobs WHERE id=?", (job_id,)).fetchone()
            if not row or row["status"] in {"completed", "failed", "cancelled"}:
                return False
            cursor = db.execute(
                "UPDATE generation_jobs SET status='cancelled', updated_at=? WHERE id=? AND status NOT IN ('completed', 'failed', 'cancelled')",
                (utc_now(), job_id),
            )
            if cursor.rowcount == 0:
                return False
        return True

    def complete_generation_job(
        self, job_id: str, project: dict[str, Any], section_id: str, result: dict[str, Any], *,
        apply: bool = False, save_version: bool = True,
    ) -> None:
        """Serialize cancellation with applying or retaining an async draft."""
        from .materials import MaterialConflict

        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            job = db.execute("""SELECT 1 FROM generation_jobs
                WHERE id=? AND project_id=? AND section_id=? AND status='running'""",
                (job_id, project["id"], section_id)).fetchone()
            if job is None:
                return
            row = db.execute("SELECT * FROM projects WHERE id=?", (project["id"],)).fetchone()
            if row is None:
                raise ProjectRemovedError("项目已删除")
            content = result.get("content", "")
            if apply:
                if row["material_revision"] != project["material_revision"]:
                    raise MaterialConflict("项目已变化，请刷新后重试")
                self._write_project_fields(db, self._project_row(row),
                                           {"sections": {**project["sections"], section_id: content}})
                result = {**result, "material_applied": True, "material_revision": row["material_revision"] + 1}
            if save_version:
                version = self._insert_section_version(
                    db, project["id"], section_id, content,
                    "ai_generated" if apply else "ai_generated_alternative", result.get("review_card"),
                )
                if not apply:
                    result = {**result, "alternative_version_id": version["id"]}
            db.execute("""UPDATE generation_jobs SET status='completed', step='finished',
                result_json=?, updated_at=? WHERE id=?""",
                (json.dumps(result, ensure_ascii=False), utc_now(), job_id))

    def save_section_version(
        self,
        project_id: str,
        section_id: str,
        content: str,
        source: str = "user_edit",
        review_card: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self.connect() as db:
            return self._insert_section_version(db, project_id, section_id, content, source, review_card)

    def _insert_section_version(
        self, db: sqlite3.Connection, project_id: str, section_id: str, content: str,
        source: str, review_card: dict[str, Any] | None,
    ) -> dict[str, Any]:
        version_id = new_id()
        now = utc_now()
        inserted = db.execute(
            """INSERT INTO section_versions
            (id, project_id, section_id, source, content, review_card_json, created_at)
            SELECT ?, ?, ?, ?, ?, ?, ?
            WHERE NOT ? OR EXISTS (SELECT 1 FROM projects WHERE id=?)""",
            (version_id, project_id, section_id, source, content, json.dumps(review_card or {}, ensure_ascii=False),
             now, self.require_local_project, project_id),
        )
        if not inserted.rowcount:
            raise ProjectRemovedError("项目已删除")
        return {
            "id": version_id,
            "project_id": project_id,
            "section_id": section_id,
            "source": source,
            "content": content,
            "review_card": review_card or {},
            "created_at": now,
        }

    def list_section_versions(self, project_id: str, section_id: str, limit: int = 10, *,
                              before: str | None = None, through_second: str | None = None) -> list[dict[str, Any]]:
        conditions = ["project_id=?", "section_id=?"]
        params = [project_id, section_id]
        if before is not None:
            conditions.append("""(replace(substr(created_at,1,19),' ','T'),rowid) < (
                SELECT replace(substr(created_at,1,19),' ','T'),rowid FROM section_versions
                WHERE project_id=? AND section_id=? AND id=?)""")
            params.extend((project_id, section_id, before))
        if through_second is not None:
            # The last item shown came from the cloud; local rows follow cloud rows at an exact tie.
            conditions.append("replace(substr(created_at,1,19),' ','T') <= ?")
            params.append(through_second)
        with self.connect() as db:
            # Older Java receipts use fractional UTC seconds; Python saves have second precision.
            # The insertion order resolves their true order within the same second.
            rows = db.execute(
                f"""SELECT * FROM section_versions WHERE {' AND '.join(conditions)}
                ORDER BY replace(substr(created_at,1,19),' ','T') DESC, rowid DESC LIMIT ?""",
                (*params, max(1, min(limit, 101))),
            ).fetchall()
        return [self._section_version_row(row) for row in rows]

    def _section_version_row(self, row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        created_at = item["created_at"]
        if len(created_at) == 19 and created_at[10] == " ":
            # SQLite datetime('now') in legacy material jobs stored a zone-less UTC value.
            item["created_at"] = created_at.replace(" ", "T") + "+00:00"
        item["review_card"] = self._decode_json(item.pop("review_card_json", "{}"), {})
        return item

    def get_section_version(self, version_id: str) -> dict[str, Any] | None:
        with self.connect() as db:
            row = db.execute("SELECT * FROM section_versions WHERE id=?", (version_id,)).fetchone()
        return self._section_version_row(row) if row else None
