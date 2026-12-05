"""Project store contracts at the Python / cloud Java boundary (no live credentials)."""
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
from proposal import cloud_business
from proposal.material_jobs import MaterialJobs
from proposal.materials import MaterialConflict
from proposal.supabase_store import SupabaseStore, request_identity


@pytest.fixture
def cloud(tmp_path, monkeypatch):
    monkeypatch.setenv("STARDUST_BUSINESS_URL", "https://example.invalid")
    monkeypatch.delenv("MATERIAL_PIPELINE_ENABLED", raising=False)
    identity = request_identity.set({"user_id": "owner", "access_token": "raw-user-token"})
    store = SupabaseStore("https://example.invalid", "fixture-public", tmp_path)
    bridge = Mock()
    monkeypatch.setattr(cloud_business, "call", bridge)
    monkeypatch.setattr(store, "_rest", Mock(side_effect=AssertionError("Unexpected direct REST call")))
    try:
        yield store, bridge
    finally:
        request_identity.reset(identity)


def test_legacy_response_shape_and_missing_owner(cloud):
    store, bridge = cloud
    row = {"id": "legacy", "state_json": '{"name":"fixture"}', "outline_json": None}
    bridge.side_effect = [{"project": row}, {"projects": [row]}, {"project": None}, {"project": None}]
    project = store.create_project(title="名称")
    assert (store.files_dir / "legacy").is_dir()
    assert project == {"id": "legacy", "state": {"name": "fixture"}, "outline": [], "sections": {}, "diagrams": []}
    assert store.list_projects() == [project]
    assert store.get_project("other-project") is None
    assert store.delete_project("other-project") is False
    for call in bridge.call_args_list:
        assert call.kwargs == {"token": "raw-user-token"}
        assert "owner_id" not in call.args[1]


def test_cas_passes_prepared_invalidation_and_propagates_race(cloud, monkeypatch):
    store, bridge = cloud
    monkeypatch.setenv("MATERIAL_PIPELINE_ENABLED", "true")
    old = {"id": "p", "material_revision": 4, "state_json": {}, "sections_json": {"intro": "old"}}
    bridge.side_effect = [{"project": old}, cloud_business.CloudBusinessError(409)]
    with pytest.raises(MaterialConflict):
        store.update_project("p", sections={"intro": "new"}, expected_revision=4)
    fetch, update = bridge.call_args_list
    assert fetch.args == ("/v1/projects/get", {"project_id": "p"})
    assert update.args[0] == "/v1/projects/update"
    assert update.args[1]["expected_revision"] == 4
    assert update.args[1]["fields"]["sections"] == {"intro": "new"}
    assert "_material_tracking" in update.args[1]["fields"]["state"]


def test_storage_cleanup_precedes_row_removal_and_is_scoped_to_project(cloud, monkeypatch):
    store, bridge = cloud
    project_id = "legacy"
    cache = store.files_dir / project_id
    cache.mkdir()
    (cache / "_material").mkdir()
    (cache / "_material" / "cached.txt").write_text("fixture")
    row = {"id": project_id, "state_json": {"exported_docx_storage_path": "storage://owner/legacy/_generated/export.docx"},
           "diagrams_json": [{"preview": "storage://owner/other/_generated/other.png"}]}
    events = []

    def dispatch(route, body, *, token):
        if route == "/v1/projects/get":
            return {"project": row}
        assert route == "/v1/projects/delete" and body == {"project_id": project_id}
        events.append("delete-row")
        return {"deleted": True}

    bridge.side_effect = dispatch
    monkeypatch.setattr(store, "list_documents", lambda *_a, **_kw: [{"storage_path": "owner/legacy/file.txt"}])
    monkeypatch.setattr(MaterialJobs, "call", lambda *_a, **_kw: False)
    monkeypatch.setattr(store, "_delete_storage", Mock(side_effect=RuntimeError("fixture storage failure")))
    with pytest.raises(RuntimeError, match="storage failure"):
        store.delete_project(project_id)
    assert not events and cache.exists()
    monkeypatch.setattr(store, "_delete_storage", lambda paths: events.append(paths))
    assert store.delete_project(project_id)
    assert events == [["owner/legacy/file.txt", "owner/legacy/_generated/export.docx"], "delete-row"]
    assert not cache.exists()
