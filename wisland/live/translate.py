# -*- coding: utf-8 -*-
"""实时字幕的流式翻译。"""
from __future__ import annotations

import time
from typing import Callable, Optional

import httpx

from ..services.translate_transport import friendly_error, request_translation
from ..services.usage import record_usage
from .http_util import make_client

OnDelta = Optional[Callable[[str], None]]

MODELS = {"deepseek-flash": "Flash", "deepseek-v4-pro": "Pro"}
# 高峰价，美元 / 百万 token：(缓存命中输入, 未命中输入, 输出)。非高峰为半价。
PRICES = {"deepseek-flash": (0.006, 0.30, 1.20), "deepseek-v4-pro": (0.044, 1.32, 3.96)}


def usage_cost(model: str, usage: dict) -> float:
    """按高峰价估算一次请求的费用（美元）。"""
    hit, miss, out = PRICES.get(model, PRICES["deepseek-flash"])
    h = int(usage.get("prompt_cache_hit_tokens", 0) or 0)
    m = int(usage.get("prompt_cache_miss_tokens", 0) or 0)
    if not h and not m:
        m = int(usage.get("prompt_tokens", 0) or 0)
    o = int(usage.get("completion_tokens", 0) or 0)
    return (h * hit + m * miss + o * out) / 1e6


class TranslationCancelled(Exception):
    """过时的草稿被取消。"""


class TranslationDeadlineExceeded(TimeoutError):
    pass


class TranslationStream:
    """协作取消 + 总时限。"""
    def __init__(self, callback, cancelled, seconds=45.0, read_timeout=15.0):
        self.callback = callback
        self.cancelled = cancelled
        self.deadline = time.monotonic() + seconds
        self.read_timeout = read_timeout

    def checkpoint(self):
        if self.cancelled():
            raise TranslationCancelled()
        if time.monotonic() >= self.deadline:
            raise TranslationDeadlineExceeded("翻译超时")

    def __call__(self, piece):
        self.checkpoint()
        self.callback(piece)


def _checkpoint(callback):
    if hasattr(callback, "checkpoint"):
        callback.checkpoint()


def _timeout(callback, default):
    read = min(default, float(getattr(callback, "read_timeout", default)))
    return httpx.Timeout(default, connect=min(8.0, default), read=read)


# 固定的系统提示放在最前面，DeepSeek 会命中前缀缓存（输入价格约为原价 2%）
SYSTEM_PROMPT = (
    "你是日本动画的日译中字幕翻译。把用户给出的一句日语台词译成简体中文字幕。\n"
    "要求：\n"
    "1. 只输出译文，不加解释、注音、原文、引号或说话人。\n"
    "2. 口语化、简洁，符合中文字幕习惯；保留语气、情绪、时态、否定和疑问。\n"
    "3. 保留角色口癖与人设语气（如「〜にゃ」→喵、「〜ですわ」大小姐腔、「〜のじゃ」老派口吻、「〜っス」后辈腔），用自然的中文表达，不要抹平。\n"
    "4. 名台词、作品专有名词、招式名使用中文圈通行译法（如「全集中・水の呼吸」→全集中·水之呼吸，「知らない天井だ」→陌生的天花板）。\n"
    "5. 网络用语与俚语按语境意译：草→笑死，エモい→戳心/好有感觉，推し→本命/推，尊い→太神了，ワンチャン→有戏，陰キャ→阴角，"
    "やばい按褒贬选「绝了/不妙」。\n"
    "6. 谐音梗、双关尽量用中文谐音或保留笑点，实在不行就意译。\n"
    "7. 原文省略主语时不擅自补出，句子没说完时保留未完成的语气。\n"
    "8. 上文仅用于理解指代和语气，不要翻译上文。"
)


def build_messages(text: str, context: list[str]) -> list[dict]:
    parts = []
    ctx = [c for c in context if c]
    if ctx:
        parts.append("【上文】\n" + "\n".join(ctx[-3:]))
    parts.append("【台词】\n" + text)
    return [{"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": "\n\n".join(parts)}]


_CLIENTS: dict[str, httpx.Client] = {}
_CLIENTS_LOCK = __import__("threading").Lock()


def _client(base: str) -> httpx.Client:
    """复用长连接：省掉每句一次的 TLS 握手。"""
    with _CLIENTS_LOCK:
        c = _CLIENTS.get(base)
        if c is None or c.is_closed:
            c = make_client(base, timeout=30.0,
                            limits=httpx.Limits(max_connections=8, max_keepalive_connections=8,
                                                keepalive_expiry=120))
            _CLIENTS[base] = c
        return c


class Translator:
    def __init__(self, config, mode: str | None = None):
        self.config = config
        self.mode = "ai" if (mode or config.get("translate.mode", "dictionary")) == "ai" else "dictionary"
        self.last_provider = "ai" if self.mode == "ai" else "dictionary"
        self.last_error = ""
        self.last_usage: dict = {}

    def _resolve(self) -> dict:
        """统一走 translate_platforms.resolve()；_LiveConfig 提供了同名快捷方法。"""
        resolver = getattr(self.config, "resolve_translate", None)
        if callable(resolver):
            return resolver()
        from ..services.translate_platforms import resolve

        return resolve()

    @property
    def model(self) -> str:
        if self.mode == "dictionary":
            return "内置日中词库"
        return str(self._resolve().get("model") or "deepseek-flash")

    def translate(self, text: str, context: list[str], on_delta: OnDelta = None, **_ignored) -> str:
        text = (text or "").strip()
        if not text:
            return ""
        _checkpoint(on_delta)
        if self.mode == "dictionary":
            # 词库仅在后台翻译时加载，本地模式不读取平台配置、Key 或访问网络。
            from ..services.subtitle_dictionary import LocalDictionaryTranslator
            local = LocalDictionaryTranslator()
            try:
                out = local.translate(text, context=context, on_delta=on_delta)
                _checkpoint(on_delta)
                return out
            finally:
                self.last_provider = local.last_provider
                self.last_usage = local.last_usage
                self.last_error = local.last_error
        info = self._resolve()
        self.last_provider = str(info.get("provider") or "ai")
        err = str(info.get("error") or "")
        if err:
            raise RuntimeError(err)
        if not info.get("api_key"):
            raise RuntimeError("还没有配置翻译接口：右键 → 设置… → 翻译 选择平台与模型")
        parts: list[str] = []
        self.last_usage = {}
        try:
            client = _client(info["base_url"])
            events = request_translation(client, info, build_messages(text, context), 200,
                                         lambda: _checkpoint(on_delta), include_usage=True,
                                         timeout=_timeout(on_delta, 30))
            for piece, usage in events:
                self.last_usage.update(usage)
                if piece:
                    parts.append(piece)
                    if on_delta:
                        on_delta(piece)
        except (TranslationCancelled, TranslationDeadlineExceeded):
            raise
        except Exception as e:  # noqa: BLE001
            self.last_error = friendly_error(e)
            raise RuntimeError(self.last_error) from e
        finally:
            if self.last_usage:
                record_usage(info["base_url"], self.last_usage)
        out = "".join(parts).strip()
        if not out:
            raise RuntimeError("翻译接口未返回译文")
        self.last_error = ""
        return out
