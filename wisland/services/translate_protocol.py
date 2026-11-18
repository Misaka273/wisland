# -*- coding: utf-8 -*-
"""文本翻译和实时字幕共用的接口请求与流式事件格式。"""
from __future__ import annotations

import json
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from .. import __version__

PROTOCOLS = {"openai": "OpenAI Chat Completions", "anthropic": "Anthropic Messages",
             "responses": "OpenAI Responses"}
# 翻译页在一次程序运行期间复用同一会话，便于 Go 路由并缓存固定提示词。
_OPENCODE_GO_SESSION = f"ses_{uuid4().hex}"
_KIMI_CODE_CACHE_KEY = uuid4().hex
_GROK_CACHE_KEY = uuid4().hex

_OFFICIAL_BASES = {
    ("api.openai.com", "/v1"): "openai",
    ("api.deepseek.com", ""): "deepseek",
    ("api.deepseek.com", "/v1"): "deepseek",
    ("api.kimi.com", "/coding/v1"): "kimi_code",
    ("api.kimi.ai", "/coding/v1"): "kimi_code",
    ("api.moonshot.cn", "/v1"): "moonshot",
    ("api.moonshot.ai", "/v1"): "moonshot",
    ("api.minimax.cn", "/v1"): "minimax",
    ("api.minimaxi.com", "/v1"): "minimax",
    ("api.minimax.io", "/v1"): "minimax",
    ("dashscope.aliyuncs.com", "/compatible-mode/v1"): "dashscope",
    ("dashscope-intl.aliyuncs.com", "/compatible-mode/v1"): "dashscope",
    ("generativelanguage.googleapis.com", "/v1beta/openai"): "gemini",
    ("api.x.ai", "/v1"): "grok",
    ("ark.cn-beijing.volces.com", "/api/v3"): "ark",
}
_CHAT_COMPLETION_LIMIT_PROVIDERS = {"openai", "kimi_code", "moonshot", "minimax", "grok"}
_CHAT_SAMPLING_PROVIDERS = {"deepseek", "dashscope", "grok", "ark"}
_CHAT_USAGE_PROVIDERS = _CHAT_COMPLETION_LIMIT_PROVIDERS | {"deepseek", "dashscope", "ark"}


def endpoint(base: str, suffix: str) -> str:
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    if not path.endswith(suffix):
        path += suffix
    return urlunsplit(parts._replace(path=path))


def request_headers(key: str, protocol: str, auth: str = "") -> dict:
    if not key:
        return {}
    if protocol == "anthropic":
        header = {"Authorization": f"Bearer {key}"} if auth == "bearer" else {"x-api-key": key}
        return {"anthropic-version": "2023-06-01", **header}
    return {"Authorization": f"Bearer {key}"}


def stream_request(info: dict, messages: list[dict], max_tokens: int,
                   include_usage: bool = False) -> tuple[str, dict, dict]:
    """使用平台选定的协议，构造地址、鉴权头和请求体。"""
    base, model, key = info["base_url"], info["model"], info["api_key"]
    protocol = info.get("protocol", "openai")
    headers = dict(info.get("headers") or request_headers(key, protocol, info.get("auth", "")))
    payload = {"model": model, "stream": True}
    if protocol == "anthropic":
        payload.update(system=messages[0]["content"], messages=messages[1:], max_tokens=max_tokens)
        path = urlsplit(base).path.rstrip("/")
        suffix = "/messages" if path.endswith(("/v1", "/messages")) else "/v1/messages"
    elif protocol == "responses":
        payload.update(instructions=messages[0]["content"], input=messages[1:],
                       max_output_tokens=max(2048, max_tokens), store=False)
        suffix = "/responses"
    else:
        payload["messages"] = messages
        suffix = "/chat/completions"
    base_route = urlsplit(base)
    if (not info.get("endpoint_url") and base_route.scheme == "https"
            and base_route.netloc.lower() in ("opencode.ai", "opencode.ai:443")
            and base_route.path.rstrip("/") == "/inference/go"):
        api_path = "/anthropic/v1" if protocol == "anthropic" else "/openai/v1"
        base = urlunsplit(base_route._replace(path="/inference/go" + api_path))
        suffix = "/messages" if protocol == "anthropic" else suffix
    url = info.get("endpoint_url") or endpoint(base, suffix)
    route = urlsplit(url)
    host = route.netloc.lower().removesuffix(":443") if route.scheme == "https" else ""
    path = route.path.rstrip("/")
    wire_suffix = "/messages" if protocol == "anthropic" else suffix
    provider = _OFFICIAL_BASES.get((host, path.removesuffix(wire_suffix)), "") if path.endswith(wire_suffix) else ""
    opencode_go = host == "opencode.ai" and path.startswith(("/inference/go/", "/zen/go/"))

    if opencode_go or provider == "kimi_code":
        headers = {name: value for name, value in headers.items() if name.lower() != "user-agent"}
        headers["User-Agent"] = f"wisland/{__version__}"
    header_names = {name.lower() for name in headers}
    if opencode_go and "x-opencode-session" not in header_names:
        headers["x-opencode-session"] = _OPENCODE_GO_SESSION
    if provider == "kimi_code" and protocol in ("openai", "responses"):
        payload["prompt_cache_key"] = _KIMI_CODE_CACHE_KEY
    if provider == "grok":
        if protocol == "openai" and "x-grok-conv-id" not in header_names:
            headers["x-grok-conv-id"] = _GROK_CACHE_KEY
        elif protocol == "responses":
            payload["prompt_cache_key"] = _GROK_CACHE_KEY

    name = model.lower()
    low_effort = ((provider == "openai" and name.startswith(("gpt-5", "gpt-6")))
                  or (provider in ("kimi_code", "moonshot")
                      and (name.startswith(("k3", "kimi-k3")) or name == "kimi-for-coding"))
                  or (provider == "gemini" and name.startswith(("gemini-3", "gemini-4")))
                  or (provider == "minimax" and name == "minimax-m3.1-flash"))
    if protocol == "openai":
        limit_field = "max_completion_tokens" if provider in _CHAT_COMPLETION_LIMIT_PROVIDERS else "max_tokens"
        reasoning_model = low_effort or provider == "kimi_code" or (
            provider == "openai" and name.startswith(("o1", "o3", "o4"))) or (
            opencode_go and name.startswith("deepseek-v4"))
        payload[limit_field] = max(2048, max_tokens) if reasoning_model else max_tokens
        if provider in _CHAT_SAMPLING_PROVIDERS:
            payload["temperature"] = 1.0
        if include_usage and provider in _CHAT_USAGE_PROVIDERS:
            payload["stream_options"] = {"include_usage": True}
        if provider == "deepseek" and info.get("thinking", True):
            payload["thinking"] = {"type": "disabled"}
        if provider == "minimax" and name == "minimax-m3":
            payload["thinking"] = {"type": "disabled"}
        if low_effort:
            payload["reasoning_effort"] = "low"
    elif protocol == "responses" and low_effort and provider in ("openai", "kimi_code", "moonshot"):
        payload["reasoning"] = {"effort": "low"}
    return url, headers, payload


def stream_events(lines, protocol: str, checkpoint, *, on_error=None):
    """逐行检查取消与超时，统一输出增量文本和用量。"""
    for line in lines:
        checkpoint()
        if not line.startswith("data:"):
            continue
        data = line[5:].strip()
        if data == "[DONE]":
            return
        try:
            obj = json.loads(data)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        event = obj.get("type")
        reported = obj.get("base_resp")
        business_error = isinstance(reported, dict) and bool(reported.get("status_code"))
        if event in ("error", "response.failed") or obj.get("error") or business_error:
            if on_error is not None:
                on_error(obj)
            raise RuntimeError("翻译接口在生成过程中返回错误")
        if protocol == "anthropic":
            delta = obj.get("delta") or {}
            text = delta.get("text") if event == "content_block_delta" else ""
            if event == "content_block_start":
                block = obj.get("content_block") or {}
                text = block.get("text") if block.get("type") == "text" else ""
            raw = (obj.get("message") or {}).get("usage") if event == "message_start" else obj.get("usage")
        elif protocol == "responses":
            text = obj.get("delta") if event == "response.output_text.delta" else ""
            raw = (obj.get("response") or {}).get("usage") if event in ("response.completed", "response.incomplete") else None
        else:
            choices = obj.get("choices") or []
            text = (choices[0].get("delta") or {}).get("content") if choices else ""
            raw = obj.get("usage")
        usage = raw.copy() if isinstance(raw, dict) else {}
        for field, target in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
            if field in usage:
                usage[target] = usage[field]
        if (isinstance(text, str) and text) or usage:
            yield text if isinstance(text, str) else "", usage
