# -*- coding: utf-8 -*-
"""翻译请求的发送、有限重试和安全错误提示。"""
from __future__ import annotations

import json
import time
from email.utils import parsedate_to_datetime

import httpx

from .translate_protocol import stream_events, stream_request

_STATUS_HINTS = {
    400: "翻译接口拒绝了请求（HTTP 400）", 401: "API Key 无效或已过期",
    402: "接口余额或额度不足", 403: "没有模型或接口访问权限",
    404: "找不到接口或模型，请核对地址、协议及模型 ID", 408: "服务端请求超时",
    413: "请求过长，请缩短原文", 422: "接口拒绝了请求参数（HTTP 422）",
    429: "请求过于频繁或额度不足", 500: "模型服务出错", 502: "模型网关暂时不可用",
    503: "模型服务暂时不可用", 504: "模型网关超时", 529: "模型服务负载过高",
}
_TRANSIENT_STATUS = {408, 500, 502, 503, 504, 529}
_TRANSIENT_CODE = {"overloaded_error", "server_error", "api_error", "internal_error", "timeout_error"}
_NETWORK_RETRY = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadError, httpx.RemoteProtocolError)
_QUOTA_CODE = {"insufficient_quota", "quotaexceeded", "quota_exceeded", "billing_hard_limit_reached"}
_MODEL_CODE = {"model_not_found", "model_not_available", "model_not_supported"}
_MINIMAX_STATUS = {1001: 408, 1002: 429, 1004: 401, 1008: 402, 1013: 500, 1039: 413, 2013: 422}
_RETRY_DELAY = 0.4
_MAX_RETRY_DELAY = 2.0


class _UpstreamError(RuntimeError):
    def __init__(self, hint: str, delay: float | None = None, parameter: str = ""):
        super().__init__(hint)
        self.delay = delay
        self.parameter = parameter


def friendly_error(error: Exception) -> str:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return _STATUS_HINTS.get(status, f"翻译接口返回 HTTP {status}")
    if isinstance(error, httpx.TimeoutException):
        return "请求超时"
    if isinstance(error, httpx.ConnectError):
        return "无法连接翻译接口"
    if isinstance(error, (httpx.RequestError, httpx.InvalidURL, UnicodeError)):
        return "翻译请求无法发送，请检查接口地址、协议和鉴权设置"
    if isinstance(error, TimeoutError):
        return "翻译超时"
    if isinstance(error, RuntimeError):
        return str(error)[:160]
    return "翻译接口返回了无法处理的内容"


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _read_json(response: httpx.Response, limit: int) -> dict:
    try:
        return _object(json.loads(next(response.iter_bytes(chunk_size=limit), b"")))
    except (ValueError, httpx.RequestError):
        return {}


def _retry_delay(response: httpx.Response | None, retryable: bool) -> float | None:
    if not retryable:
        return None
    if response is None:
        return _RETRY_DELAY
    if response.headers.get("x-should-retry", "").lower() == "false":
        return None
    header = response.headers.get("retry-after")
    if not header:
        return None if response.status_code == 429 else _RETRY_DELAY
    try:
        delay = float(header)
    except ValueError:
        try:
            delay = parsedate_to_datetime(header).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return max(0.0, delay) if delay <= _MAX_RETRY_DELAY else None


def _upstream_error(data: dict, response: httpx.Response | None, *, go: bool) -> _UpstreamError:
    status = response.status_code if response is not None else 0
    business_code = _object(data.get("base_resp")).get("status_code")
    if not status and isinstance(business_code, int):
        status = _MINIMAX_STATUS.get(business_code, 0)
    detail = _object(data.get("error")) or _object(_object(data.get("response")).get("error")) or data
    codes = {str(source.get(field) or "").lower()
             for source in (data, detail) for field in ("type", "code")}
    message = str(detail.get("message") or "").lower()
    retryable = status in _TRANSIENT_STATUS or status == 429 or (not status and bool(codes & _TRANSIENT_CODE))
    parameter = ""
    hint = _STATUS_HINTS.get(status, f"翻译接口返回 HTTP {status}" if status else "模型生成失败")
    if "missingsessionid" in codes:
        return _UpstreamError("OpenCode Go 未收到会话标识（HTTP 400）")
    if "inference_failed" in codes:
        hint = "OpenCode Go 模型推理失败（HTTP 400）" if go and status == 400 else "模型服务推理失败"
        retryable = retryable or (go and status in (0, 400))
    if codes & _QUOTA_CODE:
        return _UpstreamError("接口余额或额度不足")
    if codes & _MODEL_CODE:
        return _UpstreamError("所选模型不可用，请检查模型 ID 和账号权限")
    if "context_length_exceeded" in codes:
        return _UpstreamError("原文超过模型的上下文限制，请缩短原文")
    if status in (400, 422) and "anthropic-workspace-id" in message:
        return _UpstreamError("Claude API Key 需要工作区 ID，请在附加请求头中填写 anthropic-workspace-id")
    if status in (400, 422) and codes & {"unsupported_parameter", "unsupported_value", "unknown_parameter"}:
        parameter = str(detail.get("param") or "")
    if 300 <= status < 400:
        hint = "接口返回重定向，请在设置中填写最终接口地址"
    return _UpstreamError(hint, _retry_delay(response, retryable and (status != 429 or response is not None)), parameter)


def _compatible_request(payload: dict, parameter: str) -> dict | None:
    if parameter not in payload:
        return None
    updated = payload.copy()
    if parameter in ("temperature", "stream_options", "reasoning_effort", "reasoning", "thinking"):
        del updated[parameter]
    elif parameter in ("max_tokens", "max_completion_tokens") and "messages" in payload and "system" not in payload:
        target = "max_completion_tokens" if parameter == "max_tokens" else "max_tokens"
        updated[target] = updated.pop(parameter)
    elif parameter == "stream":
        updated["stream"] = False
        updated.pop("stream_options", None)
    else:
        return None
    return updated


def _content_text(content, kind: str) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(block["text"] for block in content if isinstance(block, dict)
                       and block.get("type") == kind and isinstance(block.get("text"), str))
    return ""


def _json_translation(data: dict, protocol: str) -> tuple[str, dict]:
    if protocol == "anthropic":
        text = _content_text(data.get("content"), "text")
    elif protocol == "responses":
        text = _content_text(data.get("output_text"), "output_text")
        output = data.get("output")
        if not text and isinstance(output, list):
            text = "".join(_content_text(item.get("content"), "output_text") for item in output
                           if isinstance(item, dict) and item.get("type") == "message")
    else:
        choices = data.get("choices")
        choice = _object(choices[0]) if isinstance(choices, list) and choices else {}
        text = _content_text(_object(choice.get("message")).get("content"), "text")
    usage = _object(data.get("usage")).copy()
    for field, target in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
        if field in usage:
            usage[target] = usage[field]
    return text, usage


def _response_events(response: httpx.Response, protocol: str, checkpoint, *, go: bool, streaming: bool):
    def stream_error(data):
        raise _upstream_error(data, None, go=go)

    if response.status_code >= 300:
        data = _read_json(response, 8192) if response.status_code in (400, 403, 404, 422, 429) else {}
        raise _upstream_error(data, response, go=go)
    mime = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if not streaming or mime == "application/json" or mime.endswith("+json"):
        data = _read_json(response, 256 * 1024)
        checkpoint()
        if data.get("error") or data.get("status") == "failed" or _object(data.get("base_resp")).get("status_code"):
            stream_error(data)
        yield _json_translation(data, protocol)
        return
    yield from stream_events(response.iter_lines(), protocol, checkpoint, on_error=stream_error)


def request_translation(client: httpx.Client, info: dict, messages: list[dict], max_tokens: int,
                        checkpoint, *, include_usage: bool = False, timeout=None):
    """在译文开始输出前最多重试一次。重试使用同一接口、模型和凭据。"""
    url, headers, payload = stream_request(info, messages, max_tokens, include_usage=include_usage)
    protocol = info.get("protocol", "openai")
    header_names = {name.lower() for name in headers}
    go = "x-opencode-session" in header_names
    scoped = go or "x-grok-conv-id" in header_names or "prompt_cache_key" in payload or bool(info.get("extra_headers"))
    redirects = protocol == "openai" and info.get("kind") != "import" and not scoped
    options = {"timeout": timeout} if timeout is not None else {}
    for attempt in range(2):
        sent_text = False
        pending_usage = {}
        checkpoint()
        try:
            with client.stream("POST", url, json=payload, headers=headers, follow_redirects=redirects, **options) as response:
                for text, usage in _response_events(response, protocol, checkpoint, go=go, streaming=payload["stream"]):
                    pending_usage.update(usage)
                    if text or sent_text:
                        sent_text = sent_text or bool(text)
                        yield text, pending_usage
                        pending_usage = {}
            if pending_usage:
                yield "", pending_usage
            if not sent_text:
                raise _UpstreamError("翻译接口未返回译文，请检查模型或缩短原文")
            return
        except (_UpstreamError, *_NETWORK_RETRY) as error:
            if attempt or sent_text:
                raise
            if isinstance(error, _UpstreamError):
                updated = _compatible_request(payload, error.parameter)
                if updated is not None:
                    payload = updated
                    continue
                delay = error.delay
                if delay is None:
                    raise
            else:
                delay = _RETRY_DELAY
            wake = time.monotonic() + delay
            while (remaining := wake - time.monotonic()) > 0:
                checkpoint()
                time.sleep(min(remaining, 0.1))
