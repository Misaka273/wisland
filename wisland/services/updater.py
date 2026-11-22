# -*- coding: utf-8 -*-
"""源码自动更新服务：检查新版本、下载 CNB 压缩包并安全替换程序文件。

设计目标：
- 纯逻辑、不导入 PySide6，方便在后台线程和单元测试里直接调用；
- 只替换白名单里的程序文件，``config.json`` / ``data`` / ``models`` / ``.venv`` 等用户数据永远不碰；
- 替换前备份、失败时回滚，下载和解压都可以用 ``threading.Event`` 取消；
- 打包版（PyInstaller）不能替换正在运行的 exe，由界面引导用户打开开源仓库。

线上地址使用 CNB 的公开 raw / archive 接口，不依赖 CNB API（匿名请求会 401）。
"""
from __future__ import annotations

import os
import re
import shutil
import stat
import sys
import tempfile
import threading
import time
import urllib.parse
import zipfile
from pathlib import Path

import httpx

from .. import __version__ as APP_VERSION

# CNB 公开接口（已实测：不需要登录，也不用 CNB Releases）
VERSION_URL = "https://cnb.cool/shiroki.live/wisland-zus/-/git/raw/main/VERSION"
INIT_URL = "https://cnb.cool/shiroki.live/wisland-zus/-/git/raw/main/wisland/__init__.py"
ARCHIVE_URL = "https://cnb.cool/shiroki.live/wisland-zus/-/git/archive/main.zip"
REPO_URL = "https://cnb.cool/shiroki.live/wisland-zus"
# 发布线页面（匿名没有可调用的 JSON API，只能解析 SSR 页面）
RELEASES_URL = REPO_URL + "/-/releases"
TAGS_URL = REPO_URL + "/-/tags"

USER_AGENT = f"wisland/{APP_VERSION} updater"

# 只更新这些路径（存在才处理）；顺序固定，目录先于文件
UPDATE_DIRS = ("wisland", "scripts", "docs")
UPDATE_FILES = (
    "VERSION",
    "run.pyw",
    "setup.bat",
    "wisland.vbs",
    "requirements.txt",
    "README.md",
    "LICENSE",
    "config.example.json",
    ".gitattributes",
    ".gitignore",
)
REQUIRED_STAGE_FILES = (
    "wisland/__init__.py",
    "wisland/app.py",
    "run.pyw",
)

# 绝对不能碰的用户数据 / 构建目录 / 版本库
PROTECTED_PATHS = (
    "config.json",
    "data",
    "models",
    ".venv",
    "packaging",
    "dist",
    "build",
    "scratch",
    ".git",
)

_VERSION_RE = re.compile(r"^[vV]?\s*(\d+(?:\.\d+)*)")
_VERSION_LINE_RE = re.compile(r"^[vV]?(\d+(?:\.\d+)*)$")
_INIT_VERSION_RE = re.compile(r"""__version__\s*=\s*['"]([^'"]+)['"]""")
# 发布 / 标签页里的两种写法：锚点 href="…/releases/tag/V1.6.8" 与内联数据 "refs/tags/V1.6.8"。
# 要求至少一个点，`promo-v3-voice` 这类非版本标签天然不会命中。
_RELEASE_TAG_RE = re.compile(r"(?:releases/tag/|refs/tags/)[vV]?(\d+(?:\.\d+)+)")
_NETWORK_ERROR = "网络连接失败，请检查网络或代理设置。"
_VERSION_ERROR = "无法读取新版本号，请检查网络或代理。"

# 同一时间只允许一个更新流程；界面重建后旧后台任务不会和新任务互相覆盖文件。
_UPDATE_LOCK = threading.Lock()


class UpdateError(Exception):
    """更新失败（可以直接展示给用户的中文说明）。

    可选属性 ``backup`` 指向本次更新已经创建的备份目录，方便用户在极端情况下手动恢复。
    """

    def __init__(self, message: str, backup: str | None = None):
        super().__init__(message)
        self.backup = backup


class UpdateCancelled(Exception):
    """用户主动取消更新。"""


class _NetworkProblem(Exception):
    """内部标记：直连网络失败，可以尝试系统代理重试。"""


# ==================================================================== 版本
def _clean_version(text: str) -> str | None:
    """提取形如 1.6.0 / v1.7.0 / 1.6.0-beta 的版本号；失败返回 None。"""
    s = str(text or "").strip()
    if not s:
        return None
    m = _VERSION_RE.match(s)
    return m.group(1) if m else None


def _parse_version_line(text: str) -> str | None:
    """宽松解析版本文件：取首个非空行，返回其中的数字核心。

    允许 ``v1.6.11`` / ``1.6.11-beta`` / ``1.6.11+build.7`` / ``1.6.11 # 2026-11-22``
    这类写法；数字核心至少要带一个小数点（``1.6`` / ``1.6.11``），这样
    ``404 Not Found`` 这类纯文本错误页、HTML 错误页都只会被判为“读不到”。
    """
    for line in str(text or "").splitlines():
        s = line.strip().lstrip("\ufeff").strip()
        if not s:
            continue
        m = _VERSION_RE.match(s)
        if not m or "." not in m.group(1):
            return None
        return m.group(1)
    return None


def version_tuple(text: str) -> tuple[int, ...]:
    """把版本字符串转成可比较的元组。

    支持 ``v1.6.0`` / ``1.6`` / ``1.6.0-beta``；这里刻意不补零，
    因此 ``1.6 < 1.6.0``（与项目里约定的版本比较结果一致）。
    """
    s = str(text or "").strip()
    m = _VERSION_RE.match(s)
    if not m:
        raise UpdateError(f"无法识别的版本号：{s[:40] or '（空）'}")
    try:
        return tuple(int(p) for p in m.group(1).split("."))
    except ValueError as exc:      # 理论上不会发生，保留兜底
        raise UpdateError(f"无法识别的版本号：{s[:40]}") from exc


def is_newer(a: str, b: str) -> bool:
    """a 是否比 b 新。"""
    return version_tuple(a) > version_tuple(b)


def _canonical_tuple(text: str) -> tuple[int, ...]:
    """裁掉末尾 0 后的版本元组：``1.6.10`` 与 ``1.6.10.0`` 判为同一版本。"""
    parts = list(version_tuple(text))
    while parts and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def version_relation(a: str, b: str) -> str:
    """按统一口径比较两个版本号，返回 ``"newer"`` / ``"same"`` / ``"older"``。

    比较前裁掉末尾 0，因此 ``1.6.10`` 与 ``1.6.10.0`` 视为同一版本；
    ``version_tuple()`` 的既有语义（``1.6 < 1.6.0``）保持不变，其它调用不受影响。
    """
    ta, tb = _canonical_tuple(a), _canonical_tuple(b)
    if ta > tb:
        return "newer"
    if ta < tb:
        return "older"
    return "same"


def same_version(a: str, b: str) -> bool:
    """两个版本号是否等价（裁末尾 0 后相等）。"""
    return version_relation(a, b) == "same"


def _version_from_root(root: Path) -> str | None:
    """从仓库根目录读取版本号：优先 VERSION，其次 wisland/__init__.py。"""
    root = Path(root)
    version_file = root / "VERSION"
    if version_file.is_file():
        try:
            text = version_file.read_text(encoding="utf-8-sig")
        except OSError:
            text = ""
        version = _parse_version_line(text)
        if version:
            return version
    init_file = root / "wisland" / "__init__.py"
    if init_file.is_file():
        try:
            m = _INIT_VERSION_RE.search(init_file.read_text(encoding="utf-8-sig", errors="replace"))
        except OSError:
            m = None
        if m:
            return _clean_version(m.group(1))
    return None


def _app_root() -> Path:
    """源码运行时的仓库根目录（与服务文件位置对应）。"""
    return Path(__file__).resolve().parents[2]


def current_version() -> str:
    """打包版读取编译常量；源码版读取仓库 VERSION，缺失时退回包内常量。"""
    if getattr(sys, "frozen", False):
        return _clean_version(APP_VERSION) or APP_VERSION
    return _version_from_root(_app_root()) or _clean_version(APP_VERSION) or APP_VERSION


def can_self_update() -> bool:
    """打包后的 exe 不能替换自己，只能下载新版本手动替换。"""
    return not bool(getattr(sys, "frozen", False))


# ==================================================================== 网络
# CNB 走 CDN 分发，版本元数据一旦命中旧缓存就会把新版号读成旧版号（“假最新”），
# 因此版本检查请求一律加时间戳参数并显式禁用缓存。
_META_HEADERS = {"Cache-Control": "no-cache", "Pragma": "no-cache"}


def _client(proxy: str | None = None, timeout: float = 12.0,
            headers: dict | None = None) -> httpx.Client:
    """创建更新器专用的 httpx 客户端；``headers`` 覆盖默认请求头的同名项。"""
    merged = {"User-Agent": USER_AGENT}
    if headers:
        merged.update(headers)
    kwargs: dict = {
        "follow_redirects": True,
        "trust_env": True,
        "timeout": timeout,
        "headers": merged,
    }
    if proxy:
        kwargs["proxy"] = proxy            # httpx 0.28 使用 proxy=，不是 proxies=
    return httpx.Client(**kwargs)


def _bust(url: str) -> str:
    """给 URL 的 query 补一个毫秒时间戳，绕开 CDN / 系统代理的旧缓存。"""
    parts = urllib.parse.urlsplit(url)
    stamp = f"t={int(time.time() * 1000)}"
    query = f"{parts.query}&{stamp}" if parts.query else stamp
    return urllib.parse.urlunsplit(parts._replace(query=query))


def _system_proxy() -> str | None:
    """复用现有工具读取 Windows 系统代理；导入放在函数里避免模块级耦合。"""
    try:
        from ..live.http_util import system_proxy

        return system_proxy(refresh=True)
    except Exception:  # noqa: BLE001 - 代理探测失败不应影响直连结果
        return None


def _lower_headers(headers) -> dict[str, str]:
    """把响应头转成小写键的普通字典；取不到时返回空字典。"""
    try:
        items = list(headers.items())
    except (AttributeError, TypeError, ValueError):
        return {}
    try:
        return {str(k).lower(): str(v) for k, v in items}
    except (TypeError, ValueError):
        return {}


def _get_bytes(url: str, timeout: float,
               headers: dict | None = None) -> tuple[int, dict[str, str], bytes]:
    """GET 一个文本接口；直连网络失败时用系统代理重试一次。

    返回 ``(状态码, 小写化的响应头, 正文)``，调用方需要靠响应头读取 ``x-repo-commit``。
    """
    try:
        with _client(timeout=timeout, headers=headers) as client:
            resp = client.get(url)
            return resp.status_code, _lower_headers(resp.headers), resp.content
    except (httpx.HTTPError, OSError):
        proxy = _system_proxy()
        if proxy:
            try:
                with _client(proxy=proxy, timeout=timeout, headers=headers) as client:
                    resp = client.get(url)
                    return resp.status_code, _lower_headers(resp.headers), resp.content
            except (httpx.HTTPError, OSError):
                pass
        raise UpdateError(_NETWORK_ERROR) from None


def _read_remote_version(url: str, source: str, timeout: float) -> tuple[str | None, str]:
    """读取一个线上版本来源，返回 ``(版本号, commit)``；读不到时版本号为空字符串。"""
    status, headers, body = _get_bytes(_bust(url), timeout, headers=_META_HEADERS)
    if status in (404, 410):
        return None, ""
    if status != 200:
        raise UpdateError(f"读取新版本号失败（HTTP {status}），请稍后重试。")

    text = body.decode("utf-8-sig", errors="replace")
    if source == "VERSION":
        version = _parse_version_line(text)
    else:
        m = _INIT_VERSION_RE.search(text)
        version = _clean_version(m.group(1)) if m else None
    if not version:
        return None, ""
    return version, headers.get("x-repo-commit", "") or ""


def fetch_latest_info(version_url: str = VERSION_URL, init_url: str = INIT_URL,
                      timeout: float = 12.0, release_line: bool = True) -> dict:
    """读取线上最新版本信息：``{"version", "commit", "source", "release"}``。

    ``VERSION`` 与 ``wisland/__init__.py`` 都会读一次（各自带时间戳参数与禁缓存请求头），
    两个都读成功时取较高者：只改一处时不会被旧的那个掩盖成“已是最新”。
    ``release_line=False`` 时不请求发布页、``release`` 返回空字符串（源码更新流程用）。
    """
    found: list[tuple[str, str, str]] = []      # (版本, commit, 来源)
    problem: UpdateError | None = None          # 两个来源都没读到时用它报错
    for url, source in ((version_url, "VERSION"), (init_url, "init")):
        try:
            version, commit = _read_remote_version(url, source, timeout)
        except UpdateError as exc:
            if str(exc) == _NETWORK_ERROR and not found:
                # 网络本身不通时再试另一个地址只会让用户多等一倍超时时间。
                raise UpdateError(_VERSION_ERROR) from None
            # 另一个来源已经读到版本时忽略这次失败，两个都没读到时再报错。
            problem = problem or exc
            continue
        if version:
            found.append((version, commit, source))

    if not found:
        if problem is not None:
            raise problem
        # 不把一堆英文异常直接丢给用户；统一提示。
        raise UpdateError(_VERSION_ERROR)

    best = found[0]
    for item in found[1:]:
        if _canonical_tuple(item[0]) > _canonical_tuple(best[0]):
            best = item
    version, commit, source = best

    try:
        current = current_version()
    except Exception:      # noqa: BLE001 - 日志失败不能影响检查结果
        current = ""
    note = f" ({commit[:7]})" if commit else ""
    print(f"[updater] 检查更新：CNB main v{version}{note} / 当前 v{current}")

    # 发布线只是附加信息：读不到（含页面结构变化）就降级，不影响版本号与报错路径。
    # release_line=False 时完全不请求发布页（源码更新流程用不到发布号，不陪跑）。
    release = ""
    if release_line:
        try:
            release = fetch_latest_release(timeout=min(timeout, 8.0)) or ""
        except Exception:      # noqa: BLE001 - 发布线异常绝不能影响版本检查
            release = ""
    return {"version": version, "commit": commit, "source": source, "release": release}


def fetch_latest_version(version_url: str = VERSION_URL, init_url: str = INIT_URL,
                         timeout: float = 12.0) -> str:
    """读取线上最新版本号（保留原接口，内部走 :func:`fetch_latest_info`）。

    更新流程只用版本号，``release_line=False`` 不请求发布页。
    """
    return fetch_latest_info(version_url=version_url, init_url=init_url,
                             timeout=timeout, release_line=False)["version"]


# ==================================================================== 发布线
def _release_versions(url: str, timeout: float) -> tuple[bool, list[str]]:
    """下载一个发布 / 标签页面，返回 ``(是否成功加载, 命中的版本号列表)``。

    网络失败、非 200、超时都算“加载失败”，由调用方直接降级。
    """
    try:
        status, _headers, body = _get_bytes(_bust(url), timeout, headers=_META_HEADERS)
        if status != 200:
            return False, []
        text = body.decode("utf-8-sig", errors="replace")
        return True, _RELEASE_TAG_RE.findall(text)
    except Exception:      # noqa: BLE001 - 发布线只是附加信息，任何异常都降级
        return False, []


def fetch_latest_release(timeout: float = 10.0) -> str | None:
    """读取 CNB 最新发布号；读不到返回 None，绝不抛异常。

    匿名没有可调用的 JSON API，只能解析 SSR 页面：先看 releases 页；
    只有 releases 页**成功加载但没有命中版本号**时才退到 tags 页，
    页面本身请求失败就直接降级，避免叠加两轮超时。
    """
    loaded, versions = _release_versions(RELEASES_URL, timeout)
    if not loaded:
        print("[updater] 检查更新：发布线读取失败，已降级")
        return None
    if not versions:
        _loaded, versions = _release_versions(TAGS_URL, timeout)
    if not versions:
        print("[updater] 检查更新：发布线读取失败，已降级")
        return None

    best = versions[0]
    for item in versions[1:]:
        if _canonical_tuple(item) > _canonical_tuple(best):
            best = item
    print(f"[updater] 检查更新：CNB 最新发布 V{best}")
    return best


# ==================================================================== 下载
def _unlink(path: Path) -> None:
    try:
        path.unlink()
    except OSError:
        pass


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise UpdateCancelled("更新已取消。")


def _call(callback, *args) -> None:
    """回调异常不能打断更新流程（窗口可能已经销毁）。"""
    if callback is None:
        return
    try:
        callback(*args)
    except Exception:  # noqa: BLE001
        pass


def _download_once(url: str, part: Path, cancel: threading.Event | None, progress) -> None:
    """单次流式下载到 .part；网络错误用 _NetworkProblem 标记以便代理重试。"""
    try:
        with _client(timeout=60.0) as client:
            with client.stream("GET", url) as resp:
                if resp.status_code != 200:
                    raise UpdateError(f"下载更新包失败（HTTP {resp.status_code}），请稍后重试。")
                try:
                    total = int(resp.headers.get("Content-Length") or 0)
                except ValueError:
                    total = 0
                done = 0
                try:
                    with open(part, "wb") as fh:
                        for chunk in resp.iter_bytes(64 * 1024):
                            _check_cancel(cancel)
                            if not chunk:
                                continue
                            fh.write(chunk)
                            done += len(chunk)
                            _call(progress, done, total)
                        fh.flush()
                except httpx.HTTPError as exc:
                    raise _NetworkProblem(str(exc)) from exc
                if total and done < total:
                    raise _NetworkProblem("下载连接提前中断")
                if done <= 0:
                    raise UpdateError("下载到的更新包是空的，请稍后重试。")
    except UpdateError:
        raise
    except UpdateCancelled:
        raise
    except httpx.HTTPError as exc:
        raise _NetworkProblem(str(exc)) from exc


def _validate_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad:
                raise UpdateError(f"更新包校验失败（{bad} 已损坏），请重新下载。")
    except UpdateError:
        raise
    except (zipfile.BadZipFile, OSError, RuntimeError, NotImplementedError):
        raise UpdateError("下载的更新包不是有效的 zip 文件，请稍后重试。") from None


def download_archive(url: str, dest: Path, cancel: threading.Event | None,
                     progress=None) -> Path:
    """流式下载更新包；先写 ``dest.part``，校验通过后再原子替换到 dest。"""
    dest = Path(dest)
    part = dest.with_suffix(".part")
    _check_cancel(cancel)
    dest.parent.mkdir(parents=True, exist_ok=True)
    _unlink(part)

    used_proxy = False
    while True:
        try:
            _download_once(url, part, cancel, progress)
            _validate_zip(part)
            _check_cancel(cancel)
            os.replace(part, dest)
            return dest
        except UpdateCancelled:
            _unlink(part)
            raise
        except _NetworkProblem:
            _unlink(part)
            if not used_proxy:
                proxy = _system_proxy()
                if proxy:
                    used_proxy = True
                    continue
            raise UpdateError(f"下载更新包失败，{_NETWORK_ERROR}") from None
        except UpdateError:
            _unlink(part)
            raise
        except OSError:
            _unlink(part)
            raise UpdateError("无法写入更新包文件，请检查磁盘空间或目录权限后重试。") from None
        except Exception as exc:  # noqa: BLE001 - 不让底层异常直接冒到界面
            _unlink(part)
            print(f"[updater] 下载失败 {type(exc).__name__}: {exc}", file=sys.stderr)
            raise UpdateError("下载更新包失败，请稍后重试。") from None


# ==================================================================== 解压
def _looks_like_repo(path: Path) -> bool:
    return (path / "VERSION").is_file() or (path / "wisland").is_dir()


def extract_archive(zip_path: Path, dest: Path,
                    cancel: threading.Event | None = None) -> Path:
    """安全解压更新包，返回实际的仓库根目录（兼容有无顶层文件夹两种打包方式）。

    安全措施：拒绝绝对路径、盘符、``..``、符号链接条目；每个文件解析后的目标必须仍在 dest 内。
    """
    zip_path, dest = Path(zip_path), Path(dest)
    _check_cancel(cancel)
    dest.mkdir(parents=True, exist_ok=True)
    base = dest.resolve()

    try:
        archive = zipfile.ZipFile(zip_path)
    except (zipfile.BadZipFile, OSError):
        raise UpdateError("更新包无法打开，可能已经损坏，请重新下载。") from None

    with archive:
        for info in archive.infolist():
            _check_cancel(cancel)
            raw_name = info.filename
            if not raw_name or "\x00" in raw_name:
                raise UpdateError("更新包包含非法文件名，已拒绝解压。")

            name = raw_name.replace("\\", "/")
            if name.startswith("/") or name.startswith("//") or re.match(r"^[A-Za-z]:", name):
                raise UpdateError("更新包包含绝对路径，已拒绝解压。")

            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not parts:
                continue
            if any(p == ".." for p in parts):
                raise UpdateError("更新包包含 .. 路径，已拒绝解压以防止覆盖更新目录之外的文件。")
            if any(":" in p for p in parts):
                raise UpdateError("更新包包含非法文件名（冒号），已拒绝解压。")

            # zip 的 unix 权限位里 0o120000 表示符号链接；Windows 常见解压漏洞之一
            mode = (info.external_attr >> 16) & 0xFFFF
            if stat.S_ISLNK(mode):
                raise UpdateError("更新包包含符号链接条目，已拒绝解压。")

            target = base.joinpath(*parts).resolve()
            if target != base and base not in target.parents:
                raise UpdateError("更新包中的文件会写到更新目录之外，已拒绝解压。")

            if info.is_dir() or raw_name.endswith("/"):
                target.mkdir(parents=True, exist_ok=True)
                continue

            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with archive.open(info) as src, open(target, "wb") as out:
                    while True:
                        _check_cancel(cancel)
                        chunk = src.read(64 * 1024)
                        if not chunk:
                            break
                        out.write(chunk)
            except (OSError, RuntimeError, zipfile.BadZipFile, NotImplementedError) as exc:
                raise UpdateError(f"解压更新包失败：{exc}") from None

    if _looks_like_repo(dest):
        return dest
    children = [p for p in dest.iterdir() if p.is_dir()]
    if len(children) == 1 and _looks_like_repo(children[0]):
        return children[0]
    # 不是标准结构也先返回 dest，由 apply_update 给出更具体的“更新包结构不完整”提示
    return dest


# ==================================================================== 应用
def _safe_version_name(version: str) -> str:
    text = re.sub(r"[^0-9A-Za-z._-]+", "_", version or "unknown")
    return text.strip("._-") or "unknown"


def _unique_dir(parent: Path, name: str) -> Path:
    path = parent / name
    n = 2
    while path.exists():
        path = parent / f"{name}-{n}"
        n += 1
    return path


def _emit_status(status, text: str, percent: int | None = None) -> None:
    _call(status, text, percent)


def _remove_path(path: Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        elif path.exists() or path.is_symlink():
            path.unlink()
    except FileNotFoundError:
        pass


def _rename_path(src: Path, dst: Path) -> None:
    """目录换装专用：只做同卷 rename，绝不退回 ``shutil.move`` 的“复制 + 删源”。

    目录里只要有一个文件被其他进程打开（编辑器、杀毒软件、正在运行的 Python），
    Windows 的目录 rename 就会失败；此时 ``shutil.move`` 会先 copytree 再 rmtree 源目录，
    复制可能成功、删源却失败，最终把旧目录删掉一半——打包版更新曾因此把 ``_internal``
    删坏、导致 Qt 平台插件消失。所以这里只允许 ``os.replace``：失败直接抛 ``OSError``
    交给调用方取消 / 回滚，磁盘上的旧文件保持原样，绝不复制后删源。
    """
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists() or dst.is_symlink():
        raise OSError(f"目标已经存在：{dst}")
    os.replace(src, dst)


def _atomic_copy_replace(src: Path, dest: Path) -> None:
    """先复制到同目录临时文件，再 os.replace；避免替换到一半留下坏文件。"""
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dest.name}.", suffix=".new",
                                    dir=str(dest.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except Exception:
        _unlink(tmp)
        raise


def _strip_pycache(root: Path, cancel: threading.Event | None) -> None:
    """剔除更新包里的 __pycache__ / .pyc，避免带进旧字节码。"""
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        _check_cancel(cancel)
        for name in list(dirnames):
            if name == "__pycache__":
                shutil.rmtree(Path(dirpath) / name, ignore_errors=True)
                dirnames.remove(name)
        for name in filenames:
            if name.endswith((".pyc", ".pyo")):
                _unlink(Path(dirpath) / name)


def _protected(rel: Path) -> bool:
    first = rel.parts[0].lower() if rel.parts else ""
    if not first:
        return True
    if first == "config.json" or first in {p.lower() for p in PROTECTED_PATHS}:
        return True
    return first.startswith(".venv")       # 覆盖 .venv312 之类


def _rollback(ops: list[tuple[str, Path, Path | None]]) -> list[str]:
    """按相反顺序回滚；返回无法回滚的条目说明（含备份位置，方便手动恢复）。"""
    errors: list[str] = []
    for kind, target, backup in reversed(ops):
        try:
            if kind == "dir":
                _remove_path(target)
                if backup is not None:
                    if not backup.exists():
                        raise OSError("备份目录不存在")
                    _rename_path(backup, target)
            else:
                if backup is not None:
                    if not backup.exists():
                        raise OSError("备份文件不存在")
                    _atomic_copy_replace(backup, target)
                else:
                    _remove_path(target)
        except Exception as exc:  # noqa: BLE001 - 单条失败不能中断整个回滚
            detail = f"（备份：{backup}）" if backup is not None else ""
            print(f"[updater] 回滚 {target.name} 失败 {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            errors.append(f"{target.name}{detail}")
    return errors


def _prune_backups(updates_dir: Path, keep: int = 2,
                   protect: Path | None = None) -> None:
    """只保留最近几次备份，并始终保护本次刚创建的备份。

    备份目录名形如 ``backup-YYYYMMDD-HHMMSS-v1.6.0``，按名字倒序就是时间倒序；
    不依赖 mtime（复制 / 解压工具可能把目录 mtime 改旧）。
    """
    try:
        backups = sorted(
            (p for p in updates_dir.iterdir()
             if p.is_dir() and p.name.startswith("backup-")),
            key=lambda p: p.name, reverse=True)
    except OSError:
        return

    protected = protect.resolve() if protect is not None else None
    keep_set: list[Path] = []
    if protected is not None:
        for path in backups:
            try:
                if path.resolve() == protected:
                    keep_set.append(path)
                    break
            except OSError:
                continue
    for path in backups:
        if len(keep_set) >= max(1, keep):
            break
        if path not in keep_set:
            keep_set.append(path)

    for old in backups:
        if old not in keep_set:
            shutil.rmtree(old, ignore_errors=True)


def _error_text(exc: Exception) -> str:
    if isinstance(exc, UpdateError):
        return str(exc)
    if isinstance(exc, OSError):
        detail = exc.strerror or str(exc) or "未知错误"
        return f"文件操作失败：{detail}"
    # 类型名只进日志，不能出现在用户界面。
    print(f"[updater] 意外错误 {type(exc).__name__}: {exc}", file=sys.stderr)
    return "更新过程中出现意外错误，请稍后重试。"


def apply_update(root: Path, stage: Path, expected_version: str | None = None,
                 cancel: threading.Event | None = None, status=None) -> dict:
    """把已解压的 stage 应用到 root，失败自动回滚。

    返回 ``{"version", "old_version", "backup", "changed"}``。
    """
    root, stage = Path(root).resolve(), Path(stage).resolve()
    _check_cancel(cancel)
    _emit_status(status, "正在校验更新包…", 82)

    if not root.is_dir():
        raise UpdateError("程序目录不存在，无法更新。")
    if not stage.is_dir():
        raise UpdateError("更新包还没有解压完成。")

    missing = [name for name in REQUIRED_STAGE_FILES if not (stage / name).is_file()]
    if missing:
        raise UpdateError("更新包结构不完整（缺少 " + "、".join(missing[:3]) + "），已取消更新。")

    stage_version = _version_from_root(stage)
    if not stage_version:
        raise UpdateError("更新包没有有效的版本号（VERSION 或 wisland/__init__.py）。")

    # 允许压缩包不带 VERSION（旧版本仓库常见）；用 __init__.py 里的版本补一份，
    # 这样根目录 VERSION 也会跟随更新，重启后 current_version() 不会还是旧版本。
    stage_version_file = stage / "VERSION"
    if not stage_version_file.is_file():
        try:
            stage_version_file.write_text(stage_version + "\n", encoding="utf-8")
        except OSError as exc:
            raise UpdateError(f"无法写入更新包版本文件：{exc.strerror or exc}") from None

    if expected_version:
        if version_relation(stage_version, expected_version) == "older":
            raise UpdateError(f"更新包版本 {stage_version} 低于线上最新版本 "
                              f"{expected_version}，请重新下载。")

    old_version = _version_from_root(root) or current_version()

    # 更新包里的字节码一律不要（目录整体替换后旧代码也不会残留）
    _check_cancel(cancel)
    _strip_pycache(stage / "wisland", cancel)

    targets: list[tuple[Path, Path, bool]] = []
    for name in UPDATE_DIRS:
        src = stage / name
        if src.is_dir():
            targets.append((root / name, src, True))
    for name in UPDATE_FILES:
        src = stage / name
        if src.is_file():
            targets.append((root / name, src, False))
    if not targets:
        raise UpdateError("更新包里没有可更新的程序文件。")

    updates_dir = root / "data" / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup_dir = _unique_dir(updates_dir,
                             f"backup-{stamp}-v{_safe_version_name(old_version)}")
    backup_created = False
    undo: list[tuple[str, Path, Path | None]] = []
    changed: list[str] = []

    try:
        for index, (target, src, is_dir) in enumerate(targets):
            _check_cancel(cancel)
            rel = target.relative_to(root)
            if _protected(rel):
                raise UpdateError(f"更新包试图修改受保护路径 {rel.as_posix()}，已拒绝。")
            percent = 84 + round(11 * index / max(1, len(targets)))
            _emit_status(status, f"正在替换程序文件…（{index + 1}/{len(targets)}）", percent)

            backup = backup_dir / rel
            if is_dir:
                had_old = target.is_dir() and not target.is_symlink()
                if had_old:
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        _rename_path(target, backup)
                    except OSError:
                        # 目录 rename 被占用（编辑器 / 杀毒软件 / 本进程）时不能退回
                        # “复制 + 删源”：那会把旧目录删一半。此刻还没动任何文件，
                        # 直接取消更新，磁盘保持原样（外层会追加“（未修改任何文件）”）。
                        raise UpdateError(
                            "程序文件被占用，无法备份（可能被编辑器或杀毒软件占用），"
                            "更新已取消。") from None
                    backup_created = True
                elif target.exists():
                    raise UpdateError(f"程序目录 {rel.as_posix()} 不是普通目录，已取消更新。")
                try:
                    _rename_path(src, target)
                except Exception:
                    if had_old and backup.exists() and not target.exists():
                        _rename_path(backup, target)
                    raise
                undo.append(("dir", target, backup if had_old else None))
            else:
                had_old = target.is_file()
                if target.exists() and not had_old:
                    raise UpdateError(f"程序文件 {rel.as_posix()} 不是普通文件，已取消更新。")
                if had_old:
                    backup.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, backup)
                    backup_created = True
                _atomic_copy_replace(src, target)
                undo.append(("file", target, backup if had_old else None))
            changed.append(rel.as_posix())

        _emit_status(status, "正在清理旧备份…", 96)
        _prune_backups(updates_dir, keep=2, protect=backup_dir)
    except UpdateCancelled:
        errors = _rollback(undo)
        if errors:
            raise UpdateError("更新已取消，但回滚失败：" + "；".join(errors) + "，请从备份目录手动恢复。",
                              backup=str(backup_dir) if backup_created else None) from None
        msg = "更新已取消，已回滚到原版本。" if undo else "更新已取消，未修改任何文件。"
        raise UpdateCancelled(msg) from None
    except Exception as exc:  # noqa: BLE001
        errors = _rollback(undo)
        message = _error_text(exc)
        if errors:
            message += "；回滚失败：" + "；".join(errors) + "，请从备份目录手动恢复。"
        elif undo:
            message += "（已回滚到原版本）"
        else:
            message += "（未修改任何文件）"
        raise UpdateError(message,
                          backup=str(backup_dir) if backup_created else None) from None

    _emit_status(status, "更新完成", 100)
    return {
        "version": stage_version,
        "old_version": old_version,
        "backup": str(backup_dir) if backup_created else "",
        "changed": changed,
    }


def _run_update_locked(root: Path, cancel: threading.Event | None, progress,
                       status, version_url: str, archive_url: str) -> dict:
    root = Path(root).resolve()
    _check_cancel(cancel)

    _emit_status(status, "正在检查最新版本…", 2)
    remote_version = fetch_latest_version(version_url=version_url)
    _check_cancel(cancel)

    old_version = _version_from_root(root) or current_version()
    if version_relation(remote_version, old_version) == "older":
        raise UpdateError(f"新版本 {remote_version} 低于当前版本 {old_version}，已取消更新。")

    updates_dir = root / "data" / "updates"
    updates_dir.mkdir(parents=True, exist_ok=True)
    work = _unique_dir(updates_dir,
                       f"work-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}")
    try:
        work.mkdir(parents=True)
    except OSError as exc:
        raise UpdateError(f"无法创建更新临时目录：{exc.strerror or exc}") from None

    try:
        zip_path = work / "source.zip"
        _emit_status(status, "正在下载更新包…", 5)
        download_archive(archive_url, zip_path, cancel, progress)
        _check_cancel(cancel)

        _emit_status(status, "正在校验并解压更新包…", 80)
        stage = extract_archive(zip_path, work / "stage", cancel)
        _check_cancel(cancel)

        result = apply_update(root, stage, expected_version=remote_version,
                              cancel=cancel, status=status)
        _emit_status(status, "更新完成", 100)
        return result
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_update(root: Path, cancel: threading.Event | None = None, progress=None,
               status=None, version_url: str = VERSION_URL,
               archive_url: str = ARCHIVE_URL) -> dict:
    """完整更新流程：检查版本 → 下载 → 解压 → 应用；可在后台线程直接调用。"""
    if not can_self_update():
        raise UpdateError("打包版不能自动替换正在运行的程序，请打开开源仓库下载新版本。")
    if not _UPDATE_LOCK.acquire(blocking=False):
        raise UpdateError("已有更新正在进行，请稍后再试。")
    try:
        return _run_update_locked(root, cancel, progress, status, version_url, archive_url)
    finally:
        _UPDATE_LOCK.release()


# ==================================================================== 重启
_RESTART_HELPER = r'''# -*- coding: utf-8 -*-
"""wisland 更新重启助手：等待旧进程退出，再启动新版本，最后删除自己。"""
import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__ROOT__)
PID = __PID__
STILL_ACTIVE = 259
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008

kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32)
kernel32.OpenProcess.restype = ctypes.c_void_p
kernel32.GetExitCodeProcess.argtypes = (
    ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong))
kernel32.GetExitCodeProcess.restype = ctypes.c_int
kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
kernel32.CloseHandle.restype = ctypes.c_int


def alive(pid):
    """Windows 上不能用 os.kill(pid, 0) 探测存活：它实际会 TerminateProcess。"""
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        code = ctypes.c_ulong()
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
            return False
        return code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def launch():
    flags = CREATE_NO_WINDOW | DETACHED_PROCESS
    vbs = ROOT / "wisland.vbs"
    wscript = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "wscript.exe"
    if vbs.is_file() and wscript.is_file():
        cmd = [str(wscript), str(vbs)]
    else:
        exe = Path(sys.executable)
        pyw = exe.with_name("pythonw.exe")
        if pyw.is_file():
            exe = pyw
        cmd = [str(exe), str(ROOT / "run.pyw")]
    subprocess.Popen(cmd, cwd=str(ROOT), creationflags=flags,
                     close_fds=True, stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


try:
    deadline = time.monotonic() + 60.0
    while alive(PID) and time.monotonic() < deadline:
        time.sleep(0.4)
    # 60 秒后旧进程仍在（可能卡在退出流程）：仍然尝试启动，wisland 的 QLockFile 会防止双开。
    launch()
finally:
    try:
        os.remove(__file__)
    except OSError:
        pass
'''


def restart_after_update(root: Path) -> bool:
    """启动一个独立的重启助手，等当前进程退出后再拉起 wisland。

    返回 True 表示助手已经成功启动（调用方可以随后退出 Qt）。
    """
    if not can_self_update():
        return False
    root = Path(root).resolve()
    if not (root / "run.pyw").is_file() and not (root / "wisland.vbs").is_file():
        return False

    source = _RESTART_HELPER.replace("__ROOT__", repr(str(root))).replace(
        "__PID__", str(os.getpid()))
    fd, helper_name = tempfile.mkstemp(prefix="wisland-restart-", suffix=".py",
                                       dir=tempfile.gettempdir())
    helper = Path(helper_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(source)
        flags = 0x08000000 | 0x00000008       # CREATE_NO_WINDOW | DETACHED_PROCESS
        subprocess.Popen(
            [sys.executable, str(helper)],
            cwd=str(root),
            creationflags=flags,
            close_fds=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return True
    except OSError:
        _unlink(helper)
        return False
