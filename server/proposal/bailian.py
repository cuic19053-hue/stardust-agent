"""Transport for the platform's text and synchronous image endpoints."""

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING
import json
import os
import re
from urllib.parse import urlsplit
from urllib.request import Request

from .material_network import safe_urlopen


_OPENAI_PATH = "/compatible-mode/v1"
_IMAGE_PATH = "/api/v1/services/aigc/multimodal-generation/generation"
_BAILIAN_HOST = re.compile(
    r"(?:dashscope(?:-intl)?|[a-z0-9-]+\.[a-z0-9-]+\.maas)\.aliyuncs\.com"
)
_PNG = b"\x89PNG\r\n\x1a\n"
_MAX_IMAGE_BYTES = 12_000_000
TEXT_MODEL = "qwen3.8-flash"
IMAGE_MODEL = "qwen-image-2.1-turbo"
LEDGER_ROUTE_ID = 2100000001

# Beijing public pay-as-you-go rates. For text, yuan per million tokens
# equals micro-yuan per token; unreconciled discounts are excluded.
_TEXT_INPUT_MICRO_CNY = Decimal("0.8")
_TEXT_OUTPUT_MICRO_CNY = Decimal("2.7")
_IMAGE_MICRO_CNY = 100_000


def _receipt_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", value):
        raise ValueError("模型响应缺少有效的请求编号")
    return "bailian_" + value


def text_charge(receipt):
    """Price the authoritative token counts at the configured model's public rate."""
    if receipt.get("model") != TEXT_MODEL:
        raise ValueError("文本回执的模型与本次调用不符")
    usage = receipt["usage"]
    input_tokens = usage["prompt_tokens"]
    output_tokens = usage["completion_tokens"]
    if any(type(n) is not int or not 0 <= n <= 1_000_000 for n in (input_tokens, output_tokens)):
        raise ValueError("文本回执缺少有效的 Token 用量")
    total = input_tokens * _TEXT_INPUT_MICRO_CNY + output_tokens * _TEXT_OUTPUT_MICRO_CNY
    return int(total.to_integral_value(rounding=ROUND_CEILING)), _receipt_id(receipt["id"])


@dataclass(frozen=True)
class BailianClient:
    base_url: str
    api_key: str = field(repr=False)

    def __post_init__(self):
        url = urlsplit(self.base_url.rstrip("/"))
        if (
            url.scheme != "https"
            or not _BAILIAN_HOST.fullmatch(url.netloc)
            or url.path not in ("", _OPENAI_PATH)
            or url.query
            or url.fragment
        ):
            raise ValueError("百炼接入地址必须是官方 HTTPS 地址")
        if not self.api_key or self.api_key != self.api_key.strip():
            raise ValueError("百炼模型凭据未配置")
        object.__setattr__(self, "base_url", f"https://{url.netloc}")

    def _post(self, path, payload):
        return Request(
            self.base_url + path,
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
            method="POST",
        )

    def chat_request(self, payload, *, model=TEXT_MODEL):
        body = {**payload, "model": model}
        body.pop("thinking", None)
        body["enable_thinking"] = False
        if body.get("stream") is True:
            body["stream_options"] = {**(body.get("stream_options") or {}), "include_usage": True}
        return self._post(_OPENAI_PATH + "/chat/completions", body)

    def image_request(self, prompt, *, model=IMAGE_MODEL):
        return self._post(_IMAGE_PATH, {
            "model": model,
            "input": {"messages": [{"role": "user", "content": [{"text": prompt[:2000]}]}]},
            "parameters": {"size": "1024*1024", "n": 1, "watermark": False},
        })


@dataclass(frozen=True)
class BailianImageReceipt:
    request_id: str
    image_url: str

    @classmethod
    def read(cls, payload):
        request_id = payload["request_id"]
        count = payload["usage"]["image_count"]
        if (
            not isinstance(request_id, str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", request_id)
            or type(count) is not int
            or count != 1
        ):
            raise ValueError("图片响应缺少可核对的单图回执")
        images = [
            item["image"] for choice in payload["output"]["choices"] for item in choice["message"]["content"]
            if isinstance(item, dict) and item.get("image")
        ]
        if len(images) != 1 or not isinstance(images[0], str):
            raise ValueError("图片响应没有返回一张有效图片")
        return cls(request_id, images[0])

    def charge(self):
        return _IMAGE_MICRO_CNY, _receipt_id(self.request_id)

    def download(self, *, timeout):
        # The signed asset URL needs no Authorization header. The shared
        # downloader also rejects redirects and addresses on private networks.
        with safe_urlopen(Request(self.image_url), timeout=timeout) as response:
            image = response.read(_MAX_IMAGE_BYTES + 1)
        if len(image) > _MAX_IMAGE_BYTES or not image.startswith(_PNG):
            raise ValueError("模型未返回有效的 PNG 图片")
        return image


def enabled():
    return os.environ.get("STARDUST_PLATFORM_UPSTREAM", "").strip().lower() == "bailian"


def platform_client():
    if not enabled():
        return None
    return BailianClient(
        os.environ.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com"),
        os.environ.get("DASHSCOPE_API_KEY", ""),
    )


def platform_text_key_id():
    return LEDGER_ROUTE_ID if enabled() else int(os.environ["WOPALLY_WORKBENCH_API_KEY_ID"])


def platform_text_options():
    client = platform_client()
    return {
        "base_url": client.base_url + _OPENAI_PATH if client else os.environ["WOPALLY_MODEL_BASE_URL"],
        "api_key": client.api_key if client else os.environ["WOPALLY_WORKBENCH_API_KEY"],
        "bailian_client": client,
        "provider": "openai_compatible",
        "platform_transport": True,
    }
