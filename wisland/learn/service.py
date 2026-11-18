# -*- coding: utf-8 -*-
"""学习服务：分词、查词、加入单词本。"""
from __future__ import annotations

import time

from PySide6 import QtCore

from ..core.bg import run_bg, ui
from ..core.config import cfg


def meaning_for_card(entries, limit_lines: int = 6) -> str:
    """把词典条目压成卡片上的简明释义（最多两部词典，例如中文 + 英文）。"""
    if not entries:
        return ""
    lines = []
    first = entries[0]
    for e in entries:
        if e.term != first.term or e.reading != first.reading:
            continue
        glosses = e.glosses
        if len(glosses) > 1 and all("\n" not in g for g in glosses):
            text = "；".join(glosses[:8])
        else:
            senses = [s.strip() for s in "\n".join(glosses).split("\n") if s.strip()]
            nums = "①②③④⑤⑥⑦⑧⑨⑩"
            text = "\n".join(f"{nums[i]} {s}" if len(senses) > 1 and i < len(nums) else s
                             for i, s in enumerate(senses[:limit_lines]))
        if text and text not in lines:
            lines.append(text)
        if len(lines) >= 2:
            break
    rows = [r.strip() for r in "\n".join(lines).split("\n") if r.strip()]
    return "\n".join(rows[:limit_lines])


class LearnService(QtCore.QObject):
    notice = QtCore.Signal(str)          # 给灵动岛 / 页面的提示
    changed = QtCore.Signal()            # 单词本有变化

    def __init__(self, parent=None):
        super().__init__(parent)
        self._tok_cache: dict[str, list] = {}
        # 分词器 / 词典首次加载较慢：后台预热
        run_bg(self._warm)

    @staticmethod
    def _warm():
        from . import dictionary, tokenizer
        tokenizer.tokenize("こんにちは")
        dictionary.get()

    def start(self):
        from . import wordbook
        wordbook.get().on_change(lambda: ui(self.changed.emit))     # 回调可能来自后台线程

    def stop(self):
        pass                                    # 目前没有需要停止的后台任务

    # ---------- 分词 / 查词 ----------
    def tokens(self, text: str) -> list:
        if text in self._tok_cache:
            return self._tok_cache[text]
        from . import tokenizer
        try:
            toks = tokenizer.tokenize(text) if tokenizer.available() else []
        except Exception:  # noqa: BLE001
            toks = []
        if len(self._tok_cache) > 400:
            self._tok_cache.clear()
        self._tok_cache[text] = toks
        return toks

    def lookup(self, word: str, surface: str = "", reading: str = "") -> tuple[list, str]:
        """返回 (词条, 错误信息)。"""
        from . import dictionary
        try:
            d = dictionary.get()
            if d.is_empty():
                return [], "未安装词典（scripts/download_models.py --dict）"
            return d.lookup(word, surface, reading=reading), ""
        except Exception as e:  # noqa: BLE001
            return [], f"词典读取失败：{e}"

    def has_word(self, word: str) -> bool:
        from . import wordbook
        return wordbook.get().has_word(word)

    # ---------- 单词本 ----------
    def add_card(self, *, word, reading, meaning, sentence="", sentence_zh="", audio=None) -> int:
        from . import wordbook
        card_id = wordbook.get().add(word, reading, meaning, sentence, sentence_zh, audio, None,
                                     source=str(cfg.get("learn.source", "") or ""))
        short = (meaning or "").splitlines()[0][:18] if meaning else ""
        self.notice.emit(f"已加入单词本 · {word}" + (f"  {short}" if short else ""))
        return card_id

    def cards(self, search: str = "") -> list:
        from . import wordbook
        return wordbook.get().all(search)

    def delete(self, ids: list[int]):
        from . import wordbook
        wordbook.get().delete(ids)


_ = time
