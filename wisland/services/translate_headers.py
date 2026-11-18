# -*- coding: utf-8 -*-
"""验证与一个翻译接口地址绑定的额外 HTTP 请求头。"""
from __future__ import annotations

import re

_HEADER_NAME = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+\Z")
_RESERVED = frozenset({
    "api-key", "authorization", "x-api-key", "x-goog-api-key", "anthropic-version", "user-agent",
    "x-opencode-session", "x-grok-conv-id", "x-claude-code-session-id", "x-deepseek-harness-session-id",
    "content-length", "content-type", "content-encoding",
    "host", "connection", "keep-alive", "te", "trailer", "transfer-encoding", "upgrade",
    "cookie", "set-cookie", "forwarded", "x-real-ip", "expect",
})


def normalize_extra_headers(value) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("额外请求头需要由名称和值组成")
    headers: dict[str, str] = {}
    for name, content in value.items():
        if not isinstance(name, str) or not _HEADER_NAME.fullmatch(name):
            raise ValueError("额外请求头名称格式错误")
        name = name.lower()
        if name in _RESERVED or name.startswith(("proxy-", "x-forwarded-")):
            raise ValueError("额外请求头包含由 wisland 或 HTTP 协议管理的名称")
        if name in headers:
            raise ValueError("额外请求头名称重复")
        if (not isinstance(content, str) or not content.strip()
                or any(ord(char) < 32 or ord(char) > 126 for char in content)):
            raise ValueError("额外请求头的值需要是非空的单行 ASCII 文本")
        headers[name] = content.strip()
    return headers


def validate_extra_headers(value) -> str | None:
    try:
        normalize_extra_headers(value)
    except ValueError as error:
        return str(error)
    return None
