import json

import pytest

from server.proposal.bailian import BailianClient, BailianImageReceipt, text_charge


def test_text_and_image_use_distinct_endpoints_and_one_server_credential():
    client = BailianClient("https://workspace.cn-beijing.maas.aliyuncs.com/compatible-mode/v1", "fixture-key")
    text = client.chat_request(
        {"messages": [{"role": "user", "content": "测试"}], "stream": True, "thinking": {"type": "disabled"}},
        model="qwen3.8-flash",
    )
    assert text.full_url.endswith("/compatible-mode/v1/chat/completions")
    assert text.get_header("Authorization") == "Bearer fixture-key"
    assert "fixture-key" not in repr(client)
    body = json.loads(text.data)
    assert body["model"] == "qwen3.8-flash"
    assert not body["enable_thinking"]
    assert "thinking" not in body
    assert body["stream_options"] == {"include_usage": True}

    image = client.image_request("路线图", model="qwen-image-2.1-turbo")
    assert image.full_url.endswith("/api/v1/services/aigc/multimodal-generation/generation")
    assert json.loads(image.data)["input"]["messages"][0]["content"] == [{"text": "路线图"}]


def test_invalid_endpoint_does_not_receive_a_credential():
    with pytest.raises(ValueError, match="官方 HTTPS"):
        BailianClient("https://dashscope.aliyuncs.com.example.org/compatible-mode/v1", "fixture-key")


def test_pinned_transport_uses_another_public_address_if_connection_fails(monkeypatch):
    import socket
    import ssl
    import urllib.request
    from unittest.mock import Mock

    from server.proposal.material_network import safe_urlopen

    addresses = ["1.1.1.1", "8.8.8.8"]
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_args, **_kwargs: [
        (None, None, None, None, (address, 443)) for address in addresses
    ])
    raw, tls = Mock(), Mock(code=200)
    create = Mock(side_effect=[TimeoutError(), raw])
    wrap = Mock(return_value=tls)
    monkeypatch.setattr(socket, "create_connection", create)
    monkeypatch.setattr(ssl.SSLContext, "wrap_socket", wrap)

    def connect_only(_handler, connection_type, request):
        connection = connection_type(request.host, timeout=request.timeout)
        connection.connect()
        return connection.sock

    monkeypatch.setattr(urllib.request.HTTPSHandler, "do_open", connect_only)
    request = urllib.request.Request("https://dashscope.aliyuncs.com")
    assert safe_urlopen(request, timeout=35) is tls
    assert [call.args[0] for call in create.call_args_list] == [(address, 443) for address in addresses]
    assert create.call_args_list[0].kwargs["timeout"] == 4
    wrap.assert_called_once_with(raw, server_hostname="dashscope.aliyuncs.com")


@pytest.mark.parametrize("before_request", [True, False])
def test_bailian_only_treats_pre_request_transport_failure_as_safe_to_release(before_request):
    import urllib.error
    from unittest.mock import Mock

    from server.proposal.agent import ModelRequestRejected, ModelUnavailable, OllamaAgent
    from server.proposal.material_network import UpstreamConnectionNotEstablished

    client = BailianClient("https://dashscope.aliyuncs.com", "fixture")
    agent = OllamaAgent(None, None, model="qwen3.8-flash", provider="openai_compatible",
                       bailian_client=client, platform_transport=True)
    error = urllib.error.URLError(UpstreamConnectionNotEstablished()) if before_request else TimeoutError()
    agent.request_opener = Mock(side_effect=error)
    payload = {"model": agent.model, "messages": [{"role": "user", "content": "hi"}]}
    with pytest.raises(ModelUnavailable) as caught:
        agent._post_openai_compatible(payload)
    assert isinstance(caught.value, ModelRequestRejected) == before_request
    agent.request_opener.assert_called_once()


def test_image_receipt_requires_one_provider_image():
    image = "https://dashscope-result-sh.oss-cn-shanghai.aliyuncs.com/fixture.png?Expires=1"
    payload = {
        "request_id": "test-image-1",
        "usage": {"image_count": 1},
        "output": {"choices": [{"message": {"content": [{"image": image}]}}]},
    }
    assert BailianImageReceipt.read(payload) == BailianImageReceipt("test-image-1", image)
    payload["usage"]["image_count"] = 2
    with pytest.raises(ValueError, match="单图回执"):
        BailianImageReceipt.read(payload)


def test_receipts_price_verified_counts_and_do_not_infer_missing_usage():
    text_receipt = {
        "id": "chatcmpl-fixture",
        "model": "qwen3.8-flash",
        "usage": {"prompt_tokens": 29, "completion_tokens": 1},
    }
    assert text_charge(text_receipt) == (26, "bailian_chatcmpl-fixture")
    with pytest.raises(KeyError):
        text_charge({**text_receipt, "usage": {}})
    with pytest.raises(ValueError, match="模型"):
        text_charge({**text_receipt, "model": "different-model"})
    receipt = BailianImageReceipt("image-fixture", "https://example.com/image.png")
    assert receipt.charge() == (100_000, "bailian_image-fixture")


@pytest.mark.parametrize("stream", [False, True])
def test_text_transport_reserves_then_records_the_verified_provider_receipt(stream):
    from io import BytesIO
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from server.proposal.agent import OllamaAgent

    usage = {"prompt_tokens": 29, "completion_tokens": 1}
    events = [
        {"id": "chatcmpl-fixture", "model": "qwen3.8-flash",
         "choices": [{"delta": {"content": "你好"}, "finish_reason": "stop"}]},
        {"id": "chatcmpl-fixture", "model": "qwen3.8-flash", "usage": usage, "choices": []},
    ]
    if stream:
        raw = "".join("data: " + json.dumps(e) + "\n\n" for e in events) + "data: [DONE]\n\n"
    else:
        raw = json.dumps({**events[1], "choices": [{"message": {"content": "你好"}}]})

    calls = []
    store = SimpleNamespace(switch_workbench_to_direct=lambda *args: not calls.append(("switch", args)))
    meter = MagicMock(store=store, user_id="buyer", api_key_id=11)
    meter.reserve.side_effect = lambda *args, **kwargs: calls.append(("reserve", args)) or "usage-fixture"
    meter.settle_verified_receipt.side_effect = lambda *args: calls.append(("settle", args))

    def open_request(request, timeout):
        assert request.full_url == "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"
        assert json.loads(request.data)["model"] == "qwen3.8-flash"
        calls.append(("inference", None))
        return BytesIO(raw.encode())

    agent = OllamaAgent(None, None, model="deepseek-v4-flash", provider="openai_compatible", meter=meter,
                       bailian_client=BailianClient("https://dashscope.aliyuncs.com", "fixture"))
    agent.request_opener = open_request
    payload = {"model": agent.model, "messages": [{"role": "user", "content": "hi"}]}
    if stream:
        response = list(agent._stream_openai_compatible(payload))[-1]
    else:
        response = agent._post_openai_compatible(payload)
    assert response["message"]["content"] == "你好"
    assert calls == [
        ("reserve", ("deepseek-v4-flash",)),
        ("switch", ("buyer", "usage-fixture", 11)),
        ("inference", None),
        ("settle", ("usage-fixture", 26, "bailian_chatcmpl-fixture")),
    ]
    meter.settle.assert_not_called()


def test_platform_image_charges_verified_generation_even_if_delivery_fails(monkeypatch):
    from io import BytesIO
    from unittest.mock import MagicMock

    from server.proposal import workbench_images
    from server.proposal.bailian import LEDGER_ROUTE_ID

    payload = {
        "request_id": "fixture-image",
        "usage": {"image_count": 1},
        "output": {"choices": [{"message": {"content": [{"image": "https://example.com/asset.png"}]}}]},
    }
    monkeypatch.setenv("STARDUST_PLATFORM_UPSTREAM", "bailian")
    monkeypatch.setenv("DASHSCOPE_API_KEY", "fixture")
    meter = MagicMock(user_id="buyer", api_key_id=LEDGER_ROUTE_ID)
    meter.reserve.return_value = "fixture-reservation"
    meter.store.switch_workbench_to_direct.return_value = True

    def inference(request, timeout):
        assert request.full_url.endswith("/multimodal-generation/generation")
        assert json.loads(request.data)["model"] == "qwen-image-2.1-turbo"
        return BytesIO(json.dumps(payload).encode())

    def download(_receipt, *, timeout):
        raise TimeoutError()

    monkeypatch.setattr(workbench_images, "safe_urlopen", inference)
    monkeypatch.setattr(BailianImageReceipt, "download", download)
    with pytest.raises(workbench_images.ModelUnavailable, match="未能取回"):
        workbench_images.generate_image("测试", meter)

    meter.store.switch_workbench_to_direct.assert_called_once_with("buyer", "fixture-reservation", LEDGER_ROUTE_ID)
    meter.settle_verified_receipt.assert_called_once_with("fixture-reservation", 100_000, "bailian_fixture-image")
    meter.refund.assert_not_called()
    meter.settle.assert_not_called()
