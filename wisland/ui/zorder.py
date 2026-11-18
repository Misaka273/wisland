# -*- coding: utf-8 -*-
"""其他置顶悬浮窗的 z 序探测（纯 ctypes，不依赖 PySide6 / Qt）。

为什么需要它：Windows 的「置顶」只是一层 z 序带，带内谁在上取决于调用 SetWindowPos 的先后。
本应用每 500 ms 只检查自己的 WS_EX_TOPMOST 位（island.py 的 _ensure_topmost()），
被另一个置顶悬浮窗（例如另一个灵动岛应用）压到下面时该位依然存在，所以检查不出来。
这里直接从本窗口往上枚举 z 序，找出「压在本窗口上方、置顶、且与本窗口相交」的外窗口，
供 island.py 做自动让位与置顶自救。

约定：坐标一律是**物理像素**（与 glass.py 的截图、GetWindowRect 一致）。
本模块只读：不移动任何窗口、不改样式、不写配置。
所有 Win32 / DWM 调用都兜异常，失败时返回已经收集到的部分，绝不向上抛。
"""
from __future__ import annotations

import ctypes
import time
from ctypes import wintypes

user32 = ctypes.WinDLL("user32", use_last_error=True)

GW_HWNDPREV = 3                 # GetWindow：z 序里本窗口之上的那个窗口
GWL_EXSTYLE = -20
WS_EX_TOPMOST = 0x00000008

# 系统壳窗口：任务栏、桌面、托盘溢出面板 / XAML 岛宿主、开始菜单宿主等。它们本来就置顶且贴着屏幕边缘，
# 如果当成"遮挡物"，灵动岛会一直让位却永远让不开，必须按类名排除（比较时统一转小写）。
# 这里只是兜底：正常路径靠下面的 shell 进程过滤（explorer.exe 的所有窗口都跳过），
# GetShellWindow() 取不到 pid 时这里的类名仍然生效。
SHELL_CLASSES = frozenset({
    "shell_traywnd",
    "shell_secondarytraywnd",
    "progman",
    "workerw",
    "toplevelwindowforoverflowxamlisland",
    "windows.ui.core.corewindow",
    "systemtray_main",
    "thumbnaildevicehelperwnd",
    # Win11 开始菜单 / 搜索 / 快速设置宿主：置顶、铺满屏幕，但类名不在上面几项里
    "xamlexplorerhostislandwindow",
    "shellhandwritingcanvas",
    "foregroundstaging",
    "tasklistthumbnailwnd",
})

# DWM：cloaked 窗口（在别的虚拟桌面上、或已被隐藏的 UWP 壳）IsWindowVisible 仍可能为真，
# 不能把它们的矩形当成"遮挡物"。
DWMWA_CLOAKED = 14

MIN_SIDE = 8                    # 宽或高不超过这个值的窗口忽略（隐形宿主、工具提示、1 px 分隔条）
MAX_CLASS = 256
MAX_TITLE = 512

user32.GetWindow.restype = wintypes.HWND
user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
user32.GetWindowRect.restype = wintypes.BOOL
user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
user32.IsWindowVisible.restype = wintypes.BOOL
user32.IsWindowVisible.argtypes = [wintypes.HWND]
user32.GetWindowLongPtrW.restype = ctypes.c_ssize_t
user32.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.GetWindowThreadProcessId.restype = wintypes.DWORD
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetClassNameW.restype = ctypes.c_int
user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetWindowTextW.restype = ctypes.c_int
user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
user32.GetShellWindow.restype = wintypes.HWND
user32.GetShellWindow.argtypes = []

try:
    dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
    dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    dwmapi.DwmGetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD,
                                             ctypes.c_void_p, wintypes.DWORD]
except Exception:  # noqa: BLE001
    dwmapi = None               # 取不到 DWM 就不做 cloaked 过滤，其余功能不受影响

_shell_pid = 0
_shell_hwnd = 0
_shell_pid_t = 0.0
SHELL_PID_TTL_S = 60.0          # shell pid 缓存时长：explorer.exe 重启后最多这么久就会刷新


def shell_pid() -> int:
    """explorer.exe（shell）的进程号；取不到返回 0。

    开始菜单 / 搜索 / 快速设置 / 任务栏 / 桌面等系统宿主都属于 shell 进程，全部置顶且面积很大，
    直接把该 pid 的所有窗口排除，比逐个维护类名可靠。

    缓存带 TTL（并校验 GetShellWindow() 句柄）：explorer.exe 重启后句柄 / pid 都会变，不能永久缓存。
    边界：宿主进程恰好是 explorer.exe 的第三方置顶浮窗也会被一起跳过（属刻意取舍，避免把系统
    开始菜单 / 任务栏当成遮挡物；这样的浮窗不参与让位 / 自救，但也不会让本应用陷入永远让位）。
    """
    global _shell_pid, _shell_hwnd, _shell_pid_t
    try:
        hwnd = int(user32.GetShellWindow() or 0)
        now = time.monotonic()
        if _shell_pid and hwnd == _shell_hwnd and now - _shell_pid_t <= SHELL_PID_TTL_S:
            return _shell_pid
        _shell_hwnd, _shell_pid_t = hwnd, now
        _shell_pid = 0
        if hwnd:
            pid = wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            _shell_pid = int(pid.value)
    except Exception:  # noqa: BLE001
        _shell_pid = 0
    return _shell_pid


def _is_cloaked(hwnd: int) -> bool:
    """窗口是否被 DWM cloaked（在别的虚拟桌面 / 已隐藏的 UWP 壳）；调用失败一律当作未 cloaked。"""
    if dwmapi is None:
        return False
    try:
        val = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED,
                                          ctypes.byref(val), ctypes.sizeof(val))
        return hr == 0 and val.value != 0
    except Exception:  # noqa: BLE001
        return False


def _window_info(hwnd: int) -> dict | None:
    """读取单个窗口的信息；不可见 / 采不到矩形 / 面积 <= 0 / 被 cloaked 时返回 None。"""
    try:
        if not user32.IsWindowVisible(hwnd):
            return None
        if _is_cloaked(hwnd):
            return None
        r = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return None
        w, h = int(r.right - r.left), int(r.bottom - r.top)
        if w <= 0 or h <= 0:
            return None
        ex = int(user32.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        cls_buf = ctypes.create_unicode_buffer(MAX_CLASS)
        cls = cls_buf.value if user32.GetClassNameW(hwnd, cls_buf, MAX_CLASS) else ""
        title_buf = ctypes.create_unicode_buffer(MAX_TITLE)
        title = title_buf.value if user32.GetWindowTextW(hwnd, title_buf, MAX_TITLE) else ""
        return {"hwnd": int(hwnd), "rect": (int(r.left), int(r.top), w, h),
                "ex": ex, "pid": int(pid.value), "class": cls, "title": title}
    except Exception:  # noqa: BLE001
        return None


def windows_above(hwnd: int, limit: int = 64) -> list[dict]:
    """列出 hwnd 之上（z 序更靠前）的顶层窗口，从最靠近本窗口的那个开始。

    每项：{"hwnd", "rect"(物理 L,T,W,H), "ex"(GWL_EXSTYLE), "pid", "class", "title"}。
    跳过不可见、面积 <= 0、以及被 DWM cloaked（在别的虚拟桌面 / 已隐藏的 UWP 壳）的窗口；
    0 号句柄返回空列表；任何异常都返回已收集到的部分。
    """
    out: list[dict] = []
    try:
        cur = int(hwnd or 0)
        if not cur:
            return out
        limit = max(1, int(limit))
        seen: set[int] = set()
        while len(out) < limit:
            nxt = user32.GetWindow(cur, GW_HWNDPREV)
            if not nxt:
                break
            nxt = int(nxt)
            if nxt in seen:            # 理论上不会成环，兜一手防止死循环
                break
            seen.add(nxt)
            cur = nxt
            info = _window_info(nxt)
            if info is not None:
                out.append(info)
    except Exception:  # noqa: BLE001
        return out
    return out


def foreign_topmost_blockers(hwnd: int, own_pid: int,
                             band: tuple[int, int, int, int]) -> list[tuple[int, int, int, int]]:
    """筛出压在本窗口之上、置顶、属于别的进程、且与 band 相交的外窗口矩形（物理 L,T,W,H）。

    band 是本站窗口的"占用带"（当前本体 + 展开尺寸的并集），用物理像素。
    排除：shell 进程（explorer.exe：开始菜单 / 搜索 / 快速设置 / 任务栏 / 桌面等宿主）的全部窗口、
    系统壳窗口类名（SHELL_CLASSES，GetShellWindow 失败时兜底）、以及宽或高 <= MIN_SIDE 的过小窗口。
    """
    out: list[tuple[int, int, int, int]] = []
    try:
        if not band or len(band) != 4:
            return out
        bl, bt, bw, bh = (int(v) for v in band)
        if bw <= 0 or bh <= 0:
            return out
        own_pid = int(own_pid or 0)
        shell = shell_pid()
        for win in windows_above(hwnd):
            try:
                if not (win["ex"] & WS_EX_TOPMOST):
                    continue
                if own_pid and win["pid"] == own_pid:
                    continue           # 自己的其他窗口（托盘提示、设置窗口）不算遮挡
                if shell and win["pid"] == shell:
                    continue           # 系统宿主（开始菜单 / 搜索 / 任务栏等）不算遮挡
                if win["class"].lower() in SHELL_CLASSES:
                    continue
                l, t, w, h = win["rect"]
                if w <= MIN_SIDE or h <= MIN_SIDE:
                    continue
                if l >= bl + bw or l + w <= bl or t >= bt + bh or t + h <= bt:
                    continue           # 与 band 不相交
                out.append((l, t, w, h))
            except Exception:  # noqa: BLE001
                continue               # 单个窗口读失败不影响其他窗口
    except Exception:  # noqa: BLE001
        return out
    return out


def nearest_free_center(lo: float, hi: float, need: float, preferred: float,
                        blocked: list[tuple[float, float]]) -> float | None:
    """在 [lo, hi] 里找一个长度 need 的空档，返回离 preferred 最近的可放置中心（纯函数）。

    blocked 是已被占用的区间列表，先裁到 [lo, hi] 再合并重叠部分。
    每个空档内能放下本体的中心范围是 [空档起点 + need/2, 空档终点 - need/2]，
    取其中离 preferred 最近的点：因此 preferred 本身放得下时原样返回（无遮挡 / 落在空档内），
    放不下才让到最近的空档；没有任何空档装得下 need 时返回 None。
    """
    try:
        lo, hi, need = float(lo), float(hi), float(need)
        preferred = float(preferred)
    except (TypeError, ValueError):
        return None
    if hi < lo:
        return None
    need = max(0.0, need)
    if hi - lo < need:
        return None
    if need <= 0.0:
        return clamp(preferred, lo, hi)
    spans: list[tuple[float, float]] = []
    for item in blocked or ():
        try:
            a, b = float(item[0]), float(item[1])
        except (TypeError, ValueError, IndexError):
            continue
        if a > b:
            a, b = b, a
        if b <= lo or a >= hi:         # 完全在区间外（贴着边界也算不在）
            continue
        spans.append((max(a, lo), min(b, hi)))
    spans.sort()
    merged: list[tuple[float, float]] = []
    for a, b in spans:
        if merged and a <= merged[-1][1]:      # 重叠或首尾相接的区间合并
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        else:
            merged.append((a, b))
    best: float | None = None
    best_d = 0.0
    cursor = lo
    for a, b in merged + [(hi, hi)]:           # 末尾补一个哨兵，统一处理最后一段空档
        room = a - cursor
        if room >= need:
            c = clamp(preferred, cursor + need / 2, a - need / 2)
            d = abs(c - preferred)
            if best is None or d < best_d:
                best, best_d = c, d
        cursor = max(cursor, b)
    return best


def clamp(x: float, lo: float, hi: float) -> float:
    return lo if x < lo else hi if x > hi else x


def to_physical(x: float, y: float, w: float, h: float,
                origin_x: float, origin_y: float, dpr: float) -> tuple[int, int, int, int]:
    """Qt 逻辑坐标 -> 物理像素。公式同 glass.py：物理 = 屏幕原点 + (逻辑 - 屏幕原点) * dpr。"""
    dpr = float(dpr or 1.0)
    ox, oy = float(origin_x), float(origin_y)
    return (int(round(ox + (float(x) - ox) * dpr)),
            int(round(oy + (float(y) - oy) * dpr)),
            int(round(float(w) * dpr)),
            int(round(float(h) * dpr)))


def to_logical(x: float, y: float, w: float, h: float,
               origin_x: float, origin_y: float, dpr: float) -> tuple[float, float, float, float]:
    """物理像素 -> Qt 逻辑坐标（to_physical 的逆函数）。"""
    dpr = float(dpr or 1.0)
    if dpr <= 0.0:
        dpr = 1.0
    ox, oy = float(origin_x), float(origin_y)
    return (ox + (float(x) - ox) / dpr,
            oy + (float(y) - oy) / dpr,
            float(w) / dpr,
            float(h) / dpr)
