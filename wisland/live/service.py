# -*- coding: utf-8 -*-
"""实时字幕服务：包装移植来的 Pipeline，供翻译页和灵动岛收起态使用。"""
from __future__ import annotations

import threading

from PySide6 import QtCore

from ..core.config import cfg
from ..services.translate_platforms import resolve as resolve_translate
from ..services.dictionary_catalog import custom_signature
from .download import DownloadCancelled, download_models, models_ready


def _translate_info() -> dict:
    """翻译接口统一解析（平台 / 自定义 / 旧版直连）；实时字幕与翻译页共用。"""
    return resolve_translate()


class _LiveConfig:
    """给 Pipeline / Translator 用的配置适配器：读 wisland config.json 的 live.* 节，
    翻译 Key、接口地址与模型统一走 translate_platforms.resolve()。"""

    def get(self, path: str, default=None):
        if path in ("translate.api_key", "translate.base_url", "translate.model"):
            info = _translate_info()
            if path == "translate.api_key":
                return info.get("api_key") or default
            if path == "translate.base_url":
                return info.get("base_url") or default
            return info.get("model") or default
        v = cfg.get("live." + path)
        return default if v is None else v

    def set(self, path, value, save=True):
        cfg.set("live." + path, value, save)

    def resolve_translate(self) -> dict:
        return _translate_info()


def _api_key() -> str:
    return str(_translate_info().get("api_key") or "")


class LiveService(QtCore.QObject):
    status = QtCore.Signal(str)
    error = QtCore.Signal(str)
    partial = QtCore.Signal(str)                 # 正在说的日语（流式草稿）
    segment = QtCore.Signal(str, str)            # (sid, 日语整句)
    live_zh = QtCore.Signal(str, str)            # (sid, 实时译文)
    final_zh = QtCore.Signal(str, str)           # (sid, 最终译文)
    level = QtCore.Signal(float)
    running_changed = QtCore.Signal(bool)
    translation_mode_changed = QtCore.Signal(str)
    download_started = QtCore.Signal()
    downloading_changed = QtCore.Signal(bool)
    download_progress = QtCore.Signal(int, int, str)   # 已下载字节、总字节（0=未知）、阶段
    download_note = QtCore.Signal(str)
    download_done = QtCore.Signal(bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.pipe = None
        self.running = False
        self.downloading = False
        self._translation_mode = self.translation_mode()
        self._dictionary_signature = custom_signature()
        self._stopping = set()
        cfg.changed.connect(self._sync_translation_mode)
        self._dl_cancel: threading.Event | None = None
        # numpy / sherpa-onnx 导入要 0.5s 以上：启动后在后台预先导入，点「开始聆听」时不卡界面
        from ..core.bg import run_bg
        run_bg(lambda: __import__("wisland.live.pipeline"))

    def translation_mode(self) -> str:
        return "ai" if cfg.get("live.translate.mode", "dictionary") == "ai" else "dictionary"

    def set_translation_mode(self, mode: str):
        if mode not in ("dictionary", "ai"):
            raise ValueError("请选择本地词库或 AI 模型")
        cfg.set("live.translate.mode", mode)
        self._sync_translation_mode()

    def _sync_translation_mode(self):
        mode = self.translation_mode()
        signature = custom_signature()
        dictionaries_changed = signature != self._dictionary_signature
        self._dictionary_signature = signature
        if mode == self._translation_mode and not (mode == "dictionary" and dictionaries_changed):
            return
        self._translation_mode = mode
        if self.pipe is not None:
            self.pipe.set_translation_mode(mode, force=dictionaries_changed)
        self.translation_mode_changed.emit(mode)

    def _translation_result(self, pipe, sid, text, final, generation, source):
        if self.pipe is not pipe or generation != pipe.translation_generation():
            return
        if not final:
            if not pipe._active or sid != pipe._live["sid"]:
                return
            # 词库只展示当前修订；AI 流式译文允许落后同一句草稿，持续说话时也能出字。
            if pipe._translation_mode == "dictionary" and source != pipe._partial.strip():
                return
        (self.final_zh if final else self.live_zh).emit(sid, text)

    def _translation_error(self, pipe, message, generation):
        if self.pipe is pipe and generation == pipe.translation_generation():
            self.error.emit(message)

    def available(self) -> tuple[bool, str]:
        if not models_ready():
            return False, "首次使用需要下载识别模型（约 630 MB）"
        return True, ""

    def toggle(self):
        if self.downloading:
            self.cancel_download()
            return
        self.stop() if self.running else self.start_listen()

    def start_listen(self):
        if self.running or self.downloading:
            return
        ok, _msg = self.available()
        if not ok:
            self._start_download()
            return
        from .pipeline import Pipeline       # 重依赖（numpy / sherpa-onnx）用到时才导入
        p = Pipeline(_LiveConfig())
        p.sig_status.connect(lambda message: self.status.emit(message) if self.pipe is p else None)
        p.sig_error.connect(lambda message: self.error.emit(message) if self.pipe is p else None)
        p.sig_partial.connect(lambda text: self.partial.emit(text) if self.pipe is p else None)
        p.sig_segment.connect(lambda seg: self.segment.emit(seg.sid, seg.jp) if self.pipe is p else None)
        p.sig_translation_result.connect(lambda sid, text, final, gen, source: self._translation_result(p, sid, text, final, gen, source))
        p.sig_translation_error.connect(lambda message, gen: self._translation_error(p, message, gen))
        p.sig_level.connect(lambda value: self.level.emit(value) if self.pipe is p else None)
        p.finished.connect(lambda p=p: self._finished() if self.pipe is p else None)
        p.finished.connect(lambda p=p: self._stopping.discard(p))
        self.pipe = p
        self.running = True
        p.start()
        self.running_changed.emit(True)

    def _start_download(self):
        if self.downloading or self.running:
            return
        self.downloading = True
        self._dl_cancel = threading.Event()
        self.download_started.emit()
        self.downloading_changed.emit(True)
        from ..core.bg import run_bg
        run_bg(lambda: download_models(self._dl_cancel, self._download_progress, self.download_note.emit),
               on_done=lambda _res: self._download_finished(True, ""),
               on_error=self._download_error)

    def _download_progress(self, done: int, total: int, label: str):
        if self.downloading:
            self.download_progress.emit(int(done), int(total), label)

    def _download_error(self, e: Exception):
        if isinstance(e, DownloadCancelled):
            self._download_finished(False, "已取消下载；再点「开始聆听」会从断点继续。")
        else:
            self._download_finished(False, f"模型下载失败：{e}")

    def _download_finished(self, ok: bool, msg: str):
        if not self.downloading:
            return
        self.downloading = False
        self._dl_cancel = None
        self.downloading_changed.emit(False)
        self.download_done.emit(ok, msg)
        if ok:
            ready, err = self.available()
            if not ready:
                self.error.emit(err or "模型文件校验失败")
                return
            try:
                self.start_listen()
            except Exception as e:  # noqa: BLE001
                self.error.emit(f"模型已下载，但启动字幕失败：{e}")

    def cancel_download(self):
        if not self.downloading:
            return
        if self._dl_cancel is not None:
            self._dl_cancel.set()
        self.download_note.emit("正在取消下载…")

    def clip(self, sid: str):
        for pipe in (self.pipe, getattr(self, "_last_pipe", None)):
            if pipe is not None and sid:
                try:
                    a = pipe.get_clip(sid)
                    if a is not None:
                        return a
                except Exception:  # noqa: BLE001
                    pass
        return None

    def stop(self, wait: bool = False):
        """停止聆听。等待音频线程结束放到后台，不阻塞界面（退出程序时 wait=True）。"""
        if self.downloading:
            self.cancel_download()
        p, self.pipe = self.pipe, None
        if p is not None:
            self._last_pipe = p
        self._finished()
        if p is None:
            return
        if wait:
            try:
                p.stop()
            except Exception:  # noqa: BLE001
                pass
            return
        from ..core.bg import run_bg
        self._stopping.add(p)                  # 每个停止中的线程都保留到 finished，快速重新开始也安全
        run_bg(lambda: p.stop())

    def _finished(self):
        if self.running:
            self.running = False
            self.running_changed.emit(False)
        self.pipe = None

    def start(self):
        pass
