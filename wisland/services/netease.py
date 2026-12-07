# -*- coding: utf-8 -*-
"""网易云音乐播放状态：读取本地日志 cloudmusic.elog（无需插件、无需开启 SMTC）。

网易云 PC 版 3.x 默认不向 Windows 系统媒体控件（SMTC）报告播放信息；即使在设置里打开「开启SMTC」，
也不提供播放进度。但它会把播放事件写进 %LOCALAPPDATA%\\NetEase\\CloudMusic\\cloudmusic.elog：
  - "checkPlayPrivilege" / "playOneTrackInPlayingList"  当前歌曲（id / 歌名 / 歌手 / 专辑 / 时长 / 封面）
  - "native播放资源load完成"                              真正开始出声
  - "setPlayingPosition", 秒                             拖动进度条后的位置
  - "native播放state", 1|2|…                             1 = 播放，2 = 暂停，其它 = 停止
  - "stop playId=" / "native播放结束" / "onPlayEnd handle reason"  停止 / 一曲结束（带 playedTime）
  - "setPlaying","enter nativePlay"                     起播（恢复播放没有日志样本，主要靠音频会话 / SMTC 判断）
3.x 的日志里没有暂停与恢复事件，暂停时的状态改由系统音频会话（IAudioSessionControl）判断。
日志是逐字节替换编码的（解码公式来自社区项目 netease-cloudmusic-detector，MIT）。

只解析歌名 / 歌手 / 专辑 / 时长 / 歌曲 id / 封面 / 进度；日志里带签名的播放地址不会被读取或保存。
"""
from __future__ import annotations

import ctypes
import json
import os
import re
import threading
import time

import psutil

try:
    from pycaw.utils import AudioUtilities as _AudioUtilities
except Exception:  # noqa: BLE001
    try:
        from pycaw.pycaw import AudioUtilities as _AudioUtilities   # 旧版 pycaw 没有 pycaw.utils
    except Exception:  # noqa: BLE001  pycaw 缺失时不做会话判定，行为与旧版一致
        _AudioUtilities = None

ELOG = os.path.expandvars(r"%LOCALAPPDATA%\NetEase\CloudMusic\cloudmusic.elog")
PRELOAD_BYTES = 4 * 1024 * 1024     # 启动时只回看日志末尾这么多字节
MAX_CARRY = 1024 * 1024
_AUDIO_ACTIVE = 1                   # AudioSessionState.Active
PROBE_PLAY_S = 2.0                  # 播放中多久探测一次音频会话
PROBE_PAUSE_S = 2.0                 # 暂停中多久探测一次（恢复播放靠它发现，2 秒够快且开销很小）

# 解码表：密文字节 -> 明文字节
_TABLE = bytes(((((b >> 4) ^ (((b & 15) + 8) % 16)) % 16) * 16 + (b >> 6) * 4 + ((~(b >> 4)) & 3)) & 0xFF
               for b in range(256))
_INV = bytearray(256)
for _b in range(256):
    _INV[_TABLE[_b]] = _b
NEWLINE = _INV[0x0A]                 # 日志里的换行也是编码过的

_HEADER = re.compile(r"^\[(\d+):(\d+):(\d{4}/\d{6}):(\d+):([A-Z]+):")
_SEEK = re.compile(r'"setPlayingPosition"\s*,\s*(-?\d+(?:\.\d+)?)')
_STATE = re.compile(r'"native[^"]*state"\s*,\s*(\d+)')
_STOP = re.compile(r'"stop playId="\s*,\s*"([^"]*)"')
_EXIT = re.compile(r"Process\s+(\d+)\s+exited")

_k32 = ctypes.WinDLL("kernel32")
_k32.GetTickCount64.restype = ctypes.c_ulonglong


def _event_mono(tick_ms: int) -> float:
    """日志头里的时间戳是开机以来的毫秒数（GetTickCount），换算成 time.monotonic()。"""
    return time.monotonic() - max(0.0, (_k32.GetTickCount64() - tick_ms) / 1000.0)


def _json(line: str):
    a, b = line.find("{"), line.rfind("}")
    if a < 0 or b <= a:
        return None
    try:
        return json.loads(line[a:b + 1])
    except ValueError:
        return None


def _track(data) -> dict | None:
    if not isinstance(data, dict):
        return None
    t = data.get("track") if isinstance(data.get("track"), dict) else data
    if not t.get("id"):
        return None
    album = t.get("album") if isinstance(t.get("album"), dict) else {}
    artists = t.get("artists") if isinstance(t.get("artists"), list) else []
    return {
        "id": str(t["id"]),
        "title": str(t.get("name") or ""),
        "artist": " / ".join(str(a.get("name")) for a in artists if isinstance(a, dict) and a.get("name")),
        "album": str(album.get("name") or ""),
        "duration": (float(t.get("duration") or 0) / 1000.0),
        "cover": str(album.get("picUrl") or ""),
    }


class NeteaseLog:
    """在媒体线程里定期调用 poll()；snapshot() 返回当前播放状态（没有在播的网易云时为 None）。"""

    def __init__(self, path: str = ELOG):
        self.path = path
        self._lock = threading.Lock()
        self._offset = -1
        self._carry = b""
        self._probe_ok = _AudioUtilities is not None   # 音频会话探测可用（一次失败永久停用）
        self._com = False                              # 媒体线程里的 COM 只初始化一次
        self._reset()

    def _reset(self):
        self.track: dict | None = None
        self.playing = False
        self.pos = 0.0              # 暂停时的位置；播放时为 anchor 时刻的位置
        self.anchor = 0.0           # 播放中：位置 = pos + (now - anchor)
        self.anchored = False
        self.pid = 0
        self._probe_t = 0.0
        self._probe_hits = 0
        self._probe_active = 0.0    # 最后一次确认音频会话 Active 的时刻（冻结时用它）
        self._ended = False         # 本首歌已播完（用于单曲循环 / 重播同 id 的复位）
        self._stop_at = 0.0         # 最近一次停止 / 结束的日志时刻（切歌时忽略紧跟的 setPlaying）

    # ---------------- 读取 ----------------
    def poll(self, smtc_playing: bool | None = None):
        try:
            size = os.path.getsize(self.path)
        except OSError:
            self._offset = -1
            self._reset()
            return
        with self._lock:
            if self._offset < 0 or size < self._offset:          # 首次 / 日志被重建
                self._reset()
                start = max(0, size - PRELOAD_BYTES)
                self._carry = b""
                self._read(start, size, skip_partial=start > 0)
            elif size > self._offset:
                self._read(self._offset, size)
            self._offset = size
            self._sync_playback(smtc_playing)

    def _read(self, start: int, end: int, skip_partial: bool = False):
        try:
            with open(self.path, "rb") as f:
                f.seek(start)
                buf = f.read(end - start)
        except OSError:
            return
        if skip_partial:                          # 从中间开始读：丢掉第一段不完整的行
            i = buf.find(bytes([NEWLINE]))
            buf = buf[i + 1:] if i >= 0 else b""
        buf = self._carry + buf
        cut = buf.rfind(bytes([NEWLINE]))
        if cut < 0:
            self._carry = buf[-MAX_CARRY:]
            return
        self._carry = buf[cut + 1:][-MAX_CARRY:]
        text = buf[:cut + 1].translate(_TABLE).decode("utf-8", "replace")
        for line in text.split("\n"):
            self._line(line)

    # ---------------- 状态机 ----------------
    def _now_pos(self, at: float) -> float:
        return self.pos + max(0.0, at - self.anchor) if self.playing else self.pos

    def _freeze(self, at: float):
        """暂停/停止/切歌：把外推位置定住，恢复播放时从这里继续。"""
        if self.playing:
            self.pos = self._now_pos(at)
            self.playing = False
        self.anchor, self.anchored = at, True

    def _resume(self, at: float):
        """从冻结位置继续，不把停顿时长算进进度。"""
        if not self.playing:
            self.anchor, self.playing = at, True
        # 已有明确进度：同一首歌中途再出现一次 load 完成（换音质 / 换输出设备）不要打回 0
        self.anchored = True

    def _line(self, line: str):
        if not line.startswith("[") or "【playing】" not in line and "exit" not in line:
            return
        m = _HEADER.match(line)
        if not m:
            return
        pid, at = int(m.group(1)), _event_mono(int(m.group(4)))
        if "exitApp" in line:
            self._reset()
            return
        ex = _EXIT.search(line)
        if ex:
            if self.pid and int(ex.group(1)) == self.pid:
                self._reset()
            return
        if '"checkPlayPrivilege"' in line or '"playOneTrackInPlayingList"' in line:
            t = _track(_json(line))
            if t and self.track and t["id"] == self.track["id"] and self._ended:
                # 单曲循环 / 重播同一首：结束之后又起播，从 0 重新计时
                self.playing, self.pos, self.anchor, self.anchored, self._ended = True, 0.0, at, False, False
                self._probe_active = 0.0
            elif t and (self.track is None or t["id"] != self.track["id"]):
                self.track, self.pid = t, pid
                self.playing = '"playOneTrackInPlayingList"' in line
                self.pos, self.anchor, self.anchored = 0.0, at, False
                self._probe_active = 0.0                 # 新歌：别拿上一首的 Active 时刻去冻结
                self._ended = False
            elif t and self.track and not self.track.get("title"):
                self.track.update({k: v for k, v in t.items() if v})
            return
        sk = _SEEK.search(line)
        if sk:
            self.pos, self.anchor, self.anchored = max(0.0, float(sk.group(1))), at, True
            return
        stt = _STATE.search(line)
        if stt:
            # 1 = 播放，2 = 暂停，0/3/4… = 停止；暂停与停止都冻结在当前位置
            if stt.group(1) == "1":
                self._resume(at)
            else:
                self._freeze(at)
            return
        if _STOP.search(line):
            self._stop_at = at
            self._freeze(at)
            return
        if "native播放结束" in line or "onPlayEnd handle reason" in line:
            d = _json(line)
            ended = isinstance(d, dict) and d.get("reason") == "end"
            played = None
            if ended:
                try:
                    played = max(0.0, float(d.get("playedTime")) / 1000.0)
                except (TypeError, ValueError):
                    played = None
            self._stop_at = at
            self._freeze(at)
            if played is not None:                  # 一曲结束：位置定在真正播完的位置
                self.pos = played
            if ended:                               # 标记播完：同 id 再次起播时复位到 0
                self._ended = True
            return
        if '"setPlaying"' in line and "enter nativePlay" in line:
            # stop / 结束后的 setPlaying 是切歌起播：1 秒内不把刚冻结的状态翻回播放
            if self.track and at - self._stop_at > 1.0:
                self._resume(at)
            return
        if '"native' in line and "load" in line and "完成" in line:
            d = _json(line) or {}
            sid = str(d.get("songId") or "")
            if self.track and sid == self.track["id"] and self.playing and not self.anchored:
                self.pos, self.anchor = 0.0, at          # 缓冲结束、真正出声：校正进度
            elif sid and (self.track is None or sid != self.track["id"]):
                self.track = {"id": sid, "title": "", "artist": "", "album": "", "duration": 0.0, "cover": ""}
                self.playing, self.pos, self.anchor, self.anchored, self.pid = True, 0.0, at, False, pid
                self._probe_active = 0.0                 # 新歌：别拿上一首的 Active 时刻去冻结
                self._ended = False

    # ---------------- 播放状态探测 ----------------
    def _sync_playback(self, hint: bool | None):
        """SMTC 有明确状态时以它为准；没有 hint 才用音频会话判断（两者不互相翻回）。"""
        now = time.monotonic()
        if hint is not None:                    # SMTC 有明确状态时以它为准，不再跑音频探测
            if bool(hint) != self.playing:
                if hint:
                    self._resume(now)
                else:
                    self._freeze(now)
            return
        self._probe_audio(now)

    def _probe_audio(self, now: float):
        """用系统音频会话状态判断播放 / 暂停：网易云 3.x 的日志里没有暂停事件。"""
        if not self._probe_ok or not self.track or not self.pid:
            return
        wait = PROBE_PLAY_S if self.playing else PROBE_PAUSE_S
        if now - self._probe_t < wait:
            return
        self._probe_t = now
        state = self._session_state()
        if state is None:
            return
        if state:
            self._probe_active = now                    # 记下最后一次确认在出声的时刻
            self._probe_hits = 0
            self._resume(now)
        elif self.playing:
            self._probe_hits += 1
            if self._probe_hits >= 2:               # 连续两次 Inactive 才冻结，避免缓冲 / 切歌瞬间误判
                # 冻结点取最后一次确认在出声的时刻，避免把两次探测间隔算进进度
                self._freeze(self._probe_active or now)
                self._probe_active = 0.0
                self._probe_hits = 0
        else:
            self._probe_hits = 0

    def _session_state(self):
        """True = 在播，False = 暂停 / 停止，None = 无法判断（没找到会话或出错）。"""
        if not self._probe_ok or _AudioUtilities is None:
            return None
        try:
            if not self._com:
                import comtypes
                try:
                    comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
                except Exception:  # noqa: BLE001
                    try:
                        comtypes.CoInitialize()
                    except Exception:  # noqa: BLE001  已被其它库初始化：沿用现有套间
                        pass
                self._com = True                    # 只在媒体线程里做一次（守护线程，不反初始化）
            sessions = list(_AudioUtilities.GetAllSessions())
            found = False
            # 第一遍只比进程号：不碰 sess.Process，权限不足的进程也能判
            for sess in sessions:
                try:
                    if int(getattr(sess, "ProcessId", 0) or 0) != self.pid:
                        continue
                    found = True
                    if int(getattr(sess, "State", 0)) == _AUDIO_ACTIVE:
                        return True
                except Exception:  # noqa: BLE001  单个会话读不到就跳过
                    continue
            # 第二遍按进程名兜底（播放器重启后进程号对不上）
            if not found:
                for sess in sessions:
                    try:
                        proc = getattr(sess, "Process", None)
                        name = (proc.name() or "").lower() if proc is not None else ""
                        if "cloudmusic" not in name:
                            continue
                        found = True
                        if int(getattr(sess, "State", 0)) == _AUDIO_ACTIVE:
                            return True
                    except Exception:  # noqa: BLE001  权限不足等：跳过这一项
                        continue
            return False if found else None        # 一个都没找到：可能走了别的输出设备，不判断
        except Exception as e:  # noqa: BLE001  一次失败永久停用，不拖慢 0.7 秒轮询
            self._probe_ok = False
            print(f"[netease] 音频会话探测已停用：{e}")
            return None

    # ---------------- 输出 ----------------
    def snapshot(self) -> dict | None:
        with self._lock:
            t = self.track
            if not t or not t.get("title"):
                return None
            if self.pid and not psutil.pid_exists(self.pid):
                self._reset()
                return None
            now = time.monotonic()
            pos = self._now_pos(now)
            if t["duration"]:
                pos = min(pos, t["duration"])
            return {"song_id": t["id"], "title": t["title"], "artist": t["artist"], "album": t["album"],
                    "duration": t["duration"], "cover": t["cover"], "playing": self.playing,
                    "position": pos, "stamp": now}
