"""Exercise the workbench paper shortcut through the normal, recoverable chat route."""
import io
import json
import urllib.parse
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import server.app as app
from proposal.agent import OllamaAgent
from proposal.paper_lookup import PAPER_PROMPT
from proposal.retrieval import ProjectRetriever
from proposal.storage import Store
from proposal.tools import ProposalTools


@pytest.mark.parametrize("stream", [False, True])
def test_workbench_paper_shortcut_returns_and_replays_metadata(tmp_path, monkeypatch, stream):
    static = Path(app.__file__).parent / "static"
    assert all(PAPER_PROMPT in (static / name).read_text() for name in ("app.js", "index.html"))
    store = Store(tmp_path)
    project = store.create_project("校园阅览室座位观察")
    tools = ProposalTools(store, ProjectRetriever(store))
    agent = OllamaAgent(store, tools, provider="openai_compatible", base_url="https://api.deepseek.com",
                        model="deepseek-v4-flash", api_key="fixture")
    monkeypatch.setattr(app, "store", store)
    monkeypatch.setattr(app, "agent", agent)
    monkeypatch.setattr(app, "tools", tools)
    monkeypatch.setattr(app, "CLOUD_MODE", False)
    calls = []
    def provider(request, timeout):
        calls.append("model")
        body = json.loads(request.data)
        assert body["thinking"] == {"type": "disabled"} and body["max_tokens"] <= 256
        assert "校园阅览室座位观察" in body["messages"][-1]["content"]
        assert "tools" not in body and timeout <= 25
        return io.BytesIO(json.dumps({"choices": [{"message": {
            "role": "assistant", "content": "academic library seating occupancy observation"
        }}]}).encode())
    monkeypatch.setattr(agent, "request_opener", provider, raising=False)
    def crossref(request, timeout):
        calls.append("crossref")
        params = urllib.parse.parse_qs(urllib.parse.urlsplit(request.full_url).query)
        assert params["query.bibliographic"] == ["academic library seating occupancy observation"]
        assert {"abstract", "published"} <= set(params["select"][0].split(","))
        assert timeout <= 12
        items = [
            {"title": ["Seat occupancy"], "DOI": "10.1234/test", "author": [{"name": "Library Research Group"}],
             "published": {"date-parts": [[2021]]}, "abstract": "<jats:p>Observed seat usage.</jats:p>"},
            {"title": ["Library seating"], "DOI": "10.1234/other"},
        ]
        return io.BytesIO(json.dumps({"message": {"items": items}}).encode())
    monkeypatch.setattr("proposal.tools.urllib.request.urlopen", crossref)
    client = TestClient(app.app)
    path = f"/api/projects/{project['id']}/chat"
    body = {"message": PAPER_PROMPT, "stream": stream, "idempotency_key": "paper-lookup-replay-test"}
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text
    if stream:
        events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
        assert events[0]["type"] == "status" and events[-1]["type"] == "done", events
        result = events[-1]
    else:
        result = response.json()
    assert result["tool_calls"] == ["search_papers"]
    for value in ("Seat occupancy", "Library Research Group", "2021", "https://doi.org/10.1234/test",
                  "Observed seat usage.", "Crossref 未提供摘要"):
        assert value in result["message"]
    replay = client.post(path, json={**body, "stream": False}).json()
    assert replay["replayed"] and replay["message"] == result["message"]
    assert calls == ["model", "crossref"]


def test_rate_limited_index_returns_keywords_without_a_second_model_call(tmp_path, monkeypatch):
    store = Store(tmp_path)
    project = store.create_project("校园阅览室座位观察")
    tools = ProposalTools(store, ProjectRetriever(store))
    agent = OllamaAgent(store, tools)
    calls = []
    def keywords(*args):
        calls.append("model")
        return {"message": {"content": "academic library seating"}}
    def limited(request, timeout):
        calls.append("crossref")
        raise urllib.error.HTTPError(request.full_url, 429, "busy", {}, None)
    monkeypatch.setattr(agent, "_post", keywords)
    monkeypatch.setattr("proposal.tools.urllib.request.urlopen", limited)
    result = agent.chat(project["id"], PAPER_PROMPT)
    assert "Crossref 暂时限制查询频率" in result["message"]
    assert "academic library seating" in result["message"]
    assert calls == ["model", "crossref"]
