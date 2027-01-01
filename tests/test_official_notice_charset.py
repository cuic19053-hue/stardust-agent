"""Decode official-page text using declared or default HTTP charsets."""
import io
import socket
from email.message import Message
from types import SimpleNamespace

import pytest

from server.proposal import tools as tools_module
from server.proposal.storage import Store


@pytest.mark.parametrize(
    ("content_type", "body_encoding"),
    [
        ('text/html; charset="GB2312"', "gb2312"),
        ("text/html; charset=GB2312", "gb2312"),
        ("text/html", "utf-8"),
    ],
)
def test_official_notice_decodes_chinese_text(
    tmp_path, monkeypatch, content_type, body_encoding
):
    url = "https://example.edu.cn/notice"
    title = "大创申报通知"
    content = "项目申请截止日期为2027年3月1日。"
    html = f"<html><head><title>{title}</title></head><body>{content}</body></html>"
    response = io.BytesIO(html.encode(body_encoding))
    response.headers = Message()
    response.headers["Content-Type"] = content_type
    response.geturl = lambda: url

    # Replace only network I/O; run the real URL validation and decoding path.
    monkeypatch.setattr(tools_module.socket, "getaddrinfo", lambda *_a, **_k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
    ])
    monkeypatch.setattr(tools_module.urllib.request, "build_opener", lambda *_a, **_k:
                        SimpleNamespace(open=lambda *_a, **_k: response))

    tool = tools_module.ProposalTools(Store(tmp_path))
    result = tool.fetch_official_notice(url)

    assert result["success"] is True
    assert result["title"] == title
    assert content in result["content"]
    assert "\ufffd" not in result["content"]
