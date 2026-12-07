# -*- coding: utf-8 -*-
"""配置：项目根目录下的 config.json，缺省值见 DEFAULTS。点号路径读写：cfg.get("weather.city")。"""
from __future__ import annotations

import copy
import json
import os
import sys
import threading
from pathlib import Path

from PySide6 import QtCore

def _app_root() -> Path:
    """源码运行 = 仓库根目录；PyInstaller 打包后 = exe 所在目录（config.json / data 跟着 exe 走）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parents[2]


ROOT = _app_root()
CONFIG_PATH = ROOT / "config.json"
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)

DEFAULTS: dict = {
    "island": {
        "edge": "top",              # top / bottom / left / right
        "pos": 0.5,                 # 沿边位置 0..1
        "screen": 0,
        "screen_name": "",          # 记住显示器名称（拖动跨屏后写回）；空 = 沿用 screen 序号
        "theme": "auto",            # auto / light / dark
        "font_family": "",          # 自定义字体（本机字体库里的 family 名）；空 = 内置字体栈
        "hide_fullscreen": False,      # True = 前台全屏（游戏/视频）时隐藏灵动岛
        "keep_on_top": True,           # True = 始终置顶（默认）；False = 允许被其他窗口盖住
        "hug_fullscreen": True,        # True = 前台全屏（任务栏被遮住）时贴到物理屏幕边缘，不留任务栏那一段空隙
        "avoid_other_islands": True,   # True = 被其他置顶悬浮窗（如另一个灵动岛）挡住时沿吸附边让位，被压住时重新置顶
        "hover_expand": True,          # False = 悬停不自动展开，单击才展开；长按 / 拖拽不算点击
        "hover_expand_ms": 120,
        "collapse_delay_ms": 320,
        "exclude_from_capture": False,  # False = 灵动岛出现在截图 / 录屏里（取背景时只临时排除自己）
        "remote_compat": "auto",     # auto / on / off：远程连接时保留毛玻璃，避免捕获画面闪烁
        "blur_fps": 8,
        "scale": 1.0,
        "default_tab": "home",
        "hidden_tabs": [],          # 隐藏的板块（标签页）：stock / weather / ctl / clip / trans
        "expand_mode": "hover",     # hover = 悬停展开 / always = 常驻展开 / never = 保持收起
        "pinned": False,            # 旧版"保持展开"（兼容）
        "compact_view": "clock",    # 收起态视图：clock / pet / music（滚轮切换）
        "edge_strip": False,        # True = 收起时只显示沿吸附边的 4 像素细条（鼠标移上去再展开）
        "auto_cycle_s": 30,         # 时间天气与小形象自动轮换的间隔（秒），0 = 不轮换
        "passthrough": False,       # 可穿透：鼠标穿过灵动岛，只响应右键（不影响展开 / 收起）
    },
    "hotkeys": {
        "toggle": "Ctrl+Alt+I",
        "translate": "Ctrl+Alt+J",
        "clipboard": "Ctrl+Alt+V",
    },
    "media": {
        "auto_show": True,           # 开始播放时收起态自动切到音乐（暂停 8 秒后切回）
        "lyrics": True,              # 收起态显示滚动歌词（网易云优先，失败回退 LRCLIB / 自定义源）
        "netease_log": True,         # 读取网易云本地日志获得播放状态与进度（网易云默认不接入系统媒体控件）
        # 按顺序尝试的歌词源：netease / lrclib / custom；用英文逗号分隔
        "lyrics_sources": "netease,lrclib,custom",
        # 自定义歌词 API：URL 可用 {title} {artist} {album} {duration} {song_id} 占位
        "lyrics_custom_url": "",
        "priority": ["cloudmusic", "bilibili", "chrome", "zen", "msedge", "firefox"],
    },
    "notify": {
        # 消息页默认显示的模块：qq / wechat / mail；默认不含 dsh，飞书 / 钉钉 / dsh 可在
        # 设置→消息 的「启用的模块」或消息页点 + 手动添加
        "modules": ["qq", "wechat", "mail"],
        # 弹出提醒时显示正文预览的模块。飞书 / 钉钉会从右下角通知浮窗读取发送人和正文；
        # 其他应用只有把通知写进 Windows 通知中心才有正文可读，任务栏闪烁只能拿到应用名。
        "body_preview": ["feishu", "dingtalk"],
        # 新消息桌面提示框：可关闭；位置见 settings 里的六种；100 = 当前默认尺寸
        "popup": {"enabled": True, "position": "bottom_right", "size": 100},
        # wpndatabase 中的 NotificationHandler.PrimaryId 前缀 -> 显示名 / 类型（不区分大小写）
        "toast_apps": {
            "QQ": {"name": "QQ", "kind": "qq"},
            "Weixin": {"name": "微信", "kind": "wechat"},
            "ThunderbirdToast": {"name": "邮件", "kind": "mail", "open": "thunderbird.exe"},
            # Windows「邮件」应用 / 新版 Outlook / 经典 Outlook：自动识别它们的系统通知
            "microsoft.windowscommunicationsapps_8wekyb3d8bbwe!microsoft.windowslive.mail": {"name": "邮件", "kind": "mail", "open": "hxoutlook.exe"},
            "Microsoft.OutlookForWindows": {"name": "邮件", "kind": "mail", "open": "olk.exe"},
            "Microsoft.Outlook": {"name": "邮件", "kind": "mail", "open": "outlook.exe"},
            "Outlook": {"name": "邮件", "kind": "mail", "open": "outlook.exe"},
            # 飞书 / 钉钉（Electron 应用的通知 AUMID 可能因版本不同而变化，这里多列几种常见值）
            "com.electron.Feishu": {"name": "飞书", "kind": "feishu"},
            "electron.app.Feishu": {"name": "飞书", "kind": "feishu"},
            "Feishu": {"name": "飞书", "kind": "feishu"},
            "Lark": {"name": "飞书", "kind": "feishu"},
            "electron.app.Lark": {"name": "飞书", "kind": "feishu"},
            "DingTalk": {"name": "钉钉", "kind": "dingtalk"},
            "electron.app.DingTalk": {"name": "钉钉", "kind": "dingtalk"},
            "com.alibaba.dingtalk": {"name": "钉钉", "kind": "dingtalk"},
        },
        # 任务栏闪烁（FlashWindow）的进程 -> 显示名 / 类型
        "flash_processes": {
            "weixin.exe": {"name": "微信", "kind": "wechat"},
            "wechat.exe": {"name": "微信", "kind": "wechat"},
            "qq.exe": {"name": "QQ", "kind": "qq"},
            "thunderbird.exe": {"name": "邮件", "kind": "mail"},
            "hxoutlook.exe": {"name": "邮件", "kind": "mail"},      # Windows「邮件」
            "olk.exe": {"name": "邮件", "kind": "mail"},            # 新版 Outlook
            "outlook.exe": {"name": "邮件", "kind": "mail"},        # 经典 Outlook
            "feishu.exe": {"name": "飞书", "kind": "feishu"},
            "lark.exe": {"name": "飞书", "kind": "feishu"},
            "dingtalk.exe": {"name": "钉钉", "kind": "dingtalk"},
        },
        "open": {
            "qq": "",          # 留空时每次启动会自动检测本地程序；也可改成自己的路径
            "wechat": "",
            "mail": "",
            "feishu": "",
            "dingtalk": "",
            "dsh": "",
        },
    },
    "dsh": {
        # DeepSeek 桌面版（DSH）：只读会话日志，在一轮回答结束后提醒
        "enabled": True,
        # 留空 = %USERPROFILE%\.dsh\sessions
        "sessions_dir": "",
        "include_subagents": False,   # 子代理会话（delegationDepth > 0）默认不提醒
        "skip_when_active": True,     # DSH 窗口在前台时不弹（和 dsh-pet 的系统通知一致）
        "body_chars": 120,            # 正文预览长度
    },
    "stocks": {
        # 自选（腾讯财经代码：sh/sz/bj + 6 位，hk + 5 位，us + 代码）；也可在股票页点 + 搜索添加、右键删除
        "watchlist": ["sh000001", "sz399001", "sz399006", "hk00700", "usAAPL", "usNVDA", "usQQQ"],
        "interval": 5,
        "pct_alert": 3.0,            # 涨跌幅绝对值超过它时提醒（每只每天每个方向一次）
        "alerts": {},                # {"sh688256": {"above": 1500, "below": 1200}}
    },
    "weather": {
        "api_key": "",         # 留空 = 使用 Open-Meteo（免费、无需 Key）；填 OpenWeather Key 则改用 OpenWeather
        "city": "上海",         # IP 定位失败时的默认城市
        "lat": None,
        "lon": None,
        "units": "metric",
        "lang": "zh_cn",
        "interval_min": 15,
        # 用户自己添加的城市（不含跟随 IP 的默认城市）；默认城市显示在收起态和列表首位
        "cities": [],          # [{"name": "上海", "lat": 31.23, "lon": 121.47}]
        "ip_city": None,       # 上次按公网 IP 定位到的城市缓存，随网络变化自动更新
        "pinned_city": None,   # 右键「绑定主城市」后固定显示的城市；None = 跟随 IP
    },
    "brightness": {"twinkle": ""},   # 留空 = 直接用 DDC/CI / WMI（便携版 Twinkle 每次调用都会弹"安装中"）
    "clash": {
        "config_dir": "%APPDATA%/io.github.clash-verge-rev.clash-verge-rev",
        "proxy_port": 7897,
        "app": "",                   # clash-verge.exe 路径（「打开 Clash Verge」按钮用）
    },
    "translate": {
        "target_language": "简体中文",  # 文本和剪贴板翻译的目标语言
        "api_key": "",
        "base_url": "https://api.deepseek.com",
        "model": "deepseek-flash",
        "import_from": "",           # 可选：从另一个 JSON 配置的 translate.api_key 读取 Key
        "custom_enabled": False,     # True = 用下面的自定义接口，忽略平台与模型
        "custom_protocol": "openai", # openai / anthropic / responses
        "custom_auth": "x-api-key",  # Anthropic Messages 的鉴权方式
        "custom_headers": {},       # 该自定义接口附带的请求头
        "platform": "",              # builtin:<provider> / local:<provider> / import:<来源配置>；空 = 沿用旧版直连
        "platform_model": "",        # 选中平台下用的模型；空 = 该平台清单里的第一个
        "region": "cn",              # cn / global：有双域名的平台走国内站还是国际站
        # 各平台自己的 API Key；只有选中该平台时才会用到
        "keys": {
            "deepseek": "",
            "kimi": "",
            "moonshot": "",
            "minimax": "",
            "alibaba": "",
            "gemini": "",
            "grok": "",
            "doubao": "",
            "opencodego": "",
        },
    },
    "apps": {
        # 托盘里的应用（窗口被隐藏）：发送应用自己的"显示窗口"热键让它恢复（微信默认 Ctrl+Alt+W）
        "restore_hotkey": {
            "weixin.exe": "Ctrl+Alt+W",
            "wechat.exe": "Ctrl+Alt+W",
        },
    },
    "mail": {
        "interval_s": 120,
        "verification": {"enabled": True, "poll_interval_s": 15},  # 新邮件验证码：只在点击时复制
        # IMAP 账户（首次运行自动从 Thunderbird 读取服务器和用户名）；填入授权码 / 应用专用密码后才会检查
        "imap": [],
    },
    "live": {
        "models_dir": "models",     # parakeet-ja-0.6b-int8/ 与 silero_vad.onnx 所在目录
        "audio": {"source": "loopback", "device": "", "block_ms": 80},
        "vad": {"threshold": 0.4, "min_silence_ms": 350, "min_speech_ms": 200, "max_segment_s": 10},
        "asr": {"partial": True, "draft_mode": "rolling", "draft_interval_ms": 500, "draft_threads": 4,
                "final_engine": "parakeet", "final_threads": 6, "max_segment_s": 10, "context_prompt": False},
        "translate": {"mode": "dictionary", "enabled": True, "live": True, "live_min_interval_ms": 900, "live_min_new_chars": 4,
                      "context_lines": 3},
    },
    "dictionary": {"custom": []},     # 自定义词库：名称、语言对、文件路径与启用状态
    "learn": {
        "source": "",                 # 卡片来源标记，写进单词本 cards.source；留空即不标注
    },
    "clipboard": {"max": 10},      # 只保留最近 10 条（置顶的不计）
    "launcher": [                   # 主页底部的应用启动器；可放任意文件
        {"name": "文件资源管理器", "path": "%WINDIR%/explorer.exe"},
    ],
}


def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict) and k not in ("alerts",):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(str(path or "")))


class Config(QtCore.QObject):
    changed = QtCore.Signal()

    def __init__(self):
        super().__init__()
        self._lock = threading.RLock()
        self.data: dict = copy.deepcopy(DEFAULTS)
        self.load()

    def load(self):
        user = {}
        if CONFIG_PATH.exists():
            try:
                user = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            except Exception as e:  # noqa: BLE001
                print("config.json 解析失败，使用默认值：", e)
        with self._lock:
            self.data = _merge(DEFAULTS, user)
        if not CONFIG_PATH.exists():
            self.save()

    def save(self):
        with self._lock:
            text = json.dumps(self.data, ensure_ascii=False, indent=2)
        tmp = CONFIG_PATH.with_suffix(".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)

    def get(self, key: str, default=None):
        with self._lock:
            cur = self.data
            for part in key.split("."):
                if not isinstance(cur, dict) or part not in cur:
                    return default
                cur = cur[part]
            return cur

    def set(self, key: str, value, save: bool = True):
        with self._lock:
            parts = key.split(".")
            cur = self.data
            for part in parts[:-1]:
                cur = cur.setdefault(part, {})
            cur[parts[-1]] = value
        if save:
            self.save()


cfg = Config()
