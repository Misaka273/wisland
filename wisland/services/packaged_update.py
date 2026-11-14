# -*- coding: utf-8 -*-
"""PyInstaller 打包版自更新：应用内下载 CNB Release 压缩包，再由**新版本的 exe** 换装。

整体流程（只在打包版 / ``sys.frozen`` 下启用）：

1. 界面仍用 :func:`wisland.services.updater.fetch_latest_version` 检查线上版本；
2. :func:`prepare_update` 依次探测该版本的 Release 附件，流式下载到
   ``data/updates/packaged-<ver>``，安全解压、核对版本并预检文件完整性；
3. :func:`spawn_helper` 把任务写进 ``data/updates/packaged-job.json``，用 **stage 里的新
   exe** 以 ``--apply-update`` 模式启动助手，随后界面退出；
   为什么不用旧 exe：旧进程正从 ``root/_internal`` 加载 DLL，Windows 不允许改名这种
   “含打开文件的目录”，旧助手原地换装在文件夹版（onedir）上必然失败，而且旧实现
   的 ``shutil.move`` 回退会先复制再删源，把 ``_internal`` 删掉一半 → Qt 平台插件消失。
4. 助手 :func:`run_helper` 等旧进程退出，用 rename-only 备份 ``wisland.exe`` /
   ``_internal``，把新 ``_internal`` **复制**到 ``data/updates`` 的临时目录再 rename 就位
   （onefile 只复制 exe），复核文件数量 / 大小后拉起新 exe；替换后写
   ``startup-pending.json``，等新进程 :func:`confirm_startup` 确认启动，起来不来自动回滚
   并重新拉起旧版本；
5. 若助手在确认前被结束 / 电脑重启，下次启动由 :func:`repair_pending_startup` 在
   Qt 初始化之前把备份恢复回去（``packaging/entry.py`` 调用，不导入 Qt）；
6. 下次启动时界面读取 ``data/updates/packaged-result.json`` 展示“已更新 / 更新失败”，
   再由 :func:`cleanup_stale` 清理非当前版本的备份与过期 stage。

约束：
- 本模块不导入 PySide6，也不读写 config.json，方便在后台线程与测试里直接调用；
- 助手从 stage 运行、不依赖旧 ``_internal``，因此换装期间可以安全复制 / 删除 root 文件；
  助手自己的 stage 不能删（它正从那里运行），成功 / 失败后只清理 zip，stage 交给
  :func:`cleanup_stale`；
- ``config.json`` / ``data`` / ``models`` 永远不替换；``data/updates`` 只放更新临时文件与备份；
- CNB Releases 的 API 匿名请求会 401，所以只用公开的 download 直链，不调用 API。

Windows 上正在运行的 exe、以及包含已加载 DLL 的目录可以改名（但不能删除 / 覆盖），
但**目录 rename 要求目录内没有不带 FILE_SHARE_DELETE 的打开文件**：约定所有换装 /
回滚路径只用 rename（:func:`_rename_path`），自愈前先 :func:`_release_dir_locks`
释放 ``importlib.metadata`` 给 ``base_library.zip`` 留的句柄。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

import httpx

from .. import __version__ as APP_VERSION
from .updater import UpdateCancelled, UpdateError, version_tuple

# ==================================================================== 常量
REPO_URL = "https://cnb.cool/shiroki.live/wisland-zus"
# 发版约定：tag 为 V{ver}，附件名见下面两个模板（onefile 兼容旧名 wisland.zip）
RELEASE_URL_TEMPLATE = REPO_URL + "/-/releases/download/V{version}/{name}"
ONEDIR_NAME = "wisland-{version}-win64.zip"
ONEFILE_NAME = "wisland-{version}-onefile-win64.zip"
ONEFILE_LEGACY_NAME = "wisland.zip"

USER_AGENT = f"wisland/{APP_VERSION} packaged-updater"

# data/updates 下的固定文件名；stage 目录形如 packaged-1.6.1
UPDATES_REL = Path("data") / "updates"
STAGE_PREFIX = "packaged-"
JOB_NAME = "packaged-job.json"
RESULT_NAME = "packaged-result.json"
LOG_NAME = "helper.log"
# 启动握手：helper 替换完文件后写它，新进程启动成功能读到自己的版本号才删它
STARTUP_NAME = "startup-pending.json"
STARTUP_PROBE_SECONDS = 60.0              # onedir 版等待新进程确认启动的最长时间（秒）
STARTUP_PROBE_SECONDS_ONEFILE = 150.0     # onefile 首次启动要解压上百 MB，给更长时间
STARTUP_STALE_SECONDS = 180.0             # pending 超过这么久才认为 helper 已经不在、交给启动自愈
STARTUP_MAX_ATTEMPTS = 3                  # 启动自愈最多尝试次数，超过后放弃并写失败结果
STARTUP_ABANDON_SECONDS = 24 * 3600.0     # pending 超过 24 小时仍无法恢复就放弃自动恢复

# 允许 best-effort 更新的说明文件（失败只记日志，绝不触发回滚）
# VERSION 也要跟上：_installed_version() 先读 VERSION，漏了会一直读到 exe 里的旧版本号
DOC_FILES = ("README.md", "LICENSE", "config.example.json", "运行说明.md", "VERSION")

# 备份后缀：<name>.old-<version>-<YYYYMMDD-HHMMSS>[-序号]
BACKUP_RE = re.compile(r"\.old-(\d+(?:\.\d+)*)-(\d{8}-\d{6})(?:-\d+)?$")
MODES = ("onedir", "onefile")

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

HELPER_TIMEOUT = 90.0            # 等待主进程退出的最长时间（秒）
STALE_STAGE_SECONDS = 3600.0     # 当前版本的成功 stage 至少保留 1 小时，避免和助手抢文件

# 拉起同目录 exe 时必须剔除的 PyInstaller / Qt 环境变量。
# PyInstaller 6.x 的 bootloader 会把当前进程的解压目录（onefile 的 %TEMP%\_MEIxxxxxx）
# 与父进程层级放进环境变量；子进程 exe 路径和父进程相同时会被判定成“同一应用的下级
# 进程”，于是直接复用父进程的解压目录、不自己解压。旧应用退出时 onefile 启动器会清理
# 这个目录，助手随后拉起的新 exe 再进去就找不到 _internal / qwindows.dll，表现为
# “This application failed to start because no Qt platform plugin could be initialized.”。
# 加 PYINSTALLER_RESET_ENVIRONMENT=1 让被拉起的 PyInstaller 应用当作全新顶层进程，
# 自己解压、自己清理；QT_PLUGIN_PATH / QML2_IMPORT_PATH 同理可能是旧 _internal 路径。
_PYI_ENV_KEYS = ("_PYI_ARCHIVE_FILE", "_PYI_APPLICATION_HOME_DIR",
                 "_PYI_PARENT_PROCESS_LEVEL", "_PYI_SPLASH_IPC",
                 "QT_PLUGIN_PATH", "QML2_IMPORT_PATH")
_NETWORK_ERROR = "网络连接失败，请检查网络或代理设置。"
_VERSION_RE = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)")


class _NetworkProblem(Exception):
    """内部标记：连接中断 / 超时，可以换直连重试或系统代理重试。"""


# ==================================================================== 路径与形态
def is_frozen() -> bool:
    """当前是否运行在 PyInstaller 打包版里。"""
    return bool(getattr(sys, "frozen", False))


def app_root() -> Path:
    """打包版 = exe 所在目录；源码运行 = 仓库根目录（源码模式不会走本模块的更新流程）。"""
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


def install_mode() -> str:
    """返回 ``onedir`` / ``onefile``；依据 ``_internal`` 是否存在判断。"""
    if not is_frozen():
        # 源码模式没有 _internal；这里给调用方一个稳定值，真正的更新流程不会在源码模式触发。
        return "onedir"
    return "onedir" if (app_root() / "_internal").is_dir() else "onefile"


def launch_env() -> dict[str, str]:
    """拉起同目录 exe 时使用的干净环境变量（复制一份，不直接改 ``os.environ``）。

    只剔除 PyInstaller / Qt 注入的 ``_PYI_*`` 与插件路径变量，PATH 等其他变量原样保留。
    PyInstaller 6.x 会把当前进程的解压目录写进环境，子进程 exe 路径与父进程相同时会被
    当成“同一应用的下级进程”去复用旧 ``_MEI`` 临时目录；旧应用退出会删掉这个目录，
    新 exe 于是找不到 Qt 平台插件。``PYINSTALLER_RESET_ENVIRONMENT=1`` 让子进程按全新
    顶层进程重新解压、独立清理，是官方提供的开关。
    """
    env = dict(os.environ)
    for key in _PYI_ENV_KEYS:
        env.pop(key, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def updates_dir(root: Path | None = None) -> Path:
    """``<root>/data/updates``。"""
    return Path(root or app_root()) / UPDATES_REL


def stage_dir(root: Path, version: str) -> Path:
    """本次下载 / 解压使用的工作目录：``<root>/data/updates/packaged-<ver>``。"""
    return updates_dir(root) / f"{STAGE_PREFIX}{_safe_version(version)}"


def job_path(root: Path | None = None) -> Path:
    """helper 任务文件。"""
    return updates_dir(root) / JOB_NAME


def result_path(root: Path | None = None) -> Path:
    """helper 写回的更新结果。"""
    return updates_dir(root) / RESULT_NAME


def startup_path(root: Path | None = None) -> Path:
    """启动握手标记：helper 替换成功后写，新进程确认启动后删。"""
    return updates_dir(root) / STARTUP_NAME


def _safe_version(version: str) -> str:
    """把版本号变成可以安全放进文件名 / 目录名的字符串。"""
    text = re.sub(r"[^0-9A-Za-z._-]+", "_", str(version or "unknown"))
    return text.strip("._-") or "unknown"


def _fmt_size(size: int) -> str:
    value = float(max(0, int(size)))
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


# ==================================================================== 版本
def _clean_version(text: str) -> str | None:
    """提取 ``1.6.1`` / ``v1.6.1`` 形式的版本号；无法识别返回 None。"""
    m = _VERSION_RE.match(str(text or "").strip())
    return m.group(1) if m else None


def _require_version(text: str) -> str:
    version = _clean_version(text)
    if not version:
        raise UpdateError(f"无法识别的版本号：{str(text or '').strip()[:40] or '（空）'}")
    return version


def _canonical_version(text: str) -> tuple[int, ...]:
    """比较用版本元组：去掉末尾的 0，允许 exe 的 ``1.6.1.0`` 与 VERSION 的 ``1.6.1`` 相等。"""
    parts = version_tuple(text)
    while len(parts) > 1 and parts[-1] == 0:
        parts = parts[:-1]
    return parts


def _version_equal(a: str, b: str) -> bool:
    return _canonical_version(a) == _canonical_version(b)


def _version_from_dir(root: Path) -> str | None:
    """从解压目录读版本号：优先根目录 VERSION，其次 ``_internal/VERSION``。"""
    root = Path(root)
    for rel in ("VERSION", Path("_internal") / "VERSION"):
        path = root / rel
        if not path.is_file():
            continue
        try:
            lines = path.read_text(encoding="utf-8-sig", errors="replace").splitlines()
        except OSError:
            continue
        if not lines:
            continue
        version = _clean_version(lines[0])
        if version:
            return version
    return None


def _exe_file_version(path: Path) -> str | None:
    """用 Windows 版本资源读 exe 的 FileVersion（失败返回 None，不抛异常）。

    先按 ``\\VarFileInfo\\Translation`` 的实际语言 / 代码页查 ``FileVersion``，
    再退回本项目固定的 ``080404B0`` 表，最后用 VS_FIXEDFILEINFO 的四个数字兜底。
    """
    if os.name != "nt":
        return None
    try:
        import ctypes
        from ctypes import wintypes
    except (ImportError, AttributeError):
        return None

    try:
        version = ctypes.WinDLL("version", use_last_error=True)
        version.GetFileVersionInfoSizeW.argtypes = (wintypes.LPCWSTR,
                                                    ctypes.POINTER(wintypes.DWORD))
        version.GetFileVersionInfoSizeW.restype = wintypes.DWORD
        version.GetFileVersionInfoW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD,
                                                wintypes.DWORD, ctypes.c_void_p)
        version.GetFileVersionInfoW.restype = wintypes.BOOL
        version.VerQueryValueW.argtypes = (ctypes.c_void_p, wintypes.LPCWSTR,
                                           ctypes.POINTER(ctypes.c_void_p),
                                           ctypes.POINTER(wintypes.UINT))
        version.VerQueryValueW.restype = wintypes.BOOL

        size = int(version.GetFileVersionInfoSizeW(str(path), None))
        if size <= 0:
            return None
        buffer = ctypes.create_string_buffer(size)
        if not version.GetFileVersionInfoW(str(path), 0, size, buffer):
            return None

        def query(sub_block: str) -> str | None:
            pointer = ctypes.c_void_p()
            length = wintypes.UINT()
            if not version.VerQueryValueW(buffer, sub_block,
                                          ctypes.byref(pointer), ctypes.byref(length)):
                return None
            if not pointer.value:
                return None
            return str(ctypes.wstring_at(pointer.value)).strip() or None

        # 先按翻译表（语言 + 代码页）找字符串版本号
        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if (version.VerQueryValueW(buffer, "\\VarFileInfo\\Translation",
                                   ctypes.byref(pointer), ctypes.byref(length))
                and pointer.value and length.value >= 4):
            words = ctypes.cast(pointer, ctypes.POINTER(wintypes.WORD))
            table = f"\\StringFileInfo\\{int(words[0]):04x}{int(words[1]):04x}\\FileVersion"
            text = query(table)
            if text:
                return text

        # 本项目 version_info.txt 固定使用简体中文 / 1200
        text = query("\\StringFileInfo\\080404b0\\FileVersion")
        if text:
            return text

        # 没有字符串版本时退回 VS_FIXEDFILEINFO
        class _FixedFileInfo(ctypes.Structure):
            _fields_ = [
                ("dwSignature", wintypes.DWORD),
                ("dwStrucVersion", wintypes.DWORD),
                ("dwFileVersionMS", wintypes.DWORD),
                ("dwFileVersionLS", wintypes.DWORD),
                ("dwProductVersionMS", wintypes.DWORD),
                ("dwProductVersionLS", wintypes.DWORD),
            ]

        pointer = ctypes.c_void_p()
        length = wintypes.UINT()
        if version.VerQueryValueW(buffer, "\\", ctypes.byref(pointer), ctypes.byref(length)):
            if not pointer.value:
                return None
            info = ctypes.cast(pointer, ctypes.POINTER(_FixedFileInfo)).contents
            ms, ls = int(info.dwFileVersionMS), int(info.dwFileVersionLS)
            return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
    except (OSError, AttributeError, ValueError, TypeError):
        return None
    except Exception:  # noqa: BLE001 - 读版本失败不应影响调用方，最终会给出中文提示
        return None


def _installed_version(root: Path) -> str:
    """当前安装版本：VERSION → exe 的 FileVersion → 编译进 exe 的常量。"""
    version = _version_from_dir(root)
    if version:
        return version
    version = _clean_version(_exe_file_version(Path(root) / "wisland.exe") or "")
    if version:
        return version
    return _clean_version(APP_VERSION) or APP_VERSION


# ==================================================================== 下载源
def release_candidates(version: str, mode: str | None = None) -> list[str]:
    """按优先级返回该版本的 Release 附件直链（纯字符串，不发请求）。"""
    version = _require_version(version)
    mode = mode or install_mode()
    if mode == "onedir":
        names = [ONEDIR_NAME.format(version=version)]
    elif mode == "onefile":
        # 新约定名可能还不存在，回退到旧版单文件包名
        names = [ONEFILE_NAME.format(version=version), ONEFILE_LEGACY_NAME]
    else:
        raise UpdateError(f"未知的安装形态：{mode}")
    return [RELEASE_URL_TEMPLATE.format(version=version, name=name) for name in names]


def _not_released(version: str) -> UpdateError:
    """所有候选都 404 时的统一提示；界面会原文展示。"""
    return UpdateError(
        f"v{_require_version(version)} 的打包版压缩包还没发布，请稍后重试；"
        "也可以点下方「应用开源」手动下载。")


def _client(proxy: str | None = None, timeout=15.0) -> httpx.Client:
    """创建下载器专用的 httpx 客户端（跟随 302，信任系统代理环境变量）。"""
    kwargs: dict = {
        "follow_redirects": True,
        "trust_env": True,
        "timeout": timeout,
        "headers": {"User-Agent": USER_AGENT},
    }
    if proxy:
        kwargs["proxy"] = proxy            # httpx 0.28 使用 proxy=，不是 proxies=
    return httpx.Client(**kwargs)


def _system_proxy() -> str | None:
    """复用现有工具读取 Windows 系统代理；失败不影响直连。"""
    try:
        from ..live.http_util import system_proxy

        return system_proxy(refresh=True)
    except Exception:  # noqa: BLE001 - 代理探测失败只应退回直连
        return None


def _probe(client: httpx.Client, url: str) -> bool:
    """只取 1 个字节判断附件是否存在，不下载整个包。"""
    with client.stream("GET", url, headers={"Range": "bytes=0-0"}) as response:
        status = int(response.status_code)
    if status in (200, 206):
        return True
    if status in (403, 404, 410):
        return False
    raise UpdateError(f"下载地址返回 HTTP {status}，请稍后重试。")


def release_url(version: str, mode: str | None = None, timeout: float = 15.0) -> str:
    """依次探测候选附件名，返回第一个可用的直链；全部不存在时给中文说明。"""
    candidates = release_candidates(version, mode)
    proxy: str | None = None
    tried_proxy = False
    while True:
        try:
            with _client(proxy, timeout=timeout) as client:
                for url in candidates:
                    if _probe(client, url):
                        return url
            raise _not_released(version)
        except UpdateError:
            raise
        except (httpx.HTTPError, OSError):
            if not tried_proxy:
                tried_proxy = True
                proxy = _system_proxy()
                if proxy:
                    continue
            raise UpdateError(_NETWORK_ERROR) from None


# ==================================================================== 下载
def _unlink(path: Path | str) -> None:
    try:
        Path(path).unlink()
    except OSError:
        pass


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise UpdateCancelled("更新已取消。")


def _call(callback, *args) -> None:
    """回调异常不能打断更新流程（设置窗口可能已经被销毁）。"""
    if callback is None:
        return
    try:
        callback(*args)
    except Exception:  # noqa: BLE001
        pass


def _debug(text: str) -> None:
    """写调试信息到 stderr；windowed 打包版 / helper 里 stderr 可能是 None。"""
    try:
        if sys.stderr is not None:
            print(text, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass


def _download_once(url: str, part: Path, cancel: threading.Event | None,
                   progress, proxy: str | None = None) -> None:
    """单次流式下载到 .part；连接中断用 _NetworkProblem 标记以便重试。"""
    _check_cancel(cancel)
    try:
        with _client(proxy, timeout=httpx.Timeout(30.0, read=60.0)) as client:
            with client.stream("GET", url) as response:
                status = int(response.status_code)
                if status != 200:
                    if status in (403, 404, 410):
                        raise UpdateError(
                            f"下载更新包失败（HTTP {status}），该版本可能已被删除，请稍后重试。")
                    raise UpdateError(f"下载更新包失败（HTTP {status}），请稍后重试。")
                try:
                    total = int(response.headers.get("Content-Length") or 0)
                except ValueError:
                    total = 0

                done = 0
                try:
                    handle = open(part, "wb")
                except OSError as exc:
                    raise UpdateError(
                        f"无法写入更新包文件：{exc.strerror or exc}") from None
                with handle:
                    try:
                        for chunk in response.iter_bytes(64 * 1024):
                            _check_cancel(cancel)
                            if not chunk:
                                continue
                            handle.write(chunk)
                            done += len(chunk)
                            _call(progress, done, total)
                    except httpx.HTTPError as exc:
                        raise _NetworkProblem(str(exc)) from None
                    except OSError as exc:      # 磁盘写满 / 目录只读
                        raise UpdateError(
                            f"写入更新包失败：{exc.strerror or exc}") from None
                if total and done < total:
                    raise _NetworkProblem("下载连接提前中断")
                if done <= 0:
                    raise UpdateError("下载到的更新包是空的，请稍后重试。")
    except (UpdateError, UpdateCancelled, _NetworkProblem):
        raise
    except httpx.HTTPError as exc:
        raise _NetworkProblem(str(exc)) from None


def _validate_zip(path: Path) -> None:
    """zip 完整性校验：损坏的包不能进入解压流程。"""
    try:
        with zipfile.ZipFile(path) as archive:
            bad = archive.testzip()
            if bad:
                raise UpdateError(f"更新包校验失败（{bad} 已损坏），请重新下载。")
    except UpdateError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        raise UpdateError("下载的更新包不是有效的 zip 文件，请稍后重试。") from None


def download(url: str, dest: Path, cancel: threading.Event | None = None,
             progress=None) -> Path:
    """流式下载到 ``dest.part``，校验通过后原子替换成 dest。

    网络失败会先用直连重试一次，再尝试系统代理；取消 / 校验失败立即清理临时文件。
    """
    dest = Path(dest)
    part = dest.with_name(dest.name + ".part")
    _check_cancel(cancel)
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(
            f"无法创建更新目录 {dest.parent}：{exc.strerror or exc}，"
            "请检查磁盘空间或目录权限后重试。") from None
    _unlink(part)

    proxy: str | None = None
    attempt = 0
    while attempt < 3:
        if attempt == 2:                    # 直连重试一次后，再试系统代理
            proxy = _system_proxy()
            if not proxy:
                break
        current_proxy = proxy if attempt == 2 else None
        attempt += 1
        try:
            _download_once(url, part, cancel, progress, current_proxy)
            _validate_zip(part)
            _check_cancel(cancel)
            try:
                size = part.stat().st_size
                if size <= 0:
                    raise UpdateError("下载到的更新包是空的，请稍后重试。")
                os.replace(part, dest)
            except OSError as exc:
                raise UpdateError(
                    f"无法保存更新包：{exc.strerror or exc}，请检查磁盘空间。") from None
            return dest
        except UpdateCancelled:
            _unlink(part)
            raise
        except UpdateError:
            _unlink(part)
            raise
        except _NetworkProblem:
            _unlink(part)
            continue
        except OSError:
            _unlink(part)
            raise UpdateError(
                "无法写入更新包文件，请检查磁盘空间或目录权限后重试。") from None
        except Exception as exc:  # noqa: BLE001 - 任何意外都要清掉大文件再报中文错误
            _unlink(part)
            _debug(f"[packaged_update] 下载失败 {type(exc).__name__}: {exc}")
            raise UpdateError("下载更新包失败，请稍后重试。") from None

    raise UpdateError(f"下载更新包失败，{_NETWORK_ERROR}")


# ==================================================================== 解压与校验
def extract_archive(zip_path: Path, dest: Path,
                    cancel: threading.Event | None = None) -> None:
    """安全解压：拒绝绝对路径、盘符、``..``、冒号、符号链接与目录穿越。"""
    zip_path, dest = Path(zip_path), Path(dest)
    _check_cancel(cancel)
    try:
        dest.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise UpdateError(
            f"无法创建解压目录 {dest}：{exc.strerror or exc}，请检查磁盘空间。") from None
    base = dest.resolve()

    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise UpdateError("更新包无法打开，可能已经损坏，请重新下载。") from None

    with archive:
        try:
            for info in archive.infolist():
                _check_cancel(cancel)
                raw_name = info.filename
                if not raw_name or "\x00" in raw_name:
                    raise UpdateError("更新包包含非法文件名，已拒绝解压。")

                name = raw_name.replace("\\", "/")
                if name.startswith("/") or name.startswith("//") or re.match(r"^[A-Za-z]:", name):
                    raise UpdateError("更新包包含绝对路径，已拒绝解压。")

                parts = [part for part in name.split("/") if part not in ("", ".")]
                if not parts:
                    continue
                if any(part == ".." for part in parts):
                    raise UpdateError("更新包包含 .. 路径，已拒绝解压以防止覆盖更新目录之外的文件。")
                if any(":" in part for part in parts):
                    raise UpdateError("更新包包含非法文件名（冒号），已拒绝解压。")

                # zip 的 unix 权限位里 0o120000 表示符号链接；Windows 常见解压漏洞之一
                mode = (info.external_attr >> 16) & 0xFFFF
                if (mode & 0xF000) == 0xA000:
                    raise UpdateError("更新包包含符号链接条目，已拒绝解压。")

                target = base.joinpath(*parts).resolve()
                if target != base and base not in target.parents:
                    raise UpdateError("更新包中的文件会写到更新目录之外，已拒绝解压。")

                if info.is_dir() or raw_name.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue

                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with archive.open(info) as source, open(target, "wb") as output:
                        while True:
                            _check_cancel(cancel)
                            chunk = source.read(64 * 1024)
                            if not chunk:
                                break
                            output.write(chunk)
                except (OSError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
                    raise UpdateError(f"解压更新包失败：{exc}") from None
        except UpdateError:
            raise
        except OSError as exc:
            raise UpdateError(f"解压更新包失败：{exc.strerror or exc}") from None


def _find_layout(dest: Path, mode: str) -> Path:
    """在解压目录里找到真正含 ``wisland.exe`` 的那一层（兼容有无顶层文件夹）。"""
    def matches(path: Path) -> bool:
        if not (path / "wisland.exe").is_file():
            return False
        return (path / "_internal").is_dir() if mode == "onedir" else True

    candidates = [dest]
    try:
        candidates += [path for path in sorted(dest.iterdir()) if path.is_dir()]
    except OSError as exc:
        raise UpdateError(f"无法读取更新包目录：{exc.strerror or exc}") from None

    for path in candidates:
        if not matches(path):
            continue
        if mode == "onefile" and (path / "_internal").is_dir():
            raise UpdateError(
                "更新包是文件夹版（onedir），与当前单文件版（onefile）不匹配，已取消更新。")
        return path

    if mode == "onedir":
        raise UpdateError(
            "更新包结构不正确：没有找到 wisland.exe 和 _internal 目录，"
            "请确认下载的是文件夹版压缩包。")
    raise UpdateError("更新包结构不正确：没有找到 wisland.exe，请确认下载的是单文件版压缩包。")


def _ensure_free_space(path: Path, zip_size: int) -> None:
    """解压前估算磁盘空间（按 zip 的 3.5 倍 + 32 MB 开销）。"""
    needed = int(max(0, zip_size) * 3.5) + 32 * 1024 * 1024
    # 目标目录可能还没创建，向上找到最近的已存在目录再取磁盘剩余空间
    probe = Path(path)
    while not probe.exists() and probe.parent != probe:
        probe = probe.parent
    try:
        free = int(shutil.disk_usage(str(probe)).free)
    except OSError:
        return
    if free < needed:
        raise UpdateError(
            f"磁盘空间不足：解压更新包大约需要 {_fmt_size(needed)}，"
            f"当前可用 {_fmt_size(free)}，请清理磁盘后重试。")


def package_version(stage: Path) -> str:
    """读取更新包版本：stage 根 / ``_internal`` 的 VERSION，否则读 exe 资源。"""
    version = _version_from_dir(stage)
    if version:
        return version
    version = _clean_version(_exe_file_version(Path(stage) / "wisland.exe") or "")
    if version:
        return version
    raise UpdateError(
        "无法读取更新包里 wisland.exe 的版本信息，已取消更新（请确认下载的是官方发布包）。")


def extract_package(zip_path: Path, dest: Path, mode: str, expected_version: str,
                    cancel: threading.Event | None = None) -> Path:
    """解压并校验布局与版本，返回含 ``wisland.exe`` 的目录。"""
    zip_path, dest = Path(zip_path), Path(dest)
    expected_version = _require_version(expected_version)
    _check_cancel(cancel)
    if not zip_path.is_file():
        raise UpdateError("更新包文件不存在，可能已被清理，请重新下载。")
    try:
        zip_size = zip_path.stat().st_size
    except OSError as exc:
        raise UpdateError(f"无法读取更新包：{exc.strerror or exc}") from None
    if zip_size <= 0:
        raise UpdateError("更新包是空文件，请重新下载。")

    _ensure_free_space(dest, zip_size)
    extract_archive(zip_path, dest, cancel)
    _check_cancel(cancel)

    stage = _find_layout(dest, mode)
    try:
        if (stage / "wisland.exe").stat().st_size <= 0:
            raise UpdateError("更新包里的 wisland.exe 是空文件，已取消更新。")
    except OSError as exc:
        raise UpdateError(f"无法读取更新包里的 wisland.exe：{exc.strerror or exc}") from None

    found = package_version(stage)
    try:
        same = _version_equal(found, expected_version)
    except UpdateError as exc:
        raise UpdateError(f"无法校验更新包版本：{exc}") from None
    if not same:
        raise UpdateError(
            f"更新包版本是 {found}，与目标版本 {expected_version} 不一致，已取消更新。")
    return stage


# onedir 版新 exe 启动必需的运行库 / Qt 文件；少任何一个都会在 Qt 初始化时崩掉
_PAYLOAD_REQUIRED = (
    Path("PySide6") / "plugins" / "platforms" / "qwindows.dll",
    Path("PySide6") / "Qt6Core.dll",
)


def _verify_payload(layout: Path, mode: str) -> None:
    """换文件之前校验更新包完整性；不完整就报错，绝不替换旧文件。

    :func:`extract_package` 只校验布局与版本，杀毒软件拦截、解压中断、手工改包都可能
    让 ``_internal`` 里少了 Qt 平台插件——这种包换进去，新 exe 会在 Qt 初始化时直接失败
    （“no Qt platform plugin could be initialized”），所以必须在动旧文件之前拦住。
    onefile 版只有 exe，校验逻辑与 ``extract_package`` 相同：非空即可。
    """
    layout = Path(layout)
    try:
        size = (layout / "wisland.exe").stat().st_size
    except OSError as exc:
        raise UpdateError(
            f"更新包不完整（缺少 wisland.exe：{exc.strerror or exc}），"
            "已取消更新，旧版本保持不变。") from None
    if size <= 0:
        raise UpdateError("更新包不完整（缺少 wisland.exe：文件为空），已取消更新，旧版本保持不变。")
    if mode != "onedir":
        return

    internal = layout / "_internal"
    if not internal.is_dir():
        raise UpdateError("更新包不完整（缺少 _internal 目录），已取消更新，旧版本保持不变。")
    missing = [rel for rel in _PAYLOAD_REQUIRED if not (internal / rel).is_file()]
    if _PAYLOAD_REQUIRED[0] in missing:
        # 宽松兜底：未来 PyInstaller / PySide6 可能把平台插件放到别的子目录，
        # 只要 _internal 下还能找到 platforms/qwindows.dll 就不判坏（日志留痕）。
        try:
            loose = next(internal.rglob("platforms/qwindows.dll"), None)
        except OSError:
            loose = None
        if loose is not None:
            missing.remove(_PAYLOAD_REQUIRED[0])
            _debug(f"[packaged_update] qwindows.dll 不在标准路径，已按宽松布局接受：{loose}")
    if missing:
        names = "、".join(f"_internal/{rel.as_posix()}" for rel in missing)
        hint = "（缺少 Qt 平台插件）" if _PAYLOAD_REQUIRED[0] in missing else ""
        raise UpdateError(
            f"更新包不完整（缺少 {names}）{hint}，已取消更新，旧版本保持不变。")
    try:
        python_dlls = list(internal.glob("python3*.dll"))
    except OSError:
        python_dlls = []
    if not any(path.is_file() for path in python_dlls):
        raise UpdateError(
            "更新包不完整（缺少 _internal/python3*.dll 解释器运行库），"
            "已取消更新，旧版本保持不变。")


def _tree_stats(path: Path) -> tuple[int, int]:
    """返回目录的 (文件数, 总字节数)；读不了的条目跳过（只用于空间估算与复制校验）。"""
    count = 0
    total = 0
    try:
        for item in Path(path).rglob("*"):
            try:
                if item.is_file():
                    count += 1
                    total += item.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return count, total


def _ensure_copy_space(root: Path, source: Path, extra: int = 64 * 1024 * 1024) -> None:
    """复制换装前确认磁盘剩余空间够用；不够就在动旧文件之前报中文错误。

    旧版本文件只是改名备份，不额外占空间；真正需要的是新 ``_internal`` 的完整体积。
    """
    needed = _tree_stats(source)[1] + int(extra)
    try:
        free = int(shutil.disk_usage(str(root)).free)
    except OSError:
        return
    if free < needed:
        raise UpdateError(
            f"磁盘空间不足：复制新版本文件大约需要 {_fmt_size(needed)}，"
            f"当前可用 {_fmt_size(free)}，请清理磁盘后重试。旧版本保持不变。")


def _verify_copied_internal(source: Path, target: Path) -> None:
    """复制后校验 ``_internal``：文件数与总大小必须和更新包完全一致。"""
    if _tree_stats(source) != _tree_stats(target):
        raise UpdateError(
            "复制新版本文件不完整（文件数量或大小与更新包不一致），已取消更新。")


# ==================================================================== 准备更新
def prepare_update(version: str, cancel: threading.Event | None = None, progress=None,
                   status=None, root: Path | None = None,
                   mode: str | None = None) -> dict:
    """完整的前台准备工作：找附件 → 下载 → 解压 → 校验。

    返回的 dict 直接交给 :func:`spawn_helper` 即可；失败 / 取消时会把 stage 目录整个删掉，
    避免在 ``data/updates`` 里留下 100 MB 以上的残留文件。
    """
    version = _require_version(version)
    root = Path(root).resolve() if root is not None else app_root()
    mode = mode or install_mode()
    _check_cancel(cancel)

    if version_tuple(version) < version_tuple(APP_VERSION):
        raise UpdateError(
            f"目标版本 {version} 低于当前版本 {APP_VERSION}，已取消更新。")

    _call(status, f"正在查找 v{version} 的打包版压缩包…", 3)
    url = release_url(version, mode)
    _call(status, f"正在下载 v{version} 的打包版压缩包…", 5)

    stage = stage_dir(root, version)
    if stage.exists():
        try:
            shutil.rmtree(stage)
        except OSError as exc:
            raise UpdateError(
                f"无法清理旧的更新目录 {stage}：{exc.strerror or exc}，"
                "请关闭占用它的程序后重试。") from None
    try:
        stage.mkdir(parents=True)
    except OSError as exc:
        raise UpdateError(
            f"无法创建更新目录 {stage}：{exc.strerror or exc}，"
            "请检查磁盘空间或目录权限。") from None

    zip_path = stage / f"wisland-{version}-{mode}.zip"
    try:
        # 下载阶段的进度由具体字节数回调驱动，状态文案只负责阶段切换
        download(url, zip_path, cancel, progress)
        _check_cancel(cancel)
        _call(status, "正在解压并校验更新包…", 82)
        layout = extract_package(zip_path, stage / "extract", mode, version, cancel)
        _check_cancel(cancel)
        # 换文件之前再确认一次包是完整的（尤其 Qt 平台插件），坏包绝不进入替换流程
        _verify_payload(layout, mode)
        _check_cancel(cancel)
        _call(status, "更新包校验通过，准备退出替换…", 98)
        return {
            "version": version,
            "mode": mode,
            "root": str(root),
            "stage": str(layout),
            "work": str(stage),
            "zip": str(zip_path),
            "url": url,
            "old_version": _installed_version(root),
        }
    except (UpdateCancelled, UpdateError):
        shutil.rmtree(stage, ignore_errors=True)
        raise
    except Exception as exc:  # noqa: BLE001 - 不让底层异常直接冒到界面
        shutil.rmtree(stage, ignore_errors=True)
        _debug(f"[packaged_update] 准备更新失败 {type(exc).__name__}: {exc}")
        raise UpdateError("准备更新包时出现意外错误，请稍后重试。") from None


def discard_stage(root: Path | None, version: str) -> None:
    """删除某个版本留下的 stage 目录（失败忽略；可放在后台线程里调用）。"""
    try:
        shutil.rmtree(stage_dir(Path(root or app_root()), version), ignore_errors=True)
    except OSError:
        pass


# ==================================================================== 任务与结果
def _write_json(path: Path, data: dict) -> None:
    """先写临时文件再 replace，避免 helper 读到写了一半的 job / result。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    try:
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(temp, path)
    except Exception:
        _unlink(temp)
        raise


def _write_result(root: Path, result: dict) -> None:
    try:
        _write_json(result_path(root), result)
    except OSError:
        pass


def read_result(root: Path | None = None) -> dict | None:
    """读取上次更新结果；没有 / 损坏 / 格式不对都返回 None。"""
    path = result_path(root)
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("status") not in ("ok", "error"):
        return None
    return data


def clear_result(root: Path | None = None) -> None:
    """界面展示过结果后清掉，避免每次打开设置都重复提示。"""
    _unlink(result_path(root))


# 关于页失败提示：hint 跟随自动回滚的状态，避免用户误以为都需要手动恢复。
HINT_UNCHANGED = "更新已取消，旧版本文件未改动，无需手动恢复。"
HINT_STILL_RUNNING = "新版本仍在运行，请先结束 wisland.exe，下次启动会自动恢复旧版本。"
HINT_REPAIR_FAILED = ("自动恢复旧版本失败，请重新解压更新包覆盖安装，或把 data/updates 里"
                      "时间戳最新的 *.old-* 改回原名。")


def _hint_rolled_back(old_version: str) -> str:
    """自动回滚成功时的提示文案（备份已经用于回滚，不需要用户手动恢复）。"""
    return (f"已自动回滚到 v{old_version or '旧版本'}，无需手动恢复"
            "（旧版本备份已用于回滚）。")


def result_hint(result: dict | None) -> str:
    """读取结果里的 hint；没有 / 为空 / 非字符串返回空串（兼容没有 hint 的旧结果）。"""
    if not isinstance(result, dict):
        return ""
    value = result.get("hint")
    if not isinstance(value, str):
        return ""
    return value.strip()


def failure_detail(result: dict | None) -> str:
    """关于页失败提示的详细一行：优先用新结果的 hint，旧结果回退到固定文案。"""
    if isinstance(result, dict):
        hint = result_hint(result)
        if hint:
            return hint
        backup = str(result.get("backup") or "").strip()
        if backup:
            return (f"备份位置：{backup}；可退出 wisland 后把 data/updates 里的 "
                    "*.old-* 备份改回原名恢复旧版本")
    return "可退出 wisland 后把 data/updates 里的 *.old-* 备份改回原名恢复旧版本"


def clear_job(root: Path | None = None) -> None:
    """清理没有被 helper 读取的任务文件（例如启动助手失败时）。"""
    _unlink(job_path(root))


def spawn_helper(root: Path, job: dict) -> bool:
    """把任务写到 ``data/updates/packaged-job.json``，再用**更新包里的新 exe**启动助手。

    为什么不用当前（旧）exe：旧版本正从 ``root/_internal`` 里加载 DLL，Windows 不允许改名
    这种“含打开文件的目录”，旧助手原地换装在文件夹版（onedir）上必然失败（还会因为旧的
    ``shutil.move`` 回退删掉半个 ``_internal``）。由 stage 里的新 exe 当助手则不受这个限制：
    它只使用 stage 自己的 ``_internal``，换成操作全部落在 root 上。

    返回 True 表示助手进程已经成功创建；调用方可以在约 200 ms 后退出 Qt。helper 自己
    会等当前进程真正退出后才动文件，所以这里不需要再等待。
    """
    if not isinstance(job, dict):
        return False
    root = Path(root).resolve()
    data = dict(job)
    data["root"] = str(root)
    data["pid"] = os.getpid()
    data.setdefault("created", time.strftime("%Y-%m-%d %H:%M:%S"))

    mode = str(data.get("mode") or "")
    version = str(data.get("version") or "")
    if mode not in MODES or not version:
        return False

    allowed = updates_dir(root).resolve()
    try:
        stage = Path(str(data.get("stage") or "")).resolve()
    except (OSError, RuntimeError):
        return False
    # stage 必须是 data/updates 的**真子目录**（不允许就是 updates 本身），
    # 保证助手 exe 只能来自更新解压目录。
    if allowed not in stage.parents:
        return False
    stage_exe = stage / "wisland.exe"
    if not stage_exe.is_file():
        return False
    if mode == "onedir" and not (stage / "_internal").is_dir():
        return False
    data["stage"] = str(stage)

    work = str(data.get("work") or "").strip()
    if work:
        try:
            work_path = Path(work).resolve()
        except (OSError, RuntimeError):
            return False
        # work 只能是 updates 的直接子目录（packaged-<ver>）
        if work_path.parent != allowed:
            return False
        data["work"] = str(work_path)

    data.setdefault("old_version", _installed_version(root))

    path = job_path(root)
    try:
        _write_json(path, data)
    except (OSError, TypeError, ValueError):
        return False

    flags = CREATE_NO_WINDOW | DETACHED_PROCESS
    try:
        subprocess.Popen(
            [str(stage_exe), "--apply-update", str(path)],
            cwd=str(root),
            env=launch_env(),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except Exception:  # noqa: BLE001 - 启动助手失败只需返回 False，界面会给出中文提示
        _unlink(path)
        return False


# ==================================================================== helper
def _append_log(root: Path | None, text: str) -> None:
    """helper 日志：``data/updates/helper.log``；写日志失败绝不能影响替换流程。"""
    if root is None:
        return
    try:
        folder = updates_dir(root)
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / LOG_NAME, "a", encoding="utf-8") as handle:
            handle.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {text}\n")
    except OSError:
        pass


def _process_alive(pid: int) -> bool:
    """Windows 上判断进程是否还活着。

    不能用 ``os.kill(pid, 0)``：在 Windows 上它实际会调用 TerminateProcess。
    """
    if os.name != "nt" or pid <= 0:
        return False
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # 打不开句柄不一定代表进程已退出：权限不足时保守地当作“仍在运行”，
            # 让 helper 等满超时后放弃替换，而不是去抢正被占用的文件。
            if int(ctypes.get_last_error()) == 5:       # ERROR_ACCESS_DENIED
                return True
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError):
        return False


def _wait_for_exit(pid: int, timeout: float = HELPER_TIMEOUT) -> bool:
    """轮询等待主进程退出；返回 True 表示已经退出。"""
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        if not _process_alive(pid):
            return True
        time.sleep(0.25)
    return not _process_alive(pid)


def _read_lock_pid(lock_file: Path) -> int:
    """读取 QLockFile 里的 PID（第一行）；读不到返回 0。"""
    try:
        lines = Path(lock_file).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return 0
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            return int(line)
        except ValueError:
            continue
    return 0


def _pid_alive(pid: int) -> bool | None:
    """判断进程是否存活：True/False；打不开句柄、无法判断时返回 None（不确定）。"""
    if os.name != "nt" or pid <= 0:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = (wintypes.HANDLE,
                                                ctypes.POINTER(wintypes.DWORD))
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            error = int(ctypes.get_last_error())
            if error == 5:            # ERROR_ACCESS_DENIED：进程存在但没权限打开
                return True
            if error == 87:           # ERROR_INVALID_PARAMETER：PID 不存在
                return False
            return None
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return None
            return code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    except (OSError, AttributeError, ValueError):
        return None


def another_instance_running(root: Path | None = None) -> bool:
    """启动自愈前的轻量判断：已有实例在运行就跳过自愈。

    onefile 的 exe 允许在运行中被改名，第二个实例可能在 Qt 之前把正在运行的安装静默
    降级；这里读 QLockFile 里的 PID，用 ``OpenProcess`` 判断存活。判断失败按“不确定”
    处理 → 跳过自愈，交给下次启动。纯 ctypes / 文件读取，不导入 Qt。
    """
    try:
        root = Path(root).resolve() if root is not None else app_root()
    except (OSError, RuntimeError):
        return True          # 路径都判断不了，保守跳过
    pid = _read_lock_pid(root / "data" / "wisland.lock")
    if pid <= 0:
        return False
    alive = _pid_alive(pid)
    if alive is None:
        return True
    return alive


def _startup_probe_timeout(mode: str) -> float:
    """按安装形态返回等待新进程确认启动的时长（onefile 首次启动要解压，给更长时间）。"""
    if mode == "onefile":
        return STARTUP_PROBE_SECONDS_ONEFILE
    return STARTUP_PROBE_SECONDS


def _wait_startup_confirmed(root: Path, proc: subprocess.Popen | None,
                            mode: str = "onedir",
                            timeout: float | None = None) -> str:
    """等待新进程确认启动，返回状态字符串。

    - ``"ok"``：pending 被删（新版本自己确认了启动）；
    - ``"exited"``：进程在确认前退出（通常是启动失败，可安全回滚）；
    - ``"killed"``：超时后 kill 成功、进程已退出（可安全回滚）；
    - ``"running"``：超时后 kill 不掉，进程仍在运行（**不能回滚**，否则会和它抢文件）。

    新版本在 ``wisland/app.py`` 里启动后约 1.5 秒调用 :func:`confirm_startup` 删掉标记，
    helper 一直盯着 pending 与子进程状态。超时说明新版本卡在启动阶段（例如 Qt 弹出
    “no Qt platform plugin” 致命错误框）；先安全地 kill，再根据进程是否真的退出返回
    ``"killed"`` 或 ``"running"``，由调用方决定回滚还是保留 pending 交给下次启动。
    """
    marker = startup_path(root)
    if timeout is None:
        timeout = _startup_probe_timeout(mode)
    deadline = time.monotonic() + max(1.0, float(timeout))
    while time.monotonic() < deadline:
        if not marker.is_file():
            return "ok"
        try:
            exited = proc is None or proc.poll() is not None
        except Exception:  # noqa: BLE001 - Popen 已异常关闭时按“已退出”处理
            exited = True
        if exited:
            return "exited"
        time.sleep(0.25)
    if not marker.is_file():
        return "ok"
    if proc is not None:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:  # noqa: BLE001 - 进程可能已经自己退出 / wait 超时
            pass
        try:
            if proc.poll() is None:
                return "running"
        except Exception:  # noqa: BLE001 - 查询失败按“已退出”处理
            return "killed"
    return "killed"


def _launch_exe(exe: Path, root: Path) -> subprocess.Popen:
    """与 spawn_helper 相同的方式拉起一个 exe（返回 Popen，不做等待）。

    env 必须是 :func:`launch_env` 的干净环境：否则 PyInstaller 子进程会复用当前进程的
    ``_MEI`` 解压目录，旧应用退出时它被删掉，新 exe 起来就找不到 Qt 平台插件。
    """
    return subprocess.Popen(
        [str(exe)],
        cwd=str(root),
        env=launch_env(),
        creationflags=CREATE_NO_WINDOW | DETACHED_PROCESS,
        close_fds=True,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _load_job(job_file: Path) -> dict | None:
    try:
        data = json.loads(job_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _maybe_root(job: dict) -> Path | None:
    try:
        root = Path(str(job.get("root") or ""))
    except (TypeError, ValueError):
        return None
    return root if root.is_dir() else None


def _root_from_job_path(job_file: Path) -> Path | None:
    """从 ``<root>/data/updates/packaged-job.json`` 反推 root；形状不对返回 None。"""
    try:
        path = job_file.resolve()
    except OSError:
        return None
    parents = path.parents
    if len(parents) < 3:
        return None
    if parents[0].name.lower() != "updates" or parents[1].name.lower() != "data":
        return None
    return parents[2]


def _validate_job(job: dict) -> tuple[Path, Path, Path | None, str, str, int, str]:
    """校验 job；返回 (root, stage, work, mode, version, pid, old_version)。"""
    try:
        pid = int(job.get("pid") or 0)
    except (TypeError, ValueError):
        raise UpdateError("任务文件里的进程号无效。") from None
    if pid <= 0:
        raise UpdateError("任务文件里的进程号无效。")

    root_raw = str(job.get("root") or "").strip()
    stage_raw = str(job.get("stage") or "").strip()
    mode = str(job.get("mode") or "").strip()
    version_raw = str(job.get("version") or "").strip()
    if not root_raw or not stage_raw or not version_raw:
        raise UpdateError("任务文件缺少 root / stage / version。")
    if mode not in MODES:
        raise UpdateError(f"任务文件里的安装形态无效：{mode or '（空）'}。")
    version = _require_version(version_raw)

    root = Path(root_raw)
    if not root.is_dir():
        raise UpdateError(f"程序目录不存在：{root}")
    root = root.resolve()

    allowed = updates_dir(root).resolve()
    try:
        stage = Path(stage_raw).resolve()
    except (OSError, RuntimeError):
        raise UpdateError(f"更新包目录无效：{stage_raw}") from None
    # stage 必须是 data/updates 的真子目录（不允许就是 updates 本身）
    if allowed not in stage.parents:
        raise UpdateError("更新包目录不在 data/updates 下，已拒绝执行。")

    # 助手现在从 stage 里的新 exe 启动（旧 exe 的 _internal 被自己锁住，改不了），
    # 兼容旧的“从安装目录 exe 启动”形态：只允许这两种 exe 位置，其余一律拒绝。
    if is_frozen():
        try:
            exe_dir = Path(sys.executable).resolve().parent
        except (OSError, RuntimeError):
            exe_dir = None
        if exe_dir != root and exe_dir != stage:
            raise UpdateError(f"任务文件里的程序目录与当前 exe 不一致：{root}")

    work_raw = str(job.get("work") or "").strip()
    work: Path | None = None
    if work_raw:
        try:
            work = Path(work_raw).resolve()
        except (OSError, RuntimeError):
            raise UpdateError(f"更新工作目录无效：{work_raw}") from None
        # work 只能是 updates 的直接子目录（packaged-<ver>）
        if work.parent != allowed:
            raise UpdateError("更新工作目录不在 data/updates 下，已拒绝执行。")

    old_version = _clean_version(str(job.get("old_version") or ""))
    if not old_version:
        old_version = _installed_version(root)
    return root, stage, work, mode, version, pid, old_version


def _unique_path(path: Path) -> Path:
    """备份重名时追加 ``-2``、``-3``；BACKUP_RE 容忍这个序号。"""
    if not path.exists():
        return path
    for index in range(2, 100):
        candidate = path.with_name(f"{path.name}-{index}")
        if not candidate.exists():
            return candidate
    raise UpdateError(f"备份文件名重复过多：{path.name}")


def _move_path(source: Path, target: Path) -> None:
    """同卷优先 rename，文件跨卷可退回 shutil.move；**目录永远不做“复制 + 删源”**。

    ``shutil.move`` 对目录是 copytree + rmtree：目录里若有正在使用的文件，复制会成功、
    删源却失败，结果留下半套文件（旧版 onedir 更新把安装目录 ``_internal`` 删一半、
    导致 Qt 平台插件消失就是这个原因）。所以目录只允许 rename，失败直接抛错交给调用方
    回滚；换装 / 回滚路径请优先使用 :func:`_rename_path`。

    注意：本函数目前**没有生产调用方**（只有临时单测覆盖），保留是为了兼容历史调用与
    说明“目录不允许复制回退”的语义；源码模式的 ``wisland/services/updater.py`` 里仍有
    同类隐患（按 AGENTS 本次不修改，见提交说明）。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        raise OSError(f"目标已经存在：{target}")
    try:
        os.replace(source, target)
        return
    except OSError:
        if source.is_dir() and not source.is_symlink():
            raise
    shutil.move(str(source), str(target))


def _copy_file_atomic(source: Path, target: Path) -> None:
    """把 ``source`` 复制到 ``target``：先写临时文件，校验大小一致后 ``os.replace`` 原子替换。

    直接 ``shutil.copy2(stage_exe, root/"wisland.exe")`` 中途失败会给安装目录留下半截
    exe；它又不在 ``placed`` 里，回滚时会因“目标已存在”跳过恢复，旧 exe 永久留在备份里。
    这里保证 root 上要么没有 exe、要么是完整 exe。
    """
    source, target = Path(source), Path(target)
    tmp = target.with_name(f"{target.name}.new-{os.getpid()}")
    _unlink(tmp)
    try:
        shutil.copy2(source, tmp)
        try:
            size = tmp.stat().st_size
            want = source.stat().st_size
        except OSError as exc:
            raise UpdateError(f"复制新版本文件失败：{exc.strerror or exc}") from None
        if size != want:
            raise UpdateError("复制新版本文件不完整（大小与更新包不一致），已取消更新。")
        os.replace(tmp, target)
    except Exception:
        _unlink(tmp)
        raise


def _remove_path(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    elif path.exists() or path.is_symlink():
        path.unlink()


def _discard_placed(path: Path, trash: Path | None) -> None:
    """回滚时把新装上去的文件移走：优先 rename 到 trash 目录，失败再尝试删除。

    「移动」永不复制：新装上的目录可能很大，也可能有残留句柄；rename 失败时删除能删多少
    算多少，实在删不掉就留在原地（由调用方记录到错误信息里，不会静默丢掉）。
    """
    if trash is not None:
        try:
            trash.mkdir(parents=True, exist_ok=True)
            _rename_path(path, _unique_path(trash / path.name))
            return
        except OSError:
            pass
    _remove_path(path)


def _rollback_files(placed: list[Path], backups: list[tuple[Path, Path]],
                    trash: Path | None = None) -> list[str]:
    """按相反顺序回滚：先移走新文件，再把备份 rename 回原位。返回无法回滚的条目。

    这里刻意捕获 ``Exception``（不只是 ``OSError``）：任何一类失败都不能让回滚循环中断，
    否则调用方（``_helper_failure``）可能根本执行不到（不会写 result / 拉起旧版本）。
    """
    errors: list[str] = []
    for path in reversed(placed):
        try:
            _discard_placed(path, trash)
        except Exception as exc:  # noqa: BLE001 - 回滚要尽力走完，单条失败只记录
            errors.append(f"{path.name}：{getattr(exc, 'strerror', None) or exc}")
    for backup, original in reversed(backups):
        if original.exists():
            errors.append(f"{original.name} 已存在，未覆盖")
            continue
        try:
            _rename_path(backup, original)
        except Exception as exc:  # noqa: BLE001 - 同上
            errors.append(f"{original.name}：{getattr(exc, 'strerror', None) or exc}")
    return errors


def _cleanup_helper_work(work: Path | None) -> None:
    """助手退出前只清理 stage 里的 zip / .part，**不要删整个 stage**。

    新版助手就是 stage 里的新 exe，它自己正从 ``stage/_internal`` 运行；删整个 stage 会
    失败（也可能删掉一半）。剩下的 stage 交给下次启动的 :func:`cleanup_stale` 按
    ``STALE_STAGE_SECONDS`` 清理，zip 不再需要，顺手删掉省 100 MB 以上空间。
    """
    if work is None:
        return
    try:
        for pattern in ("*.zip", "*.part"):
            for path in Path(work).glob(pattern):
                _unlink(path)
    except OSError:
        pass


def _try_launch_old(root: Path | None) -> None:
    """尽量重新拉起旧版本；打包版只允许启动安装目录里的 wisland.exe。

    助手可能是安装目录的旧 exe（旧形态），也可能是 ``data/updates`` 里 stage 的新 exe
    （新形态）；两种情况下都允许拉起 root 里的旧版本，其余位置一律拒绝。
    """
    if root is None:
        return
    try:
        root = root.resolve()
        if is_frozen():
            exe_dir = Path(sys.executable).resolve().parent
            if exe_dir != root:
                allowed = updates_dir(root).resolve()
                if allowed != exe_dir and allowed not in exe_dir.parents:
                    return
        exe = root / "wisland.exe"
        if not exe.is_file():
            return
        _launch_exe(exe, root)
        _append_log(root, "已尝试重新启动旧版本。")
    except Exception as exc:  # noqa: BLE001 - 重启失败只能写日志，不能让 helper 崩溃
        _append_log(root, f"重新启动旧版本失败：{exc}")


# ==================================================================== 启动握手与自愈
def _read_pending(root: Path) -> dict | None:
    """读取 ``startup-pending.json``；没有 / 损坏 / 结构不对返回 None。"""
    try:
        data = json.loads(startup_path(root).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return None
    return data


def _release_dir_locks() -> None:
    """释放 ``importlib.metadata`` 对 ``base_library.zip`` 的缓存句柄。

    Windows 不允许改名“包含打开文件”的目录；而 ``importlib.metadata`` 的 FastPath 缓存
    会为 ``sys.path`` 上的 ``base_library.zip`` 留一个打开的 ZipFile（实测 helper / app
    进程里能查到这个句柄），导致 ``_internal`` 改名一定失败（WinError 5）。换装 / 自愈前
    必须丢掉这个缓存。清理失败也不抛异常：真的改不了名时上层会安全放弃。
    """
    try:
        import gc
        import importlib.metadata as metadata

        finder = getattr(metadata, "MetadataPathFinder", None)
        invalidate = getattr(finder, "invalidate_caches", None)
        if callable(invalidate):
            invalidate()                       # Python 3.12+ 提供，清 FastPath 缓存
        else:
            metadata.FastPath.__new__.cache_clear()   # 更老的版本：直接清 FastPath 缓存
        gc.collect()
        return
    except Exception:  # noqa: BLE001 - 上面的路径不可用时走下面的兜底
        pass
    try:
        import gc
        import importlib.metadata as metadata

        metadata.FastPath.__new__.cache_clear()       # Python 3.12+ 的 FastPath 用 lru_cache
        gc.collect()
    except Exception:  # noqa: BLE001 - 都失败就吞掉，rename 失败时上层安全放弃
        pass


def _rename_path(source: Path, target: Path) -> None:
    """只做同卷 rename，绝不退回 ``shutil.move`` 的“复制 + 删除源”。

    ``shutil.move`` 对目录是 copytree + rmtree：对正在被本进程使用的 ``_internal``，
    复制会成功、删源必然失败，结果留下半套文件、把还能启动的安装弄坏。这里只接受
    rename（目录 rename 前请先调用 :func:`_release_dir_locks`），失败直接抛错交给调用方
    回滚或安全放弃。
    """
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() or target.is_symlink():
        raise OSError(f"目标已经存在：{target}")
    os.replace(source, target)


def _restore_originals(moved: list[tuple[Path, Path]], root: Path) -> None:
    """自愈失败时把已经移到一边的 original 放回去（尽力而为，失败只记日志）。"""
    for target, original in reversed(moved):
        try:
            if not original.exists():
                _rename_path(target, original)
        except (OSError, UpdateError) as exc:
            _append_log(root, f"恢复 {original.name} 现场失败：{exc}")


def confirm_startup(root: Path | None = None, version: str | None = None) -> bool:
    """新进程启动成功后的握手：版本匹配才删掉 pending，helper 看到它消失即判定成功。

    由 ``wisland/app.py`` 在 Qt 事件循环启动后调用。版本必须匹配，避免用户手动拉起的
    旧 exe 误确认一次更新；任何异常都吞掉，绝不能影响界面启动。
    """
    try:
        root = Path(root).resolve() if root is not None else app_root()
        marker = startup_path(root)
        if not marker.is_file():
            return False
        data = _read_pending(root)
        if data is None:
            return False
        current = str(data.get("version") or "")
        if not current:
            return False
        try:
            same = _canonical_version(current) == _canonical_version(version or APP_VERSION)
        except UpdateError:
            return False
        if not same:
            _append_log(root, f"启动确认版本不匹配：标记 v{current} / 当前 v{version or APP_VERSION}，保留标记。")
            return False
        _unlink(marker)
        _append_log(root, f"新版本 v{current} 已确认启动。")
        return True
    except Exception:  # noqa: BLE001 - 启动确认失败不能影响界面
        return False


def repair_pending_startup(root: Path | None = None) -> bool:
    """Qt 初始化之前的自愈：助手没等到启动确认就消失时，把更新回滚掉。

    纯文件操作，绝不导入 Qt。场景：helper 替换完文件、写好 ``startup-pending.json``
    并拉起新 exe 后，自己被杀掉 / 卡在等待里 / 电脑重启，新版本可能根本起不来；这时
    旧版本只存在于 ``data/updates`` 的 ``*.old-*`` 备份里，必须在 Qt 之前恢复。

    回滚分两阶段，避免“备份消耗了一半、旧文件却拼不起来”：
    1. 先把所有仍存在、且备份还没消耗的 original 改名到
       ``data/updates/packaged-startup-trash-*``；任何一步失败都撤销已移动的文件，
       备份一个都不消耗；
    2. 再把备份逐个 rename 回原位；第二阶段失败时保留 pending，下次启动幂等重试
       （original 已经不在原位，第一阶段会自然跳过）。

    失败达到 ``STARTUP_MAX_ATTEMPTS`` 次或 pending 超过 ``STARTUP_ABANDON_SECONDS``：
    写一条失败结果、删除 pending + job、不再自动重试（不拉起旧版本），交给用户手动恢复。

    返回 True 表示确实回滚了（调用方应直接退出，让重新拉起的旧版本接管）。
    """
    try:
        root = Path(root).resolve() if root is not None else app_root()
    except (OSError, RuntimeError):
        return False
    try:
        return _repair_pending_body(root)
    except Exception as exc:  # noqa: BLE001 - 自愈失败也不能影响启动
        _append_log(root, f"启动自愈出错 {type(exc).__name__}: {exc}")
        return False


def _pending_attempts(data: dict) -> int:
    """读取 pending 里的自愈尝试次数；非法值按 0 处理。"""
    try:
        return max(0, int(data.get("attempts") or 0))
    except (TypeError, ValueError):
        return 0


def _give_up_startup_repair(root: Path, data: dict, reason: str) -> bool:
    """自动恢复放弃：写失败结果、删除 pending 与 job，不拉起旧版本（交给手动恢复）。"""
    old_version = _clean_version(str(data.get("old_version") or "")) or "未知"
    version = _clean_version(str(data.get("version") or "")) or ""
    backup_dir = updates_dir(root)
    message = (f"自动恢复旧版本失败（{reason}），备份保留在 {backup_dir}。"
               "请按 README 手动恢复：先删除或改掉残留的 _internal / wisland.exe"
               "（如改名为 _internal.broken），再把时间戳最新的 *.old-* 备份改回原名。")
    _write_result(root, {
        "status": "error",
        "mode": str(data.get("mode") or ""),
        "version": version,
        "old_version": old_version,
        "message": message,
        "hint": HINT_REPAIR_FAILED,
        "backup": str(backup_dir),
        "backups": [],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    _unlink(startup_path(root))
    _unlink(job_path(root))
    _append_log(root, message)
    return False


def _retry_or_give_up(root: Path, data: dict, reason: str) -> bool:
    """自愈本次失败：累计尝试次数；达到上限 / 过旧就放弃，否则写回 pending 下次再试。"""
    attempts = _pending_attempts(data) + 1
    data["attempts"] = attempts
    data["last_try"] = time.time()
    try:
        marked_at = float(data.get("time") or 0)
    except (TypeError, ValueError):
        marked_at = 0.0
    expired = (time.time() - marked_at) > STARTUP_ABANDON_SECONDS
    if attempts >= STARTUP_MAX_ATTEMPTS or expired:
        return _give_up_startup_repair(root, data, f"{reason}，已尝试 {attempts} 次")
    try:
        _write_json(startup_path(root), data)
    except (OSError, TypeError, ValueError):
        pass
    _append_log(root, f"启动自愈本次未完成（{reason}），第 {attempts}/{STARTUP_MAX_ATTEMPTS} 次，下次启动重试。")
    return False


def _repair_pending_body(root: Path) -> bool:
    """``repair_pending_startup`` 的实际流程（调用方已保证 root 是绝对路径）。"""
    marker = startup_path(root)
    if not marker.is_file():
        return False
    data = _read_pending(root)
    if data is None:
        _append_log(root, "启动标记损坏，已跳过自动恢复。")
        return False

    try:
        marked_at = float(data.get("time") or 0)
    except (TypeError, ValueError):
        marked_at = 0.0
    now = time.time()
    # helper 可能还在等新进程确认启动；时间太近就不插手，交给 helper 自己回滚
    if now - marked_at < STARTUP_STALE_SECONDS:
        return False
    # 时间戳必须是合理的过去时间（允许 5 分钟时钟偏差），否则安全放弃
    if marked_at <= 0 or marked_at > now + 300:
        _append_log(root, f"启动标记时间不合理（{marked_at}），已跳过自动恢复。")
        return _retry_or_give_up(root, data, "启动标记时间不合理")

    allowed = updates_dir(root).resolve()
    items: list[tuple[Path, Path]] = []
    for item in data.get("items") or []:
        if not isinstance(item, dict):
            _append_log(root, "启动标记里的条目格式不正确，已跳过自动恢复。")
            return _retry_or_give_up(root, data, "启动标记条目格式不正确")
        name = str(item.get("original") or "")
        if name not in ("wisland.exe", "_internal"):
            _append_log(root, f"启动标记里的目标文件名不合法（{name}），已跳过自动恢复。")
            return _retry_or_give_up(root, data, "启动标记目标文件名不合法")
        try:
            backup = Path(str(item.get("backup") or "")).resolve()
        except (OSError, RuntimeError):
            _append_log(root, "启动标记里的备份路径无效，已跳过自动恢复。")
            return _retry_or_give_up(root, data, "启动标记备份路径无效")
        # 备份必须是 data/updates 的直接子项，且文件名符合 *.old-<ver>-<时间戳> 备份格式
        if backup.parent != allowed or not backup.name.startswith(name + ".old-") \
                or BACKUP_RE.search(backup.name) is None:
            _append_log(root, f"启动标记里的备份路径不合法：{backup}")
            return _retry_or_give_up(root, data, "启动标记备份路径不合法")
        items.append((backup, root / name))
    if not items:
        return _retry_or_give_up(root, data, "启动标记没有可恢复的条目")

    # 备份缺失：只有“之前失败过、且 original 已恢复”才算幂等跳过；
    # 首次尝试就缺备份（可能被清理 / 标记被篡改）按失败处理，累计 attempts。
    attempted_before = str(data.get("phase") or "") == "moved"
    missing = [backup for backup, original in items
               if not backup.exists()
               and not (attempted_before and original.exists())]
    if missing:
        _append_log(root, f"启动标记引用的备份已不存在：{missing[0]}")
        return _retry_or_give_up(root, data, "备份文件缺失")

    # onedir 要改名 root/_internal：先释放 importlib.metadata 对 base_library.zip 的缓存
    # 句柄，否则 Windows 一定拒绝（WinError 5），自愈会永远失败。
    if any(original.name == "_internal" for _backup, original in items):
        _release_dir_locks()

    trash = allowed / f"{STAGE_PREFIX}startup-trash-{time.strftime('%Y%m%d-%H%M%S')}"
    moved: list[tuple[Path, Path]] = []
    # 第一阶段：把仍存在的 original 全部移走；失败就撤销，备份一个都不消耗。
    # 备份已经不在的条目说明上次已经恢复过，不再动它的 original。
    for backup, original in items:
        if not backup.exists():
            continue
        if not (original.exists() or original.is_symlink()):
            continue
        try:
            trash.mkdir(parents=True, exist_ok=True)
            target = _unique_path(trash / original.name)
            _rename_path(original, target)
        except Exception as exc:  # noqa: BLE001 - rename 失败要撤销现场
            _append_log(root, f"无法移走替换后的 {original.name}（可能有文件正在使用）：{exc}")
            _restore_originals(moved, root)
            shutil.rmtree(trash, ignore_errors=True)
            return _retry_or_give_up(root, data, f"无法移走 {original.name}")
        moved.append((target, original))
        _append_log(root, f"已把替换后的 {original.name} 移到 {target}，等待恢复")

    # 第一阶段全部完成：把 phase 写回 pending，这样第二阶段失败 / 断电后下次启动
    # 能识别“original 已经移走、备份还没消耗”，幂等重试而不是把旧文件再移一次。
    if moved:
        data["phase"] = "moved"
        try:
            _write_json(marker, data)
        except (OSError, TypeError, ValueError):
            pass

    # 第二阶段：备份 rename 回原位；失败时保留 pending，下次启动幂等重试
    restored = 0
    for backup, original in items:
        if original.exists():
            restored += 1          # 上次已经恢复过这一项
            continue
        try:
            _rename_path(backup, original)
        except Exception as exc:  # noqa: BLE001 - 保留现场交给下次重试
            _append_log(root, f"从备份恢复 {original.name} 失败：{exc}")
            return _retry_or_give_up(root, data, f"恢复 {original.name} 失败")
        restored += 1
        _append_log(root, f"已从备份 {backup.name} 恢复 {original.name}")
    if restored != len(items):   # 备份和 original 都不存在：无法恢复
        return _retry_or_give_up(root, data, "备份文件缺失")

    # trash 里可能还有当前进程正在用的 DLL（删不掉），删多少算多少，剩下交给 cleanup_stale
    try:
        shutil.rmtree(trash, ignore_errors=True)
    except OSError:
        pass

    old_version = _clean_version(str(data.get("old_version") or "")) or "旧版本"
    version = _clean_version(str(data.get("version") or "")) or ""
    message = (f"新版本启动失败（可能是 Qt 平台插件缺失或被杀毒软件拦截），"
               f"已自动回滚到 v{old_version}")
    _write_result(root, {
        "status": "error",
        "mode": str(data.get("mode") or ""),
        "version": version,
        "old_version": old_version,
        "message": message,
        "hint": _hint_rolled_back(old_version),
        "backup": str(updates_dir(root)),
        "backups": [str(backup) for backup, _original in items],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    })
    _unlink(marker)
    _unlink(job_path(root))
    _append_log(root, "启动自愈完成：已回滚到旧版本并删除启动标记。")
    _try_launch_old(root)
    return True


def _helper_failure(root: Path, job_file: Path, work: Path | None, mode: str, version: str,
                    old_version: str, message: str, backups: list[tuple[Path, Path]],
                    launch_old: bool, startup_pending: bool = False,
                    hint: str = "") -> int:
    """写失败结果、尽量重新拉起旧 exe，并清理 stage。"""
    if not hint and not backups:
        # 旧文件一个都没动过（stage 缺失 / 二次预检失败 / 空间不足 / updates 创建失败等）：
        # 没有备份可恢复，不能让关于页提示用户去改不存在的 *.old-*。
        hint = HINT_UNCHANGED
    _append_log(root, f"更新失败：{message}")
    result = {
        "status": "error",
        "mode": mode,
        "version": version,
        "old_version": old_version,
        "message": message,
        "hint": hint,
        "backup": str(updates_dir(root)),
        "backups": [str(path) for path, _original in backups],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    _write_result(root, result)

    if startup_pending:
        # 回滚完成后必须删掉启动标记，否则下次启动的 repair_pending_startup 会重复回滚
        _unlink(startup_path(root))

    if launch_old:
        # 即使回滚有残留也尝试拉起：QLockFile 会阻止双开，重复启动是安全的
        _try_launch_old(root)

    _cleanup_helper_work(work)
    _unlink(job_file)
    return 1


def _run_helper_body(job_path: str | os.PathLike) -> int:
    """``--apply-update`` 模式的实际流程：等旧进程退出，替换文件，拉起新 exe。

    返回进程退出码（0 成功 / 1 失败）。这里不初始化 Qt、不碰 QLockFile、不弹窗，
    也不在 rename 之后导入任何包内模块，避免旧 ``_internal`` 改名后懒加载失败。
    """
    job_file = Path(job_path)
    job = _load_job(job_file)
    if job is None:
        # 任务文件损坏时不知道 stage 在哪，但可以从固定路径反推 root，尽量把旧版本拉起来
        root = _root_from_job_path(job_file)
        _append_log(root, "更新任务文件损坏，已跳过本次替换。")
        _try_launch_old(root)
        _unlink(job_file)
        return 1

    try:
        root, stage, work, mode, version, pid, old_version = _validate_job(job)
    except UpdateError as exc:
        root = _maybe_root(job)
        _append_log(root, f"更新任务无效：{exc}")
        _try_launch_old(root)
        _unlink(job_file)
        return 1

    _append_log(root, f"收到更新任务：v{version}（{mode}），等待主进程 {pid} 退出…")
    try:
        exited = _wait_for_exit(pid, HELPER_TIMEOUT)
    except Exception as exc:  # noqa: BLE001 - 探测失败按“仍未退出”处理，避免误替换
        _append_log(root, f"等待主进程退出时出错：{exc}")
        exited = False
    if not exited:
        message = (f"旧进程没有在 {HELPER_TIMEOUT:.0f} 秒内退出，"
                   "为避免文件被占用已取消替换；已尝试重新启动旧版本，"
                   "若没有反应请手动重启 wisland。")
        _append_log(root, message)
        _write_result(root, {
            "status": "error",
            "mode": mode,
            "version": version,
            "old_version": old_version,
            "message": message,
            "backup": str(updates_dir(root)),
            "backups": [],
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        # 旧进程可能只是卡在退出流程：QLockFile 会让重复实例自行退出，
        # 但万一它其实已经退出，这次拉起就能把旧版本恢复回来。
        _try_launch_old(root)
        _unlink(job_file)
        return 1

    # 旧进程完全退出后再等一小会儿，让配置 / 日志 / 锁文件句柄释放
    time.sleep(0.3)
    _append_log(root, "主进程已退出，开始替换文件。")

    if not stage.is_dir():
        return _helper_failure(
            root, job_file, work, mode, version, old_version,
            "更新包目录不存在（可能已被清理），已取消更新。", [], True)
    if not (stage / "wisland.exe").is_file():
        return _helper_failure(
            root, job_file, work, mode, version, old_version,
            "更新包缺少 wisland.exe，已取消更新。", [], True)
    if mode == "onedir" and not (stage / "_internal").is_dir():
        return _helper_failure(
            root, job_file, work, mode, version, old_version,
            "更新包缺少 _internal 目录，已取消更新。", [], True)

    # 双保险：下载后 prepare_update 已经校验过一次；替换前再确认文件真的完整落盘，
    # 坏包（尤其缺 Qt 平台插件）绝不能动旧文件。
    try:
        _verify_payload(stage, mode)
    except UpdateError as exc:
        return _helper_failure(root, job_file, work, mode, version, old_version,
                               str(exc), [], True)

    updates = updates_dir(root)
    try:
        updates.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _helper_failure(
            root, job_file, work, mode, version, old_version,
            f"无法创建备份目录：{exc.strerror or exc}", [], True)

    # onedir 复制换装前先确认磁盘空间：不够就在动旧文件之前退出（旧版本保持不变）。
    if mode == "onedir":
        try:
            _ensure_copy_space(root, stage / "_internal")
        except UpdateError as exc:
            return _helper_failure(root, job_file, work, mode, version, old_version,
                                   str(exc), [], True)
        # 兼容“旧形态助手”（从 root exe 启动）：先释放 importlib.metadata 对
        # _internal/base_library.zip 的缓存句柄，否则 rename 自己的 _internal 会被拒绝。
        _release_dir_locks()

    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe_old = _safe_version(old_version)
    placed: list[Path] = []
    backups: list[tuple[Path, Path]] = []
    trash = updates / f"{STAGE_PREFIX}startup-trash-{stamp}"
    staging: Path | None = None

    def backup(source: Path) -> None:
        target = _unique_path(updates / f"{source.name}.old-{safe_old}-{stamp}")
        _rename_path(source, target)      # rename-only：绝不 shutil.move（复制 + 删源会留半套）
        backups.append((target, source))
        _append_log(root, f"已备份 {source.name} → {target}")

    try:
        if mode == "onedir":
            old_internal = root / "_internal"
            old_exe = root / "wisland.exe"
            stage_internal = stage / "_internal"
            stage_exe = stage / "wisland.exe"
            if not old_internal.is_dir():
                raise UpdateError("当前安装目录缺少 _internal 目录，无法按文件夹版更新。")
            if not old_exe.is_file():
                raise UpdateError("当前安装目录缺少 wisland.exe，无法更新。")
            # 旧版本已退出、助手来自 stage，root/_internal 不再被任何进程使用：
            # 先把旧文件 rename 备份，再把新目录复制到 updates 下的临时目录、rename 就位。
            # 复制 + rename 的顺序保证 root 上永远不会出现“半套 _internal”。
            backup(old_internal)
            backup(old_exe)
            staging = updates / f"_internal.new-{stamp}"
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            _append_log(root, "正在复制新版本 _internal…")
            try:
                shutil.copytree(stage_internal, staging)
            except OSError as exc:
                raise UpdateError(f"复制新版本文件失败：{exc.strerror or exc}") from None
            _verify_copied_internal(stage_internal, staging)
            _rename_path(staging, root / "_internal")
            placed.append(root / "_internal")
            # 原子复制 exe：root 上要么没有 exe、要么是完整 exe（半截 exe 不在 placed 里，
            # 回滚时会因“目标已存在”跳过恢复，旧 exe 就永久留在备份里了）。
            _copy_file_atomic(stage_exe, root / "wisland.exe")
            placed.append(root / "wisland.exe")
            # 复制后的安装目录再复核一次（Qt 平台插件 / 运行库 / exe 都在）
            _verify_payload(root, "onedir")
        else:
            old_exe = root / "wisland.exe"
            stage_exe = stage / "wisland.exe"
            if not old_exe.is_file():
                raise UpdateError("当前安装目录缺少 wisland.exe，无法更新。")
            # onefile 的 exe 约 111 MB，同样要先确认磁盘空间（不足就不动旧文件）
            _ensure_copy_space(root, stage_exe)
            backup(old_exe)
            # 助手正从 stage 里的新 exe 运行，不能移动它；复制一份到安装目录（原子替换）。
            _copy_file_atomic(stage_exe, root / "wisland.exe")
            placed.append(root / "wisland.exe")
        _append_log(root, "程序文件替换完成。")
    except Exception as exc:  # noqa: BLE001 - 任何失败都要回滚并重新拉起旧版本
        if staging is not None:
            # 复制到一半的临时目录（rename 就位前失败）不是助手在用的目录，直接清掉
            shutil.rmtree(staging, ignore_errors=True)
        errors = _rollback_files(placed, backups, trash)
        if isinstance(exc, UpdateError):
            message = str(exc)
        else:
            message = f"文件替换失败：{getattr(exc, 'strerror', None) or exc}"
        if errors:
            message += ("；回滚未完成：" + "；".join(errors)
                        + f"；备份位置：{updates}")
            _append_log(root, "回滚未完成：" + "；".join(errors))
        elif backups:
            message += "（已回滚到旧版本）"
        else:
            message += "（未改动旧文件）"
        return _helper_failure(root, job_file, work, mode, version, old_version,
                               message, backups, True,
                               hint=_hint_rolled_back(old_version) if not errors else "")

    # README / LICENSE 等说明文件属于 best-effort：失败只记日志，绝不回滚
    for name in DOC_FILES:
        source = stage / name
        if not source.is_file():
            continue
        try:
            shutil.copy2(source, root / name)
            _append_log(root, f"已更新说明文件 {name}")
        except OSError as exc:
            _append_log(root, f"说明文件 {name} 更新失败（已忽略）：{exc.strerror or exc}")

    result = {
        "status": "ok",
        "mode": mode,
        "version": version,
        "old_version": old_version,
        "backup": str(updates),
        "backups": [str(path) for path, _original in backups],
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    # 先写结果再启动新 exe：新进程启动后立刻就能读到“已更新”提示
    _write_result(root, result)

    # 启动握手：替换完成但新版本是否“真的能起来”要等它自己确认（confirm_startup）。
    # 标记里带上原路径与备份，万一 helper 在确认前被杀掉 / 电脑重启，下次启动可以在
    # Qt 初始化之前把旧文件自愈回来（repair_pending_startup）。
    try:
        _write_json(startup_path(root), {
            "version": version,
            "old_version": old_version,
            "mode": mode,
            "time": time.time(),
            "root": str(root),
            "attempts": 0,
            "items": [{"original": original.name, "backup": str(backup)}
                      for backup, original in backups],
        })
    except (OSError, TypeError, ValueError) as exc:
        errors = _rollback_files(placed, backups, trash)
        message = f"无法写入启动标记，已取消更新：{exc}"
        if errors:
            message += ("；回滚未完成：" + "；".join(errors)
                        + f"；备份位置：{updates}")
            _append_log(root, "写启动标记失败且回滚未完成：" + "；".join(errors))
        return _helper_failure(root, job_file, work, mode, version, old_version,
                               message, backups, True,
                               hint=_hint_rolled_back(old_version) if not errors else "")

    try:
        proc = _launch_exe(root / "wisland.exe", root)
    except Exception as exc:  # noqa: BLE001 - 启动失败也要走回滚，不能让 helper 直接崩掉
        errors = _rollback_files(placed, backups, trash)
        message = f"程序文件已替换，但无法启动新版本：{getattr(exc, 'strerror', None) or exc}"
        if errors:
            message += ("；回滚未完成：" + "；".join(errors)
                        + f"；备份位置：{updates}")
            _append_log(root, "启动新版本失败且回滚未完成：" + "；".join(errors))
        else:
            message += "（已回滚到旧版本）"
        return _helper_failure(root, job_file, work, mode, version, old_version,
                               message, backups, True, startup_pending=True,
                               hint=_hint_rolled_back(old_version) if not errors else "")
    # 等新进程确认启动：pending 被删 = 成功；进程提前退出 / 超时 = 失败，自动回滚
    status = _wait_startup_confirmed(root, proc, mode=mode)
    if status == "running":
        # 超时后 kill 不掉（onefile 可能只杀到启动器父进程，子进程仍在运行）。
        # 此时不能回滚：会和还在运行的新版本抢文件。保留 pending，等下次启动（进程已退出）
        # 由 entry.py 在 Qt 之前自愈。
        message = ("新版本仍在运行，已保留旧版本备份；请结束 wisland.exe 后重新启动，"
                   "下次启动会自动恢复旧版本。")
        _append_log(root, message)
        _write_result(root, {
            "status": "error",
            "mode": mode,
            "version": version,
            "old_version": old_version,
            "message": message,
            "hint": HINT_STILL_RUNNING,
            "backup": str(updates),
            "backups": [str(path) for path, _original in backups],
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        })
        _unlink(job_file)
        _cleanup_helper_work(work)
        return 1
    if status != "ok":
        errors = _rollback_files(placed, backups, trash)
        if status == "exited":
            message = (f"新版本启动失败（可能是 Qt 平台插件缺失或被杀毒软件拦截），"
                       f"已自动回滚到 v{old_version}")
        else:
            message = (f"新版本在 {_startup_probe_timeout(mode):.0f} 秒内没有确认启动，"
                       f"已结束新进程并自动回滚到 v{old_version}")
        if errors:
            message += ("；回滚未完成：" + "；".join(errors)
                        + f"；备份位置：{updates}")
            _append_log(root, "新版本启动失败且回滚未完成：" + "；".join(errors))
        return _helper_failure(root, job_file, work, mode, version, old_version,
                               message, backups, True, startup_pending=True,
                               hint=_hint_rolled_back(old_version) if not errors else "")

    _append_log(root, f"已启动新版本 v{version}。")
    _unlink(startup_path(root))     # 正常情况下新进程已经删了标记，这里兜底
    _cleanup_helper_work(work)     # 助手自己还在用 stage，不能删整个 stage
    _unlink(job_file)
    return 0


def run_helper(job_path: str | os.PathLike) -> int:
    """``--apply-update`` 模式入口：即使出现意外错误也要写日志、拉起旧版本并返回 1。"""
    try:
        return _run_helper_body(job_path)
    except Exception as exc:  # noqa: BLE001 - helper 没有控制台，错误只能进 helper.log
        root: Path | None = None
        try:
            job_file = Path(job_path)
            root = _root_from_job_path(job_file)
            if root is None:
                job = _load_job(job_file)
                root = _maybe_root(job) if job else None
            _append_log(root, f"helper 意外错误 {type(exc).__name__}: {exc}")
        except Exception:  # noqa: BLE001
            pass
        _try_launch_old(root)
        return 1


# ==================================================================== 清理
def _backup_version(name: str) -> str | None:
    """从 ``_internal.old-1.6.0-20260101-010101`` 里取出版本号。"""
    match = BACKUP_RE.search(name)
    return match.group(1) if match else None


def _backup_stamp(name: str) -> str | None:
    """从 ``_internal.old-1.6.0-20260101-010101`` 里取出时间戳（用于分组）。"""
    match = BACKUP_RE.search(name)
    return match.group(2) if match else None


def _job_protected_paths(root: Path) -> set[str]:
    """读取尚未完成的 helper 任务，返回 stage / work 的 normcase 绝对路径。

    helper 可能在等待旧进程退出；这段时间不能把它的 stage 当垃圾清掉。
    """
    job = _load_job(job_path(root))
    if not job:
        return set()
    protected: set[str] = set()
    for key in ("stage", "work"):
        raw = str(job.get(key) or "").strip()
        if not raw:
            continue
        try:
            path = Path(raw).resolve()
        except (OSError, RuntimeError):
            continue
        protected.add(os.path.normcase(str(path)))
    return protected


def _is_protected_path(path: Path, protected: set[str]) -> bool:
    """判断 path 是否与受保护目录相同、在其内部或包含它。"""
    try:
        key = os.path.normcase(str(path.resolve()))
    except (OSError, RuntimeError):
        return True                 # 无法判断时保守保留
    for item in protected:
        if key == item:
            return True
        if key.startswith(item + os.sep) or item.startswith(key + os.sep):
            return True
    return False


def _remove_stale_job(root: Path, remove) -> None:
    """清理 helper 早已不在、却遗留的 ``packaged-job.json`` 及其 work / stage 目录。

    只删除 ``data/updates`` 下、``packaged-`` 前缀的目录，不会碰其他路径；有 pending
    标记时说明启动握手还没结束，job 仍可能被 helper 使用，因此跳过。
    """
    job_file = job_path(root)
    if not job_file.is_file():
        return
    if startup_path(root).is_file():
        return
    try:
        expired = (time.time() - job_file.stat().st_mtime) > STALE_STAGE_SECONDS
    except OSError:
        return
    if not expired:
        return
    job = _load_job(job_file) or {}
    allowed = updates_dir(root).resolve()
    targets: list[Path] = []
    for key in ("work", "stage"):
        raw = str(job.get(key) or "").strip()
        if not raw:
            continue
        try:
            path = Path(raw).resolve()
            rel = path.relative_to(allowed)
        except (OSError, RuntimeError, ValueError):
            continue
        if not rel.parts or not rel.parts[0].startswith(STAGE_PREFIX):
            continue
        targets.append(path)
    for path in sorted(targets, key=lambda item: len(item.parts)):
        remove(path)
    _unlink(job_file)
    _append_log(root, "已清理过期的更新任务与残留 stage。")


def cleanup_stale(root: Path | None = None,
                  current_version: str | None = None) -> list[str]:
    """清理过期备份与 stage；返回删除的路径（失败全部忽略）。

    备份策略：
    - 与当前运行版本相同的备份永远保留（回滚用）；
    - 其他版本的备份按时间戳分组，**只保留最新一组**（一次更新留下的
      ``_internal`` / ``wisland.exe`` 属于同一组），更早的组删除；
    - ``packaged-result.json`` 引用中的备份本次保留，避免界面正在提示
      “旧版备份：…” 时路径已经被删；
    - ``startup-pending.json`` 引用中的备份是回滚必需，握手期间同样保留。

    stage 策略：``data/updates/packaged-*`` 只有 mtime 超过
    ``STALE_STAGE_SECONDS`` 才删；``packaged-job.json`` 里的 stage / work
    目录受保护，避免 helper 等待旧进程退出时被误删；job 本身过期（且没有 pending）
    时连同它的 work / stage 一起清理。

    残留策略：``_internal.new-*`` / ``*.tmp`` / root 下的 ``wisland.exe.new-*`` 属于
    换装或自愈中途崩溃留下的半成品，mtime 超过 ``STALE_STAGE_SECONDS`` 后删除。
    """
    root = Path(root).resolve() if root is not None else app_root()
    version = current_version or APP_VERSION
    try:
        current = _canonical_version(version)
    except UpdateError:
        return []

    removed: list[str] = []
    result_protected: set[str] = set()
    try:
        result = read_result(root)
        if result and result.get("status") == "ok":
            items = result.get("backups") or []
            if isinstance(items, (list, tuple)):
                for item in items:
                    result_protected.add(
                        os.path.normcase(str(Path(str(item)).resolve())))
    except (OSError, ValueError, RuntimeError):
        result_protected = set()

    # 启动握手期间 pending 里引用的备份是回滚必需的，不能当成过期备份清掉
    pending = _read_pending(root)
    if pending:
        for item in pending.get("items") or []:
            if not isinstance(item, dict):
                continue
            try:
                path = Path(str(item.get("backup") or "")).resolve()
            except (OSError, RuntimeError):
                continue
            result_protected.add(os.path.normcase(str(path)))

    def remove(path: Path) -> None:
        try:
            if os.path.normcase(str(path.resolve())) in result_protected:
                return
            _remove_path(path)
            removed.append(str(path))
        except (OSError, RuntimeError):
            pass

    updates = updates_dir(root)

    # 1) 备份：同版本永远保留；其他版本按时间戳分组，只留最新一组
    groups: dict[str, list[Path]] = {}
    for folder in (updates, root):
        try:
            entries = list(folder.iterdir())
        except OSError:
            continue
        for path in entries:
            found = _backup_version(path.name)
            if not found:
                continue
            try:
                if _canonical_version(found) == current:
                    continue                # 同版本备份保留，供回滚
            except UpdateError:
                continue
            stamp = _backup_stamp(path.name)
            if stamp:
                groups.setdefault(stamp, []).append(path)

    if groups:
        latest = max(groups)               # 时间戳格式固定，可直接按字符串比较
        for stamp, paths in groups.items():
            if stamp == latest:
                continue
            for path in paths:
                remove(path)

    # 2) 过期的 helper 任务：job 早就没用了（没有 pending），连同它的 work / stage 一起清
    _remove_stale_job(root, remove)

    # 3) 下载 / 解压目录：只按 mtime 判断，helper 正在使用的目录受保护
    try:
        stages = [path for path in updates.iterdir()
                  if path.is_dir() and path.name.startswith(STAGE_PREFIX)]
    except OSError:
        stages = []
    job_protected = _job_protected_paths(root)
    now = time.time()
    for path in stages:
        if _is_protected_path(path, job_protected):
            continue
        try:
            expired = (now - path.stat().st_mtime) > STALE_STAGE_SECONDS
        except OSError:
            expired = False
        if expired:
            remove(path)

    # 3) 下载中断留下的 .part
    try:
        parts = list(updates.glob("*.part"))
    except OSError:
        parts = []
    for path in parts:
        try:
            if (now - path.stat().st_mtime) > STALE_STAGE_SECONDS:
                remove(path)
        except OSError:
            pass

    # 4) 换装 / 自愈中途崩溃留下的半成品：复制一半的 _internal.new-*、写一半的 *.tmp、
    #    root 下原子复制 exe 的临时文件
    leftovers: list[Path] = []
    try:
        leftovers += list(updates.glob("_internal.new-*"))
        leftovers += list(updates.glob("*.tmp"))
        leftovers += list(root.glob("wisland.exe.new-*"))
    except OSError:
        pass
    for path in leftovers:
        try:
            if (now - path.stat().st_mtime) > STALE_STAGE_SECONDS:
                remove(path)
        except OSError:
            pass

    return removed
