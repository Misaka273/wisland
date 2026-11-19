# -*- coding: utf-8 -*-
"""实时字幕的本地日中词库释义：短语优先，未收录的日文原样保留。"""
from __future__ import annotations

import re
import threading
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from . import dictionary_catalog


_PATH = Path(__file__).resolve().parents[1] / "resources" / "japanese_chinese.json"
_LOAD_LOCK = threading.Lock()
_TAGGER_LOCK = threading.RLock()
_lexicon = None
_lexicon_signature = None
_tagger = None
_tagger_failed = False
_CACHE_TEXT_MAX = 2048
_TEMPLATE = re.compile(r"[~～/／…()（）\[\]［］<>〈〉]")
_READING = re.compile(r"[ぁ-ゖァ-ヶa-zA-Z]")
_PREFIX_PAREN = re.compile(r"^[（(]([^）)]*)[）)]\s*")
_PREFIX_TAG = re.compile(r"^[【\[][^】\]]{1,24}[】\]]\s*")
_ACCENT = re.compile(r"^[⓪①-⑳]+\s*")
_POS = re.compile(
    r"^(?:专有名词|形容动词|接续助词|接续词|感叹词|感动词|惯用语|接头词|接尾词|"
    r"人名|地名|名词|代词|动词|形容词|副词|助词|叹词|连体词|连接词|连词|"
    r"自他动|他动|自动|自他|动[123]?|形[12]?|名|代|副|专|叹|接|助)"
    r"(?=\s|【|\[|$)\s*"
)
_CONTENT_POS = {"名詞", "動詞", "形容詞", "副詞", "形状詞", "連体詞", "感動詞", "代名詞",
                "接続詞", "接頭辞"}
_FUNCTION_POS = {"助詞", "助動詞", "補助記号"}


def _normalize(text: str) -> str:
    return unicodedata.normalize("NFKC", text)


def _short_meaning(value: str) -> str:
    """去掉读音、声调和词性，保留第一组释义中的语义限定。"""
    text = value.strip()
    while text:
        previous = text
        match = _PREFIX_PAREN.match(text)
        if match and (_READING.search(match[1]) or _POS.fullmatch(match[1].strip())):
            text = text[match.end():]
        text = _ACCENT.sub("", text)
        text = _PREFIX_TAG.sub("", text)
        text = _POS.sub("", text)
        text = text.lstrip()
        if text == previous:
            break
    # 方括号部分是词库的搭配例句，不能把其中的日文再次放进中文字幕。
    text = re.sub(r"［[^］]*］|〔[^〕]*〕", "", text)
    # 分号通常分隔义项；逗号和中文括号可能属于同一释义，不能直接删掉。
    text = re.split(r"[；;\n。]", text, maxsplit=1)[0].strip()
    return text


@dataclass(frozen=True, eq=False)
class _Lexicon:
    entries: Mapping[str, str]
    max_length: Mapping[str, int]
    raw_count: int
    custom_terms: frozenset[str]


def _get_lexicon() -> _Lexicon:
    global _lexicon, _lexicon_signature
    sources = [item for item in dictionary_catalog.list_dictionaries()
               if item["enabled"] and item["source_language"] == "ja" and item["target_language"] == "zh-CN"]
    # 测试与源码都沿用模块相对路径，字幕之外的其他语言词库不参与此索引。
    for source in sources:
        if source["builtin"]:
            source["path"] = str(_PATH)
    title = "内置日中词库" if len(sources) == 1 and sources[0]["builtin"] else "日中词库"
    try:
        signature = tuple((source["id"], dictionary_catalog.file_signature(source["path"])) for source in sources)
    except Exception as error:
        raise RuntimeError(f"{title}读取失败：{error}") from error
    with _LOAD_LOCK:
        if _lexicon is None or _lexicon_signature != signature:
            try:
                entries: dict[str, str] = {}
                custom_terms = set()
                raw_count = 0
                for source in sources:
                    raw = dictionary_catalog.read_dictionary_file(source["path"])
                    raw_count += len(raw)
                    for key, value in raw.items():
                        if source["builtin"] and _TEMPLATE.search(key):
                            continue
                        word = _normalize(key.strip())
                        meaning = _short_meaning(value) if source["builtin"] else value.strip()
                        if word and meaning:
                            entries[word] = meaning
                            if not source["builtin"]:
                                custom_terms.add(word)
                if not entries:
                    raise ValueError("词库没有可用的日中词条")
                lengths: dict[str, int] = {}
                for word in entries:
                    lengths[word[0]] = max(lengths.get(word[0], 0), len(word))
                _lexicon = _Lexicon(MappingProxyType(entries), MappingProxyType(lengths), raw_count,
                                    frozenset(custom_terms))
                _lexicon_signature = signature
                _cached_translation.cache_clear()
            except Exception as error:
                raise RuntimeError(f"{title}读取失败：{error}") from error
        return _lexicon


@dataclass(frozen=True)
class _Token:
    surface: str
    lemma: str = ""
    reading: str = ""
    pos: str = ""


def _feature(word, name: str) -> str:
    value = getattr(word.feature, name, None)
    return "" if value in (None, "*") else str(value)


def _tokenize(text: str) -> tuple[_Token, ...]:
    global _tagger, _tagger_failed
    # 独立使用已有分词依赖，避免后台字幕与点词查词同时访问同一个可变 Tagger。
    with _TAGGER_LOCK:
        if _tagger is None and not _tagger_failed:
            try:
                import fugashi
                _tagger = fugashi.Tagger()
            except Exception:  # noqa: BLE001
                _tagger_failed = True
        if _tagger is None:
            return tuple(_Token(char) for char in text)
        try:
            tokens = []
            cursor = 0
            for word in _tagger(text):
                surface = word.surface
                start = text.find(surface, cursor)
                if start < cursor:
                    # 无法与原文对齐时按字符匹配，不能误丢空白或未知片段。
                    return tuple(_Token(char) for char in text)
                if start > cursor:
                    tokens.append(_Token(text[cursor:start]))
                lemma = _feature(word, "orthBase") or _feature(word, "lemma") or surface
                lemma = lemma.split("-")[0] or surface
                reading = _feature(word, "kanaBase") or _feature(word, "kana")
                reading = "".join(chr(ord(char) - 0x60) if "ァ" <= char <= "ヶ" else char
                                  for char in reading)
                tokens.append(_Token(surface, lemma, reading, _feature(word, "pos1")))
                cursor = start + len(surface)
            if cursor < len(text):
                tokens.append(_Token(text[cursor:]))
            return tuple(tokens)
        except Exception:  # noqa: BLE001
            return tuple(_Token(char) for char in text)


@lru_cache(maxsize=512)
def _cached_tokens(text: str) -> tuple[_Token, ...]:
    return _tokenize(text)


def _translate(text: str, lexicon: _Lexicon | None = None) -> str:
    lexicon = lexicon or _get_lexicon()
    whole = _normalize(text)
    if whole in lexicon.custom_terms:
        return lexicon.entries[whole]
    tokens = _cached_tokens(text) if len(text) <= _CACHE_TEXT_MAX else _tokenize(text)
    normalized = [_normalize(token.surface) for token in tokens]
    out = []
    index = 0
    while index < len(tokens):
        candidate = ""
        found = ""
        end = index
        limit = lexicon.max_length.get(normalized[index][:1], 0)
        # 只在完整分词边界结束匹配。跨词的长短语优先，避免把“食べ”切成“食”。
        for following in range(index, len(tokens)):
            candidate += normalized[following]
            if len(candidate) > limit:
                break
            meaning = lexicon.entries.get(candidate)
            if following == index and tokens[index].pos in _FUNCTION_POS and candidate not in lexicon.custom_terms:
                # 同形词可能收录为接续词等其他词性，例如“で→那么”，不能替换句中的格助词。
                meaning = None
            if meaning:
                found, end = meaning, following + 1
        if found:
            out.append(found)
            index = end
            continue
        token = tokens[index]
        if token.pos in _CONTENT_POS:
            for word in (token.lemma, token.reading):
                found = lexicon.entries.get(_normalize(word), "")
                if found:
                    break
        # 助词、否定和时态等未收录片段完整保留，不用删词方式拼成貌似流畅的译句。
        out.append(found or token.surface)
        index += 1
    return "".join(out)


@lru_cache(maxsize=512)
def _cached_translation(text: str, lexicon: _Lexicon | None = None) -> str:
    return _translate(text, lexicon)


def _checkpoint(callback):
    if hasattr(callback, "checkpoint"):
        callback.checkpoint()


class LocalDictionaryTranslator:
    model = "内置日中词库"
    last_provider = "dictionary"

    def __init__(self):
        self.last_usage: dict = {}
        self.last_error = ""

    def translate(self, text: str, context=None, on_delta=None) -> str:
        self.last_usage = {}
        self.last_error = ""
        if not text:
            return ""
        try:
            _checkpoint(on_delta)
            lexicon = _get_lexicon()
            out = _cached_translation(text, lexicon) if len(text) <= _CACHE_TEXT_MAX else _translate(text, lexicon)
            _checkpoint(on_delta)
            if on_delta and out:
                on_delta(out)
            return out
        except Exception as error:
            self.last_error = str(error)
            raise
