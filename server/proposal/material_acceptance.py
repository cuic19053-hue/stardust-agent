"""Opt-in wire limits for a single operator-selected material project."""
import json
import os
import re

from fastapi import HTTPException

from .deepseek_fallback import official_json_format


def enabled(project_id):
    return bool(project_id and project_id == os.getenv("STARDUST_ACCEPTANCE_PROJECT"))


def encode(base_url, body, *, output_limit):
    if (not re.fullmatch(r"(?i:https://api\.deepseek\.com)(?::443)?(?:/v1)?(?:/chat/completions)?/?", base_url)
            or body.get("model") not in ("deepseek-v4-flash", "deepseek-flash")):
        raise HTTPException(422, "验收项目需要已保存的 DeepSeek 官方 Flash 配置。")
    messages = body.get("messages")
    if (not isinstance(messages, list) or not 1 <= len(messages) <= 200
            or any(not isinstance(m, dict) or set(m) != {"role", "content"}
                   or m["role"] not in ("system", "user", "assistant") or not isinstance(m["content"], str)
                   for m in messages)):
        raise HTTPException(422, "验收请求仅支持文本消息。")
    requested = body.get("max_tokens", output_limit)
    if type(requested) is not int or requested < 1:
        raise HTTPException(422, "输出上限无效。")
    # Only these fields reach Flash. In particular, the caller cannot enable reasoning,
    # multiple candidates, streaming, tools, or a competing completion-token limit.
    wire = {"model": body["model"], "messages": messages, "max_tokens": min(requested, output_limit),
            "stream": False, "thinking": {"type": "disabled"}}
    if "temperature" in body:
        temperature = body["temperature"]
        if type(temperature) not in (float, int) or not 0 <= temperature <= 2:
            raise HTTPException(422, "模型温度无效。")
        wire["temperature"] = temperature
    if "response_format" in body:
        fmt = body["response_format"]
        if fmt == {"type": "json_object"}:
            wire["response_format"] = fmt
        elif (isinstance(fmt, dict) and fmt.get("type") == "json_schema" and isinstance(fmt.get("json_schema"), dict)
              and isinstance(fmt["json_schema"].get("schema"), dict)):
            official_json_format(wire, fmt)
        else:
            raise HTTPException(422, "验收请求的 JSON 格式无效。")
    encoded = json.dumps(wire, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(encoded) + 1024 > 32768:
        raise HTTPException(413, "最终模型请求超过验收输入上限。")
    return encoded
