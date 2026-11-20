# -*- coding: utf-8 -*-
"""只读 IMAP 收件箱：普通未读提醒，以及新邮件中的验证码。

首次连接只记录 UID 基线。验证码按新 UID 读取，不依赖未读标记，也不把邮件设为已读。
邮件正文仅在后台解析时短暂使用，结果只保留验证码和必要的来源信息。
"""
from __future__ import annotations

import copy
import hashlib
import imaplib
import json
import re
import time
from dataclasses import dataclass, field

import psutil
from PySide6 import QtCore

from ..core.bg import run_bg, ui
from ..core.config import cfg
from .notify import thunderbird_profile
from .mail_codes import parse_verification_email


MAX_EMAIL_BYTES = 1024 * 1024
MAX_MESSAGES_PER_CHECK = 25
MAX_FETCH_ATTEMPTS = 3
MAX_CODE_AGE_S = 600


def _integer(value, default: int, lower: int, upper: int) -> int:
    try:
        return max(lower, min(upper, int(value)))
    except (TypeError, ValueError):
        return default


def _identity(account: dict) -> tuple[str, int, str]:
    return (str(account.get("host") or "").strip().casefold(),
            _integer(account.get("port") or 993, 993, 1, 65535),
            str(account.get("user") or "").strip())


def _account_token(account: dict) -> str:
    # 密码只参与内存中的快照比较，摘要不写日志或通知。
    fields = (*_identity(account), str(account.get("password") or ""))
    return hashlib.sha256(json.dumps(fields, ensure_ascii=False).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class _MailboxState:
    validity: str
    cursor: int
    unseen: frozenset[int] = frozenset()
    unseen_checked: float = 0.0
    code_uids: frozenset[int] = frozenset()
    retries: tuple[tuple[int, int], ...] = ()


@dataclass
class _CheckResult:
    account: dict
    token: str
    state: _MailboxState | None = None
    codes: list[dict] = field(default_factory=list)
    ordinary: int = 0
    error: str = ""


def _uids(data) -> set[int]:
    if not data or not isinstance(data[0], bytes):
        return set()
    return {int(value) for value in data[0].split() if value.isdigit() and int(value) > 0}


def _mailbox_info(client) -> tuple[str, int]:
    values = {}
    for key in ("UIDVALIDITY", "UIDNEXT"):
        _kind, data = client.response(key)
        if data:
            value = next((str(int(part)) for part in data if isinstance(part, bytes) and part.isdigit()), None)
            if value:
                values[key] = value
    if len(values) != 2:
        kind, data = client.status("INBOX", "(UIDVALIDITY UIDNEXT)")
        if kind == "OK":
            raw = b" ".join(part for part in (data or []) if isinstance(part, bytes))
            for key in ("UIDVALIDITY", "UIDNEXT"):
                match = re.search(rb"\b" + key.encode("ascii") + rb"\s+(\d+)", raw, re.I)
                if match:
                    values[key] = match[1].decode("ascii")
    if len(values) != 2 or int(values["UIDNEXT"]) < 1 or int(values["UIDVALIDITY"]) < 1:
        raise RuntimeError("收件箱未提供有效的 UID 状态")
    return values["UIDVALIDITY"], int(values["UIDNEXT"])


def _connect(account: dict):
    host, port, user = _identity(account)
    client = imaplib.IMAP4_SSL(host, port, timeout=20)
    try:
        kind, _data = client.login(user, str(account["password"]))
        if kind != "OK":
            raise RuntimeError("邮箱登录失败")
        # 部分服务商要求先发送客户端 ID；不支持时仍可继续标准 IMAP 会话。
        try:
            imaplib.Commands.setdefault("ID", ("AUTH", "SELECTED", "NONAUTH"))
            client._simple_command("ID", '("name" "wisland" "version" "1.0")')
        except Exception:  # noqa: BLE001
            pass
        kind, _data = client.select("INBOX", readonly=True)
        if kind != "OK":
            raise RuntimeError("收件箱只读选择失败")
        return client
    except Exception:
        try:
            client.logout()
        except Exception:  # noqa: BLE001
            pass
        raise


def _read_code(client, uid: int, account: dict, validity: str, now: float) -> dict | None:
    kind, data = client.uid("fetch", str(uid), f"(UID INTERNALDATE BODY.PEEK[]<0.{MAX_EMAIL_BYTES}>)")
    if kind != "OK":
        raise RuntimeError("新邮件读取失败")
    literal = next((part for part in (data or []) if isinstance(part, tuple) and len(part) >= 2
                    and isinstance(part[0], bytes) and isinstance(part[1], bytes)), None)
    if literal is None:
        raise RuntimeError("新邮件没有可读取正文")
    raw = literal[1]
    # 服务器可以把 INTERNALDATE 放在正文 literal 之后，元数据需按完整 FETCH 响应收集。
    metadata = b" ".join(part[0] if isinstance(part, tuple) else part for part in (data or [])
                         if isinstance(part, bytes) or (isinstance(part, tuple) and part and isinstance(part[0], bytes)))
    received = now
    try:
        parsed = imaplib.Internaldate2tuple(metadata)
        if parsed is not None:
            received = min(now, time.mktime(parsed))
    except (ValueError, KeyError, OverflowError, OSError):
        pass
    if now - received >= MAX_CODE_AGE_S or len(raw) > MAX_EMAIL_BYTES:
        return None
    extracted = parse_verification_email(raw)
    if not extracted:
        return None
    mailbox = hashlib.sha256("\0".join(map(str, _identity(account))).encode("utf-8")).hexdigest()[:20]
    return {**extracted, "account": _identity(account)[2], "time": now,
            "expires_at": received + MAX_CODE_AGE_S, "id": f"{mailbox}:{validity}:{uid}"}


def thunderbird_accounts() -> list[dict]:
    prof = thunderbird_profile()
    if not prof:
        return []
    try:
        text = (prof / "prefs.js").read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return []
    servers: dict[str, dict] = {}
    for m in re.finditer(r'user_pref\("mail\.server\.(server\d+)\.(hostname|port|type|userName)",\s*"?([^")]*)"?\);', text):
        servers.setdefault(m.group(1), {})[m.group(2)] = m.group(3)
    out = []
    for s in servers.values():
        if s.get("type") == "imap" and s.get("hostname") and s.get("userName"):
            out.append({"host": s["hostname"], "port": int(s.get("port") or 993), "user": s["userName"],
                        "password": "", "enabled": True})
    return out


def thunderbird_running() -> bool:
    for p in psutil.process_iter(["name"]):
        if (p.info["name"] or "").lower() == "thunderbird.exe":
            return True
    return False


class MailCheckService(QtCore.QObject):
    new_mail = QtCore.Signal(str, int)        # 账户, 新邮件数
    verification_code = QtCore.Signal(dict)  # 验证码与来源，不含邮件正文或授权码

    def __init__(self, parent=None):
        super().__init__(parent)
        ui(lambda: None)
        self._states: dict[tuple, _MailboxState] = {}
        self._last_errors: dict[tuple, str] = {}
        self._busy_generation = None
        self._generation = 0
        self._running = False
        self._timer = QtCore.QTimer(self)
        self._timer.timeout.connect(self.check)

    def start(self):
        self.stop()
        if not cfg.get("mail.imap"):
            accts = thunderbird_accounts()
            if accts:
                cfg.set("mail.imap", accts)
        self._running = True
        active = {_identity(account) for account in self._accounts()}
        self._states = {key: value for key, value in self._states.items() if key in active}
        sec = self._interval()
        self._timer.start(sec * 1000)
        generation = self._generation
        QtCore.QTimer.singleShot(1000, lambda: self.check() if self._current(generation) else None)

    def stop(self):
        self._running = False
        self._generation += 1
        self._timer.stop()

    def _current(self, generation):
        return self._running and generation == self._generation

    @staticmethod
    def _interval():
        if cfg.get("mail.verification.enabled", True):
            return _integer(cfg.get("mail.verification.poll_interval_s", 15), 15, 5, 300)
        return _integer(cfg.get("mail.interval_s", 120), 120, 30, 3600)

    def _accounts(self) -> list[dict]:
        configured = cfg.get("mail.imap") or []
        out, seen = [], set()
        for account in configured if isinstance(configured, list) else []:
            if not isinstance(account, dict) or not account.get("enabled", True) or not account.get("password"):
                continue
            key = _identity(account)
            if not key[0] or not key[2] or key in seen:
                continue
            seen.add(key)
            out.append(copy.deepcopy(account))
        return out

    def check(self):
        if not self._running:
            return
        generation = self._generation
        accounts = self._accounts()
        if self._busy_generation == generation or not accounts:
            return
        self._busy_generation = generation
        states = dict(self._states)
        enabled = bool(cfg.get("mail.verification.enabled", True))
        ordinary_interval = _integer(cfg.get("mail.interval_s", 120), 120, 30, 3600)
        run_bg(self._check_all, accounts, states, enabled, ordinary_interval, generation,
               on_done=lambda result: self._done(generation, result),
               on_error=lambda _error: self._failed(generation))

    def _failed(self, generation):
        if self._busy_generation == generation:
            self._busy_generation = None

    @staticmethod
    def _unseen(a: dict) -> set:
        # 保留原只查未读接口，外部兼容调用同样使用只读会话。
        m = _connect(a)
        try:
            typ, data = m.uid("search", None, "UNSEEN")
            return {str(uid).encode("ascii") for uid in _uids(data)} if typ == "OK" else set()
        finally:
            try:
                m.logout()
            except Exception:  # noqa: BLE001
                pass

    def _check_all(self, accounts, states, enabled, ordinary_interval, generation):
        out = []
        for account in accounts:
            if not self._current(generation):
                break
            result = _CheckResult(account, _account_token(account))
            try:
                self._check_account(result, states.get(_identity(account)), enabled, ordinary_interval, generation)
            except Exception as error:  # noqa: BLE001
                # 服务端错误可能回显账户或邮件，不能把原始异常写进日志。
                result.error = type(error).__name__
            out.append(result)
        return out

    def _check_account(self, result, previous, enabled, ordinary_interval, generation):
        account = result.account
        client = _connect(account)
        try:
            validity, next_uid = _mailbox_info(client)
            first = previous is None or previous.validity != validity
            now, monotonic = time.time(), time.monotonic()
            state = previous if not first else _MailboxState(validity, next_uid - 1)
            unseen, checked = state.unseen, state.unseen_checked
            do_unseen = first or monotonic - checked >= ordinary_interval
            if do_unseen:
                kind, data = client.uid("search", None, "UNSEEN")
                if kind != "OK":
                    raise RuntimeError("未读邮件查询失败")
                unseen, checked = frozenset(_uids(data)), monotonic
            # 新连接和 UIDVALIDITY 改变仅记录基线，不抓取历史验证码。
            if first:
                result.state = _MailboxState(validity, next_uid - 1, unseen, checked)
                return
            retries = dict(state.retries) if enabled else {}
            code_uids = set(state.code_uids)
            upper_uid = max(state.cursor, next_uid - 1)
            new_uids = set()
            if enabled and next_uid - 1 > state.cursor:
                kind, data = client.uid("search", None, "UID", f"{state.cursor + 1}:{next_uid - 1}")
                if kind != "OK":
                    raise RuntimeError("新邮件查询失败")
                new_uids.update(uid for uid in _uids(data) if state.cursor < uid < next_uid)
            # 每轮按 UID 处理有限批次，游标只越过已检查的邮件，剩余新信留到下一轮。
            work = sorted(set(retries) | new_uids)[:MAX_MESSAGES_PER_CHECK]
            for uid in work:
                if not self._current(generation):
                    return
                try:
                    code = _read_code(client, uid, account, validity, now)
                    retries.pop(uid, None)
                    if code:
                        result.codes.append(code)
                        code_uids.add(uid)
                except Exception:  # noqa: BLE001
                    attempts = retries.get(uid, 0) + 1
                    if attempts < MAX_FETCH_ATTEMPTS:
                        retries[uid] = attempts
                    else:
                        retries.pop(uid, None)
            retries = dict(sorted(retries.items())[:MAX_MESSAGES_PER_CHECK])
            code_uids = set(sorted(code_uids, reverse=True)[:512])
            processed_new = new_uids.intersection(work)
            if not enabled or processed_new == new_uids:
                last_uid = upper_uid
            else:
                last_uid = max(processed_new, default=state.cursor)
            if do_unseen:
                # 未抓取的新信尚不能判定是否验证码，不提前为其发送普通重复提醒。
                if enabled:
                    unseen = frozenset(uid for uid in unseen if uid <= last_uid and uid not in retries)
                result.ordinary = len(set(unseen) - set(state.unseen) - code_uids)
            else:
                # 未读数可能很久才检查一次；已提醒的码先并入已知集合，短期 UID 缓存淘汰后也不重复普通提醒。
                unseen = frozenset(set(unseen) | code_uids)
            result.state = _MailboxState(validity, last_uid, unseen, checked,
                                         frozenset(code_uids), tuple(retries.items()))
        finally:
            try:
                client.logout()
            except Exception:  # noqa: BLE001
                pass

    def _done(self, generation, results):
        self._failed(generation)
        if not self._current(generation):
            return
        current = {_identity(account): _account_token(account) for account in self._accounts()}
        tb = thunderbird_running()
        for result in results:
            key = _identity(result.account)
            if not self._current(generation) or current.get(key) != result.token:
                continue
            if result.error:
                if self._last_errors.get(key) != result.error:
                    print(f"IMAP 检查失败：{result.error}（请检查网络与邮箱授权码）")
                self._last_errors[key] = result.error
                continue
            self._last_errors.pop(key, None)
            if result.state is None:
                continue
            self._states[key] = result.state
            for code in result.codes:
                if self._current(generation) and code["expires_at"] > time.time():
                    self.verification_code.emit(code)
            if result.ordinary and not tb and self._current(generation):
                self.new_mail.emit(key[2], result.ordinary)
