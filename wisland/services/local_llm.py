# -*- coding: utf-8 -*-
"""从当前用户的应用配置只读查找模型平台。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from .translate_headers import normalize_extra_headers

try:
    import tomllib
except ImportError:
    tomllib = None


_PROTOCOLS = {
    "anthropic": "anthropic",
    "anthropic-messages": "anthropic",
    "@ai-sdk/anthropic": "anthropic",
    "chat": "openai",
    "openai_chat": "openai",
    "openai-completions": "openai",
    "@ai-sdk/openai-compatible": "openai",
    "responses": "responses",
    "openai_responses": "responses",
    "openai-responses": "responses",
    "@ai-sdk/openai": "responses",
}
_PATH_SUFFIX = {"anthropic": "/messages", "openai": "/chat/completions",
                "responses": "/responses"}
_CCSWITCH_APPS = {
    "claude": "Claude Code", "claude-desktop": "Claude Desktop",
    "codex": "Codex", "opencode": "OpenCode", "dsh": "DeepSeek Harness",
}


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _text(value) -> str:
    return value.strip() if isinstance(value, str) else ""


def _json(raw) -> dict:
    try:
        return _mapping(json.loads(raw))
    except (ValueError, TypeError, RecursionError):
        return {}


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError):
        return ""


def _read_yaml(path: Path):
    raw = _read_text(path)
    if not raw:
        return None
    try:
        import yaml
    except ImportError:
        return None
    try:
        return yaml.safe_load(raw)
    except (yaml.YAMLError, ValueError, RecursionError):
        return None


def _literal_key(value) -> str:
    key = _text(value)
    if (key.upper() == "PROXY_MANAGED"
            or key.startswith(("$", "{", "!", "<", "sk-ant-oat", "ccs-", "__sealed__:"))
            or not key.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in key)):
        return ""
    return key


def _id(source: str, identity: str) -> str:
    fingerprint = hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return f"import:{source}:{fingerprint}"


def _provider(platform_id: str, name, source: str, base, key, models, protocol: str,
              auth: str = "bearer", full_url: bool = False,
              version_root: bool = False, extra_headers=None) -> dict | None:
    base_url = _text(base)
    api_key = _literal_key(key)
    if (not base_url or not api_key or protocol not in _PATH_SUFFIX
            or any(c.isspace() or ord(c) < 32 for c in base_url)
            or any(c in base_url for c in "\\{}")):
        return None
    try:
        parsed = urlsplit(base_url)
        if (parsed.scheme not in ("http", "https") or not parsed.hostname
                or parsed.username is not None or parsed.query or parsed.fragment
                or parsed.port == 0):
            return None
        headers = normalize_extra_headers(extra_headers)
    except ValueError:
        return None
    if any(re.search(r"\{(?:env|file):|\$\{|^\$\w+$", value, re.IGNORECASE) for value in headers.values()):
        return None  # 其他应用可替换变量或读文件，导入只接收静态值。
    path = parsed.path.rstrip("/")
    suffix = _PATH_SUFFIX[protocol]
    endpoint_url = base_url if full_url else ""
    if path.endswith(suffix):
        endpoint_url = endpoint_url or urlunsplit(parsed._replace(path=path))
        path = path[:-len(suffix)]
    elif full_url:
        path = path.rpartition("/")[0]
    elif version_root and not path:
        path = "/v1"
    return {
        "id": platform_id,
        "label": f"{_text(name) or parsed.hostname} · {source}",
        "kind": "import",
        "available": True,
        "reason": "",
        "base_url": urlunsplit(parsed._replace(path=path)),
        "endpoint_url": endpoint_url,
        "key": api_key,
        "models": list(dict.fromkeys(model for value in models
                                     if (model := re.sub(r"\[1m\]$", "", _text(value), flags=re.I)))),
        "protocol": protocol,
        "auth": auth,
        "extra_headers": headers,
    }


def _model_ids(models, field: str = "id") -> list:
    if isinstance(models, dict):
        return list(models)
    if isinstance(models, list):
        return [_mapping(model).get(field) if isinstance(model, dict) else model
                for model in models]
    return []


def _claude_headers(value) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, str):
        raise ValueError
    headers: dict[str, str] = {}
    for line in value.replace("\r\n", "\n").split("\n"):
        if not line.strip(" "):
            continue
        name, sep, content = line.partition(":")
        name = name.strip(" ").lower()
        if not sep or name in headers:
            raise ValueError
        headers[name] = content
    return headers


def _claude_provider(platform_id: str, name, source: str, config: dict, meta: dict) -> dict | None:
    env = _mapping(config.get("env"))
    if any(env.get(flag) in ("1", 1, "true") for flag in (
            "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")):
        return None
    format_name = _text(meta.get("apiFormat")) or _text(config.get("api_format"))
    if not format_name:
        format_name = "openai_chat" if config.get("openrouter_compat_mode") is True else "anthropic"
    protocol = _PROTOCOLS.get(format_name, "")
    bearer_key = _text(env.get("ANTHROPIC_AUTH_TOKEN"))
    api_key = _text(env.get("ANTHROPIC_API_KEY"))
    key = bearer_key or api_key
    bearer = bool(bearer_key) or protocol != "anthropic" or (
        env.get("AUTH_MODE") == "bearer_only" or config.get("auth_mode") == "bearer_only")
    base_url = _text(env.get("ANTHROPIC_BASE_URL"))
    if not base_url and api_key and not bearer and protocol == "anthropic":
        base_url = "https://api.anthropic.com"
    # 先用自定义模型 ID，再回落到各档配置。
    models = [env.get("ANTHROPIC_MODEL")]
    models.extend(env.get(f"ANTHROPIC_DEFAULT_{role}_MODEL")
                  for role in ("SONNET", "HAIKU", "OPUS", "FABLE"))
    models.extend(_mapping(route).get("model") for route in
                  _mapping(meta.get("claudeDesktopModelRoutes")).values())
    models.append(config.get("model"))
    try:
        headers = _claude_headers(env.get("ANTHROPIC_CUSTOM_HEADERS"))
    except ValueError:
        return None
    return _provider(platform_id, name, source, base_url, key, models, protocol,
                     "bearer" if bearer else "x-api-key", meta.get("isFullUrl") is True,
                     version_root=True, extra_headers=headers)


def _read_codex_toml(text: str) -> dict:
    if tomllib is not None:
        try:
            return tomllib.loads(text)
        except (ValueError, RecursionError):
            return {}
    # Python 3.10 仅读取 CC Switch 生成的简单 TOML。拒绝不认识的格式，避免把 Key 配到别的节点。
    data: dict = {}
    table = data
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        section = re.fullmatch(r"\[model_providers\.([\w-]+)\](?:\s*#.*)?", stripped)
        if section:
            tables = data.setdefault("model_providers", {})
            if section[1] in tables:
                return {}
            table = tables[section[1]] = {}
        elif stripped.startswith("["):
            table = {}
        else:
            item = re.fullmatch(r'([\w-]+)\s*=\s*("(?:[^"\\]|\\.)*"|\'[^\']*\')(?:\s*#.*)?',
                                stripped)
            if not item:
                # 遇到多行字符串时交给完整的 TOML 解析器处理。
                if '"""' in stripped or "'''" in stripped:
                    return {}
                continue
            if item[1] in table:
                return {}
            value = item[2]
            table[item[1]] = value[1:-1] if value.startswith("'") else _text(
                _json('{"value": ' + value + '}').get("value"))
    return data


def _cc_codex(platform_id: str, name, source: str, config: dict, meta: dict) -> dict | None:
    toml = _read_codex_toml(_text(config.get("config")))
    provider_name = _text(toml.get("model_provider"))
    provider = _mapping(_mapping(toml.get("model_providers")).get(provider_name))
    if provider_name and provider_name != "openai" and not provider:
        return None
    base = provider.get("base_url") if provider else (
        toml.get("openai_base_url") or toml.get("base_url"))
    bearer_key = (provider if provider else toml).get("experimental_bearer_token")
    key = (_literal_key(_mapping(config.get("auth")).get("OPENAI_API_KEY"))
           or bearer_key)
    protocol = _PROTOCOLS.get(
        _text(meta.get("apiFormat")) or _text(config.get("api_format"))
        or _text(provider.get("wire_api")) or "responses", "")
    # CC Switch 对 Codex 的 Anthropic 网关默认使用 Bearer。
    auth = "x-api-key" if meta.get("apiKeyField") == "ANTHROPIC_API_KEY" else "bearer"
    return _provider(platform_id, name, source, base, key, [toml.get("model")], protocol,
                     auth, meta.get("isFullUrl") is True, version_root=True)


def _cc_additive(platform_id: str, name, source: str, config: dict, _meta: dict) -> dict | None:
    options = _mapping(config.get("options"))
    if config.get("headers"):
        return None
    protocol = _PROTOCOLS.get(_text(config.get("npm")) or _text(config.get("api")), "")
    return _provider(platform_id, name, source, options.get("baseURL"), options.get("apiKey"),
                     _model_ids(config.get("models")), protocol,
                     "x-api-key" if protocol == "anthropic" else "bearer",
                     extra_headers=options.get("headers"))


_CC_PARSERS = {
    "claude": _claude_provider, "claude-desktop": _claude_provider, "codex": _cc_codex,
    "opencode": _cc_additive, "dsh": _cc_additive,
}


def _cc_switch(home: Path, roaming: Path, _local: Path, requested: str):
    # 默认目录或 CC Switch 在 Tauri 的本机设置中声明的配置目录。
    paths = _json(_read_text(roaming / "com.ccswitch.desktop" / "app_paths.json"))
    override = _text(paths.get("app_config_dir_override"))
    default = home / ".cc-switch"
    try:
        root = Path(override)
        if not root.is_absolute() or not root.is_dir():
            root = default
        path = root / "cc-switch.db"
        if not path.is_file():
            return
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as conn:
            rows = conn.execute(
                "SELECT id, app_type, name, settings_config, meta FROM providers "
                "WHERE app_type IN ('claude', 'claude-desktop', 'codex', 'opencode', 'dsh') "
                "ORDER BY app_type, name, id"
            )
            for provider_id, app, name, config, meta in rows:
                platform_id = _id("cc-switch", f"{app}\0{provider_id}")
                if requested and requested != platform_id:
                    continue
                metadata = _json(meta)
                if (metadata.get("providerType") in ("github_copilot", "codex_oauth", "xai_oauth")
                        or _mapping(metadata.get("authBinding")).get("source") == "managed_account"):
                    continue
                parser = _CC_PARSERS[app]
                item = parser(platform_id, name, f"CC Switch / {_CCSWITCH_APPS[app]}",
                              _json(config), metadata)
                if item:
                    yield item
    except (OSError, sqlite3.Error, ValueError):
        return


def _claude_code(home: Path, _roaming: Path, _local: Path, requested: str):
    platform_id = _id("claude-code", "settings")
    if requested and requested != platform_id:
        return
    root = Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude")
    item = _claude_provider(platform_id, "", "Claude Code",
                            _json(_read_text(root / "settings.json")), {})
    if item:
        yield item


def _claude_desktop(_home: Path, _roaming: Path, local: Path, requested: str):
    library = local / "Claude-3p" / "configLibrary"
    entries = _json(_read_text(library / "_meta.json")).get("entries")
    if not isinstance(entries, list):
        return
    for raw in entries:
        entry = _mapping(raw)
        profile_id = _text(entry.get("id"))
        if not re.fullmatch(r"[\w-]+", profile_id):
            continue
        platform_id = _id("claude-desktop", profile_id)
        if requested and requested != platform_id:
            continue
        data = _json(_read_text(library / f"{profile_id}.json"))
        scheme = _text(data.get("inferenceGatewayAuthScheme"))
        if (data.get("inferenceProvider") != "gateway" or scheme not in ("", "bearer", "x-api-key")
                or data.get("inferenceCredentialKind") not in (None, "", "static")
                or data.get("inferenceCredentialHelper") or data.get("inferenceCredentialHelperWindows")):
            continue
        item = _provider(platform_id, entry.get("name"), "Claude Desktop",
                         data.get("inferenceGatewayBaseUrl"), data.get("inferenceGatewayApiKey"),
                         _model_ids(data.get("inferenceModels"), "name"), "anthropic",
                         scheme or "bearer", extra_headers=data.get("inferenceCustomHeaders"))
        if item:
            yield item


def _deepseek_profiles(root: Path):
    for profile in ("desktop", "web"):
        patch = _read_yaml(root / "profiles" / profile / "cordis.patch.yml")
        if not isinstance(patch, list):
            continue
        for raw in patch:
            entry = _mapping(raw)
            is_provider = (entry.get("id") == "llm-pi-ai"
                           or entry.get("name") == "@deepseek-ai/dsh-llm-pi-ai")
            if not is_provider or entry.get("disabled"):
                continue
            providers = _mapping(_mapping(entry.get("config")).get("providers"))
            for provider_id, raw_provider in providers.items():
                if isinstance(provider_id, str) and isinstance(raw_provider, dict):
                    yield profile, provider_id, raw_provider


def deepseek_saved_models(dsh_dir: Path,
                          matches_ref: Callable[[str, str], bool]) -> dict[str, list[str]]:
    """读 DSH 自带平台的用户模型清单；自定义接口的模型随对应接口读。"""
    models_by_provider: dict[str, list[str]] = {}
    for _, provider_id, config in _deepseek_profiles(dsh_dir):
        if (config.get("baseURL") or config.get("api") or config.get("headers")
                or not matches_ref(provider_id, _text(config.get("apiKeyEnv")))):
            continue
        model_ids = _model_ids(config.get("models") or config.get("modelOverrides"))
        models = list(dict.fromkeys(filter(None, map(_text, model_ids))))
        if models:
            models_by_provider.setdefault(provider_id, models)
    return models_by_provider


def _deepseek(home: Path, _roaming: Path, _local: Path, requested: str):
    root = Path(os.environ.get("DSH_HOME") or home / ".dsh")
    credentials = _mapping(_read_yaml(root / ".credentials.yaml"))
    if credentials.get("version") == 1:
        refs = _mapping(credentials.get("refs"))
    elif not {"version", "refs", "records"}.intersection(credentials):
        refs = credentials  # 旧版的平铺引用表
    else:
        return
    records = _mapping(credentials.get("records"))
    for profile, provider_id, config in _deepseek_profiles(root):
        platform_id = _id("deepseek", f"{profile}\0{provider_id}")
        if requested and requested != platform_id:
            continue
        ref = _text(config.get("apiKeyEnv"))
        protocol = _PROTOCOLS.get(_text(config.get("api")), "")
        record = _mapping(records.get(f"llm-pi-ai/{provider_id}"))
        key = refs.get(ref) if ref else (
            record.get("key") if record.get("kind") == "api-key" else None)
        item = _provider(platform_id, config.get("displayName") or provider_id,
                         f"DeepSeek Harness / {profile}", config.get("baseURL"),
                         key, _model_ids(config.get("models")), protocol,
                         "x-api-key" if protocol == "anthropic" else "bearer",
                         extra_headers=config.get("headers"))
        if item:
            yield item


_SOURCES = {
    "cc-switch": _cc_switch, "claude-code": _claude_code,
    "claude-desktop": _claude_desktop, "deepseek": _deepseek,
}


def _locations(home: Path | None, roaming: Path | None, local: Path | None) -> tuple[Path, Path, Path]:
    if home is None:
        home = Path(os.environ.get("USERPROFILE") or Path.home())
        roaming = roaming or Path(os.environ.get("APPDATA") or home / "AppData" / "Roaming")
        local = local or Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    return (home, roaming or home / "AppData" / "Roaming", local or home / "AppData" / "Local")


def discover_platforms(*, home: Path | None = None, roaming: Path | None = None,
                       local: Path | None = None) -> list[dict]:
    """列出可直连的已配置平台。不写文件，不请求网络。"""
    locations = _locations(home, roaming, local)
    return [item for read in _SOURCES.values() for item in read(*locations, "")]


def find_platform(platform_id: str, *, home: Path | None = None, roaming: Path | None = None,
                  local: Path | None = None) -> dict | None:
    """按平台 ID 重新读取对应来源，始终使用同一配置里的地址和 Key。"""
    kind, _, source_id = platform_id.partition(":")
    source, _, fingerprint = source_id.partition(":")
    read = _SOURCES.get(source)
    if kind != "import" or read is None or not re.fullmatch(r"[a-f0-9]{24}", fingerprint):
        return None
    return next(read(*_locations(home, roaming, local), platform_id), None)
