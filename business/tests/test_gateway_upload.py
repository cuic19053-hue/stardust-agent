"""Exercise multipart limits and byte preservation through the real workbench gateway."""
import hashlib

from test_workbench import password, workbench


def test_batch_at_file_and_count_limits_and_rejected_batches(workbench, tmp_path):
    student, _, store = workbench
    pid = student.post("/api/projects", json={"title": "临时上传测试"}).raise_for_status().json()["id"]
    url = f"/api/projects/{pid}/documents"
    path = tmp_path / "边界材料.txt"
    block = b"0123456789" * 100_000
    with path.open("wb") as f:
        for _ in range(50):
            f.write(block)
    assert path.stat().st_size == 50_000_000
    text = "临时说明。\r\n第二行。".encode("gb18030")
    small = [("files", (f"说明-{i}.txt", text, "text/plain")) for i in range(11)]

    # File contents alone exceed 50 MB in total, and the multipart framing adds more.
    with path.open("rb") as f:
        expected_digest = hashlib.file_digest(f, "sha256").digest()
        f.seek(0)
        files = [("files", (path.name, f, "text/plain")), *small]
        response = student.post(url, params={"kind": "official"}, files=files)
    rows = response.raise_for_status().json()["documents"]
    docs = [item["document"] for item in rows]
    assert not [item["error"] for item in rows if item.get("error")]
    assert [doc["original_name"] for doc in docs] == [part[0] for _, part in files]
    assert all(doc["kind"] == "official" for doc in docs)
    digest = hashlib.sha256()
    with student.stream("GET", f"/api/documents/{docs[0]['id']}/file") as download:
        download.raise_for_status()
        for chunk in download.iter_bytes():
            digest.update(chunk)
    assert digest.digest() == expected_digest
    assert student.get(f"/api/documents/{docs[-1]['id']}/file").raise_for_status().content == text

    with path.open("ab") as f:
        f.write(b"!")
    with path.open("rb") as f:
        oversized = student.post(url, files=[small[0], ("files", (path.name, f, "text/plain"))])
    assert oversized.status_code == 413 and path.name in oversized.json()["detail"]
    too_many = student.post(url, files=[*small, *small[:2]])
    assert too_many.status_code == 400 and "12" in too_many.json()["detail"]
    assert {doc["id"] for doc in store.list_documents(pid)} == {doc["id"] for doc in docs}
