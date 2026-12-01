from concurrent.futures import ThreadPoolExecutor

import pytest

from server.proposal.materials import MaterialConflict
from server.proposal.storage import Store


def test_project_and_both_notice_versions_guard_one_write(tmp_path):
    store = Store(tmp_path)
    project = store.create_project("修订")
    pid = project["id"]
    versions = {}
    for name in ("旧通知", "新通知"):
        doc = store.add_document(pid, name, name, "official", "text/plain")
        store.update_document_extraction(doc["id"], "已确认正文", "ready", confirmed=True, confirmed_by_user=True)
        versions[doc["id"]] = store.get_document(doc["id"])["review_revision"]

    def apply(text, expected, given):
        return store.apply_amendment(pid, expected_revision=expected, document_versions=given, sections={"budget": text},
                                     receipt={"base_revision": expected, "changes": [{"after": text}]})

    revision = store.get_project(pid)["material_revision"]
    for ids in ({}, {next(iter(versions)): 0}, {**versions, "another-project": 1},
                {**versions, doc["id"]: versions[doc["id"]] - 1}):
        with pytest.raises(MaterialConflict):
            apply("过期内容", revision, ids)
    assert store.get_project(pid)["sections"] == {}

    def competing_save(text):
        try:
            return apply(text, revision, versions)["sections"]["budget"]
        except MaterialConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(competing_save, ("前一版", "后一版")))
    assert results.count(None) == 1
    saved = store.get_project(pid)
    assert saved["sections"]["budget"] in results
    assert saved["material_revision"] == revision + 1
    receipt, = saved["state"]["notice_amendments"]
    assert receipt["changes"] == [{"after": saved["sections"]["budget"]}]
    assert receipt["base_revision"] == revision and receipt["saved_at"]

    store.update_document_extraction(doc["id"], "撤回通知", "ready")
    versions[doc["id"]] = store.get_document(doc["id"])["review_revision"]
    with pytest.raises(MaterialConflict):
        apply("撤回后不能提交", store.get_project(pid)["material_revision"], versions)
    assert store.get_project(pid)["sections"] == saved["sections"]
