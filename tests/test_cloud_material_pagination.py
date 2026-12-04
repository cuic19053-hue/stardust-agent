"""Queries used to assemble a material job must read past the PostgREST row cap."""
import pytest

from server.proposal.supabase_store import SupabaseStore


@pytest.mark.parametrize("table, reader", [("documents", "list_documents"), ("chunks", "chunks_for_project")])
def test_material_rows_include_every_page_for_one_project(tmp_path, monkeypatch, table, reader):
    store = SupabaseStore("https://unit.example", "publishable-test", tmp_path)
    rows = [{"id": str(i), "project_id": "project", "storage_path": str(i), "confirmed": True,
             "confirmation_origin": "user", "kind": "source", "embedding_json": "[1.0]"} for i in range(5)]
    requests = []

    def capped_rest(name, *, params):
        params = dict(params)
        assert name == table and params["project_id"] == "eq.project"
        if table == "chunks":
            assert params["documents.project_id"] == "eq.project"
            assert params["documents.confirmation_origin"] == "eq.user"
            assert params["documents.confirmed"] == "eq.true" and params["documents.kind"] == "neq.template"
        start = int(params.get("offset", 0))
        requests.append((start, params.get("order", "")))
        return rows[start:start + 2]

    monkeypatch.setattr(store, "_rest", capped_rest)
    found = getattr(store, reader)("project")
    assert [row["id"] for row in found] == ["0", "1", "2", "3", "4"]
    assert [start for start, _ in requests] == [0, 2, 4, 5]
    assert all(order.endswith("id.asc") for _, order in requests)
    if table == "chunks":
        assert all(row["embedding"] == [1.0] for row in found)
