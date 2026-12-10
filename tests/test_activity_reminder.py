import asyncio
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ops/activity_reminder"))
import activity
import daily


@pytest.mark.parametrize(("tokens", "actions", "expected"), [
    (0, 0, "idle"), (1, 0, "session_only"), (0, 1, "active"),
])
def test_session_renewal_does_not_trigger_idle_mail(monkeypatch, tokens, actions, expected):
    counts = {"login": 0, "workbench": 0, "projectReads": 0, "projectWrites": 0, "sessionTokens": tokens}
    monkeypatch.setattr(activity, "edge_activity", lambda *_: counts)
    monkeypatch.setattr(activity, "recorded_actions", lambda *_: (actions, 0))
    assert activity.main()["status"] == expected


def test_lost_send_receipt_is_recovered_from_sent_mail(tmp_path, monkeypatch):
    monkeypatch.setattr(daily, "DIRECTORY", tmp_path)
    monkeypatch.setattr(daily, "ACCOUNT", "recipient@example.com")
    window_end = "2026-12-10T13:00:00Z"
    sample = {"status": "idle", "window_start": "2026-12-09T13:00:00Z", "window_end": window_end}
    monkeypatch.setattr(activity, "main", lambda: sample)
    sent = []

    @asynccontextmanager
    async def gmail():
        async def call(tool, args):
            if tool == "search_email_ids":
                matches = [key for key in sent if key in args["query"]]
                return {"message_ids": matches}
            assert tool == "send_email"
            assert args["to"] == daily.ACCOUNT
            sent.append(args["subject"].split("[")[-1].rstrip("]"))
            raise TimeoutError("Message accepted before a response was received")
        yield call

    monkeypatch.setattr(daily, "gmail_tools", gmail)
    with pytest.raises(TimeoutError):
        asyncio.run(daily.run())
    asyncio.run(daily.run())
    assert len(sent) == 1
    assert not activity.update_delivery(tmp_path, sample=sample)["email_due"]
    activity.update_delivery(tmp_path, sample={**sample, "status": "active"})
    next_idle = {**sample, "window_end": "2026-12-12T13:00:00Z"}
    assert activity.update_delivery(tmp_path, sample=next_idle)["episode"] != sent[0]
