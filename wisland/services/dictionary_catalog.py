# -*- coding: utf-8 -*-
"""内置和自定义词库目录：语言隔离、文件读取与分页查询。"""
from __future__ import annotations

import csv
import hashlib
import json
import threading
import unicodedata
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType

from ..core.config import ROOT, cfg, expand


BUILTIN_ID = "builtin:ja-zh"
BUILTIN_PATH = Path(__file__).resolve().parents[1] / "resources" / "japanese_chinese.json"
_refresh_lock = threading.Lock()
_refresh_generation = 0


def normalize_language(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).strip().casefold().replace("_", "-")
    if text in ("ja", "ja-jp", "jp", "日语", "日文", "日本語", "japanese"):
        return "ja"
    if text in ("zh", "zh-cn", "zh-hans", "中文", "简体中文", "简体", "chinese"):
        return "zh-CN"
    return text


def custom_signature() -> str:
    """只比较配置，不访问文件，界面线程可以据此判断是否需要刷新。"""
    return json.dumps({"custom": cfg.get("dictionary.custom", []) or [], "refresh": _refresh_generation},
                      ensure_ascii=False, sort_keys=True)


def refresh_dictionaries() -> None:
    """显式刷新也让正在显示的字幕重算；调用后由界面发送 cfg.changed。"""
    global _refresh_generation
    with _refresh_lock:
        _refresh_generation += 1
        _read_file.cache_clear()


def list_dictionaries() -> list[dict]:
    """返回已设置的词库描述，不访问词库文件。停用的库也可浏览。"""
    out = [{"id": BUILTIN_ID, "name": "内置日中词库", "source_language": "ja",
            "target_language": "zh-CN", "source_label": "日语", "target_label": "简体中文",
            "path": str(BUILTIN_PATH), "enabled": True, "builtin": True, "config_index": None}]
    configured = cfg.get("dictionary.custom", []) or []
    if not isinstance(configured, list):
        return out
    used = {BUILTIN_ID}
    for index, item in enumerate(configured):
        if not isinstance(item, dict):
            continue
        path = str(item.get("path") or "").strip()
        name = str(item.get("name") or "自定义词库").strip() or "自定义词库"
        source = str(item.get("source_language") or "ja").strip()
        target = str(item.get("target_language") or "zh-CN").strip()
        identity = str(item.get("id") or "").strip()
        if not identity or identity == BUILTIN_ID:
            payload = "\0".join((path, name, source, target)).encode("utf-8")
            identity = "custom:" + hashlib.sha256(payload).hexdigest()[:20]
        base = identity
        serial = 2
        while identity in used:
            identity = f"{base}:{serial}"
            serial += 1
        used.add(identity)
        out.append({"id": identity, "name": name, "source_language": normalize_language(source),
                    "target_language": normalize_language(target), "source_label": source,
                    "target_label": target, "path": path, "enabled": item.get("enabled", True) is not False,
                    "builtin": False, "config_index": index})
    return out


def _path(value: str | Path) -> Path:
    text = str(value or "").strip()
    if not text:
        raise ValueError("请选择词库文件")
    path = Path(expand(text))
    return path if path.is_absolute() else ROOT / path


def file_signature(value: str | Path) -> tuple:
    """只在后台读取时调用；时间戳、大小或文件替换变化会淘汰旧缓存。"""
    path = _path(value)
    try:
        stat = path.stat()
    except OSError as error:
        raise ValueError(f"词库文件无法读取：{path.name}（{error.strerror or type(error).__name__}）") from error
    if not path.is_file():
        raise ValueError(f"请选择词库文件，不能使用文件夹：{path.name}")
    return str(path.absolute()), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size, stat.st_ino, _refresh_generation


def _unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"词库包含重复词条：{key}")
        out[key] = value
    return out


@lru_cache(maxsize=8)
def _read_file(signature: tuple):
    path = Path(signature[0])
    suffix = path.suffix.lower()
    try:
        if suffix == ".json":
            raw = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_pairs)
            if not isinstance(raw, dict):
                raise ValueError("JSON 词库必须是「词条: 释义」对象")
            entries = raw
        elif suffix in (".csv", ".tsv"):
            entries = {}
            with path.open("r", encoding="utf-8-sig", newline="") as stream:
                rows = csv.reader(stream, delimiter="\t" if suffix == ".tsv" else ",")
                first = True
                for number, row in enumerate(rows, 1):
                    if not row or all(not value.strip() for value in row):
                        continue
                    if len(row) != 2:
                        raise ValueError(f"第 {number} 行需要两列：词条、释义")
                    left, right = (value.strip().casefold() for value in row)
                    if first and left in ("term", "word", "词条", "原文") and right in (
                            "meaning", "translation", "definition", "释义", "译文"):
                        first = False
                        continue
                    first = False
                    if row[0] in entries:
                        raise ValueError(f"第 {number} 行词条重复：{row[0]}")
                    entries[row[0]] = row[1]
        else:
            raise ValueError("仅支持 JSON、CSV 或 TSV 词库文件")
        if not entries:
            raise ValueError("词库没有词条")
        for term, meaning in entries.items():
            if not isinstance(term, str) or not isinstance(meaning, str) or not term.strip() or not meaning.strip():
                raise ValueError("每个词条和释义都必须是非空文本")
        return MappingProxyType(entries)
    except (OSError, UnicodeError, json.JSONDecodeError, csv.Error) as error:
        raise ValueError(f"词库读取失败：{path.name}（{error}）") from error


def read_dictionary_file(path: str | Path) -> dict[str, str]:
    """后台验证或读取文件，调用方可安全修改返回的副本。"""
    return dict(_read_file(file_signature(path)))


def _descriptor(dictionary_id: str) -> dict:
    for item in list_dictionaries():
        if item["id"] == dictionary_id:
            return item
    raise ValueError("这个词库已移除，请重新选择")


def load_dictionary(dictionary_id: str) -> dict[str, str]:
    return read_dictionary_file(_descriptor(dictionary_id)["path"])


def browse_dictionary(dictionary_id: str, query: str = "", offset: int = 0, limit: int = 50) -> dict:
    descriptor = _descriptor(dictionary_id)
    entries = read_dictionary_file(descriptor["path"])
    needle = unicodedata.normalize("NFKC", str(query or "")).strip().casefold()
    start, count = max(0, int(offset)), max(1, min(200, int(limit)))
    matched, items = 0, []
    for term, meaning in entries.items():
        if needle and needle not in unicodedata.normalize("NFKC", term).casefold() and needle not in unicodedata.normalize("NFKC", meaning).casefold():
            continue
        if start <= matched < start + count:
            items.append({"term": term, "meaning": meaning})
        matched += 1
    return {"dictionary": descriptor, "total": len(entries), "matched": matched, "items": items}


def lookup_entries(term: str, source_language: str = "ja", target_language: str = "zh-CN") -> list[dict]:
    needle = unicodedata.normalize("NFKC", str(term or "")).strip().casefold()
    if not needle:
        return []
    source, target = normalize_language(source_language), normalize_language(target_language)
    out = []
    # 自定义后配置优先，查词顺序与字幕覆盖顺序一致。
    for descriptor in reversed(list_dictionaries()):
        if not descriptor["enabled"] or descriptor["source_language"] != source or descriptor["target_language"] != target:
            continue
        for word, meaning in read_dictionary_file(descriptor["path"]).items():
            if unicodedata.normalize("NFKC", word).strip().casefold() == needle:
                out.append({"term": word, "meaning": meaning, "dictionary": descriptor["name"],
                            "dictionary_id": descriptor["id"], "source_language": source, "target_language": target})
    return out
