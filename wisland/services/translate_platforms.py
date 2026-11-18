# -*- coding: utf-8 -*-
"""翻译平台与模型：内置平台、本机配置、模型清单与统一解析。

纯逻辑模块：顶层不导入 Qt、也不写任何配置文件（只有省略 ``settings`` 时才会延迟读取
全局配置）。网络只在 ``list_models(..., refresh=True)`` 时发生（httpx 延迟导入，避免没有装
httpx 的环境连模块都导入失败）。

给翻译页 / 实时字幕统一使用的解析入口是 :func:`resolve`，优先级（与老版本配置对齐）：

1. ``translate.custom_enabled`` 为真：用 ``translate.api_key`` / ``base_url`` / ``model``，
   ``translate.import_from`` 仍然作为缺 Key 时的兜底；
2. ``translate.platform`` 非空：解析内置平台、本机平台或用户读取的应用配置；
3. 平台为空但 ``translate.api_key`` 有值：完全沿用升级前的直连行为；
4. 都没有：返回中文提示，引导用户去 设置 → 翻译 选择平台。

本机配置只读探测（不发网络请求、不写回别人的配置）：
- ``%USERPROFILE%\\.dsh\\.credentials.yaml`` 的 ``refs:`` 段，只认 ``*_API_KEY`` 形态的键
  （``records.deepseek-account-platform`` 是 OAuth token，不能当 API Key）；
- ``%USERPROFILE%\\.dsh\\dsh-*.json`` 的 ``tiers[].provider/model`` 作为模型首选；
- ``%USERPROFILE%\\.codex\\auth.json``：有 ``OPENAI_API_KEY`` 才可用；只有 ChatGPT 登录态时
  仍然列出 ``local:openai``，但标记为不可用并说明原因。
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from urllib.parse import urlsplit

from .translate_headers import normalize_extra_headers
from .translate_protocol import PROTOCOLS, request_headers

DEFAULT_BASE_URL = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-flash"
REGIONS = ("cn", "global")
DEFAULT_REGION = "cn"

# 内置平台表。base 分国内站 / 国际站；catalog = 模型目录（相对 base，或绝对 URL）；
# catalog 为 None 表示该平台只提供内置清单；no_auth = 模型目录不需要鉴权。
PROVIDERS: list[dict] = [
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "base": {"cn": "https://api.deepseek.com", "global": "https://api.deepseek.com"},
        "catalog": "models",
        "models": ["deepseek-flash", "deepseek-v4-pro"],
    },
    {
        "id": "kimi",
        "name": "Kimi Code",
        "base": {"cn": "https://api.kimi.com/coding/v1",
                 "global": "https://api.kimi.ai/coding/v1"},
        "catalog": None,
        "models": ["kimi-for-coding", "k3-256k", "k3", "k3.1-pro", "k3.1-pro-highspeed",
                   "kimi-for-coding-highspeed"],
    },
    {
        "id": "moonshot",
        "name": "Moonshot",
        "base": {"cn": "https://api.moonshot.cn/v1", "global": "https://api.moonshot.ai/v1"},
        "catalog": "models",
        "models": ["kimi-k3", "kimi-k2.5"],
    },
    {
        "id": "minimax",
        "name": "MiniMax",
        "base": {"cn": "https://api.minimaxi.com/v1", "global": "https://api.minimax.io/v1"},
        "catalog": None,
        "models": ["MiniMax-M3.1-Flash", "MiniMax-M3"],
    },
    {
        "id": "alibaba",
        "name": "阿里云百炼",
        "base": {"cn": "https://dashscope.aliyuncs.com/compatible-mode/v1",
                 "global": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1"},
        "catalog": None,
        "models": ["qwen3.8-flash", "qwen3.8-max"],
    },
    {
        "id": "gemini",
        "name": "Gemini",
        "base": {"cn": "https://generativelanguage.googleapis.com/v1beta/openai",
                 "global": "https://generativelanguage.googleapis.com/v1beta/openai"},
        "catalog": "models",
        "models": ["gemini-3.8-flash"],
    },
    {
        "id": "grok",
        "name": "Grok",
        "base": {"cn": "https://api.x.ai/v1", "global": "https://api.x.ai/v1"},
        "catalog": "language-models",
        "models": ["grok-4.7"],
    },
    {
        "id": "doubao",
        "name": "火山方舟",
        "base": {"cn": "https://ark.cn-beijing.volces.com/api/v3",
                 "global": "https://ark.cn-beijing.volces.com/api/v3"},
        "catalog": "models",
        "models": ["doubao-seed-2-1-pro-260915", "doubao-seed-2-0-lite-260428"],
    },
    {
        "id": "opencodego",
        "name": "OpenCode Go",
        "base": {"cn": "https://opencode.ai/inference/go/openai/v1",
                 "global": "https://opencode.ai/inference/go/openai/v1"},
        # 模型目录是另一个域名，且不需要鉴权
        "catalog": "https://opencode.ai/inference/go/v1/models",
        "no_auth": True,
        "models": ["glm-5.3-flash", "glm-5.3", "kimi-k3"],
    },
]

# 只从本机配置里出现的平台（不进「内置 9 平台」列表）
LOCAL_ONLY_PROVIDERS: dict[str, dict] = {
    "openai": {
        "id": "openai",
        "name": "OpenAI",
        "base": {"cn": "https://api.openai.com/v1", "global": "https://api.openai.com/v1"},
        "catalog": "models",
        "models": [],
    },
}

# .credentials.yaml 的 refs 名字前缀 → 平台 id（名字必须以 _API_KEY 结尾）
_KEY_PREFIXES: dict[str, str] = {
    "OPENCODE_GO": "opencodego",
    "DEEPSEEK": "deepseek",
    "MOONSHOT": "moonshot",
    "KIMI": "kimi",
    "MINIMAX": "minimax",
    "DASHSCOPE": "alibaba",
    "ALIBABA": "alibaba",
    "QWEN": "alibaba",
    "GEMINI": "gemini",
    "GOOGLE": "gemini",
    "GROK": "grok",
    "XAI": "grok",
    "DOUBAO": "doubao",
    "ARK": "doubao",
    "VOLCES": "doubao",
}

# dsh-*.json 里 tiers[].provider 的写法 → 我们的平台 id（去掉 - / _ 后再比）
_PROVIDER_ALIASES: dict[str, str] = {
    "opencodego": "opencodego",
    "opencode": "opencodego",
    "deepseek": "deepseek",
    "moonshot": "moonshot",
    "kimi": "kimi",
    "minimax": "minimax",
    "alibaba": "alibaba",
    "dashscope": "alibaba",
    "qwen": "alibaba",
    "gemini": "gemini",
    "google": "gemini",
    "grok": "grok",
    "xai": "grok",
    "doubao": "doubao",
    "ark": "doubao",
    "volces": "doubao",
    "openai": "openai",
    "codex": "openai",
}

CHATGPT_ONLY_REASON = "仅 ChatGPT 登录态，无法直连翻译接口；请改用自定义接口或填写 API Key"


class _CatalogError(Exception):
    """模型目录刷新失败；消息可以直接给用户看。"""


# ==================================================================== 配置读取
def _load_cfg_data() -> dict:
    """真正解析配置时才导入 core.config（它会导入 PySide6）；纯逻辑调用方可以直接传 settings。"""
    from ..core.config import cfg

    tr = cfg.get("translate")
    if not isinstance(tr, dict):
        return {"translate": {}}
    # 浅拷贝一层，避免后台翻译线程读到设置窗口正在写入的中间状态
    return {"translate": {k: (dict(v) if isinstance(v, dict) else v) for k, v in tr.items()}}


def _translate_of(data: dict) -> dict:
    t = data.get("translate") if isinstance(data, dict) else None
    return t if isinstance(t, dict) else {}


def _region(data: dict) -> str:
    value = str(_translate_of(data).get("region") or DEFAULT_REGION).strip().lower()
    return value if value in REGIONS else DEFAULT_REGION


def _base_url(provider: dict, region: str) -> str:
    base = provider.get("base") or {}
    return str(base.get(region) or base.get(DEFAULT_REGION) or "").rstrip("/")


def _provider(provider_id: str) -> dict | None:
    pid = str(provider_id or "").strip()
    for p in PROVIDERS:
        if p["id"] == pid:
            return p
    return LOCAL_ONLY_PROVIDERS.get(pid)


def _builtin_key(data: dict, provider_id: str) -> str:
    keys = _translate_of(data).get("keys")
    if not isinstance(keys, dict):
        return ""
    return str(keys.get(provider_id) or "").strip()


def _home_dir() -> Path:
    return Path(os.environ.get("USERPROFILE") or os.environ.get("HOME") or Path.home())


def _expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(path or "")))


# ==================================================================== 本机探测
def _read_dsh_refs(dsh_dir: Path) -> dict[str, str]:
    """极简解析 .credentials.yaml：只取 refs: 段的「名字: 值」，不引入 PyYAML。"""
    path = dsh_dir / ".credentials.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return {}
    refs: dict[str, str] = {}
    in_refs = False
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[:1].isspace():          # 顶层键：version / records / refs …
            in_refs = line.split(":", 1)[0].strip() == "refs"
            continue
        if not in_refs:
            continue
        m = re.match(r'^\s+"?([A-Za-z_][A-Za-z0-9_.\-]*)"?\s*:\s*(.*)$', line)
        if not m:
            continue
        name, value = m.group(1), m.group(2).strip()
        value = re.sub(r"\s+#.*$", "", value).strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if name and value:
            refs[name] = value
    return refs


def _provider_from_key_name(name: str) -> str:
    up = str(name or "").strip().upper().replace("-", "_")
    if not up.endswith("_API_KEY"):
        return ""
    prefix = up[: -len("_API_KEY")].strip("_")
    return _KEY_PREFIXES.get(prefix, "")


def _dsh_keys(dsh_dir: Path) -> dict[str, str]:
    keys: dict[str, str] = {}
    for name, value in _read_dsh_refs(dsh_dir).items():
        pid = _provider_from_key_name(name)
        if pid and pid not in keys:
            keys[pid] = value
    return keys


def _normalize_provider(value) -> str:
    raw = re.sub(r"[-_\s]", "", str(value or "").strip().lower())
    return _PROVIDER_ALIASES.get(raw, "")


def _dsh_tier_models(dsh_dir: Path) -> dict[str, str]:
    preferred: dict[str, str] = {}
    for path in sorted(dsh_dir.glob("dsh-*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            continue
        tiers = data.get("tiers") if isinstance(data, dict) else None
        if not isinstance(tiers, list):
            continue
        for tier in tiers:
            if not isinstance(tier, dict):
                continue
            pid = _normalize_provider(tier.get("provider"))
            model = str(tier.get("model") or "").strip()
            if pid and model and pid not in preferred:
                preferred[pid] = model
    return preferred


def _read_codex_model(path: Path) -> str:
    """读 config.toml 的 model = "...": 3.11+ 用 tomllib，3.10 / 解析失败退回正则。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""
    try:
        import tomllib
    except ImportError:
        tomllib = None
    if tomllib is not None:
        try:
            data = tomllib.loads(text)
            model = str(data.get("model") or "").strip()
            if model:
                return model
        except (ValueError, TypeError):
            pass
    m = re.search(r'^\s*model\s*=\s*"([^"]+)"', text, re.MULTILINE)
    return m.group(1).strip() if m else ""


def _read_codex(codex_dir: Path) -> dict | None:
    """返回 {"key", "available", "reason", "models"}；没有 Codex 登录信息时返回 None。"""
    path = codex_dir / "auth.json"
    try:
        auth = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None
    if not isinstance(auth, dict):
        return None
    api_key = str(auth.get("OPENAI_API_KEY") or "").strip()
    tokens = auth.get("tokens")
    tokens = tokens if isinstance(tokens, dict) else {}
    mode = str(auth.get("auth_mode") or "").strip().lower()
    model = _read_codex_model(codex_dir / "config.toml")
    models = [model] if model else []
    if api_key:
        return {"key": api_key, "available": True, "reason": "", "models": models}
    if mode == "chatgpt" or tokens:
        return {"key": "", "available": False, "reason": CHATGPT_ONLY_REASON, "models": models}
    return None


def _local_platforms(data: dict) -> list[dict]:
    from .local_llm import deepseek_saved_models

    home = _home_dir()
    dsh_dir = Path(os.environ.get("DSH_HOME") or home / ".dsh")
    keys = _dsh_keys(dsh_dir)
    tier_models = _dsh_tier_models(dsh_dir)

    def matches_ref(provider: str, ref: str) -> bool:
        pid = _normalize_provider(provider)
        return pid in keys and pid == _provider_from_key_name(ref)

    local_models: dict[str, list[str]] = {}
    if keys:
        for name, saved in deepseek_saved_models(dsh_dir, matches_ref).items():
            local_models.setdefault(_normalize_provider(name), saved)
    region = _region(data)
    out: list[dict] = []
    for p in PROVIDERS:
        key = keys.get(p["id"], "")
        if not key:
            continue
        models = local_models.get(p["id"])
        if not models:
            preferred = tier_models.get(p["id"], "")
            models = list(dict.fromkeys(([preferred] if preferred else []) + p["models"]))
        out.append({
            "id": f"local:{p['id']}",
            "label": f"本机 DSH · {p['name']}",
            "kind": "local",
            "available": True,
            "reason": "",
            "base_url": _base_url(p, region),
            "key": key,
            "models": models,
        })
    codex = _read_codex(home / ".codex")
    if codex is not None:
        p = LOCAL_ONLY_PROVIDERS["openai"]
        models: list[str] = list(codex["models"])
        preferred = tier_models.get("openai", "")
        if preferred and preferred not in models:
            models.append(preferred)
        out.append({
            "id": "local:openai",
            "label": "本机 GPT · OpenAI",
            "kind": "local",
            "available": bool(codex["available"]),
            "reason": str(codex["reason"] or ""),
            "base_url": _base_url(p, region),
            "key": str(codex["key"] or ""),
            "models": models,
        })
    return out


def _local_platform(platform_id: str, data: dict) -> dict | None:
    for item in _local_platforms(data):
        if item["id"] == platform_id:
            return item
    return None


# ==================================================================== 模型清单
def list_platforms(settings: dict | None = None, *, include_imported: bool = False,
                   include_local: bool = True, include_keys: bool = True) -> list[dict]:
    """枚举可选的平台。只有用户主动读取本机配置时才枚举所有外部配置。"""
    data = settings if isinstance(settings, dict) else {}
    region = _region(data)
    out: list[dict] = []
    for p in PROVIDERS:
        out.append({
            "id": f"builtin:{p['id']}",
            "label": p["name"],
            "kind": "builtin",
            "available": True,
            "reason": "",
            "base_url": _base_url(p, region),
            "key": _builtin_key(data, p["id"]),
            "models": list(p["models"]),
        })
    if include_local:
        out.extend(_local_platforms(data))
        if include_imported:
            from .local_llm import discover_platforms

            out.extend(discover_platforms())
        else:
            selected = str(_translate_of(data).get("platform") or "").strip()
            if selected.startswith("import:"):
                from .local_llm import find_platform

                entry = find_platform(selected)
                if entry is not None:
                    out.append(entry)
    if not include_keys:
        for item in out:
            item.pop("key", None)
            item.pop("extra_headers", None)
    return out


def list_models(platform_id: str, refresh: bool = False,
                settings: dict | None = None) -> tuple[list[str], str]:
    """取某个平台的模型清单，返回 (models, error)。

    refresh=False 只给内置 / 本机探测到的清单；refresh=True 时对支持模型目录的平台联网拉取，
    失败回落到原清单并返回中文原因。只提供内置清单的平台（Kimi / MiniMax / 百炼）刷新时
    直接返回内置清单，error 为空。本机导入的平台只读取来源应用的模型配置。
    """
    pid = str(platform_id or "").strip()
    if pid.startswith("import:"):
        from .local_llm import find_platform

        entry = find_platform(pid)
        if entry is None:
            return [], "本机模型配置已移除，请在设置中重新读取或选择平台。"
        return list(entry["models"]), str(entry.get("reason") or "")
    kind, sep, provider = pid.partition(":")
    kind, provider = kind.strip().lower(), provider.strip().lower()
    if not sep or kind not in ("builtin", "local"):
        return [], "无法识别的翻译平台：请到 右键 → 设置… → 翻译 重新选择。"
    p = _provider(provider)
    if p is None:
        return [], f"无法识别的翻译平台：{pid}，请到 右键 → 设置… → 翻译 重新选择。"

    if kind == "builtin":
        fallback = list(p["models"])
        if not refresh or not p.get("catalog"):
            return fallback, ""
        cfgdata = settings if isinstance(settings, dict) else _load_cfg_data()
        key = _builtin_key(cfgdata, provider)
        if not key and not p.get("no_auth"):
            return fallback, f"{p['name']} 还没有填 API Key，无法刷新模型清单。"
        return _refresh_models(p, _base_url(p, _region(cfgdata)), key, fallback)

    cfgdata = settings if isinstance(settings, dict) else (
        _load_cfg_data() if refresh else {})
    entry = _local_platform(pid, cfgdata)
    if entry is None:
        if provider == "openai":
            codex = _read_codex(_home_dir() / ".codex")
            if codex is not None and not codex["available"]:
                return [], str(codex["reason"] or CHATGPT_ONLY_REASON)
            return [], "本机没有找到 OpenAI API Key；只有 ChatGPT 登录态时无法直连翻译接口。"
        return [], f"{p['name']} 在本机 DSH 配置里没有找到 API Key。"
    models = list(entry["models"])
    if not entry.get("available", True):
        return models, str(entry.get("reason") or "本机配置不可用")
    if not refresh or not p.get("catalog"):
        return models, ""
    return _refresh_models(p, entry["base_url"], entry["key"], models)


def _refresh_models(provider: dict, base_url: str, key: str, fallback: list[str]) -> tuple[list[str], str]:
    try:
        models = _fetch_models(base_url, str(provider.get("catalog") or ""), key,
                               bool(provider.get("no_auth")))
    except _CatalogError as e:
        if fallback:
            return fallback, f"{e}，已回落到内置清单。"
        return [], f"{e}；没有可回落的模型，请改用自定义接口。"
    if not models:
        if fallback:
            return fallback, "模型目录没有返回可用模型，已回落到内置清单。"
        return [], "模型目录没有返回可用模型。"
    return models, ""


def _fetch_models(base_url: str, catalog: str, key: str, no_auth: bool = False,
                  timeout: float = 8.0) -> list[str]:
    """联网 GET 模型目录；失败统一抛 _CatalogError（消息不含 URL 与密钥）。"""
    try:
        import httpx
    except ImportError as e:
        raise _CatalogError("缺少 httpx，无法联网刷新模型清单") from e
    url = catalog if catalog.startswith("http") else \
        f"{str(base_url).rstrip('/')}/{catalog.lstrip('/')}"
    headers = {} if no_auth or not key else {"Authorization": f"Bearer {key}"}
    try:
        with httpx.Client(timeout=httpx.Timeout(timeout, connect=5.0),
                          follow_redirects=True) as client:
            resp = client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except httpx.HTTPStatusError as e:
        code = e.response.status_code
        hints = {401: "API Key 无效", 402: "余额不足", 403: "无权限",
                 404: "模型目录地址不对", 429: "请求过于频繁"}
        raise _CatalogError(f"刷新模型失败：{hints.get(code, f'HTTP {code}')}") from e
    except httpx.TimeoutException as e:
        raise _CatalogError("刷新模型超时") from e
    except httpx.ConnectError as e:
        raise _CatalogError("无法连接模型目录") from e
    except ValueError as e:
        raise _CatalogError("模型目录返回的内容不是 JSON") from e
    except Exception as e:  # noqa: BLE001 - 统一转成可展示的中文原因
        raise _CatalogError(f"刷新模型失败：{e.__class__.__name__}") from e
    return _model_ids(data)


def _model_ids(data) -> list[str]:
    """兼容 {"data": [...]} / {"models": [...]} / 顶层数组，元素为字符串或带 id/name 的对象。"""
    rows = data if isinstance(data, list) else None
    if rows is None and isinstance(data, dict):
        for key in ("data", "models", "items", "result"):
            value = data.get(key)
            if isinstance(value, list):
                rows = value
                break
    if rows is None:
        return []
    out: list[str] = []
    for row in rows:
        if isinstance(row, str):
            mid = row
        elif isinstance(row, dict):
            mid = row.get("id") or row.get("name") or row.get("model") or ""
        else:
            mid = ""
        mid = str(mid).strip()
        if mid.startswith("models/"):
            mid = mid[len("models/"):]
        if mid and mid not in out:
            out.append(mid)
    return out


# ==================================================================== 统一解析
def resolve(settings: dict | None = None) -> dict:
    """把翻译配置解析成 {base_url, api_key, model, headers, label, error, ...}。

    ``protocol`` 决定请求格式。``thinking`` 仅用于支持该参数的 DeepSeek 及旧版直连。
    """
    data = settings if isinstance(settings, dict) else _load_cfg_data()
    t = _translate_of(data)
    if bool(t.get("custom_enabled")):
        return _resolve_custom(t)
    platform_id = str(t.get("platform") or "").strip()
    if platform_id:
        return _resolve_platform(platform_id, data)
    return _resolve_legacy(t)


def _result(base_url: str = "", api_key: str = "", model: str = "", label: str = "",
            error: str = "", provider: str = "", kind: str = "", protocol: str = "openai",
            auth: str = "", endpoint_url: str = "", extra_headers: dict | None = None) -> dict:
    key = str(api_key or "")
    return {
        "base_url": str(base_url or DEFAULT_BASE_URL),
        "api_key": key,
        "model": str(model or DEFAULT_MODEL),
        "headers": {**(extra_headers or {}), **request_headers(key, protocol, auth)},
        "extra_headers": extra_headers or {},
        "label": str(label or ""),
        "error": str(error or ""),
        "provider": str(provider or ""),
        "kind": str(kind or ""),
        "protocol": protocol,
        "auth": auth,
        "endpoint_url": endpoint_url,
        "thinking": protocol == "openai" and str(provider or "") in ("", "deepseek"),
    }


def _import_settings(t: dict) -> dict:
    """从 translate.import_from 指向的 JSON 里读 translate.*（只在内存里用，不写回）。"""
    path = _expand(t.get("import_from") or "")
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f) or {}
        tr = data.get("translate") if isinstance(data, dict) else {}
        if not isinstance(tr, dict):
            return {}
        return {"api_key": str(tr.get("api_key") or "").strip(),
                "base_url": str(tr.get("base_url") or "").strip(),
                "model": str(tr.get("model") or "").strip()}
    except (OSError, ValueError, UnicodeDecodeError):
        return {}


def _resolve_custom(t: dict) -> dict:
    imported = _import_settings(t)
    key = str(t.get("api_key") or "").strip() or imported.get("api_key", "")
    base = str(t.get("base_url") or "").strip() or imported.get("base_url", "")
    model = str(t.get("model") or "").strip() or imported.get("model", "")
    protocol = str(t.get("custom_protocol") or "openai")
    label = f"自定义接口 · {model}" if model else "自定义接口"
    if not key:
        return _result(base, "", model, label,
                       "自定义接口还没填 API Key：右键 → 设置… → 翻译 → 自定义接口。",
                       kind="custom")
    if not base:
        return _result("", key, model, label,
                       "自定义接口缺少接口地址（需要以 http:// 或 https:// 开头）。",
                       kind="custom")
    try:
        url = urlsplit(base)
        valid_base = (url.scheme in ("http", "https") and url.hostname and not url.username
                      and url.password is None and not url.fragment and not re.search(r"\s", base))
    except ValueError:
        valid_base = False
    if not valid_base:
        return _result(base, key, model, label,
                       "自定义接口地址需要以 http:// 或 https:// 开头。", kind="custom")
    if not model:
        return _result(base, key, "", label, "自定义接口缺少模型名。", kind="custom")
    if protocol not in PROTOCOLS:
        return _result(base, "", model, label, "请在设置中重新选择自定义接口的协议。", kind="custom")
    try:
        headers = normalize_extra_headers(t.get("custom_headers"))
    except ValueError as error:
        return _result(base, "", model, label, str(error), kind="custom")
    provider = "deepseek" if url.hostname == "api.deepseek.com" else "custom"
    auth = "bearer" if protocol == "anthropic" and t.get("custom_auth") == "bearer" else ""
    return _result(base, key, model, label, kind="custom", provider=provider,
                   protocol=protocol, auth=auth, extra_headers=headers)


def _resolve_legacy(t: dict) -> dict:
    """升级前的老配置：translate.api_key 有值就完全照旧直连。"""
    imported = _import_settings(t)
    key = str(t.get("api_key") or "").strip()
    base = str(t.get("base_url") or "").strip()
    model = str(t.get("model") or "").strip()
    if not key:
        key = imported.get("api_key", "")
        base = imported.get("base_url") or base
        model = imported.get("model") or model
    if not key:
        return _result(base, "", model, "未配置",
                       "还没有配置翻译接口：右键 → 设置… → 翻译 选择平台与模型，"
                       "或打开「自定义接口」填写 API Key。", kind="none")
    base = base or DEFAULT_BASE_URL
    model = model or DEFAULT_MODEL
    return _result(base, key, model, f"旧版直连 · {model}", kind="legacy")


def _resolve_platform(platform_id: str, data: dict) -> dict:
    if platform_id.startswith("import:"):
        return _resolve_import(platform_id, _translate_of(data))
    kind, sep, provider = platform_id.partition(":")
    kind, provider = kind.strip().lower(), provider.strip().lower()
    if not sep or kind not in ("builtin", "local"):
        return _result(label=platform_id,
                       error=f"无法识别的翻译平台：{platform_id}，"
                             "请到 右键 → 设置… → 翻译 重新选择。", kind="platform")
    p = _provider(provider)
    if p is None:
        return _result(label=platform_id,
                       error=f"无法识别的翻译平台：{platform_id}，"
                             "请到 右键 → 设置… → 翻译 重新选择。", kind="platform")
    region = _region(data)
    t = _translate_of(data)
    if kind == "builtin":
        label = f"内置 · {p['name']}"
        base = _base_url(p, region)
        key = _builtin_key(data, provider)
        if not key:
            return _result(base, "", "", label,
                           f"{p['name']} 还没填 API Key：右键 → 设置… → 翻译 → 各平台 API Key。",
                           provider, "builtin")
        model = str(t.get("platform_model") or "").strip() or \
            (p["models"][0] if p["models"] else "")
        if not model:
            return _result(base, key, "", label,
                           f"{p['name']} 没有可用的模型：请到 设置 → 翻译 刷新模型清单。",
                           provider, "builtin")
        return _result(base, key, model, label, provider=provider, kind="builtin")

    entry = _local_platform(platform_id, data)
    if entry is None:
        if provider == "openai":
            codex = _read_codex(_home_dir() / ".codex")
            reason = (codex or {}).get("reason") or "本机没有找到 OpenAI API Key；" \
                     "只有 ChatGPT 登录态时无法直连翻译接口。"
            return _result(_base_url(p, region), "", "", f"本机 GPT · {p['name']}",
                           str(reason), provider, "local")
        return _result(_base_url(p, region), "", "", f"本机 DSH · {p['name']}",
                       f"本机 DSH · {p['name']} 不可用：没有在本机 DSH 配置里找到对应 API Key；"
                       "请改用自定义接口或填写该平台的 Key。", provider, "local")
    if not entry.get("available", True):
        return _result(entry["base_url"], "", "", str(entry["label"]),
                       str(entry.get("reason") or "本机配置不可用"), provider, "local")
    model = str(t.get("platform_model") or "").strip() or \
        (entry["models"][0] if entry["models"] else "")
    if not model:
        return _result(entry["base_url"], entry["key"], "", str(entry["label"]),
                       f"{entry['label']} 没有可用模型：请刷新模型清单，或改用自定义接口。",
                       provider, "local")
    return _result(entry["base_url"], entry["key"], model, str(entry["label"]),
                   provider=provider, kind="local")


def _resolve_import(platform_id: str, t: dict) -> dict:
    from .local_llm import find_platform

    entry = find_platform(platform_id)
    if entry is None:
        return _result(label="本机模型", error="本机模型配置已移除，请在设置中重新读取或选择平台。",
                       kind="import")
    label = entry["label"]
    protocol = entry.get("protocol", "openai")
    if not entry["available"] or not entry["key"] or not entry["base_url"] or protocol not in PROTOCOLS:
        return _result(label=label, error=entry.get("reason") or "本机模型配置不可用，请检查来源应用。",
                       kind="import")
    models = entry["models"]
    model = str(t.get("platform_model") or "").strip() or (models[0] if models else "")
    if not model:
        return _result(label=label, error="本机模型配置缺少模型名称，请在设置中填写。", kind="import")
    return _result(entry["base_url"], entry["key"], model, label, kind="import", protocol=protocol,
                   provider="import", auth=entry.get("auth", ""), endpoint_url=entry.get("endpoint_url", ""),
                   extra_headers=entry.get("extra_headers"))
