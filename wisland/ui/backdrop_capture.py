# -*- coding: utf-8 -*-
"""从壁纸和背后窗口的独立 DC 合成背景，不改变灵动岛的可见或捕获状态。"""
from __future__ import annotations

import ctypes
from collections import OrderedDict
import math
import os
import threading
import time
from ctypes import wintypes as W

from PySide6 import QtCore, QtGui

_u32 = ctypes.WinDLL("user32")
_gdi = ctypes.WinDLL("gdi32")
_dwm = ctypes.WinDLL("dwmapi")
_u32.GetWindow.argtypes = [W.HWND, W.UINT]
_u32.GetWindow.restype = W.HWND
_u32.IsWindow.argtypes = [W.HWND]
_u32.IsWindow.restype = W.BOOL
_u32.IsWindowVisible.argtypes = [W.HWND]
_u32.IsWindowVisible.restype = W.BOOL
_u32.IsIconic.argtypes = [W.HWND]
_u32.IsIconic.restype = W.BOOL
_u32.GetWindowRect.argtypes = [W.HWND, ctypes.POINTER(W.RECT)]
_u32.GetWindowRect.restype = W.BOOL
_u32.GetWindowLongPtrW.argtypes = [W.HWND, ctypes.c_int]
_u32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
_u32.GetClassNameW.argtypes = [W.HWND, W.LPWSTR, ctypes.c_int]
_u32.GetWindowDisplayAffinity.argtypes = [W.HWND, ctypes.POINTER(W.DWORD)]
_u32.GetWindowDisplayAffinity.restype = W.BOOL
_u32.GetWindowDC.argtypes = [W.HWND]
_u32.GetWindowDC.restype = W.HDC
_u32.PrintWindow.argtypes = [W.HWND, W.HDC, W.UINT]
_u32.PrintWindow.restype = W.BOOL
_u32.ReleaseDC.argtypes = [W.HWND, W.HDC]
_u32.SystemParametersInfoW.argtypes = [W.UINT, W.UINT, ctypes.c_void_p, W.UINT]
_u32.SystemParametersInfoW.restype = W.BOOL
_u32.GetSysColor.argtypes = [ctypes.c_int]
_u32.GetSysColor.restype = W.DWORD
_u32.MonitorFromRect.argtypes = [ctypes.POINTER(W.RECT), W.DWORD]
_u32.MonitorFromRect.restype = W.HANDLE
_u32.GetMonitorInfoW.argtypes = [W.HANDLE, ctypes.c_void_p]
_u32.GetMonitorInfoW.restype = W.BOOL
_dwm.DwmGetWindowAttribute.argtypes = [W.HWND, W.DWORD, ctypes.c_void_p, W.DWORD]
_dwm.DwmGetWindowAttribute.restype = ctypes.c_long
_gdi.CreateCompatibleDC.argtypes = [W.HDC]
_gdi.CreateCompatibleDC.restype = W.HDC
_gdi.CreateDIBSection.argtypes = [W.HDC, ctypes.c_void_p, W.UINT, ctypes.POINTER(ctypes.c_void_p), W.HANDLE, W.DWORD]
_gdi.CreateDIBSection.restype = W.HBITMAP
_gdi.SelectObject.argtypes = [W.HDC, W.HGDIOBJ]
_gdi.SelectObject.restype = W.HGDIOBJ
_gdi.DeleteObject.argtypes = [W.HGDIOBJ]
_gdi.DeleteDC.argtypes = [W.HDC]
_gdi.SetStretchBltMode.argtypes = [W.HDC, ctypes.c_int]
_gdi.SetBrushOrgEx.argtypes = [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
_gdi.StretchBlt.argtypes = [W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                         W.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, W.DWORD]
_gdi.StretchBlt.restype = W.BOOL

_MAX_WINDOWS = 12
_MAX_SCAN = 256
_PRINT_INTERVAL = 0.5
_PRINT_CACHE_TTL = 3.0
_MAX_PRINT_PIXELS = 8_388_608
_MAX_PRINT_CACHE = 4
_wallpaper_lock = threading.Lock()
_wallpaper_checked = 0.0
_wallpaper_key = None
_wallpaper_image = None
_wallpaper_size = QtCore.QSize()


class _BitmapHeader(ctypes.Structure):
    _fields_ = [("size", W.DWORD), ("width", W.LONG), ("height", W.LONG), ("planes", W.WORD),
                ("bits", W.WORD), ("compression", W.DWORD), ("image_size", W.DWORD),
                ("xppm", W.LONG), ("yppm", W.LONG), ("used", W.DWORD), ("important", W.DWORD)]


class _MonitorInfo(ctypes.Structure):
    _fields_ = [("size", W.DWORD), ("monitor", W.RECT), ("work", W.RECT), ("flags", W.DWORD)]


def _desktop_color() -> QtGui.QColor:
    value = int(_u32.GetSysColor(1))  # COLOR_DESKTOP，背景关闭或受保护区域沿用系统桌面色。
    return QtGui.QColor(value & 255, (value >> 8) & 255, (value >> 16) & 255)


def _wallpaper():
    """低频检查壁纸路径和修改时间，读取时限制解码输出大小。"""
    global _wallpaper_checked, _wallpaper_key, _wallpaper_image, _wallpaper_size
    with _wallpaper_lock:
        now = time.monotonic()
        if _wallpaper_checked and now - _wallpaper_checked < 3.0:
            return _wallpaper_image, _wallpaper_size
        _wallpaper_checked = now
        name = ctypes.create_unicode_buffer(32768)
        path = name.value if _u32.SystemParametersInfoW(0x0073, len(name), name, 0) else ""
        try:
            stat = os.stat(path)
            key = (path, stat.st_mtime_ns, stat.st_size)
        except OSError:
            key = None
        if key == _wallpaper_key:
            return _wallpaper_image, _wallpaper_size
        _wallpaper_key = key
        _wallpaper_image, _wallpaper_size = None, QtCore.QSize()
        if key:
            reader = QtGui.QImageReader(path)
            size = reader.size()
            if size.isValid():
                if size.width() > 4096 or size.height() > 4096:
                    reader.setScaledSize(size.scaled(4096, 4096, QtCore.Qt.KeepAspectRatio))
                image = reader.read()
                if not image.isNull():
                    _wallpaper_image, _wallpaper_size = image, size
        return _wallpaper_image, _wallpaper_size


def _wallpaper_style():
    try:
        import winreg

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as key:
            style = str(winreg.QueryValueEx(key, "WallpaperStyle")[0])
            tiled = str(winreg.QueryValueEx(key, "TileWallpaper")[0]) == "1"
            return style, tiled
    except OSError:
        return "10", False


def _desktop_image(px, py, pw, ph, tw, th):
    image = QtGui.QImage(tw, th, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(_desktop_color())
    wallpaper, original = _wallpaper()
    if wallpaper is None:
        return image
    monitor = _MonitorInfo()
    monitor.size = ctypes.sizeof(monitor)
    region = W.RECT(px, py, px + pw, py + ph)
    handle = _u32.MonitorFromRect(ctypes.byref(region), 2)
    if not handle or not _u32.GetMonitorInfoW(handle, ctypes.byref(monitor)):
        return image
    bounds = monitor.monitor
    mw, mh = bounds.right - bounds.left, bounds.bottom - bounds.top
    if mw <= 0 or mh <= 0:
        return image
    style, tiled = _wallpaper_style()
    sx, sy = tw / pw, th / ph
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform)
    try:
        if tiled:
            brush = QtGui.QBrush(wallpaper)
            transform = QtGui.QTransform()
            transform.translate((bounds.left - px) * sx, (bounds.top - py) * sy)
            transform.scale(original.width() * sx / wallpaper.width(), original.height() * sy / wallpaper.height())
            brush.setTransform(transform)
            painter.fillRect(image.rect(), brush)
            return image
        if style == "2":
            dw, dh = mw, mh  # 拉伸。
        elif style == "0":
            dw, dh = original.width(), original.height()  # 居中。
        else:
            ratio = (min if style == "6" else max)(mw / original.width(), mh / original.height())
            dw, dh = original.width() * ratio, original.height() * ratio
        x, y = bounds.left + (mw - dw) / 2, bounds.top + (mh - dh) / 2
        painter.drawImage(QtCore.QRectF((x - px) * sx, (y - py) * sy, dw * sx, dh * sy), wallpaper)
    finally:
        painter.end()
    return image


def _window_tiny(hwnd, source_x, source_y, width, height, tw, th):
    """只读指定窗口背板，绝不向目标窗口发重绘或打印消息。"""
    source = _u32.GetWindowDC(hwnd)
    if not source:
        return None
    dc = bitmap = old = None
    try:
        dc = _gdi.CreateCompatibleDC(source)
        if not dc:
            return None
        header = _BitmapHeader(ctypes.sizeof(_BitmapHeader), tw, -th, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        bitmap = _gdi.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            return None
        old = _gdi.SelectObject(dc, bitmap)
        if not old or int(old) == ctypes.c_void_p(-1).value:
            return None
        _gdi.SetStretchBltMode(dc, 4)  # HALFTONE。
        _gdi.SetBrushOrgEx(dc, 0, 0, None)
        if not _gdi.StretchBlt(dc, 0, 0, tw, th, source, source_x, source_y, width, height, 0x00CC0020):
            return None
        # GDI 不写 alpha；补成不透明，避免后续绘制到预乘图时把真实纹理当透明像素。
        data = bytearray(ctypes.string_at(bits.value, tw * th * 4))
        data[3::4] = b"\xff" * (tw * th)
        return QtGui.QImage(data, tw, th, tw * 4, QtGui.QImage.Format.Format_RGB32).copy()
    finally:
        if old and dc:
            _gdi.SelectObject(dc, old)
        if bitmap:
            _gdi.DeleteObject(bitmap)
        if dc:
            _gdi.DeleteDC(dc)
        _u32.ReleaseDC(hwnd, source)


def _print_eligible(hwnd, rectangle):
    """异步任务和读取缓存前后都复核，不能发布受保护或已改变的窗口画面。"""
    if not _u32.IsWindow(hwnd) or not _u32.IsWindowVisible(hwnd) or _u32.IsIconic(hwnd):
        return False
    current = W.RECT()
    if not _u32.GetWindowRect(hwnd, ctypes.byref(current)):
        return False
    if (current.left, current.top, current.right, current.bottom) != rectangle:
        return False
    affinity, cloaked = W.DWORD(), W.DWORD()
    if _u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)) and affinity.value:
        return False
    return not (_dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0
                and cloaked.value)


def _capture_print_window(hwnd, rectangle):
    """GPU 窗口回读，只由唯一的专用 daemon 执行；绝不阻塞毛玻璃工作线程。"""
    width, height = rectangle[2] - rectangle[0], rectangle[3] - rectangle[1]
    if min(width, height) <= 0 or width * height > _MAX_PRINT_PIXELS or not _print_eligible(hwnd, rectangle):
        return None
    source = _u32.GetWindowDC(hwnd)
    if not source:
        return None
    dc = bitmap = old = None
    try:
        dc = _gdi.CreateCompatibleDC(source)
        if not dc:
            return None
        header = _BitmapHeader(ctypes.sizeof(_BitmapHeader), width, -height, 1, 32, 0, 0, 0, 0, 0, 0)
        bits = ctypes.c_void_p()
        bitmap = _gdi.CreateDIBSection(dc, ctypes.byref(header), 0, ctypes.byref(bits), None, 0)
        if not bitmap or not bits.value:
            return None
        old = _gdi.SelectObject(dc, bitmap)
        if not old or int(old) == ctypes.c_void_p(-1).value:
            return None
        ctypes.memset(bits.value, 0, width * height * 4)
        # PW_RENDERFULLCONTENT 能读取本机 Chromium 的 GPU 背板，普通 PrintWindow 会全黑。
        # 此调用可能永久阻塞，所以生产环境至多存在这一个专用线程和一张有尺寸上限的 DIB。
        if not _u32.PrintWindow(hwnd, dc, 2) or not _print_eligible(hwnd, rectangle):
            return None
        data = bytearray(width * height * 4)
        ctypes.memmove((ctypes.c_char * len(data)).from_buffer(data), bits.value, len(data))
        data[3::4] = b"\xff" * (width * height)
        image = QtGui.QImage(data, width, height, width * 4, QtGui.QImage.Format.Format_RGB32)
        if max(width, height) > 1024:
            return image.scaled(1024, 1024, QtCore.Qt.KeepAspectRatio, QtCore.Qt.SmoothTransformation)
        return image.copy()
    finally:
        if old and dc:
            _gdi.SelectObject(dc, old)
        if bitmap:
            _gdi.DeleteObject(bitmap)
        if dc:
            _gdi.DeleteDC(dc)
        _u32.ReleaseDC(hwnd, source)


class _WindowPrintCache:
    """最多一个后台调用、一个待处理请求及四张缩略缓存；目标挂起时不再创建线程。"""

    def __init__(self):
        self._condition = threading.Condition()
        self._thread = None
        self._pending = None
        self._images = OrderedDict()
        self._closed = False

    def get(self, hwnd, rectangle):
        if not _print_eligible(hwnd, rectangle):
            self.invalidate(hwnd)
            return None
        now = time.monotonic()
        with self._condition:
            if self._closed:
                return None
            entry = self._images.get(hwnd)
            image = None
            if entry:
                bounds, stamp, cached = entry
                if bounds == rectangle and now - stamp <= _PRINT_CACHE_TTL:
                    image = cached
                    self._images.move_to_end(hwnd)
                else:
                    del self._images[hwnd]
            self._pending = (hwnd, rectangle)
            if self._thread is None:
                self._thread = threading.Thread(target=self._run, name="wisland-window-print", daemon=True)
                self._thread.start()
            self._condition.notify()
            return image

    def invalidate(self, hwnd):
        with self._condition:
            self._images.pop(hwnd, None)
            if self._pending and self._pending[0] == hwnd:
                self._pending = None

    def close(self):
        with self._condition:
            self._closed = True
            self._pending = None
            self._images.clear()
            self._condition.notify()

    def _run(self):
        last_started = float("-inf")
        while True:
            with self._condition:
                while not self._closed and self._pending is None:
                    self._condition.wait()
                if self._closed:
                    return
                delay = _PRINT_INTERVAL - (time.monotonic() - last_started)
                if delay > 0:
                    self._condition.wait(delay)
                    continue
                hwnd, rectangle = self._pending
                self._pending = None
            last_started = time.monotonic()
            try:
                image = _capture_print_window(hwnd, rectangle)
                allowed = _print_eligible(hwnd, rectangle)
            except Exception:  # noqa: BLE001
                image, allowed = None, False
            with self._condition:
                if self._closed:
                    return
                if not allowed:
                    self._images.pop(hwnd, None)
                elif image is not None:
                    self._images[hwnd] = (rectangle, time.monotonic(), image)
                    self._images.move_to_end(hwnd)
                    while len(self._images) > _MAX_PRINT_CACHE:
                        self._images.popitem(last=False)


_print_cache = _WindowPrintCache()


def _is_black(image):
    data = image.constBits()
    return not (any(data[0::4]) or any(data[1::4]) or any(data[2::4]))


def _gpu_part(hwnd, rectangle, left, top, width, height, tw, th):
    cached = _print_cache.get(hwnd, rectangle)
    if cached is None:
        return None
    ww, wh = rectangle[2] - rectangle[0], rectangle[3] - rectangle[1]
    source = QtCore.QRectF((left - rectangle[0]) * cached.width() / ww,
                          (top - rectangle[1]) * cached.height() / wh,
                          width * cached.width() / ww, height * cached.height() / wh)
    image = QtGui.QImage(tw, th, QtGui.QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QtCore.Qt.transparent)
    painter = QtGui.QPainter(image)
    try:
        painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform)
        painter.drawImage(QtCore.QRectF(0, 0, tw, th), cached, source)
    finally:
        painter.end()
    return image


def grab_behind_tiny(own_hwnd: int, px: int, py: int, pw: int, ph: int, tw: int, th: int) -> QtGui.QImage | None:
    """合成真实壁纸和背后可见普通窗口；调用方负责后续模糊。参数均为物理像素。"""
    if not own_hwnd or not _u32.IsWindow(own_hwnd) or min(pw, ph, tw, th) <= 0:
        return None
    image = _desktop_image(px, py, pw, ph, tw, th)
    remaining = QtGui.QRegion(image.rect())
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform)
    captures, seen = 0, set()
    hwnd = _u32.GetWindow(own_hwnd, 2)  # GW_HWNDNEXT，自身及更高窗口不参与。
    try:
        for _ in range(_MAX_SCAN):
            if not hwnd or hwnd in seen or remaining.isEmpty():
                break
            seen.add(hwnd)
            following = _u32.GetWindow(hwnd, 2)
            if not _u32.IsWindowVisible(hwnd) or _u32.IsIconic(hwnd):
                hwnd = following
                continue
            rectangle = W.RECT()
            if not _u32.GetWindowRect(hwnd, ctypes.byref(rectangle)):
                hwnd = following
                continue
            left, top = max(px, rectangle.left), max(py, rectangle.top)
            right, bottom = min(px + pw, rectangle.right), min(py + ph, rectangle.bottom)
            if right <= left or bottom <= top:
                hwnd = following
                continue
            cloaked = W.DWORD()
            if _dwm.DwmGetWindowAttribute(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) == 0 and cloaked.value:
                hwnd = following
                continue
            x0, y0 = math.floor((left - px) * tw / pw), math.floor((top - py) * th / ph)
            x1, y1 = math.ceil((right - px) * tw / pw), math.ceil((bottom - py) * th / ph)
            target = QtCore.QRect(x0, y0, x1 - x0, y1 - y0)
            clip = remaining.intersected(target)
            if clip.isEmpty():
                hwnd = following
                continue
            affinity = W.DWORD()
            if _u32.GetWindowDisplayAffinity(hwnd, ctypes.byref(affinity)) and affinity.value:
                # 独立窗口 DC 可能绕过系统截屏排除，必须主动遮蔽，不能采其下方内容。
                painter.setClipRegion(clip)
                painter.fillRect(target, _desktop_color())
                _print_cache.invalidate(hwnd)
                remaining = remaining.subtracted(clip)
                hwnd = following
                continue
            style = _u32.GetWindowLongPtrW(hwnd, -20)
            name = ctypes.create_unicode_buffer(256)
            _u32.GetClassNameW(hwnd, name, len(name))
            if style & (0x00080000 | 0x00000020) or name.value in ("Progman", "WorkerW"):
                # 透明叠层不是完整的不透明背板；桌面改用真实壁纸，避免无效 DC 覆盖成黑色。
                hwnd = following
                continue
            captures += 1
            if captures > _MAX_WINDOWS:
                return None
            part = _window_tiny(hwnd, left - rectangle.left, top - rectangle.top,
                                right - left, bottom - top, target.width(), target.height())
            if part is None:
                return None  # 不透过不支持的上层窗口猜测背景，交由调用方保留有效缓存。
            if name.value in ("Chrome_WidgetWin_0", "Chrome_WidgetWin_1") and _is_black(part):
                bounds = (rectangle.left, rectangle.top, rectangle.right, rectangle.bottom)
                part = _gpu_part(hwnd, bounds, left, top, right - left, bottom - top,
                                 target.width(), target.height())
                if part is None:
                    # 第一张异步图尚未就绪时保留真实壁纸，不能用 GPU 全黑 DC 盖住纹理。
                    remaining = remaining.subtracted(clip)
                    hwnd = following
                    continue
            painter.setClipRegion(clip)
            painter.drawImage(target, part)
            remaining = remaining.subtracted(clip)
            hwnd = following
    finally:
        painter.end()
    return image
