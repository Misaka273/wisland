# -*- coding: utf-8 -*-
"""主流水线：音频采集 → 静音检测断句 → 流式出字 → 整句高精度校对 → 翻译。"""
from __future__ import annotations

import collections
import queue
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import numpy as np
from PySide6 import QtCore

from .paths import MODELS
from .asr import FinalASR
from .audio import AudioCapture, normalize_gain
from .segment import Segment
from .translate import Translator, TranslationCancelled, TranslationStream

# 草稿重识别最多占用这么多比例的墙钟时间，剩下的留给整句校对和翻译；
# 一句话越长，重识别一次越慢，草稿就会自动跟着放慢（否则会越跑越卡）。
DRAFT_CPU_BUDGET = 0.5
# 实时草稿译文每跑 1 秒，至少留这么多秒给整句翻译，避免本地模型被草稿占满。
LIVE_DUTY_GAP = 1.2


class Pipeline(QtCore.QThread):
    """在后台线程中运行整条识别翻译流水线。"""

    sig_status = QtCore.Signal(str)
    sig_error = QtCore.Signal(str)
    sig_partial = QtCore.Signal(str)             # 流式日语文本（空串=清空）
    sig_segment = QtCore.Signal(object)          # Segment 最终日语
    sig_live_zh = QtCore.Signal(str, str)        # (sid, 实时译文增量后的全文)
    sig_final_zh = QtCore.Signal(str, str)       # (sid, 最终译文)
    sig_translation_result = QtCore.Signal(str, str, bool, int, str)  # sid、译文、整句、翻译代次、原文
    sig_translation_error = QtCore.Signal(str, int)
    sig_translate_queue = QtCore.Signal(dict)
    sig_translate_failed = QtCore.Signal(str, str)
    sig_translate_info = QtCore.Signal(dict)     # 本次翻译来自哪个服务/耗时
    sig_level = QtCore.Signal(float)             # 0~1 音量
    sig_stats = QtCore.Signal(dict)              # 统计信息

    def __init__(self, config, parent=None):
        super().__init__(parent)
        self.cfg = config
        self._stop = threading.Event()
        self._pause = threading.Event()
        self._reset_pending = threading.Event()
        self._queue: queue.Queue = queue.Queue(maxsize=200)
        self._capture: AudioCapture | None = None
        self._final_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="final-asr")
        self._draft_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="draft-asr")
        self._trans_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="translate")   # API 可并发
        self._live_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="translate-live")
        self._dictionary_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="subtitle-dictionary")
        self._pools_closed = False
        self._translate_gate = threading.Lock()
        self._translation_state_lock = threading.RLock()
        self._translation_mode = "ai" if config.get("translate.mode", "dictionary") == "ai" else "dictionary"
        self._translation_generation = 0
        self._latest_final = None
        self._pending_live = {}
        self._live_workers = set()
        self._pending_final = {}
        self._failed_translations = {}
        self._live_task_inflight = False
        self._last_queue_report = 0.0

        # 运行状态
        self._fed = 0                    # 已处理样本数（16k）
        self._pre_roll: collections.deque = collections.deque(maxlen=18)   # ~0.56s 预卷
        self._raw_frames: collections.deque = collections.deque(maxlen=1250)  # 40 秒原始音频
        self._vad_origin = 0
        self._active = False
        self._utterance: list[np.ndarray] = []
        self._utterance_start = 0.0
        self._partial = ""
        self._last_final_jp: list[str] = []
        self._live = {"gen": 0, "sid": "", "busy": False, "last_req": 0.0, "text": "", "latency": 0.0}
        self._stream = None
        self._draft_engine: FinalASR | None = None
        self._draft_mode = "off"
        self._draft_busy = False
        self._draft_started = 0.0
        self._draft_next_ok = 0.0
        self._final_busy = 0
        self._final: FinalASR | None = None
        self._vad = None
        self._level_counter = 0          # sig_level 降采样计数器
        self._max_segment_samples = 0   # 在 _setup 里初始化，避免热路径每帧读配置
        self._vad_pending = np.zeros(0, dtype=np.float32)
        self._vad_window = 512
        self._queue_warned = False
        # 最近若干句的原始音频（sid → 16k float32），供单词本制作例句音频
        self.clips: collections.OrderedDict = collections.OrderedDict()
        self._clips_lock = threading.Lock()

    # ------------------------------------------------------------- 生命周期
    def _submit(self, pool, fn, *args):
        """往线程池投任务。线程池已经关了就当没这回事——停止瞬间的收尾任务丢掉没关系。"""
        if self._pools_closed:
            return
        try:
            return pool.submit(fn, *args)
        except RuntimeError:      # 池已关闭
            pass

    def _shutdown_pools(self) -> None:
        if self._pools_closed:
            return
        self._pools_closed = True
        for pool in (self._final_pool, self._draft_pool, self._trans_pool, self._live_pool, self._dictionary_pool):
            try:
                pool.shutdown(wait=True, cancel_futures=True)
            except Exception:  # noqa: BLE001
                pass

    def stop(self, max_wait: float = 1.5) -> None:
        """请求停止。默认不等太久，避免界面在「停止 / 切换设置」时卡住。

        真正的收尾（关线程池、放掉模型）在流水线线程自己退出时做，所以哪怕它还在
        加载模型也不会把任务投进已经关掉的线程池里。
        """
        self._stop.set()
        if self._capture:
            self._capture.stop()
        self.wait(int(max_wait * 1000))

    def pause(self, flag: bool) -> None:
        if flag:
            self._pause.set()
        else:
            self._reset_pending.set()
            self._pause.clear()

    # ------------------------------------------------------------- 主循环
    def run(self) -> None:  # noqa: C901
        try:
            try:
                self._setup()
            except Exception as e:  # noqa: BLE001
                self.sig_error.emit(str(e))
                self.sig_status.emit("启动失败")
                return

            self.sig_status.emit("正在聆听…")
            while not self._stop.is_set():
                try:
                    chunk, rms = self._queue.get(timeout=0.2)
                except queue.Empty:
                    self._report_translation_queue()
                    continue
                if self._stop.is_set():
                    break
                if self._pause.is_set():
                    continue
                if self._reset_pending.is_set():
                    self._reset_pending.clear()
                    self._pre_roll.clear()
                    self._active = False
                    self._utterance = []
                    self._vad_pending = np.zeros(0, dtype=np.float32)
                    self._vad.reset()
                    self._vad_origin = self._fed
                    self._raw_frames.clear()
                    self._live['gen'] += 1
                    if self._stream:
                        self._stream.reset()
                try:
                    self._process_chunk(chunk, rms)
                    self._report_translation_queue()
                except Exception as e:  # noqa: BLE001
                    self.sig_error.emit(f"处理音频出错：{e}")

            # 收尾：如果还有未完成的语音，做最后一次校对
            if self._active and self._utterance:
                self._finalize_utterance()
            self.sig_level.emit(0.0)
        finally:
            if self._capture:
                self._capture.stop()
                self._capture.join(timeout=2.0)
            # finished 代表所有模型工作也已结束。
            self._shutdown_pools()

    # ------------------------------------------------------------- 初始化
    def _setup(self) -> None:
        cfg = self.cfg
        # 0) 先定下整句校对引擎：草稿要不要和它共用同一份模型实例，取决于这里
        engine = "parakeet"
        cloud = {}
        if not FinalASR.available(engine):
            raise FileNotFoundError("日语识别模型不完整，请在实时字幕页重新下载")
        final_threads = int(cfg.get("asr.final_threads", 6))
        # 1) 实时出字：用唯一模型滚动识别
        want_mode = str(cfg.get("asr.draft_mode", "rolling"))
        if not bool(cfg.get("asr.partial", True)):
            want_mode = "off"
        self._draft_mode = "off"
        if want_mode != "off":
            self.sig_status.emit("正在加载日语识别模型…")
            # 草稿和整句校对共用唯一模型和原生服务进程。
            self._draft_engine = FinalASR("parakeet", num_threads=final_threads)
            self._draft_engine.load()
            self._draft_mode = "rolling"
        # 2) 静音检测
        import sherpa_onnx

        vad_path = MODELS / "silero_vad.onnx"
        if not vad_path.exists():
            raise FileNotFoundError("缺少 silero_vad.onnx，请在实时字幕页重新下载模型")
        vcfg = sherpa_onnx.VadModelConfig()
        vcfg.silero_vad.model = str(vad_path)
        vcfg.silero_vad.window_size = self._vad_window
        vcfg.silero_vad.threshold = float(cfg.get("vad.threshold", 0.5))
        vcfg.silero_vad.min_silence_duration = int(cfg.get("vad.min_silence_ms", 350)) / 1000.0
        vcfg.silero_vad.min_speech_duration = int(cfg.get("vad.min_speech_ms", 200)) / 1000.0
        vcfg.silero_vad.max_speech_duration = float(cfg.get("asr.max_segment_s", 24))
        vcfg.sample_rate = 16000
        vcfg.num_threads = 1
        self._vad = sherpa_onnx.VoiceActivityDetector(vcfg, buffer_size_in_seconds=60)
        # 3) 整句校对引擎（异步预加载）
        if (self._draft_mode == "rolling" and self._draft_engine is not None
                and self._same_engine(self._draft_engine.engine, engine)):
            # 共用上面已经加载好的那一份（草稿 ≠ 校对只是两个用途，模型是同一个）
            self._final = self._draft_engine
        else:
            self._final = FinalASR(engine, num_threads=final_threads, cloud=cloud)
        self._preload_final()
        if self._stop.is_set():
            return
        # 4) 音频采集
        self.sig_status.emit("正在打开音频设备…")
        self._capture = AudioCapture(
            source=str(cfg.get("audio.source", "loopback")),
            device_name=str(cfg.get("audio.device", "") or ""),
            on_chunk=self._on_audio,
            on_error=lambda m: self.sig_error.emit(m),
            block_ms=int(cfg.get("audio.block_ms", 80)),
            on_status=lambda m: self.sig_status.emit(m),
        )
        self._capture.start()
        self._fed = 0
        self._max_segment_samples = int(cfg.get("asr.max_segment_s", 24)) * 1000 // 80

    @staticmethod
    def _same_engine(a: str, b: str) -> bool:
        """两个角色能不能共用同一份模型实例：同名、而且是 sherpa 系离线模型才行。"""
        if a != b:
            return False
        # wisland 只带 Parakeet（sherpa 离线模型），可以共用
        return True

    def _preload_final(self) -> None:
        try:
            self._final.load()
            self.sig_status.emit("模型就绪，正在聆听…")
        except Exception as e:  # noqa: BLE001
            self.sig_error.emit(f"校对模型加载失败：{e}")
            raise

    # ------------------------------------------------------------- 音频处理
    def _on_audio(self, chunk: np.ndarray, rms: float) -> None:
        try:
            self._queue.put_nowait((chunk, rms))
        except queue.Full:
            if not self._queue_warned:
                self._queue_warned = True
                self.sig_error.emit("音频处理跟不上播放速度，请关闭实时草稿或减少后台程序")

    def _process_chunk(self, chunk: np.ndarray, rms: float) -> None:
        level = min(1.0, max(0.0, (20 * np.log10(rms + 1e-6) + 60) / 60)) if rms > 1e-6 else 0.0
        self._level_counter += 1
        if self._level_counter % 4 == 0:
            self.sig_level.emit(level)
        self._vad_pending = np.concatenate((self._vad_pending, chunk))
        while self._vad_pending.size >= self._vad_window:
            frame = self._vad_pending[:self._vad_window]
            self._vad_pending = self._vad_pending[self._vad_window:]
            self._process_frame(frame)

    def _process_frame(self, frame: np.ndarray) -> None:
        now = time.time()
        self._fed += frame.size
        self._raw_frames.append(frame.copy())
        # VAD 以固定窗口运行。整句必须使用 VAD 保存的音频，不能把队列直接 pop 掉。
        self._vad.accept_waveform(normalize_gain(frame, max_gain=6.0))
        speech = bool(self._vad.is_speech_detected())
        if speech and not self._active:
            self._active = True
            self._utterance = list(self._pre_roll)
            self._utterance_start = (self._fed - frame.size - sum(c.size for c in self._pre_roll)) / 16000
            self._live['gen'] += 1
            self._live.update(sid=f"L{self._live['gen']}", busy=False, last_req=0.0, text='')
            self._draft_next_ok = now + int(self.cfg.get('asr.draft_interval_ms', 900)) / 1000
        if self._active:
            self._utterance.append(frame)
        self._pre_roll.append(frame)
        if self._draft_mode == 'streaming' and self._stream is not None:
            text = self._stream.feed(frame)
            if text is not None and text != self._partial:
                self._partial = text
                self.sig_partial.emit(text)
                self._maybe_live_translate(now)
        while not self._vad.empty():
            segment = self._vad.front
            # VAD 接收的逐帧增益音频只用于检测；识别必须使用原始录音。
            # 否则每 32ms 一次的独立放大会改变音色，并放大停顿里的背景噪声。
            history = np.concatenate(self._raw_frames)
            history_start = self._fed - history.size
            segment_start = self._vad_origin + segment.start
            begin = max(history_start, segment_start - 6400)
            end = min(self._fed, segment_start + len(segment.samples) + 2560)
            audio = history[begin-history_start:end-history_start].copy()
            start = begin / 16000.0
            self._vad.pop()
            self._finalize_utterance(audio=audio, start=start)
        if self._active:
            self._maybe_rolling_draft(now)

    def _finalize_utterance(self, keep_active: bool = False,
                            audio: np.ndarray | None = None, start: float | None = None) -> None:
        if audio is None:
            audio = np.concatenate(self._utterance) if self._utterance else np.zeros(0, dtype=np.float32)
        live_text = self._partial
        self._utterance = []
        self._active = keep_active
        self._partial = ''
        self._live['gen'] += 1  # 已结束句子的慢草稿不能在最终结果之后重新冒出来
        self.sig_partial.emit('')
        self._draft_next_ok = 0.0
        if self._stream is not None:
            self._stream.reset()
        if audio.size < 4000 or self._stop.is_set():
            return
        t0 = self._utterance_start if start is None else start
        seg = Segment(sid=uuid.uuid4().hex[:8], jp='', t0=t0,
                      t1=t0 + audio.size / 16000.0, live_jp=live_text)
        self._submit(self._final_pool, self._run_final, seg, audio)

    def _run_final(self, seg: Segment, audio: np.ndarray) -> None:
        if self._stop.is_set():
            return
        self._final_busy += 1
        try:
            try:
                context = ("\n".join(self._last_final_jp[-3:])
                           if self.cfg.get("asr.context_prompt", True) else "")
                result = self._final.transcribe(audio, context)
            except Exception as e:  # noqa: BLE001
                self.sig_error.emit(f"整句识别失败：{e}")
                return
            self._emit_final(seg, result, audio)
        finally:
            self._final_busy -= 1

    def get_clip(self, sid: str):
        with self._clips_lock:
            return self.clips.get(sid)

    def _emit_final(self, seg: Segment, result, audio: np.ndarray | None = None) -> None:
        text = result.text.strip()
        if self._stop.is_set():
            return
        if not text:
            self.sig_partial.emit("")
            return
        seg.jp = text
        seg.asr_seconds = result.seconds
        if audio is not None:
            with self._clips_lock:
                self.clips[seg.sid] = audio
                while len(self.clips) > 80:
                    self.clips.popitem(last=False)
        seg.rtf = result.rtf
        context = self._context_lines()
        self._last_final_jp.append(text)
        if len(self._last_final_jp) > 8:
            self._last_final_jp = self._last_final_jp[-8:]
        self.sig_segment.emit(seg)
        self.sig_stats.emit({"rtf": round(result.rtf, 2), "asr_ms": int(result.seconds * 1000),
                             "audio_s": round(result.audio_seconds, 1)})
        if self.cfg.get("translate.enabled", True):
            sid = seg.sid
            self.enqueue_translation(sid, text, context)

    # ------------------------------------------------------------- 滚动草稿
    def _maybe_rolling_draft(self, now: float) -> None:
        if self._draft_mode != "rolling" or self._draft_engine is None or self._draft_busy:
            return
        if self._final_busy:
            return          # 整句校对才是要用的结果，草稿先让路
        if now < self._draft_next_ok:
            return
        total = sum(len(c) for c in self._utterance)
        if total < int(16000 * 0.7):
            return
        self._draft_busy = True
        self._draft_started = now
        gen = self._live["gen"]
        audio = np.concatenate(self._utterance)
        self._submit(self._draft_pool, self._run_draft, gen, audio)

    def _run_draft(self, gen: int, audio: np.ndarray) -> None:
        text = ""
        try:
            result = self._draft_engine.transcribe(audio)
            text = result.text.strip()
        except Exception:  # noqa: BLE001
            text = ""
        finally:
            self._draft_busy = False
            # 这一趟花了多久，下一趟就按比例多等一会儿：草稿最多吃掉 DRAFT_CPU_BUDGET 的时间。
            # （以前是固定 0.6 秒一次，一句话越长重识别越慢，最后会把 CPU 全占满）
            spent = max(0.0, time.time() - self._draft_started)
            interval = int(self.cfg.get("asr.draft_interval_ms", 600)) / 1000.0
            self._draft_next_ok = self._draft_started + max(interval, spent / DRAFT_CPU_BUDGET)
        if not text or gen != self._live["gen"] or not self._active or self._final_busy:
            return
        if text != self._partial:
            self._partial = text
            self.sig_partial.emit(text)
            self._maybe_live_translate(time.time())

    # ------------------------------------------------------------- 翻译
    def translation_generation(self) -> int:
        with self._translation_state_lock:
            return self._translation_generation

    def set_translation_mode(self, mode: str, force: bool = False) -> None:
        """只切换翻译引擎，语音采集和已加载的日语识别模型继续运行。"""
        mode = "ai" if mode == "ai" else "dictionary"
        with self._translation_state_lock:
            if mode == self._translation_mode and not force:
                return
            self._translation_mode = mode
            self._translation_generation += 1
            self._pending_live.clear()
            self._failed_translations.clear()
            self._live.update(busy=False, text="", last_req=0.0, latency=0.0)
            latest = self._latest_final
        self._maybe_live_translate(time.time())
        if latest is not None and self.cfg.get("translate.enabled", True):
            self.enqueue_translation(*latest)

    def _translation_obsolete(self, generation: int) -> bool:
        return self._stop.is_set() or generation != self.translation_generation()

    def _publish_translation(self, sid: str, text: str, final: bool, generation: int, source: str) -> None:
        with self._translation_state_lock:
            if self._translation_obsolete(generation):
                return
            signal = self.sig_final_zh if final else self.sig_live_zh
            signal.emit(sid, text)
            # 服务层在 Qt 队列交付时再次核对代次，旧模式已入队的增量也不能回流。
            self.sig_translation_result.emit(sid, text, final, generation, source)

    def _context_lines(self) -> list[str]:
        n = int(self.cfg.get("translate.context_lines", 3))
        return self._last_final_jp[-n:] if n > 0 else []

    def _report_translation_queue(self, force=False):
        now = time.monotonic()
        if not force and now - self._last_queue_report < 1.0:
            return
        self._last_queue_report = now
        with self._translation_state_lock:
            pending = len(self._pending_final)
            oldest = max(0.0, now - min(self._pending_final.values())) if pending else 0.0
            failed = len(self._failed_translations)
        self.sig_translate_queue.emit({"pending": pending, "oldest_s": round(oldest), "failed": failed})

    def _has_final_pending(self):
        with self._translation_state_lock:
            return bool(self._pending_final)

    def enqueue_translation(self, sid, text, context=None):
        if self._stop.is_set() or not text.strip():
            return
        with self._translation_state_lock:
            generation = self._translation_generation
            mode = self._translation_mode
            key = (generation, sid)
            self._latest_final = (sid, text, context)
            if key in self._pending_final:
                return
            self._pending_final[key] = time.monotonic()
        self._report_translation_queue(True)
        pool = self._dictionary_pool if mode == "dictionary" else self._trans_pool
        future = self._submit(pool, self._run_translate_final, sid, text, context, generation, mode)
        def finished(_future=None):
            with self._translation_state_lock:
                self._pending_final.pop(key, None)
            self._report_translation_queue(True)
        if future is None:
            finished()
        else:
            future.add_done_callback(finished)

    def _run_translate_final(self, sid: str, text: str, context: list[str] | None = None,
                             generation: int | None = None, mode: str | None = None) -> None:
        self._translate_final_locked(sid, text, context, generation, mode)

    def _translate_final_locked(self, sid, text, context, generation=None, mode=None):
        if generation is None:
            generation = self.translation_generation()
        if self._translation_obsolete(generation):
            return
        translator = Translator(self.cfg, mode=mode or self._translation_mode)
        t0 = time.monotonic()
        error = None
        for attempt in range(2):
            parts = []
            last_emit = [0.0]
            def delta(piece):
                parts.append(piece)
                now = time.monotonic()
                if now - last_emit[0] >= 0.04:
                    self._publish_translation(sid, ''.join(parts), True, generation, text)
                    last_emit[0] = now
            control = TranslationStream(delta, lambda: self._translation_obsolete(generation),
                                        seconds=max(30.0, min(90.0, len(text) * 0.6)),
                                        read_timeout=15.0)
            try:
                control.checkpoint()
                out = translator.translate(text, context or [], on_delta=control)
                control.checkpoint()
                break
            except TranslationCancelled:
                return
            except Exception as exc:
                if self._translation_obsolete(generation):
                    return
                error = exc
                # Retry the same configured service once; never silently change models.
                if translator.mode == "dictionary" or attempt or any(code in str(exc) for code in ("API Key", "余额", "无权限")):
                    with self._translation_state_lock:
                        self._failed_translations[sid] = str(exc)
                    self.sig_translate_failed.emit(sid, str(exc))
                    self.sig_translation_error.emit(f"翻译失败：{exc}", generation)
                    return
                if self._stop.wait(0.2):
                    return
        else:
            return
        if self._translation_obsolete(generation):
            return
        with self._translation_state_lock:
            self._failed_translations.pop(sid, None)
        self._publish_translation(sid, out, True, generation, text)
        self.sig_translate_info.emit({"provider": translator.last_provider, "seconds": round(time.monotonic() - t0, 1),
                                      "sid": sid, "usage": translator.last_usage})

    def _maybe_live_translate(self, now: float) -> None:
        if not self.cfg.get("translate.live", True) or not self.cfg.get("translate.enabled", True):
            return
        live = self._live
        text = self._partial.strip()
        with self._translation_state_lock:
            mode = self._translation_mode
            generation = self._translation_generation
        if not text or text == live["text"]:
            return
        if mode == "dictionary":
            # 词库随每次识别修订更新，包括短句、等长替换及缩短，不套用 AI 请求节流。
            self._queue_live_translation(live["gen"], live["sid"], text, generation, mode, now)
            return
        interval = int(self.cfg.get("translate.live_min_interval_ms", 1100)) / 1000.0
        min_new = int(self.cfg.get("translate.live_min_new_chars", 2))
        if live["busy"]:
            return
        if len(text) < 6:
            return  # 太短的草稿容易翻出乱码，等积累一点再翻
        if len(text) - len(live["text"]) < min_new:
            return
        # 实测的翻译耗时决定节奏：本地模型一句要 2 秒，那就至少隔 2.4 秒再发下一句，
        # 否则草稿翻译会把本地模型（和 CPU）排满，整句翻译只能排队等 —— 越看越卡。
        gap = max(interval, float(live.get("latency") or 0.0) * LIVE_DUTY_GAP)
        if now - live["last_req"] < gap:
            return
        self._queue_live_translation(live["gen"], live["sid"], text, generation, mode, now)

    def _queue_live_translation(self, gen, sid, text, generation, mode, now):
        with self._translation_state_lock:
            if self._translation_obsolete(generation):
                return
            self._live.update(busy=True, last_req=now, text=text)
            # 每个引擎只保留最新草稿，词库加载时积累的旧文本不会依次排队。
            self._pending_live[mode] = (gen, sid, text, generation, mode)
            if mode in self._live_workers:
                return
            self._live_workers.add(mode)
            self._live_task_inflight = True
            pool = self._dictionary_pool if mode == "dictionary" else self._live_pool
            if self._submit(pool, self._drain_live_translations, mode) is None:
                self._live_workers.discard(mode)
                self._live_task_inflight = bool(self._live_workers)
                self._live["busy"] = False

    def _drain_live_translations(self, mode):
        while True:
            with self._translation_state_lock:
                task = self._pending_live.pop(mode, None)
                if task is None or self._stop.is_set():
                    self._live_workers.discard(mode)
                    self._live_task_inflight = bool(self._live_workers)
                    return
            self._run_translate_live(*task)

    def _run_translate_live(self, gen: int, sid: str, text: str,
                            generation: int | None = None, mode: str | None = None) -> None:
        if generation is None:
            generation = self.translation_generation()
        mode = mode or self._translation_mode
        shared = False          # API 可并发，草稿不必等整句
        def obsolete():
            return (self._translation_obsolete(generation) or self._pause.is_set() or not self._active
                    or gen != self._live["gen"] or (shared and self._has_final_pending())
                    or (mode == "dictionary" and text != self._partial.strip()))
        acquired = False
        ran = False
        t0 = time.monotonic()
        out = ""
        translator = Translator(self.cfg, mode=mode)
        try:
            if obsolete():
                return
            if shared:
                acquired = self._translate_gate.acquire(blocking=False)
                if not acquired or obsolete():
                    return
            ran = True
            parts = []
            last_emit = [0.0]
            def delta(piece):
                parts.append(piece)
                now = time.monotonic()
                if now - last_emit[0] >= 0.04:
                    self._publish_translation(sid, ''.join(parts), False, generation, text)
                    last_emit[0] = now
            control = TranslationStream(delta, obsolete, seconds=10.0, read_timeout=6.0)
            out = translator.translate(text, self._context_lines(), on_delta=control)
            control.checkpoint()
            if out and out.count("*") < 4 and "＊＊" not in out:
                self._publish_translation(sid, out, False, generation, text)
                self.sig_translate_info.emit({"provider": translator.last_provider, "seconds": round(time.monotonic() - t0, 1),
                                              "live": True, "usage": translator.last_usage})
        except TranslationCancelled:
            pass
        except Exception:
            # Optional preview failures must not stop final translation or occupy the slot forever.
            pass
        finally:
            if acquired:
                self._translate_gate.release()
            if gen == self._live["gen"] and generation == self.translation_generation() and text == self._live["text"]:
                self._live["busy"] = False
            if ran and generation == self.translation_generation():
                spent = max(0.0, time.monotonic() - t0)
                old = float(self._live.get("latency") or 0.0)
                self._live["latency"] = spent if old <= 0 else round(old * 0.6 + spent * 0.4, 3)
