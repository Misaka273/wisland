# -*- coding: utf-8 -*-
"""毛玻璃背景。

后台线程用 GDI StretchBlt(HALFTONE) 把灵动岛身后的屏幕区域直接缩成很小的图（灵动岛自身已设为
不进入截图），再做一次平均模糊；主线程绘制时用平滑放大的纹理画刷填充形状 —— 边缘抗锯齿、任意形状。
截屏要等 DWM 回读（10~30ms），所以绝不能放在 UI 线程里。
"""
from __future__ import annotations

import ctypes
import threading
import time
from ctypes import wintypes as W

from PySide6 import QtCore, QtGui

from .backdrop_capture import grab_behind_tiny

WDA_EXCLUDEFROMCAPTURE = 0x11
DOWN = 12  # 缩小倍数（越大越糊）

_u32 = ctypes.WinDLL("user32")
_gdi = ctypes.WinDLL("gdi32")
_u32.GetDC.restype = W.HDC
_u32.GetDC.argtypes = [W.HWND]
_u32.ReleaseDC.argtypes = [W.HWND, W.HDC]
_u32.SetWindowDisplayAffinity.restype = W.BOOL
_u32.SetWindowDisplayAffinity.argtypes = [W.HWND, W.DWORD]
_u32.GetSystemMetrics.restype = ctypes.c_int
_u32.GetSystemMetrics.argtypes = [ctypes.c_int]
_gdi.CreateCompatibleDC.restype = W.HDC
_gdi.CreateCompatibleDC.argtypes = [W.HDC]
_gdi.CreateDIBSection.restype = W.HBITMAP
_gdi.CreateDIBSection.argtypes = [W.HDC, ctypes.c_void_p, W.UINT, ctypes.POINTER(ctypes.c_void_p), W.HANDLE, W.DWORD]
_gdi.SelectObject.restype = W.HGDIOBJ
_gdi.SelectObject.argtypes = [W.HDC, W.HGDIOBJ]
_gdi.DeleteObject.argtypes = [W.HGDIOBJ]
_gdi.DeleteDC.argtypes = [W.HDC]
_gdi.SetStretchBltMode.argtypes = [W.HDC, ctypes.c_int]
_gdi.SetBrushOrgEx.argtypes = [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
_gdi.StretchBlt.argtypes = [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                            W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.DWORD]
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
HALFTONE = 4
REMOTE_PROBE_S = 2.0
REMOTE_PROCESS_NAMES = frozenset({"gameviewer.exe", "gameviewerserver.exe", "gameviewerservice.exe"})

try:
    _wtsapi32 = ctypes.WinDLL("wtsapi32")
    _wtsapi32.WTSQuerySessionInformationW.restype = W.BOOL
    _wtsapi32.WTSQuerySessionInformationW.argtypes = [
        W.HANDLE, W.DWORD, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(W.DWORD)]
    _wtsapi32.WTSFreeMemory.argtypes = [ctypes.c_void_p]
except (OSError, AttributeError):
    _wtsapi32 = None


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", W.DWORD), ("biWidth", W.LONG), ("biHeight", W.LONG), ("biPlanes", W.WORD),
                ("biBitCount", W.WORD), ("biCompression", W.DWORD), ("biSizeImage", W.DWORD),
                ("biXPelsPerMeter", W.LONG), ("biYPelsPerMeter", W.LONG), ("biClrUsed", W.DWORD),
                ("biClrImportant", W.DWORD)]


def exclude_from_capture(hwnd: int, on: bool = True) -> bool:
    try:
        return bool(_u32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if on else 0))
    except Exception:  # noqa: BLE001
        return False


def _remote_session_active() -> bool:
    """检测当前会话的远程桌面 / 远程控制，不枚举其他用户会话。"""
    try:
        if _u32.GetSystemMetrics(0x1000) or _u32.GetSystemMetrics(0x2001):
            return True                 # SM_REMOTESESSION / SM_REMOTECONTROL
    except Exception:  # noqa: BLE001
        pass
    if _wtsapi32 is None:
        return False
    data, size = ctypes.c_void_p(), W.DWORD()
    try:
        # WTS_CURRENT_SESSION / WTSClientProtocolType：0 为本地控制台，2 为 RDP。
        if _wtsapi32.WTSQuerySessionInformationW(None, 0xFFFFFFFF, 16,
                                                ctypes.byref(data), ctypes.byref(size)):
            if data.value and size.value >= ctypes.sizeof(ctypes.c_ushort):
                return ctypes.cast(data, ctypes.POINTER(ctypes.c_ushort)).contents.value != 0
    except Exception:  # noqa: BLE001
        pass
    finally:
        if data.value:
            try:
                _wtsapi32.WTSFreeMemory(data)
            except Exception:  # noqa: BLE001
                pass
    return False


def _known_remote_tool_running() -> bool:
    """只读取已确认远控程序的进程名；由毛玻璃后台线程低频调用。"""
    try:
        import psutil
    except ImportError:
        return False
    try:
        for process in psutil.process_iter(["name"]):
            try:
                if (process.info.get("name") or "").casefold() in REMOTE_PROCESS_NAMES:
                    return True
            except (psutil.Error, OSError):
                continue
    except (psutil.Error, OSError):
        pass
    return False


def _remote_environment() -> bool:
    return _remote_session_active() or _known_remote_tool_running()


def _blur(img: QtGui.QImage) -> QtGui.QImage:
    """3x3 平均：第 k 张以 1/k 不透明度叠加（SourceOver），结果正好是平均值，不会变亮。"""
    out = img.copy()
    p = QtGui.QPainter(out)
    k = 1
    for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1), (-1, -1), (1, 1), (-1, 1), (1, -1)):
        k += 1
        p.setOpacity(1 / k)
        p.drawImage(dx, dy, img)
    p.end()
    return out


def grab_tiny(px: int, py: int, pw: int, ph: int, tw: int, th: int) -> QtGui.QImage | None:
    """物理像素区域 -> tw x th 的缩略图（HALFTONE 面积平均）。线程安全。"""
    sdc = _u32.GetDC(None)
    if not sdc:
        return None
    mdc = _gdi.CreateCompatibleDC(sdc)
    bmi = BITMAPINFOHEADER(ctypes.sizeof(BITMAPINFOHEADER), tw, -th, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hbmp = _gdi.CreateDIBSection(mdc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
    img = None
    try:
        if hbmp and bits.value:
            old = _gdi.SelectObject(mdc, hbmp)
            _gdi.SetStretchBltMode(mdc, HALFTONE)
            _gdi.SetBrushOrgEx(mdc, 0, 0, None)
            if _gdi.StretchBlt(mdc, 0, 0, tw, th, sdc, px, py, pw, ph, SRCCOPY):   # 不用 CAPTUREBLT：它会让分层窗口闪烁
                buf = ctypes.string_at(bits.value, tw * th * 4)
                img = QtGui.QImage(buf, tw, th, tw * 4, QtGui.QImage.Format.Format_RGB32).copy()
            _gdi.SelectObject(mdc, old)
    finally:
        if hbmp:
            _gdi.DeleteObject(hbmp)
        _gdi.DeleteDC(mdc)
        _u32.ReleaseDC(None, sdc)
    return img


class Backdrop(QtCore.QObject):
    """后台截取 + 模糊。主线程调用 request() 告知要覆盖的区域，结果通过 ready 信号回到主线程。"""
    ready = QtCore.Signal(bool)          # changed

    def __init__(self):
        super().__init__()
        # (模糊小图, 对应的全局逻辑区域, 亮度)；整体替换，主线程读到的总是一致的一组
        self.state: tuple = (None, QtCore.QRect(), 0.5)
        self._sig = None
        self._lock = threading.Lock()
        self._want: tuple | None = None     # (逻辑区域, 物理区域)
        self._interval = 0.1
        self._wake = threading.Event()
        self._stop = False
        self._thread = threading.Thread(target=self._run, name="wisland-glass", daemon=True)
        # 捕获配置与短暂的原生属性写入串行；不把 GDI 或进程扫描放进此锁。
        self._capture_lock = threading.RLock()
        self.hwnd = 0
        self.self_exclude = False
        self._remote_mode = "auto"
        self._remote_compatible = False
        self._remote_probe_at = 0.0
        self._remote_detected = False
        self._capture_generation = 0
        self._affinity = None
        self._started = False

    def start(self):
        if not self._started:
            self._started = True
            self._thread.start()

    @property
    def tiny(self):
        return self.state[0]

    @property
    def rect(self):
        return self.state[1]

    @property
    def luminance(self):
        return self.state[2]

    def stop(self):
        self._stop = True
        self._wake.set()

    @property
    def remote_compatible(self) -> bool:
        return self._remote_compatible

    def configure_capture(self, hwnd: int, visible: bool, remote_mode: str = "auto"):
        """主线程配置捕获模式；远控检测和背景采样仍由后台线程执行。"""
        mode = remote_mode if remote_mode in ("auto", "on", "off") else "auto"
        with self._capture_lock:
            hwnd, visible = int(hwnd or 0), bool(visible)
            if (hwnd, visible, mode) == (self.hwnd, self.self_exclude, self._remote_mode):
                return
            if mode != self._remote_mode:
                self._remote_probe_at = 0.0
            self.hwnd, self.self_exclude, self._remote_mode = hwnd, visible, mode
            self._capture_generation += 1
            # 开启强制兼容可立即阻止新采样；自动检测只在后台查询。
            if not visible or mode == "off":
                self._remote_compatible = False
            elif mode == "on":
                self._remote_compatible = True
            self._write_affinity(hwnd, not visible)
        self._wake.set()

    def _write_affinity(self, hwnd: int, excluded: bool):
        """调用方持有 _capture_lock，只在属性真正变化时写入。"""
        affinity = (hwnd, bool(excluded))
        if hwnd and affinity != self._affinity and exclude_from_capture(hwnd, excluded):
            self._affinity = affinity

    def _use_remote_compatibility(self, visible: bool, mode: str) -> bool:
        if not visible or mode == "off":
            return False
        if mode == "on":
            return True
        now = time.monotonic()
        if not self._remote_probe_at or now - self._remote_probe_at >= REMOTE_PROBE_S:
            self._remote_detected = _remote_environment()
            self._remote_probe_at = now
        return self._remote_detected

    def request(self, screen: QtGui.QScreen, grect: QtCore.QRect, interval: float, urgent: bool = False):
        """grect：需要覆盖的全局逻辑区域；interval：期望的刷新间隔（秒）。"""
        sg = screen.geometry()
        r = grect.intersected(sg)
        if r.width() < 4 or r.height() < 4:
            return
        dpr = screen.devicePixelRatio()
        # Qt6 在 Windows 上保持屏幕原点不缩放：物理 = 原点 + (逻辑 - 原点) * dpr
        px = sg.x() + round((r.x() - sg.x()) * dpr)
        py = sg.y() + round((r.y() - sg.y()) * dpr)
        phys = (px, py, round(r.width() * dpr), round(r.height() * dpr))
        with self._lock:
            new = (QtCore.QRect(r), phys)
            moved = self._want is None or self._want[0] != new[0]
            self._want = new
            self._interval = interval
        if urgent or moved:
            self._wake.set()

    def _run(self):
        last = 0.0
        while not self._stop:
            with self._lock:
                interval = self._interval
                pending = self._want is not None
            if not pending:
                # 尚无采样区域时等待首个请求，避免空循环争抢 CPU/GIL。
                self._wake.wait()
                self._wake.clear()
                continue
            self._wake.wait(max(0.0, interval - (time.perf_counter() - last)))
            self._wake.clear()
            if self._stop:
                break
            # 底层窗口组合采样更昂贵，远程模式最多每秒 8 次，其余模式沿用 45 次上限。
            gap = time.perf_counter() - last
            minimum = 1 / (8 if self.remote_compatible else 45)
            if gap < minimum:
                time.sleep(minimum - gap)
            with self._lock:
                want = self._want
            if want is None:
                continue
            last = time.perf_counter()
            try:
                self._capture(*want)
            except Exception:  # noqa: BLE001
                import traceback
                traceback.print_exc()

    def _capture(self, r: QtCore.QRect, phys):
        with self._capture_lock:
            hwnd, visible, remote_mode = self.hwnd, self.self_exclude, self._remote_mode
            generation = self._capture_generation
        remote = self._use_remote_compatibility(visible, remote_mode)
        with self._capture_lock:
            if generation != self._capture_generation:
                return
            self._remote_compatible = remote
            if not remote and visible and hwnd:
                self._write_affinity(hwnd, True)
        tw, th = max(2, r.width() // DOWN), max(2, r.height() // DOWN)
        if remote:
            # 直接组合本窗下方的窗口画面，再沿用同一套模糊；不把自己采进背景，也不临时隐藏。
            img = grab_behind_tiny(hwnd, phys[0], phys[1], phys[2], phys[3], tw, th)
        else:
            try:
                img = grab_tiny(phys[0], phys[1], phys[2], phys[3], tw, th)
            finally:
                with self._capture_lock:
                    # UI 可能在抓屏期间改为永久排除；只能恢复当前配置，不能按旧快照写回可见。
                    self._write_affinity(self.hwnd, not self.self_exclude)
        if img is None:
            return
        img = img.convertToFormat(QtGui.QImage.Format.Format_ARGB32_Premultiplied)
        img = _blur(_blur(img))
        mode = QtCore.Qt.TransformationMode.SmoothTransformation
        sig = bytes(img.scaled(8, 4, QtCore.Qt.AspectRatioMode.IgnoreAspectRatio, mode).constBits())
        c = img.scaled(1, 1, QtCore.Qt.AspectRatioMode.IgnoreAspectRatio, mode).pixelColor(0, 0)
        lum = 0.2126 * c.redF() + 0.7152 * c.greenF() + 0.0722 * c.blueF()
        with self._capture_lock:
            if generation != self._capture_generation:
                return
            changed = sig != self._sig or r != self.rect
            self._sig = sig
            self.state = (img, QtCore.QRect(r), lum)
        self.ready.emit(changed)

    def covers(self, grect: QtCore.QRect) -> bool:
        tiny, rect, _ = self.state
        return tiny is not None and rect.contains(grect)

    @staticmethod
    def brush_for(state, window_origin: QtCore.QPoint) -> QtGui.QBrush | None:
        if not state or state[0] is None:
            return None
        tiny, rect = state[0], state[1]
        b = QtGui.QBrush(tiny)
        tr = QtGui.QTransform()
        tr.translate(rect.x() - window_origin.x(), rect.y() - window_origin.y())
        tr.scale(rect.width() / tiny.width(), rect.height() / tiny.height())
        b.setTransform(tr)
        return b

    def brush(self, window_origin: QtCore.QPoint) -> QtGui.QBrush | None:
        """返回把模糊小图铺到窗口坐标的画刷。window_origin = 窗口左上角的全局坐标。"""
        tiny, rect, _ = self.state
        if tiny is None:
            return None
        b = QtGui.QBrush(tiny)
        tr = QtGui.QTransform()
        tr.translate(rect.x() - window_origin.x(), rect.y() - window_origin.y())
        tr.scale(rect.width() / tiny.width(), rect.height() / tiny.height())
        b.setTransform(tr)
        return b
