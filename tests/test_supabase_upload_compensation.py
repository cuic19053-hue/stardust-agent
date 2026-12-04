"""A lost document insert acknowledgement must not destroy the uploaded object."""
import io
import json
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit

import pytest

from server.proposal import supabase_store


@pytest.fixture
def upload(tmp_path, monkeypatch):
    store = supabase_store.SupabaseStore("https://storage.invalid", "test-key", tmp_path, service_role_key="")
    source = tmp_path / "材料.TXT"
    source.write_bytes(b"test original")
    objects, documents, calls = {}, {}, []
    faults = {"insert": None, "lookup": None}
    bucket = "/storage/v1/object/" + store.bucket

    def transport(request, timeout):
        url = urlsplit(request.full_url)
        method = request.get_method()
        assert url.hostname == "storage.invalid" and request.get_header("Authorization") == "Bearer test-jwt"
        if url.path.startswith(bucket + "/"):
            assert method == "POST" and request.get_header("X-upsert") == "false"
            key = url.path[len(bucket) + 1:]
            calls.append(("upload", key))
            if key in objects:
                raise HTTPError(request.full_url, 400, "already exists", {}, None)
            objects[key] = request.data
            return io.BytesIO()
        if url.path == bucket:
            assert method == "DELETE"
            keys = json.loads(request.data)["prefixes"]
            for key in keys:
                calls.append(("delete", key))
                if faults.get("delete"):
                    raise HTTPError(request.full_url, faults["delete"], "cleanup failed", {}, None)
                del objects[key]
            return io.BytesIO()

        assert url.path == "/rest/v1/documents"
        if method == "POST":
            row = json.loads(request.data)
            calls.append(("insert", row["id"]))
            fault = faults["insert"]
            if isinstance(fault, int):
                raise HTTPError(request.full_url, fault, "insert rejected or unconfirmed", {}, None)
            if fault != "pending":
                documents[row["id"]] = row
            if fault in {"lost", "pending"}:
                raise TimeoutError("response unavailable")
            if fault == "malformed":
                return io.BytesIO(b"[{")
            if fault == "empty":
                return io.BytesIO(b"[]")
            return io.BytesIO(json.dumps([row]).encode())

        assert method == "GET"
        filters = parse_qs(url.query)
        calls.append(("lookup", filters))
        if faults["lookup"]:
            raise TimeoutError("lookup unavailable")
        rows = [row for row in documents.values()
                if all(values == ["eq." + row[k]] for k, values in filters.items() if k in row)]
        return io.BytesIO(json.dumps(rows).encode())

    monkeypatch.setattr(supabase_store, "supabase_urlopen", transport)
    identity = supabase_store.request_identity.set({"user_id": "owner", "access_token": "test-jwt"})
    try:
        def add(document_id="doc"):
            return store.add_document("project", source.name, str(source), "source", "text/plain", document_id)
        yield add, objects, documents, calls, faults
    finally:
        supabase_store.request_identity.reset(identity)


@pytest.mark.parametrize("receipt", [None, "lost", "malformed", "empty"])
def test_commit_preserves_original_and_recovers_same_document(upload, receipt):
    add, objects, documents, calls, faults = upload
    faults["insert"] = receipt
    result = add(document_id=None)
    doc_id, = documents
    key = f"owner/project/{doc_id}.txt"
    assert result["id"] == doc_id and result["storage_path"] == key
    assert result["original_name"] == "材料.TXT" and result["confirmed"] is False
    assert objects == {key: b"test original"}
    assert calls[:2] == [("upload", key), ("insert", doc_id)]
    if receipt is None:
        assert len(calls) == 2
    else:
        lookup, = calls[2:]
        assert lookup[0] == "lookup" and lookup[1]["id"] == [f"eq.{doc_id}"]


@pytest.mark.parametrize("fault,lookup_fails", [("pending", False), ("lost", True), (408, False), (504, False)])
def test_uncertain_write_retains_original_even_without_readback(upload, fault, lookup_fails):
    add, objects, _, calls, faults = upload
    faults.update(insert=fault, lookup=lookup_fails)
    with pytest.raises(RuntimeError) as failure:
        add()
    assert not isinstance(failure.value, supabase_store.DocumentRegistrationRejected)
    assert objects == {"owner/project/doc.txt": b"test original"}
    assert [operation for operation, _ in calls] == ["upload", "insert", "lookup"]


@pytest.mark.parametrize("status", [400, 401, 403, 404, 405, 409, 413, 415, 422])
def test_explicit_insert_rejection_removes_only_this_upload(upload, status):
    add, objects, _, calls, faults = upload
    objects["owner/project/other.txt"] = b"existing"
    faults["insert"] = status
    with pytest.raises(supabase_store.DocumentRegistrationRejected) as failure:
        add()
    original = failure.value.__cause__
    assert isinstance(original, RuntimeError)
    assert str(failure.value) == str(original) == f"云端数据请求失败（HTTP {status}）。"
    assert isinstance(original.__cause__, HTTPError) and original.__cause__.code == status
    assert objects == {"owner/project/other.txt": b"existing"}
    assert calls.count(("insert", "doc")) == 1
    assert calls[-1] == ("delete", "owner/project/doc.txt")


def test_existing_storage_object_is_not_replaced_or_compensated(upload):
    add, objects, _, calls, _ = upload
    objects["owner/project/doc.txt"] = b"previous"
    with pytest.raises(RuntimeError, match="HTTP 400") as failure:
        add()
    assert not isinstance(failure.value, supabase_store.DocumentRegistrationRejected)
    assert objects["owner/project/doc.txt"] == b"previous"
    assert calls == [("upload", "owner/project/doc.txt")]


@pytest.mark.parametrize("registered_id", ["doc", "other-doc"])
def test_insert_conflict_cannot_delete_an_object_with_a_registration(upload, registered_id):
    add, objects, documents, calls, faults = upload
    key = "owner/project/doc.txt"
    documents[registered_id] = {
        "id": registered_id, "project_id": "project", "storage_path": key,
        "original_name": "材料.TXT", "kind": "source", "content_type": "text/plain",
    }
    faults["insert"] = 409
    if registered_id == "doc":
        assert add()["id"] == "doc"
    else:
        with pytest.raises(RuntimeError, match="HTTP 409") as failure:
            add()
        assert not isinstance(failure.value, supabase_store.DocumentRegistrationRejected)
    assert objects == {key: b"test original"}
    assert [op for op, _ in calls] == ["upload", "insert", "lookup"]


def test_unconfirmed_conflict_preserves_object_and_original_error(upload):
    add, objects, _, calls, faults = upload
    faults.update(insert=409, lookup=True)
    with pytest.raises(RuntimeError, match="HTTP 409") as failure:
        add()
    assert not isinstance(failure.value, supabase_store.DocumentRegistrationRejected)
    assert objects == {"owner/project/doc.txt": b"test original"}
    assert [op for op, _ in calls] == ["upload", "insert", "lookup"]


def test_id_match_alone_cannot_recover_an_unrelated_document(upload):
    add, objects, documents, calls, faults = upload
    documents["doc"] = {"id": "doc", "project_id": "other", "storage_path": "owner/other/doc.txt",
                        "original_name": "材料.TXT", "kind": "source", "content_type": "text/plain"}
    faults["insert"] = "pending"
    with pytest.raises(RuntimeError) as failure:
        add()
    assert not isinstance(failure.value, supabase_store.DocumentRegistrationRejected)
    assert objects == {"owner/project/doc.txt": b"test original"}
    assert [op for op, _ in calls] == ["upload", "insert", "lookup"]


def test_failed_cleanup_preserves_definite_rejection_and_both_http_errors(upload):
    add, objects, _, calls, faults = upload
    faults.update(insert=403, delete=503)
    with pytest.raises(supabase_store.DocumentRegistrationRejected) as failure:
        add()
    cleanup = failure.value.__cause__
    assert str(failure.value) == str(cleanup) == "删除云端材料失败（HTTP 503）。"
    assert isinstance(cleanup.__cause__, HTTPError) and cleanup.__cause__.code == 503
    insert = cleanup.__cause__.__context__
    assert str(insert) == "云端数据请求失败（HTTP 403）。"
    assert isinstance(insert.__cause__, HTTPError) and insert.__cause__.code == 403
    assert objects == {"owner/project/doc.txt": b"test original"}
    assert [op for op, _ in calls] == ["upload", "insert", "delete"]
