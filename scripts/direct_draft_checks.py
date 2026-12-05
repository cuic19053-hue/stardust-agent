"""Confirm owner-scoped draft and requirement edits via the actual Spring HTTP API."""
import re

from scripts.cloud_tracks_fixture import BUSINESS, OWNER


def check_edits(stack, owner, foreign):
    def ok(response):
        assert response.status_code == 200, (response.request.url.path, response.status_code, response.text[:200])
        return response.json()

    def project():
        return ok(owner.get(base))

    created = ok(owner.post("/api/projects", json={"title": "草稿修订验收", "school": "隔离大学",
                                                   "skill_id": "challenge-cup", "has_template": False}))
    pid = created["id"]
    assert re.fullmatch("[a-f0-9]{32}", pid)
    base = "/api/projects/" + pid
    material = base + "/material"
    before = project()["material_revision"]
    rules = [{"key": "标题", "value": "核对访谈记录", "source_kind": "user", "source": "学生校对"}]
    edit = {"revision": before, "items": rules}
    assert foreign.put(material + "/requirements", json=edit).status_code in (403, 404)
    changed = ok(owner.put(material + "/requirements", json=edit))
    assert changed["revision"] > before
    assert owner.put(material + "/requirements", json=edit).status_code == 409
    context = ok(owner.get(material))
    assert context["requirements"][0]["key"] == "标题"
    outline = [{"id": "intro", "title": "项目简介"}]
    ok(owner.put(base + "/outline", json={"outline": outline}))
    ok(owner.put(base + "/sections/intro", json={"content": "保存前的旧正文"}))
    plan = {"id": "flow", "title": "访谈流程", "section_id": "intro", "renderer": "svg", "nodes": ["访谈", "核对"]}
    plans = ok(owner.put(material + "/plans", json={"revision": project()["material_revision"], "items": [plan]}))
    assert plans["plans"][0]["nodes"] == plan["nodes"]
    rev = project()["material_revision"]
    assert owner.put(material + "/plans", json={"revision": rev, "items": [plan, plan]}).status_code == 422
    snap = ok(owner.get(material))["context"]["snapshot"]
    assert owner.post(material + "/acknowledge", json={"revision": rev, "nodes": ["absent"], "snapshot": snap}).status_code == 409
    ok(owner.post(material + "/acknowledge", json={"revision": rev, "nodes": [], "snapshot": snap}))

    draft = "这是已由我核对的访谈正文。"
    msg = f'<WritingBlock id="candidate" variant="document">## 项目简介\n\n{draft}</WritingBlock>'
    ok(owner.post("/v1/engine/messages", headers={"X-Stardust-Business": BUSINESS, "Authorization": "Bearer " + OWNER},
                  json={"project_id": pid, "role": "assistant", "content": msg}))
    url = base + "/chat-drafts"
    result = ok(owner.get(url))
    item = next(row for row in result["items"] if row["section_id"] == "intro")
    request = {"snapshot": result["snapshot"], "items": [{"id": item["id"]}]}
    assert foreign.post(url + "/confirm", json=request).status_code in (403, 404)
    assert owner.post(url + "/confirm", json=request).status_code == 409
    request["items"][0]["replace_existing"] = True
    saved = ok(owner.post(url + "/confirm", json=request))
    assert saved["saved"] == 1 and project()["sections"]["intro"] == draft
    assert owner.post(url + "/confirm", json=request).status_code == 409
    versions = ok(owner.get(base + "/sections/intro/versions"))["versions"]
    assert sum(row["source"] == "before_chat_replacement" for row in versions) == 1


def check_engine_outage(stack):
    """Called while the engine socket has not started listening."""
    import httpx
    from scripts.cloud_tracks_fixture import VISITOR

    def ok(response):
        assert response.status_code == 200, (response.request.url.path, response.status_code, response.text[:200])
        return response.json()

    with httpx.Client(base_url=f"http://127.0.0.1:{stack.port}", headers={"Authorization": "Bearer " + OWNER},
                      trust_env=False, timeout=10) as client:
        project = ok(client.post("/api/projects", json={"title": "引擎离线验收", "skill_id": "western-plan"}))
        url = "/api/projects/" + project["id"]
        outline = [{"id": "service", "title": "基层服务"}]
        ok(client.put(url + "/outline", json={"outline": outline}))
        ok(client.put(url + "/sections/service", json={"content": "我的手工编辑"}))
        refreshed = ok(client.get(url))
        assert refreshed["sections"]["service"] == "我的手工编辑"
        assert refreshed["state"]["skill_id"] == "western-plan"
        assert any(p["id"] == project["id"] for p in ok(client.get("/api/projects"))["projects"])
        assert ok(client.get(url + "/material"))["jobs"] == []
        assert client.get(url, headers={"Authorization": "Bearer " + VISITOR}).status_code in (403, 404)
