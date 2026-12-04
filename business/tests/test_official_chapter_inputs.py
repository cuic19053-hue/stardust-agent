"""Java must freeze the same confirmed notice links and chunks the workbench shows."""
import pytest

from test_workbench import password, project_with_material, submit, workbench


@pytest.mark.parametrize("confirmed", [True, False], ids=["corrected", "withdrawn"])
def test_java_chapter_snapshot_uses_latest_notice_review(workbench, confirmed):
    student, worker, _ = workbench
    project = project_with_material(student)
    old = "https://school.example.edu.cn/old"
    latest = "https://school.example.edu.cn/current"
    document = student.post(project + "/documents?kind=official",
                            files={"files": ("通知.txt", f"[来源链接] {old}".encode(), "text/plain")}
                            ).raise_for_status().json()["documents"][0]["document"]
    endpoint = "/api/documents/" + document["id"] + "/confirm"
    student.patch(endpoint, json={"confirmed": True}).raise_for_status()
    student.patch(endpoint, json={"confirmed": confirmed, "corrected_text": f"[来源链接] {latest}"}).raise_for_status()
    job = submit(student, project + "/sections/six", "notice-checked")
    claim = worker.post("/internal/chapters/claim").raise_for_status().json()
    assert claim["id"] == job
    snapshot = claim["payload"]
    sources = snapshot["project"]["state"].get("official_sources", [])
    assert [source["url"] for source in sources] == ([latest] if confirmed else [])
    chunks = [row["content"] for row in snapshot["chunks"] if row["document_id"] == document["id"]]
    assert all(old not in text for text in chunks)
    if confirmed:
        assert any(latest in text for text in chunks)
    else:
        assert not chunks
