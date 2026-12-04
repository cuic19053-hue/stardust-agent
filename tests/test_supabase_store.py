from __future__ import annotations

import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

ROOT = Path(__file__).resolve().parents[1]
SERVER = ROOT / "server"
for path in (str(SERVER), str(ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from proposal.supabase_store import SupabaseStore, request_identity  # noqa: E402


def test_explicit_revision_uses_atomic_cas_even_for_legacy_type(monkeypatch, tmp_path):
    monkeypatch.delenv("MATERIAL_PIPELINE_ENABLED", raising=False)
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    p = {"id": "a" * 32, "state": {"skill_id": "national-scholarship"},
         "material_revision": 4, "sections": {}, "outline": []}
    monkeypatch.setattr(store, "get_project", lambda _: p)
    calls = []
    monkeypatch.setattr(store, "_project_row", lambda row: row)
    def rest(table, method, payload):
        calls.append((table, method, payload))
        return {"material_revision": 5}
    monkeypatch.setattr(store, "_rest", rest)
    assert store.update_project(p["id"], expected_revision=4, sections={"a": "正文"})["material_revision"] == 5
    assert calls[0][0] == "rpc/material_patch"
    assert calls[0][2]["p_revision"] == 4
    from proposal.materials import MaterialConflict
    with pytest.raises(MaterialConflict):
        store.update_project(p["id"], expected_revision=3, sections={})
    assert len(calls) == 1


def test_switch_to_supported_material_type_uses_atomic_cas(monkeypatch, tmp_path):
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    project = {"id": "a" * 32, "state": {"skill_id": "unknown"},
               "material_revision": 4, "sections": {}, "outline": [], "diagrams": []}
    monkeypatch.setattr(store, "get_project", lambda _: project)
    monkeypatch.setattr(store, "_project_row", lambda row: row)
    calls = []
    def rest(table, method, payload):
        calls.append((table, method, payload))
        return {"material_revision": 5}
    monkeypatch.setattr(store, "_rest", rest)
    store.update_project(project["id"], state={"skill_id": "national-scholarship"})
    assert calls[0][0] == "rpc/material_patch"
    assert calls[0][2]["p_revision"] == 4
    assert "_material_tracking" in calls[0][2]["p_fields"]["state"]


def test_rest_requests_forward_the_current_user_jwt_and_insert_owner(monkeypatch, tmp_path):
    captured = {}
    user_id = "b1d96922-0042-47c5-a1ec-f82c16bf226e"

    def fake_urlopen(request, timeout=0):
        captured["request"] = request
        captured["payload"] = json.loads(request.data.decode())
        return io.BytesIO(
            json.dumps(
                [
                    {
                        "id": "a" * 32,
                        "owner_id": user_id,
                        "title": "测试项目",
                        "level": "",
                        "discipline": "",
                        "school": "",
                        "state_json": {},
                        "outline_json": [],
                        "sections_json": {},
                        "diagrams_json": [],
                        "template_document_id": None,
                        "created_at": "2026-10-09T00:00:00Z",
                        "updated_at": "2026-10-09T00:00:00Z",
                    }
                ]
            ).encode()
        )

    import proposal.supabase_store as module

    monkeypatch.setattr(module, "supabase_urlopen", fake_urlopen)
    store = SupabaseStore("https://example.supabase.co", "sb_publishable_test", tmp_path)
    context = request_identity.set({"user_id": user_id, "access_token": "user-jwt"})
    try:
        result = store.create_project(title="测试项目")
    finally:
        request_identity.reset(context)

    assert captured["request"].get_header("Authorization") == "Bearer user-jwt"
    assert captured["request"].get_header("Apikey") == "sb_publishable_test"
    assert captured["payload"]["owner_id"] == user_id
    assert result["state"] == {}
    assert result["outline"] == []


def test_supabase_store_rejects_calls_without_authenticated_request_context(tmp_path):
    store = SupabaseStore("https://example.supabase.co", "sb_publishable_test", tmp_path)
    with pytest.raises(PermissionError, match="登录"):
        store.list_projects()
    for cursor in ("123", "f" * 32):
        with pytest.raises(PermissionError, match="登录"):
            store.list_section_versions("project", "intro", before=cursor)


def test_generated_file_uses_ascii_storage_key_for_chinese_filename(monkeypatch, tmp_path):
    captured = {}

    def fake_urlopen(request, timeout=0):
        captured["url"] = request.full_url
        captured["body"] = request.data
        captured["upsert"] = request.get_header("X-upsert")
        return io.BytesIO(b"")

    import proposal.supabase_store as module

    monkeypatch.setattr(module, "supabase_urlopen", fake_urlopen)
    store = SupabaseStore("https://example.supabase.co", "sb_publishable_test", tmp_path)
    source = tmp_path / "draft.docx"
    source.write_bytes(b"word document")
    context = request_identity.set(
        {"user_id": "owner-id", "access_token": "user-jwt"}
    )
    try:
        storage_path = store.persist_generated_file(
            "project-id",
            "申报书草稿.docx",
            source,
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    finally:
        request_identity.reset(context)

    assert storage_path == "owner-id/project-id/_generated/generated-docx"
    assert "generated-docx" in captured["url"]
    assert "申报书草稿" not in captured["url"]
    assert captured["body"] == b"word document"
    assert captured["upsert"] == "true"


def test_cloud_upload_storage_path_must_match_user_and_project(tmp_path):
    store = SupabaseStore("https://example.supabase.co", "sb_publishable_test", tmp_path)
    context = request_identity.set(
        {"user_id": "owner-id", "access_token": "user-jwt"}
    )
    try:
        with pytest.raises(PermissionError, match="不匹配"):
            store.register_document(
                project_id="project-id",
                document_id="document-id-1234",
                original_name="notes.txt",
                storage_path="someone-else/project-id/document-id-1234.txt",
                kind="source",
                content_type="text/plain",
            )
    finally:
        request_identity.reset(context)


def test_cloud_registration_is_idempotent_and_can_skip_downloading(monkeypatch, tmp_path):
    store = SupabaseStore("https://example.supabase.co", "sb_publishable_test", tmp_path)
    project, document_id = "a" * 32, "b" * 32
    path = f"owner/{project}/{document_id}.txt"
    calls = []
    saved = {}
    monkeypatch.setattr(store, "get_project", lambda _: {"id": project})
    monkeypatch.setattr(store, "get_document", lambda _id, download=False: saved.get(_id))
    monkeypatch.setattr(store, "_storage", lambda *args: calls.append(args) or b"")
    def rest(_table, _method, payload):
        calls.append("insert")
        saved[document_id] = payload
        return [payload]
    monkeypatch.setattr(store, "_rest", rest)
    context = request_identity.set({"user_id": "owner", "access_token": "user-jwt"})
    try:
        for _ in range(2):
            result = store.register_document(
                project_id=project, document_id=document_id, original_name="material.txt",
                storage_path=path, kind="source", content_type="text/plain", download=False,
            )
            assert result["id"] == document_id
    finally:
        request_identity.reset(context)
    assert calls == [("HEAD", path), "insert"]
    assert not Path(result["stored_path"]).exists()


@pytest.mark.parametrize("revision_kwargs", [{}, {"expected_revision": None}, {"expected_revision": 0}])
def test_cloud_chunk_replace_is_single_atomic_rpc_with_text_hash(monkeypatch, tmp_path, revision_kwargs):
    import hashlib
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    calls = []
    def rest(table, method="GET", params=None, payload=None):
        calls.append((table, method, params, payload))
        return 1
    monkeypatch.setattr(store, "_rest", rest)
    text = "用户确认的原始文字"
    chunks = [{"source_ref": "第 1 段", "content": "原始文字", "embedding": [0.1] * 1024,
               "embedding_model": "bge-m3", "embedding_revision": "test-revision"}]
    store.replace_chunks("doc-1", chunks, expected_text=text, **revision_kwargs)
    assert len(calls) == 1 and calls[0][0:2] == ("rpc/rag_replace_project_chunks", "POST")
    payload = calls[0][3]
    assert payload["p_expected_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    if revision_kwargs.get("expected_revision") is None:
        assert set(payload) == {"p_document_id", "p_expected_sha256", "p_chunks"}
    else:
        assert payload["p_expected_revision"] == 0
    assert payload["p_chunks"][0]["embedding_revision"] == "test-revision"
    assert len(payload["p_chunks"][0]["embedding"]) == 1024
    with pytest.raises(ValueError, match="原始文字"):
        store.replace_chunks("doc-1", chunks)


@pytest.mark.parametrize("expected_text,revision", [("校对文字", None), ("校对文字", 0), ("", 4), (None, 7), (None, None)])
def test_cloud_empty_chunk_replace_uses_guarded_rpc(monkeypatch, tmp_path, expected_text, revision):
    import hashlib
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    calls = []
    monkeypatch.setattr(store, "_rest", lambda route, method, payload: calls.append((route, method, payload)))
    store.replace_chunks("doc-1", [], expected_text=expected_text, expected_revision=revision)
    digest = hashlib.sha256(expected_text.encode()).hexdigest() if expected_text is not None else None
    assert calls == [("rpc/rag_replace_project_chunks", "POST", {
        "p_document_id": "doc-1", "p_expected_sha256": digest,
        "p_expected_revision": revision, "p_chunks": [],
    })]


@pytest.mark.parametrize("chunks", [[], [{"source_ref": "第 1 段", "content": "内容"}]])
def test_cloud_chunk_replace_maps_conflict_without_overwrite(monkeypatch, tmp_path, chunks):
    import urllib.error
    from proposal.materials import MaterialConflict
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    calls = []
    def conflict(route, method, payload):
        calls.append((route, method, payload["p_expected_revision"]))
        try:
            raise urllib.error.HTTPError("https://example.supabase.co/rpc", 409, "conflict", {}, None)
        except urllib.error.HTTPError as exc:
            raise RuntimeError("云端数据请求失败") from exc
    monkeypatch.setattr(store, "_rest", conflict)
    with pytest.raises(MaterialConflict):
        store.replace_chunks("doc-1", chunks, expected_text="内容", expected_revision=9)
    assert calls == [("rpc/rag_replace_project_chunks", "POST", 9)]


def test_automatic_ocr_only_updates_unconfirmed_unfinished_rows(monkeypatch, tmp_path):
    store = SupabaseStore("https://example.supabase.co", "test", tmp_path)
    calls = []
    def rest(table, method, params, payload):
        calls.append((table, method, dict(params)))
        return []

    monkeypatch.setattr(store, "_rest", rest)
    assert store.update_document_extraction("doc", "", "error", only_unprocessed=True, expected_revision=0) is False
    assert calls == [("documents", "PATCH", {"id": "eq.doc", "confirmed": "eq.false",
                                              "extraction_status": "neq.ready", "review_revision": "eq.0"})]


def test_cloud_chapter_history_survives_instance_replacement_and_pipeline_toggle(monkeypatch, tmp_path):
    cloud = []
    def rest(table, method="GET", params=None, payload=None):
        assert table == "material_revisions"
        if method == "POST":
            version = {**payload, "id": len(cloud) + 1, "created_at": "2026-11-27T02:00:00+00:00"}
            cloud.append(version)
            return [version]
        if "id" in params:
            return [v for v in cloud if f"eq.{v['id']}" == params["id"]]
        return [v for v in cloud if f"eq.{v['project_id']}" == params["project_id"]
                and f"eq.{v['section_id']}" == params["section_id"]][:int(params["limit"])]
    one = SupabaseStore("https://example.supabase.co", "public-test", tmp_path / "one")
    two = SupabaseStore("https://example.supabase.co", "public-test", tmp_path / "two")
    for store in (one, two):
        monkeypatch.setattr(store, "_rest", rest)
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "false")
    saved = one.save_section_version("p", "intro", "需要在冷启动后找回的手稿", source="before_restore")
    assert not one._job_store.list_section_versions("p", "intro")
    for enabled in ("true", "false"):
        monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", enabled)
        assert two.list_section_versions("p", "intro") == [saved]
        assert two.get_section_version(str(saved["id"])) == saved


def test_cloud_and_local_history_are_merged_only_for_a_visible_project(monkeypatch, tmp_path):
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    old = store._job_store.save_section_version("p", "intro", "旧实例手稿")
    newer = {"project_id": "p", "section_id": "intro", "content": "云端记录", "created_at": "2099-01-01T00:00:00Z", "id": 123}
    monkeypatch.setattr(store, "_rest", lambda *_args, **_kwargs: [newer])
    monkeypatch.setattr(store, "get_project", lambda pid: {"id": pid})
    assert [v["id"] for v in store.list_section_versions("p", "intro")] == [123, old["id"]]
    assert [v["id"] for v in store.list_section_versions("p", "intro", 1)] == [123]
    assert store.get_section_version(old["id"])["content"] == "旧实例手稿"
    monkeypatch.setattr(store, "get_project", lambda _: None)
    monkeypatch.setattr(store, "_rest", lambda *_args, **_kwargs: [])
    assert store.list_section_versions("p", "intro") == []
    assert store.get_section_version(old["id"]) is None


def test_document_review_publishes_text_and_chunks_in_one_authenticated_call(monkeypatch, tmp_path):
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    monkeypatch.delenv("MATERIAL_PIPELINE_ENABLED", raising=False)
    writes = []
    def rest(route, method="GET", *, payload=None):
        writes.append((route, method, payload))
        return {"id": "doc", "project_id": "project", "storage_path": "owner/project/file.txt", "kind": "source",
                "confirmed": True, "confirmation_origin": "user", "review_revision": 5,
                "extracted_text": payload["p_text"]}
    monkeypatch.setattr(store, "_rest", rest)
    result = store.apply_document_review("doc", 4, "用户校对的文字", "ready", True, [
        {"content": "用户校对的文字", "source_ref": "片段 1"},
    ])
    (route, method, payload), = writes
    assert (route, method) == ("rpc/rag_apply_document_review", "POST")
    assert payload["p_expected_revision"] == 4
    assert payload["p_text"] == payload["p_chunks"][0]["content"]
    assert result["review_revision"] == 5 and result["confirmed"]


def test_document_review_refuses_a_missing_cloud_migration_without_falling_back(monkeypatch, tmp_path):
    import urllib.error
    from proposal.document_review import DocumentReviewUnavailable
    store = SupabaseStore("https://example.supabase.co", "public-test", tmp_path)
    calls = []
    def missing(route, *args, **kwargs):
        calls.append(route)
        try:
            raise urllib.error.HTTPError("https://example.supabase.co", 404, "missing function", {}, None)
        except urllib.error.HTTPError as exc:
            raise RuntimeError("cloud write failed") from exc
    monkeypatch.setattr(store, "_rest", missing)
    with pytest.raises(DocumentReviewUnavailable):
        store.apply_document_review("doc", 0, "试写文本", "ready", True, [])
    assert calls == ["rpc/rag_apply_document_review"]


@pytest.fixture
def chapter_history(tmp_path, monkeypatch):
    """Real local store and an in-memory PostgREST transport for two project owners."""
    store = SupabaseStore("https://history.invalid", "public-test", tmp_path)
    cloud = []

    def version_key(row):
        return datetime.fromisoformat(row["created_at"]), row["id"]

    def respond(request, timeout):
        assert request.get_header("Apikey") == "public-test"
        assert request.get_header("Authorization") == "Bearer student-jwt"
        assert request.get_method() == "GET"
        url = urlsplit(request.full_url)
        params = dict(parse_qsl(url.query))
        if url.path == "/rest/v1/projects":
            rows = [{"id": "own"}] if params["id"] == "eq.own" else []
        else:
            assert url.path == "/rest/v1/material_revisions"
            rows = [row for row in cloud if row["project_id"] == "own"
                    and params["project_id"] == "eq." + row["project_id"]
                    and params["section_id"] == "eq." + row["section_id"]]
            if "id" in params:
                assert params["limit"] == "1" and params["select"] == "created_at"
                rows = [{"created_at": row["created_at"]} for row in rows if params["id"] == f"eq.{row['id']}"]
            else:
                assert params["order"] == "created_at.desc,id.desc" and "offset" not in params
                limit = int(params["limit"])
                assert 1 <= limit <= 101
                if "or" in params:
                    bound = re.fullmatch(r'\(created_at\.lt\."([^"]+)",and\(created_at\.eq\."\1",id\.lt\.(\d+)\)\)', params["or"])
                    assert bound, params["or"]
                    cutoff = datetime.fromisoformat(bound[1]), int(bound[2])
                    rows = [row for row in rows if version_key(row) < cutoff]
                if "created_at" in params:
                    op, stamp = params["created_at"].split(".", 1)
                    assert op == "lt"
                    rows = [row for row in rows if version_key(row)[0] < datetime.fromisoformat(stamp)]
                rows = sorted(rows, key=version_key, reverse=True)[:limit]
        return io.BytesIO(json.dumps(rows).encode())

    monkeypatch.setattr("proposal.supabase_store.supabase_urlopen", respond)
    identity = request_identity.set({"user_id": "student", "access_token": "student-jwt"})
    try:
        yield store, cloud
    finally:
        request_identity.reset(identity)


def _legacy_version(store, stamp, project="own", section="intro"):
    version = store._job_store.save_section_version(project, section, "临时历史版本")
    with store._job_store.connect() as db:
        db.execute("UPDATE section_versions SET created_at=? WHERE id=?", (stamp, version["id"]))
    return version["id"]


def test_chapter_history_pages_across_cloud_and_legacy_cursors(chapter_history):
    store, cloud = chapter_history
    scope = {"project_id": "own", "section_id": "intro"}
    tie = "2026-12-04T20:00:01.123456+08:00"
    maximum_id = 2**63 - 1
    cloud.extend([
        {**scope, "created_at": "2026-12-04T12:00:00.900Z", "id": 87},
        {**scope, "created_at": tie, "id": maximum_id - 1},
        {**scope, "created_at": "2026-12-04T12:00:02Z", "id": 1},
        {**scope, "created_at": tie, "id": maximum_id},
        {**scope, "created_at": "2026-12-04T12:00:01Z", "id": 3},
    ])
    # Deliberately reverse the timestamp fractions within the local insertion order.
    oldest = _legacy_version(store, "2026-12-04T12:00:00+00:00")
    first = _legacy_version(store, "2026-12-04T12:00:01.999999999Z")
    middle = _legacy_version(store, "2026-12-04T12:00:01.540Z")
    last = _legacy_version(store, "2026-12-04T12:00:01+00:00")

    def page(before=None):
        return [row["id"] for row in store.list_section_versions("own", "intro", 2, before=before)]

    assert page() == [1, maximum_id]
    cloud.append({**scope, "created_at": "2026-12-04T12:00:04Z", "id": 2})
    _legacy_version(store, "2026-12-04T12:00:03Z")
    assert page(str(maximum_id)) == [maximum_id - 1, 3]
    assert page("3") == [last, middle]
    _legacy_version(store, "2026-12-04T12:00:01Z")
    assert page(middle) == [first, 87]
    assert page("87") == [oldest]
    assert page(oldest) == []


def test_chapter_history_cursor_requires_visible_project_and_matching_section(chapter_history):
    store, cloud = chapter_history
    stamp = "2026-12-04T12:00:01Z"
    for project, section, cloud_id in [("own", "intro", 1), ("own", "other", 2), ("private", "intro", 3)]:
        cloud.append({"project_id": project, "section_id": section, "id": cloud_id, "created_at": stamp})
    wrong_section = _legacy_version(store, stamp, section="other")
    private = _legacy_version(store, stamp, project="private")
    _legacy_version(store, stamp)
    for cursor in ("2", "3", "404", "f" * 32, "", wrong_section, private):
        assert store.list_section_versions("own", "intro", before=cursor) == []
    assert store.list_section_versions("private", "intro", before=private) == []
    assert store.list_section_versions("private", "intro", before="3") == []
    assert store.list_section_versions("private", "intro") == []


def test_cloud_chapter_history_fetches_the_101st_row_for_lookahead(chapter_history):
    store, cloud = chapter_history
    cloud.extend({"project_id": "own", "section_id": "intro", "created_at": "2026-12-04T12:00:00Z", "id": i}
                 for i in range(1, 104))
    rows = store.list_section_versions("own", "intro", 150)
    assert [row["id"] for row in rows] == list(range(103, 2, -1))
    assert [row["id"] for row in store.list_section_versions("own", "intro", before=str(rows[-1]["id"]))] == [2, 1]


@pytest.mark.parametrize("page_size", [1, 2, 3, 101])
def test_merged_pages_preserve_sqlite_utc_dates_and_same_second_row_order(chapter_history, page_size):
    store, cloud = chapter_history
    with store._job_store.connect() as db:
        # Same output as datetime('now'), with a fixed UTC midnight for reproducible page boundaries.
        midnight, = db.execute("SELECT datetime('2026-12-04T19:00:00-05:00')").fetchone()
    assert midnight == "2026-12-05 00:00:00"
    prior = _legacy_version(store, "2026-12-04 23:59:59")
    java = _legacy_version(store, "2026-12-05T00:00:00.999999999Z")
    material = _legacy_version(store, midnight)
    manual = _legacy_version(store, "2026-12-05T00:00:00+00:00")
    latest = _legacy_version(store, "2026-12-05 00:00:01")
    cloud_tie = 2**63 - 1
    for version_id, stamp in [
        (7, "2026-12-04T23:59:59.999999Z"),
        (cloud_tie, "2026-12-04T19:00:00-05:00"),
        (3, "2026-12-05T00:00:00Z"),
        (8, "2026-12-05T00:00:00.000001Z"),
    ]:
        cloud.append({"project_id": "own", "section_id": "intro", "id": version_id, "created_at": stamp})

    expected = [latest, 8, cloud_tie, 3, manual, material, java, 7, prior]
    before = None
    seen = {}
    for offset in range(0, len(expected), page_size):
        rows = store.list_section_versions("own", "intro", page_size, before=before)
        assert [row["id"] for row in rows] == expected[offset:offset + page_size]
        seen.update((row["id"], row["created_at"]) for row in rows)
        before = str(rows[-1]["id"])
        if offset == 0:
            _legacy_version(store, "2026-12-05 00:00:03")
            cloud.append({"project_id": "own", "section_id": "intro", "id": 9, "created_at": "2026-12-05T00:00:04Z"})
    assert store.list_section_versions("own", "intro", page_size, before=before) == []
    for version_id, utc in [(latest, "2026-12-05T00:00:01+00:00"), (material, "2026-12-05T00:00:00+00:00"),
                            (prior, "2026-12-04T23:59:59+00:00")]:
        assert seen[version_id] == store.get_section_version(version_id)["created_at"] == utc


@pytest.mark.parametrize("rest_cap", [1, 4])
def test_rest_row_cap_cannot_hide_cloud_versions_behind_local_rows(chapter_history, monkeypatch, rest_cap):
    store, cloud = chapter_history
    base_id = 2**53 + 1
    for i in range(1, 13):
        cloud.append({"id": base_id + i, "created_at": f"2026-12-04T13:00:0{i // 2}Z",
                      "project_id": "own", "section_id": "intro"})
    local2, local3, local4 = [_legacy_version(store, f"2026-12-04 13:00:0{sec}") for sec in (2, 3, 4)]
    original_rest = store._rest
    requests = []

    def capped_rest(table, *, params):
        rows = original_rest(table, params=params)
        if table == "material_revisions" and "order" in params:
            requests.append(dict(params))
            if len(requests) == 1:
                # Appears between REST batches of the very first application page.
                cloud.append({"id": base_id + 13, "created_at": cloud[-1]["created_at"],
                              "project_id": "own", "section_id": "intro"})
            return rows[:rest_cap]
        return rows

    monkeypatch.setattr(store, "_rest", capped_rest)
    expected = [base_id + i if isinstance(i, int) else i
                for i in (12, 11, 10, 9, 8, local4, 7, 6, local3, 5, 4, local2, 3, 2, 1)]
    before = None
    for start in range(0, len(expected), 5):
        page = store.list_section_versions("own", "intro", 6, before=before)
        assert [row["id"] for row in page] == expected[start:start + 6]
        before = str(page[4]["id"])  # The sixth row is the API's lookahead.
    assert store.list_section_versions("own", "intro", 6, before=before) == []
    page = store.list_section_versions("own", "intro", 6, before=local4)
    assert [row["id"] for row in page] == expected[6:12]
    assert [q["limit"] for q in requests[:2]] == ["6", str(6 - rest_cap)]
    assert "or" in requests[1] and all("offset" not in q for q in requests)


def test_cloud_history_stops_when_rest_repeats_a_batch(chapter_history, monkeypatch):
    store, _ = chapter_history
    ids = [2**63 - 1, 2**63 - 2]
    repeated = [{"id": i, "created_at": "2026-12-04T13:00:00Z"} for i in ids]
    requests = []

    def ignore_cursor(table, *, params):
        assert table == "material_revisions"
        requests.append(dict(params))
        assert len(requests) <= 2
        return repeated

    monkeypatch.setattr(store, "_rest", ignore_cursor)
    assert store.list_section_versions("own", "intro", 6) == repeated
    assert [q["limit"] for q in requests] == ["6", "4"]
