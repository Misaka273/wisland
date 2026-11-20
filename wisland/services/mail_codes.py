# -*- coding: utf-8 -*-
"""本地解析验证码邮件；只提取有语义线索的短码，不读取附件或引用邮件。"""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from datetime import date
from email import policy
from email.header import decode_header
from email.parser import BytesParser
from html.parser import HTMLParser


MAX_MAIL_BYTES = 1024 * 1024
MAX_TEXT_CHARS = 128 * 1024
MAX_PARTS = 80
_KEYWORD = re.compile(
    r"(?:验证|驗證|校验|校驗|登录|登入|安全)(?:码|碼|代码|代碼)|动态码|動態碼|动态口令|動態口令|認証(?:コード|番号)|確認コード|인증\s*코드|"
    r"一次性(?:密码|密碼|代码|代碼|口令)|"
    r"\b(?:verification|security|authentication|confirmation|login|log[ -]?in|sign[ -]?in)\s+(?:code|pin)\b|"
    r"\bone[ -]?time\s+(?:password|passcode|code|pin)\b|\bOTP\b|\bpasscode\b|\byour\s+code\b",
    re.I,
)
_CONTEXT = re.compile(
    r"验证码|驗證碼|校验|校驗|验证|驗證|登录|登入|密码重置|密碼重設|認証|인증|"
    r"\b(?:verify|verification|authentication|login|log[ -]?in|sign[ -]?in|OTP|passcode)\b|"
    r"\b(?:security\s+code|password\s+reset|one[ -]?time)\b", re.I,
)
_GENERIC_CODE = re.compile(r"\b(?:code|pin)\b|代码|代碼", re.I)
_TOKEN = re.compile(r"(?<![A-Za-z0-9])(?:\d{4,8}|[A-Za-z0-9]{4,10})(?![A-Za-z0-9])")
_SPACED_DIGITS = re.compile(r"(?<![\dA-Za-z])\d(?:[ \t]\d){3,7}(?![\dA-Za-z])")
_URL = re.compile(r"(?:https?://|www\.)[^\s<>]+|(?<![\w.+-])[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}", re.I)
_DATE = re.compile(r"(?<!\d)(?:19|20|21)\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}日?(?!\d)|(?<!\d)\d{1,2}[-/]\d{1,2}[-/](?:19|20|21)\d{2}(?!\d)")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d ()-]{7,}\d(?!\w)")
_NEGATIVE_PREFIX = re.compile(
    r"(?:order|invoice|tracking|account|customer|ticket|reference|phone|telephone|mobile|fax|date|year|amount|total|"
    r"订单|訂單|运单|運單|物流|发票|發票|账号|帳號|账户|客戶|客户|编号|編號|电话|電話|手机|手機|日期|年份|金额|金額|合计|合計)"
    r"\s*(?:number|no\.?|id|号|號)?\s*[:：#=\-]?\s*$", re.I,
)
_CURRENCY_BEFORE = re.compile(r"(?:[$¥￥€£]|\b(?:USD|CNY|RMB|EUR|GBP))\s*$", re.I)
_NUMBER_SUFFIX = re.compile(r"^\s*(?:[.,]\d|元|美元|人民币|人民幣|分钟|分鐘|秒|小时|小時|天|minutes?\b|seconds?\b|hours?\b|days?\b)", re.I)
_BAD_GAP = re.compile(r"\b(?:expire[sd]?|minutes?|seconds?|hours?|order|invoice|phone|error|discount|coupon)\b|有效期|有效时长|有效時長|订单|訂單|电话|電話|金额|金額|优惠|優惠", re.I)
_OLD_PREFIX = re.compile(r"(?:old|previous|expired|旧|舊|上次|前次)\s*(?:code|验证码|驗證碼)?\s*[:：]?\s*$", re.I)
_ENDING = re.compile(r"(?:\bending(?:\s+in)?|\blast\s+(?:four|4)\s+digits|尾号|尾號|末四位)\s*[:：]?\s*$", re.I)
_REPLY = re.compile(r"^\s*(?:On\s+.+\s+wrote:|在.+(?:写道|寫道)[：:]|[-_]{2,}\s*(?:Original Message|Forwarded Message|原始邮件|原始郵件|转发邮件|轉寄郵件))", re.I)
_REPLY_SUBJECT = re.compile(r"^\s*(?:(?:re|fw|fwd|回复|回覆|转发|轉寄)\s*[:：])", re.I)
_DIRECT_GAP = re.compile(r"^[\s:：=\-\"'\[\]【】()（）]*(?:(?:is|为|為|是)[\s:：=\-\"'\[\]【】()（）]*)?$", re.I)
_LABEL_WORDS = frozenset((
    "CODE", "LOGIN", "VERIFY", "SECURITY", "SIGNIN", "YOUR", "THIS", "ONLY", "ONCE", "NEVER", "SHARE",
    "WITH", "EXPIRES", "EXPIRED", "ERROR", "FAILED", "PASSWORD", "PASSCODE", "ACCOUNT", "EMAIL", "PLEASE",
    "ENTER", "ACCESS", "DETAILS", "THANKS", "CONFIRM", "CONTINUE", "VERIFIED", "REQUIRED", "INVALID", "WELCOME",
    "TODAY", "TOMORROW", "JANUARY", "FEBRUARY", "MARCH", "APRIL", "JUNE", "JULY", "AUGUST", "OCTOBER", "NOVEMBER", "DECEMBER",
))


def _header(value) -> str:
    chunks = []
    for content, encoding in decode_header(str(value or "")):
        if isinstance(content, str):
            chunks.append(content)
            continue
        for charset in (encoding, "utf-8", "gb18030", "latin-1"):
            if not charset:
                continue
            try:
                chunks.append(content.decode(charset))
                break
            except (LookupError, UnicodeError):
                pass
    return " ".join("".join(chunks).split())[:512]


def _new_text(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if _REPLY.match(line[:512]) or line.rstrip() == "--" or line.strip().lower().startswith("sent from my "):
            break
        if not line.lstrip().startswith(">"):
            lines.append(line)
    return "\n".join(lines)[:MAX_TEXT_CHARS]


class _HTMLText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self._skip = []
        self._size = 0

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        hidden = "display:none" in attrs.get("style", "").replace(" ", "").lower() or "hidden" in attrs
        if self._skip:
            if tag not in ("br", "img", "hr", "meta", "link", "input"):
                self._skip.append(tag)
        elif tag in ("script", "style", "head", "blockquote") or hidden:
            if tag not in ("br", "img", "hr", "meta", "link", "input"):
                self._skip.append(tag)
        elif tag in ("br", "hr", "p", "div", "tr", "li", "h1", "h2", "h3", "table"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if self._skip:
            if tag in self._skip:
                position = len(self._skip) - 1 - self._skip[::-1].index(tag)
                self._skip = self._skip[:position]
        elif tag in ("p", "div", "tr", "li", "h1", "h2", "h3", "table"):
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip and self._size < MAX_TEXT_CHARS:
            value = data[:MAX_TEXT_CHARS - self._size]
            self.parts.append(value)
            self._size += len(value)


def _decoded_part(part) -> str:
    data = part.get_payload(decode=True)
    if not isinstance(data, bytes):
        value = part.get_payload()
        return value[:MAX_TEXT_CHARS] if isinstance(value, str) else ""
    for charset in (part.get_content_charset(), "utf-8", "gb18030", "latin-1"):
        if not charset:
            continue
        try:
            return data.decode(charset)[:MAX_TEXT_CHARS]
        except (LookupError, UnicodeError):
            pass
    return ""


def _bodies(message) -> tuple[str, str]:
    plain, html = [], []
    pending = [message]
    count = 0
    while pending and count < MAX_PARTS:
        part = pending.pop(0)
        count += 1
        if part.get_content_disposition() == "attachment" or part.get_filename() or part.get_content_type() == "message/rfc822":
            continue
        if part.is_multipart():
            pending[0:0] = list(part.iter_parts())[:MAX_PARTS - count]
            continue
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        content = _decoded_part(part)
        if kind == "text/plain":
            plain.append(_new_text(content))
        else:
            parser = _HTMLText()
            try:
                parser.feed(content)
                parser.close()
            except Exception:  # noqa: BLE001
                continue
            html.append(_new_text("".join(parser.parts)))
    return "\n".join(plain)[:MAX_TEXT_CHARS], "\n".join(html)[:MAX_TEXT_CHARS]


def _prepared(text: str) -> str:
    text = unicodedata.normalize("NFKC", text)
    text = text.translate({ord(char): None for char in "\u200b\u200c\u200d\ufeff"})
    text = _URL.sub(lambda match: " " * len(match[0]), text)
    text = _DATE.sub(lambda match: " " * len(match[0]), text)
    def phone(match):
        return " " * len(match[0]) if sum(char.isdigit() for char in match[0]) >= 9 else match[0]
    return _PHONE.sub(phone, text)


def _calendar_number(code: str) -> bool:
    if len(code) != 8 or not code.startswith(("19", "20", "21")):
        return False
    try:
        date(int(code[:4]), int(code[4:6]), int(code[6:]))
        return True
    except ValueError:
        return False


def _candidates(text: str, *, subject_context: bool = False) -> list[tuple[float, str]]:
    text = _prepared(text)
    strong = list(_KEYWORD.finditer(text))
    keywords = strong + (list(_GENERIC_CODE.finditer(text)) if subject_context or _CONTEXT.search(text) else [])
    by_end = sorted(keywords, key=lambda keyword: keyword.end())
    by_start = sorted(keywords, key=lambda keyword: keyword.start())
    ends, starts = [keyword.end() for keyword in by_end], [keyword.start() for keyword in by_start]
    strong_ends = [keyword.end() for keyword in strong]
    # 每行只分析一次，避免密集候选在长行中重复扫描整行。
    standalone = set()
    offset = 0
    for line in text.splitlines(keepends=True):
        value = line.strip().strip(" :：[]【】()（）\"'。.!！")
        if value:
            start = line.find(value)
            standalone.add((offset + start, offset + start + len(value)))
        offset += len(line)
    candidates = [(match, match[0]) for match in _TOKEN.finditer(text)]
    candidates += [(match, re.sub(r"\s", "", match[0])) for match in _SPACED_DIGITS.finditer(text)]
    out = []
    for match, code in candidates:
        letters_only = code.isascii() and code.isalpha()
        if letters_only and (not code.isupper() or not 4 <= len(code) <= 8 or code in _LABEL_WORDS):
            continue
        if not letters_only and (not any(char.isdigit() for char in code) or (code.isdigit() and not 4 <= len(code) <= 8)):
            continue
        before, after = text[max(0, match.start() - 50):match.start()], text[match.end():match.end() + 30]
        if (_NEGATIVE_PREFIX.search(before) or _CURRENCY_BEFORE.search(before) or _NUMBER_SUFFIX.search(after)
                or _OLD_PREFIX.search(before) or _ENDING.search(before)):
            continue
        score = -1.0
        # 只查看前 80 / 后 45 字内的关键词，不对每个候选遍历整封邮件。
        left, right = bisect_left(ends, match.start() - 80), bisect_right(ends, match.start())
        for keyword in by_end[left:right]:
            gap = text[keyword.end():match.start()]
            if gap.count("\n") <= 4 and not _BAD_GAP.search(gap):
                score = max(score, 110 - len(gap))
        left, right = bisect_left(starts, match.end()), bisect_right(starts, match.end() + 45)
        for keyword in by_start[left:right]:
            gap = text[match.end():keyword.start()]
            if gap.count("\n") <= 2 and not _BAD_GAP.search(gap):
                score = max(score, 95 - len(gap))
        # 主题写明验证用途时，允许正文单独一行的短码；不把正文普通编号当作短码。
        if subject_context and (match.start(), match.end()) in standalone:
            if not (code.isdigit() and _calendar_number(code)):
                score = max(score, 55)
        if score >= 35:
            if letters_only:
                # 纯字母短码只能紧跟明确验证码关键词，不能从独立普通单词或标签猜测。
                left = bisect_left(strong_ends, match.start() - 16)
                right = bisect_right(strong_ends, match.start())
                direct = any(_DIRECT_GAP.fullmatch(text[keyword.end():match.start()])
                             for keyword in strong[left:right])
                if score < 95 or not direct:
                    continue
            if code.isdigit() and _calendar_number(code) and score < 95:
                continue
            out.append((score, code))
    return out


def extract_verification_code(subject: str, body: str) -> str | None:
    """保守提取；没有验证码关键词或独立短码证据时返回空。"""
    subject, body = unicodedata.normalize("NFKC", _new_text(subject)), _new_text(body)
    if _REPLY_SUBJECT.match(subject):
        subject = ""                   # 回复主题里的数字通常来自历史验证码，不作为新码证据。
    context = bool(_KEYWORD.search(subject) or _CONTEXT.search(subject))
    found = [(score + 10, code) for score, code in _candidates(subject)]
    found += _candidates(body, subject_context=context)
    found.sort(key=lambda item: item[0], reverse=True)
    if not found:
        return None
    score, code = found[0]
    if any(other != code and other_score >= score - 2 for other_score, other in found[1:]):
        return None                      # 同样明确的两个不同短码不擅自择一。
    return code


def parse_verification_email(raw: bytes) -> dict | None:
    """读取当前邮件的主题和正文，不执行 HTML、不打开链接、不遍历附件。"""
    if not isinstance(raw, bytes) or not raw or len(raw) > MAX_MAIL_BYTES:
        return None
    try:
        message = BytesParser(policy=policy.default).parsebytes(raw)
        subject, sender = _header(message.get("Subject")), _header(message.get("From"))
        plain, html = _bodies(message)
        code = extract_verification_code(subject, plain)
        if code is None and html:
            code = extract_verification_code(subject, html)
        return {"code": code, "subject": subject, "sender": sender} if code else None
    except Exception:  # noqa: BLE001
        return None
