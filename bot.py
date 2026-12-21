#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# مشتی بات (MashtiBot) — free software under GPL-3.0. See LICENSE.
"""
مشتی بات ۲ — ربات فروش اشتراک + پلتفرم ربات‌ساز (BUILDER_MODE=1):
کاربر توکن BotFather خودش را می‌دهد و ربات فروش آماده‌اش را تحویل
می‌گیرد؛ هر ربات ساخته‌شده دیتابیس و ادمین جدا دارد و مدیر اجرا
همه را نوبتی در همان چرخه کرون پول می‌کند.

Python 3 standard library only. No public HTTPS domain is required:
the bot uses Telegram long-polling, either continuously or in
`--cron` cycles suitable for shared cPanel hosting. v3.1.0 speed
mode: four staggered 12-second cron cycles per minute (sleep
0/15/30/45) give near-continuous polling on shared hosting.

First install needs only a bot token + admin id in `.env`; after
that EVERYTHING (brand, panels incl. credentials, cards, gateways,
plans, texts, system) is configurable from the in-bot admin panel.
Secrets entered in-bot are stored in SQLite, shown masked, never
logged/audited, and the admin message carrying them is deleted.
`.env` values remain a fallback. Never hard-code real credentials.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import math
import os
import re
import secrets
import sqlite3
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl  # POSIX only; used for the cron lock file.
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None

GB = 1024 ** 3
DAY = 86400

# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------

def now_ts() -> int:
    return int(time.time())


_LOG_STATE = {"last": "", "count": 0, "at": 0}


def log_line(message):
    """Timestamped stderr log with repeat suppression: the same error
    every cron minute must not grow bot.log unboundedly (live host had
    25 lines of repeated 401/timeout). Repeats within 10 minutes are
    counted and summarized once."""
    text = re.sub(r"\d{5,}:[A-Za-z0-9_-]{20,}", "••••", str(message))[:400]
    now = now_ts()
    if text == _LOG_STATE["last"] and now - _LOG_STATE["at"] < 600:
        _LOG_STATE["count"] += 1
        return
    stamp = datetime.fromtimestamp(now + 12600, timezone.utc).strftime(
        "%Y-%m-%d %H:%M:%S")
    suffix = (f" (×{_LOG_STATE['count'] + 1} در ۱۰ دقیقه اخیر)"
              if _LOG_STATE["count"] else "")
    print(f"[{stamp} تهران] {text}{suffix}", file=sys.stderr, flush=True)
    _LOG_STATE.update(last=text, count=0, at=now)


def rotate_log(max_bytes=262144):
    """Cap bot.log next to the DB / cwd: keep one .1 generation."""
    for candidate in {Path("bot.log")}:
        try:
            if candidate.exists() and candidate.stat().st_size > max_bytes:
                candidate.replace(candidate.with_suffix(".log.1"))
        except OSError:
            pass


CRON_SECONDS_DEFAULT = 55
CRON_SECONDS_MIN = 1
CRON_SECONDS_MAX = 58  # a cron cycle must end inside its minute


def resolve_cron_seconds(value=None, env_value=None) -> int:
    """Cycle length: CLI --cron-seconds > CRON_CYCLE_SECONDS > 55.

    Invalid values fall back to the default; valid ones are clamped
    to [1, 58] so a cycle can never overrun its cron minute and
    collide with the next staggered run.
    """
    for candidate in (value, env_value):
        if candidate is None or str(candidate).strip() == "":
            continue
        try:
            seconds = int(float(str(candidate).strip()))
        except (TypeError, ValueError):
            continue
        return max(CRON_SECONDS_MIN, min(CRON_SECONDS_MAX, seconds))
    return CRON_SECONDS_DEFAULT


def adaptive_poll_timeout(remaining, bots=1) -> int:
    """Long-poll seconds fitting the remaining cycle budget.

    Single bot: up to 10s (a message arriving mid-poll is answered
    instantly). Several bots share the budget so no tenant starves
    the builder or the others.
    """
    remaining = float(remaining or 0)
    if remaining <= 1.2:
        return 0
    bots = max(1, int(bots or 1))
    if bots == 1:
        return max(1, min(10, int(remaining - 1)))
    return max(0, min(2, int(remaining / bots)))


def esc(text) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def fmt_toman(amount: int) -> str:
    return fa_num(f"{int(amount):,}") + " تومان"


def fmt_gb(num_bytes) -> str:
    try:
        value = float(num_bytes) / GB
    except (TypeError, ValueError):
        return "—"
    if value >= 100:
        return fa_num(f"{value:.0f}") + " گیگ"
    if value >= 10:
        return fa_num(f"{value:.1f}") + " گیگ"
    return fa_num(f"{value:.2f}") + " گیگ"


FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")


def fa_num(value) -> str:
    """Persian-digit rendering for admin dashboards (numbers only)."""
    return str(value).translate(FA_DIGITS)


# --- bidi (RTL/LTR) helpers, v3.5.1 -------------------------------------
# Telegram decides a paragraph's direction from its first strong
# character; Persian lines starting with an emoji, a Latin brand or a
# number render scrambled. RLM pins the line RTL, and Unicode isolates
# keep Latin runs (brand, panel names, URLs, @usernames) in place.
RLM = "\u200f"          # RIGHT-TO-LEFT MARK
LRM = "\u200e"          # LEFT-TO-RIGHT MARK
FSI = "\u2068"          # FIRST STRONG ISOLATE
PDI = "\u2069"          # POP DIRECTIONAL ISOLATE
_FA_RE = re.compile(r"[\u0600-\u06ff]")
_LATIN_RUN_RE = re.compile(
    r"https?://[^\s<>]+|@[A-Za-z0-9_]{3,}"
    r"|[A-Za-z][A-Za-z0-9]*(?:[ ._/\-][A-Za-z0-9]+)*")
_TAG_RE = re.compile(r"(<[^>]+>)")


def isolate_ltr(text) -> str:
    """Wrap a Latin run in Unicode isolates so it cannot scramble the
    Persian around it. Persian-only text is returned unchanged."""
    text = str(text if text is not None else "")
    if not re.search(r"[A-Za-z@]", text) or FSI in text:
        return text
    return f"{FSI}{text}{PDI}"


def rtl_line(text) -> str:
    """Pin one line RTL when it contains Persian."""
    text = str(text if text is not None else "")
    if _FA_RE.search(text) and not text.startswith(RLM):
        return RLM + text
    return text


def _bidi_segment(segment: str) -> str:
    """Isolate Latin runs + Persian digits inside one non-tag text
    segment that contains Persian. Long digit runs (card/phone/ids)
    and #order numbers keep Latin digits for copy/paste."""
    if not _FA_RE.search(segment):
        return segment

    def num_sub(m):
        digits = m.group(0)
        if len(re.sub(r"\D", "", digits)) >= 10:
            return digits
        return fa_num(digits)
    segment = re.sub(r"(?<![#@\w/.:\-])\d[\d,]*(?:\.\d+)?(?![\w/])",
                     num_sub, segment)
    return _LATIN_RUN_RE.sub(
        lambda m: m.group(0) if FSI in m.group(0)
        else f"{FSI}{m.group(0)}{PDI}", segment)


def bidi_normalize(text) -> str:
    """Make every outgoing Persian message render correctly in
    Telegram: RLM at each Persian line start, Latin runs isolated,
    standalone numbers in Persian digits. HTML tags and <code>/<pre>
    content (links, card numbers, configs) are left untouched."""
    text = str(text if text is not None else "")
    if not _FA_RE.search(text):
        return text
    parts, depth = [], 0
    for part in _TAG_RE.split(text):
        if part.startswith("<") and part.endswith(">"):
            tag = part[1:].lstrip("/").split()[0].rstrip(">").lower() \
                if len(part) > 2 else ""
            if tag in ("code", "pre"):
                depth += -1 if part.startswith("</") else 1
                depth = max(0, depth)
            parts.append(part)
        elif depth:
            parts.append(part)
        else:
            parts.append(_bidi_segment(part))
    lines = []
    for line in "".join(parts).split("\n"):
        lines.append(rtl_line(line) if line.strip() else line)
    return "\n".join(lines)


def panel_display_name(name, ptype) -> str:
    """«ردوکس» not «ردوکس (ردوکس (Redox))»: append the type label only
    when the admin's panel name does not already say it."""
    name = str(name or "").strip()
    label = panel_drivers.panel_type_label(ptype)
    fa_label = re.sub(r"\s*\([^)]*\)\s*$", "", label).strip()
    low = name.lower()
    if (not name or fa_label in name or (ptype or "").lower() in low
            or label.lower() in low):
        return name or label
    return f"{name} ({label})"


EN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def normalize_digits(text) -> str:
    """Persian/Arabic digits -> Latin, so numeric input typed with a
    Persian keyboard (۵۰۰۰۰) parses instead of silently becoming 0."""
    return str(text if text is not None else "").translate(EN_DIGITS)


def digits_only(text) -> str:
    return re.sub(r"\D", "", normalize_digits(text))


def parse_amount(value, kind="number") -> float:
    """Parse an admin-typed amount with optional Persian/English unit.

    «10 گیگ», «۱۰ گیگابایت», «30 روز», «1 ماه», «50000 تومان»,
    «50 هزار تومان», «2 دستگاه», «2 دلار» all parse. Before v3.6.3
    the plan form did float('10 گیگ') and showed the raw English
    ValueError to the admin (seen live on Hero vpn). Raises
    ValueError with a Persian message when no number is present."""
    text = normalize_digits(value).strip().lower()
    text = text.replace("٬", "").replace(",", "").replace("‌", " ")
    text = text.replace("٫", ".")
    mult = 1.0
    if kind == "gb" and re.search(r"مگ|mb|megabyte", text):
        mult = 1.0 / 1024
    elif kind == "days":
        if re.search(r"ماه|month", text):
            mult = 30.0
        elif re.search(r"هفته|week", text):
            mult = 7.0
    elif kind == "price":
        if "میلیون" in text:
            mult = 1_000_000.0
        elif "هزار" in text:
            mult = 1_000.0
        elif re.search(r"ریال|rial", text):
            mult = 0.1
    m = re.search(r"-?\d+(?:\.\d+)?", text)
    if not m:
        raise ValueError("عدد معتبر پیدا نشد؛ مثال: 10 گیگ یا 30 روز "
                         "یا 50000 تومان")
    return float(m.group(0)) * mult


def jalali_date(ts=None) -> str:
    """Gregorian timestamp -> Jalali YYYY/MM/DD (Tehran date, pure math)."""
    dt = datetime.fromtimestamp(
        (now_ts() if ts is None else ts) + 12600, tz=timezone.utc)
    gy, gm, gd = dt.year, dt.month, dt.day
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy, gy = 979, gy - 1600
    else:
        jy, gy = 0, gy - 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (365 * gy + (gy2 + 3) // 4 - (gy2 + 99) // 100
            + (gy2 + 399) // 400 - 80 + gd + g_d_m[gm - 1])
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm, jd = 1 + days // 31, 1 + days % 31
    else:
        jm, jd = 7 + (days - 186) // 30, 1 + (days - 186) % 30
    return f"{jy:04d}/{jm:02d}/{jd:02d}"


def tehran_day_start(ts=None) -> int:
    ts = now_ts() if ts is None else ts
    return ((ts + 12600) // DAY) * DAY - 12600


ADMIN_PAGE_SIZE = 8


def paginate(items, page, size=ADMIN_PAGE_SIZE):
    """(page_items, page, pages) with page clamped into range."""
    items = list(items)
    pages = max(1, (len(items) + size - 1) // size)
    page = max(0, min(int(page or 0), pages - 1))
    return items[page * size:(page + 1) * size], page, pages


def pager_row(prefix, page, pages):
    """Prev/next row for admin lists, or None when a single page."""
    if pages <= 1:
        return None
    row = []
    if page > 0:
        row.append(("◀️ قبلی", f"{prefix}:{page - 1}"))
    row.append((f"صفحه {fa_num(page + 1)}/{fa_num(pages)}",
                f"{prefix}:{page}"))
    if page < pages - 1:
        row.append(("بعدی ▶️", f"{prefix}:{page + 1}"))
    return row


def parse_expire(value) -> int | None:
    """Normalize a panel `expire` value to a unix timestamp (seconds).

    PasarGuard/Marzban-family panels have used unix seconds, unix
    milliseconds and ISO-8601 strings across versions, so be liberal
    in what we accept. Returns None for "no expiry".
    """
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)):
        v = int(value)
        if v > 10_000_000_000:  # milliseconds
            v //= 1000
        return v or None
    text = str(value).strip()
    if text.isdigit():
        return parse_expire(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def format_expire_for_panel(ts: int, fmt: str):
    """Render an expiry timestamp in the format the panel expects."""
    if fmt == "iso":
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
    if fmt == "ms":
        return int(ts) * 1000
    return int(ts)  # "unix" (default, per PasarGuard v5 SDK helpers)


def discounted(price: int, percent: int) -> int:
    percent = max(0, min(100, int(percent or 0)))
    return int(round(price * (100 - percent) / 100))


def parse_gb_input(text):
    """Customer GB input -> float or None. Persian/Arabic digits,
    decimal comma / Persian decimal separator and a trailing
    گیگ/GB are all accepted («۲٫۵», «2,5», «10 گیگ»)."""
    cleaned = normalize_digits(text).strip().lower()
    cleaned = cleaned.replace("٫", ".").replace(",", ".")
    cleaned = re.sub(r"(گیگ|gb|g)\s*$", "", cleaned).strip()
    if not re.fullmatch(r"\d+(\.\d+)?", cleaned):
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


def round_up_price(price, step):
    """Round a Toman price UP to the nearest step (0/1 = no rounding)."""
    price = int(round(price))
    step = int(step or 0)
    if step <= 1 or price <= 0:
        return price
    return int(math.ceil(price / step) * step)


def usage_bar(used_bytes, limit_bytes, width=10):
    """▓░ usage bar + percent; '' when the limit is unknown."""
    try:
        used, limit = float(used_bytes or 0), float(limit_bytes or 0)
    except (TypeError, ValueError):
        return ""
    if limit <= 0:
        return ""
    ratio = max(0.0, min(1.0, used / limit))
    filled = int(round(ratio * width))
    return "▓" * filled + "░" * (width - filled) + \
        f" {int(round(ratio * 100))}٪"


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

def load_dotenv(path: Path) -> None:
    """Minimal .env loader; real environment variables win."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass
class Config:
    bot_token: str = ""
    panel_base_url: str = ""
    panel_username: str = ""
    panel_password: str = ""
    panel_group_ids: list = field(default_factory=list)
    panel_group_name: str = "Default"
    panel_ca_file: str = ""
    panel_expire_format: str = "unix"
    admin_ids: set = field(default_factory=set)
    admin_ids_ordered: list = field(default_factory=list)
    db_path: str = "mashti_bot.db"
    brand: str = "فروشگاه اشتراک"
    builder_mode: bool = False
    tenants_dir: str = "tenants"
    cron_cycle_seconds: int = CRON_SECONDS_DEFAULT
    sms_webhook_secret: str = ""  # optional .env fallback; admin panel wins

    @classmethod
    def from_env(cls) -> "Config":
        def ids(name):
            out = []
            for part in re.split(r"[,\s]+", os.environ.get(name, "").strip()):
                if part.isdigit():
                    out.append(int(part))
            return out

        return cls(
            bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            panel_base_url=os.environ.get("PASARGUARD_BASE_URL", "").strip().rstrip("/"),
            panel_username=os.environ.get("PASARGUARD_ADMIN_USERNAME", "").strip(),
            panel_password=os.environ.get("PASARGUARD_ADMIN_PASSWORD", ""),
            panel_group_ids=ids("PASARGUARD_GROUP_IDS"),
            panel_group_name=os.environ.get("PASARGUARD_GROUP_NAME", "Default").strip() or "Default",
            panel_ca_file=os.environ.get("PASARGUARD_CA_FILE", "").strip(),
            panel_expire_format=os.environ.get("PASARGUARD_EXPIRE_FORMAT", "unix").strip().lower(),
            admin_ids=set(ids("ADMIN_TELEGRAM_IDS")),
            admin_ids_ordered=ids("ADMIN_TELEGRAM_IDS"),
            db_path=os.environ.get("DB_PATH", "mashti_bot.db").strip() or "mashti_bot.db",
            brand=os.environ.get("BRAND_NAME", "فروشگاه اشتراک").strip() or "فروشگاه اشتراک",
            builder_mode=os.environ.get("BUILDER_MODE", "").strip().lower()
            in ("1", "true", "yes", "on"),
            tenants_dir=os.environ.get("TENANTS_DIR", "tenants").strip() or "tenants",
            cron_cycle_seconds=resolve_cron_seconds(
                env_value=os.environ.get("CRON_CYCLE_SECONDS")),
            sms_webhook_secret=os.environ.get(
                "SMS_WEBHOOK_SECRET", "").strip(),
        )

    def missing(self) -> list:
        out = []
        if not self.bot_token:
            out.append("TELEGRAM_BOT_TOKEN")
        if not self.panel_base_url:
            out.append("PASARGUARD_BASE_URL")
        if not self.panel_username:
            out.append("PASARGUARD_ADMIN_USERNAME")
        if not self.panel_password:
            out.append("PASARGUARD_ADMIN_PASSWORD")
        # ADMIN_TELEGRAM_IDS is optional since v3.6.0: on a fresh
        # install the BotFather token owner claims ownership with
        # the first private /start (or /claim CODE when a setup
        # code was generated).  .env ids stay a bootstrap fallback.
        return out


# ---------------------------------------------------------------------------
# HTTP transport (injectable for tests)
# ---------------------------------------------------------------------------

class HttpError(Exception):
    def __init__(self, status, body=""):
        super().__init__(f"HTTP {status}: {str(body)[:300]}")
        self.status = status
        self.body = body


def urllib_transport(method, url, headers=None, json_body=None, form_body=None,
                     timeout=30, ssl_context=None):
    """Default transport. Returns (status, parsed_json_or_text)."""
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            raw = resp.read().decode("utf-8", "replace")
            return resp.status, (json.loads(raw) if raw.strip() else {})
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


# ---------------------------------------------------------------------------
# Telegram client
# ---------------------------------------------------------------------------

class Telegram:
    def __init__(self, token, transport=None):
        self.token = token
        self.transport = transport or urllib_transport
        self.base = f"https://api.telegram.org/bot{token}"
        # (chat_id, message_id) of the inline message whose button was
        # just pressed; the next screen edits it instead of flooding
        # the chat with a new message per tap (v3.0.0).
        self._nav_edit = None

    def call(self, method, timeout=30, **params):
        params = {k: v for k, v in params.items() if v is not None}
        status, body = self.transport(
            "POST", f"{self.base}/{method}", json_body=params, timeout=timeout)
        if status != 200 or not isinstance(body, dict) or not body.get("ok"):
            raise HttpError(status, body)
        return body.get("result")

    def send_message(self, chat_id, text, reply_markup=None):
        text = bidi_normalize(text)
        # Inline navigation: edit the tapped message in place.
        nav = self._nav_edit
        if nav and nav[0] == chat_id:
            self._nav_edit = None  # only the tapped chat consumes it
        if nav and nav[0] == chat_id and len(text) <= 4096 and \
                isinstance(reply_markup, dict) and \
                "inline_keyboard" in reply_markup:
            try:
                return self.call(
                    "editMessageText", chat_id=chat_id, message_id=nav[1],
                    text=text, parse_mode="HTML",
                    reply_markup=reply_markup,
                    disable_web_page_preview=True)
            except Exception as e:
                if "not modified" in str(e):
                    return {"message_id": nav[1]}
                # fall through to a fresh message
        if len(text) > 4096:  # Telegram hard limit; split, markup last
            chunks, rest = [], text
            while len(rest) > 4096:
                cut = rest.rfind("\n", 0, 4096)
                if cut < 2000:
                    cut = 4096
                chunks.append(rest[:cut])
                rest = rest[cut:].lstrip("\n")
            chunks.append(rest)
            result = None
            for i, chunk in enumerate(chunks):
                result = self.call(
                    "sendMessage", chat_id=chat_id, text=chunk,
                    parse_mode="HTML",
                    reply_markup=reply_markup if i == len(chunks) - 1 else None,
                    disable_web_page_preview=True)
            return result
        return self.call("sendMessage", chat_id=chat_id, text=text,
                         parse_mode="HTML", reply_markup=reply_markup,
                         disable_web_page_preview=True)

    def send_chat_action(self, chat_id, action="typing"):
        try:
            return self.call("sendChatAction", chat_id=chat_id, action=action)
        except Exception:
            return None

    def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
        self._nav_edit = None  # media breaks the edit-in-place chain
        return self.call("sendPhoto", chat_id=chat_id, photo=photo,
                         caption=bidi_normalize(caption or "")[:1024] or None,
                         parse_mode="HTML", reply_markup=reply_markup)

    def send_sticker(self, chat_id, sticker):
        return self.call("sendSticker", chat_id=chat_id, sticker=sticker)

    def send_animation(self, chat_id, animation, caption=None):
        return self.call("sendAnimation", chat_id=chat_id,
                         animation=animation,
                         caption=bidi_normalize(caption) if caption else caption,
                         parse_mode="HTML")

    def get_file(self, file_id):
        return self.call("getFile", file_id=file_id)

    def delete_message(self, chat_id, message_id):
        try:
            return self.call("deleteMessage", chat_id=chat_id,
                             message_id=message_id)
        except Exception:
            return None

    def answer_callback(self, callback_id, text=None):
        try:
            self.call("answerCallbackQuery", callback_query_id=callback_id, text=text)
        except Exception:
            pass  # a stale callback must never break update handling

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        try:
            return self.call("editMessageText", chat_id=chat_id,
                             message_id=message_id, text=str(text)[:4096],
                             parse_mode="HTML", reply_markup=reply_markup,
                             disable_web_page_preview=True)
        except Exception as e:
            if "not modified" in str(e):
                return {"message_id": message_id}
            return self.send_message(chat_id, text, reply_markup)

    def get_updates(self, offset, timeout, deadline=None):
        # Cap the long-poll: on flaky shared hosting a 25s poll mostly
        # becomes a timeout; short polls + retry lose no updates
        # (offset only advances after handling). In a short staggered
        # cycle the socket timeout and retries are also capped by the
        # cycle deadline so one flaky request cannot eat the slot.
        timeout = max(0, min(int(timeout or 0), 10))

        def budget():
            if deadline is None:
                return None
            return deadline - time.monotonic()

        last_error = None
        for attempt in range(3):
            left = budget()
            if left is not None and left <= 0.3 and attempt:
                break
            poll = timeout
            if left is not None:
                poll = max(0, min(poll, int(left - 1))) if left > 1.2 else 0
            socket_timeout = poll + 10
            if left is not None:
                socket_timeout = max(2, min(socket_timeout, left + 2))
            try:
                status, body = self.transport(
                    "POST", f"{self.base}/getUpdates",
                    json_body={"offset": offset, "timeout": poll,
                               "limit": 100,
                               "allowed_updates": ["message",
                                                   "callback_query"]},
                    timeout=socket_timeout)
            except (OSError, TimeoutError) as e:  # network/timeout
                last_error = e
                left = budget()
                if attempt < 2 and (left is None or left > 2.5):
                    backoff = 1 + attempt  # 1s, 2s
                    if left is not None:
                        backoff = min(backoff, max(0.2, left - 2))
                    time.sleep(backoff)
                    continue
                raise
            if status == 200 and isinstance(body, dict) and body.get("ok"):
                return body.get("result") or []
            if status in (429, 500, 502, 503) and attempt < 2:
                retry_after = 2
                if isinstance(body, dict):
                    retry_after = min(5, int(
                        (body.get("parameters") or {}).get(
                            "retry_after", 2) or 2))
                left = budget()
                if left is not None and left <= retry_after + 1:
                    raise HttpError(status, body)
                time.sleep(retry_after)
                continue
            raise HttpError(status, body)  # 401/409 etc: caller decides
        raise last_error or HttpError(0, "getUpdates failed")

    def _send_file_bytes(self, method, field, chat_id, filename, data,
                         caption=None, reply_markup=None):
        caption = bidi_normalize(caption) if caption else caption
        boundary = "----gn" + secrets.token_hex(8)
        parts = [f"--{boundary}\r\nContent-Disposition: form-data; "
                 f'name="chat_id"\r\n\r\n{chat_id}\r\n']
        if caption:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="caption"\r\n\r\n{caption}\r\n')
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="parse_mode"\r\n\r\nHTML\r\n')
        if reply_markup:
            parts.append(f"--{boundary}\r\nContent-Disposition: form-data; "
                         f'name="reply_markup"\r\n\r\n{json.dumps(reply_markup)}\r\n')
        head = "".join(parts).encode() + (
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f'name="{field}"; filename="{filename}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n").encode()
        body = head + data + f"\r\n--{boundary}--\r\n".encode()
        req = urllib.request.Request(
            f"{self.base}/{method}", data=body, method="POST",
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            payload = json.loads(resp.read().decode("utf-8", "replace"))
        if not payload.get("ok"):
            raise HttpError(200, payload)
        return payload.get("result")

    def send_document_bytes(self, chat_id, filename, data, caption=None):
        return self._send_file_bytes("sendDocument", "document", chat_id,
                                     filename, data, caption)

    def send_photo_bytes(self, chat_id, filename, data, caption=None,
                         reply_markup=None):
        return self._send_file_bytes("sendPhoto", "photo", chat_id,
                                     filename, data, caption, reply_markup)

    def edit_caption(self, chat_id, message_id, caption,
                     reply_markup=None):
        try:
            return self.call("editMessageCaption", chat_id=chat_id,
                             message_id=message_id,
                             caption=bidi_normalize(caption)[:1024],
                             parse_mode="HTML",
                             reply_markup=reply_markup)
        except Exception as e:
            if "not modified" in str(e):
                return {"message_id": message_id}
            raise

    def get_chat(self, chat_id):
        return self.call("getChat", chat_id=chat_id)

    def get_chat_member(self, chat_id, user_id):
        return self.call("getChatMember", chat_id=chat_id, user_id=user_id)

    def get_me(self):
        return self.call("getMe")

    def set_description(self, description):
        return self.call("setMyDescription", description=description[:512])

    def set_short_description(self, description):
        return self.call("setMyShortDescription",
                         short_description=description[:120])

    def set_commands(self, builder=False):
        if builder:
            commands = [
                {"command": "start", "description": "شروع و منوی اصلی"},
                {"command": "create", "description": "ساخت ربات فروش من"},
                {"command": "mybots", "description": "ربات‌های من"},
                {"command": "wallet", "description": "کیف پول"},
                {"command": "support", "description": "پشتیبانی"},
                {"command": "admin", "description": "پنل مدیریت (ادمین)"},
                {"command": "setlog",
                 "description": "تنظیم گروه لاگ (داخل گروه، ادمین)"},
            ]
        else:
            commands = [
                {"command": "start", "description": "شروع و منوی اصلی"},
                {"command": "buy", "description": "خرید سرویس"},
                {"command": "services", "description": "سرویس‌های من"},
                {"command": "wallet", "description": "کیف پول"},
                {"command": "support", "description": "پشتیبانی"},
                {"command": "admin", "description": "پنل مدیریت (ادمین)"},
                {"command": "setlog",
                 "description": "تنظیم گروه لاگ (داخل گروه، ادمین)"},
            ]
        self.call("setMyCommands", commands=commands)


BUTTON_STYLES = ("", "primary", "success", "danger")
BUTTON_STYLE_FA = {"": "⚪ پیش‌فرض", "primary": "🔵 آبی",
                   "success": "🟢 سبز", "danger": "🔴 قرمز"}


def _btn_dict(label, data=None, url=None, style="", emoji_id="",
              web_app=None):
    btn = {"text": label}
    if url:
        btn["url"] = url
    elif web_app:
        btn["web_app"] = {"url": web_app}
    else:
        btn["callback_data"] = data
    if style in BUTTON_STYLES and style:
        btn["style"] = style
    if emoji_id:
        btn["icon_custom_emoji_id"] = str(emoji_id)
    return btn


def kb(rows):
    """Inline keyboard from rows of (label, callback_data[, style[,
    emoji_id]]) tuples. Style = button colour (Bot API button style:
    primary/success/danger; unknown styles are dropped by _btn_dict).

    v2.2.0 grid rules, enforced centrally so no screen can look messy:
    at most 2 buttons per row (pagination rows keep their 3), and exact
    duplicate buttons on one screen are dropped."""
    out, seen = [], set()
    for row in rows:
        items = []
        for item in row:
            key = (item[0], item[1])
            if key in seen:
                continue
            seen.add(key)
            items.append(item)
        is_pager = any(str(i[0]).startswith("صفحه ") for i in items)
        width = 3 if is_pager else 2
        for start in range(0, len(items), width):
            out_row = []
            for item in items[start:start + width]:
                label, data = item[0], item[1]
                style = item[2] if len(item) > 2 else ""
                emoji_id = item[3] if len(item) > 3 else ""
                out_row.append(_btn_dict(label, data, style=style,
                                         emoji_id=emoji_id))
            if out_row:
                out.append(out_row)
    return {"inline_keyboard": out}


def nav_row(back_label, back_data):
    """Uniform bottom navigation: back | home."""
    return [(back_label, back_data), ("🏠 خانه", "home")]


# ---------------------------------------------------------------------------
# Menu layout engine (v1.2.0): admin-editable button order/rows/labels,
# glass (inline) vs reply-keyboard style, custom URL/text/submenu buttons.
# Layout persists as JSON in settings (menu_layout / admin_menu_layout);
# absent or invalid JSON means the built-in default layout below, which
# is exactly the v1.1.0 menu, so nothing changes until an admin edits.
# ---------------------------------------------------------------------------

MENU_MAX_BUTTONS = 40
MENU_MAX_ROWS = 20
MENU_MAX_PER_ROW = 5
MENU_LABEL_MAX = 40
MENU_TEXT_MAX = 2000
MENU_STYLES = ("inline", "reply", "both")
MENU_STYLE_FA = {"inline": "🪟 شیشه‌ای", "reply": "⌨️ کیبوردی",
                 "both": "🪟⌨️ هر دو"}

# (button id == callback action, default label, menu_show_* setting or None)
BUILTIN_MAIN_BUTTONS = [
    ("buy", "🛒 خرید سرویس", "menu_show_buy"),
    ("services", "📦 سرویس‌های من", "menu_show_services"),
    ("wallet", "💳 کیف پول", "menu_show_wallet"),
    ("code", "🎁 کد تخفیف", "menu_show_code"),
    ("test", "🧪 اکانت تست", "menu_show_test"),
    ("referral", "👥 دعوت دوستان", "menu_show_referral"),
    ("custom_plan", "🎛 حجم دلخواه", "menu_show_custom_plan"),
    ("wheel", "🎡 گردونه", "menu_show_wheel"),
    ("faq", "❓ راهنما", "menu_show_faq"),
    ("support", "🆘 پشتیبانی", "menu_show_support"),
    ("orders", "🧾 سفارش‌ها", "menu_show_orders"),
    ("agent_panel", "🤝 نمایندگی", "menu_show_agent"),
    ("admin", "🛠 مدیریت", None),  # shown to admins only
]
# v2.2.0: dashboard grouped to 10 buttons; plans/panels/codes/stats
# live under «فروش», appearance under «تنظیمات» (old adm_sec_* callbacks
# for those sections still work from old messages).
BUILTIN_ADMIN_BUTTONS = [
    ("adm_sec_setup", "🚀 راه‌اندازی"),
    ("adm_sec_tenants", "🤖 ربات‌ها"),
    ("adm_sec_orders", "🧾 سفارش‌ها"),
    ("adm_sec_tickets", "🎫 تیکت‌ها"),
    ("adm_sec_users", "👥 کاربران"),
    ("adm_sec_sales", "🛒 فروش"),
    ("adm_sec_broadcast", "📣 پیام‌ها"),
    ("adm_sec_settings", "⚙️ تنظیمات"),
    ("adm_sec_system", "🔧 سیستم"),
    ("home", "🏠 خانه"),
]
# Pre-v2.2.0 default labels: still routed in reply-keyboard mode during
# transition, and auto-upgraded to the short labels in stored layouts
# (only when the admin had not renamed the button themselves).
OLD_BUILTIN_LABELS = {
    "code": "🎁 کد هدیه / تخفیف", "referral": "👥 دعوت از دوستان",
    "wheel": "🎡 گردونه شانس", "support": "🎫 پشتیبانی",
    "orders": "🧾 سفارش‌ها و فاکتورها", "agent_panel": "🤝 پنل نمایندگی",
    "admin": "🛠 پنل مدیریت", "adm_sec_tenants": "🤖 ربات‌های ساخته‌شده",
    "adm_sec_orders": "🧾 سفارش‌ها و رسیدها",
    "adm_sec_broadcast": "📣 پیام‌رسانی", "adm_sec_system": "🛠 سیستم",
    "home": "🏠 منوی اصلی",
}
OLD_SECTION_LABELS = {
    "adm_sec_stats": "📊 آمار و گزارش", "adm_sec_panels": "🖥 پنل‌ها",
    "adm_sec_plans": "📦 پلن‌ها و انبار",
    "adm_sec_codes": "🎁 کدها و نماینده‌ها",
    "adm_sec_appearance": "🎨 ظاهر و منو",
    "custom_plan": "🎛 حجم دلخواه",
}
# Old admin section buttons folded into the new grouped dashboard.
OLD_ADMIN_SECTION_MAP = {
    "adm_sec_plans": "adm_sec_sales", "adm_sec_panels": "adm_sec_sales",
    "adm_sec_codes": "adm_sec_sales", "adm_sec_stats": "adm_sec_sales",
    "adm_sec_appearance": "adm_sec_settings",
}
OLD_DEFAULT_PLANS = {
    "main": (("buy", "services"), ("wallet", "code"), ("test", "referral"),
             ("custom_plan", "wheel"), ("faq", "support"),
             ("orders", "agent_panel"), ("admin",)),
    "admin": (("adm_sec_setup", "adm_sec_stats"), ("adm_sec_tenants",),
              ("adm_sec_orders", "adm_sec_users"),
              ("adm_sec_panels", "adm_sec_plans"),
              ("adm_sec_codes", "adm_sec_tickets"),
              ("adm_sec_broadcast", "adm_sec_settings"),
              ("adm_sec_appearance", "adm_sec_system"), ("home",)),
}
BUILTIN_DEFAULT_STYLE = {"buy": "primary"}
MENU_TOGGLE_SETTING = {bid: key for bid, _, key in BUILTIN_MAIN_BUTTONS if key}
# Built-ins that additionally depend on a feature switch.
MENU_FEATURE_SETTING = {"test": "test_enabled",
                        "custom_plan": "custom_plan_enabled",
                        "referral": "referral_enabled",
                        "wheel": "wheel_enabled"}


def _builtin_button(bid, label, style=""):
    btn = {"id": bid, "label": label, "kind": "builtin",
           "action": bid, "visible": True}
    style = style or BUILTIN_DEFAULT_STYLE.get(bid, "")
    if style:
        btn["style"] = style
    return btn


def default_menu_layout(which):
    """v2.2.0 clean grid: primary CTA full-width, then 2 per row."""
    if which == "admin":
        labels = dict(BUILTIN_ADMIN_BUTTONS)
        plan = [("adm_sec_setup", "adm_sec_tenants"),
                ("adm_sec_orders", "adm_sec_tickets"),
                ("adm_sec_users", "adm_sec_sales"),
                ("adm_sec_broadcast", "adm_sec_settings"),
                ("adm_sec_system", "home")]
        return {"rows": [[_builtin_button(b, labels[b]) for b in row]
                         for row in plan]}
    labels = {b: l for b, l, _ in BUILTIN_MAIN_BUTTONS}
    plan = [("buy",), ("services", "wallet"), ("code", "test"),
            ("referral", "custom_plan"), ("wheel", "faq"),
            ("support", "orders"), ("agent_panel", "admin")]
    return {"rows": [[_builtin_button(b, labels[b]) for b in row]
                     for row in plan]}


def validate_menu_label(label):
    """Return (ok, normalized, error_fa)."""
    text = str(label or "").strip()
    if not text:
        return False, "", "نام دکمه نمی‌تواند خالی باشد."
    if len(text) > MENU_LABEL_MAX:
        return False, "", f"نام دکمه حداکثر {MENU_LABEL_MAX} حرف باشد."
    if "\n" in text or "\r" in text:
        return False, "", "نام دکمه نباید چندخطی باشد."
    if text.startswith("/"):
        return False, "", "نام دکمه نباید با / شروع شود (با دستورها تداخل دارد)."
    return True, text, ""


def valid_menu_url(url):
    text = str(url or "").strip()
    if not text or len(text) > 500 or any(c.isspace() for c in text):
        return False
    m = re.match(r"^(https?)://([^/]+)(/.*)?$", text)
    return bool(m and "." in m.group(2))


def normalize_menu_layout(data, which):
    """Sanitize a stored layout dict; always returns a usable layout.

    Built-in buttons can be hidden/renamed/moved but never lost: any
    missing built-in (old/corrupt JSON, or a button added in a newer
    version) is appended back. Unknown/duplicate ids are dropped.
    """
    builtins = (BUILTIN_ADMIN_BUTTONS if which == "admin"
                else [(b, l) for b, l, _ in BUILTIN_MAIN_BUTTONS])
    builtin_labels = dict(builtins)
    # v2.2.0 migration: a stored layout that is exactly an old default
    # (ids in old positions, old default labels) becomes the new clean
    # default. Customized layouts keep their positions below; only
    # untouched old default labels are shortened.
    raw_plan = tuple(tuple(str(b.get("id") or "") for b in row
                           if isinstance(b, dict))
                     for row in (data.get("rows") or [])
                     if isinstance(data, dict)) if isinstance(data, dict) else ()
    if raw_plan == OLD_DEFAULT_PLANS.get(which):
        old_labels = {**OLD_BUILTIN_LABELS, **OLD_SECTION_LABELS}
        untouched = all(
            b.get("label") in (old_labels.get(b.get("id")),
                               builtin_labels.get(b.get("id")))
            for row in data["rows"] for b in row if isinstance(b, dict))
        if untouched:
            return default_menu_layout(which)
    rows, seen = [], set()
    raw_rows = data.get("rows") if isinstance(data, dict) else None
    for raw_row in (raw_rows or [])[:MENU_MAX_ROWS]:
        row = []
        for raw in (raw_row or [])[:MENU_MAX_PER_ROW]:
            if not isinstance(raw, dict):
                continue
            bid = str(raw.get("id") or "")
            kind = raw.get("kind") or "builtin"
            if not bid or bid in seen or len(seen) >= MENU_MAX_BUTTONS:
                continue
            if kind == "builtin":
                if which == "admin" and bid in OLD_ADMIN_SECTION_MAP:
                    bid = OLD_ADMIN_SECTION_MAP[bid]  # folded section
                    if bid in seen:
                        continue
                    raw = {**raw, "label": builtin_labels[bid]}
                if bid not in builtin_labels:
                    continue
                ok, label, _ = validate_menu_label(raw.get("label"))
                if ok and label == OLD_BUILTIN_LABELS.get(bid):
                    label = builtin_labels[bid]  # shorten untouched label
                btn = _builtin_button(bid, label if ok else builtin_labels[bid])
            elif kind in ("url", "text", "submenu"):
                ok, label, _ = validate_menu_label(raw.get("label"))
                if not ok:
                    continue
                btn = {"id": bid, "label": label, "kind": kind}
                if kind == "url":
                    if not valid_menu_url(raw.get("url")):
                        continue
                    btn["url"] = str(raw["url"]).strip()
                else:
                    btn["text"] = str(raw.get("text") or "")[:MENU_TEXT_MAX]
            else:
                continue
            btn["visible"] = raw.get("visible", True) is not False
            if raw.get("style") in BUTTON_STYLES and raw.get("style"):
                btn["style"] = raw["style"]
            if str(raw.get("emoji_id") or "").isdigit():
                btn["emoji_id"] = str(raw["emoji_id"])
            seen.add(bid)
            row.append(btn)
        if row:
            rows.append(row)
    missing = [(bid, label) for bid, label in builtins if bid not in seen]
    for i in range(0, len(missing), 2):
        rows.append([_builtin_button(b, l) for b, l in missing[i:i + 2]])
    return {"rows": rows[:MENU_MAX_ROWS] or default_menu_layout(which)["rows"]}


# ---------------------------------------------------------------------------
# PasarGuard client
# ---------------------------------------------------------------------------

class PanelError(Exception):
    pass


class PasarGuard:
    """Thin PasarGuard v5.x client.

    Auth: POST /api/admin/token (form) -> {"access_token": ...}
    Users: POST/GET/PUT /api/user[/{username}] with group_ids,
    data_limit (bytes), expire, status; response carries
    subscription_url, used_traffic, data_limit, expire, status.
    """

    def __init__(self, config: Config, transport=None):
        self.cfg = config
        self.transport = transport or urllib_transport
        self._token = None
        self._group_ids = list(config.panel_group_ids)
        self._ssl = None
        if config.panel_ca_file:
            # Panel may use an IP certificate: verify against a pinned CA
            # instead of disabling TLS verification.
            self._ssl = ssl.create_default_context(cafile=config.panel_ca_file)

    def _request(self, method, path, json_body=None, form_body=None, auth=True):
        headers = {}
        if auth:
            headers["Authorization"] = f"Bearer {self._get_token()}"
        url = self.cfg.panel_base_url + path
        kwargs = {}
        if self._ssl is not None:
            kwargs["ssl_context"] = self._ssl
        status, body = self.transport(method, url, headers=headers,
                                      json_body=json_body, form_body=form_body,
                                      timeout=30, **kwargs)
        if status == 401 and auth:
            self._token = None  # token expired: re-auth once and retry
            headers["Authorization"] = f"Bearer {self._get_token()}"
            status, body = self.transport(method, url, headers=headers,
                                          json_body=json_body, form_body=form_body,
                                          timeout=30, **kwargs)
        return status, body

    def _get_token(self):
        if self._token:
            return self._token
        status, body = self._request(
            "POST", "/api/admin/token", auth=False,
            form_body={"username": self.cfg.panel_username,
                       "password": self.cfg.panel_password,
                       "grant_type": "password"})
        token = body.get("access_token") if isinstance(body, dict) else None
        if status != 200 or not token:
            raise PanelError(f"panel auth failed (HTTP {status})")
        self._token = token
        return token

    def group_ids(self):
        if self._group_ids:
            return list(self._group_ids)
        # Fallback: discover the configured group by name. Endpoint
        # spelling varies by version, so try the known candidates.
        for path in ("/api/groups", "/api/group"):
            status, body = self._request("GET", path)
            if status != 200:
                continue
            groups = body if isinstance(body, list) else (
                body.get("groups") or body.get("items") or []) if isinstance(body, dict) else []
            for g in groups:
                if isinstance(g, dict) and str(g.get("name", "")).lower() == \
                        self.cfg.panel_group_name.lower() and g.get("id") is not None:
                    self._group_ids = [int(g["id"])]
                    return list(self._group_ids)
        raise PanelError(
            "group_ids unknown: set PASARGUARD_GROUP_IDS in .env "
            f"(group name lookup for '{self.cfg.panel_group_name}' failed)")

    def get_user(self, username):
        path = "/api/user/" + urllib.parse.quote(username, safe="")
        status, body = self._request("GET", path)
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"get user failed (HTTP {status})")
        return body

    def create_user(self, username, gb, days, note=""):
        payload = {
            "username": username,
            "status": "active",
            "data_limit": int(gb * GB),
            "expire": format_expire_for_panel(now_ts() + int(days) * DAY,
                                             self.cfg.panel_expire_format),
            "group_ids": self.group_ids(),
        }
        if note:
            payload["note"] = note
        status, body = self._request("POST", "/api/user", json_body=payload)
        if status not in (200, 201) or not isinstance(body, dict):
            raise PanelError(f"create user failed (HTTP {status}): {str(body)[:200]}")
        return body

    def modify_user(self, username, data_limit_bytes=None, expire_ts=None,
                    status_value="active"):
        payload = {"status": status_value}
        if data_limit_bytes is not None:
            payload["data_limit"] = int(data_limit_bytes)
        if expire_ts is not None:
            payload["expire"] = format_expire_for_panel(
                expire_ts, self.cfg.panel_expire_format)
        path = "/api/user/" + urllib.parse.quote(username, safe="")
        status, body = self._request("PUT", path, json_body=payload)
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"modify user failed (HTTP {status}): {str(body)[:200]}")
        return body

    def absolute_sub_url(self, user_obj, fallback=""):
        url = ""
        if isinstance(user_obj, dict):
            url = user_obj.get("subscription_url") or ""
        url = url or fallback or ""
        if url.startswith("/"):
            url = self.cfg.panel_base_url + url
        return url


# ---------------------------------------------------------------------------
# Driver interfaces (multi-panel / multi-gateway, phase-2 ready)
# ---------------------------------------------------------------------------

class PanelDriver:
    """Interface every VPN panel driver must implement."""
    name = "base"

    def get_user(self, username): raise NotImplementedError
    def create_user(self, username, gb, days, note=""): raise NotImplementedError
    def modify_user(self, username, data_limit_bytes=None, expire_ts=None,
                    status_value="active"): raise NotImplementedError
    def absolute_sub_url(self, user_obj, fallback=""): raise NotImplementedError
    def health(self):
        try:
            self.get_user("__healthcheck_nonexistent__")
            return True
        except PanelError:
            return False
        except Exception:
            return False






# Payment gateway drivers live in gateways.py (v1.3.0): full
# request/verify flows, activated only with merchant credentials +
# an HTTPS callback domain. See ShopBot.active_gateways().


# ---------------------------------------------------------------------------
# Pure-Python PNG service card (no external image/QR services: the
# subscription link must never leave our own process)
# ---------------------------------------------------------------------------

_FONT = {  # tiny 5x7 bitmap font, ASCII subset
    "0": [0x3E, 0x51, 0x49, 0x45, 0x3E], "1": [0x00, 0x42, 0x7F, 0x40, 0x00],
    "2": [0x42, 0x61, 0x51, 0x49, 0x46], "3": [0x21, 0x41, 0x45, 0x4B, 0x31],
    "4": [0x18, 0x14, 0x12, 0x7F, 0x10], "5": [0x27, 0x45, 0x45, 0x45, 0x39],
    "6": [0x3C, 0x4A, 0x49, 0x49, 0x30], "7": [0x01, 0x71, 0x09, 0x05, 0x03],
    "8": [0x36, 0x49, 0x49, 0x49, 0x36], "9": [0x06, 0x49, 0x49, 0x29, 0x1E],
    ".": [0x00, 0x60, 0x60, 0x00, 0x00], "%": [0x23, 0x13, 0x08, 0x64, 0x62],
    "/": [0x20, 0x10, 0x08, 0x04, 0x02], " ": [0, 0, 0, 0, 0],
    "G": [0x3E, 0x41, 0x49, 0x49, 0x7A], "B": [0x7F, 0x49, 0x49, 0x49, 0x36],
    "D": [0x7F, 0x41, 0x41, 0x22, 0x1C], "A": [0x7E, 0x11, 0x11, 0x11, 0x7E],
    "Y": [0x07, 0x08, 0x70, 0x08, 0x07], "S": [0x26, 0x49, 0x49, 0x49, 0x32],
    "L": [0x7F, 0x40, 0x40, 0x40, 0x40], "E": [0x7F, 0x49, 0x49, 0x49, 0x41],
    "F": [0x7F, 0x09, 0x09, 0x09, 0x01], "T": [0x01, 0x01, 0x7F, 0x01, 0x01],
    "N": [0x7F, 0x02, 0x0C, 0x10, 0x7F], "O": [0x3E, 0x41, 0x41, 0x41, 0x3E],
    "U": [0x3F, 0x40, 0x40, 0x40, 0x3F], "R": [0x7F, 0x09, 0x19, 0x29, 0x46],
    "M": [0x7F, 0x02, 0x0C, 0x02, 0x7F], "C": [0x3E, 0x41, 0x41, 0x41, 0x22],
    "H": [0x7F, 0x08, 0x08, 0x08, 0x7F], "P": [0x7F, 0x09, 0x09, 0x09, 0x06],
    "I": [0x00, 0x41, 0x7F, 0x41, 0x00], "V": [0x1F, 0x20, 0x40, 0x20, 0x1F],
    "W": [0x3F, 0x40, 0x38, 0x40, 0x3F], "K": [0x7F, 0x08, 0x14, 0x22, 0x41],
    "-": [0x08, 0x08, 0x08, 0x08, 0x08], ":": [0x00, 0x36, 0x36, 0x00, 0x00],
}


def _png_bytes(width, height, pixels):
    """Encode RGB rows (list of bytearray) as a PNG using zlib+struct."""
    import struct
    import zlib

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(row) for row in pixels)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 6))
            + chunk(b"IEND", b""))


def service_card_png(used_gb, total_gb, days_left, brand="SHOP"):
    """Simple dark/gold usage card. Latin/digits only in the image;
    the Persian explanation travels as the photo caption."""
    W, H = 640, 360
    bg, gold, white, dim, bar_bg = (18, 18, 24), (212, 175, 55), (240, 240, 240), (150, 150, 160), (45, 45, 58)
    px = [bytearray(bytes(bg) * W) for _ in range(H)]

    def rect(x, y, w, h, color):
        row = bytes(color) * w
        for yy in range(max(0, y), min(H, y + h)):
            px[yy][x * 3:(x + w) * 3] = row

    def text(x, y, s, scale, color):
        cx = x
        for ch in s.upper():
            glyph = _FONT.get(ch, _FONT[" "])
            for col, bits in enumerate(glyph):
                for r in range(7):
                    if bits & (1 << r):
                        rect(cx + col * scale, y + r * scale, scale, scale, color)
            cx += 6 * scale
        return cx

    rect(0, 0, W, 10, gold)
    text(40, 40, brand, 5, gold)
    pct = 0 if not total_gb else max(0, min(100, used_gb / total_gb * 100))
    text(40, 120, f"{used_gb:.1f} / {total_gb:.0f} GB", 6, white)
    rect(40, 190, W - 80, 26, bar_bg)
    rect(40, 190, int((W - 80) * pct / 100), 26, gold)
    text(40, 235, f"{pct:.0f}% USED", 4, dim)
    text(40, 285, f"{max(0, int(days_left))} DAYS LEFT", 5, white)
    return _png_bytes(W, H, px)


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

DEFAULT_SETTINGS = {
    "welcome_text": "سلام! 👋 به {brand} خوش آمدید.\nاز منوی زیر انتخاب کنید:",
    "card_number": "",          # set by admin in panel (not a secret, but shop data)
    "card_name": "",
    "test_enabled": "1",
    "test_gb": "1",
    "test_days": "1",
    "extra_price_per_gb": "8000",       # تومان
    "referral_enabled": "1",
    "referral_reward_toman": "0",       # 0 = no reward
    "report_channel_id": "",            # optional trust channel
    "currency_mode": "toman",           # toman | usd (dynamic pricing)
    "usd_rate_toman": "90000",
    "backup_interval_hours": "24",      # 0 = off
    "reminder_days": "3",               # remind when <= N days left
    "reminder_gb": "1",                 # remind when <= N GB left
    "support_categories": "خرید و پرداخت,مشکل اتصال,تمدید و حجم,سایر",
    "required_channel_id": "",      # forced join (optional), e.g. -1001234567890
    "required_channel_link": "",    # https://t.me/example
    "maintenance_mode": "0",
    "faq_text": "❓ راهنما\n\n🛒 خرید: از «خرید سرویس» پلن را انتخاب و پرداخت کنید؛ لینک اشتراک بلافاصله بعد از تأیید پرداخت ارسال می‌شود.\n📦 سرویس‌ها: حجم و زمان باقی‌مانده در «سرویس‌های من» است؛ تمدید و حجم اضافه هم همان‌جاست.\n💳 کیف پول: با شارژ کیف پول، خرید بعدی بدون رسید و در لحظه انجام می‌شود.\n🆘 مشکلی بود؟ از «پشتیبانی» تیکت بزنید.",
    "first_purchase_discount_percent": "0",
    "cashback_percent": "0",        # loyalty cashback to wallet
    "custom_plan_enabled": "1",
    "custom_price_per_gb": "9000",  # tiered custom builder base prices
    "custom_price_per_day": "1500",
    "wheel_enabled": "0",           # lucky wheel (daily)
    "wheel_prizes_toman": "0,5000,10000,20000",
    "captcha_enabled": "0",         # math captcha for test/ticket
    "language": "fa",               # fa | en (structure ready, fa primary)
    # v1.1.0 — everything below is admin-panel configurable too.
    "brand_name": "",               # overrides BRAND_NAME env when set
    "support_username": "",         # e.g. MyShopSupport (no @)
    "support_id": "",               # numeric support account id (optional)
    "shop_about": "",               # about/description text for customers
    "extra_price_per_day": "1500",  # extra-time price per day (toman)
    "custom_tier1_gb": "50", "custom_tier1_discount_percent": "15",
    "custom_tier2_gb": "100", "custom_tier2_discount_percent": "30",
    "wallet_topup_presets": "50000,100000,200000",
    "wallet_min_charge": "10000",
    "wallet_max_charge": "0",       # 0 = no max
    "card_rotation": "1",           # rotate multiple cards per payment
    "menu_show_buy": "1", "menu_show_services": "1", "menu_show_wallet": "1",
    "menu_show_code": "1", "menu_show_test": "1", "menu_show_referral": "1",
    "menu_show_custom_plan": "1", "menu_show_faq": "1",
    "menu_show_support": "1", "menu_show_wheel": "1",
    # v1.2.0 — menu layout editor (layout JSON lives in settings keys
    # menu_layout / admin_menu_layout; absent = built-in default layout).
    "menu_style": "inline",          # inline (شیشه‌ای) | reply (کیبوردی) | both
    "menu_resize_keyboard": "1",     # reply keyboard: fit height
    "menu_one_time_keyboard": "0",   # reply keyboard: hide after press
    "menu_persistent_keyboard": "1",  # reply keyboard: always shown
    # Payment gateway merchant credentials (phase 2: need HTTPS domain
    # for callbacks; stored masked, never echoed/logged).
    "gateway_zarinpal_merchant": "", "gateway_zibal_merchant": "",
    "gateway_nextpay_api_key": "", "gateway_aqayepardakht_pin": "",
    "gateway_cubepay_api_key": "", "gateway_nowpayments_api_key": "",
    "gateway_plisio_api_key": "", "gateway_aban_api_key": "",
    "bot_token_override": "",       # owner-only token rotation (secret)
    # v1.3.0 — Faoxima parity completion.
    "menu_show_orders": "1", "menu_show_agent": "1",
    "banner_start_file_id": "", "banner_products_file_id": "",
    "banner_card_file_id": "", "start_sticker_file_id": "",
    "start_animation_file_id": "",
    "premium_emoji_id": "", "premium_emoji_fallback": "⭐",
    "qr_on_delivery": "1", "qr_on_card": "1",
    "wireguard_auto_send": "0", "wireguard_filename": "wireguard",
    "wireguard_ext": "conf", "wireguard_caption": "📁 فایل وایرگارد",
    "extra_price_per_device": "20000", "extra_devices_enabled": "1",
    "revoke_link_enabled": "1",
    "customer_reset_enabled": "1",
    "customer_pause_enabled": "1",
    "receipt_duplicate_check": "1", "receipt_duplicate_block": "0",
    "stock_emergency_enabled": "1", "stock_national_enabled": "1",
    "public_base_url": "", "miniapp_url": "", "web_admin_url": "",
    "enabled_gateways": "",
    "gateway_bluepal_api_key": "", "gateway_tronado_api_key": "",
    "gateway_tonpay_api_key": "", "gateway_atlaspay_api_key": "",
    "gateway_rialit_api_key": "", "gateway_tetheraminator_api_key": "",
    "gateway_variza_api_key": "", "gateway_forap_api_key": "",
    "gateway_cubepay_base_url": "", "gateway_bluepal_base_url": "",
    "gateway_tronado_base_url": "", "gateway_tonpay_base_url": "",
    "gateway_atlaspay_base_url": "", "gateway_rialit_base_url": "",
    "gateway_tetheraminator_base_url": "", "gateway_variza_base_url": "",
    "gateway_aban_base_url": "", "gateway_forap_base_url": "",
    "update_check_enabled": "0", "update_check_url": "",
    "agent_panel_enabled": "1",
    # v2.0.0 — bot-builder platform (BUILDER_MODE=1).
    "builder_creation_enabled": "1",
    "builder_max_bots_per_user": "1",
    "builder_max_total_tenants": "50",
    "builder_creation_price": "0",
    "builder_monthly_price": "0",
    "builder_trial_days": "0",
    "builder_tenants_per_cycle": "20",
    "builder_welcome_text": "سلام! 👋 اینجا «مشتی بات» است؛ ربات‌ساز فروش اشتراک.\n\nتوکن رباتتان را از @BotFather بگیرید و همین‌جا بدهید؛ در کمتر از یک دقیقه ربات فروش آماده‌تان را تحویل می‌گیرید و خودتان مدیرش می‌شوید.",
    "admin_persian_digits": "1",    # v2.1.0 dashboard numbers
    "builder_guide_text": "📘 ساخت ربات در ۶ قدم:\n\n۱) به @BotFather بروید و /newbot را بفرستید.\n۲) یک نام برای فروشگاهتان انتخاب کنید.\n۳) یک یوزرنیم انگلیسی که به bot ختم شود بدهید.\n۴) توکنی (API) که BotFather می‌دهد را کپی کنید.\n۵) اینجا «🤖 ساخت ربات من» را بزنید و توکن را بفرستید.\n۶) نام فروشگاه را انتخاب کنید؛ رباتتان آماده است. 🎉\n\n🔒 توکن مثل رمز ربات شماست؛ به هیچ‌کس ندهید. پیام حاوی توکن اینجا بلافاصله حذف می‌شود.",
}

# v3.5.0 custom volume (حجم دلخواه), per product type. Metered keeps
# the legacy custom_plan_* pricing as fallback (price 0 = legacy);
# proxy/DNS start OFF and unpriced so nothing sells before the admin
# sets a per-GB price and a Redox panel. panel_id 0 = automatic
# (metered: panel 1 / first healthy; proxy/DNS: first healthy Redox).
CUSTOM_KINDS = ("metered", "proxy", "dns")
CUSTOM_KIND_FA = {"metered": "حجمی", "proxy": "پروکسی", "dns": "DNS"}
DEFAULT_SETTINGS["custom_rounding_toman"] = "1000"
for _kind in CUSTOM_KINDS:
    DEFAULT_SETTINGS[f"custom_{_kind}_enabled"] = \
        "1" if _kind == "metered" else "0"
    DEFAULT_SETTINGS[f"custom_{_kind}_price_per_gb"] = "0"
    DEFAULT_SETTINGS[f"custom_{_kind}_price_per_day"] = "0"
    DEFAULT_SETTINGS[f"custom_{_kind}_min_gb"] = "1"
    DEFAULT_SETTINGS[f"custom_{_kind}_max_gb"] = "1000"
    DEFAULT_SETTINGS[f"custom_{_kind}_days_options"] = "7,30,90"
    DEFAULT_SETTINGS[f"custom_{_kind}_min_days"] = "1"
    DEFAULT_SETTINGS[f"custom_{_kind}_max_days"] = "365"
    DEFAULT_SETTINGS[f"custom_{_kind}_panel_id"] = "0"
del _kind

# v3.5.0 phase 3: Faoxima-style private admin log group. The group id
# and every toggle live in THIS shop's settings table, so the main
# bot and each builder tenant (own DB + own token + owner as admin)
# get their own independent log group with no extra plumbing.
# log_group_id/log_group_title are managed only from the dedicated
# «گروه لاگ» screen (setlog command / manual id + test send), never
# from the generic settings editor, so an untested id cannot be
# saved by accident. Absent keys (old DB before the version bump
# re-seeds defaults) must behave as the defaults below: every read
# in the log-group code passes its default explicitly.
LOG_CATEGORIES = [
    ("backup", "🗄 بکاپ دیتابیس"),
    ("receipts", "🧾 رسید پرداخت"),
    ("new_user", "👤 کاربر جدید"),
    ("orders", "🛒 سفارش و تحویل"),
    ("wallet", "💳 کیف پول"),
    ("tickets", "🎫 تیکت"),
    ("panel", "🖥 سلامت پنل"),
    ("low_credit", "💰 اعتبار ردوکس"),
    ("expiry", "⏰ خلاصه انقضا"),
]
DEFAULT_SETTINGS.update({
    "log_group_id": "",               # e.g. -1001234567890
    "log_group_title": "",
    "log_group_enabled": "1",         # master switch
    # Where the scheduled/manual DB backup goes once a log group is
    # set: dm (admins, legacy) | group | both. No group -> always DM.
    "log_backup_destination": "both",
    "log_low_credit_gb": "10",        # Redox credit alert threshold; 0=off
    "log_expiry_summary_days": "3",   # daily expiry summary window
})
for _cat, _label in LOG_CATEGORIES:
    DEFAULT_SETTINGS[f"log_notify_{_cat}"] = "1"
del _cat, _label

# v3.6.0: bank-SMS auto-approval of card-to-card payments + owner
# claim.  Everything here is admin-panel configurable by whoever
# installs the bot; sms_webhook_secret is managed only from the
# dedicated «پیامک بانکی» screen (never the generic editor) and
# SMS_WEBHOOK_SECRET in .env is only a fallback.
DEFAULT_SETTINGS.update({
    "owner_tg_id": "",                # claimed BotFather-token owner
    "sms_auto_enabled": "0",          # master switch
    "sms_test_mode": "1",             # parse+report, never approve
    "sms_match_window_minutes": "180",
    "sms_card_last4": "",             # csv of destination card tails
    "sms_sender_allowlist": "",       # csv of sender substrings
    "sms_webhook_secret": "",         # generated in admin panel
    "sms_last_status": "",            # last SMS result (admin screen)
    "sms_last_at": "",
})

# --- Admin settings registry: every key, grouped, typed, validated ---
SETTING_GROUPS = [
    ("identity", "🏷 هویت"),
    ("sales", "🛒 فروش و قیمت"),
    ("payment", "💳 پرداخت"),
    ("test", "🧪 اکانت تست"),
    ("texts", "📝 متن‌ها"),
    ("channels", "📣 کانال‌ها"),
    ("menu", "🎨 منو"),
    ("media", "🖼 بنر و رسانه"),
    ("notifications", "🔔 اعلان و لاگ"),
    ("system", "⚙️ سیستم"),
    ("builder", "🤖 ربات‌ساز"),
]
# key -> (label, group, kind) kind: text|int|float|percent|toggle|
# choice:a,b|csv_ints|secret|card
SETTING_DEFS = {
    "brand_name": ("نام فروشگاه", "identity", "text"),
    "support_username": ("پشتیبانی (یوزرنیم)", "identity", "text"),
    "support_id": ("پشتیبانی (آیدی)", "identity", "int"),
    "shop_about": ("درباره", "identity", "text"),
    "extra_price_per_gb": ("قیمت گیگ اضافه", "sales", "int"),
    "extra_price_per_day": ("قیمت روز اضافه", "sales", "int"),
    "custom_plan_enabled": ("🎛 حجم دلخواه (کلی)", "sales", "toggle"),
    "custom_price_per_gb": ("دلخواه: قیمت گیگ", "sales", "int"),
    "custom_price_per_day": ("دلخواه: قیمت روز", "sales", "int"),
    "custom_tier1_gb": ("دلخواه: آستانه ۱", "sales", "float"),
    "custom_tier1_discount_percent": ("دلخواه: تخفیف ۱٪", "sales", "percent"),
    "custom_tier2_gb": ("دلخواه: آستانه ۲", "sales", "float"),
    "custom_tier2_discount_percent": ("دلخواه: تخفیف ۲٪", "sales", "percent"),
    "first_purchase_discount_percent": ("تخفیف خرید اول", "sales", "percent"),
    "cashback_percent": ("بازگشت نقدی", "sales", "percent"),
    "referral_enabled": ("👥 زیرمجموعه‌گیری", "sales", "toggle"),
    "referral_reward_toman": ("پاداش معرفی (تومان)", "sales", "int"),
    "wheel_enabled": ("گردونه شانس", "sales", "toggle"),
    "wheel_prizes_toman": ("جایزه گردونه", "sales", "csv_ints"),
    "currency_mode": ("قیمت (تومان/دلار)", "sales", "choice:toman,usd"),
    "usd_rate_toman": ("نرخ دلار", "sales", "int"),
    "card_number": ("شماره کارت", "payment", "card"),
    "card_name": ("نام صاحب کارت", "payment", "text"),
    "card_rotation": ("چرخش کارت‌ها", "payment", "toggle"),
    "wallet_topup_presets": ("شارژ سریع", "payment", "csv_ints"),
    "wallet_min_charge": ("حداقل شارژ", "payment", "int"),
    "wallet_max_charge": ("حداکثر شارژ", "payment", "int"),
    "gateway_zarinpal_merchant": ("زرین‌پال: مرچنت", "payment", "secret"),
    "gateway_zibal_merchant": ("زیبال: مرچنت", "payment", "secret"),
    "gateway_nextpay_api_key": ("نکست‌پی: کلید", "payment", "secret"),
    "gateway_aqayepardakht_pin": ("آقای پرداخت: پین", "payment", "secret"),
    "gateway_cubepay_api_key": ("CubePay: کلید", "payment", "secret"),
    "gateway_nowpayments_api_key": ("NOWPayments: کلید", "payment", "secret"),
    "gateway_plisio_api_key": ("Plisio: کلید", "payment", "secret"),
    "gateway_aban_api_key": ("پیامکی: کلید", "payment", "secret"),
    "test_enabled": ("اکانت تست", "test", "toggle"),
    "test_gb": ("حجم تست", "test", "float"),
    "test_days": ("مدت تست", "test", "int"),
    "welcome_text": ("متن خوش‌آمد", "texts", "text"),
    "faq_text": ("متن راهنما", "texts", "text"),
    "support_categories": ("دسته‌ها", "texts", "text"),
    "report_channel_id": ("کانال گزارش", "channels", "int"),
    "required_channel_id": ("کانال اجباری (آیدی)", "channels", "int"),
    "required_channel_link": ("لینک کانال", "channels", "text"),
    "maintenance_mode": ("حالت تعمیر", "system", "toggle"),
    "captcha_enabled": ("کپچا", "system", "toggle"),
    "language": ("زبان", "system", "choice:fa,en"),
    "reminder_days": ("یادآوری انقضا", "system", "float"),
    "reminder_gb": ("یادآوری حجم", "system", "float"),
    "backup_interval_hours": ("بکاپ خودکار (ساعت)", "system", "int"),
    "menu_style": ("سبک منو", "menu", "choice:inline,reply,both"),
    "menu_resize_keyboard": ("کیبورد متناسب", "menu", "toggle"),
    "menu_one_time_keyboard": ("کیبورد: یک‌بارمصرف", "menu", "toggle"),
    "menu_persistent_keyboard": ("کیبورد همیشه", "menu", "toggle"),
    "menu_show_buy": ("دکمه: خرید", "menu", "toggle"),
    "menu_show_services": ("دکمه: سرویس‌ها", "menu", "toggle"),
    "menu_show_wallet": ("دکمه: کیف پول", "menu", "toggle"),
    "menu_show_code": ("دکمه: کد تخفیف", "menu", "toggle"),
    "menu_show_test": ("دکمه: اکانت تست", "menu", "toggle"),
    "menu_show_referral": ("دکمه: دعوت", "menu", "toggle"),
    "menu_show_custom_plan": ("دکمه: حجم دلخواه", "menu", "toggle"),
    "menu_show_faq": ("دکمه: راهنما", "menu", "toggle"),
    "menu_show_support": ("دکمه: پشتیبانی", "menu", "toggle"),
    "menu_show_wheel": ("دکمه: گردونه", "menu", "toggle"),
    "menu_show_orders": ("دکمه: سفارش‌ها", "menu", "toggle"),
    "menu_show_agent": ("دکمه: نمایندگی", "menu", "toggle"),
    "banner_start_file_id": ("بنر شروع", "media", "text"),
    "banner_products_file_id": ("بنر محصولات", "media", "text"),
    "banner_card_file_id": ("بنر کارت‌به‌کارت", "media", "text"),
    "start_sticker_file_id": ("استیکر شروع", "media", "text"),
    "start_animation_file_id": ("GIF شروع", "media", "text"),
    "premium_emoji_id": ("ایموجی پرمیوم", "media", "text"),
    "premium_emoji_fallback": ("ایموجی جایگزین", "media", "text"),
    "qr_on_delivery": ("QR هنگام تحویل", "media", "toggle"),
    "qr_on_card": ("QR روی کارت", "media", "toggle"),
    "wireguard_auto_send": ("وایرگارد خودکار", "media", "toggle"),
    "wireguard_filename": ("وایرگارد: نام", "media", "text"),
    "wireguard_ext": ("وایرگارد: پسوند", "media", "text"),
    "wireguard_caption": ("وایرگارد: کپشن", "media", "text"),
    "extra_devices_enabled": ("دستگاه اضافه", "sales", "toggle"),
    "extra_price_per_device": ("قیمت دستگاه اضافه", "sales", "int"),
    "revoke_link_enabled": ("تغییر لینک اشتراک", "sales", "toggle"),
    "customer_reset_enabled": ("ریست مصرف مشتری", "sales", "toggle"),
    "customer_pause_enabled": ("توقف سرویس مشتری", "sales", "toggle"),
    "agent_panel_enabled": ("نمایندگی در ربات", "sales", "toggle"),
    "stock_emergency_enabled": ("انبار اضطراری", "sales", "toggle"),
    "stock_national_enabled": ("انبار ملی", "sales", "toggle"),
    "receipt_duplicate_check": ("رسید تکراری", "payment", "toggle"),
    "sms_auto_enabled": ("📩 پیامک بانکی: فعال", "payment", "toggle"),
    "sms_test_mode": ("📩 پیامک: تست", "payment", "toggle"),
    "sms_match_window_minutes": ("📩 پیامک: پنجره تطبیق", "payment", "int"),
    "sms_card_last4": ("📩 پیامک: دم کارت‌ها", "payment", "text"),
    "sms_sender_allowlist": ("📩 پیامک: فرستنده‌ها", "payment", "text"),
    "receipt_duplicate_block": ("مسدود رسید تکراری", "payment", "toggle"),
    "public_base_url": ("دامنه فروشگاه", "payment", "text"),
    "enabled_gateways": ("درگاه‌های فعال", "payment", "text"),
    "gateway_bluepal_api_key": ("BluePal: کلید", "payment", "secret"),
    "gateway_tronado_api_key": ("ترونادو: کلید", "payment", "secret"),
    "gateway_tonpay_api_key": ("تون‌پی: کلید", "payment", "secret"),
    "gateway_atlaspay_api_key": ("اطلس‌پی: کلید", "payment", "secret"),
    "gateway_rialit_api_key": ("ریالیت: کلید", "payment", "secret"),
    "gateway_tetheraminator_api_key": ("تترامیناتور: کلید", "payment", "secret"),
    "gateway_variza_api_key": ("Variza: کلید", "payment", "secret"),
    "gateway_forap_api_key": ("فوراپ: کلید", "payment", "secret"),
    "gateway_cubepay_base_url": ("CubePay: آدرس", "payment", "text"),
    "gateway_bluepal_base_url": ("BluePal: آدرس", "payment", "text"),
    "gateway_tronado_base_url": ("ترونادو: آدرس", "payment", "text"),
    "gateway_tonpay_base_url": ("تون‌پی: آدرس", "payment", "text"),
    "gateway_atlaspay_base_url": ("اطلس‌پی: آدرس", "payment", "text"),
    "gateway_rialit_base_url": ("ریالیت: آدرس", "payment", "text"),
    "gateway_tetheraminator_base_url": ("تترامیناتور: آدرس", "payment", "text"),
    "gateway_variza_base_url": ("Variza: آدرس", "payment", "text"),
    "gateway_aban_base_url": ("Aban: آدرس", "payment", "text"),
    "gateway_forap_base_url": ("فوراپ: آدرس", "payment", "text"),
    "miniapp_url": ("آدرس مینی‌اپ", "system", "text"),
    "web_admin_url": ("آدرس پنل وب", "system", "text"),
    "update_check_enabled": ("بررسی نسخه جدید", "system", "toggle"),
    "update_check_url": ("آدرس بررسی نسخه", "system", "text"),
    "builder_creation_enabled": ("ساخت ربات کاربران", "builder", "toggle"),
    "builder_max_bots_per_user": ("سقف کاربر (۰=∞)", "builder", "int"),
    "builder_max_total_tenants": ("سقف کل (۰=∞)", "builder", "int"),
    "builder_creation_price": ("هزینه ساخت", "builder", "int"),
    "builder_monthly_price": ("هزینه ماهانه", "builder", "int"),
    "builder_trial_days": ("آزمایشی (روز)", "builder", "int"),
    "builder_tenants_per_cycle": ("ربات در هر چرخه", "builder", "int"),
    "builder_welcome_text": ("متن خوش‌آمد", "builder", "text"),
    "builder_guide_text": ("متن راهنما", "builder", "text"),
    "admin_persian_digits": ("اعداد فارسی", "system", "toggle"),
}
SETTING_DEFS["custom_rounding_toman"] = (
    "🎛 گردکردن قیمت", "sales", "choice:0,100,500,1000")
for _kind in CUSTOM_KINDS:
    _fa = CUSTOM_KIND_FA[_kind]
    SETTING_DEFS[f"custom_{_kind}_enabled"] = (
        f"🎛 {_fa}: فعال", "sales", "toggle")
    SETTING_DEFS[f"custom_{_kind}_price_per_gb"] = (
        f"🎛 {_fa}: قیمت گیگ", "sales", "int")
    SETTING_DEFS[f"custom_{_kind}_price_per_day"] = (
        f"🎛 {_fa}: قیمت روز", "sales", "int")
    SETTING_DEFS[f"custom_{_kind}_min_gb"] = (
        f"🎛 {_fa}: حداقل گیگ", "sales", "float")
    SETTING_DEFS[f"custom_{_kind}_max_gb"] = (
        f"🎛 {_fa}: حداکثر گیگ", "sales", "float")
    SETTING_DEFS[f"custom_{_kind}_days_options"] = (
        f"🎛 {_fa}: روز مجاز", "sales", "csv_ints_empty")
    SETTING_DEFS[f"custom_{_kind}_min_days"] = (
        f"🎛 {_fa}: حداقل روز", "sales", "int")
    SETTING_DEFS[f"custom_{_kind}_max_days"] = (
        f"🎛 {_fa}: حداکثر روز", "sales", "int")
    SETTING_DEFS[f"custom_{_kind}_panel_id"] = (
        f"🎛 {_fa}: شماره پنل", "sales", "int")
del _kind, _fa
SETTING_DEFS.update({
    "log_group_enabled": ("گروه لاگ: فعال", "notifications", "toggle"),
    "log_backup_destination": ("مقصد بکاپ", "notifications",
                               "choice:dm,group,both"),
    "log_low_credit_gb": ("هشدار اعتبار (گیگ)", "notifications",
                          "float"),
    "log_expiry_summary_days": ("خلاصه انقضا (روز)", "notifications",
                                "int"),
})
for _cat, _label in LOG_CATEGORIES:
    SETTING_DEFS[f"log_notify_{_cat}"] = (
        f"لاگ: {_label}", "notifications", "toggle")
del _cat, _label
SECRET_SETTING_KEYS = {k for k, v in SETTING_DEFS.items() if v[2] == "secret"}
SECRET_SETTING_KEYS.add("bot_token_override")
SECRET_SETTING_KEYS.add("sms_webhook_secret")


def mask_secret(value):
    return "••••" if value else "— تنظیم نشده —"


def valid_bot_token(token):
    return bool(re.fullmatch(r"\d{5,}:[A-Za-z0-9_\-]{30,}", (token or "").strip()))


def validate_setting(key, raw):
    """Return (ok, normalized_value, error_fa). Pure; unit-tested."""
    if key not in SETTING_DEFS:
        return False, "", "تنظیم ناشناخته است."
    kind = SETTING_DEFS[key][2]
    text = str(raw if raw is not None else "").strip()
    if kind not in ("text", "secret"):
        text = normalize_digits(text)
    if kind == "text":
        if key in ("welcome_text", "faq_text", "builder_welcome_text",
                   "builder_guide_text", "shop_about") and len(text) > 3500:
            return False, "", "متن حداکثر ۳۵۰۰ حرف باشد."
        if key == "support_username":
            text = text.lstrip("@")
            if text and not re.fullmatch(r"[A-Za-z0-9_]{3,32}", text):
                return False, "", "یوزرنیم معتبر نیست."
        return True, text, ""
    if kind == "secret":
        return True, text, ""
    if kind == "card":
        digits = digits_only(text)
        if digits and len(digits) != 16:
            return False, "", "شماره کارت باید ۱۶ رقم باشد."
        return True, digits, ""
    if kind == "toggle":
        if text in ("1", "روشن", "on", "true"):
            return True, "1", ""
        if text in ("0", "خاموش", "off", "false"):
            return True, "0", ""
        return False, "", "فقط 1 (روشن) یا 0 (خاموش)."
    if kind.startswith("choice:"):
        choices = kind.split(":", 1)[1].split(",")
        if text.lower() not in choices:
            return False, "", "یکی از این‌ها را بفرستید: " + "، ".join(choices)
        return True, text.lower(), ""
    if kind in ("csv_ints", "csv_ints_empty"):
        parts = [p.strip() for p in text.replace("،", ",").split(",") if p.strip()]
        if kind == "csv_ints_empty" and not parts:
            # Empty = customer types any day count within min/max.
            return True, "", ""
        if not parts or any(not p.isdigit() for p in parts):
            return False, "", "عددها را با کاما جدا کنید. مثال: 7,30,90"
        if kind == "csv_ints_empty":
            values = sorted({int(p) for p in parts})
            if any(v <= 0 or v > 3650 for v in values):
                return False, "", "روزها باید بین ۱ تا ۳۶۵۰ باشند."
            return True, ",".join(str(v) for v in values), ""
        return True, ",".join(str(int(p)) for p in parts), ""
    if kind in ("int", "percent"):
        cleaned = text.replace(",", "").replace("٬", "")
        if re.fullmatch(r"-?\d+", cleaned):
            value = int(cleaned)
        elif kind == "int":
            # «5000 تومان» / «۵ هزار» / «1 میلیون» must work in
            # settings too (referral reward could not be set).
            try:
                value = int(round(parse_amount(text, "price")))
            except ValueError:
                return False, "", "عدد صحیح بفرستید. مثال: 5000 یا ۵ هزار تومان"
        else:
            cleaned = cleaned.replace("٪", "").replace("%", "").strip()
            if not re.fullmatch(r"-?\d+", cleaned):
                return False, "", "عدد صحیح بفرستید."
            value = int(cleaned)
        if kind == "percent" and not 0 <= value <= 100:
            return False, "", "درصد باید بین ۰ تا ۱۰۰ باشد."
        if key in ("usd_rate_toman",) and value <= 0:
            return False, "", "باید بزرگ‌تر از صفر باشد."
        if key not in ("report_channel_id", "required_channel_id") and value < 0:
            return False, "", "نباید منفی باشد."
        return True, str(value), ""
    if kind == "float":
        try:
            value = float(text.replace(",", ".").replace("٫", "."))
        except ValueError:
            return False, "", "عدد بفرستید."
        if value < 0:
            return False, "", "نباید منفی باشد."
        return True, ("%g" % value), ""
    return True, text, ""


SEED_PLANS = [  # SAMPLES only: seeded INACTIVE (v3.0.0) so a fresh
    # shop never sells placeholder prices; admin edits + activates.
    ("اقتصادی (نمونه)", 10, 30, 99000, 1.2),
    ("پرفروش (نمونه)", 30, 30, 249000, 3.0),
    ("حرفه‌ای (نمونه)", 50, 30, 379000, 4.5),
    ("حجمی ۱۰۰ گیگ (نمونه)", 100, 30, 649000, 7.5),
]
# Pre-v3.0.0 seed tuples, for the migration that deactivates untouched
# samples on live DBs.
OLD_SEED_PLANS = [
    ("اقتصادی", 10, 30, 99000), ("پرفروش", 30, 30, 249000),
    ("حرفه‌ای", 50, 30, 379000), ("حجمی ۱۰۰ گیگ (نمونه)", 100, 30, 649000),
]

PLAN_KINDS = ("metered", "unlimited", "proxy", "dns")
# Plan-level Redox protocol for metered plans (dns is its own plan
# kind below, provisioned with proto="dns" by the driver).
PLAN_PROTOS = ("both", "xray", "wireguard", "openvpn")
PLAN_PROTO_FA = {"both": "همه پروتکل‌ها", "xray": "ایکس‌ری (Xray)",
                 "wireguard": "وایرگارد", "openvpn": "اوپن‌وی‌پی‌ان"}
PLAN_PROTO_ALIASES = {
    "both": "both", "all": "both", "همه": "both",
    "xray": "xray", "ایکس‌ری": "xray", "ایکسری": "xray",
    "wireguard": "wireguard", "wg": "wireguard",
    "وایرگارد": "wireguard",
    "openvpn": "openvpn", "ovpn": "openvpn",
    "اوپن‌وی‌پی‌ان": "openvpn", "اوپنویپی‌ان": "openvpn"}
PLAN_KIND_FA = {"metered": "حجمی", "unlimited": "نامحدود",
                "proxy": "پروکسی تلگرام", "dns": "DNS"}
PLAN_KIND_ICON = {"metered": "📦", "unlimited": "♾️", "proxy": "✈️",
                  "dns": "🌐"}
PLAN_KIND_ALIASES = {
    "metered": "metered", "حجمی": "metered",
    "unlimited": "unlimited", "نامحدود": "unlimited",
    "proxy": "proxy", "پروکسی": "proxy", "پروکسی تلگرام": "proxy",
    "dns": "dns", "دی‌ان‌اس": "dns", "دی ان اس": "dns"}


def plan_kind_token(part):
    """Canonical plan kind for one form field, or None.

    Accepts the bare kind («حجمی») and the way admins actually type
    it («پلن حجمی», «نوع: حجمی»)."""
    text = str(part or "").strip().lower().replace("‌", " ")
    text = re.sub(r"\s+", " ", text).strip(" :：()[]")
    text = re.sub(r"^(?:پلن|نوع(?:\s+پلن)?)\s*[:：]?\s*", "", text)
    aliases = {k.replace("‌", " "): v
               for k, v in PLAN_KIND_ALIASES.items()}
    return aliases.get(text)


def normalize_plan_add_parts(parts):
    """Reorder a plan-add form into name | kind | amount | days | …

    Live on Hero vpn (2026-12-17) the admin typed the plan name
    with its volume, then the kind, then the volume again:
    «تانل | 10 گیگ | حجمی | 10 گیگ | 30 روز | 60000 تومان» and
    the positional parser read «حجمی» as the days field. The kind
    may sit in field 2 or 3; fields before it are the plan name
    («تانل 10 گیگ»). When the amount is only before the kind and
    the days follow it («تانل | 10 گیگ | حجمی | 30 روز | …») the
    amount moves after the kind instead of into the name."""
    parts = [str(p).strip() for p in parts]
    kind_idx = next((i for i, p in enumerate(parts)
                     if plan_kind_token(p)), None)
    if kind_idx is None or kind_idx == 0 or kind_idx > 3:
        return parts
    kind = plan_kind_token(parts[kind_idx])
    if kind_idx == 1:
        return [parts[0], kind] + parts[2:]
    pre, post = parts[:kind_idx], parts[kind_idx + 1:]
    if post and re.search(r"روز|ماه|هفته|day|month|week",
                          post[0].lower()) and re.search(
            r"گیگ|مگ|دستگاه|gb|mb|device", pre[-1].lower()):
        return [" ".join(pre[:-1]).strip(), kind, pre[-1]] + post
    return [" ".join(pre).strip(), kind] + post


def _row_get(row, key, default=None):
    try:
        return row[key] if row is not None and key in row.keys() else default
    except Exception:
        return default


def plan_kind_of(plan):
    kind = str(_row_get(plan, "kind", "metered") or "metered").lower()
    return kind if kind in PLAN_KINDS else "metered"


def service_kind_of(service):
    kind = str(_row_get(service, "kind", "metered") or "metered").lower()
    return kind if kind in PLAN_KINDS else "metered"


def plan_spec_fa(plan):
    """One-line Persian spec: volume/devices/days by product kind."""
    kind = plan_kind_of(plan)
    days = _row_get(plan, "days") or 0
    if kind == "unlimited":
        devices = _row_get(plan, "devices") or 1
        return f"♾️ نامحدود | {devices} دستگاه | {days} روز"
    if kind == "proxy":
        return f"✈️ پروکسی تلگرام | {_row_get(plan, 'gb') or 0:g} گیگ | {days} روز"
    if kind == "dns":
        return f"🌐 DNS | {_row_get(plan, 'gb') or 0:g} گیگ | {days} روز"
    spec = f"📦 حجمی | {_row_get(plan, 'gb') or 0:g} گیگ | {days} روز"
    proto = str(_row_get(plan, "proto", "both") or "both").lower()
    if proto in PLAN_PROTO_FA and proto != "both":
        spec += f" | {PLAN_PROTO_FA[proto]}"
    return spec


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  tg_id INTEGER PRIMARY KEY, username TEXT DEFAULT '', first_name TEXT DEFAULT '',
  wallet INTEGER NOT NULL DEFAULT 0, discount_percent INTEGER NOT NULL DEFAULT 0,
  is_agent INTEGER NOT NULL DEFAULT 0, agent_price_per_gb INTEGER,
  referral_code TEXT UNIQUE, referred_by INTEGER, referral_rewarded INTEGER NOT NULL DEFAULT 0,
  test_used INTEGER NOT NULL DEFAULT 0, state TEXT DEFAULT '', state_data TEXT DEFAULT '{}',
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS plans(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, gb REAL NOT NULL,
  days INTEGER NOT NULL, price INTEGER NOT NULL, price_usd REAL,
  active INTEGER NOT NULL DEFAULT 1, sort INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL, kind TEXT NOT NULL,
  plan_id INTEGER, service_id INTEGER, amount INTEGER NOT NULL DEFAULT 0,
  gb REAL, days INTEGER, status TEXT NOT NULL, paid_via TEXT DEFAULT '',
  receipt_file_id TEXT DEFAULT '', card_last4 TEXT DEFAULT '',
  discount_code TEXT DEFAULT '', panel_username TEXT DEFAULT '',
  target_expire INTEGER, target_data_limit INTEGER,
  attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT DEFAULT '',
  created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS services(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL,
  panel_username TEXT UNIQUE NOT NULL, plan_id INTEGER, order_id INTEGER UNIQUE,
  sub_url TEXT DEFAULT '', gb REAL, days INTEGER, price INTEGER,
  is_test INTEGER NOT NULL DEFAULT 0, reminded_expiry INTEGER NOT NULL DEFAULT 0,
  reminded_traffic INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS codes(
  code TEXT PRIMARY KEY, kind TEXT NOT NULL,  -- discount | gift
  percent INTEGER NOT NULL DEFAULT 0, amount INTEGER NOT NULL DEFAULT 0,
  max_uses INTEGER NOT NULL DEFAULT 1, used_count INTEGER NOT NULL DEFAULT 0,
  active INTEGER NOT NULL DEFAULT 1, expires_at INTEGER, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS tickets(
  id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL,
  category TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'open',
  created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT, actor INTEGER, action TEXT NOT NULL,
  details TEXT DEFAULT '', created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class DB:
    def __init__(self, path):
        self.path = path
        self._settings_cache = None
        self._settings_cache_at = 0
        self.conn = sqlite3.connect(path, check_same_thread=False, timeout=10)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA busy_timeout=8000")
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")
        if self._fast_ready():
            # v3.1.0 speed mode: a staggered cron starts 4x/minute;
            # re-running the full schema + ~100 setting inserts +
            # plan seeding every 12s slot is pure startup latency.
            return
        self.conn.executescript(SCHEMA)
        for k, v in DEFAULT_SETTINGS.items():
            self.conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
        if not self.conn.execute("SELECT COUNT(*) FROM plans").fetchone()[0]:
            for i, (name, gb, days, price, usd) in enumerate(SEED_PLANS):
                self.conn.execute(
                    "INSERT INTO plans(name,gb,days,price,price_usd,sort,active)"
                    " VALUES(?,?,?,?,?,?,0)",
                    (name, gb, days, price, usd, i))
        self.conn.execute(
            "INSERT INTO meta(key,value) VALUES('db_fast_ready',?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (str(globals().get("VERSION", "")),))
        self.conn.commit()

    def _fast_ready(self):
        """True when this DB was fully seeded by the current version
        and already migrated (schema_version present): startup can
        skip schema/seed work. Any doubt -> full path."""
        try:
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key='db_fast_ready'"
            ).fetchone()
            if not row or row[0] != str(globals().get("VERSION", "")):
                return False
            row = self.conn.execute(
                "SELECT value FROM meta WHERE key='schema_version'"
            ).fetchone()
            if not row or int(row[0] or 0) < 10:
                return False
            tables = {r[0] for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            return {"users", "plans", "orders", "settings", "meta"} <= tables
        except Exception:
            return False

    # -- generic helpers -------------------------------------------------
    def _exec(self, sql, args=()):
        # Retry transient "database is locked" (cron overlap, WAL
        # checkpoint) instead of surfacing it to the user.
        for attempt in range(4):
            try:
                return self.conn.execute(sql, args)
            except sqlite3.OperationalError as e:
                if "locked" not in str(e) or attempt == 3:
                    raise
                time.sleep(0.25 * (attempt + 1))

    def one(self, sql, args=()):
        return self._exec(sql, args).fetchone()

    def all(self, sql, args=()):
        return self._exec(sql, args).fetchall()

    def run(self, sql, args=()):
        cur = self._exec(sql, args)
        self.conn.commit()
        return cur

    def setting(self, key, default=""):
        # Per-process cache: one cron cycle reads settings dozens of
        # times (brand, menu, texts...). The cycle is short and the
        # next staggered run re-reads, so staleness is bounded by
        # the cycle length; set_setting keeps the cache coherent.
        if self._settings_cache is None or \
                time.monotonic() - self._settings_cache_at > 30:
            try:
                self._settings_cache = {
                    r["key"]: r["value"] for r in
                    self.all("SELECT key,value FROM settings")}
                self._settings_cache_at = time.monotonic()
            except Exception:
                self._settings_cache = {}
        return self._settings_cache.get(key, default)

    def set_setting(self, key, value):
        self.run("INSERT INTO settings(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))
        if self._settings_cache is not None:
            self._settings_cache[key] = str(value)

    def audit(self, actor, action, details=""):
        # Never log secrets: callers pass ids/amounts only.
        self.run("INSERT INTO audit(actor,action,details,created_at) VALUES(?,?,?,?)",
                 (actor, action, str(details)[:500], now_ts()))

    def meta_get(self, key, default=""):
        row = self.one("SELECT value FROM meta WHERE key=?", (key,))
        return row["value"] if row else default

    def meta_set(self, key, value):
        self.run("INSERT INTO meta(key,value) VALUES(?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, str(value)))

    # -- users ------------------------------------------------------------
    def ensure_user(self, tg_id, username="", first_name="", referred_by=None):
        row = self.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        if row:
            if referred_by and referred_by != tg_id and \
                    not row["referred_by"] and self.one(
                        "SELECT 1 FROM users WHERE tg_id=?", (referred_by,)) \
                    and not self.one(
                        "SELECT 1 FROM orders WHERE tg_id=? AND "
                        "status='completed'", (tg_id,)):
                self.run("UPDATE users SET referred_by=? WHERE tg_id=?",
                         (referred_by, tg_id))
            if username or first_name:
                self.run("UPDATE users SET username=?, first_name=? WHERE tg_id=?",
                         (username or row["username"], first_name or row["first_name"], tg_id))
            return self.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        self.run(
            "INSERT INTO users(tg_id,username,first_name,referral_code,referred_by,created_at)"
            " VALUES(?,?,?,?,?,?)",
            (tg_id, username, first_name, f"MB{tg_id}",
             referred_by if referred_by and referred_by != tg_id and
             self.one("SELECT 1 FROM users WHERE tg_id=?", (referred_by,))
             else None, now_ts()))
        return self.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))

    def set_state(self, tg_id, state="", data=None):
        self.run("UPDATE users SET state=?, state_data=? WHERE tg_id=?",
                 (state, json.dumps(data or {}), tg_id))

    def state_data(self, user):
        try:
            return json.loads(user["state_data"] or "{}")
        except ValueError:
            return {}


# ---------------------------------------------------------------------------
# مشتی بات (MashtiBot) — core shop logic
# ---------------------------------------------------------------------------

import hashlib
import importlib


class _LazyModule:
    """Import-on-first-use proxy (v3.1.0 speed mode): a staggered
    cron process starts 4x/minute, so panels/qrgen/gateways are
    only loaded when a flow actually needs them, not to answer
    /start. bool() reflects importability for feature checks."""

    def __init__(self, name):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_module", None)
        object.__setattr__(self, "_failed", False)

    def _load(self):
        if self._module is None and not self._failed:
            try:
                object.__setattr__(
                    self, "_module", importlib.import_module(self._name))
            except Exception:
                object.__setattr__(self, "_failed", True)
        return self._module

    def __getattr__(self, item):
        module = self._load()
        if module is None:
            raise ImportError(f"module {self._name} unavailable")
        return getattr(module, item)

    def __bool__(self):
        return self._load() is not None


panel_drivers = _LazyModule("panels")
bank_sms = _LazyModule("bank_sms")
qrgen = _LazyModule("qrgen")
gateway_drivers = _LazyModule("gateways")

PROJECT_NAME = "MashtiBot"
PROJECT_NAME_FA = "مشتی بات"
VERSION = "3.6.8"
# Copyright (C) 2026 Taha Khosravi — GPL-3.0, see LICENSE.

# UI text structure: Persian primary; English keys ready for phase-2
# full localization. Premium emoji: Telegram custom emoji need a
# Premium owner account; premium_emoji() emits the entity-ready
# placeholder form and falls back to a normal emoji.
TEXTS = {
    "fa": {"buy": "🛒 خرید سرویس", "services": "📦 سرویس‌های من",
           "wallet": "💳 کیف پول", "support": "🎫 پشتیبانی",
           "code": "🎁 کد تخفیف", "test": "🧪 اکانت تست",
           "referral": "👥 دعوت دوستان", "custom_plan": "🎛 حجم دلخواه",
           "wheel": "🎡 گردونه", "faq": "❓ راهنما",
           "orders": "🧾 سفارش‌ها", "agent_panel": "🤝 نمایندگی",
           "admin": "🛠 مدیریت", "welcome": "به {brand} خوش آمدید 🌟",
           "balance": "💰 موجودی کیف پول", "home": "🏠 خانه",
           "no_service": "هنوز سرویسی ندارید.", "my_services": "سرویس‌های شما:"},
    "en": {"buy": "🛒 Buy service", "services": "📦 My services",
           "wallet": "💳 Wallet", "support": "🎫 Support",
           "code": "🎁 Gift / discount code", "test": "🧪 Test account",
           "referral": "👥 Invite friends", "custom_plan": "🎛 Custom volume",
           "wheel": "🎡 Lucky wheel", "faq": "❓ Help",
           "orders": "🧾 Orders & invoices", "agent_panel": "🤝 Agent panel",
           "admin": "🛠 Admin panel", "welcome": "Welcome to {brand} 🌟",
           "balance": "💰 Wallet balance", "home": "🏠 Main menu",
           "no_service": "You have no services yet.", "my_services": "Your services:"},
}


def render_table_markup(text):
    """Admin text tables: consecutive lines like |a|b| become an aligned
    monospace <pre> table (Faoxima-style message tables, no Premium
    needed). Other text passes through escaped by caller segments."""
    lines = str(text or "").splitlines()
    out, table = [], []
    def flush():
        if not table:
            return
        widths = [max(len(r[i]) for r in table) for i in range(len(table[0]))]
        rendered = []
        for r in table:
            rendered.append(" | ".join(c.ljust(widths[i])
                                        for i, c in enumerate(r)))
        out.append("<pre>" + "\n".join(rendered) + "</pre>")
        table.clear()
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("|") and stripped.endswith("|") and \
                stripped.count("|") >= 3:
            cells = [c.strip() for c in stripped.strip("|").split("|")]
            if all(set(c) <= set("-: ") for c in cells):
                continue
            table.append(cells)
        else:
            flush()
            out.append(line)
    flush()
    return "\n".join(out)


def parse_wireguard_config(content):
    """Extract a WireGuard .conf from subscription content: raw
    [Interface] text, base64 blob, or wireguard:// URI. Returns str|None."""
    import base64 as _b64
    text = str(content or "").strip()
    candidates = [text]
    for line in text.splitlines():
        line = line.strip()
        if line:
            candidates.append(line)
            try:
                candidates.append(_b64.b64decode(
                    line + "=" * (-len(line) % 4)).decode("utf-8", "ignore"))
            except Exception:
                pass
    for cand in candidates:
        if "[Interface]" in cand:
            start = cand.index("[Interface]")
            return cand[start:].strip() + "\n"
        if cand.startswith("wireguard://"):
            parsed = urllib.parse.urlparse(cand)
            q = urllib.parse.parse_qs(parsed.query)
            def one(key, default=""):
                return (q.get(key) or [default])[0]
            private = urllib.parse.unquote(parsed.username or "")
            address = one("address")
            if not private or not address:
                continue
            lines = ["[Interface]", f"PrivateKey = {private}",
                     f"Address = {address}"]
            if one("mtu"):
                lines.append(f"MTU = {one('mtu')}")
            if one("dns"):
                lines.append(f"DNS = {one('dns')}")
            lines += ["", "[Peer]"]
            if one("publickey"):
                lines.append(f"PublicKey = {one('publickey')}")
            if one("presharedkey"):
                lines.append(f"PresharedKey = {one('presharedkey')}")
            lines.append(f"Endpoint = {parsed.hostname}:{parsed.port or 51820}")
            lines.append("AllowedIPs = " + (one("allowedips") or "0.0.0.0/0, ::/0"))
            if one("keepalive"):
                lines.append(f"PersistentKeepalive = {one('keepalive')}")
            return "\n".join(lines) + "\n"
    return None


def usage_chart_png(points, brand="SHOP"):
    """Bar chart PNG of usage snapshots [(ts, used_gb), ...]."""
    width, height = 640, 360
    pixels = [bytearray(bytes((18, 24, 38)) * width)
              for _ in range(height)]
    def rect(x, y, w, h, color):
        row = bytes(color) * w
        for yy in range(max(0, y), min(height, y + h)):
            pixels[yy][x * 3:(x + w) * 3] = row
    rect(0, 0, width, 54, (13, 148, 136))
    values = [max(0.0, float(v)) for _, v in points] or [0.0]
    peak = max(values) or 1.0
    base, top = height - 40, 80
    slot = max(8, (width - 80) // max(1, len(values)))
    for i, value in enumerate(values):
        h = int((base - top) * value / peak)
        rect(40 + i * slot + 2, base - h, max(4, slot - 4), h,
             (45, 212, 191))
    rect(40, base, width - 80, 3, (148, 163, 184))
    return _png_bytes(width, height, pixels)

def premium_emoji(custom_emoji_id, fallback="⭐"):
    if custom_emoji_id:
        return f'<tg-emoji emoji-id="{custom_emoji_id}">{fallback}</tg-emoji>'
    return fallback

MIGRATIONS = [
    # (version, [sql...]) — idempotent: column adds are checked first.
    (2, ["CREATE TABLE IF NOT EXISTS panels("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,"
         " type TEXT NOT NULL, base_url TEXT DEFAULT '', cred_ref TEXT DEFAULT 'MAIN',"
         " options TEXT DEFAULT '{}', recipe TEXT DEFAULT '{}',"
         " active INTEGER NOT NULL DEFAULT 1, allow_lan INTEGER NOT NULL DEFAULT 0,"
         " last_health INTEGER, last_health_ok INTEGER, created_at INTEGER NOT NULL)",
         "CREATE TABLE IF NOT EXISTS stock("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, panel_id INTEGER, plan_id INTEGER,"
         " content TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'available',"
         " order_id INTEGER, created_at INTEGER NOT NULL)",
         "CREATE TABLE IF NOT EXISTS wallet_txns("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, tg_id INTEGER NOT NULL,"
         " amount INTEGER NOT NULL, reason TEXT DEFAULT '', order_id INTEGER,"
         " actor INTEGER, created_at INTEGER NOT NULL)",
         "CREATE TABLE IF NOT EXISTS test_claims("
         " tg_id INTEGER NOT NULL, panel_id INTEGER NOT NULL,"
         " PRIMARY KEY(tg_id, panel_id))",
         "CREATE TABLE IF NOT EXISTS rate_events("
         " tg_id INTEGER NOT NULL, action TEXT NOT NULL, ts INTEGER NOT NULL)",
         "CREATE TABLE IF NOT EXISTS cards("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL,"
         " name TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1,"
         " sort INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)",
         "CREATE TABLE IF NOT EXISTS scheduled_broadcasts("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL,"
         " segment TEXT DEFAULT 'all', send_at INTEGER NOT NULL,"
         " sent INTEGER NOT NULL DEFAULT 0, created_by INTEGER)"]),
]

MIGRATIONS.append(
    (3, ["CREATE TABLE IF NOT EXISTS cards("
         " id INTEGER PRIMARY KEY AUTOINCREMENT, number TEXT NOT NULL,"
         " name TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1,"
         " sort INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)"]))

# v1.2.0 menu layout editor: settings-only (menu_style etc. arrive via
# DEFAULT_SETTINGS INSERT OR IGNORE; layout JSON keys are created on
# first edit, absent = default v1.1.0 layout). No table changes.
MIGRATIONS.append((4, []))

# v1.3.0: usage snapshots for charts (additive).
MIGRATIONS.append((5, [
    "CREATE TABLE IF NOT EXISTS usage_snapshots("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, service_id INTEGER NOT NULL,"
    " used_bytes INTEGER NOT NULL DEFAULT 0,"
    " limit_bytes INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)"]))

MIGRATIONS.append((6, [
    "CREATE TABLE IF NOT EXISTS tenants("
    " id INTEGER PRIMARY KEY AUTOINCREMENT, owner_id INTEGER NOT NULL,"
    " bot_id INTEGER UNIQUE, username TEXT DEFAULT '',"
    " display_name TEXT DEFAULT '', brand TEXT DEFAULT '',"
    " token TEXT DEFAULT '', token_hash TEXT DEFAULT '',"
    " db_path TEXT DEFAULT '', status TEXT NOT NULL DEFAULT 'pending',"
    " update_offset INTEGER NOT NULL DEFAULT 0,"
    " created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL,"
    " expires_at INTEGER, last_error TEXT DEFAULT '',"
    " last_polled INTEGER, error_notified INTEGER NOT NULL DEFAULT 0)",
    "CREATE INDEX IF NOT EXISTS idx_tenants_owner ON tenants(owner_id,status)",
    "CREATE INDEX IF NOT EXISTS idx_tenants_token_hash ON tenants(token_hash)",
]))

MIGRATIONS.append((7, [
    # v2.1.0 admin dashboard: indexes for KPI/list queries.
    "CREATE INDEX IF NOT EXISTS idx_orders_status_created"
    " ON orders(status,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_orders_created ON orders(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_users_created ON users(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tickets_status_created"
    " ON tickets(status,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_created ON audit(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tenants_status_created"
    " ON tenants(status,created_at)",
    "CREATE INDEX IF NOT EXISTS idx_stock_status ON stock(status)",
    "CREATE INDEX IF NOT EXISTS idx_codes_created ON codes(created_at)",
]))

MIGRATIONS.append((8, []))  # v3.0.0 quality overhaul (see migrate)

# v3.3.0: Redox unlimited + Telegram-proxy products. Column adds
# below carry the schema; defaults keep every existing plan/service
# 'metered', so old DBs migrate in place with no data loss.
MIGRATIONS.append((9, []))

# v3.5.0: plan-level Redox protocol (both|xray|wireguard|openvpn).
MIGRATIONS.append((10, []))

# v3.5.0 phase 2: custom volume + DNS product kind. Settings-only
# plus panels.last_credit_gb (last known Redox credit for the admin
# dashboard; NULL = never read). plans/services/orders kind columns
# already hold free text, so 'dns' needs no column change.
MIGRATIONS.append((11, []))

# v3.5.0 phase 3: private admin log group. Settings-only (log_*
# keys via DEFAULT_SETTINGS) plus meta dedupe markers
# (log_group_fail_notified, log_low_credit_alerted:<panel>,
# log_expiry_summary_day); no table/column change.
MIGRATIONS.append((12, []))

# v3.6.0: bank-SMS auto-approval.  One row per received SMS
# (fingerprint UNIQUE = replay/duplicate guard); raw SMS text is
# never stored, only parsed fields + a hash.
MIGRATIONS.append((13, [
    "CREATE TABLE IF NOT EXISTS sms_events("
    " id INTEGER PRIMARY KEY AUTOINCREMENT,"
    " fingerprint TEXT UNIQUE NOT NULL, tracking TEXT DEFAULT '',"
    " amount INTEGER NOT NULL DEFAULT 0, sender TEXT DEFAULT '',"
    " source TEXT DEFAULT '', status TEXT NOT NULL DEFAULT '',"
    " order_id INTEGER, created_at INTEGER NOT NULL)",
    "CREATE INDEX IF NOT EXISTS idx_sms_events_created"
    " ON sms_events(created_at)",
]))

COLUMN_ADDS = [
    ("users", "banned", "INTEGER NOT NULL DEFAULT 0"),
    ("users", "note", "TEXT DEFAULT ''"),
    ("plans", "panel_id", "INTEGER DEFAULT 1"),
    ("plans", "category", "TEXT DEFAULT 'عمومی'"),
    ("orders", "panel_id", "INTEGER DEFAULT 1"),
    ("orders", "reserve_for_service_id", "INTEGER"),
    ("services", "panel_id", "INTEGER DEFAULT 1"),
    ("services", "external_id", "TEXT DEFAULT ''"),
    ("services", "status", "TEXT DEFAULT 'active'"),
    ("services", "auto_renew", "INTEGER NOT NULL DEFAULT 0"),
    # v1.1.0: panel credentials entered in-bot (env stays fallback)
    ("panels", "username", "TEXT DEFAULT ''"),
    ("panels", "password", "TEXT DEFAULT ''"),
    ("panels", "token", "TEXT DEFAULT ''"),
    ("panels", "api_key", "TEXT DEFAULT ''"),
    # v1.3.0
    ("orders", "receipt_unique_id", "TEXT DEFAULT ''"),
    ("orders", "gateway_authority", "TEXT DEFAULT ''"),
    ("services", "devices", "INTEGER NOT NULL DEFAULT 1"),
    ("stock", "category", "TEXT DEFAULT 'normal'"),
    ("orders", "tenant_id", "INTEGER"),
    # v2.1.0 cached tenant stats (platform list never opens tenant DBs)
    ("tenants", "cached_users", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "cached_orders", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "cached_services", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "cached_revenue", "INTEGER NOT NULL DEFAULT 0"),
    ("tenants", "stats_cached_at", "INTEGER"),
    ("orders", "refunded", "INTEGER NOT NULL DEFAULT 0"),
    # v3.3.0 product kinds: metered | unlimited | proxy
    ("plans", "kind", "TEXT NOT NULL DEFAULT 'metered'"),
    ("plans", "devices", "INTEGER NOT NULL DEFAULT 1"),
    ("services", "kind", "TEXT NOT NULL DEFAULT 'metered'"),
    ("services", "expires_at", "INTEGER"),
    ("services", "details", "TEXT DEFAULT '{}'"),
    ("orders", "product_kind", "TEXT NOT NULL DEFAULT 'metered'"),
    ("orders", "devices", "INTEGER"),
    ("tickets", "body", "TEXT DEFAULT ''"),
    # v3.5.0 plan-level Redox protocol
    ("plans", "proto", "TEXT NOT NULL DEFAULT 'both'"),
    # v3.5.0 phase 2: last known Redox credit (dashboard, no live call)
    ("panels", "last_credit_gb", "REAL"),
]


def migrate(db: DB):
    # v3.1.0 fast path: already migrated by this exact version ->
    # skip column PRAGMAs, setting inserts and sample-plan scans on
    # every staggered cron start. Version change re-runs fully.
    if db.meta_get("migrate_fast_ready") == VERSION and \
            int(db.meta_get("schema_version", "0") or 0) >= \
            max(v for v, _ in MIGRATIONS):
        return
    current = int(db.meta_get("schema_version", "1") or 1)
    for version, statements in MIGRATIONS:
        if version > current:
            for sql in statements:
                db.conn.execute(sql)
            db.meta_set("schema_version", version)
    for table, column, decl in COLUMN_ADDS:
        cols = [r[1] for r in db.conn.execute(f"PRAGMA table_info({table})")]
        if cols and column not in cols:
            db.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")
    for sql in ("CREATE INDEX IF NOT EXISTS idx_services_status"
                " ON services(status)",
                "CREATE INDEX IF NOT EXISTS idx_stock_panel_status_cat"
                " ON stock(panel_id,status,category)"):
        try:
            db.conn.execute(sql)
        except Exception:
            pass
    # New settings keys on old DBs (additive, never overwrite).
    for k, v in DEFAULT_SETTINGS.items():
        db.conn.execute("INSERT OR IGNORE INTO settings(key,value) VALUES(?,?)", (k, v))
    # v3.0.0: deactivate untouched pre-v3 sample plans (exact seed
    # name/size/price and never ordered) so customers never see or buy
    # placeholder prices; mark them clearly as samples for the admin.
    try:
        for name, gb, days, price in OLD_SEED_PLANS:
            db.conn.execute(
                "UPDATE plans SET active=0, "
                "name=CASE WHEN name LIKE '%(نمونه)%' THEN name "
                "ELSE name || ' (نمونه)' END "
                "WHERE name=? AND gb=? AND days=? AND price=? AND active=1 "
                "AND id NOT IN (SELECT plan_id FROM orders "
                "WHERE plan_id IS NOT NULL)",
                (name, gb, days, price))
    except Exception:
        pass
    # Seed the cards table from the legacy single-card settings.
    try:
        if not db.conn.execute("SELECT COUNT(*) FROM cards").fetchone()[0]:
            legacy = db.setting("card_number")
            if legacy:
                db.conn.execute(
                    "INSERT INTO cards(number,name,sort,created_at) VALUES(?,?,0,?)",
                    (legacy, db.setting("card_name"), now_ts()))
    except Exception:
        pass
    db.meta_set("migrate_fast_ready", VERSION)
    db._settings_cache = None  # defaults may have been inserted above
    db.conn.commit()


def mask_id(tg_id):
    s = str(tg_id)
    return s[:2] + "***" + s[-2:] if len(s) > 4 else "***"


class ShopBot:
    def __init__(self, db: DB, tg, cfg: Config, transport=None,
                 telegram_factory=None, tenant_id=None):
        self.db, self.tg, self.cfg = db, tg, cfg
        self.transport = transport
        self.telegram_factory = telegram_factory or (lambda token: Telegram(token))
        self.tenant_id = tenant_id
        self.env_token = getattr(cfg, "env_token", "") or cfg.bot_token
        self.builder_mode = bool(getattr(cfg, "builder_mode", False))
        migrate(db)
        if self.builder_mode:
            self._protect_registry_db()
        self._drivers = {}
        self.ensure_default_panel()
        self._quiet_unconfigured_panels()

    # -- panels ---------------------------------------------------------
    def ensure_default_panel(self):
        if self.db.one("SELECT COUNT(*) c FROM panels")["c"]:
            return
        # A fresh install has no panel yet: the placeholder row must
        # start INACTIVE. Before v3.6.1 it started active, the
        # health check failed it within minutes, and every new bot
        # showed «پنل اصلی (پاسارگارد) خراب (فروش متوقف)» forever.
        env_credential = any(os.environ.get(name) for name in (
            "PANEL_MAIN_USERNAME", "PANEL_MAIN_PASSWORD",
            "PANEL_MAIN_TOKEN", "PANEL_MAIN_API_KEY",
            "PASARGUARD_ADMIN_USERNAME", "PASARGUARD_ADMIN_PASSWORD",
            "PASARGUARD_API_TOKEN", "PASARGUARD_API_KEY"))
        configured = bool(self.cfg.panel_base_url and
                          (self.cfg.panel_username or
                           self.cfg.panel_password or env_credential))
        self.db.run(
            "INSERT INTO panels(id,name,type,base_url,cred_ref,options,"
            "active,created_at) VALUES(1,?,?,?,?,?,?,?)",
            ("پنل اصلی", "pasarguard", self.cfg.panel_base_url, "MAIN",
             json.dumps({"group_ids": self.cfg.panel_group_ids,
                         "group_name": self.cfg.panel_group_name,
                         "expire_format": self.cfg.panel_expire_format}),
             1 if configured else 0, now_ts()))

    def panel_is_configured(self, panel):
        """True when a panel row has enough to even attempt a
        connection (base URL + some credential, in DB or env).
        Unconfigured placeholders are not 'broken' — they are simply
        not set up yet, and must stay quiet everywhere."""
        if not panel:
            return False
        ptype = (panel["type"] or "").lower()
        if ptype == "manual":
            return True
        keys = panel.keys()

        def val(col):
            return str(panel[col] or "").strip() if col in keys else ""

        has_credential = any(val(c) for c in
                             ("username", "password", "token", "api_key"))
        if not has_credential:
            ref = re.sub(r"[^A-Z0-9]", "_",
                         (val("cred_ref") or "MAIN").upper())
            names = [f"PANEL_{ref}_{kind}" for kind in
                     ("USERNAME", "PASSWORD", "TOKEN", "API_KEY")]
            if ref == "MAIN":
                names += ["PASARGUARD_ADMIN_USERNAME",
                          "PASARGUARD_ADMIN_PASSWORD",
                          "PASARGUARD_API_TOKEN", "PASARGUARD_API_KEY"]
            has_credential = any(os.environ.get(n) for n in names) or \
                bool(self.cfg.panel_username or self.cfg.panel_password)
        if ptype == "redox":
            return has_credential
        if self._cpw_is_custom_panel(panel):
            recipe = val("recipe")
            return bool(val("base_url") or
                        (recipe and recipe not in ("{}", "null")))
        base = val("base_url") or (self.cfg.panel_base_url
                                   if ptype == "pasarguard" else "")
        return bool(base and has_credential)

    def _quiet_unconfigured_panels(self):
        """Existing installs: deactivate placeholder panels that were
        never configured so their broken-panel alert disappears.
        Configured panels (even dead ones) are never touched."""
        try:
            rows = self.db.all("SELECT * FROM panels WHERE active=1")
        except Exception:
            return
        for panel in rows:
            if not self.panel_is_configured(panel):
                self.db.run("UPDATE panels SET active=0 WHERE id=?",
                            (panel["id"],))

    def panel_row(self, panel_id):
        return self.db.one("SELECT * FROM panels WHERE id=?", (panel_id or 1,))

    def driver_for(self, panel_id):
        panel_id = panel_id or 1
        if panel_id in self._drivers:
            return self._drivers[panel_id]
        row = self.panel_row(panel_id)
        if not row:
            raise panel_drivers.PanelError(f"panel {panel_id} not found")
        keys = row.keys()
        credentials = {kind: (row[col] or "") for kind, col in
                       (("USERNAME", "username"), ("PASSWORD", "password"),
                        ("TOKEN", "token"), ("API_KEY", "api_key"))
                       if col in keys}
        cfg = panel_drivers.PanelConfig(
            type=row["type"], name=row["name"], base_url=row["base_url"] or "",
            cred_ref=row["cred_ref"] or "MAIN",
            options=json.loads(row["options"] or "{}"),
            recipe=json.loads(row["recipe"] or "{}"),
            allow_lan=bool(row["allow_lan"]), credentials=credentials)
        driver = panel_drivers.make_driver(cfg, transport=self.transport)
        self._drivers[panel_id] = driver
        return driver

    def panel_healthy(self, panel_id):
        row = self.panel_row(panel_id)
        if not row or not row["active"]:
            return False
        if row["type"] == "manual":
            return True
        # Unknown health does not block the first sale, and a stale
        # "ok" is trusted until the periodic check says otherwise.
        # But a KNOWN-broken panel (last test failed) stays blocked
        # until a test/reconnect succeeds — before v3.5 the 5-minute
        # cache expiry silently re-opened sales on a dead panel.
        if row["last_health_ok"] is not None and not row["last_health_ok"]:
            return False
        return True

    # -- product kinds ------------------------------------------------------
    def validate_plan_kind_panel(self, kind, panel_id):
        """Persian error or None: unlimited/proxy/dns are Redox-only."""
        kind = str(kind or "metered").lower()
        if kind not in PLAN_KINDS:
            return "نوع پلن معتبر نیست؛ یکی از این‌ها: metered (حجمی)، unlimited (نامحدود)، proxy (پروکسی تلگرام)، dns (DNS)."
        if kind in ("unlimited", "proxy", "dns"):
            panel = self.panel_row(panel_id)
            if not panel or (panel["type"] or "").lower() != "redox":
                return (f"پلن {PLAN_KIND_FA[kind]} فقط روی پنل ردوکس "
                        "قابل فروش است؛ اول یک پنل ردوکس وصل کنید و "
                        "شماره همان پنل را بدهید.")
        return None

    def validate_plan_values(self, kind, gb, days, price, devices,
                             panel_id, price_usd=None, proto=None):
        """Shared admin validation for all three product kinds.
        Returns Persian error or None."""
        kind = str(kind or "metered").lower()
        error = self.validate_plan_kind_panel(kind, panel_id)
        if error:
            return error
        if not 1 <= int(days or 0) <= 3650:
            return "مدت پلن باید بین ۱ تا ۳۶۵۰ روز باشد."
        if int(price or 0) < 0:
            return "قیمت نمی‌تواند منفی باشد."
        proto = str(proto or "both").lower()
        if proto not in PLAN_PROTOS:
            return ("پروتکل پلن یکی از این‌هاست: both (همه)، xray، "
                    "wireguard، openvpn.")
        if proto != "both":
            if kind != "metered":
                return "پروتکل فقط برای پلن حجمی قابل انتخاب است."
            panel = self.panel_row(panel_id)
            if not panel or (panel["type"] or "").lower() != "redox":
                return ("انتخاب پروتکل (ایکس‌ری/وایرگارد/اوپن‌وی‌پی‌ان) "
                        "فقط روی پنل ردوکس ممکن است؛ برای این پنل "
                        "proto=both بگذارید.")
        if price_usd is not None and \
                (not math.isfinite(price_usd) or price_usd < 0):
            return "قیمت دلاری معتبر نیست."
        if kind == "unlimited":
            if not 1 <= int(devices or 0) <= 10:
                return "تعداد دستگاه پلن نامحدود باید حداقل ۱ باشد."
        elif not math.isfinite(float(gb or 0)) or not 0 < float(gb) <= 1000:
            return "حجم پلن باید بیشتر از صفر و حداکثر ۱۰۰۰ گیگ باشد."
        return None

    # -- pricing ----------------------------------------------------------
    def plan_price(self, user, plan):
        """Toman price for this user: dynamic USD mode, agent per-GB,
        agent/user discount — in that order."""
        if self.db.setting("currency_mode") == "usd" and plan["price_usd"]:
            rate = int(self.db.setting("usd_rate_toman", "90000") or 90000)
            coefficient = 1.0
            panel = self.panel_row(plan["panel_id"]) \
                if "panel_id" in plan.keys() else None
            if panel:
                try:
                    coefficient = float(json.loads(
                        panel["options"] or "{}").get("usd_coefficient", 1))
                except Exception:
                    coefficient = 1.0
            price = int(round(float(plan["price_usd"]) * rate * coefficient))
        else:
            price = int(plan["price"])
        if user["is_agent"] and user["agent_price_per_gb"] and \
                plan_kind_of(plan) == "metered":
            # Agent per-GB pricing only makes sense for metered plans;
            # unlimited/proxy keep their retail price (minus discount).
            price = int(round(float(plan["gb"]) * int(user["agent_price_per_gb"])))
        price = discounted(price, user["discount_percent"])
        first_pct = int(self.db.setting("first_purchase_discount_percent", "0") or 0)
        if first_pct:
            bought = self.db.one(
                "SELECT COUNT(*) c FROM orders WHERE tg_id=? AND status='completed' "
                "AND kind='buy'", (user["tg_id"],))["c"]
            if not bought:
                price = discounted(price, first_pct)
        return price

    def custom_plan_price(self, user, gb, days):
        """Tiered custom builder: per-GB + per-day, volume tiers."""
        per_gb = int(self.db.setting("custom_price_per_gb", "9000") or 9000)
        per_day = int(self.db.setting("custom_price_per_day", "1500") or 1500)
        tier2_gb = float(self.db.setting("custom_tier2_gb", "100") or 100)
        tier1_gb = float(self.db.setting("custom_tier1_gb", "50") or 50)
        if gb >= tier2_gb:
            pct = int(self.db.setting("custom_tier2_discount_percent", "30") or 0)
            per_gb = int(per_gb * (100 - pct) / 100)
        elif gb >= tier1_gb:
            pct = int(self.db.setting("custom_tier1_discount_percent", "15") or 0)
            per_gb = int(per_gb * (100 - pct) / 100)
        price = int(round(gb * per_gb + days * per_day))
        return discounted(price, user["discount_percent"])

    # -- custom volume (حجم دلخواه) --------------------------------------
    def custom_config(self, kind):
        """Normalized admin config for one custom-volume type."""
        kind = str(kind or "").lower()
        if kind not in CUSTOM_KINDS:
            return None
        s = self.db.setting
        def _int(key, default=0):
            try:
                return int(float(s(key, str(default)) or default))
            except (TypeError, ValueError):
                return default
        def _float(key, default=0.0):
            try:
                return float(s(key, str(default)) or default)
            except (TypeError, ValueError):
                return default
        price_per_gb = _int(f"custom_{kind}_price_per_gb")
        price_per_day = _int(f"custom_{kind}_price_per_day")
        if kind == "metered" and not price_per_gb:
            # Legacy pricing until the admin sets the new per-GB price.
            price_per_gb = _int("custom_price_per_gb", 9000)
            if not price_per_day:
                price_per_day = _int("custom_price_per_day", 1500)
        days_options = []
        for part in str(s(f"custom_{kind}_days_options", "")
                        or "").replace("،", ",").split(","):
            part = normalize_digits(part).strip()
            if part.isdigit() and 1 <= int(part) <= 3650:
                days_options.append(int(part))
        return {
            "kind": kind,
            "enabled": s("custom_plan_enabled", "1") == "1" and
                       s(f"custom_{kind}_enabled", "0") == "1",
            "price_per_gb": price_per_gb,
            "price_per_day": price_per_day,
            "min_gb": _float(f"custom_{kind}_min_gb", 1),
            "max_gb": _float(f"custom_{kind}_max_gb", 1000),
            "days_options": sorted(set(days_options)),
            "min_days": _int(f"custom_{kind}_min_days", 1),
            "max_days": _int(f"custom_{kind}_max_days", 365),
            "panel_id": _int(f"custom_{kind}_panel_id"),
            "rounding": _int("custom_rounding_toman", 1000),
        }

    def custom_panel_id(self, kind, cfg=None):
        """Panel a custom purchase provisions on, or None.

        Admin-chosen panel wins (validated: exists; proxy/DNS must be
        Redox). 0 = automatic: metered -> panel 1 if healthy else the
        first healthy panel; proxy/DNS -> first healthy Redox panel.
        Health itself is checked by the caller (panel_healthy)."""
        cfg = cfg or self.custom_config(kind)
        if not cfg:
            return None
        if cfg["panel_id"]:
            panel = self.panel_row(cfg["panel_id"])
            if not panel:
                return None
            if kind in ("proxy", "dns") and \
                    (panel["type"] or "").lower() != "redox":
                return None
            return panel["id"]
        if kind == "metered":
            if self.panel_healthy(1):
                return 1
            for panel in self.db.all(
                    "SELECT * FROM panels WHERE active=1 ORDER BY id"):
                if self.panel_healthy(panel["id"]):
                    return panel["id"]
            return 1 if self.panel_row(1) else None
        for panel in self.db.all(
                "SELECT * FROM panels WHERE active=1 AND "
                "lower(type)='redox' ORDER BY id"):
            if self.panel_healthy(panel["id"]):
                return panel["id"]
        return None

    def custom_available(self, kind):
        """(ok, cfg, panel_id): enabled + priced + sane limits +
        a healthy panel. Shop entry visibility and checkout guard."""
        cfg = self.custom_config(kind)
        if not cfg or not cfg["enabled"] or cfg["price_per_gb"] <= 0:
            return False, cfg, None
        if not (0 < cfg["min_gb"] <= cfg["max_gb"] <= 1000) or \
                not (1 <= cfg["min_days"] <= cfg["max_days"] <= 3650):
            return False, cfg, None
        panel_id = self.custom_panel_id(kind, cfg)
        if not panel_id or not self.panel_healthy(panel_id):
            return False, cfg, panel_id
        return True, cfg, panel_id

    def custom_available_kinds(self):
        return [k for k in CUSTOM_KINDS if self.custom_available(k)[0]]

    def validate_custom_volume(self, kind, gb, days, cfg=None):
        """Persian error or None for a customer GB/days choice."""
        cfg = cfg or self.custom_config(kind)
        if not cfg:
            return "نوع سرویس دلخواه معتبر نیست."
        if gb is None or not math.isfinite(float(gb)) or \
                not cfg["min_gb"] <= float(gb) <= cfg["max_gb"]:
            return (f"حجم باید بین {cfg['min_gb']:g} تا "
                    f"{cfg['max_gb']:g} گیگ باشد.")
        if days is None or int(days) != days or \
                not cfg["min_days"] <= int(days) <= cfg["max_days"]:
            return (f"مدت باید بین {cfg['min_days']} تا "
                    f"{cfg['max_days']} روز باشد.")
        if cfg["days_options"] and int(days) not in cfg["days_options"]:
            allowed = "، ".join(str(d) for d in cfg["days_options"])
            return f"مدت‌های مجاز: {allowed} روز."
        return None

    def custom_volume_price(self, user, kind, gb, days, cfg=None):
        """(total, breakdown dict) for custom volume.

        GB x per-GB (+ days x per-day when the admin priced days);
        metered keeps agent per-GB pricing and the legacy volume
        tiers; then user discount, first-purchase discount, and
        rounding UP to the configured step. Discount codes apply on
        top at preview (same as plan checkout)."""
        cfg = cfg or self.custom_config(kind)
        per_gb = cfg["price_per_gb"]
        agent = bool(user["is_agent"] and user["agent_price_per_gb"]
                     and kind == "metered")
        if agent:
            per_gb = int(user["agent_price_per_gb"])
        elif kind == "metered":
            tier2 = float(self.db.setting("custom_tier2_gb", "100") or 100)
            tier1 = float(self.db.setting("custom_tier1_gb", "50") or 50)
            pct = 0
            if gb >= tier2:
                pct = int(self.db.setting(
                    "custom_tier2_discount_percent", "30") or 0)
            elif gb >= tier1:
                pct = int(self.db.setting(
                    "custom_tier1_discount_percent", "15") or 0)
            if pct:
                per_gb = int(per_gb * (100 - pct) / 100)
        gb_total = gb * per_gb
        day_total = days * cfg["price_per_day"]
        price = int(math.ceil(gb_total + day_total - 1e-9))
        price = discounted(price, user["discount_percent"])
        first_pct = int(self.db.setting(
            "first_purchase_discount_percent", "0") or 0)
        if first_pct:
            bought = self.db.one(
                "SELECT COUNT(*) c FROM orders WHERE tg_id=? AND "
                "status='completed' AND kind='buy'",
                (user["tg_id"],))["c"]
            if not bought:
                price = discounted(price, first_pct)
        total = round_up_price(price, cfg["rounding"])
        return total, {"per_gb": per_gb, "per_day": cfg["price_per_day"],
                       "gb_total": int(round(gb_total)),
                       "day_total": int(round(day_total)),
                       "rounding": cfg["rounding"], "agent": agent}

    def service_renew_amount(self, user, service, plan=None):
        """Renewal price: plan price, else custom-volume price for a
        plan-less (custom-bought) service, else legacy extra-GB."""
        if plan:
            return self.plan_price(user, plan)
        cfg = self._custom_renew_cfg(service)
        if cfg and service["gb"]:
            total, _b = self.custom_volume_price(
                user, service_kind_of(service),
                float(service["gb"]), int(service["days"] or 30), cfg)
            return total
        return self.extra_price(user, service["gb"] or 0)

    def extra_time_price(self, user, days):
        per_day = int(self.db.setting("extra_price_per_day", "1500") or 1500)
        return discounted(int(round(days * per_day)), user["discount_percent"])

    def extra_price(self, user, gb):
        per_gb = int(self.db.setting("extra_price_per_gb", "8000") or 8000)
        if user["is_agent"] and user["agent_price_per_gb"]:
            per_gb = int(user["agent_price_per_gb"])
        return discounted(int(round(gb * per_gb)), user["discount_percent"])

    # -- wallet -----------------------------------------------------------
    def wallet_change(self, tg_id, amount, reason, order_id=None, actor=None):
        self.db.run("UPDATE users SET wallet=wallet+? WHERE tg_id=?", (amount, tg_id))
        self.db.run("INSERT INTO wallet_txns(tg_id,amount,reason,order_id,actor,created_at)"
                    " VALUES(?,?,?,?,?,?)",
                    (tg_id, amount, reason, order_id, actor, now_ts()))

    # -- orders -------------------------------------------------------------
    def new_panel_username(self, tg_id):
        return f"mb_{tg_id}_{secrets.token_hex(3)}"

    def create_order(self, tg_id, kind, amount, plan=None, service=None,
                     gb=None, days=None, panel_id=1, paid_via="card",
                     discount_code="", reserve_for=None,
                     product_kind=None):
        panel_username = ""
        if kind in ("buy", "test", "admin_create"):
            panel_username = self.new_panel_username(tg_id)
        if product_kind not in PLAN_KINDS:
            product_kind = plan_kind_of(plan) if plan else \
                service_kind_of(service) if service else "metered"
        devices = (_row_get(plan, "devices") if plan else
                   _row_get(service, "devices") if service else None)
        cur = self.db.run(
            "INSERT INTO orders(tg_id,kind,plan_id,service_id,amount,gb,days,status,"
            "paid_via,discount_code,panel_username,panel_id,reserve_for_service_id,"
            "product_kind,devices,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (tg_id, kind, plan["id"] if plan else None,
             service["id"] if service else None, int(amount),
             gb if gb is not None else (plan["gb"] if plan else None),
             days if days is not None else (plan["days"] if plan else None),
             "awaiting_receipt" if paid_via == "card" else "provisioning",
             paid_via, discount_code, panel_username, panel_id, reserve_for,
             product_kind, devices, now_ts(), now_ts()))
        order = self.db.one("SELECT * FROM orders WHERE id=?",
                            (cur.lastrowid,))
        self.log_order_event(order, "created")
        return order

    def _claim_order(self, order_id, from_statuses):
        marks = ",".join("?" * len(from_statuses))
        cur = self.db.conn.execute(
            f"UPDATE orders SET status='provisioning', updated_at=? "
            f"WHERE id=? AND status IN ({marks})",
            (now_ts(), order_id, *from_statuses))
        self.db.conn.commit()
        return cur.rowcount == 1

    def provision_order(self, order_id, actor=None):
        """Idempotent provisioning. Safe to call repeatedly / after a
        crash: panel usernames are pre-assigned, existing panel users
        are reused, renew/extra use absolute target values stored
        before the panel call, wallet credit happens in the same
        state transition that completes a top-up order."""
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not order:
            return False, "سفارش پیدا نشد."
        if order["status"] == "completed":
            return True, "قبلاً انجام شده."
        if order["status"] == "reserved":
            return False, "سفارش رزرو است و هنوز فعال نشده."
        if not self._claim_order(order_id,
                                 ("pending_review", "provision_failed", "provisioning")):
            order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
            return (order["status"] == "completed"), f"وضعیت سفارش: {order['status']}"
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        try:
            result = self._provision_claimed(order, actor)
        except Exception as e:
            self.db.run("UPDATE orders SET status='provision_failed', attempts=attempts+1,"
                        " last_error=?, updated_at=? WHERE id=?",
                        (str(e)[:400], now_ts(), order_id))
            self.db.audit(actor, "provision_failed", f"order={order_id} err={e}")
            self.alert_admins(f"⚠️ خطا در تحویل سفارش #{order_id}: {esc(e)}\n"
                              "از پنل مدیریت می‌توانید دوباره تلاش کنید.")
            self.log_order_event(
                self.db.one("SELECT * FROM orders WHERE id=?",
                            (order_id,)), "failed")
            return False, f"خطا در تحویل: {e}"
        self.db.run("UPDATE orders SET status='completed', updated_at=? WHERE id=?",
                    (now_ts(), order_id))
        self.db.audit(actor, "provision_completed", f"order={order_id} kind={order['kind']}")
        self._after_completed(order)
        return True, result

    def _provision_claimed(self, order, actor):
        kind, tg_id = order["kind"], order["tg_id"]
        if kind == "wallet_topup":
            # Credit exactly once: only the claim winner reaches here,
            # and a completed order never re-enters.
            self.wallet_change(tg_id, order["amount"], "شارژ کیف پول",
                               order_id=order["id"], actor=actor)
            self.notify(tg_id, f"✅ کیف پول شما {fmt_toman(order['amount'])} شارژ شد.")
            return "کیف پول شارژ شد."
        if kind in ("buy", "test", "admin_create"):
            return self._provision_new_service(order)
        if kind in ("renew", "extra", "extra_time", "reserve"):
            return self._provision_extend(order)
        if kind == "builder_create":
            tenant_id = order["tenant_id"] if "tenant_id" in order.keys() else None
            if not tenant_id:
                raise panel_drivers.PanelError("درخواست ساخت ربات پیدا نشد")
            ok, message = self.activate_tenant(tenant_id, actor=actor)
            if not ok:
                raise panel_drivers.PanelError(message)
            tenant = self.tenant_row(tenant_id)
            self.builder_delivery_message(tg_id, tenant)
            return "ربات ساخته و تحویل داده شد."
        if kind == "builder_renew":
            tenant_id = order["tenant_id"] if "tenant_id" in order.keys() else None
            if not tenant_id or not self.extend_tenant(
                    tenant_id, 30, actor=actor):
                raise panel_drivers.PanelError("ربات مقصد پیدا نشد")
            self.notify(tg_id, "✅ میزبانی ربات شما ۳۰ روز تمدید شد.")
            return "میزبانی ربات تمدید شد."
        if kind == "extra_device":
            service = self.db.one("SELECT * FROM services WHERE id=?",
                                  (order["service_id"],))
            if not service:
                raise panel_drivers.PanelError("سرویس مقصد پیدا نشد")
            if service_kind_of(service) in ("unlimited", "proxy",
                                            "dns"):
                raise panel_drivers.PanelError(
                    "دستگاه اضافه برای این نوع سرویس فروخته نمی‌شود.")
            count = int(order["gb"] or 1)
            driver = self.driver_for(service["panel_id"])
            modify_devices = getattr(driver, "modify_devices", None)
            if modify_devices and type(driver).modify_devices is not \
                    panel_drivers.BaseDriver.modify_devices:
                modify_devices(service["panel_username"],
                               service["external_id"],
                               int(service["devices"] or 1) + count)
            self.db.run("UPDATE services SET devices=COALESCE(devices,1)+? "
                        "WHERE id=?", (count, service["id"]))
            self.notify(tg_id, f"✅ {count} دستگاه به سرویس شما اضافه شد.")
            return "دستگاه اضافه شد."
        raise panel_drivers.PanelError(f"unknown order kind {kind}")

    def _provision_new_service(self, order):
        panel = self.panel_row(order["panel_id"])
        existing = self.db.one("SELECT * FROM services WHERE order_id=?", (order["id"],))
        if existing:
            return existing["sub_url"]
        if panel and panel["type"] == "manual":
            return self._provision_from_stock(order)
        # National-network stock category: served from national stock.
        plan = self.db.one("SELECT * FROM plans WHERE id=?",
                           (order["plan_id"],)) if order["plan_id"] else None
        if plan and "شبکه ملی" in (plan["category"] or "") and \
                self.db.setting("stock_national_enabled", "1") == "1":
            item = self.claim_stock(order, "national")
            if item:
                return self._deliver_stock_item(order, item)
        product_kind = str(_row_get(order, "product_kind", "metered")
                           or "metered").lower()
        if product_kind in ("unlimited", "proxy"):
            return self._provision_redox_product(order, plan, product_kind)
        if product_kind == "dns":
            return self._provision_dns(order, plan)
        driver = self.driver_for(order["panel_id"])
        try:
            info = driver.get_service(order["panel_username"])
            if info is None:
                if panel and ((panel["type"] or "").lower() in
                              ("redox", "custom") or
                              (panel["type"] or "").lower() in
                              panel_drivers.RECIPE_PANEL_TYPES):
                    # Credit guard before spending seller credit; a
                    # wallet-read hiccup must not block a sale the
                    # server itself would accept, so only a readable
                    # "insufficient" verdict stops provisioning (the
                    # wallet checkout then refunds in full).
                    try:
                        credit_ok, credit_msg = driver.check_credit(
                            float(order["gb"]))
                    except Exception:
                        credit_ok, credit_msg = True, ""
                    if not credit_ok:
                        raise panel_drivers.PanelError(credit_msg)
                    proto = str(_row_get(plan, "proto", "both")
                                or "both").lower() if plan else "both"
                    info = driver.create_service(
                        order["panel_username"], float(order["gb"]),
                        int(order["days"]), note=f"order {order['id']}",
                        proto=proto if proto in PLAN_PROTOS else "both")
                else:
                    info = driver.create_service(
                        order["panel_username"], float(order["gb"]),
                        int(order["days"]), note=f"order {order['id']}")
        except Exception:
            # Emergency stock fallback when the panel is down.
            if self.db.setting("stock_emergency_enabled", "1") == "1":
                item = self.claim_stock(order, "emergency")
                if item:
                    self.alert_admins(
                        f"🚨 پنل سفارش #{order['id']} پاسخ نداد؛ از انبار "
                        "اضطراری تحویل داده شد.")
                    return self._deliver_stock_item(order, item)
            raise
        self.db.run(
            "INSERT OR IGNORE INTO services(tg_id,panel_username,plan_id,order_id,"
            "sub_url,gb,days,price,is_test,panel_id,external_id,created_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (order["tg_id"], order["panel_username"], order["plan_id"], order["id"],
             info.sub_url, order["gb"], order["days"], order["amount"],
             1 if order["kind"] == "test" else 0, order["panel_id"],
             info.external_id, now_ts()))
        self.notify(order["tg_id"],
                    "✅ سرویس شما آماده شد.\nلینک اشتراک (برای کپی روی آن بزنید):\n"
                    f"<code>{esc(info.sub_url)}</code>")
        service = self.db.one("SELECT * FROM services WHERE order_id=?",
                              (order["id"],))
        self.deliver_extras(order["tg_id"], info.sub_url, service)
        return info.sub_url

    def _guard_unlimited(self, driver, devices, days):
        """Raise PanelError (Persian) before spending anything when
        Redox unlimited is off or stock/VPoints cannot cover it."""
        status = driver.unlimited_status()
        if isinstance(status, dict) and status.get("enabled") is False:
            raise panel_drivers.PanelError(
                "فروش پلن نامحدود ردوکس فعلاً غیرفعال است؛ مبلغی از "
                "شما کم نشده است.")
        needed = None
        options = status.get("options") if isinstance(status, dict) else None
        if isinstance(options, list):
            for opt in options:
                if not isinstance(opt, dict):
                    continue
                if int(opt.get("devices") or 0) != int(devices or 1):
                    continue
                costs = opt.get("unitCosts") or {}
                raw = costs.get(str(days), costs.get(days))
                if raw is not None:
                    try:
                        needed = float(raw)
                    except (TypeError, ValueError):
                        needed = None
                break
        if needed is None:
            return  # cannot price stock from docs shape; server decides
        wallet = {}
        try:
            wallet = driver.wallet() or {}
        except Exception:
            wallet = {}
        balances = wallet.get("balances") or {}
        status_wallet = status.get("wallet") or {} \
            if isinstance(status, dict) else {}
        units = None
        for raw in (status_wallet.get("sellerUnlimitedUnits"),
                    balances.get("unlimitedUnits"),
                    wallet.get("unlimitedUnits")):
            if raw is not None:
                try:
                    units = float(raw)
                    break
                except (TypeError, ValueError):
                    pass
        if units is None or units >= needed:
            return
        vpoints = balances.get("vpoints", wallet.get("vpoints"))
        try:
            vpoints = float(vpoints) if vpoints is not None else None
        except (TypeError, ValueError):
            vpoints = None
        shortfall = math.ceil(needed - units)
        cost = None
        try:
            quote = driver.unlimited_units_quote(shortfall) or {}
            for key in ("vpSpent", "vpCost", "priceVp", "vpoints"):
                if quote.get(key) is not None:
                    cost = float(quote[key])
                    break
        except Exception:
            cost = None
        if cost is not None and vpoints is not None and vpoints < cost:
            raise panel_drivers.PanelError(
                "موجودی نامحدود ردوکس (واحد/VPoint) برای این پلن "
                "کافی نیست؛ مبلغی از شما کم نشده است.")
        if cost is None and not vpoints:
            raise panel_drivers.PanelError(
                "موجودی نامحدود ردوکس برای این پلن کافی نیست؛ "
                "مبلغی از شما کم نشده است.")

    def _guard_proxy(self, driver, gb):
        wallet = driver.proxy_wallet()
        if isinstance(wallet, dict) and "endpoint" in wallet and \
                not wallet.get("endpoint"):
            raise panel_drivers.PanelError(
                "پروکسی تلگرام ردوکس فعلاً در دسترس نیست (نود "
                "پروکسی خاموش است)؛ مبلغی از شما کم نشده است.")
        credit = None
        if isinstance(wallet, dict):
            for key in ("proxyGb", "creditGb"):
                if wallet.get(key) is not None:
                    try:
                        credit = float(wallet[key])
                        break
                    except (TypeError, ValueError):
                        pass
        if credit is not None and credit < float(gb or 0):
            # Only explicit live (pay-as-used) billing may proceed
            # with less proxy credit than the plan volume.
            ok = False
            try:
                ok = driver.billing_mode(driver.wallet()) == "live"
            except Exception:
                ok = False
            if not ok:
                raise panel_drivers.PanelError(
                    "اعتبار ردوکس برای ساخت این پروکسی کافی نیست؛ "
                    "مبلغی از شما کم نشده است.")

    def _provision_redox_product(self, order, plan, product_kind):
        """Unlimited / Telegram-proxy provisioning on Redox.

        Crash-safe: an already-created plan/proxy with this order's
        label is reused instead of buying a second one. Guards run
        before creation; any failure raises, so wallet checkout
        refunds and card orders stay retryable — the customer is
        never charged for an undelivered product."""
        panel = self.panel_row(order["panel_id"])
        if not panel or (panel["type"] or "").lower() != "redox":
            raise panel_drivers.PanelError(
                f"پلن {PLAN_KIND_FA[product_kind]} فقط روی پنل "
                "ردوکس قابل تحویل است.")
        driver = self.driver_for(order["panel_id"])
        username = order["panel_username"]
        days = int(order["days"] or (_row_get(plan, "days") if plan else 30)
                   or 30)
        devices = int(_row_get(order, "devices") or
                      (_row_get(plan, "devices") if plan else 1) or 1)
        gb = float(order["gb"] or (_row_get(plan, "gb") if plan else 0) or 0)
        details, external_id, link, expires_at = {}, "", "", None
        if product_kind == "unlimited":
            info = driver.find_unlimited_by_label(username)
            if info is None:
                self._guard_unlimited(driver, devices, days)
                info = driver.create_unlimited(
                    username, devices=devices, days=days,
                    note=f"order {order['id']}")
            external_id, link = info.external_id, info.sub_url
            expires_at = info.expire_ts or now_ts() + days * DAY
            raw_links = (info.raw or {}).get("links") or []
            details = {"devices": devices,
                       "links": [x for x in raw_links
                                 if isinstance(x, dict)][:20]}
        else:
            body = driver.find_proxy_by_label(username)
            if body is None:
                self._guard_proxy(driver, gb)
                body = driver.create_proxy(
                    username, gb, note=f"order {order['id']}")
            external_id = str(body.get("id") or "")
            link = str(body.get("link") or "")
            expires_at = parse_expire(body.get("expiresAt") or
                                      body.get("expiry")) or \
                now_ts() + days * DAY
            details = {k: body.get(k) for k in
                       ("server", "port", "username", "password",
                        "link", "limitGb", "usedGb")
                       if body.get(k) is not None}
            if body.get("limitGb") is not None:
                gb = float(body["limitGb"])
        if not external_id or not link:
            raise panel_drivers.PanelError(
                "ردوکس پاسخ ناقص داد (شناسه/لینک ندارد)؛ سفارش "
                "قابل تلاش دوباره است.")
        self.db.run(
            "INSERT OR IGNORE INTO services(tg_id,panel_username,plan_id,"
            "order_id,sub_url,gb,days,price,is_test,panel_id,external_id,"
            "kind,devices,expires_at,details,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (order["tg_id"], username, order["plan_id"], order["id"],
             link, gb if product_kind == "proxy" else 0, days,
             order["amount"], 0, order["panel_id"], external_id,
             product_kind, devices, expires_at, json.dumps(details),
             now_ts()))
        if product_kind == "unlimited":
            text = ("✅ پلن نامحدود شما آماده شد.\n"
                    f"دستگاه‌ها: {devices} | مدت: {days} روز\n"
                    "لینک اشتراک (برای کپی روی آن بزنید):\n"
                    f"<code>{esc(link)}</code>")
            for raw in details.get("links") or []:
                uri = raw.get("uri") or raw.get("url") or ""
                if uri:
                    text += (f"\n{esc(raw.get('name') or 'کانفیگ')}:\n"
                             f"<code>{esc(uri)}</code>")
            self.notify(order["tg_id"], text)
            service = self.db.one(
                "SELECT * FROM services WHERE order_id=?", (order["id"],))
            self.deliver_extras(order["tg_id"], link, service)
        else:
            lines = ["✅ پروکسی تلگرام شما آماده شد.",
                     f"حجم: {gb:g} گیگ | مدت: {days} روز",
                     "لینک اتصال پروکسی:",
                     f"<code>{esc(link)}</code>"]
            if details.get("server"):
                lines.append(
                    f"سرور: <code>{esc(details['server'])}</code> | "
                    f"پورت: <code>{esc(details.get('port') or '')}</code>")
            if details.get("username"):
                lines.append(
                    f"نام کاربری: <code>{esc(details['username'])}</code>")
            if details.get("password"):
                lines.append(
                    f"رمز عبور: <code>{esc(details['password'])}</code>")
            self.notify(order["tg_id"], "\n".join(lines))
        return link

    # Whitelisted DNS delivery fields (never the whole raw body:
    # it may carry fields the customer must not see / we must not log).
    DNS_DETAIL_KEYS = ("dns", "dnsServers", "dns_servers", "dnsAddress",
                       "dnsAddresses", "dns_addresses", "primaryDns",
                       "secondaryDns", "doh", "dohUrl", "dot", "dotHost",
                       "dnsUrl", "dns_url", "server", "servers",
                       "endpoint", "endpoints", "links")

    @classmethod
    def _dns_details(cls, raw):
        details = {}
        if not isinstance(raw, dict):
            return details
        for key in cls.DNS_DETAIL_KEYS:
            value = raw.get(key)
            if value in (None, "", [], {}):
                continue
            if isinstance(value, (str, int, float, bool)):
                details[key] = value
            elif isinstance(value, list):
                items = [v for v in value
                         if isinstance(v, (str, int, float)) or
                         (isinstance(v, dict) and
                          any(isinstance(v.get(k), str)
                              for k in ("uri", "url", "address",
                                        "host", "name")))]
                if items:
                    details[key] = items[:20]
        return details

    @staticmethod
    def _dns_detail_lines(details):
        labels = {"dns": "DNS", "dnsServers": "سرورهای DNS",
                  "dns_servers": "سرورهای DNS", "dnsAddress": "آدرس DNS",
                  "dnsAddresses": "آدرس‌های DNS",
                  "dns_addresses": "آدرس‌های DNS",
                  "primaryDns": "DNS اصلی", "secondaryDns": "DNS دوم",
                  "doh": "DoH", "dohUrl": "DoH", "dot": "DoT",
                  "dotHost": "DoT", "dnsUrl": "لینک DNS",
                  "dns_url": "لینک DNS", "server": "سرور",
                  "servers": "سرورها", "endpoint": "نشانی",
                  "endpoints": "نشانی‌ها", "links": "لینک‌ها"}
        lines = []
        for key, value in (details or {}).items():
            label = labels.get(key, key)
            if isinstance(value, list):
                for item in value:
                    if isinstance(item, dict):
                        uri = item.get("uri") or item.get("url") or \
                            item.get("address") or item.get("host") or ""
                        name = item.get("name") or label
                        if uri:
                            lines.append(f"{esc(name)}:\n"
                                         f"<code>{esc(uri)}</code>")
                    else:
                        lines.append(f"{label}: <code>{esc(item)}</code>")
            elif isinstance(value, bool):
                continue
            else:
                lines.append(f"{label}: <code>{esc(value)}</code>")
        return lines

    def _provision_dns(self, order, plan):
        """DNS product on Redox (proto=dns config).

        Same money safety as metered: credit guard before creation,
        crash recovery by label, any failure raises so wallet
        checkout refunds in full and card orders stay retryable.
        dns_unavailable / dns_off_for_seller arrive as friendly
        Persian PanelErrors from the driver."""
        panel = self.panel_row(order["panel_id"])
        if not panel or (panel["type"] or "").lower() != "redox":
            raise panel_drivers.PanelError(
                "پلن DNS فقط روی پنل ردوکس قابل تحویل است.")
        driver = self.driver_for(order["panel_id"])
        gb = float(order["gb"] or (_row_get(plan, "gb") if plan else 0)
                   or 0)
        days = int(order["days"] or (_row_get(plan, "days") if plan
                                     else 30) or 30)
        info = driver.get_service(order["panel_username"])
        if info is None:
            try:
                credit_ok, credit_msg = driver.check_credit(gb)
            except Exception:
                credit_ok, credit_msg = True, ""
            if not credit_ok:
                raise panel_drivers.PanelError(credit_msg)
            info = driver.create_service(
                order["panel_username"], gb, days,
                note=f"order {order['id']}", proto="dns")
        if not info or not info.external_id or not info.sub_url:
            raise panel_drivers.PanelError(
                "ردوکس پاسخ ناقص داد (شناسه/لینک DNS ندارد)؛ سفارش "
                "قابل تلاش دوباره است.")
        details = self._dns_details(info.raw)
        expires_at = info.expire_ts or now_ts() + days * DAY
        self.db.run(
            "INSERT OR IGNORE INTO services(tg_id,panel_username,plan_id,"
            "order_id,sub_url,gb,days,price,is_test,panel_id,external_id,"
            "kind,devices,expires_at,details,created_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (order["tg_id"], order["panel_username"], order["plan_id"],
             order["id"], info.sub_url, gb, days, order["amount"], 0,
             order["panel_id"], info.external_id, "dns", 1, expires_at,
             json.dumps(details), now_ts()))
        lines = ["✅ سرویس DNS شما آماده شد.",
                 f"حجم: {gb:g} گیگ | مدت: {days} روز",
                 "لینک اشتراک DNS (برای کپی روی آن بزنید):",
                 f"<code>{esc(info.sub_url)}</code>"]
        lines += self._dns_detail_lines(details)
        self.notify(order["tg_id"], "\n".join(lines))
        service = self.db.one(
            "SELECT * FROM services WHERE order_id=?", (order["id"],))
        self.deliver_extras(order["tg_id"], info.sub_url, service)
        return info.sub_url

    def _deliver_stock_item(self, order, item):
        self.db.run(
            "INSERT OR IGNORE INTO services(tg_id,panel_username,plan_id,order_id,"
            "sub_url,gb,days,price,panel_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (order["tg_id"], f"stock_{item['id']}", order["plan_id"], order["id"],
             item["content"], order["gb"], order["days"], order["amount"],
             order["panel_id"], now_ts()))
        self.notify(order["tg_id"],
                    "✅ سرویس شما آماده شد.\nلینک اشتراک:\n"
                    f"<code>{esc(item['content'])}</code>")
        service = self.db.one("SELECT * FROM services WHERE order_id=?",
                              (order["id"],))
        self.deliver_extras(order["tg_id"], item["content"], service)
        return item["content"]

    def _provision_from_stock(self, order):
        # Claim one stock item atomically for this order.
        item = self.db.one(
            "SELECT * FROM stock WHERE order_id=?", (order["id"],))
        if not item:
            cur = self.db.conn.execute(
                "UPDATE stock SET status='sold', order_id=? WHERE id="
                "(SELECT id FROM stock WHERE status='available' AND panel_id=? "
                " AND (plan_id IS NULL OR plan_id=?) ORDER BY id LIMIT 1)",
                (order["id"], order["panel_id"], order["plan_id"]))
            self.db.conn.commit()
            if cur.rowcount != 1:
                raise panel_drivers.PanelError("موجودی انبار تمام شده است")
            item = self.db.one("SELECT * FROM stock WHERE order_id=?", (order["id"],))
        self.db.run(
            "INSERT OR IGNORE INTO services(tg_id,panel_username,plan_id,order_id,"
            "sub_url,gb,days,price,panel_id,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
            (order["tg_id"], f"stock_{item['id']}", order["plan_id"], order["id"],
             item["content"], order["gb"], order["days"], order["amount"],
             order["panel_id"], now_ts()))
        self.notify(order["tg_id"],
                    "✅ سرویس شما آماده شد.\nلینک اشتراک:\n"
                    f"<code>{esc(item['content'])}</code>")
        return item["content"]

    def _provision_extend(self, order):
        service = self.db.one("SELECT * FROM services WHERE id=?",
                              (order["service_id"] or order["reserve_for_service_id"],))
        if not service:
            raise panel_drivers.PanelError("سرویس مقصد پیدا نشد")
        kind = service_kind_of(service)
        if kind == "unlimited":
            # Redox unlimited has no extend endpoint: renewing buys a
            # NEW plan with a new link; the old paid plan is never
            # deleted and keeps working until its own expiry.
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (order["plan_id"] or service["plan_id"],))
            return self._provision_redox_product(order, plan, "unlimited")
        if kind == "proxy":
            return self._provision_proxy_extend(order, service)
        driver = self.driver_for(service["panel_id"])
        # Compute absolute targets once and persist BEFORE calling the
        # panel, so a retry after a crash re-applies the same values
        # instead of extending twice.
        if order["target_expire"] is None and order["target_data_limit"] is None:
            info = driver.get_service(service["panel_username"],
                                      service["external_id"])
            if info is None:
                raise panel_drivers.PanelError("سرویس روی پنل پیدا نشد")
            target_expire, target_limit = info.expire_ts, info.limit_bytes
            if order["kind"] in ("renew", "reserve"):
                base = max(info.expire_ts or 0, now_ts())
                target_expire = base + int(order["days"] or 0) * DAY
                if order["gb"]:
                    target_limit = (info.limit_bytes or 0) + int(float(order["gb"]) * GB)
            elif order["kind"] == "extra":
                target_limit = (info.limit_bytes or 0) + int(float(order["gb"]) * GB)
            elif order["kind"] == "extra_time":
                base = max(info.expire_ts or 0, now_ts())
                target_expire = base + int(order["days"] or 0) * DAY
            self.db.run("UPDATE orders SET target_expire=?, target_data_limit=? WHERE id=?",
                        (target_expire, target_limit, order["id"]))
            order = self.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        panel = self.panel_row(service["panel_id"])
        if panel and ((panel["type"] or "").lower() in ("redox", "custom")
                      or (panel["type"] or "").lower() in
                      panel_drivers.RECIPE_PANEL_TYPES) and \
                float(order["gb"] or 0) > 0:
            try:
                credit_ok, credit_msg = driver.check_credit(
                    float(order["gb"]))
            except Exception:
                credit_ok, credit_msg = True, ""
            if not credit_ok:
                raise panel_drivers.PanelError(credit_msg)
        info = driver.modify_service(
            service["panel_username"], service["external_id"],
            data_limit_bytes=order["target_data_limit"],
            expire_ts=order["target_expire"], enable=True)
        if info and info.sub_url:
            self.db.run("UPDATE services SET sub_url=? WHERE id=?",
                        (info.sub_url, service["id"]))
        if info and info.expire_ts:
            self.db.run("UPDATE services SET expires_at=? WHERE id=?",
                        (info.expire_ts, service["id"]))
        if info and info.limit_bytes:
            self.db.run("UPDATE services SET gb=? WHERE id=?",
                        (info.limit_bytes / GB, service["id"]))
        if order["kind"] in ("renew", "reserve") and order["days"]:
            self.db.run("UPDATE services SET days=? WHERE id=?",
                        (int(order["days"]), service["id"]))
        self.db.run("UPDATE services SET reminded_expiry=0, reminded_traffic=0 WHERE id=?",
                    (service["id"],))
        label = "سرویس DNS" if kind == "dns" else "سرویس"
        self.notify(order["tg_id"], f"✅ {label} شما به‌روز شد.")
        return "extended"

    def _provision_proxy_extend(self, order, service):
        """Proxy renew/extra/extra-time via incremental extend, made
        crash-safe with absolute targets stored before the call: a
        retry computes only the remaining delta to the target."""
        driver = self.driver_for(service["panel_id"])
        current = driver.get_proxy(service["external_id"])
        if current is None:
            raise panel_drivers.PanelError(
                "پروکسی روی پنل ردوکس پیدا نشد.")
        cur_limit_gb = float(current.get("limitGb") or
                             service["gb"] or 0)
        cur_expire = parse_expire(current.get("expiresAt") or
                                  current.get("expiry")) or \
            _row_get(service, "expires_at") or now_ts()
        if order["target_expire"] is None and \
                order["target_data_limit"] is None:
            target_limit = cur_limit_gb
            target_expire = cur_expire
            if order["kind"] in ("renew", "reserve", "extra"):
                target_limit += float(order["gb"] or 0)
            if order["kind"] in ("renew", "reserve", "extra_time"):
                target_expire = max(cur_expire, now_ts()) + \
                    int(order["days"] or 0) * DAY
            self.db.run(
                "UPDATE orders SET target_expire=?, target_data_limit=? "
                "WHERE id=?",
                (target_expire, int(target_limit * GB), order["id"]))
            order = self.db.one("SELECT * FROM orders WHERE id=?",
                                (order["id"],))
        target_limit_gb = (order["target_data_limit"] or 0) / GB
        delta_gb = max(0.0, target_limit_gb - cur_limit_gb)
        delta_gb = math.ceil(delta_gb * 100) / 100 if delta_gb else 0
        delta_days = 0
        if order["target_expire"]:
            remaining = order["target_expire"] - max(cur_expire, now_ts())
            if remaining > 0:
                delta_days = math.ceil(remaining / DAY)
        body = current
        if delta_gb or delta_days:
            body = driver.extend_proxy(
                service["external_id"], gb=delta_gb, days=delta_days)
            if not isinstance(body, dict):
                body = current
        link = str(body.get("link") or service["sub_url"] or "")
        new_limit = float(body.get("limitGb") or target_limit_gb)
        new_expire = parse_expire(body.get("expiresAt") or
                                  body.get("expiry")) or \
            order["target_expire"]
        details = {}
        try:
            details = json.loads(_row_get(service, "details") or "{}")
        except ValueError:
            details = {}
        for key in ("server", "port", "username", "password", "link"):
            if body.get(key) is not None:
                details[key] = body[key]
        self.db.run(
            "UPDATE services SET sub_url=?, gb=?, expires_at=?, "
            "details=?, reminded_expiry=0, reminded_traffic=0 "
            "WHERE id=?",
            (link, new_limit, new_expire, json.dumps(details),
             service["id"]))
        self.notify(order["tg_id"],
                    "✅ پروکسی تلگرام شما تمدید شد.\n"
                    f"حجم جدید: {new_limit:g} گیگ\n"
                    f"لینک اتصال:\n<code>{esc(link)}</code>")
        return "extended"

    # -- bank-SMS auto-approval (v3.6.0) --------------------------------
    def approve_order(self, order_id, actor=None):
        """The one approval path shared by admin tap, web admin and
        bank-SMS auto-approval: reserve handling, refund reversal,
        provisioning/delivery and customer notification."""
        order = self.db.one("SELECT * FROM orders WHERE id=?",
                            (int(order_id),))
        if not order:
            return False, "سفارش پیدا نشد."
        if order["kind"] == "reserve" and \
                order["status"] == "pending_review":
            cur = self.db.conn.execute(
                "UPDATE orders SET status='reserved' WHERE id=? "
                "AND status='pending_review'", (order["id"],))
            self.db.conn.commit()
            if cur.rowcount != 1:
                return False, "این سفارش قبلاً بررسی شده است."
            self.db.audit(actor, "reserve_approved",
                          f"order={order['id']}")
            self.notify(order["tg_id"],
                        "✅ پرداخت رزرو تأیید شد؛ با پایان سرویس فعلی "
                        "فعال می‌شود.")
            self.log_order_event(order, "paid")
            return True, "رزرو تأیید شد."
        if order["status"] == "completed":
            return True, "این سفارش قبلاً انجام شده است."
        if order["status"] == "awaiting_receipt":
            # Bank SMS arrived before the customer sent a receipt:
            # the SMS itself is the payment proof.
            self.db.run(
                "UPDATE orders SET status='pending_review', "
                "updated_at=? WHERE id=? AND "
                "status='awaiting_receipt'",
                (now_ts(), order["id"]))
            order = self.db.one("SELECT * FROM orders WHERE id=?",
                                (order["id"],))
        if "refunded" in order.keys() and order["refunded"]:
            cur = self.db.conn.execute(
                "UPDATE users SET wallet=wallet-? WHERE tg_id=? "
                "AND wallet>=?",
                (order["amount"], order["tg_id"], order["amount"]))
            self.db.conn.commit()
            if cur.rowcount != 1:
                return False, ("⚠️ این سفارش قبلاً به کیف پول کاربر "
                               "برگشته و موجودی‌اش برای کسر دوباره "
                               "کافی نیست؛ تأیید نشد.")
            self.db.run("UPDATE orders SET refunded=0 WHERE id=?",
                        (order["id"],))
        ok, msg = self.provision_order(int(order_id), actor=actor)
        if not ok and order["paid_via"] == "wallet":
            self.db.run("UPDATE orders SET refunded=1 WHERE id=?",
                        (order["id"],))
            self.wallet_change(order["tg_id"], order["amount"],
                               "بازگشت وجه سفارش ناموفق",
                               order_id=order["id"])
        return ok, msg

    def sms_webhook_secret(self):
        return (self.db.setting("sms_webhook_secret", "")
                or getattr(self.cfg, "sms_webhook_secret", "") or "")

    def sms_destination_tails(self):
        """Destination card tails an SMS may legitimately name:
        the admin-configured list, else the active payment cards."""
        configured = [x for x in re.split(
            r"[,\s]+", self.db.setting("sms_card_last4", ""))
            if len(x) == 4 and x.isdigit()]
        if configured:
            return set(configured)
        tails = {str(c["number"])[-4:] for c in self.active_cards()
                 if len(str(c["number"])) >= 4}
        legacy = self.db.setting("card_number", "")
        if len(legacy) >= 4:
            tails.add(legacy[-4:])
        return tails

    def _sms_record(self, fingerprint, parsed, sender, source,
                    status, order_id=None):
        try:
            self.db.run(
                "INSERT INTO sms_events(fingerprint,tracking,amount,"
                "sender,source,status,order_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (fingerprint, parsed.get("tracking", ""),
                 parsed.get("amount_toman", 0), str(sender)[:64],
                 source, status, order_id, now_ts()))
        except Exception:
            pass  # duplicate fingerprint: already recorded
        self.db.set_setting(
            "sms_last_status",
            f"{status} — {fmt_toman(parsed.get('amount_toman', 0))}"
            + (f" — سفارش #{order_id}" if order_id else ""))
        self.db.set_setting("sms_last_at", str(now_ts()))

    def process_bank_sms(self, text, sender="", source="webhook",
                         actor=None, preview=False):
        """Match one bank deposit SMS to a pending card-to-card
        order and (unless test mode / preview) approve it exactly
        like an admin tap.  Returns a result dict; never raises
        for bad input.  Safety: exact amount, exactly one
        candidate inside the window, destination-tail check when
        the SMS names one, fingerprint idempotency."""
        parsed = bank_sms.parse_bank_sms(text or "")
        if not parsed:
            return {"status": "unparsed", "parsed": None,
                    "message": "پیامک واریز بانکی تشخیص داده نشد."}
        fingerprint = bank_sms.sms_fingerprint(text, parsed)
        seen = self.db.one(
            "SELECT * FROM sms_events WHERE fingerprint=?",
            (fingerprint,))
        if seen and seen["status"] in ("approved", "ambiguous",
                                        "no_match", "card_mismatch"):
            return {"status": "duplicate", "parsed": parsed,
                    "order_id": seen["order_id"],
                    "message": "این پیامک قبلاً پردازش شده است."}
        allowlist = [x.strip() for x in re.split(
            r"[,،\n]+", self.db.setting("sms_sender_allowlist", ""))
            if x.strip()]
        if allowlist and sender and not any(
                item in str(sender) for item in allowlist):
            self._sms_record(fingerprint, parsed, sender, source,
                             "sender_rejected")
            return {"status": "sender_rejected", "parsed": parsed,
                    "message": "فرستنده پیامک در لیست مجاز نیست."}
        tails = self.sms_destination_tails()
        # A named CARD tail must be one of the shop cards.  An
        # ACCOUNT tail is a different number space: only check it
        # when the admin explicitly configured tails to check.
        named_tail = parsed.get("card_last4") or ""
        if not named_tail and self.db.setting("sms_card_last4", ""):
            named_tail = parsed.get("account_tail") or ""
        if tails and named_tail and named_tail not in tails:
            self._sms_record(fingerprint, parsed, sender, source,
                             "card_mismatch")
            self.alert_admins(
                "📩 پیامک واریز با کارت مقصد نامطابق رسید؛ "
                f"مبلغ {fmt_toman(parsed['amount_toman'])}، "
                f"کارت ****{named_tail} — تأیید خودکار انجام نشد.")
            return {"status": "card_mismatch", "parsed": parsed,
                    "message": "کارت مقصد پیامک با کارت‌های فروشگاه "
                               "یکی نیست؛ تأیید نشد."}
        try:
            window = int(self.db.setting(
                "sms_match_window_minutes", "180") or 180)
        except ValueError:
            window = 180
        since = now_ts() - max(1, window) * 60
        candidates = self.db.all(
            "SELECT * FROM orders WHERE amount=? AND paid_via='card' "
            "AND status IN ('pending_review','awaiting_receipt') "
            "AND updated_at>=? ORDER BY id",
            (parsed["amount_toman"], since))
        base = {"parsed": parsed, "candidates": [c["id"]
                                                 for c in candidates]}
        if not candidates:
            self._sms_record(fingerprint, parsed, sender, source,
                             "no_match")
            return {**base, "status": "no_match",
                    "message": "سفارش منتظر پرداختی با این مبلغ "
                               "پیدا نشد؛ فقط ثبت شد."}
        if len(candidates) > 1:
            self._sms_record(fingerprint, parsed, sender, source,
                             "ambiguous")
            ids = "، ".join(f"#{c['id']}" for c in candidates)
            self.alert_admins(
                "📩 پیامک واریز "
                f"{fmt_toman(parsed['amount_toman'])} رسید ولی "
                f"{len(candidates)} سفارش هم‌مبلغ منتظر است "
                f"({ids})؛ برای امنیت تأیید خودکار نشد. "
                "از «رسیدها» دستی تأیید کنید.")
            self.send_log(
                "receipts",
                "📩 پیامک بانکی مبهم — "
                f"{fmt_toman(parsed['amount_toman'])}، "
                f"سفارش‌های هم‌مبلغ: {ids}؛ تأیید خودکار نشد.")
            return {**base, "status": "ambiguous",
                    "message": f"چند سفارش هم‌مبلغ منتظر است ({ids})؛ "
                               "تأیید خودکار نشد."}
        order = candidates[0]
        test_mode = preview or \
            self.db.setting("sms_test_mode", "1") == "1" or \
            self.db.setting("sms_auto_enabled", "0") != "1"
        if test_mode:
            self._sms_record(fingerprint, parsed, sender, source,
                             "test_match", order["id"])
            return {**base, "status": "test_match",
                    "order_id": order["id"],
                    "message": (f"🧪 حالت تست: پیامک با سفارش "
                                f"#{order['id']} "
                                f"({fmt_toman(parsed['amount_toman'])}) "
                                "تطبیق خورد؛ تأیید انجام نشد.")}
        # Claim the fingerprint BEFORE approving so a webhook
        # retry racing us can never approve twice.
        claimed = False
        try:
            self.db.run(
                "INSERT INTO sms_events(fingerprint,tracking,amount,"
                "sender,source,status,order_id,created_at) "
                "VALUES(?,?,?,?,?,?,?,?)",
                (fingerprint, parsed.get("tracking", ""),
                 parsed["amount_toman"], str(sender)[:64], source,
                 "approved", order["id"], now_ts()))
            claimed = True
        except Exception:
            # A prior test-mode/preview row may be upgraded once.
            cur = self.db.conn.execute(
                "UPDATE sms_events SET status='approved', order_id=? "
                "WHERE fingerprint=? AND status='test_match'",
                (order["id"], fingerprint))
            self.db.conn.commit()
            claimed = cur.rowcount == 1
        if not claimed:
            return {**base, "status": "duplicate",
                    "order_id": order["id"],
                    "message": "این پیامک قبلاً پردازش شده است."}
        ok, msg = self.approve_order(order["id"], actor=actor)
        if not ok:
            self.db.run(
                "UPDATE sms_events SET status='approve_failed' "
                "WHERE fingerprint=?", (fingerprint,))
            self.alert_admins(
                f"📩 پیامک بانکی سفارش #{order['id']} تطبیق خورد "
                f"ولی تحویل ناموفق بود: {esc(msg)}")
            return {**base, "status": "approve_failed",
                    "order_id": order["id"], "message": msg}
        self.db.audit(actor, "sms_auto_approved",
                      f"order={order['id']} "
                      f"amount={parsed['amount_toman']}")
        tracking = parsed.get("tracking") or "—"
        self.send_log(
            "receipts",
            "✅ تأیید خودکار با پیامک بانکی\n"
            f"سفارش: #{order['id']}\n"
            f"مبلغ: {fmt_toman(parsed['amount_toman'])}\n"
            f"پیگیری: <code>{esc(tracking)}</code>")
        self._sms_record(fingerprint, parsed, sender, source,
                         "approved", order["id"])
        return {**base, "status": "approved",
                "order_id": order["id"],
                "message": (f"✅ تأیید خودکار با پیامک بانکی: سفارش "
                            f"#{order['id']} "
                            f"({fmt_toman(parsed['amount_toman'])}) "
                            "تأیید و تحویل شد.")}

    def _after_completed(self, order):
        # Referral reward on first completed purchase.
        if order["kind"] in ("buy", "admin_create") and order["amount"] > 0:
            user = self.db.one("SELECT * FROM users WHERE tg_id=?", (order["tg_id"],))
            reward = int(self.db.setting("referral_reward_toman", "0") or 0) \
                if self.db.setting("referral_enabled", "1") == "1" else 0
            if user and user["referred_by"] and not user["referral_rewarded"] and reward:
                cur = self.db.conn.execute(
                    "UPDATE users SET referral_rewarded=1 WHERE tg_id=? "
                    "AND referral_rewarded=0", (order["tg_id"],))
                self.db.conn.commit()
                if cur.rowcount == 1:
                    self.wallet_change(user["referred_by"], reward,
                                       "پاداش معرفی دوست", order_id=order["id"])
                    self.notify(user["referred_by"],
                                f"🎁 {fmt_toman(reward)} پاداش معرفی به کیف پول شما اضافه شد.")
        # Loyalty cashback to wallet.
        cashback_pct = int(self.db.setting("cashback_percent", "0") or 0)
        if cashback_pct and order["kind"] in ("buy", "renew", "extra", "extra_time") \
                and order["amount"] > 0:
            amount = order["amount"] * cashback_pct // 100
            if amount:
                self.wallet_change(order["tg_id"], amount,
                                   "بازگشت نقدی وفاداری", order_id=order["id"])
        # Private admin log group (best-effort, never blocks).
        self.log_order_event(
            order,
            "renewed" if order["kind"] in ("renew", "reserve")
            else "delivered")
        # Trust/report channel (privacy-safe, masked id only).
        channel = self.db.setting("report_channel_id")
        if channel and order["kind"] in ("buy", "wallet_topup", "renew"):
            label = {"buy": "خرید سرویس", "wallet_topup": "شارژ کیف پول",
                     "renew": "تمدید سرویس"}[order["kind"]]
            try:
                self.tg.send_message(
                    int(channel),
                    f"✅ {label} انجام شد\nمبلغ: {fmt_toman(order['amount'])}\n"
                    f"کاربر: {mask_id(order['tg_id'])}")
            except Exception:
                pass

    # -- codes --------------------------------------------------------------
    def apply_discount_code(self, code, price):
        row = self.db.one("SELECT * FROM codes WHERE code=? AND kind='discount' "
                          "AND active=1", (code,))
        if not row or row["used_count"] >= row["max_uses"]:
            return None, "کد تخفیف معتبر نیست."
        if row["expires_at"] and row["expires_at"] < now_ts():
            return None, "کد تخفیف منقضی شده است."
        return discounted(price, row["percent"]), None

    def consume_code(self, code):
        cur = self.db.conn.execute(
            "UPDATE codes SET used_count=used_count+1 WHERE code=? "
            "AND active=1 AND used_count<max_uses "
            "AND (expires_at IS NULL OR expires_at>=?)", (code, now_ts()))
        self.db.conn.commit()
        return cur.rowcount == 1

    def redeem_gift_code(self, tg_id, code):
        row = self.db.one("SELECT * FROM codes WHERE code=? AND kind='gift' "
                          "AND active=1", (code,))
        if not row or row["used_count"] >= row["max_uses"]:
            return False, "کد هدیه معتبر نیست."
        if row["expires_at"] and row["expires_at"] < now_ts():
            return False, "کد هدیه منقضی شده است."
        cur = self.db.conn.execute(
            "UPDATE codes SET used_count=used_count+1 WHERE code=? "
            "AND used_count<max_uses", (code,))
        self.db.conn.commit()
        if cur.rowcount != 1:
            return False, "کد هدیه قبلاً استفاده شده است."
        self.wallet_change(tg_id, row["amount"], f"کد هدیه {code}")
        self.db.audit(tg_id, "gift_redeemed", code)
        return True, f"🎁 {fmt_toman(row['amount'])} به کیف پول شما اضافه شد."

    # -- misc -----------------------------------------------------------------
    def _typing(self, chat_id):
        action = getattr(self.tg, "send_chat_action", None)
        if action:
            try:
                action(chat_id)
            except Exception:
                pass

    def notify(self, tg_id, text, reply_markup=None):
        try:
            self.tg.send_message(tg_id, text, reply_markup)
            return True
        except Exception:
            return False  # user may not have started the bot yet

    def alert_admins(self, text, reply_markup=None):
        for admin_id in self.admin_ids():
            self.notify(admin_id, text, reply_markup)

    # -- private admin log group (v3.5.0 phase 3) ---------------------
    # Faoxima-style: one private group per shop DB (main bot and each
    # builder tenant independently). Every send is best-effort: it
    # must never block or break purchase/provisioning, so failures
    # are swallowed, audit-logged, and the admins get ONE DM per
    # failure streak (cleared by the next successful group send).
    # Group payloads never carry sub links, proxy passwords, panel
    # secrets or full card numbers — only ids, amounts, plan names
    # and card last4.
    LOG_ORDER_KINDS = ("buy", "renew", "extra", "extra_time",
                       "extra_device", "reserve", "builder_create",
                       "builder_renew")

    def log_group_id(self):
        raw = str(self.db.setting("log_group_id", "") or "").strip()
        try:
            value = int(raw)
        except ValueError:
            return None
        return value if value < 0 else None

    def log_category_enabled(self, category):
        if self.db.setting("log_group_enabled", "1") != "1":
            return False
        return self.db.setting(f"log_notify_{category}", "1") == "1"

    def _log_rate_ok(self):
        """Telegram allows ~20 messages/minute to one group; drop
        excess log lines instead of earning a 429 storm. Per-process
        window (cron cycles are short) is enough for bursts."""
        now = time.monotonic()
        stamps = [t for t in getattr(self, "_log_send_stamps", [])
                  if now - t < 60]
        if len(stamps) >= 20:
            self._log_send_stamps = stamps
            return False
        stamps.append(now)
        self._log_send_stamps = stamps
        return True

    def _log_group_failed(self, category, error):
        safe = re.sub(r"\d{5,}:[A-Za-z0-9_-]{20,}", "••••",
                      str(error))[:200]
        log_line(f"[log group {category} failed] {safe}")
        try:
            self.db.audit(None, "log_group_send_failed",
                          f"category={category} err={safe}")
            group_id = self.log_group_id()
            marker = str(group_id or "")
            if marker and self.db.meta_get(
                    "log_group_fail_notified", "") != marker:
                self.db.meta_set("log_group_fail_notified", marker)
                self.alert_admins(
                    "⚠️ ارسال به گروه لاگ ناموفق بود (ربات از گروه "
                    "حذف شده یا دسترسی ارسال ندارد؟).\n"
                    f"خطا: {esc(safe)}\n"
                    "از مدیریت ← تنظیمات ← 🔔 اعلان و لاگ، گروه را "
                    "بررسی یا دوباره تنظیم کنید. این هشدار تا اولین "
                    "ارسال موفق تکرار نمی‌شود.")
        except Exception:
            pass

    def _log_group_succeeded(self):
        try:
            if self.db.meta_get("log_group_fail_notified", ""):
                self.db.meta_set("log_group_fail_notified", "")
        except Exception:
            pass

    def send_log(self, category, text, reply_markup=None, photo=None):
        """Best-effort log-group message/photo. Returns True only
        when actually delivered to the group."""
        try:
            group_id = self.log_group_id()
            if not group_id or not self.log_category_enabled(category):
                return False
            if not self._log_rate_ok():
                self.db.audit(None, "log_group_rate_dropped",
                              f"category={category}")
                return False
            if photo:
                self.tg.send_photo(group_id, photo, text, reply_markup)
            else:
                self.tg.send_message(group_id, text, reply_markup)
            self._log_group_succeeded()
            return True
        except Exception as e:
            self._log_group_failed(category, e)
            return False

    def send_log_document(self, category, filename, data, caption):
        try:
            group_id = self.log_group_id()
            if not group_id or not self.log_category_enabled(category):
                return False
            if not self._log_rate_ok():
                self.db.audit(None, "log_group_rate_dropped",
                              f"category={category}")
                return False
            self.tg.send_document_bytes(group_id, filename, data,
                                        caption=caption)
            self._log_group_succeeded()
            return True
        except Exception as e:
            self._log_group_failed(category, e)
            return False

    @staticmethod
    def _log_redact(text):
        """Strip anything secret-shaped from free text headed to the
        log group (a customer may paste their own sub link into a
        ticket; a panel error may echo a URL)."""
        text = re.sub(r"https?://\S+", "[لینک حذف شد]", str(text))
        text = re.sub(r"sk_live_[A-Za-z0-9_\-]+", "••••", text)
        text = re.sub(r"\d{5,}:[A-Za-z0-9_\-]{20,}", "••••", text)
        text = re.sub(r"(?:\d[ -]?){15}\d", "••••", text)
        return text

    def _log_user_label(self, tg_id, username=""):
        if not username:
            row = self.db.one(
                "SELECT username FROM users WHERE tg_id=?", (tg_id,))
            username = row["username"] if row else ""
        label = f"<code>{tg_id}</code>"
        if username:
            label += f" (@{esc(username)})"
        return label

    def _log_order_product(self, order):
        plan = None
        if _row_get(order, "plan_id"):
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (order["plan_id"],))
        if plan:
            return f"{esc(plan['name'])} ({plan_spec_fa(plan)})"
        kind = str(_row_get(order, "product_kind", "metered")
                   or "metered")
        label = (f"{PLAN_KIND_ICON.get(kind, '📦')} "
                 f"{PLAN_KIND_FA.get(kind, kind)}")
        gb, days = _row_get(order, "gb"), _row_get(order, "days")
        if gb:
            label += f" | {float(gb):g} گیگ"
        if days:
            label += f" | {int(days)} روز"
        return label

    def log_order_event(self, order, stage):
        """created|paid|delivered|renewed|failed|rejected for shop
        orders; wallet_topup goes to the wallet category instead."""
        try:
            if not order or not self.log_group_id():
                return False
            kind = order["kind"]
            if kind == "wallet_topup":
                return self.log_wallet_event(order, stage)
            if kind not in self.LOG_ORDER_KINDS:
                return False
            titles = {
                "created": "🛒 سفارش جدید",
                "paid": "💳 پرداخت سفارش تأیید شد",
                "delivered": "✅ سفارش پرداخت و تحویل شد",
                "renewed": "🔄 تمدید انجام شد",
                "failed": "⚠️ تحویل سفارش ناموفق بود",
                "rejected": "❌ سفارش رد شد",
            }
            paid_via = str(_row_get(order, "paid_via", "") or "")
            via_fa = self.PAID_VIA_FA.get(
                paid_via.split(":", 1)[0], paid_via)
            lines = [
                f"{titles.get(stage, stage)} — سفارش #{order['id']}",
                f"نوع: {self.KIND_FA.get(kind, kind)}",
                f"محصول: {self._log_order_product(order)}",
                f"مبلغ: {fmt_toman(order['amount'])}"
                + (f" | پرداخت: {esc(via_fa)}" if via_fa else ""),
                f"کاربر: {self._log_user_label(order['tg_id'])}",
            ]
            return self.send_log("orders", "\n".join(lines))
        except Exception:
            return False

    def log_wallet_event(self, order, stage):
        try:
            if not self.log_group_id():
                return False
            titles = {
                "created": "💳 درخواست شارژ کیف پول",
                "delivered": "✅ شارژ کیف پول تأیید شد",
                "paid": "✅ شارژ کیف پول تأیید شد",
                "rejected": "❌ درخواست شارژ کیف پول رد شد",
                "failed": "⚠️ شارژ کیف پول ناموفق بود",
            }
            if stage not in titles:
                return False
            lines = [
                f"{titles[stage]} — سفارش #{order['id']}",
                f"مبلغ: {fmt_toman(order['amount'])}",
                f"کاربر: {self._log_user_label(order['tg_id'])}",
            ]
            last4 = str(_row_get(order, "card_last4", "") or "")
            if last4:
                lines.append(f"۴ رقم آخر کارت: {esc(last4[-4:])}")
            return self.send_log("wallet", "\n".join(lines))
        except Exception:
            return False

    def log_receipt(self, order, user, duplicate_of=None):
        """Receipt photo + details + working approve/reject buttons
        in the log group (same callbacks as the admin DM; only
        admins can press them, see the group-callback guard)."""
        try:
            if not self.log_group_id():
                return False
            dup_note = (f"\n🚨 هشدار: همین رسید قبلاً برای سفارش "
                        f"#{duplicate_of['id']} ارسال شده!"
                        if duplicate_of else "")
            caption = (
                f"🧾 رسید جدید — سفارش #{order['id']}{dup_note}\n"
                f"کاربر: {self._log_user_label(order['tg_id'], user['username'] if user else '')}\n"
                f"نوع: {self.KIND_FA.get(order['kind'], order['kind'])}"
                f" | محصول: {self._log_order_product(order)}\n"
                f"مبلغ: {fmt_toman(order['amount'])}")
            last4 = str(_row_get(order, "card_last4", "") or "")
            if last4:
                caption += f"\n۴ رقم آخر کارت: {esc(last4[-4:])}"
            buttons = kb([[("✅ تأیید", f"adm_approve:{order['id']}",
                            "success"),
                           ("❌ رد رسید", f"adm_reject:{order['id']}",
                            "danger")]])
            photo = _row_get(order, "receipt_file_id", "") or None
            return self.send_log("receipts", caption, buttons,
                                 photo=photo)
        except Exception:
            return False

    def log_new_user(self, user):
        try:
            if not self.log_group_id():
                return False
            if not user or self.is_admin(user["tg_id"]):
                return False
            referred = _row_get(user, "referred_by")
            text = ("👤 کاربر جدید ربات را شروع کرد\n"
                    f"کاربر: {self._log_user_label(user['tg_id'], user['username'])}"
                    + (f"\nنام: {esc(user['first_name'])}"
                       if _row_get(user, "first_name") else "")
                    + (f"\nمعرف: <code>{referred}</code>"
                       if referred else ""))
            return self.send_log("new_user", text)
        except Exception:
            return False

    def log_ticket_event(self, ticket_id, user, category, stage,
                         body=""):
        try:
            if not self.log_group_id():
                return False
            if stage == "opened":
                text = (f"🎫 تیکت جدید #{ticket_id} "
                        f"({esc(category or 'سایر')})\n"
                        f"کاربر: {self._log_user_label(user['tg_id'], user['username'])}\n\n"
                        f"{esc(self._log_redact(str(body)[:800]))}")
                # Reply button works from the group: the prompt and
                # the admin's answer go through their private chat,
                # never as group messages (see group-callback guard).
                return self.send_log(
                    "tickets", text,
                    kb([[("✉️ پاسخ",
                          f"adm_ticket_reply:{ticket_id}")]]))
            # first admin reply; body stays out of the group
            text = (f"✉️ اولین پاسخ مدیریت به تیکت #{ticket_id} "
                    "ارسال شد.")
            return self.send_log("tickets", text)
        except Exception:
            return False

    def log_panel_event(self, panel, ok, message):
        title = ("✅ پنل دوباره وصل شد" if ok
                 else "🚨 پنل پاسخ نمی‌دهد")
        text = (f"{title}: «{esc(panel['name'])}»\n"
                f"{esc(self._log_redact(str(message)[:300]))}")
        if not ok:
            text += "\nفروش پلن‌های این پنل تا برگشت آن متوقف است."
        return self.send_log("panel", text)

    def check_low_credit(self, panel, credit_gb):
        """Alert once when Redox credit drops below the threshold;
        re-arm only after it recovers to/above the threshold."""
        try:
            if credit_gb is None or not self.log_group_id() or \
                    not self.log_category_enabled("low_credit"):
                return False
            credit = float(credit_gb)
            credit_label = "اعتبار ردوکس" if \
                (panel["type"] or "").lower() == "redox" else "اعتبار پنل"
            threshold = float(
                self.db.setting("log_low_credit_gb", "10") or 0)
            marker = f"log_low_credit_alerted:{panel['id']}"
            if threshold <= 0 or credit >= threshold:
                if self.db.meta_get(marker, ""):
                    self.db.meta_set(marker, "")
                    if threshold > 0:
                        self.send_log(
                            "low_credit",
                            f"✅ {credit_label} «{esc(panel['name'])}» "
                            f"برگشت: {credit:g} گیگ "
                            f"(آستانه {threshold:g} گیگ).")
                return False
            if self.db.meta_get(marker, ""):
                return False  # already alerted; no spam
            self.db.meta_set(marker, "1")
            return self.send_log(
                "low_credit",
                f"💰 {credit_label} «{esc(panel['name'])}» کم شده است: "
                f"<b>{credit:g} گیگ</b> (آستانه هشدار: "
                f"{threshold:g} گیگ).\n"
                "قبل از تمام‌شدن اعتبار، آن را شارژ کنید؛ فروش "
                "حجمی/نامحدود/پروکسی/DNS به اعتبار وابسته است.")
        except Exception:
            return False

    def set_log_group(self, actor, chat_id, title=""):
        """Verify the bot can post, then save. Returns (ok, msg_fa).
        Used by /setlog inside the group and manual-id entry."""
        try:
            chat_id = int(chat_id)
        except (TypeError, ValueError):
            return False, "آیدی گروه معتبر نیست."
        if chat_id >= 0:
            return False, ("آیدی گروه باید منفی باشد "
                           "(مثل <code>-1001234567890</code>).")
        try:
            self.tg.send_message(
                chat_id,
                "✅ این گروه به‌عنوان <b>گروه لاگ مدیریت</b> "
                f"«{esc(self.brand())}» تنظیم شد.\n"
                "از این به بعد اعلان‌های انتخاب‌شده (رسید، سفارش، "
                "بکاپ و…) همین‌جا می‌آید.\n"
                "⚠️ گروه را <b>خصوصی</b> نگه دارید و فقط ادمین‌ها "
                "را عضو کنید؛ فایل بکاپ دیتابیس حساس است.")
        except Exception as e:
            safe = re.sub(r"\d{5,}:[A-Za-z0-9_-]{20,}", "••••",
                          str(e))[:200]
            return False, ("ربات نتوانست در آن گروه پیام بفرستد؛ "
                           "مطمئن شوید ربات عضو گروه است و اجازه "
                           f"ارسال دارد.\nخطا: {esc(safe)}")
        self.db.set_setting("log_group_id", str(chat_id))
        self.db.set_setting("log_group_title", str(title or "")[:120])
        self.db.set_setting("log_group_enabled", "1")
        self._log_group_succeeded()
        self.db.audit(actor, "log_group_set", f"chat={chat_id}")
        return True, "گروه لاگ تنظیم شد و پیام تست در گروه ارسال شد. ✅"

    def remove_log_group(self, actor):
        self.db.set_setting("log_group_id", "")
        self.db.set_setting("log_group_title", "")
        self.db.audit(actor, "log_group_removed")
        return True, "گروه لاگ حذف شد؛ اعلان‌ها دیگر به گروه نمی‌روند."

    def test_log_group(self, actor=None):
        group_id = self.log_group_id()
        if not group_id:
            return False, "هنوز گروه لاگی تنظیم نشده است."
        try:
            self.tg.send_message(
                group_id,
                "🧪 پیام تست گروه لاگ — اتصال برقرار است. ✅\n"
                "⚠️ این گروه باید خصوصی بماند؛ بکاپ دیتابیس حساس است.")
            self._log_group_succeeded()
            self.db.audit(actor, "log_group_test", "ok")
            return True, "پیام تست در گروه لاگ ارسال شد. ✅"
        except Exception as e:
            self._log_group_failed("test", e)
            safe = re.sub(r"\d{5,}:[A-Za-z0-9_-]{20,}", "••••",
                          str(e))[:200]
            return False, (f"ارسال تست ناموفق بود: {esc(safe)}\n"
                           "ربات هنوز عضو گروه هست و اجازه ارسال دارد؟")


    def _update_receipt_message(self, decision):
        """After an approve/reject decision, stamp the original
        receipt message (group or admin DM) and drop its buttons so
        nobody presses them twice. Best-effort."""
        info = getattr(self, "_receipt_cb", None)
        self._receipt_cb = None
        if not info:
            return
        chat_id, message_id, original, is_caption = info
        text = (original + "\n" + decision) if original else decision
        try:
            empty = {"inline_keyboard": []}
            if is_caption and hasattr(self.tg, "edit_caption"):
                self.tg.edit_caption(chat_id, message_id, text, empty)
            elif hasattr(self.tg, "edit_message"):
                self.tg.edit_message(chat_id, message_id, text, empty)
        except Exception:
            pass

    def _extra_admin_ids(self):
        return [int(x) for x in re.split(
            r"[,\s]+", self.db.setting("extra_admin_ids", ""))
            if x.isdigit()]

    def admin_ids(self):
        ids = set(self.cfg.admin_ids) | set(self._extra_admin_ids())
        owner = self.db.setting("owner_tg_id", "")
        if owner.isdigit():
            ids.add(int(owner))
        return ids

    def is_admin(self, tg_id):
        return tg_id in self.admin_ids()

    def brand(self):
        if self.builder_mode:
            # The platform is «مشتی بات»; the legacy shop brand in .env
            # (e.g. GOLDEN NET) must not leak into builder screens.
            return self.db.setting("brand_name") or PROJECT_NAME_FA
        return self.db.setting("brand_name") or self.cfg.brand

    def owner_id(self):
        """The bot owner: the claimed BotFather-token owner when
        set, else the first .env admin (bootstrap/existing
        installs), else the first panel-added admin.  None only
        on a fresh install nobody has claimed yet."""
        claimed = self.db.setting("owner_tg_id", "")
        if claimed.isdigit():
            return int(claimed)
        ordered = getattr(self.cfg, "admin_ids_ordered", None) or []
        if ordered:
            return ordered[0]
        if self.cfg.admin_ids:
            return min(self.cfg.admin_ids)
        extra = self._extra_admin_ids()
        return extra[0] if extra else None

    def claim_owner(self, tg_id, code=""):
        """Fresh-install ownership claim (v3.6.0): the person who
        owns the BotFather token starts the bot first and becomes
        owner.  When the installer generated a one-time setup
        code, that code is required (/claim CODE).  Existing
        installs (owner/.env/panel admins already present) can
        never be re-claimed."""
        if self.owner_id() is not None:
            return False, "این ربات از قبل صاحب دارد."
        stored = self.db.meta_get("setup_code_hash")
        expiry = int(self.db.meta_get("setup_code_expiry", "0") or 0)
        if stored and expiry >= now_ts():
            digest = hashlib.sha256(
                (code or "").encode()).hexdigest() if code else ""
            if digest != stored:
                return False, ("برای صاحب‌شدن کد راه‌اندازی لازم است: "
                               "<code>/claim کد</code>")
            self.db.meta_set("setup_code_hash", "")
        self.db.set_setting("owner_tg_id", str(int(tg_id)))
        self.db.ensure_user(int(tg_id))
        self.db.audit(tg_id, "owner_claimed")
        return True, "شما صاحب ربات شدید."

    def transfer_ownership(self, actor, new_owner_id):
        if actor != self.owner_id():
            return False, "فقط صاحب ربات می‌تواند مالکیت را منتقل کند."
        if not str(new_owner_id).isdigit() or int(new_owner_id) <= 0:
            return False, "آیدی عددی معتبر نیست."
        new_owner_id = int(new_owner_id)
        if new_owner_id == actor:
            return False, "این کاربر همین حالا صاحب ربات است."
        self.db.set_setting("owner_tg_id", str(new_owner_id))
        self.db.ensure_user(new_owner_id)
        self.db.audit(actor, "ownership_transferred",
                      f"to={new_owner_id}")
        self.notify(new_owner_id,
                    "👑 مالکیت ربات به شما منتقل شد؛ شما صاحب ربات و "
                    "پنل مدیریت هستید. /admin")
        return True, "مالکیت منتقل شد."

    def add_admin(self, actor, tg_id):
        if not str(tg_id).isdigit() or int(tg_id) <= 0:
            return False, "آیدی عددی معتبر نیست."
        tg_id = int(tg_id)
        if tg_id in self.admin_ids():
            return False, "این کاربر از قبل ادمین است."
        extra = [x for x in re.split(r"[,\s]+",
                 self.db.setting("extra_admin_ids", "")) if x.isdigit()]
        extra.append(str(tg_id))
        self.db.set_setting("extra_admin_ids", ",".join(extra))
        self.db.ensure_user(tg_id)
        self.db.audit(actor, "admin_added", f"tg={tg_id}")
        self.notify(tg_id, "🛠 شما به‌عنوان ادمین ربات اضافه شدید. /admin")
        return True, "ادمین اضافه شد."

    def remove_admin(self, actor, tg_id):
        tg_id = int(tg_id)
        if tg_id == self.owner_id():
            return False, "صاحب ربات قابل حذف نیست."
        if actor != self.owner_id():
            return False, "فقط صاحب ربات می‌تواند ادمین حذف کند."
        if tg_id in self.cfg.admin_ids:
            return False, "این ادمین در تنظیمات اولیه (.env) است و از پنل حذف نمی‌شود."
        extra = [x for x in re.split(r"[,\s]+",
                 self.db.setting("extra_admin_ids", "")) if x.isdigit()]
        if str(tg_id) not in extra:
            return False, "این کاربر ادمین نیست."
        extra.remove(str(tg_id))
        self.db.set_setting("extra_admin_ids", ",".join(extra))
        self.db.audit(actor, "admin_removed", f"tg={tg_id}")
        return True, "ادمین حذف شد."

    def set_setting_validated(self, actor, key, raw):
        ok, value, error = validate_setting(key, raw)
        if not ok:
            return False, error
        self.db.set_setting(key, value)
        # Audit the key only for secrets; value for the rest.
        self.db.audit(actor, "setting_change",
                      key if key in SECRET_SETTING_KEYS else f"{key}={value}"[:200])
        return True, "ذخیره شد."

    def rotate_bot_token(self, actor, token):
        if actor != self.owner_id():
            return False, "فقط ادمین اصلی (مالک) می‌تواند توکن ربات را عوض کند."
        token = (token or "").strip()
        if not valid_bot_token(token):
            return False, "قالب توکن معتبر نیست."
        try:
            me = self.telegram_factory(token).get_me()
        except Exception:
            return False, ("توکن توسط تلگرام تأیید نشد؛ ذخیره نشد. "
                           "توکن درست را از BotFather بگیرید.")
        if not me or str(me.get("id")) != token.split(":", 1)[0]:
            return False, "توکن با ربات اعلام‌شده هم‌خوانی ندارد؛ ذخیره نشد."
        self.db.set_setting("bot_token_override", token)
        self.db.audit(actor, "bot_token_rotated")  # never the value
        return True, ("توکن جدید ذخیره شد؛ از چرخه بعدی اجرا (حداکثر یک دقیقه "
                      "در حالت کرون) ربات با توکن جدید کار می‌کند.")

    # -- cards ------------------------------------------------------------
    def active_cards(self):
        return self.db.all(
            "SELECT * FROM cards WHERE active=1 ORDER BY sort, id")

    def next_card(self):
        cards = self.active_cards()
        if not cards:
            if self.db.one("SELECT COUNT(*) c FROM cards")["c"]:
                return "", ""  # admin disabled/deleted all cards on purpose
            number, name = self.db.setting("card_number"), self.db.setting("card_name")
            return (number, name) if number else ("", "")
        if self.db.setting("card_rotation") == "1" and len(cards) > 1:
            idx = int(self.db.meta_get("card_rotation_idx", "0") or 0)
            self.db.meta_set("card_rotation_idx", idx + 1)
            card = cards[idx % len(cards)]
        else:
            card = cards[0]
        return card["number"], card["name"]

    def add_card(self, actor, number, name):
        ok, digits, error = validate_setting("card_number", number)
        if not ok or not digits:
            return False, error or "شماره کارت را بفرستید."
        self.db.run("INSERT INTO cards(number,name,sort,created_at) VALUES(?,?,?,?)",
                    (digits, name.strip(),
                     self.db.one("SELECT COUNT(*) c FROM cards")["c"], now_ts()))
        self.db.audit(actor, "card_added", f"****{digits[-4:]}")
        return True, "کارت اضافه شد."

    def rate_count(self, tg_id, action, window=3600):
        return self.db.one(
            "SELECT COUNT(*) c FROM rate_events WHERE tg_id=? AND action=? "
            "AND ts>?", (tg_id, action, now_ts() - window))["c"]

    def rate_record(self, tg_id, action):
        self.db.run("INSERT INTO rate_events(tg_id,action,ts) VALUES(?,?,?)",
                    (tg_id, action, now_ts()))

    def rate_limited(self, tg_id, action, limit=10, window=3600):
        since = now_ts() - window
        count = self.db.one(
            "SELECT COUNT(*) c FROM rate_events WHERE tg_id=? AND action=? AND ts>?",
            (tg_id, action, since))["c"]
        if count >= limit:
            return True
        self.db.run("INSERT INTO rate_events(tg_id,action,ts) VALUES(?,?,?)",
                    (tg_id, action, now_ts()))
        return False

    # -- admin user management (also the phase-2 web admin operations) -----
    def admin_add_user(self, actor, tg_id, username="", note=""):
        user = self.db.ensure_user(tg_id, username=username)
        if note:
            self.db.run("UPDATE users SET note=? WHERE tg_id=?", (note, tg_id))
        self.db.audit(actor, "admin_add_user", f"tg={tg_id}")
        return self.db.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))

    def admin_adjust_wallet(self, actor, tg_id, amount, reason):
        self.db.ensure_user(tg_id)
        self.wallet_change(tg_id, amount, reason or "تنظیم دستی ادمین", actor=actor)
        self.db.audit(actor, "wallet_adjust", f"tg={tg_id} amount={amount} {reason}")
        return self.db.one("SELECT wallet FROM users WHERE tg_id=?", (tg_id,))["wallet"]

    def admin_set_ban(self, actor, tg_id, banned):
        self.db.ensure_user(tg_id)
        self.db.run("UPDATE users SET banned=? WHERE tg_id=?", (1 if banned else 0, tg_id))
        self.db.audit(actor, "ban" if banned else "unban", f"tg={tg_id}")

    def search_users(self, query, limit=20):
        q = f"%{query}%"
        return self.db.all(
            "SELECT DISTINCT u.* FROM users u LEFT JOIN services s ON s.tg_id=u.tg_id "
            "WHERE CAST(u.tg_id AS TEXT) LIKE ? OR u.username LIKE ? "
            "OR s.panel_username LIKE ? ORDER BY u.created_at DESC LIMIT ?",
            (q, q, q, limit))

    def admin_create_service(self, actor, tg_id, panel_id, plan=None, gb=None,
                             days=None, price_mode="free", notify=True):
        """price_mode: free | wallet | cash (recorded as paid)."""
        user = self.db.ensure_user(tg_id)
        amount = 0
        if plan:
            error = self.validate_plan_kind_panel(
                plan_kind_of(plan), panel_id)
            if error:
                return False, error
            amount = self.plan_price(user, plan)
            gb, days = plan["gb"], plan["days"]
        elif price_mode != "free":
            amount = self.extra_price(user, gb or 0)
        if price_mode == "wallet":
            cur = self.db.conn.execute(
                "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
                (amount, tg_id, amount))
            self.db.conn.commit()
            if cur.rowcount != 1:
                return False, "موجودی کیف پول کاربر کافی نیست."
            self.db.run("INSERT INTO wallet_txns(tg_id,amount,reason,actor,created_at)"
                        " VALUES(?,?,?,?,?)",
                        (tg_id, -amount, "ساخت سرویس توسط ادمین", actor, now_ts()))
        order = self.create_order(
            tg_id, "admin_create", amount if price_mode != "free" else 0,
            plan=plan, gb=gb, days=days, panel_id=panel_id,
            paid_via="wallet" if price_mode == "wallet" else "cash")
        ok, msg = self.provision_order(order["id"], actor=actor)
        if not ok and price_mode == "wallet":
            self.db.run("UPDATE orders SET refunded=1 WHERE id=?",
                        (order["id"],))
            self.wallet_change(tg_id, amount, "بازگشت وجه سفارش ناموفق",
                               order_id=order["id"], actor=actor)
        self.db.audit(actor, "admin_create_service",
                      f"tg={tg_id} panel={panel_id} order={order['id']} mode={price_mode}")
        return ok, msg

    def admin_attach_service(self, actor, tg_id, panel_id, panel_username):
        driver = self.driver_for(panel_id)
        info = driver.get_service(panel_username)
        if info is None:
            return False, "چنین سرویسی روی پنل پیدا نشد."
        if self.db.one("SELECT id FROM services WHERE panel_id=? AND panel_username=?",
                       (panel_id, panel_username)):
            return False, "این سرویس قبلاً به کاربری متصل شده است."
        self.db.ensure_user(tg_id)
        self.db.run(
            "INSERT INTO services(tg_id,panel_username,sub_url,gb,panel_id,"
            "external_id,created_at) VALUES(?,?,?,?,?,?,?)",
            (tg_id, panel_username, info.sub_url,
             (info.limit_bytes / GB) if info.limit_bytes else None,
             panel_id, info.external_id, now_ts()))
        self.db.audit(actor, "attach_service", f"tg={tg_id} panel={panel_id} {panel_username}")
        return True, "سرویس به کاربر متصل شد."

    def admin_service_action(self, actor, service_id, action, value=0):
        service = self.db.one("SELECT * FROM services WHERE id=?", (service_id,))
        if not service:
            return False, "سرویس پیدا نشد."
        driver = self.driver_for(service["panel_id"])
        kind = service_kind_of(service)
        try:
            if kind in ("unlimited", "proxy"):
                return self._admin_redox_product_action(
                    actor, service, driver, kind, action, value)
            if action == "extend_days":
                info = driver.get_service(service["panel_username"], service["external_id"])
                base = max((info.expire_ts if info else 0) or 0, now_ts())
                driver.modify_service(service["panel_username"], service["external_id"],
                                      expire_ts=base + int(value) * DAY)
            elif action == "add_gb":
                info = driver.get_service(service["panel_username"], service["external_id"])
                driver.modify_service(
                    service["panel_username"], service["external_id"],
                    data_limit_bytes=(info.limit_bytes if info else 0) + int(value * GB))
            elif action == "reset":
                driver.reset_usage(service["panel_username"], service["external_id"])
            elif action in ("disable", "enable"):
                driver.modify_service(service["panel_username"], service["external_id"],
                                      enable=(action == "enable"))
                self.db.run("UPDATE services SET status=? WHERE id=?",
                            ("active" if action == "enable" else "disabled", service_id))
            elif action == "delete":
                driver.delete_service(service["panel_username"], service["external_id"])
                self.db.run("DELETE FROM services WHERE id=?", (service_id,))
            elif action == "resend":
                self.notify(service["tg_id"],
                            "لینک اشتراک شما:\n"
                            f"<code>{esc(service['sub_url'])}</code>")
            else:
                return False, "عملیات نامعتبر."
        except Exception as e:
            return False, str(e)
        self.db.audit(actor, f"service_{action}", f"service={service_id} value={value}")
        return True, "انجام شد."

    def _admin_redox_product_action(self, actor, service, driver,
                                    kind, action, value):
        service_id = service["id"]
        try:
            if action == "extend_days":
                if kind == "unlimited":
                    return False, ("پلن نامحدود ردوکس تمدید مستقیم "
                                   "ندارد؛ برای کاربر یک پلن نامحدود "
                                   "جدید بسازید (لینک جدید می‌گیرد و "
                                   "پلن قبلی تا انقضایش می‌ماند).")
                driver.extend_proxy(service["external_id"],
                                    days=int(value))
                self.db.run(
                    "UPDATE services SET expires_at="
                    "MAX(COALESCE(expires_at,?),?)+? WHERE id=?",
                    (now_ts(), now_ts(), int(value) * DAY, service_id))
            elif action == "add_gb":
                if kind == "unlimited":
                    return False, "پلن نامحدود حجم ندارد که اضافه شود."
                driver.extend_proxy(service["external_id"],
                                    gb=float(value))
                self.db.run("UPDATE services SET gb=COALESCE(gb,0)+? "
                            "WHERE id=?", (float(value), service_id))
            elif action == "reset":
                return False, (f"ریست مصرف برای {PLAN_KIND_FA[kind]} "
                               "وجود ندارد.")
            elif action in ("disable", "enable"):
                if kind == "proxy":
                    return False, ("پروکسی تلگرام توقف/ادامه ندارد؛ "
                                   "فقط حذف می‌شود.")
                if action == "disable":
                    driver.pause_unlimited(service["external_id"])
                else:
                    driver.resume_unlimited(service["external_id"])
                self.db.run("UPDATE services SET status=? WHERE id=?",
                            ("active" if action == "enable"
                             else "disabled", service_id))
            elif action == "delete":
                if kind == "unlimited":
                    driver.delete_unlimited(service["external_id"])
                else:
                    driver.delete_proxy(service["external_id"])
                self.db.run("DELETE FROM services WHERE id=?",
                            (service_id,))
            elif action == "resend":
                self.notify(service["tg_id"],
                            f"لینک {PLAN_KIND_FA[kind]} شما:\n"
                            f"<code>{esc(service['sub_url'])}</code>")
            else:
                return False, "عملیات نامعتبر."
        except Exception as e:
            return False, str(e)
        self.db.audit(actor, f"service_{action}",
                      f"service={service_id} kind={kind} value={value}")
        return True, "انجام شد."

    # -- periodic tasks (cron) ------------------------------------------------
    # -- v1.3.0 Faoxima parity ----------------------------------------------
    def tr(self, key):
        lang = self.db.setting("language", "fa")
        return TEXTS.get(lang, TEXTS["fa"]).get(key, TEXTS["fa"].get(key, key))

    def _send_banner(self, chat_id, setting_key):
        file_id = self.db.setting(setting_key)
        if file_id:
            try:
                self.tg.send_photo(chat_id, file_id)
            except Exception:
                pass

    def _send_start_media(self, chat_id):
        sticker = self.db.setting("start_sticker_file_id")
        if sticker:
            try:
                self.tg.send_sticker(chat_id, sticker)
            except Exception:
                pass
        animation = self.db.setting("start_animation_file_id")
        if animation:
            try:
                self.tg.send_animation(chat_id, animation)
            except Exception:
                pass
        self._send_banner(chat_id, "banner_start_file_id")

    def premium_prefix(self):
        # Only when a premium emoji is actually configured; otherwise
        # no stray ⭐ glued to every welcome message.
        emoji_id = self.db.setting("premium_emoji_id")
        if not emoji_id:
            return ""
        return premium_emoji(
            emoji_id,
            self.db.setting("premium_emoji_fallback", "⭐") or "⭐") + " "

    def record_usage_snapshot(self, service_id, used, limit):
        last = self.db.one(
            "SELECT created_at FROM usage_snapshots WHERE service_id=? "
            "ORDER BY id DESC LIMIT 1", (service_id,))
        if last and now_ts() - last["created_at"] < 3600:
            return
        self.db.run(
            "INSERT INTO usage_snapshots(service_id,used_bytes,limit_bytes,"
            "created_at) VALUES(?,?,?,?)",
            (service_id, int(used or 0), int(limit or 0), now_ts()))

    def send_qr(self, chat_id, sub_url, caption="📷 QR اشتراک"):
        if not qrgen or not sub_url:
            return False
        try:
            png = qrgen.qr_png_bytes(sub_url, scale=8, border=4)
        except Exception:
            return False
        try:
            self.tg.send_photo_bytes(chat_id, "subscription-qr.png", png,
                                     caption=caption)
            return True
        except Exception:
            return False

    def fetch_sub_content(self, sub_url):
        """Fetch subscription content server-side (never via external
        services). SSRF-guarded unless the panel allows LAN."""
        if not sub_url or not str(sub_url).startswith(("http://", "https://")):
            return str(sub_url or "")
        try:
            panel_drivers.assert_public_url(sub_url, allow_lan=False)
        except Exception:
            return ""
        try:
            req = urllib.request.Request(
                sub_url, headers={"User-Agent": "MashtiBot/1.3"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read(262144).decode("utf-8", "ignore")
        except Exception:
            return ""

    def wireguard_conf_for(self, service):
        content = service["sub_url"] or ""
        conf = parse_wireguard_config(content)
        if conf:
            return conf
        return parse_wireguard_config(self.fetch_sub_content(content))

    def send_wireguard_file(self, chat_id, service):
        conf = self.wireguard_conf_for(service)
        if not conf:
            return False
        name = re.sub(r"[^\w\-]+", "_",
                      self.db.setting("wireguard_filename", "wireguard")
                      or "wireguard")
        ext = re.sub(r"[^\w]+", "",
                     self.db.setting("wireguard_ext", "conf") or "conf")
        try:
            self.tg.send_document_bytes(
                chat_id, f"{name}.{ext}", conf.encode(),
                caption=self.db.setting("wireguard_caption"))
            return True
        except Exception:
            return False

    def deliver_extras(self, tg_id, sub_url, service=None):
        if self.db.setting("qr_on_delivery", "1") == "1":
            self.send_qr(tg_id, sub_url)
        if service is not None and \
                self.db.setting("wireguard_auto_send") == "1":
            self.send_wireguard_file(tg_id, service)

    # -- gateways (activate with HTTPS domain; code ready) ------------------
    GATEWAY_LABELS = {
        "zarinpal": "زرین‌پال", "zibal": "زیبال", "nextpay": "نکست‌پی",
        "aqayepardakht": "آقای پرداخت", "cubepay": "CubePay",
        "bluepal": "BluePal", "nowpayments": "NOWPayments",
        "plisio": "Plisio", "tronado": "ترونادو", "tonpay": "تون‌پی",
        "atlaspay": "اطلس‌پی", "rialit": "ریالیت",
        "tetheraminator": "تترامیناتور", "variza": "Variza",
        "aban": "AbanGateway", "forap": "فوراپ (پیامکی)"}

    def gateway_secret(self, name):
        for key in (f"gateway_{name}_merchant", f"gateway_{name}_api_key",
                    f"gateway_{name}_pin"):
            value = self.db.setting(key)
            if value:
                return value
        return ""

    def active_gateways(self):
        """Gateways usable right now: enabled by admin + secret set +
        HTTPS public base URL for callbacks + driver module present."""
        base = self.db.setting("public_base_url").rstrip("/")
        if not base.startswith("https://") or not gateway_drivers:
            return []
        enabled = [x.strip().lower() for x in
                   self.db.setting("enabled_gateways").split(",") if x.strip()]
        return [name for name in enabled
                if name in self.GATEWAY_LABELS and self.gateway_secret(name)]

    def gateway_driver(self, name):
        cls = gateway_drivers.GATEWAY_CLASSES[name]
        kwargs = {"transport": self.transport}
        base_url = self.db.setting(f"gateway_{name}_base_url")
        if base_url:
            kwargs["base_url"] = base_url
        try:
            return cls(self.gateway_secret(name), **kwargs)
        except TypeError:
            return cls(self.gateway_secret(name),
                       transport=self.transport)

    def start_gateway_payment(self, chat_id, user, order, name):
        if name not in self.active_gateways():
            self.tg.send_message(
                chat_id, "⚠️ این درگاه فعال نیست (دامنه HTTPS و اطلاعات "
                         "پذیرنده لازم است).")
            return False
        base = self.db.setting("public_base_url").rstrip("/")
        callback = f"{base}/callback/{name}?order={order['id']}"
        order_dict = dict(order)
        if name in ("nowpayments", "plisio"):
            rate = int(self.db.setting("usd_rate_toman", "90000") or 90000)
            order_dict["price_amount"] = round(order["amount"] / rate, 2)
            order_dict["price_currency"] = "usd"
        try:
            url, authority = self.gateway_driver(name).create_payment(
                order_dict, callback)
        except Exception as e:
            self.tg.send_message(chat_id, f"⚠️ خطای درگاه: {esc(e)}")
            return False
        self.db.run("UPDATE orders SET paid_via=?, gateway_authority=?, "
                    "status='awaiting_gateway', updated_at=? WHERE id=?",
                    (f"gateway:{name}", str(authority), now_ts(), order["id"]))
        self.db.audit(user["tg_id"], "gateway_payment_started",
                      f"order={order['id']} gateway={name}")
        self.tg.send_message(
            chat_id, f"💳 پرداخت با {self.GATEWAY_LABELS[name]}:\n"
                     f"مبلغ: {fmt_toman(order['amount'])}",
            {"inline_keyboard": [[{"text": "🔗 رفتن به درگاه پرداخت",
                                   "url": url}]]})
        return True

    def confirm_gateway_payment(self, name, authority, order_id):
        """Called by webapp callback; idempotent via provision claim."""
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not order or order["status"] == "completed":
            return bool(order)
        if str(order["gateway_authority"] or "") != str(authority):
            return False
        order_dict = dict(order)
        if name in ("nowpayments", "plisio"):
            rate = int(self.db.setting("usd_rate_toman", "90000") or 90000)
            order_dict["price_amount"] = round(order["amount"] / rate, 2)
            order_dict["price_currency"] = "usd"
        try:
            ok = self.gateway_driver(name).verify_payment(
                authority, order_dict)
        except Exception:
            return False
        if not ok:
            return False
        self.db.run("UPDATE orders SET status='provisioning' WHERE id=? "
                    "AND status='awaiting_gateway'", (order_id,))
        done, _ = self.provision_order(order_id)
        return done

    KIND_FA = {"buy": "خرید سرویس", "renew": "تمدید", "extra": "حجم اضافه",
               "extra_time": "زمان اضافه", "extra_device": "دستگاه اضافه",
               "wallet_topup": "شارژ کیف پول", "test": "اکانت تست",
               "reserve": "رزرو تمدید", "admin_create": "ساخت مدیریت",
               "builder_create": "ساخت ربات", "builder_renew": "تمدید میزبانی ربات"}
    STATUS_FA = {"completed": "✅ انجام‌شده", "pending_review": "🧾 در بررسی",
                 "awaiting_receipt": "⏳ منتظر رسید",
                 "awaiting_gateway": "⏳ منتظر پرداخت",
                 "provisioning": "⚙️ در حال تحویل",
                 "provision_failed": "⚠️ ناموفق", "rejected": "❌ ردشده",
                 "reserved": "⏰ رزروشده"}
    PAID_VIA_FA = {"card": "کارت‌به‌کارت", "wallet": "کیف پول",
                   "gateway": "درگاه پرداخت", "free": "رایگان"}

    # -- customer: orders / agent / service extras ---------------------------
    def show_orders(self, chat_id, user):
        orders = self.db.all(
            "SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 20",
            (user["tg_id"],))
        if not orders:
            self.tg.send_message(chat_id, "هنوز سفارشی ندارید.",
                                 kb([[("🏠 خانه", "home")]]))
            return
        kind_fa, status_fa = self.KIND_FA, self.STATUS_FA
        rows = [[(f"#{o['id']} {kind_fa.get(o['kind'], o['kind'])} | "
                  f"{fmt_toman(o['amount'])} | "
                  f"{status_fa.get(o['status'], o['status'])}",
                  f"order:{o['id']}")] for o in orders]
        rows.append([("🏠 خانه", "home")])
        self.tg.send_message(chat_id, "🧾 سفارش‌های شما:", kb(rows))

    def show_order_detail(self, chat_id, user, order_id):
        order = self.db.one("SELECT * FROM orders WHERE id=? AND tg_id=?",
                            (order_id, user["tg_id"]))
        if not order:
            self.tg.send_message(chat_id, "سفارش پیدا نشد.")
            return
        paid = self.PAID_VIA_FA.get(
            (order["paid_via"] or "").split(":")[0],
            order["paid_via"] or "—")
        text = (f"🧾 <b>فاکتور سفارش #{order['id']}</b>\n"
                f"نوع: {self.KIND_FA.get(order['kind'], order['kind'])}\n"
                f"مبلغ: {fmt_toman(order['amount'])}\n"
                f"وضعیت: {self.STATUS_FA.get(order['status'], order['status'])}\n"
                f"روش پرداخت: {esc(paid)}\n"
                + (f"حجم: {order['gb']:g} گیگ | مدت: {order['days']} روز\n"
                   if order["gb"] else "")
                + f"تاریخ: {fa_num(jalali_date(order['created_at']))}")
        self.tg.send_message(chat_id, text,
                             kb([[("🔙 سفارش‌ها", "orders"),
                                  ("🏠 خانه", "home")]]))

    def show_agent_panel(self, chat_id, user):
        if self.db.setting("agent_panel_enabled", "1") != "1":
            self.tg.send_message(chat_id, "پنل نمایندگی فعلاً غیرفعال است.")
            return
        if not user["is_agent"] and not self.is_admin(user["tg_id"]):
            self.tg.send_message(
                chat_id, "🤝 شما هنوز نماینده نیستید؛ برای فعال‌سازی "
                         "نمایندگی با پشتیبانی در تماس باشید.",
                kb([[("🆘 پشتیبانی", "support"), ("🏠 خانه", "home")]]))
            return
        sales = self.db.one(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM orders "
            "WHERE tg_id=? AND status='completed' AND kind IN ('buy','renew')",
            (user["tg_id"],))
        referred = self.db.one(
            "SELECT COUNT(*) c FROM users WHERE referred_by=?",
            (user["tg_id"],))["c"]
        price = (f"{fmt_toman(user['agent_price_per_gb'])} / گیگ"
                 if user["agent_price_per_gb"] else
                 f"{user['discount_percent']}٪ تخفیف")
        text = (f"🤝 <b>پنل نمایندگی</b>\nقیمت نمایندگی شما: {price}\n"
                f"خریدهای انجام‌شده: {sales['c']} | مجموع: {fmt_toman(sales['s'])}\n"
                f"زیرمجموعه‌ها: {referred}\n"
                f"موجودی کیف پول: {fmt_toman(user['wallet'])}")
        self.tg.send_message(chat_id, text, kb([
            [("🛒 خرید نمایندگی", "buy"),
             ("👥 لینک دعوت", "referral")],
            [("🧾 سفارش‌های من", "orders"), ("🏠 خانه", "home")]]))

    def service_live_info(self, service):
        """Live ServiceInfo for any product kind, or None.
        Unlimited/proxy live on their own Redox endpoints; metered
        uses the panel driver's get_service. Raises on API errors
        (callers decide); returns None when the panel has no such
        service."""
        kind = service_kind_of(service)
        driver = self.driver_for(service["panel_id"])
        if kind == "unlimited":
            return driver.get_unlimited(service["external_id"])
        if kind == "proxy":
            body = driver.get_proxy(service["external_id"])
            if body is None:
                return None
            used = float(body.get("usedGb") or 0)
            limit = float(body.get("limitGb") or service["gb"] or 0)
            return panel_drivers.ServiceInfo(
                username=str(body.get("label") or
                             service["panel_username"]),
                external_id=str(body.get("id") or
                                service["external_id"]),
                sub_url=str(body.get("link") or service["sub_url"] or ""),
                used_bytes=int(used * GB),
                limit_bytes=int(limit * GB),
                expire_ts=parse_expire(body.get("expiresAt") or
                                       body.get("expiry")) or
                _row_get(service, "expires_at"),
                status=("disabled" if str(body.get("status") or "")
                        .lower() in ("paused", "disabled") else
                        "active"),
                raw=body)
        return driver.get_service(service["panel_username"],
                                  service["external_id"])

    def revoke_service_link(self, actor, service_id, owner_id=None):
        service = self.db.one("SELECT * FROM services WHERE id=?",
                              (service_id,))
        if not service or (owner_id is not None
                           and service["tg_id"] != owner_id):
            return False, "سرویس پیدا نشد."
        if self.db.setting("revoke_link_enabled", "1") != "1":
            return False, "تغییر لینک توسط مدیریت غیرفعال شده است."
        driver = self.driver_for(service["panel_id"])
        kind = service_kind_of(service)
        if kind == "proxy":
            return False, ("پروکسی تلگرام تغییر لینک ندارد؛ لینک "
                           "اتصالش ثابت است.")
        try:
            if kind == "unlimited":
                info = driver.rotate_unlimited(service["external_id"])
            else:
                revoke = getattr(driver, "revoke_sub_url", None)
                if not revoke:
                    return False, ("این پنل تغییر لینک اشتراک را "
                                   "پشتیبانی نمی‌کند.")
                info = revoke(service["panel_username"],
                              service["external_id"])
        except Exception as e:
            return False, str(e)
        new_url = getattr(info, "sub_url", "") or ""
        if new_url:
            self.db.run("UPDATE services SET sub_url=? WHERE id=?",
                        (new_url, service_id))
        # Some panels (Redox rotate-link) change the config id itself.
        new_external_id = getattr(info, "external_id", "") or ""
        if new_external_id and new_external_id != (service["external_id"] or ""):
            self.db.run("UPDATE services SET external_id=? WHERE id=?",
                        (new_external_id, service_id))
        self.db.audit(actor, "service_link_revoked", f"service={service_id}")
        return True, new_url

    def customer_reset_quote(self, service):
        """(allowed, Persian quote text) for a customer reset.

        Redox reset-traffic is a financial op (prepaid: costs the
        used volume of seller credit), so the quote is shown BEFORE
        the customer confirms; other panels reset free."""
        panel = self.panel_row(service["panel_id"])
        if not panel or (panel["type"] or "").lower() != "redox":
            return True, "مصرف سرویس صفر می‌شود؟"
        try:
            quote = self.driver_for(
                service["panel_id"]).reset_quote(service["external_id"])
        except Exception as e:
            return False, f"استعلام ریست مصرف ناموفق بود: {e}"
        if quote.get("allowed") is False:
            reason = quote.get("reason") or quote.get("message") or ""
            return False, ("ریست مصرف این سرویس فعلاً مجاز نیست" +
                           (f": {reason}" if reason else "."))
        cost = quote.get("costGb")
        billing = str(quote.get("billing") or "").lower()
        lines = ["♻️ مصرف این سرویس صفر شود؟"]
        if cost is not None:
            try:
                lines.append(f"هزینه ریست برای فروشگاه: {float(cost):g} گیگ "
                             "از اعتبار ردوکس")
            except (TypeError, ValueError):
                pass
        if billing == "live":
            lines.append("حالت صورتحساب: به‌ازای مصرف")
        elif billing == "prepaid":
            lines.append("حالت صورتحساب: پیش‌پرداخت")
        lines.append("حجم و زمان باقی‌مانده سرویس شما تغییری نمی‌کند.")
        return True, "\n".join(lines)

    def customer_service_action(self, actor, service_id, action,
                                owner_id=None):
        """Customer reset-traffic / pause / resume on their own
        service. Returns (ok, Persian message)."""
        service = self.db.one("SELECT * FROM services WHERE id=?",
                              (service_id,))
        if not service or (owner_id is not None
                           and service["tg_id"] != owner_id):
            return False, "سرویس پیدا نشد."
        kind = service_kind_of(service)
        if kind == "proxy":
            return False, "پروکسی تلگرام این عملیات را ندارد."
        if action == "reset" and \
                self.db.setting("customer_reset_enabled", "1") != "1":
            return False, "ریست مصرف توسط مدیریت غیرفعال شده است."
        if action in ("pause", "resume") and \
                self.db.setting("customer_pause_enabled", "1") != "1":
            return False, "توقف/ادامه سرویس توسط مدیریت غیرفعال شده است."
        if self.rate_limited(actor, f"svc_{action}", limit=10):
            return False, "درخواست‌های شما زیاد شده؛ کمی بعد تلاش کنید."
        driver = self.driver_for(service["panel_id"])
        try:
            if action == "reset":
                if kind == "unlimited":
                    return False, "پلن نامحدود ریست مصرف ندارد."
                driver.reset_usage(service["panel_username"],
                                   service["external_id"])
                message = "♻️ مصرف سرویس صفر شد."
            elif action == "pause":
                if kind == "unlimited":
                    driver.pause_unlimited(service["external_id"])
                elif hasattr(driver, "pause_service"):
                    driver.pause_service(service["panel_username"],
                                         service["external_id"])
                else:
                    driver.modify_service(
                        service["panel_username"],
                        service["external_id"], enable=False)
                self.db.run("UPDATE services SET status='disabled' "
                            "WHERE id=?", (service_id,))
                message = ("⏸ سرویس متوقف شد؛ هر وقت خواستید از همین‌جا "
                           "ادامه‌اش دهید.")
            elif action == "resume":
                if kind == "unlimited":
                    driver.resume_unlimited(service["external_id"])
                elif hasattr(driver, "resume_service"):
                    driver.resume_service(service["panel_username"],
                                          service["external_id"])
                else:
                    driver.modify_service(
                        service["panel_username"],
                        service["external_id"], enable=True)
                self.db.run("UPDATE services SET status='active' "
                            "WHERE id=?", (service_id,))
                message = "▶️ سرویس دوباره فعال شد."
            else:
                return False, "عملیات نامعتبر."
        except Exception as e:
            return False, str(e)
        self.db.audit(actor, f"customer_service_{action}",
                      f"service={service_id}")
        return True, message

    def claim_stock(self, order, category="normal"):
        item = self.db.one("SELECT * FROM stock WHERE order_id=?",
                           (order["id"],))
        if item:
            return item
        cur = self.db.conn.execute(
            "UPDATE stock SET status='sold', order_id=? WHERE id="
            "(SELECT id FROM stock WHERE status='available' AND panel_id=? "
            " AND (plan_id IS NULL OR plan_id=?) "
            " AND COALESCE(category,'normal')=? ORDER BY id LIMIT 1)",
            (order["id"], order["panel_id"], order["plan_id"], category))
        self.db.conn.commit()
        if cur.rowcount != 1:
            return None
        return self.db.one("SELECT * FROM stock WHERE order_id=?",
                           (order["id"],))

    # -- admin: restore / update check ---------------------------------------
    def restore_backup_bytes(self, actor, data):
        """Restore DB from an uploaded backup file (admin only caller).
        Validates SQLite + expected tables, snapshots current DB first,
        copies known tables atomically-ish, audit-logged."""
        import io
        if not data or not data.startswith(b"SQLite format 3"):
            return False, "فایل بکاپ معتبر نیست."
        try:
            if hasattr(sqlite3.Connection, "deserialize"):
                src = sqlite3.connect(":memory:")
                src.deserialize(data)
            else:
                # Python 3.10: no serialize/deserialize (added in 3.11);
                # stage the upload in a temp file and open it read-only.
                import os
                import tempfile
                fd, tmp_path = tempfile.mkstemp(suffix=".db")
                try:
                    with os.fdopen(fd, "wb") as fh:
                        fh.write(data)
                    src = sqlite3.connect(f"file:{tmp_path}?mode=ro",
                                          uri=True)
                finally:
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            tables = {r[0] for r in src.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        except Exception:
            return False, "فایل بکاپ خوانا نیست."
        required = {"users", "orders", "services", "settings"}
        if not required.issubset(tables):
            return False, "ساختار بکاپ با مشتی‌بات سازگار نیست."
        # Safety snapshot of current DB to admins before overwriting.
        try:
            self.send_backup()
        except Exception:
            pass
        known = ["users", "plans", "orders", "services", "codes", "tickets",
                 "settings", "panels", "stock", "wallet_txns", "test_claims",
                 "cards", "scheduled_broadcasts", "usage_snapshots", "meta"]
        src.row_factory = sqlite3.Row
        try:
            for table in known:
                if table not in tables:
                    continue
                cols = [r[1] for r in src.execute(f"PRAGMA table_info({table})")]
                dest_cols = [r[1] for r in self.db.conn.execute(
                    f"PRAGMA table_info({table})")]
                common = [c for c in cols if c in dest_cols]
                if not common:
                    continue
                rows = src.execute(
                    f"SELECT {','.join(common)} FROM {table}").fetchall()
                self.db.conn.execute(f"DELETE FROM {table}")
                self.db.conn.executemany(
                    f"INSERT INTO {table}({','.join(common)}) "
                    f"VALUES({','.join('?' * len(common))})",
                    [tuple(r) for r in rows])
            self.db.conn.commit()
        except Exception as e:
            self.db.conn.rollback()
            return False, f"بازیابی ناموفق: {e}"
        self.db._settings_cache = None  # restored settings win
        migrate(self.db)
        self.db._settings_cache = None
        self._drivers.clear()
        self.db.audit(actor, "backup_restored", f"bytes={len(data)}")
        return True, "بکاپ بازیابی شد؛ نسخه قبلی هم برای ادمین‌ها ارسال شد."

    def check_update(self, actor=None, notify=False):
        url = self.db.setting("update_check_url")
        if not url:
            return False, "آدرس بررسی نسخه تنظیم نشده است."
        try:
            req = urllib.request.Request(
                url, headers={"User-Agent": "MashtiBot/" + VERSION})
            with urllib.request.urlopen(req, timeout=20) as resp:
                payload = json.loads(resp.read(65536).decode("utf-8", "ignore"))
        except Exception as e:
            return False, f"بررسی نسخه ناموفق: {e}"
        latest = str(payload.get("version") or "")
        def parts(v):
            return tuple(int(x) for x in re.findall(r"\d+", v)[:3]) or (0,)
        if latest and parts(latest) > parts(VERSION):
            msg = (f"🆕 نسخه جدید مشتی‌بات: {latest} "
                   f"(فعلی {VERSION}) {payload.get('url', '')}")
            if notify and self.db.meta_get("update_notified") != latest:
                self.db.meta_set("update_notified", latest)
                self.alert_admins(msg)
            if actor:
                self.db.audit(actor, "update_check", latest)
            return True, msg
        return True, f"✅ مشتی‌بات به‌روز است (نسخه {VERSION})."

    # -- v2.0.0 bot-builder platform --------------------------------------
    BUILDER_LABELS = {
        "🤖 ساخت ربات من": "builder_create",
        "📦 ربات‌های من": "builder_my_bots",
        "📘 راهنما": "builder_guide",
        "📘 راهنمای ساخت ربات": "builder_guide",  # old keyboard
        "💳 کیف پول": "wallet",
        "🆘 پشتیبانی": "support",
        "🎫 پشتیبانی": "support",  # old keyboard
        "🛒 فروشگاه": "builder_shop",
        "🛠 مدیریت": "admin",
        "🛠 پنل مدیریت": "admin",  # old keyboard
    }
    TENANT_STATUS_FA = {
        "pending": "در حال ساخت ⏳", "pending_payment": "در انتظار پرداخت 💳",
        "active": "فعال ✅", "paused": "متوقف ⏸", "error": "خطای توکن 🚨",
        "expired": "منقضی ⏰", "deleted": "حذف‌شده 🗑",
    }

    def builder_int(self, key, default=0):
        try:
            return int(float(self.db.setting(key, str(default)) or default))
        except (TypeError, ValueError):
            return default

    def tenants_root(self):
        root = Path(getattr(self.cfg, "tenants_dir", "tenants") or "tenants")
        if not root.is_absolute() and self.db.path not in (":memory:", ""):
            parent = Path(self.db.path).expanduser().parent
            if str(parent) not in ("", "."):
                root = parent / root
        root.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(root, 0o700)
        except OSError:
            pass
        return root

    def _protect_registry_db(self):
        if self.db.path and self.db.path != ":memory:":
            for suffix in ("", "-wal", "-shm"):
                try:
                    os.chmod(str(self.db.path) + suffix, 0o600)
                except OSError:
                    pass

    def tenant_row(self, tenant_id):
        return self.db.one("SELECT * FROM tenants WHERE id=?", (tenant_id,))

    def owner_tenants(self, owner_id):
        return self.db.all(
            "SELECT * FROM tenants WHERE owner_id=? AND status!='deleted' "
            "ORDER BY id DESC", (owner_id,))

    def builder_due(self):
        creation = self.builder_int("builder_creation_price")
        monthly = self.builder_int("builder_monthly_price")
        trial = self.builder_int("builder_trial_days")
        return creation + (monthly if monthly and not trial else 0)

    def builder_rows(self, user):
        """v2.2.0 builder menu: CTA full-width, then clean 2-per-row."""
        rows = [[("🤖 ساخت ربات من", "builder_create", "primary")],
                [("📦 ربات‌های من", "builder_my_bots"),
                 ("💳 کیف پول", "wallet")],
                [("📘 راهنما", "builder_guide"),
                 ("🆘 پشتیبانی", "support")]]
        if self.is_admin(user["tg_id"]):
            rows.append([("🛠 مدیریت", "admin")])
        return rows

    def builder_markup(self, user, style=None):
        rows = self.builder_rows(user)
        style = style or self.menu_style()
        if style == "reply":
            return {"keyboard": [[{"text": item[0]} for item in row]
                                 for row in rows],
                    "resize_keyboard": True, "is_persistent": True,
                    "input_field_placeholder": "انتخاب کنید…"}
        return kb(rows)

    def builder_show_main(self, chat_id, user):
        self._send_start_media(chat_id)
        welcome = self.db.setting("builder_welcome_text") or \
            "🤖 به ربات‌ساز مشتی بات خوش آمدید!"
        creation = self.builder_int("builder_creation_price")
        monthly = self.builder_int("builder_monthly_price")
        trial = self.builder_int("builder_trial_days")
        if not creation and not monthly:
            pricing = "ساخت و میزبانی ربات رایگان است. 🎉"
        elif not creation and monthly:
            pricing = (f"ساخت ربات رایگان؛ میزبانی ماهانه "
                       f"{fmt_toman(monthly)}"
                       + (f" (پس از {trial} روز آزمایشی)" if trial
                          else " (ماه اول هنگام ساخت)"))
        else:
            pricing = f"هزینه ساخت: {fmt_toman(creation)}"
            if monthly:
                pricing += (f" | میزبانی ماهانه: {fmt_toman(monthly)}"
                            + (f" (پس از {trial} روز آزمایشی)" if trial
                               else ""))
        count = len([t for t in self.owner_tenants(user["tg_id"])
                     if t["status"] != "pending"])
        stats = f"🤖 ربات‌های شما: {count}"
        if user["wallet"]:
            stats += f" | 💳 کیف پول: {fmt_toman(user['wallet'])}"
        text = f"{esc(welcome)}\n\n{pricing}\n{stats}"
        if self.menu_style() == "both":
            self.tg.send_message(chat_id, text,
                                 self.builder_markup(user, "inline"))
            self.tg.send_message(chat_id, "⌨️ منوی کیبوردی:",
                                 self.builder_markup(user, "reply"))
        else:
            self.tg.send_message(chat_id, text, self.builder_markup(user))

    def builder_guide(self, chat_id, user):
        self.tg.send_message(
            chat_id, esc(self.db.setting("builder_guide_text")),
            kb([[("🤖 ساخت ربات من", "builder_create", "primary")],
                [("🏠 خانه", "home")]]))

    def builder_quota_error(self, owner_id, exclude_tenant_id=None):
        if self.db.setting("builder_creation_enabled", "1") != "1":
            return "ساخت ربات جدید فعلاً غیرفعال است."
        max_user = self.builder_int("builder_max_bots_per_user", 1)
        mine = self.db.one(
            "SELECT COUNT(*) c FROM tenants WHERE owner_id=? "
            "AND status NOT IN ('deleted','pending') AND id!=?",
            (owner_id, exclude_tenant_id or -1))["c"]
        if max_user and mine >= max_user:
            return (f"شما به سقف {max_user} ربات رسیده‌اید. "
                    "برای ربات بیشتر با پشتیبانی در تماس باشید.")
        max_total = self.builder_int("builder_max_total_tenants", 50)
        total = self.db.one(
            "SELECT COUNT(*) c FROM tenants WHERE status != 'deleted' "
            "AND id!=?",
            (exclude_tenant_id or -1,))["c"]
        if max_total and total >= max_total:
            return "ظرفیت پلتفرم فعلاً تکمیل است؛ کمی بعد دوباره تلاش کنید."
        return ""

    def builder_start_create(self, chat_id, user):
        error = self.builder_quota_error(user["tg_id"])
        if error:
            self.tg.send_message(chat_id, "⚠️ " + esc(error),
                                 kb([[("📦 ربات‌های من", "builder_my_bots")],
                                     [("🏠 خانه", "home")]]))
            return
        # Abandoned pending creations of this user are discarded.
        self.db.run("DELETE FROM tenants WHERE owner_id=? AND status='pending'",
                    (user["tg_id"],))
        self.db.set_state(user["tg_id"], "builder_token")
        self.tg.send_message(
            chat_id,
            "🤖 <b>ساخت ربات فروش شما</b>\n\n"
            "قدم ۱ از ۳: توکن (API) رباتتان را که از @BotFather گرفته‌اید "
            "همین‌جا بفرستید.\n"
            "🔒 پیام حاوی توکن بلافاصله حذف می‌شود و توکن هیچ‌جا نمایش "
            "داده نمی‌شود.\n"
            "اگر هنوز توکن ندارید، اول راهنما را ببینید.",
            kb([[("📘 راهنما", "builder_guide")],
                [("❌ لغو", "home")]]))

    def validate_tenant_token(self, actor, token, exclude_tenant_id=None):
        """Return (ok, info_or_error). Never logs/echoes the token."""
        token = (token or "").strip()
        if not valid_bot_token(token):
            return False, "قالب توکن معتبر نیست. توکن BotFather را کامل بفرستید."
        builder_tokens = {self.cfg.bot_token,
                          self.db.setting("bot_token_override")}
        if token in builder_tokens:
            return False, "این توکن خود ربات‌ساز است؛ توکن ربات خودتان را بفرستید."
        digest = hashlib.sha256(token.encode()).hexdigest()
        clash = self.db.one(
            "SELECT id, owner_id FROM tenants WHERE token_hash=? "
            "AND status!='deleted' AND id!=?",
            (digest, exclude_tenant_id or -1))
        if clash:
            if clash["owner_id"] == actor:
                return False, "این ربات قبلاً برای شما ثبت شده است."
            return False, "این توکن قبلاً توسط کاربر دیگری ثبت شده است."
        try:
            me = self.telegram_factory(token).get_me()
        except Exception:
            return False, ("توکن توسط تلگرام تأیید نشد. از BotFather "
                           "توکن درست و فعال را بگیرید و دوباره بفرستید.")
        if not me or not me.get("id") or not me.get("username"):
            return False, "اطلاعات ربات از تلگرام دریافت نشد؛ دوباره تلاش کنید."
        if str(me["id"]) != token.split(":", 1)[0]:
            return False, "توکن با ربات اعلام‌شده هم‌خوانی ندارد."
        return True, {"bot_id": int(me["id"]),
                      "username": str(me["username"]).lstrip("@"),
                      "display_name": str(me.get("first_name") or me["username"]),
                      "token_hash": digest}

    def handle_builder_token(self, chat_id, user, msg, text):
        # Delete the secret-bearing message before anything else.
        if msg and msg.get("message_id"):
            delete = getattr(self.tg, "delete_message", None)
            if delete:
                delete(chat_id, msg["message_id"])
        tg_id = user["tg_id"]
        if self.rate_count(tg_id, "builder_create") >= 5:
            self.db.set_state(tg_id, "")
            self.tg.send_message(
                chat_id, "تلاش‌های ناموفق زیاد شده؛ یک ساعت بعد دوباره "
                "تلاش کنید.", kb([[("🏠 خانه", "home")]]))
            return
        error = self.builder_quota_error(tg_id)
        if error:
            self.db.set_state(tg_id, "")
            self.tg.send_message(chat_id, "⚠️ " + esc(error))
            return
        self._typing(chat_id)
        ok, info = self.validate_tenant_token(tg_id, text)
        if not ok:
            self.rate_record(tg_id, "builder_create")
            self.tg.send_message(
                chat_id, "⚠️ " + esc(info) +
                "\nتوکن درست را دوباره بفرستید:",
                kb([[("📘 راهنما", "builder_guide")],
                    [("❌ لغو", "home")]]))
            return
        self.db.run("DELETE FROM tenants WHERE owner_id=? AND status='pending'",
                    (tg_id,))
        cur = self.db.run(
            "INSERT INTO tenants(owner_id,bot_id,username,display_name,token,"
            "token_hash,status,created_at,updated_at) VALUES(?,?,?,?,?,?,'pending',?,?)",
            (tg_id, info["bot_id"], info["username"], info["display_name"],
             text.strip(), info["token_hash"], now_ts(), now_ts()))
        self._protect_registry_db()
        self.db.set_state(tg_id, "builder_brand", {"tenant_id": cur.lastrowid})
        self.tg.send_message(
            chat_id,
            f"✅ ربات <b>@{esc(info['username'])}</b> تأیید شد.\n\n"
            "قدم ۲ از ۳: نام فروشگاهتان را بفرستید "
            f"(مثلاً: فروشگاه من) یا «-» بفرستید تا همان "
            f"«{esc(info['display_name'])}» بماند.",
            kb([[("❌ لغو", "home")]]))

    def handle_builder_brand(self, chat_id, user, text, data):
        tenant = self.tenant_row(data.get("tenant_id"))
        if not tenant or tenant["owner_id"] != user["tg_id"] or \
                tenant["status"] != "pending":
            self.db.set_state(user["tg_id"], "")
            self.tg.send_message(chat_id, "فرایند ساخت منقضی شده؛ دوباره شروع کنید.")
            return
        brand = tenant["display_name"] if text.strip() in ("-", "") \
            else text.strip()
        if not (2 <= len(brand) <= 60) or "\n" in brand:
            self.tg.send_message(
                chat_id, "نام فروشگاه باید ۲ تا ۶۰ حرف و یک‌خطی باشد؛ "
                "دوباره بفرستید:", kb([[("❌ لغو", "home")]]))
            return
        self.db.run("UPDATE tenants SET brand=?, updated_at=? WHERE id=?",
                    (brand, now_ts(), tenant["id"]))
        self.db.set_state(user["tg_id"], "builder_confirm",
                          {"tenant_id": tenant["id"]})
        due = self.builder_due()
        monthly = self.builder_int("builder_monthly_price")
        trial = self.builder_int("builder_trial_days")
        lines = ["🤖 <b>خلاصه ساخت ربات</b>",
                 f"ربات: @{esc(tenant['username'])}",
                 f"نام فروشگاه: {esc(brand)}",
                 f"هزینه ساخت: {fmt_toman(due) if due else 'رایگان 🎉'}"]
        if monthly:
            lines.append(f"میزبانی ماهانه: {fmt_toman(monthly)}"
                         + (f" (پس از {trial} روز آزمایشی)" if trial else ""))
        lines.append(f"موجودی کیف پول شما: {fmt_toman(user['wallet'])}")
        lines.append("\nقدم ۳ از ۳: تأیید کنید تا رباتتان ساخته و روشن شود.")
        self.tg.send_message(chat_id, "\n".join(lines), kb([
            [("✅ تأیید و ساخت ربات", f"builder_confirm:{tenant['id']}",
              "success")],
            [("❌ لغو", f"builder_cancel:{tenant['id']}")]]))

    def tenant_config(self, tenant):
        return Config(
            bot_token=tenant["token"], admin_ids={tenant["owner_id"]},
            admin_ids_ordered=[tenant["owner_id"]],
            db_path=tenant["db_path"], brand=tenant["brand"] or "فروشگاه اشتراک",
            builder_mode=False,
            tenants_dir=getattr(self.cfg, "tenants_dir", "tenants"))

    def make_tenant_bot(self, tenant):
        tg = self.telegram_factory(tenant["token"])
        db = DB(tenant["db_path"])
        return ShopBot(db, tg, self.tenant_config(tenant),
                       transport=self.transport,
                       telegram_factory=self.telegram_factory,
                       tenant_id=tenant["id"])

    def activate_tenant(self, tenant_id, actor=None):
        tenant = self.tenant_row(tenant_id)
        if not tenant:
            return False, "ربات پیدا نشد."
        if tenant["status"] == "active":
            return True, "ربات از قبل فعال است."
        root = self.tenants_root()
        db_path = tenant["db_path"] or str(root / f"{tenant['bot_id']}.db")
        self.db.run("UPDATE tenants SET db_path=?, updated_at=? WHERE id=?",
                    (db_path, now_ts(), tenant_id))
        tenant = self.tenant_row(tenant_id)
        try:
            shop = self.make_tenant_bot(tenant)
            shop.db.set_setting("brand_name", tenant["brand"])
            shop.db.ensure_user(tenant["owner_id"])
            try:
                os.chmod(db_path, 0o600)
            except OSError:
                pass
            # Commands/description on the tenant bot (best effort).
            for call in (
                    lambda: shop.tg.set_commands(),
                    lambda: shop.tg.set_description(
                        f"{tenant['brand']} — فروش اشتراک با مشتی بات"),
                    lambda: shop.tg.set_short_description(
                        f"{tenant['brand']} | فروش اشتراک")):
                try:
                    call()
                except Exception:
                    pass
            expires = tenant["expires_at"]
            monthly = self.builder_int("builder_monthly_price")
            if monthly and not expires:
                trial = self.builder_int("builder_trial_days")
                expires = now_ts() + (trial or 30) * DAY
            self.db.run(
                "UPDATE tenants SET status='active', expires_at=?, "
                "last_error='', error_notified=0, updated_at=? WHERE id=?",
                (expires, now_ts(), tenant_id))
            self.db.audit(actor or tenant["owner_id"], "tenant_created",
                          f"tenant={tenant_id} bot=@{tenant['username']}")
            # Welcome from the owner's own new bot.
            try:
                shop.tg.send_message(
                    tenant["owner_id"],
                    f"🎉 به ربات فروش خودتان خوش آمدید!\n"
                    f"شما ادمین <b>{esc(tenant['brand'])}</b> هستید.\n"
                    "برای شروع: /admin بزنید، پنل فروش را اضافه کنید، "
                    "پلن‌ها و شماره کارت را تنظیم کنید.")
            except Exception:
                pass
            return True, "ربات ساخته و فعال شد."
        except Exception as e:
            self.db.run(
                "UPDATE tenants SET status='error', last_error=?, updated_at=? "
                "WHERE id=?",
                (str(e).replace(tenant["token"], "••••")[:300],
                 now_ts(), tenant_id))
            return False, "ساخت ربات ناموفق بود؛ مدیریت بررسی می‌کند."

    def builder_delivery_message(self, chat_id, tenant):
        expires = ""
        if tenant["expires_at"]:
            days = max(0, round((tenant["expires_at"] - now_ts()) / DAY))
            expires = f"\nاعتبار میزبانی: {days} روز"
        self.tg.send_message(
            chat_id,
            "🎉 <b>رباتت آماده‌ست!</b>\n\n"
            f"🤖 @{esc(tenant['username'])}\n"
            f"🏷 فروشگاه: {esc(tenant['brand'])}{expires}\n\n"
            "قدم‌های بعدی:\n"
            "۱) وارد ربات خودتان شوید و /start بزنید.\n"
            "۲) /admin بزنید؛ شما ادمین آن ربات هستید.\n"
            "۳) از پنل مدیریت، پنل فروش (مثل پاسارگارد) را اضافه کنید.\n"
            "۴) پلن‌ها، قیمت‌ها و شماره کارت را تنظیم کنید.\n"
            "۵) لینک ربات را به مشتری‌ها بدهید: "
            f"https://t.me/{esc(tenant['username'])}",
            {"inline_keyboard": [
                [{"text": f"🚀 ورود به @{tenant['username']}",
                  "url": f"https://t.me/{tenant['username']}"}],
                [{"text": "📦 ربات‌های من",
                  "callback_data": "builder_my_bots"},
                 {"text": "🏠 خانه", "callback_data": "home"}]]})

    def builder_confirm_create(self, chat_id, user, tenant_id):
        tenant = self.tenant_row(tenant_id)
        if not tenant or tenant["owner_id"] != user["tg_id"]:
            self.tg.send_message(chat_id, "این درخواست ساخت دیگر معتبر نیست.",
                                 kb([[("🏠 خانه", "home")]]))
            return
        if tenant["status"] == "pending_payment":
            return self.builder_resume_payment(chat_id, user, tenant)
        if tenant["status"] != "pending":
            self.tg.send_message(
                chat_id, "این ربات قبلاً ساخته شده است.",
                kb([[("📦 ربات‌های من", "builder_my_bots")],
                    [("🏠 خانه", "home")]]))
            return
        error = self.builder_quota_error(user["tg_id"],
                                         exclude_tenant_id=tenant_id)
        if error:
            self.tg.send_message(chat_id, "⚠️ " + esc(error))
            return
        self.db.set_state(user["tg_id"], "")
        due = self.builder_due()
        if due > 0:
            cur = self.db.conn.execute(
                "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
                (due, user["tg_id"], due))
            self.db.conn.commit()
            if cur.rowcount != 1:
                if not self.next_card()[0]:
                    self.tg.send_message(
                        chat_id,
                        "⚠️ موجودی کیف پول کافی نیست و شماره کارت پرداخت "
                        "هم هنوز تنظیم نشده است؛ با پشتیبانی در تماس باشید.",
                        kb([[("🆘 پشتیبانی", "support")],
                            [("🏠 خانه", "home")]]))
                    return
                order = self.create_order(user["tg_id"], "builder_create", due,
                                          paid_via="card")
                self.db.run("UPDATE orders SET tenant_id=? WHERE id=?",
                            (tenant_id, order["id"]))
                self.db.run("UPDATE tenants SET status='pending_payment', "
                            "updated_at=? WHERE id=?", (now_ts(), tenant_id))
                self.tg.send_message(
                    chat_id,
                    f"موجودی کیف پول برای هزینه ساخت ({fmt_toman(due)}) "
                    "کافی نیست؛ پرداخت کارت‌به‌کارت را کامل کنید تا "
                    "رباتتان ساخته شود.")
                return self.start_card_payment(chat_id, user, order)
            self.db.run(
                "INSERT INTO wallet_txns(tg_id,amount,reason,actor,created_at) "
                "VALUES(?,?,?,?,?)",
                (user["tg_id"], -due, "هزینه ساخت ربات", user["tg_id"],
                 now_ts()))
        self._typing(chat_id)
        ok, message = self.activate_tenant(tenant_id, actor=user["tg_id"])
        if not ok:
            if due > 0:
                self.wallet_change(user["tg_id"], due,
                                   "بازگشت هزینه ساخت ناموفق")
            self.tg.send_message(chat_id, "⚠️ " + esc(message))
            return
        self.builder_delivery_message(chat_id, self.tenant_row(tenant_id))

    def builder_resume_payment(self, chat_id, user, tenant):
        """Continue the SAME unpaid order; never create a second one."""
        order = self.db.one(
            "SELECT * FROM orders WHERE tenant_id=? AND tg_id=? AND "
            "status IN ('awaiting_receipt','pending_review') "
            "ORDER BY id DESC", (tenant["id"], user["tg_id"]))
        if not order:
            self.db.run("UPDATE tenants SET status='pending', updated_at=? "
                        "WHERE id=?", (now_ts(), tenant["id"]))
            return self.builder_confirm_create(chat_id, user, tenant["id"])
        if order["status"] == "pending_review":
            self.tg.send_message(
                chat_id, "🧾 رسید شما در حال بررسی است؛ بعد از تأیید، "
                "رباتتان خودکار ساخته می‌شود.",
                kb([[("📦 ربات‌های من", "builder_my_bots")],
                    [("🏠 خانه", "home")]]))
            return
        self.tg.send_message(
            chat_id, "پرداخت ساخت ربات هنوز کامل نشده؛ همان سفارش قبلی "
            "را ادامه بدهید:")
        return self.start_card_payment(chat_id, user, order)

    def builder_cancel_create(self, chat_id, user, tenant_id):
        tenant = self.tenant_row(tenant_id)
        if tenant and tenant["owner_id"] == user["tg_id"] and \
                tenant["status"] in ("pending", "pending_payment"):
            self.db.run("DELETE FROM tenants WHERE id=?", (tenant_id,))
        self.db.set_state(user["tg_id"], "")
        self.tg.send_message(
            chat_id, "ساخت ربات لغو شد.",
            kb([[("🤖 ساخت ربات من", "builder_create", "primary")],
                [("🏠 خانه", "home")]]))

    def tenant_stats(self, tenant, refresh=False):
        """Tenant shop stats; served from the registry cache when fresh
        (<1h) so platform screens never open every tenant DB."""
        keys = tenant.keys()
        cached_at = tenant["stats_cached_at"] if "stats_cached_at" in keys else None
        if not refresh and cached_at and now_ts() - cached_at < 3600:
            return {"users": tenant["cached_users"] or 0,
                    "orders": tenant["cached_orders"] or 0,
                    "services": tenant["cached_services"] or 0,
                    "revenue": tenant["cached_revenue"] or 0}
        stats = {"users": 0, "orders": 0, "revenue": 0, "services": 0}
        path = tenant["db_path"]
        if path and Path(path).exists():
            try:
                conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                conn.row_factory = sqlite3.Row
                for key, sql in (
                        ("users", "SELECT COUNT(*) c FROM users"),
                        ("orders", "SELECT COUNT(*) c FROM orders"),
                        ("services", "SELECT COUNT(*) c FROM services"),
                        ("revenue", "SELECT COALESCE(SUM(amount),0) c FROM orders "
                                    "WHERE status='completed' "
                                    "AND kind!='wallet_topup'")):
                    stats[key] = conn.execute(sql).fetchone()["c"]
                conn.close()
            except Exception:
                pass
        try:
            self.db.run(
                "UPDATE tenants SET cached_users=?, cached_orders=?, "
                "cached_services=?, cached_revenue=?, stats_cached_at=? "
                "WHERE id=?",
                (stats["users"], stats["orders"], stats["services"],
                 stats["revenue"], now_ts(), tenant["id"]))
        except Exception:
            pass
        return stats

    def builder_my_bots(self, chat_id, user, page=0):
        tenants = [t for t in self.owner_tenants(user["tg_id"])
                   if t["status"] != "pending"]
        if not tenants:
            self.tg.send_message(
                chat_id, "هنوز رباتی نساخته‌اید.",
                kb([[("🤖 ساخت ربات من", "builder_create", "primary")],
                    [("🏠 خانه", "home")]]))
            return
        page_items, page, pages = paginate(tenants, page)
        rows = []
        for t in page_items:
            rows.append([(f"🤖 @{t['username']} — "
                          f"{self.TENANT_STATUS_FA.get(t['status'], t['status'])}",
                          f"builder_bot:{t['id']}")])
        pager = pager_row("builder_my_bots", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🤖 ربات جدید", "builder_create"),
                     ("🏠 خانه", "home")])
        self.tg.send_message(chat_id, "📦 ربات‌های شما:", kb(rows))

    def builder_bot_detail(self, chat_id, user, tenant_id, admin_view=False,
                           note=""):
        tenant = self.tenant_row(tenant_id)
        if not tenant:
            self.tg.send_message(chat_id, "ربات پیدا نشد.")
            return
        if not admin_view and tenant["owner_id"] != user["tg_id"]:
            self.tg.send_message(chat_id, "این ربات متعلق به شما نیست.")
            return
        stats = self.tenant_stats(tenant)
        created = fa_num(jalali_date(tenant["created_at"]))
        expiry = "نامحدود"
        if tenant["expires_at"]:
            expiry = f"{max(0, round((tenant['expires_at'] - now_ts()) / DAY))} روز دیگر"
        text = ((note + "\n\n") if note else "") + \
            (f"🤖 <b>@{esc(tenant['username'])}</b>\n"
                f"فروشگاه: {esc(tenant['brand'])}\n"
                f"وضعیت: {self.TENANT_STATUS_FA.get(tenant['status'], tenant['status'])}\n"
                f"ساخته‌شده: {created} | اعتبار میزبانی: {expiry}\n"
                f"کاربران ربات: {stats['users']} | سفارش‌ها: {stats['orders']} | "
                f"سرویس‌ها: {stats['services']}\n"
                f"درآمد ربات: {fmt_toman(stats['revenue'])}")
        if admin_view:
            text += f"\nمالک: {tenant['owner_id']}"
        if tenant["last_error"]:
            text += f"\nآخرین خطا: {esc(tenant['last_error'][:200])}"
        prefix = "adm_tenant" if admin_view else "builder_bot"
        rows = []
        if tenant["status"] == "active":
            rows.append([("⏸ توقف ربات", f"{prefix}_pause:{tenant_id}")])
        elif tenant["status"] in ("paused", "error", "expired"):
            rows.append([("▶️ فعال‌سازی", f"{prefix}_resume:{tenant_id}")])
        if admin_view:
            rows.append([("⏳ تمدید ۳۰ روز",
                          f"adm_tenant_extend:{tenant_id}")])
            rows.append([("🗑 حذف ربات", f"adm_tenant_del:{tenant_id}",
                          "danger")])
            rows.append([("🔙 ربات‌ها", "adm_tenants"),
                         ("🏠 داشبورد", "admin")])
        elif tenant["status"] == "pending_payment":
            rows.append([("💳 ادامه پرداخت",
                          f"builder_confirm:{tenant_id}", "primary")])
            rows.append([("🗑 حذف درخواست",
                          f"builder_bot_del:{tenant_id}", "danger")])
            rows.append([("🔙 ربات‌های من", "builder_my_bots"),
                         ("🏠 خانه", "home")])
        else:
            monthly = self.builder_int("builder_monthly_price")
            if monthly:
                rows.append([(f"🔄 تمدید ({fmt_toman(monthly)})",
                              f"builder_bot_renew:{tenant_id}")])
            rows.append([("🔑 تعویض توکن", f"builder_bot_token:{tenant_id}"),
                         ("🔁 انتقال مالکیت",
                          f"builder_bot_transfer:{tenant_id}")])
            rows.append([("🗄 بکاپ رباتم",
                          f"builder_bot_backup:{tenant_id}")])
            rows.append([("🗑 حذف ربات", f"builder_bot_del:{tenant_id}",
                          "danger")])
            rows.append([("🔙 ربات‌های من", "builder_my_bots"),
                         ("🏠 خانه", "home")])
        markup = kb(rows)
        if tenant["status"] == "active" and tenant["username"]:
            markup["inline_keyboard"].insert(0, [{
                "text": f"🚀 ورود به @{tenant['username']}",
                "url": f"https://t.me/{tenant['username']}"}])
        self.tg.send_message(chat_id, text, markup)

    def _owned_tenant_or_none(self, chat_id, user, tenant_id):
        tenant = self.tenant_row(tenant_id)
        if not tenant or tenant["owner_id"] != user["tg_id"]:
            self.tg.send_message(chat_id, "⛔ این ربات متعلق به شما نیست.")
            return None
        return tenant

    def builder_pause_tenant(self, actor, tenant_id, paused, admin=False):
        tenant = self.tenant_row(tenant_id)
        if not tenant:
            return False, "ربات پیدا نشد."
        if paused and tenant["status"] == "active":
            status = "paused"
        elif not paused and tenant["status"] in ("paused", "error", "expired"):
            if tenant["expires_at"] and tenant["expires_at"] < now_ts() and \
                    self.builder_int("builder_monthly_price") and not admin:
                return False, "اعتبار میزبانی تمام شده؛ ابتدا تمدید کنید."
            status = "active"
        else:
            return False, "تغییر وضعیت در حالت فعلی ممکن نیست."
        self.db.run("UPDATE tenants SET status=?, error_notified=0, "
                    "updated_at=? WHERE id=?", (status, now_ts(), tenant_id))
        self.db.audit(actor, "tenant_paused" if paused else "tenant_resumed",
                      f"tenant={tenant_id} bot=@{tenant['username']}")
        return True, "ربات متوقف شد." if paused else "ربات فعال شد."

    def builder_delete_tenant(self, actor, tenant_id):
        tenant = self.tenant_row(tenant_id)
        if not tenant or tenant["status"] == "deleted":
            return False, "ربات پیدا نشد."
        path = Path(tenant["db_path"]) if tenant["db_path"] else None
        if path and path.exists():
            archive = self.tenants_root() / "archive"
            archive.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(archive, 0o700)
            except OSError:
                pass
            target = archive / f"{tenant['bot_id']}-{now_ts()}.db"
            try:
                path.replace(target)
                for suffix in ("-wal", "-shm"):
                    side = Path(str(path) + suffix)
                    if side.exists():
                        side.replace(Path(str(target) + suffix))
            except OSError:
                pass
        self.db.run(
            "UPDATE tenants SET status='deleted', token='', token_hash='', "
            "updated_at=? WHERE id=?", (now_ts(), tenant_id))
        self.db.audit(actor, "tenant_deleted",
                      f"tenant={tenant_id} bot=@{tenant['username']}")
        return True, "ربات حذف و دیتابیسش بایگانی شد."

    def builder_replace_token(self, chat_id, user, msg, text, tenant_id):
        if msg and msg.get("message_id"):
            delete = getattr(self.tg, "delete_message", None)
            if delete:
                delete(chat_id, msg["message_id"])
        tenant = self._owned_tenant_or_none(chat_id, user, tenant_id)
        if not tenant:
            return
        self._typing(chat_id)
        ok, info = self.validate_tenant_token(
            user["tg_id"], text, exclude_tenant_id=tenant_id)
        if not ok:
            self.tg.send_message(
                chat_id, "⚠️ " + esc(info) + "\nتوکن درست را دوباره بفرستید:",
                kb([[("❌ لغو", f"builder_bot:{tenant_id}")]]))
            return
        self.db.set_state(user["tg_id"], "")
        status = "active" if tenant["status"] in ("error", "active") \
            else tenant["status"]
        self.db.run(
            "UPDATE tenants SET token=?, token_hash=?, bot_id=?, username=?, "
            "display_name=?, status=?, last_error='', "
            "error_notified=0, updated_at=? WHERE id=?",
            (text.strip(), info["token_hash"], info["bot_id"],
             info["username"], info["display_name"], status,
             now_ts(), tenant_id))
        self._protect_registry_db()
        self.db.audit(user["tg_id"], "tenant_token_replaced",
                      f"tenant={tenant_id} bot=@{info['username']}")
        # Fresh bot identity: commands/description + skip stale updates
        # queued on the new bot so they are not replayed.
        try:
            shop = self.make_tenant_bot(self.tenant_row(tenant_id))
            shop.tg.set_commands()
            shop.tg.set_description(
                f"{tenant['brand']} — فروش اشتراک با مشتی بات")
            shop.tg.set_short_description(f"{tenant['brand']} | فروش اشتراک")
            pending = shop.tg.get_updates(-1, 0)
            if pending:
                self.db.run(
                    "UPDATE tenants SET update_offset=? WHERE id=?",
                    (int(pending[-1].get("update_id", 0)) + 1, tenant_id))
        except Exception:
            pass
        self.builder_bot_detail(
            chat_id, user, tenant_id,
            note=f"✅ توکن ربات @{esc(info['username'])} به‌روز شد.")

    def builder_transfer_confirm(self, chat_id, user, tenant_id, target):
        tenant = self._owned_tenant_or_none(chat_id, user, tenant_id)
        if not tenant:
            return
        self.db.ensure_user(target)
        self.db.run("UPDATE tenants SET owner_id=?, updated_at=? WHERE id=?",
                    (target, now_ts(), tenant_id))
        try:
            shop = self.make_tenant_bot(self.tenant_row(tenant_id))
            shop.db.ensure_user(target)
            extra = [x for x in re.split(
                r"[,\s]+", shop.db.setting("extra_admin_ids", ""))
                if x.isdigit() and int(x) != user["tg_id"]]
            shop.db.set_setting("extra_admin_ids", ",".join(extra))
        except Exception:
            pass
        self.db.audit(user["tg_id"], "tenant_transferred",
                      f"tenant={tenant_id} to={target}")
        self.notify(target, f"🤖 ربات @{esc(tenant['username'])} به شما "
                            "منتقل شد؛ در «ربات‌های من» ببینید و در خود "
                            "ربات /admin بزنید.")
        self.tg.send_message(
            chat_id, "✅ مالکیت ربات منتقل شد.",
            kb([[("📦 ربات‌های من", "builder_my_bots")],
                [("🏠 خانه", "home")]]))

    def builder_transfer_tenant(self, chat_id, user, text, tenant_id):
        tenant = self._owned_tenant_or_none(chat_id, user, tenant_id)
        if not tenant:
            return
        target_text = normalize_digits(text.strip())
        if not target_text.isdigit():
            self.db.set_state(user["tg_id"], "builder_transfer",
                              {"tenant_id": tenant_id})
            self.tg.send_message(
                chat_id, "آیدی عددی تلگرام مالک جدید را بفرستید:",
                kb([[("❌ لغو", f"builder_bot:{tenant_id}")]]))
            return
        target = int(target_text)
        if target == user["tg_id"]:
            self.tg.send_message(chat_id, "این ربات از قبل متعلق به شماست.")
            return
        error = self.builder_quota_error(target, exclude_tenant_id=tenant_id)
        if error and "سقف" in error:
            self.tg.send_message(chat_id, "⚠️ مالک جدید به سقف ربات رسیده است.")
            return
        nonce = secrets.token_hex(4)
        self.db.set_state(user["tg_id"], "builder_transfer_confirm",
                          {"tenant_id": tenant_id, "target": target,
                           "nonce": nonce})
        self.tg.send_message(
            chat_id,
            f"🔁 انتقال ربات @{esc(tenant['username'])} به کاربر "
            f"<code>{target}</code> قطعی است؟\n"
            "بعد از انتقال، شما دیگر به این ربات دسترسی ندارید.",
            kb([[("✅ بله، منتقل کن",
                  f"builder_transfer_confirm:{tenant_id}:{nonce}",
                  "danger")],
                [("لغو", f"builder_bot:{tenant_id}")]]))

    def builder_renew_tenant(self, chat_id, user, tenant_id,
                             confirmed=False):
        tenant = self._owned_tenant_or_none(chat_id, user, tenant_id)
        if not tenant:
            return
        monthly = self.builder_int("builder_monthly_price")
        if not monthly:
            self.tg.send_message(chat_id, "میزبانی این ربات رایگان و نامحدود است. 🎉")
            return
        if not confirmed:
            nonce = secrets.token_hex(4)
            self.db.set_state(user["tg_id"], "builder_renew_confirm",
                              {"tenant_id": tenant_id, "nonce": nonce})
            self.tg.send_message(
                chat_id,
                f"🔄 تمدید میزبانی @{esc(tenant['username'])} برای "
                f"۳۰ روز: <b>{fmt_toman(monthly)}</b>\n"
                f"موجودی کیف پول: {fmt_toman(user['wallet'])}",
                kb([[("✅ تأیید تمدید",
                      f"builder_renew_confirm:{tenant_id}:{nonce}",
                      "success")],
                    [("لغو", f"builder_bot:{tenant_id}")]]))
            return
        cur = self.db.conn.execute(
            "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
            (monthly, user["tg_id"], monthly))
        self.db.conn.commit()
        if cur.rowcount != 1:
            order = self.create_order(user["tg_id"], "builder_renew", monthly,
                                      paid_via="card")
            self.db.run("UPDATE orders SET tenant_id=? WHERE id=?",
                        (tenant_id, order["id"]))
            self.tg.send_message(
                chat_id, f"موجودی کیف پول برای تمدید ({fmt_toman(monthly)}) "
                         "کافی نیست؛ پرداخت کارت‌به‌کارت را کامل کنید.")
            return self.start_card_payment(chat_id, user, order)
        self.db.run(
            "INSERT INTO wallet_txns(tg_id,amount,reason,actor,created_at) "
            "VALUES(?,?,?,?,?)",
            (user["tg_id"], -monthly, "تمدید میزبانی ربات",
             user["tg_id"], now_ts()))
        self.extend_tenant(tenant_id, 30, actor=user["tg_id"])
        self.builder_bot_detail(chat_id, user, tenant_id,
                                note="✅ میزبانی ربات ۳۰ روز تمدید شد.")

    def extend_tenant(self, tenant_id, days, actor=None):
        tenant = self.tenant_row(tenant_id)
        if not tenant:
            return False
        base = max(tenant["expires_at"] or 0, now_ts())
        status = "active" if tenant["status"] in ("expired", "active") \
            else tenant["status"]
        self.db.run("UPDATE tenants SET expires_at=?, status=?, updated_at=? "
                    "WHERE id=?", (base + days * DAY, status, now_ts(),
                                   tenant_id))
        self.db.audit(actor, "tenant_extended",
                      f"tenant={tenant_id} days={days}")
        return True

    def builder_tenant_backup(self, chat_id, user, tenant_id):
        tenant = self._owned_tenant_or_none(chat_id, user, tenant_id)
        if not tenant:
            return
        path = Path(tenant["db_path"]) if tenant["db_path"] else None
        if not path or not path.exists():
            self.tg.send_message(chat_id, "دیتابیس ربات پیدا نشد.")
            return
        try:
            conn = sqlite3.connect(str(path))
            try:
                data = self._db_snapshot_bytes(conn)
            finally:
                conn.close()
        except Exception:
            data = path.read_bytes()
        self.tg.send_document_bytes(
            chat_id, f"{tenant['username']}-backup.db", data,
            caption=f"🗄 بکاپ دیتابیس ربات @{esc(tenant['username'])}")
        self.db.audit(user["tg_id"], "tenant_backup",
                      f"tenant={tenant_id}")

    def handle_builder_state(self, chat_id, user, msg, text):
        state, data = user["state"], self.db.state_data(user)
        if state == "builder_token":
            return self.handle_builder_token(chat_id, user, msg, text)
        if state == "builder_brand":
            return self.handle_builder_brand(chat_id, user, text, data)
        if state == "builder_replace_token":
            return self.builder_replace_token(
                chat_id, user, msg, text, data.get("tenant_id"))
        if state == "builder_transfer":
            return self.builder_transfer_tenant(
                chat_id, user, text, data.get("tenant_id"))
        if state == "adm_builder_broadcast" and self.is_admin(user["tg_id"]):
            owners = self.db.one(
                "SELECT COUNT(DISTINCT owner_id) c FROM tenants WHERE "
                "status NOT IN ('deleted','pending','pending_payment')")["c"]
            self.db.set_state(user["tg_id"], "adm_builder_broadcast_confirm",
                              {"text": text[:3500]})
            self.tg.send_message(
                chat_id,
                f"📣 پیش‌نمایش پیام به {owners} مالک ربات:\n\n"
                f"{esc(text[:3500])}\n\nارسال شود؟",
                kb([[("✅ ارسال", "adm_builder_broadcast_confirm",
                      "success")],
                    [("لغو", "adm_sec_broadcast")]]))
            return
        if state == "adm_tenant_search" and self.is_admin(user["tg_id"]):
            self.db.set_state(user["tg_id"], "")
            return self.admin_tenants(chat_id, query=text.strip())
        self.db.set_state(user["tg_id"], "")
        self.builder_show_main(chat_id, user)

    def handle_builder_callback(self, chat_id, user, action, parts):
        tg_id = user["tg_id"]
        if action == "builder_create":
            return self.builder_start_create(chat_id, user)
        if action == "builder_my_bots":
            page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            return self.builder_my_bots(chat_id, user, page)
        if action == "builder_guide":
            return self.builder_guide(chat_id, user)
        if action == "builder_shop":
            return self.show_main(chat_id, user, force_shop=True)
        if action == "builder_confirm" and len(parts) > 1:
            return self.builder_confirm_create(chat_id, user, int(parts[1]))
        if action == "builder_cancel" and len(parts) > 1:
            return self.builder_cancel_create(chat_id, user, int(parts[1]))
        if action == "builder_open" and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                self.tg.send_message(
                    chat_id, f"🤖 ربات شما: https://t.me/{esc(tenant['username'])}",
                    {"inline_keyboard": [[{
                        "text": f"ورود به @{tenant['username']}",
                        "url": f"https://t.me/{tenant['username']}"}]]})
            return
        if action == "builder_bot" and len(parts) > 1:
            return self.builder_bot_detail(chat_id, user, int(parts[1]))
        if action in ("builder_bot_pause", "builder_bot_resume") \
                and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                ok, message = self.builder_pause_tenant(
                    tg_id, tenant["id"], action.endswith("pause"))
                self.builder_bot_detail(
                    chat_id, user, tenant["id"],
                    note=("✅ " if ok else "⚠️ ") + esc(message))
            return
        if action == "builder_bot_token" and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                self.db.set_state(tg_id, "builder_replace_token",
                                  {"tenant_id": tenant["id"]})
                self.tg.send_message(
                    chat_id, "🔑 توکن جدید ربات را از BotFather بفرستید.\n"
                             "پیام حاوی توکن بلافاصله حذف می‌شود.",
                    kb([[("❌ لغو", f"builder_bot:{tenant['id']}")]]))
            return
        if action == "builder_bot_transfer" and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                self.db.set_state(tg_id, "builder_transfer",
                                  {"tenant_id": tenant["id"]})
                self.tg.send_message(
                    chat_id, "آیدی عددی تلگرام مالک جدید را بفرستید:",
                    kb([[("❌ لغو", f"builder_bot:{tenant['id']}")]]))
            return
        if action == "builder_bot_renew" and len(parts) > 1:
            return self.builder_renew_tenant(chat_id, user, int(parts[1]))
        if action == "builder_renew_confirm" and len(parts) > 2:
            data = self.db.state_data(user)
            if user["state"] != "builder_renew_confirm" or \
                    data.get("nonce") != parts[2] or \
                    data.get("tenant_id") != int(parts[1]):
                self.tg.send_message(chat_id, "این تأیید منقضی شده است.")
                return
            self.db.set_state(tg_id, "")
            return self.builder_renew_tenant(chat_id, user, int(parts[1]),
                                             confirmed=True)
        if action == "builder_transfer_confirm" and len(parts) > 2:
            data = self.db.state_data(user)
            if user["state"] != "builder_transfer_confirm" or \
                    data.get("nonce") != parts[2] or \
                    data.get("tenant_id") != int(parts[1]):
                self.tg.send_message(chat_id, "این تأیید منقضی شده است.")
                return
            self.db.set_state(tg_id, "")
            return self.builder_transfer_confirm(
                chat_id, user, int(parts[1]), int(data["target"]))
        if action == "builder_bot_backup" and len(parts) > 1:
            return self.builder_tenant_backup(chat_id, user, int(parts[1]))
        if action == "builder_bot_del" and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                self.tg.send_message(
                    chat_id,
                    f"🗑 حذف ربات @{esc(tenant['username'])} قطعی است؟\n"
                    "دیتابیسش بایگانی می‌شود ولی ربات از کار می‌افتد.",
                    kb([[("🗑 بله، حذف کن",
                          f"builder_bot_del_confirm:{tenant['id']}", "danger"),
                         ("لغو", f"builder_bot:{tenant['id']}")]]))
            return
        if action == "builder_bot_del_confirm" and len(parts) > 1:
            tenant = self._owned_tenant_or_none(chat_id, user, int(parts[1]))
            if tenant:
                ok, message = self.builder_delete_tenant(tg_id, tenant["id"])
                self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") +
                                     esc(message))
                self.builder_my_bots(chat_id, user)
            return
        self.builder_show_main(chat_id, user)

    # -- platform admin -----------------------------------------------------
    def builder_platform_stats(self):
        one = lambda sql: self.db.one(sql)["c"]
        return {
            "total": one("SELECT COUNT(*) c FROM tenants WHERE status!='deleted'"),
            "active": one("SELECT COUNT(*) c FROM tenants WHERE status='active'"),
            "paused": one("SELECT COUNT(*) c FROM tenants WHERE status='paused'"),
            "error": one("SELECT COUNT(*) c FROM tenants WHERE status='error'"),
            "expired": one("SELECT COUNT(*) c FROM tenants WHERE status='expired'"),
            "owners": one("SELECT COUNT(DISTINCT owner_id) c FROM tenants "
                          "WHERE status!='deleted'"),
        }

    def admin_tenants(self, chat_id, query=None, page=0):
        if query is None:
            query = self.db.meta_get("adm_tenant_query", "") or ""
        else:
            self.db.meta_set("adm_tenant_query", query)
        if query:
            q = f"%{query}%"
            tenants = self.db.all(
                "SELECT * FROM tenants WHERE status!='deleted' AND "
                "(username LIKE ? OR brand LIKE ? OR CAST(owner_id AS TEXT) "
                "LIKE ?) ORDER BY id DESC", (q, q, q))
        else:
            tenants = self.db.all(
                "SELECT * FROM tenants WHERE status!='deleted' "
                "ORDER BY id DESC")
        stats = self.builder_platform_stats()
        page_items, page, pages = paginate(tenants, page)
        rows = []
        for t in page_items:
            cached = ""
            if "cached_users" in t.keys() and t["stats_cached_at"]:
                cached = (f" | 👥{self.num(t['cached_users'] or 0)}"
                          f" 🧾{self.num(t['cached_orders'] or 0)}")
            rows.append([(f"🤖 @{t['username']} — "
                          f"{self.TENANT_STATUS_FA.get(t['status'], t['status'])}"
                          f"{cached} | مالک {t['owner_id']}",
                          f"adm_tenant:{t['id']}")])
        if not tenants:
            rows.append([("📘 راهنما", "builder_guide")])
        pager = pager_row("adm_tenants", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔎 جستجو", "adm_tenant_search"),
                     ("📣 پیام به مالکان", "adm_builder_broadcast")])
        rows.append([("⚙️ تنظیمات", "adm_settings_group:builder"),
                     ("🔙 مدیریت", "admin")])
        empty = ("\nهنوز رباتی ساخته نشده؛ لینک ربات‌ساز را به "
                 "فروشنده‌ها بدهید." if not tenants else "")
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🤖 <b>ربات‌های ساخته‌شده</b>\n"
            f"کل: {self.num(stats['total'])} | فعال: {self.num(stats['active'])} | "
            f"متوقف: {self.num(stats['paused'])} | خطا: {self.num(stats['error'])} | "
            f"منقضی: {self.num(stats['expired'])} | مالکان: {self.num(stats['owners'])}"
            + empty,
            kb(rows))

    def builder_periodic(self):
        # Discard abandoned pending creations (token not kept forever).
        self.db.run("DELETE FROM tenants WHERE status='pending' "
                    "AND created_at<?", (now_ts() - 3600,))
        # Refresh cached tenant stats gradually (max 3 per cycle) so the
        # platform admin list reads only the registry.
        try:
            stale = self.db.all(
                "SELECT * FROM tenants WHERE status IN ('active','paused') "
                "AND (stats_cached_at IS NULL OR stats_cached_at<?) "
                "ORDER BY COALESCE(stats_cached_at,0) LIMIT 3",
                (now_ts() - 3600,))
            for tenant in stale:
                self.tenant_stats(tenant, refresh=True)
        except Exception:
            pass
        monthly = self.builder_int("builder_monthly_price")
        if not monthly:
            return
        for tenant in self.db.all(
                "SELECT * FROM tenants WHERE status='active' "
                "AND expires_at IS NOT NULL AND expires_at<?", (now_ts(),)):
            self.db.run("UPDATE tenants SET status='expired', updated_at=? "
                        "WHERE id=?", (now_ts(), tenant["id"]))
            self.notify(tenant["owner_id"],
                        f"⏰ اعتبار میزبانی ربات @{esc(tenant['username'])} "
                        "تمام شد و ربات متوقف شد. برای تمدید از «ربات‌های "
                        "من» اقدام کنید.")
            self.db.audit(None, "tenant_expired", f"tenant={tenant['id']}")

    def periodic_tasks(self):
        if self.builder_mode:
            try:
                self.builder_periodic()
            except Exception as e:
                log_line(f"[builder periodic error] {e}")
        for task in (self._scheduled_broadcasts, self._auto_renewals,
                     self._activate_reserves, self._send_reminders,
                     self._health_checks, self._scheduled_backup,
                     self._log_expiry_summary):
            try:
                task()
            except Exception as e:  # one task never kills the rest
                log_line(f"[periodic {task.__name__} error] {e}")
        if self.db.setting("update_check_enabled") == "1":
            last = int(self.db.meta_get("last_update_check", "0") or 0)
            if now_ts() - last > 86400:
                self.db.meta_set("last_update_check", now_ts())
                self.check_update(notify=True)

    def _scheduled_broadcasts(self):
        for job in self.db.all(
                "SELECT * FROM scheduled_broadcasts WHERE sent=0 AND send_at<=?",
                (now_ts(),)):
            cur = self.db.conn.execute(
                "UPDATE scheduled_broadcasts SET sent=1 WHERE id=? AND sent=0",
                (job["id"],))
            self.db.conn.commit()
            if cur.rowcount != 1:
                continue
            where = "banned=0" + (" AND is_agent=1" if job["segment"] == "agents" else "")
            for row in self.db.all(f"SELECT tg_id FROM users WHERE {where}"):
                self.notify(row["tg_id"], esc(job["text"]))

    def _auto_renewals(self):
        """Auto-renew from wallet when a flagged service is <1 day from
        expiry (checked via stored expiry when known)."""
        for service in self.db.all(
                "SELECT * FROM services WHERE auto_renew=1 AND status='active'"):
            last_fail = int(self.db.meta_get(
                f"autorenew_fail_{service['id']}", "0") or 0)
            if now_ts() - last_fail < 6 * 3600:
                continue  # backoff: no deduct/refund/alert spam
            try:
                info = self.service_live_info(service)
            except Exception:
                continue
            if not info or not info.expire_ts or info.expire_ts - now_ts() > DAY:
                continue
            user = self.db.one("SELECT * FROM users WHERE tg_id=?",
                               (service["tg_id"],))
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (service["plan_id"],)) if service["plan_id"] else None
            amount = self.service_renew_amount(user, service, plan)
            cur = self.db.conn.execute(
                "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
                (amount, service["tg_id"], amount))
            self.db.conn.commit()
            if cur.rowcount != 1:
                self.notify(service["tg_id"],
                            "⚠️ تمدید خودکار انجام نشد: موجودی کیف پول کافی نیست.")
                self.db.run("UPDATE services SET auto_renew=0 WHERE id=?",
                            (service["id"],))
                continue
            order = self.create_order(
                service["tg_id"],
                "buy" if service_kind_of(service) == "unlimited"
                else "renew", amount,
                plan=plan, service=service,
                gb=service["gb"], days=service["days"],
                panel_id=service["panel_id"], paid_via="wallet")
            ok, _ = self.provision_order(order["id"])
            if ok:
                self.notify(service["tg_id"], "🔄 سرویس شما به‌صورت خودکار تمدید شد.")
            else:
                self.db.run("UPDATE orders SET refunded=1 WHERE id=?",
                            (order["id"],))
                self.db.meta_set(f"autorenew_fail_{service['id']}", now_ts())
                self.wallet_change(service["tg_id"], amount,
                                   "بازگشت تمدید خودکار ناموفق", order_id=order["id"])

    def _activate_reserves(self):
        for order in self.db.all(
                "SELECT * FROM orders WHERE kind='reserve' AND status='reserved'"):
            service = self.db.one("SELECT * FROM services WHERE id=?",
                                  (order["reserve_for_service_id"],))
            if not service:
                continue
            try:
                info = self.service_live_info(service)
            except Exception:
                continue
            if not info:
                continue
            expired = info.expire_ts and info.expire_ts <= now_ts()
            exhausted = info.limit_bytes and info.used_bytes >= info.limit_bytes
            if expired or exhausted or info.status in ("expired", "limited"):
                self.db.run("UPDATE orders SET status='provisioning' WHERE id=?",
                            (order["id"],))
                ok, _ = self.provision_order(order["id"])
                if ok:
                    self.notify(order["tg_id"], "🔄 سرویس رزرو شما فعال شد.")

    def reminder_candidates(self, info, service):
        """Pure selection logic (unit-tested)."""
        out = []
        days_left = None
        if info.expire_ts:
            days_left = (info.expire_ts - now_ts()) / DAY
        remind_days = float(self.db.setting("reminder_days", "3") or 3)
        remind_gb = float(self.db.setting("reminder_gb", "1") or 1)
        if days_left is not None and 0 <= days_left <= remind_days \
                and not service["reminded_expiry"]:
            out.append("expiry")
        if info.limit_bytes:
            left_gb = (info.limit_bytes - info.used_bytes) / GB
            if 0 <= left_gb <= remind_gb and not service["reminded_traffic"]:
                out.append("traffic")
        return out

    def _send_reminders(self):
        # Throttle: at most once per 6 hours across cron invocations.
        last = int(self.db.meta_get("last_reminder_run", "0") or 0)
        if now_ts() - last < 6 * 3600:
            return
        self.db.meta_set("last_reminder_run", now_ts())
        cursor = int(self.db.meta_get("reminder_cursor", "0") or 0)
        batch = self.db.all(
            "SELECT * FROM services WHERE status='active' AND id>? "
            "ORDER BY id LIMIT 50", (cursor,))
        if not batch and cursor:
            batch = self.db.all(
                "SELECT * FROM services WHERE status='active' "
                "ORDER BY id LIMIT 50")
        self.db.meta_set("reminder_cursor",
                         batch[-1]["id"] if len(batch) == 50 else 0)
        for service in batch:
            try:
                info = self.service_live_info(service)
            except Exception:
                continue
            if not info:
                continue
            for kind in self.reminder_candidates(info, service):
                if kind == "expiry":
                    days = max(0, round((info.expire_ts - now_ts()) / DAY))
                    self.notify(service["tg_id"],
                                f"⏰ سرویس شما {days} روز دیگر تمام می‌شود. "
                                "برای تمدید از بخش «سرویس‌های من» اقدام کنید.")
                    self.db.run("UPDATE services SET reminded_expiry=1 WHERE id=?",
                                (service["id"],))
                else:
                    left = max(0, (info.limit_bytes - info.used_bytes) / GB)
                    self.notify(service["tg_id"],
                                f"⚠️ فقط {left:.1f} گیگ از حجم سرویس شما مانده است.")
                    self.db.run("UPDATE services SET reminded_traffic=1 WHERE id=?",
                                (service["id"],))

    def _health_checks(self):
        last = int(self.db.meta_get("last_health_run", "0") or 0)
        if now_ts() - last < 900:
            return
        self.db.meta_set("last_health_run", now_ts())
        for panel in self.db.all("SELECT * FROM panels WHERE active=1"):
            if panel["type"] == "manual" or \
                    not self.panel_is_configured(panel):
                continue
            try:
                ok, msg = self.driver_for(panel["id"]).test_connection()
            except Exception as e:
                ok, msg = False, str(e)
            was_ok = panel["last_health_ok"]
            self.db.run("UPDATE panels SET last_health=?, last_health_ok=? WHERE id=?",
                        (now_ts(), 1 if ok else 0, panel["id"]))
            if not ok and was_ok != 0:
                self.alert_admins(
                    f"🚨 پنل «{esc(panel['name'])}» پاسخ نمی‌دهد: {esc(msg)}\n"
                    "فروش پلن‌های این پنل تا برگشت آن متوقف است.")
                self.log_panel_event(panel, False, msg)
            elif ok and was_ok == 0:
                self.alert_admins(
                    f"✅ پنل «{esc(panel['name'])}» دوباره وصل شد: "
                    f"{esc(msg)}\nفروش پلن‌هایش از سر گرفته شد.")
                self.log_panel_event(panel, True, msg)
            # Redox credit rides along with the health test (the
            # driver caches it); persist + low-credit alert (deduped).
            credit = getattr(self._drivers.get(panel["id"]),
                             "last_credit_gb", None)
            if credit is not None and (
                    (panel["type"] or "").lower() == "redox" or
                    self._cpw_is_custom_panel(panel)):
                try:
                    self.db.run(
                        "UPDATE panels SET last_credit_gb=? WHERE id=?",
                        (float(credit), panel["id"]))
                except Exception:
                    pass
                self.check_low_credit(panel, credit)

    def _log_expiry_summary(self):
        """Once per Tehran day: how many active services expire
        within the configured window (count only, no customer
        identifiers). Silent when nothing expires or no group."""
        try:
            if not self.log_group_id() or \
                    not self.log_category_enabled("expiry"):
                return
            today = jalali_date()
            if self.db.meta_get("log_expiry_summary_day", "") == today:
                return
            self.db.meta_set("log_expiry_summary_day", today)
            days = int(float(self.db.setting(
                "log_expiry_summary_days", "3") or 3))
            if days <= 0:
                return
            now = now_ts()
            rows = self.db.all(
                "SELECT expires_at FROM services WHERE status='active' "
                "AND expires_at IS NOT NULL AND expires_at>=? "
                "AND expires_at<=?", (now, now + days * DAY))
            if not rows:
                return
            per_day = {}
            for row in rows:
                left = max(0, int((row["expires_at"] - now) // DAY))
                per_day[left] = per_day.get(left, 0) + 1
            detail = "، ".join(
                f"{count} سرویس تا {left} روز دیگر"
                for left, count in sorted(per_day.items()))
            self.send_log(
                "expiry",
                f"⏰ خلاصه انقضای امروز ({fa_num(today)}):\n"
                f"{len(rows)} سرویس فعال در {days} روز آینده "
                f"منقضی می‌شود ({detail}).")
        except Exception as e:
            log_line(f"[log expiry summary error] {e}")

    def _scheduled_backup(self):
        hours = int(self.db.setting("backup_interval_hours", "24") or 0)
        if not hours:
            return
        last = int(self.db.meta_get("last_backup", "0") or 0)
        if now_ts() - last < hours * 3600:
            return
        self.db.meta_set("last_backup", now_ts())
        self.send_backup()

    @staticmethod
    def _db_snapshot_bytes(conn, _force_file=False):
        """Consistent SQLite snapshot bytes via the online backup API.

        Python 3.11+ can serialize an in-memory copy; 3.10 cannot
        (serialize/deserialize arrived in 3.11), so there the backup
        lands in a temp file first. Reading the live DB path instead
        broke on :memory: databases and could capture a torn file."""
        dest = sqlite3.connect(":memory:")
        try:
            conn.backup(dest)
            if not _force_file and hasattr(dest, "serialize"):
                return dest.serialize()
            import tempfile
            fd, tmp_path = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                file_dest = sqlite3.connect(tmp_path)
                try:
                    dest.backup(file_dest)
                finally:
                    file_dest.close()
                return Path(tmp_path).read_bytes()
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        finally:
            dest.close()

    def send_backup(self, destination=None, caption=None):
        """DB snapshot to admin DMs and/or the private log group.

        destination: None = the log_backup_destination setting
        (dm|group|both; no group configured -> DM, the legacy
        behaviour), or an explicit "dm"/"group"/"both" (the
        «🗄 بکاپ الان» button forces "group"). The backup category
        toggle gates only the group copy. If the group copy fails,
        admins still get the file by DM (plus the one-time failure
        DM from send_log_document) so a kicked bot never silently
        stops backups. Returns {"dm": n, "group": bool}."""
        # Online backup API: consistent snapshot without stopping the bot.
        data = self._db_snapshot_bytes(self.db.conn)
        stamp = datetime.now().strftime("%Y%m%d-%H%M")
        filename = f"mashti-backup-{stamp}.db"
        caption = caption or "🗄 پشتیبان دیتابیس"
        if destination not in ("dm", "group", "both"):
            destination = self.db.setting(
                "log_backup_destination", "both")
            if destination not in ("dm", "group", "both"):
                destination = "both"
        group_sent = False
        if destination in ("group", "both") and self.log_group_id():
            group_sent = self.send_log_document(
                "backup", filename, data,
                caption + "\n⚠️ فایل حساس است؛ گروه را خصوصی نگه دارید.")
        dm_sent = 0
        if destination == "dm" or destination == "both" or \
                (destination == "group" and not group_sent):
            for admin_id in self.admin_ids():
                try:
                    self.tg.send_document_bytes(
                        admin_id, filename, data, caption=caption)
                    dm_sent += 1
                except Exception:
                    pass
        return {"dm": dm_sent, "group": group_sent}

    # -- menus (v1.2.0 layout engine) -------------------------------------------
    def menu_layout(self, which):
        raw = self.db.setting(f"{which}_menu_layout" if which == "admin"
                              else "menu_layout")
        if raw:
            try:
                return normalize_menu_layout(json.loads(raw), which)
            except (ValueError, TypeError):
                pass
        return default_menu_layout(which)

    def _menu_labels_taken(self, exclude=None):
        labels = set()
        for which in ("main", "admin"):
            for row in self.menu_layout(which)["rows"]:
                for btn in row:
                    if exclude and (which, btn["id"]) == exclude:
                        continue
                    labels.add(btn["label"])
        return labels

    def save_menu_layout(self, actor, which, layout, desc):
        layout = normalize_menu_layout(layout, which)
        flat = [b for row in layout["rows"] for b in row]
        if len(flat) > MENU_MAX_BUTTONS or len(layout["rows"]) > MENU_MAX_ROWS:
            return False, "تعداد دکمه/ردیف از حد مجاز بیشتر است."
        labels = [b["label"] for b in flat]
        if len(labels) != len(set(labels)):
            return False, ("نام دکمه‌ها نباید تکراری باشد "
                           "(در حالت کیبوردی باعث تداخل می‌شود).")
        key = "admin_menu_layout" if which == "admin" else "menu_layout"
        self.db.set_setting(key, json.dumps(layout, ensure_ascii=False))
        self.db.audit(actor, "menu_layout_change", f"{which}: {desc}"[:200])
        return True, "ذخیره شد."

    def _find_menu_button(self, layout, btn_id):
        for r, row in enumerate(layout["rows"]):
            for c, btn in enumerate(row):
                if btn["id"] == btn_id:
                    return r, c, btn
        return None

    def menu_button_visible(self, which, btn, user):
        if not btn.get("visible", True):
            return False
        if which == "admin" and btn["id"] in ("adm_tenants",
                                              "adm_sec_tenants") and \
                not self.builder_mode:
            return False
        if which == "admin" and btn["id"] == "adm_sec_sales" and \
                self.builder_mode:
            return False  # legacy shop section; platform has no sales
        if which == "main":
            if btn["id"] == "admin":
                return self.is_admin(user["tg_id"])
            if btn["id"] == "agent_panel" and \
                    self.db.setting("agent_panel_enabled", "1") != "1":
                return False
            toggle = MENU_TOGGLE_SETTING.get(btn["id"])
            if toggle and self.db.setting(toggle, "1") != "1":
                return False
            if btn["id"] == "custom_plan":
                # Visible only when a custom type is enabled, priced
                # and its panel is healthy (same guard as checkout).
                return bool(self.custom_available_kinds())
            feature = MENU_FEATURE_SETTING.get(btn["id"])
            if feature and self.db.setting(feature, "1") != "1":
                return False
        return True

    def visible_menu_rows(self, which, user):
        rows = []
        for row in self.menu_layout(which)["rows"]:
            shown = [b for b in row if self.menu_button_visible(which, b, user)]
            if shown:
                rows.append(shown)
        # Default (unedited) customer layout: primary CTA full-width,
        # the rest compacted two per row so hidden buttons leave no
        # gaps; the admin button joins the last row when it fits.
        if which == "admin" and not self.db.setting("admin_menu_layout"):
            flat = [b for row in rows for b in row]
            return [flat[i:i + 2] for i in range(0, len(flat), 2)]
        if which == "main" and not self.db.setting("menu_layout"):
            flat = [b for row in rows for b in row]
            buy = [b for b in flat if b["id"] == "buy"]
            admin_btn = [b for b in flat if b["id"] == "admin"]
            rest = [b for b in flat if b["id"] not in ("buy", "admin")]
            compact = ([buy] if buy else []) + \
                [rest[i:i + 2] for i in range(0, len(rest), 2)]
            if admin_btn:
                if compact and len(compact[-1]) == 1 and not buy == compact[-1]:
                    compact[-1] = compact[-1] + admin_btn
                else:
                    compact.append(admin_btn)
            return compact
        return rows

    def menu_style(self):
        style = self.db.setting("menu_style", "inline")
        return style if style in MENU_STYLES else "inline"

    def set_menu_style(self, actor, style):
        if style not in MENU_STYLES:
            return False, "سبک منو معتبر نیست."
        self.db.set_setting("menu_style", style)
        self.db.audit(actor, "menu_style_change", style)
        return True, f"سبک منو: {MENU_STYLE_FA[style]}"

    def menu_markup(self, which, user, style=None):
        """Reply markup for one menu in inline or reply style."""
        style = style or self.menu_style()
        rows = self.visible_menu_rows(which, user)
        if style == "reply":
            if not rows:
                return {"remove_keyboard": True}
            one_time = self.db.setting("menu_one_time_keyboard") == "1"
            return {
                "keyboard": [[{"text": b["label"]} for b in row]
                             for row in rows],
                "resize_keyboard":
                    self.db.setting("menu_resize_keyboard", "1") == "1",
                "one_time_keyboard": one_time,
                "is_persistent": (not one_time and
                                  self.db.setting(
                                      "menu_persistent_keyboard", "1") == "1"),
                "input_field_placeholder": "انتخاب کنید…",
            }
        inline_rows = []
        for row in rows:
            out = []
            for btn in row:
                label = btn["label"]
                if which == "main" and btn["kind"] == "builtin" and \
                        self.db.setting("language", "fa") == "en":
                    label = TEXTS["en"].get(btn["id"], label)
                if btn["kind"] == "url":
                    out.append(_btn_dict(label, url=btn["url"],
                                         style=btn.get("style", ""),
                                         emoji_id=btn.get("emoji_id", "")))
                elif btn["kind"] == "builtin":
                    out.append(_btn_dict(label, btn["action"],
                                         style=btn.get("style", ""),
                                         emoji_id=btn.get("emoji_id", "")))
                else:
                    out.append(_btn_dict(
                        label, f"menu_custom:{which}:{btn['id']}",
                        style=btn.get("style", ""),
                        emoji_id=btn.get("emoji_id", "")))
            inline_rows.append(out)
        return {"inline_keyboard": inline_rows}

    def send_menu(self, chat_id, user, which, text):
        style = self.menu_style()
        if style == "both":
            self.tg.send_message(chat_id, text,
                                 self.menu_markup(which, user, "inline"))
            self.tg.send_message(chat_id, "⌨️ منوی کیبوردی:",
                                 self.menu_markup(which, user, "reply"))
        else:
            self.tg.send_message(chat_id, text,
                                 self.menu_markup(which, user, style))

    def main_menu(self, user):
        """Inline main-menu markup (kept for compatibility/tests)."""
        return self.menu_markup("main", user, "inline")

    def show_main(self, chat_id, user, force_shop=False):
        if self.builder_mode and not force_shop:
            return self.builder_show_main(chat_id, user)
        self._send_start_media(chat_id)
        if self.db.setting("language", "fa") == "en":
            welcome = self.tr("welcome").replace("{brand}", esc(self.brand()))
        else:
            welcome = self.db.setting("welcome_text").replace(
                "{brand}", esc(self.brand()))
        welcome = render_table_markup(welcome)
        text = (f"{self.premium_prefix()}{welcome}\n\n"
                f"{self.tr('balance')}: {fmt_toman(user['wallet'])}")
        miniapp = self.db.setting("miniapp_url")
        if miniapp.startswith("https://"):
            self.tg.send_message(chat_id, text, {"inline_keyboard": [[
                {"text": "📱 مینی‌اپ",
                 "web_app": {"url": miniapp}}]]})
            self.send_menu(chat_id, user, "main", "منوی اصلی:")
        else:
            self.send_menu(chat_id, user, "main", text)

    # -- reply-keyboard routing --------------------------------------------------
    def route_menu_label(self, chat_id, user, text):
        """Route a reply-keyboard press (plain text) to its button action.

        Matches the stored (possibly renamed) label of a button visible
        to this user; admin-menu labels only route for admins.
        """
        label = (text or "").strip()
        if not label:
            return False
        # Old (pre-v2.2.0) admin section labels on a stale reply
        # keyboard still route to their section, admins only.
        old_sections = {label: bid for bid, label
                        in OLD_SECTION_LABELS.items()}
        if label in old_sections and self.is_admin(user["tg_id"]):
            self.db.set_state(user["tg_id"], "")
            self.handle_callback({
                "id": "0",
                "from": {"id": user["tg_id"],
                         "username": user["username"] or "",
                         "first_name": user["first_name"] or ""},
                "message": {"chat": {"id": chat_id}},
                "data": old_sections[label]})
            return True
        for which in ("main", "admin"):
            if which == "admin" and not self.is_admin(user["tg_id"]):
                continue
            for row in self.visible_menu_rows(which, user):
                for btn in row:
                    if btn["label"] != label and \
                            OLD_BUILTIN_LABELS.get(btn["id"]) != label:
                        continue
                    self.db.set_state(user["tg_id"], "")
                    if btn["kind"] == "builtin":
                        self.handle_callback({
                            "id": "0",
                            "from": {"id": user["tg_id"],
                                     "username": user["username"] or "",
                                     "first_name": user["first_name"] or ""},
                            "message": {"chat": {"id": chat_id}},
                            "data": btn["action"]})
                    else:
                        self.handle_custom_menu_button(
                            chat_id, user, which, btn["id"])
                    return True
        return False

    def handle_custom_menu_button(self, chat_id, user, which, btn_id):
        if which == "admin" and not self.is_admin(user["tg_id"]):
            self.tg.send_message(chat_id, "⛔ فقط مدیریت.")
            return
        found = self._find_menu_button(self.menu_layout(which), btn_id)
        if not found:
            return
        btn = found[2]
        back = ("🔙 داشبورد", "admin") if which == "admin" \
            else ("🔙 خانه", "home")
        if btn["kind"] == "url":
            self.tg.send_message(
                chat_id, f"🔗 {esc(btn['label'])}\n{esc(btn['url'])}",
                {"inline_keyboard": [
                    [{"text": btn["label"], "url": btn["url"]}],
                    [{"text": back[0], "callback_data": back[1]}]]})
        elif btn["kind"] in ("text", "submenu"):
            body = btn.get("text") or "به‌زودی…"
            title = f"<b>{esc(btn['label'])}</b>\n" if btn["kind"] == "submenu" \
                else ""
            self.tg.send_message(chat_id, title + esc(body), kb([[back]]))

    # -- layout editing operations (admin) ---------------------------------------
    def menu_move(self, actor, which, btn_id, op):
        layout = self.menu_layout(which)
        found = self._find_menu_button(layout, btn_id)
        if not found:
            return False, "دکمه پیدا نشد."
        r, c, btn = found
        rows = layout["rows"]
        if op in ("up", "down"):
            flat = [(rr, cc) for rr, row in enumerate(rows)
                    for cc in range(len(row))]
            idx = flat.index((r, c))
            j = idx - 1 if op == "up" else idx + 1
            if not 0 <= j < len(flat):
                return False, "دکمه همین حالا اول/آخر منو است."
            r2, c2 = flat[j]
            rows[r][c], rows[r2][c2] = rows[r2][c2], rows[r][c]
        elif op in ("prev_row", "next_row"):
            target = r - 1 if op == "prev_row" else r + 1
            if 0 <= target < len(rows) and \
                    len(rows[target]) >= MENU_MAX_PER_ROW:
                return False, f"هر ردیف حداکثر {MENU_MAX_PER_ROW} دکمه دارد."
            if not 0 <= target < len(rows) and \
                    len(rows) >= MENU_MAX_ROWS and len(rows[r]) > 1:
                return False, f"حداکثر {MENU_MAX_ROWS} ردیف مجاز است."
            rows[r].pop(c)
            if not rows[r]:
                rows.pop(r)
                if op == "next_row":
                    target = r  # the row below shifted into place
            if target < 0:
                rows.insert(0, [btn])
            elif target >= len(rows):
                rows.append([btn])
            else:
                rows[target].append(btn)
        else:
            return False, "عملیات نامعتبر است."
        return self.save_menu_layout(actor, which, layout,
                                     f"move {btn_id} {op}")

    def menu_toggle_button(self, actor, which, btn_id):
        layout = self.menu_layout(which)
        found = self._find_menu_button(layout, btn_id)
        if not found:
            return False, "دکمه پیدا نشد."
        btn = found[2]
        if btn.get("visible", True):
            visible = sum(1 for row in layout["rows"] for b in row
                          if b.get("visible", True))
            if visible <= 1:
                return False, "نمی‌شود همه دکمه‌های منو را مخفی کرد."
        btn["visible"] = not btn.get("visible", True)
        toggle = MENU_TOGGLE_SETTING.get(btn_id) if which == "main" else None
        if toggle:
            self.db.set_setting(toggle, "1" if btn["visible"] else "0")
        return self.save_menu_layout(
            actor, which, layout,
            f"{'show' if btn['visible'] else 'hide'} {btn_id}")

    def menu_rename(self, actor, which, btn_id, label):
        ok, label, error = validate_menu_label(label)
        if not ok:
            return False, error
        if label in self._menu_labels_taken(exclude=(which, btn_id)):
            return False, ("این نام قبلاً برای دکمه دیگری استفاده شده؛ "
                           "نام‌ها نباید تکراری باشند.")
        layout = self.menu_layout(which)
        found = self._find_menu_button(layout, btn_id)
        if not found:
            return False, "دکمه پیدا نشد."
        found[2]["label"] = label
        return self.save_menu_layout(actor, which, layout,
                                     f"rename {btn_id}")

    def menu_add_custom(self, actor, which, kind, label, content):
        if kind not in ("url", "text", "submenu"):
            return False, "نوع دکمه معتبر نیست."
        ok, label, error = validate_menu_label(label)
        if not ok:
            return False, error
        if label in self._menu_labels_taken():
            return False, ("این نام قبلاً برای دکمه دیگری استفاده شده؛ "
                           "نام‌ها نباید تکراری باشند.")
        content = str(content or "").strip()
        if kind == "url" and not valid_menu_url(content):
            return False, "لینک معتبر نیست؛ با https:// شروع شود."
        if kind in ("text", "submenu") and not content:
            return False, "متن دکمه نمی‌تواند خالی باشد."
        if len(content) > MENU_TEXT_MAX:
            return False, f"متن حداکثر {MENU_TEXT_MAX} حرف باشد."
        layout = self.menu_layout(which)
        flat = [b for row in layout["rows"] for b in row]
        if len(flat) >= MENU_MAX_BUTTONS:
            return False, f"حداکثر {MENU_MAX_BUTTONS} دکمه در هر منو مجاز است."
        btn_id = "custom_" + secrets.token_hex(3)
        while self._find_menu_button(layout, btn_id):
            btn_id = "custom_" + secrets.token_hex(3)
        btn = {"id": btn_id, "label": label, "kind": kind, "visible": True}
        btn["url" if kind == "url" else "text"] = content
        # New buttons land in their own row, above the admin row on main.
        insert_at = len(layout["rows"])
        if which == "main":
            for i, row in enumerate(layout["rows"]):
                if any(b["id"] == "admin" for b in row):
                    insert_at = i
                    break
        layout["rows"].insert(insert_at, [btn])
        ok, msg = self.save_menu_layout(actor, which, layout,
                                        f"add custom {kind} {btn_id}")
        return (ok, btn_id if ok else msg)

    def menu_edit_custom_content(self, actor, which, btn_id, content):
        layout = self.menu_layout(which)
        found = self._find_menu_button(layout, btn_id)
        if not found or found[2]["kind"] == "builtin":
            return False, "دکمه سفارشی پیدا نشد."
        btn = found[2]
        content = str(content or "").strip()
        if btn["kind"] == "url":
            if not valid_menu_url(content):
                return False, "لینک معتبر نیست؛ با https:// شروع شود."
            btn["url"] = content
        else:
            if not content or len(content) > MENU_TEXT_MAX:
                return False, f"متن باید ۱ تا {MENU_TEXT_MAX} حرف باشد."
            btn["text"] = content
        return self.save_menu_layout(actor, which, layout,
                                     f"edit custom {btn_id}")

    def menu_delete_custom(self, actor, which, btn_id):
        layout = self.menu_layout(which)
        found = self._find_menu_button(layout, btn_id)
        if not found:
            return False, "دکمه پیدا نشد."
        if found[2]["kind"] == "builtin":
            return False, "دکمه‌های اصلی حذف نمی‌شوند؛ می‌توانید مخفی‌شان کنید."
        r, c, _ = found
        layout["rows"][r].pop(c)
        layout["rows"] = [row for row in layout["rows"] if row]
        return self.save_menu_layout(actor, which, layout,
                                     f"delete custom {btn_id}")

    def menu_set_columns(self, actor, which, cols):
        if cols not in (1, 2, 3):
            return False, "تعداد ستون باید ۱، ۲ یا ۳ باشد."
        layout = self.menu_layout(which)
        flat = [b for row in layout["rows"] for b in row]
        layout["rows"] = [flat[i:i + cols]
                          for i in range(0, len(flat), cols)]
        return self.save_menu_layout(actor, which, layout,
                                     f"columns {cols}")

    def menu_reset(self, actor, which):
        key = "admin_menu_layout" if which == "admin" else "menu_layout"
        self.db.set_setting(key, "")
        if which == "main":
            for toggle in MENU_TOGGLE_SETTING.values():
                self.db.set_setting(toggle, "1")
        self.db.audit(actor, "menu_layout_reset", which)
        return True, "چیدمان به حالت پیش‌فرض برگشت."

    # -- layout editor UI (admin, Persian) ---------------------------------------
    def admin_menu_editor(self, chat_id):
        style = self.menu_style()

        def toggle_btn(key, label):
            on = self.db.setting(key, "1") == "1"
            return (f"{'✅' if on else '⛔'} {label}",
                    f"adm_menu_kb_toggle:{key}")
        rows = [
            [("🎨 منوی مشتری", "adm_menu_edit:main"),
             ("🛠 منوی مدیریت", "adm_menu_edit:admin")],
            [(f"سبک منو: {MENU_STYLE_FA[style]}", "adm_menu_style")],
            [toggle_btn("menu_resize_keyboard", "کیبورد متناسب"),
             toggle_btn("menu_persistent_keyboard", "کیبورد همیشه")],
            [toggle_btn("menu_one_time_keyboard", "کیبورد یک‌بارمصرف")],
            [("👁 پیش‌نمایش مشتری", "adm_menu_preview:main"),
             ("👁 پیش‌نمایش مدیریت", "adm_menu_preview:admin")],
            [("🔙 داشبورد", "admin"), ("🏠 خانه", "home")],
        ]
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🎨 ظاهر و منو ← <b>چیدمان منو</b>\n"
            "سبک منو: 🪟 شیشه‌ای (دکمه زیر پیام)، ⌨️ کیبوردی (جای "
            "کیبورد تایپ) یا هر دو.\n"
            "جای هر دکمه، ردیفش، نام و نمایش/مخفی‌بودنش از همین‌جا "
            "قابل تنظیم است و دکمه سفارشی (لینک/متن/زیرمنو) هم "
            "می‌توانید اضافه کنید.",
            kb(rows))

    def admin_menu_edit(self, chat_id, which):
        layout = self.menu_layout(which)
        title = "منوی مشتری" if which == "main" else "منوی مدیریت"
        lines = [f"🎨 <b>چیدمان {title}</b> — سبک فعلی: "
                 f"{MENU_STYLE_FA[self.menu_style()]}"]
        rows, n = [], 0
        for r, row in enumerate(layout["rows"], 1):
            cells = []
            for btn in row:
                n += 1
                mark = "👁" if btn.get("visible", True) else "🙈"
                cells.append(f"[{esc(btn['label'])} {mark}]")
                rows.append([(f"{n}. {btn['label']} {mark}",
                              f"adm_menu_btn:{which}:{btn['id']}")])
            fa_r = str(r).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
            lines.append(f"ردیف {fa_r}: " + " ".join(cells))
        lines.append("برای جابه‌جایی/تغییر نام/مخفی‌کردن، روی دکمه بزنید.")
        rows.append([("۱ ستونه", f"adm_menu_cols:{which}:1"),
                     ("۲ ستونه", f"adm_menu_cols:{which}:2")])
        rows.append([("۳ ستونه", f"adm_menu_cols:{which}:3"),
                     ("👁 پیش‌نمایش", f"adm_menu_preview:{which}")])
        rows.append([("➕ دکمه سفارشی", f"adm_menu_add:{which}"),
                     ("♻️ پیش‌فرض", f"adm_menu_reset:{which}")])
        rows.append([("🔙 چیدمان منو", "adm_menu_editor"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(chat_id, "\n".join(lines), kb(rows))

    def admin_menu_button(self, chat_id, which, btn_id):
        found = self._find_menu_button(self.menu_layout(which), btn_id)
        if not found:
            return self.admin_menu_edit(chat_id, which)
        r, c, btn = found
        kind_fa = {"builtin": "دکمه اصلی", "url": "لینک",
                   "text": "متن", "submenu": "زیرمنو"}[btn["kind"]]
        extra = ""
        if btn["kind"] == "url":
            extra = f"\nلینک: {esc(btn['url'])}"
        elif btn["kind"] in ("text", "submenu"):
            extra = f"\nمتن: {esc((btn.get('text') or '')[:200])}"
        if which == "main" and btn_id == "admin":
            extra += "\nℹ️ این دکمه فقط برای ادمین‌ها نمایش داده می‌شود."
        rows = [
            [("⬆️ بالاتر", f"adm_menu_move:{which}:{btn_id}:up"),
             ("⬇️ پایین‌تر", f"adm_menu_move:{which}:{btn_id}:down")],
            [("⏫ ردیف قبل", f"adm_menu_move:{which}:{btn_id}:prev_row"),
             ("⏬ ردیف بعد", f"adm_menu_move:{which}:{btn_id}:next_row")],
            [(("🙈 مخفی کن" if btn.get("visible", True) else "👁 نشان بده"),
              f"adm_menu_toggle:{which}:{btn_id}"),
             ("✏️ تغییر نام", f"adm_menu_rename:{which}:{btn_id}")],
        ]
        rows.append([(f"🎨 رنگ: {BUTTON_STYLE_FA.get(btn.get('style',''), '')}",
                      f"adm_menu_btn_style:{which}:{btn_id}"),
                     ("✨ ایموجی پرمیوم",
                      f"adm_menu_btn_emoji:{which}:{btn_id}")])
        if btn["kind"] != "builtin":
            rows.append([("✏️ ویرایش محتوا",
                          f"adm_menu_content:{which}:{btn_id}"),
                         ("🗑 حذف دکمه", f"adm_menu_del:{which}:{btn_id}")])
        rows.append([("🔙 دکمه‌ها", f"adm_menu_edit:{which}"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            f"🔘 <b>{esc(btn['label'])}</b> ({kind_fa})\n"
            f"ردیف {r + 1}، ستون {c + 1} | "
            f"{'نمایش داده می‌شود 👁' if btn.get('visible', True) else 'مخفی است 🙈'}"
            f"{extra}",
            kb(rows))

    def admin_menu_preview(self, chat_id, which, user):
        self.tg.send_message(
            chat_id, "👁 پیش‌نمایش دقیقاً همان چیزی است که "
                     + ("مشتری می‌بیند:" if which == "main"
                        else "در پنل مدیریت می‌بینید:"))
        if which == "main":
            fake = {"tg_id": 0, "username": "", "first_name": "", "wallet": 0}
            welcome = self.db.setting("welcome_text").replace(
                "{brand}", self.brand())
            self.send_menu(chat_id, fake, "main",
                           f"{welcome}\n\n💰 موجودی کیف پول: {fmt_toman(0)}")
        else:
            self.send_menu(chat_id, user, "admin",
                           f"🛠 <b>پنل مدیریت {esc(self.brand())}</b>")

    # -- update handling ---------------------------------------------------------
    def handle_update(self, update):
        try:
            if "callback_query" in update:
                self.handle_callback(update["callback_query"])
            elif "message" in update:
                self.handle_message(update["message"])
            return True
        except Exception as e:  # never let one update kill the poll loop
            # Friendly face for the user, throttled alert for admins,
            # sanitized log line (never a token) for the operator.
            safe = re.sub(r"\d{5,}:[A-Za-z0-9_-]{20,}", "••••", str(e))
            log_line(f"[error] update handling: {safe[:300]}")
            obj = update.get("callback_query") or update.get("message") or {}
            chat_id = ((obj.get("message") or obj).get("chat") or {}).get("id")
            if chat_id:
                try:
                    self.tg.send_message(
                        chat_id,
                        "⚠️ یک خطای موقت پیش آمد. لطفاً دوباره تلاش کنید؛ "
                        "اگر تکرار شد، از پشتیبانی کمک بگیرید.",
                        kb([[("🏠 خانه", "home")]]))
                except Exception:
                    pass
            try:
                last = int(self.db.meta_get("last_error_alert", "0") or 0)
                if now_ts() - last > 3600:
                    self.db.meta_set("last_error_alert", now_ts())
                    self.alert_admins(
                        "🚨 خطای داخلی ربات (جزئیات در لاگ سرور).\n"
                        + esc(safe[:200]))
            except Exception:
                pass
            return False

    def _sender(self, obj):
        frm = obj.get("from") or {}
        return frm.get("id"), frm.get("username", ""), frm.get("first_name", "")

    def handle_message(self, msg):
        tg_id, username, first_name = self._sender(msg)
        if not tg_id:
            return
        chat = msg.get("chat") or {}
        chat_id = chat.get("id", tg_id)
        if chat.get("type") in ("group", "supergroup", "channel"):
            return self.handle_group_message(msg, chat, tg_id)
        text = (msg.get("text") or msg.get("caption") or "").strip()
        referred_by = None
        if text.split()[0].split("@")[0] == "/start" if text else False:
            m = re.search(r"ref_(\d+)", text)
            if m:
                referred_by = int(m.group(1))
        existed = self.db.one("SELECT 1 FROM users WHERE tg_id=?",
                              (tg_id,))
        user = self.db.ensure_user(tg_id, username, first_name, referred_by)
        if not existed:
            self.log_new_user(user)
        # v3.6.0 owner claim: fresh install, BotFather token owner
        # starts first and becomes owner (locked afterwards).
        _cmd0 = text.split()[0].split("@")[0].lower() if text else ""
        if _cmd0 == "/claim" and self.owner_id() is None:
            code = text.split()[1] if len(text.split()) > 1 else ""
            ok, message = self.claim_owner(tg_id, code)
            if ok:
                self.tg.send_message(
                    chat_id,
                    "👑 <b>شما صاحب ربات شدید.</b>\n"
                    "پنل مدیریت کامل در اختیار شماست؛ پنل، پلن، "
                    "قیمت، کارت پرداخت و پیامک بانکی را از همان‌جا "
                    "تنظیم کنید.",
                    kb([[("🛠 پنل مدیریت", "admin")],
                        [("🚀 راه‌اندازی", "adm_sec_setup")]]))
            else:
                self.tg.send_message(chat_id, "⚠️ " + message)
            return
        if _cmd0 == "/start" and self.owner_id() is None:
            ok, message = self.claim_owner(tg_id)
            if ok:
                self.tg.send_message(
                    chat_id,
                    "👑 <b>شما صاحب ربات شدید.</b>\n"
                    "چون اولین نفری هستید که ربات تازه‌نصب‌شده را "
                    "استارت کردید، مالک و مدیر کامل آن شدید. "
                    "همه‌چیز از پنل مدیریت تنظیم می‌شود.",
                    kb([[("🛠 پنل مدیریت", "admin")],
                        [("🚀 راه‌اندازی", "adm_sec_setup")]]))
                return
            self.tg.send_message(
                chat_id,
                "🔑 این ربات هنوز صاحب ندارد و کد راه‌اندازی "
                "می‌خواهد؛ صاحب توکن BotFather باید دستور "
                "<code>/claim کد</code> را بفرستد.")
            return
        if user["banned"] and not self.is_admin(tg_id):
            self.tg.send_message(chat_id, "⛔ دسترسی شما به ربات محدود شده است.")
            return
        if not self.is_admin(tg_id):
            if self.db.setting("maintenance_mode") == "1":
                self.tg.send_message(chat_id, "🛠 ربات موقتاً در حال به‌روزرسانی است.")
                return
            channel = self.db.setting("required_channel_id")
            if channel and not text.startswith("/setup"):
                try:
                    member = self.tg.get_chat_member(int(channel), tg_id)
                    status = (member or {}).get("status", "")
                except Exception:
                    status = "member"  # never lock users out on API errors
                if status in ("left", "kicked"):
                    link = self.db.setting("required_channel_link")
                    self.tg.send_message(
                        chat_id, "برای استفاده از ربات ابتدا در کانال ما عضو شوید:"
                        + (f"\n{link}" if link else ""))
                    return
        cmd = text.split()[0].split("@")[0] if text else ""
        if cmd == "/about":
            about = self.db.setting("shop_about")
            support = self.db.setting("support_username")
            self.tg.send_message(
                chat_id,
                f"ℹ️ <b>{esc(self.brand())}</b>\n"
                + (f"{esc(about)}\n" if about else "")
                + (f"پشتیبانی: @{esc(support)}\n" if support else "")
                + f"قدرت‌گرفته از {PROJECT_NAME_FA} ({PROJECT_NAME}) نسخه {VERSION}\n"
                "سازنده: طاها خسروی (Taha Khosravi) — @Cratebots\n"
                "نرم‌افزار آزاد و متن‌باز تحت مجوز GPL-3.0")
            return
        if cmd == "/setup":
            return self._setup_command(chat_id, tg_id, text)
        if cmd in ("/start", "/cancel", "/help"):
            self.db.set_state(tg_id, "")
            return self.show_main(chat_id, user)
        if cmd == "/admin":
            self.db.set_state(tg_id, "")
            return self.show_admin(chat_id, user)
        if cmd in ("/setlog", "/unsetlog"):
            self.tg.send_message(
                chat_id,
                "🔔 این دستور را داخل گروه خصوصی لاگ بفرستید: "
                "ربات را به گروه اضافه کنید و آنجا "
                "<code>/setlog</code> را بزنید. تنظیمات کامل: "
                "/admin ← تنظیمات ← 🔔 اعلان و لاگ.",
                kb([[("🔔 گروه لاگ", "adm_loggroup")],
                    [("🏠 خانه", "home")]]))
            return
        if self.builder_mode and cmd == "/create":
            return self.builder_start_create(chat_id, user)
        if self.builder_mode and cmd == "/mybots":
            return self.builder_my_bots(chat_id, user)
        if cmd in ("/buy", "/services", "/wallet", "/support",
                   "/orders", "/agent"):
            self.db.set_state(tg_id, "")  # commands never leak state
            user = self.db.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        if self.builder_mode and cmd in ("/buy", "/services", "/orders",
                                         "/agent"):
            return self.builder_show_main(chat_id, user)
        if cmd == "/buy":
            return self.show_categories(chat_id, user)
        if cmd == "/services":
            return self.show_services(chat_id, user)
        if cmd == "/wallet":
            return self.show_wallet(chat_id, user)
        if cmd == "/support":
            return self.show_support_categories(chat_id, user)
        if cmd == "/orders":
            return self.show_orders(chat_id, user)
        if cmd == "/agent":
            return self.show_agent_panel(chat_id, user)
        # Bank-SMS fallback (no inbound port needed): an admin
        # forwarding/pasting the bank deposit SMS in private chat
        # auto-matches and approves the pending card order.
        if text and self.is_admin(tg_id) and \
                not (user["state"] or "").startswith("adm_") and \
                bank_sms.parse_bank_sms(text):
            result = self.process_bank_sms(
                text, source="telegram", actor=tg_id)
            self.tg.send_message(
                chat_id, result["message"],
                kb([[("📩 پیامک بانکی", "adm_sms")],
                    [("🧾 رسیدها", "adm_receipts")]]))
            return
        # Reply-keyboard menu presses arrive as plain text with the
        # button's (possibly renamed) label. Route them like inline
        # callbacks, except mid-admin-flow where the text is input.
        state = user["state"] or ""
        if self.builder_mode and text in self.BUILDER_LABELS and \
                not state.startswith("adm_"):
            # Reply-keyboard press mid-flow = navigation, never input
            # (a shop must not end up named «💳 کیف پول»).
            self.db.set_state(tg_id, "")
            user = self.db.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
            state = ""
        if self.builder_mode and (state.startswith("builder_") or
                                  state in ("adm_builder_broadcast",
                                            "adm_tenant_search")):
            return self.handle_builder_state(chat_id, user, msg, text)
        if self.builder_mode and text in self.BUILDER_LABELS and \
                not state.startswith("adm_"):
            action = self.BUILDER_LABELS[text]
            if action == "admin":
                return self.show_admin(chat_id, user)
            if action == "wallet":
                return self.show_wallet(chat_id, user)
            if action == "support":
                return self.show_support_categories(chat_id, user)
            return self.handle_builder_callback(chat_id, user, action, [action])
        if text and not text.startswith("/") and \
                not state.startswith("adm_"):
            if self.route_menu_label(chat_id, user, text):
                return
        if text.startswith("/") and not state.startswith("adm_"):
            # Mid-admin-flow text starting with "/" is input, not a
            # command (e.g. a custom-panel endpoint path /api/users).
            self.tg.send_message(
                chat_id, "این دستور را نمی‌شناسم. 🤔 از منوی زیر انتخاب کنید:",
                kb([[("🏠 خانه", "home")]]))
            return
        # Admin media capture (banner/sticker/GIF by sending the media)
        if state.startswith("adm_media_") and self.is_admin(tg_id):
            return self.handle_admin_media(chat_id, user, msg, state)
        if state == "adm_restore" and self.is_admin(tg_id):
            return self.handle_admin_restore(chat_id, user, msg)
        # stateful input
        if state:
            return self.handle_state(chat_id, user, msg, text)
        if not text:
            # Sticker/photo/voice with no active flow: a short hint,
            # not a full menu flood.
            self.tg.send_message(
                chat_id, "پیامتان رسید. برای ادامه از منو انتخاب کنید 👇",
                kb([[("🏠 خانه", "home")]]))
            return
        self.show_main(chat_id, user)

    def handle_group_message(self, msg, chat, tg_id):
        """The bot is silent in groups except for the log-group
        setup commands from an admin: /setlog makes this group the
        private admin log group, /unsetlog removes it. Everything
        else (including non-admin commands) is ignored — no reply,
        no user row, no wallet/menu leakage."""
        if chat.get("type") not in ("group", "supergroup"):
            return
        text = (msg.get("text") or "").strip()
        cmd = text.split()[0].split("@")[0].lower() if text else ""
        if cmd not in ("/setlog", "/unsetlog"):
            # Bank-SMS fallback: an admin forwarding the bank SMS
            # into the private log group auto-matches/approves.
            if text and self.is_admin(tg_id) and \
                    self.log_group_id() == chat.get("id") and \
                    bank_sms.parse_bank_sms(text):
                result = self.process_bank_sms(
                    text, source="telegram_group", actor=tg_id)
                try:
                    self.tg.send_message(chat.get("id"),
                                         result["message"])
                except Exception:
                    pass
            return
        if not self.is_admin(tg_id):
            return  # silent: do not confirm admin-only commands
        chat_id = chat.get("id")
        if cmd == "/setlog":
            ok, message = self.set_log_group(
                tg_id, chat_id, chat.get("title", ""))
            if not ok:
                self.notify(tg_id, "⚠️ " + message)
            return
        if self.log_group_id() == chat_id:
            self.remove_log_group(tg_id)
            try:
                self.tg.send_message(
                    chat_id, "🗑 این گروه دیگر گروه لاگ نیست؛ "
                    "اعلان‌ها به اینجا نمی‌آیند.")
            except Exception:
                pass

    def _setup_command(self, chat_id, tg_id, text):
        parts = text.split()
        code = parts[1] if len(parts) > 1 else ""
        stored = self.db.meta_get("setup_code_hash")
        expiry = int(self.db.meta_get("setup_code_expiry", "0") or 0)
        digest = hashlib.sha256(code.encode()).hexdigest() if code else ""
        if not stored or expiry < now_ts() or digest != stored:
            self.tg.send_message(chat_id, "کد راه‌اندازی معتبر نیست یا منقضی شده است.")
            return
        self.db.meta_set("setup_code_hash", "")
        extra = [x for x in re.split(r"[,\s]+", self.db.setting("extra_admin_ids", ""))
                 if x.isdigit()]
        if str(tg_id) not in extra:
            extra.append(str(tg_id))
        self.db.set_setting("extra_admin_ids", ",".join(extra))
        if not self.db.setting("owner_tg_id", "").isdigit() and \
                not self.cfg.admin_ids:
            self.db.set_setting("owner_tg_id", str(tg_id))
        self.db.audit(tg_id, "setup_admin_claimed")
        self.tg.send_message(
            chat_id, "👑 شما صاحب ربات و ادمین ثبت شدید. /admin")

    # -- customer flows -----------------------------------------------------
    def shop_kind_counts(self):
        """Active, healthy-panel plan count per product kind."""
        counts = {}
        for plan in self.db.all(
                "SELECT kind, panel_id FROM plans WHERE active=1"):
            if self.panel_healthy(plan["panel_id"]):
                kind = plan_kind_of(plan)
                counts[kind] = counts.get(kind, 0) + 1
        return counts

    def show_categories(self, chat_id, user):
        """Shop entry: categories BY TYPE, shown only when that type
        actually has sellable products (active plan on a healthy
        panel), plus حجم دلخواه when a custom type is available."""
        counts = self.shop_kind_counts()
        custom_kinds = self.custom_available_kinds()
        if not counts and not custom_kinds:
            rows = [[("🏠 خانه", "home")]]
            text = ("فعلاً پلنی برای فروش فعال نیست؛ کمی بعد سر "
                    "بزنید. 🙏")
            if self.is_admin(user["tg_id"]):
                text = ("هنوز محصول فعالی برای فروش ندارید. از "
                        "چک‌لیست راه‌اندازی، پنل و پلن‌ها را تنظیم و "
                        "فعال کنید؛ یا در تنظیمات ← فروش، حجم دلخواه "
                        "را قیمت‌گذاری و روشن کنید.")
                rows = [[("🚀 راه‌اندازی", "adm_sec_setup")],
                        [("🏠 خانه", "home")]]
            self.tg.send_message(chat_id, text, kb(rows))
            return
        labels = {"metered": "📦 حجمی", "unlimited": "♾️ نامحدود",
                  "proxy": "✈️ پروکسی", "dns": "🌐 DNS"}
        buttons = [(labels[kind], f"kindcat:{kind}")
                   for kind in PLAN_KINDS if counts.get(kind)]
        if custom_kinds:
            buttons.append(("🎛 حجم دلخواه", "custom_plan"))
        rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
        rows.append([("🏠 خانه", "home")])
        self._send_banner(chat_id, "banner_products_file_id")
        self.tg.send_message(chat_id, "🛒 چه نوع سرویسی می‌خواهید؟",
                             kb(rows))

    def show_plans_by_kind(self, chat_id, user, kind, page=0):
        kind = str(kind or "").lower()
        if kind not in PLAN_KINDS:
            return self.show_categories(chat_id, user)
        plans = [p for p in self.db.all(
            "SELECT * FROM plans WHERE active=1 AND "
            "COALESCE(kind,'metered')=? ORDER BY category, sort, price",
            (kind,)) if self.panel_healthy(p["panel_id"])]
        if not plans:
            self.tg.send_message(
                chat_id, "⚠️ این نوع سرویس موقتاً در دسترس نیست؛ "
                         "کمی بعد دوباره تلاش کنید.",
                kb([[("🔙 فروشگاه", "buy"), ("🏠 خانه", "home")]]))
            return
        page_items, page, pages = paginate(plans, page)
        rows = []
        for plan in page_items:
            price = self.plan_price(user, plan)
            label = (f"{plan['name']} | {plan_spec_fa(plan)} | "
                     f"{fmt_toman(price)}")
            if (plan["category"] or "عمومی") != "عمومی":
                label += f" | 📍 {plan['category']}"
            rows.append([(label, f"plan:{plan['id']}")])
        pager = pager_row(f"kindcat:{kind}", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 فروشگاه", "buy"), ("🏠 خانه", "home")])
        title = (f"{PLAN_KIND_ICON[kind]} پلن‌های "
                 f"{PLAN_KIND_FA[kind]}:")
        self.tg.send_message(chat_id, title, kb(rows))

    def show_plans(self, chat_id, user, category, page=0, cat_index=None):
        plans = self.db.all(
            "SELECT p.*, pn.name panel_name FROM plans p "
            "LEFT JOIN panels pn ON pn.id=p.panel_id "
            "WHERE p.active=1 AND p.category=? ORDER BY p.sort, p.price", (category,))
        plans = [p for p in plans if self.panel_healthy(p["panel_id"])]
        if not plans:
            self.tg.send_message(
                chat_id, "⚠️ پلن‌های این دسته موقتاً در دسترس نیستند؛ "
                         "کمی بعد دوباره تلاش کنید.",
                kb([[("🔙 دسته‌بندی‌ها", "buy"), ("🏠 خانه", "home")]]))
            return
        page_items, page, pages = paginate(plans, page)
        rows = []
        for plan in page_items:
            price = self.plan_price(user, plan)
            label = (f"{plan['name']} | {plan_spec_fa(plan)} | "
                     f"{fmt_toman(price)}")
            rows.append([(label, f"plan:{plan['id']}")])
        if pages > 1 and cat_index is not None:
            pager = []
            if page > 0:
                pager.append(("⬅️ قبلی", f"cat:{cat_index}:{page - 1}"))
            pager.append((f"{fa_num(page + 1)}/{fa_num(pages)}", "noop"))
            if page < pages - 1:
                pager.append(("بعدی ➡️", f"cat:{cat_index}:{page + 1}"))
            rows.append(pager)
        rows.append([("🔙 دسته‌بندی‌ها", "buy"), ("🏠 خانه", "home")])
        self.tg.send_message(chat_id, f"پلن‌های «{esc(category)}»:", kb(rows))

    def show_plan_detail(self, chat_id, user, plan_id):
        plan = self.db.one("SELECT * FROM plans WHERE id=? AND active=1", (plan_id,))
        if not plan:
            self.tg.send_message(chat_id, "این پلن دیگر فعال نیست.")
            return
        if not self.panel_healthy(plan["panel_id"]):
            self.tg.send_message(
                chat_id, "⚠️ این سرویس موقتاً در دسترس نیست؛ کمی بعد دوباره تلاش کنید.")
            return
        price = self.plan_price(user, plan)
        pending = self.db.state_data(user).get("discount_code")
        discount_note = ""
        if pending:
            discounted_price, err = self.apply_discount_code(pending, price)
            if not err:
                price = discounted_price
                discount_note = f"\n🎟 کد تخفیف اعمال شد: {esc(pending)}"
            else:
                pending = ""
        nonce = secrets.token_hex(4)
        self.db.set_state(user["tg_id"], "checkout",
                          {"plan_id": plan_id, "nonce": nonce, "price": price,
                           "discount_code": pending or ""})
        rows = [[("👛 کیف پول", f"pay_wallet:{plan_id}:{nonce}", "primary"),
                 ("💳 کارت‌به‌کارت", f"pay_card:{plan_id}:{nonce}")]]
        gateways = [(f"🌐 {self.GATEWAY_LABELS[gw]}",
                     f"pay_gateway:{plan_id}:{nonce}:{gw}")
                    for gw in self.active_gateways()]
        rows += [gateways[i:i + 2] for i in range(0, len(gateways), 2)]
        rows.append([("🔙 پلن‌ها", f"kindcat:{plan_kind_of(plan)}"),
                     ("🏠 خانه", "home")])
        kind_note = {
            "unlimited": "\n♾️ حجم نامحدود؛ تمدید با خرید پلن جدید "
                         "و لینک تازه انجام می‌شود و پلن قبلی تا "
                         "انقضایش کار می‌کند.",
            "proxy": "\n✈️ پروکسی تلگرام؛ بعد از پرداخت لینک اتصال "
                     "و مشخصات سرور تحویل داده می‌شود.",
            "dns": "\n🌐 سرویس DNS؛ بعد از پرداخت لینک اشتراک DNS "
                   "و آدرس‌های DNS تحویل داده می‌شود.",
        }.get(plan_kind_of(plan), "")
        self.tg.send_message(
            chat_id,
            f"<b>{esc(plan['name'])}</b>\n{plan_spec_fa(plan)}"
            f"{kind_note}\nقیمت: {fmt_toman(price)}"
            f"{discount_note}\n"
            f"موجودی کیف پول: {fmt_toman(user['wallet'])}", kb(rows))

    # -- custom volume flow (حجم دلخواه) --------------------------------
    def show_custom_kinds(self, chat_id, user):
        kinds = self.custom_available_kinds()
        if not kinds:
            self.tg.send_message(
                chat_id, "🎛 حجم دلخواه فعلاً در دسترس نیست؛ از "
                         "پلن‌های آماده خرید کنید یا کمی بعد سر بزنید.",
                kb([[("🛒 خرید سرویس", "buy", "primary")],
                    [("🏠 خانه", "home")]]))
            return
        rows = []
        for kind in kinds:
            cfg = self.custom_config(kind)
            rows.append([(f"{PLAN_KIND_ICON[kind]} {PLAN_KIND_FA[kind]}"
                          f" — هر گیگ {fmt_toman(cfg['price_per_gb'])}",
                          f"custom_kind:{kind}")])
        rows.append([("🔙 فروشگاه", "buy"), ("🏠 خانه", "home")])
        self.tg.send_message(
            chat_id, "🎛 <b>حجم دلخواه</b>\nنوع سرویس را انتخاب کنید؛ "
                     "حجم و مدت را خودتان تعیین می‌کنید:", kb(rows))

    def _custom_renew_cfg(self, service):
        """(cfg or None): custom renewal usable for this service."""
        kind = service_kind_of(service)
        if kind not in CUSTOM_KINDS:
            return None
        cfg = self.custom_config(kind)
        if not cfg["enabled"] or cfg["price_per_gb"] <= 0:
            return None
        if not self.panel_healthy(service["panel_id"]):
            return None
        return cfg

    def prompt_custom_gb(self, chat_id, user, kind, service=None):
        if service is not None:
            cfg = self._custom_renew_cfg(service)
            back = (("🔙 سرویس", f"svc:{service['id']}"))
        else:
            ok, cfg, _panel = self.custom_available(kind)
            if not ok:
                cfg = None
            back = ("🔙 حجم دلخواه", "custom_plan")
        if not cfg:
            self.tg.send_message(
                chat_id, "⚠️ حجم دلخواه این نوع سرویس فعلاً در دسترس "
                         "نیست و مبلغی از شما گرفته نشد.",
                kb([[("🛒 خرید سرویس", "buy")], [("🏠 خانه", "home")]]))
            return
        pending = self.db.state_data(user).get("discount_code", "")
        self.db.set_state(user["tg_id"], "awaiting_custom_gb",
                          {"kind": kind, "discount_code": pending,
                           "service_id": service["id"] if service else None})
        title = ("🎛 تمدید دلخواه" if service else "🎛 حجم دلخواه")
        self.tg.send_message(
            chat_id,
            f"{title} {PLAN_KIND_ICON[kind]} {PLAN_KIND_FA[kind]}\n"
            f"قیمت هر گیگ: {fmt_toman(cfg['price_per_gb'])}"
            + (f" | هر روز: {fmt_toman(cfg['price_per_day'])}"
               if cfg["price_per_day"] else "")
            + f"\nچند گیگ می‌خواهید؟ (بین {cfg['min_gb']:g} تا "
              f"{cfg['max_gb']:g} گیگ؛ اعشاری هم می‌شود، مثال: "
              "<code>۲٫۵</code>)",
            kb([[back, ("❌ لغو", "home")]]))

    def prompt_custom_days(self, chat_id, user, kind, gb,
                           service_id=None):
        cfg = self.custom_config(kind)
        pending = self.db.state_data(user).get("discount_code", "")
        self.db.set_state(user["tg_id"], "awaiting_custom_days",
                          {"kind": kind, "gb": gb,
                           "discount_code": pending,
                           "service_id": service_id})
        back = (("🔙 سرویس", f"svc:{service_id}") if service_id
                else ("🔙 حجم دلخواه", "custom_plan"))
        if cfg["days_options"]:
            rows = []
            for days in cfg["days_options"]:
                total, _b = self.custom_volume_price(
                    user, kind, gb, days, cfg)
                rows.append([(f"📅 {days} روز — {fmt_toman(total)}",
                              f"custom_days:{kind}:{days}")])
            rows.append([back, ("❌ لغو", "home")])
            self.tg.send_message(
                chat_id, f"🎛 {gb:g} گیگ {PLAN_KIND_FA[kind]} — "
                         "مدت را انتخاب کنید:", kb(rows))
        else:
            self.tg.send_message(
                chat_id, f"🎛 {gb:g} گیگ {PLAN_KIND_FA[kind]}\n"
                         f"مدت چند روز باشد؟ (بین {cfg['min_days']} "
                         f"تا {cfg['max_days']} روز)",
                kb([[back, ("❌ لغو", "home")]]))

    def show_custom_preview(self, chat_id, user, kind, gb, days,
                            service_id=None, reserve=False):
        cfg = self.custom_config(kind)
        error = self.validate_custom_volume(kind, gb, days, cfg)
        service = None
        if service_id:
            service = self.db.one(
                "SELECT * FROM services WHERE id=? AND tg_id=?",
                (service_id, user["tg_id"]))
            if not service or service_kind_of(service) != kind:
                error = error or "سرویس مقصد پیدا نشد."
            panel_id = service["panel_id"] if service else None
            if not error and not self._custom_renew_cfg(service):
                error = "تمدید دلخواه فعلاً در دسترس نیست."
        else:
            ok, cfg, panel_id = self.custom_available(kind)
            if not ok:
                error = error or "حجم دلخواه فعلاً در دسترس نیست."
        if error:
            self.db.set_state(user["tg_id"], "")
            self.tg.send_message(
                chat_id, f"⚠️ {esc(error)} مبلغی از شما گرفته نشد.",
                kb([[("🛒 خرید سرویس", "buy")], [("🏠 خانه", "home")]]))
            return
        total, breakdown = self.custom_volume_price(
            user, kind, gb, days, cfg)
        pending = self.db.state_data(user).get("discount_code", "")
        discount_note = ""
        if pending:
            discounted_price, err = self.apply_discount_code(
                pending, total)
            if not err:
                total = round_up_price(discounted_price,
                                       cfg["rounding"])
                discount_note = (f"\n🎟 کد تخفیف اعمال شد: "
                                 f"{esc(pending)}")
            else:
                pending = ""
        nonce = secrets.token_hex(4)
        self.db.set_state(user["tg_id"], "checkout", {
            "nonce": nonce, "price": total,
            "discount_code": pending or "",
            "custom": {"kind": kind, "gb": gb, "days": int(days),
                       "service_id": service_id,
                       "reserve": bool(reserve),
                       "panel_id": panel_id}})
        rows = [[("👛 کیف پول", f"custom_pay:wallet:{nonce}",
                  "primary"),
                 ("💳 کارت‌به‌کارت", f"custom_pay:card:{nonce}")]]
        if not reserve:
            gateways = [(f"🌐 {self.GATEWAY_LABELS[gw]}",
                         f"custom_pay:gateway:{nonce}:{gw}")
                        for gw in self.active_gateways()]
            rows += [gateways[i:i + 2]
                     for i in range(0, len(gateways), 2)]
        if service and not reserve:
            rows.append([("📅 رزرو تمدید (فعال‌سازی بعد از پایان)",
                          f"custom_reserve:{nonce}")])
        back = (("🔙 سرویس", f"svc:{service_id}") if service
                else ("🔙 حجم دلخواه", "custom_plan"))
        rows.append([back, ("❌ لغو", "home")])
        action_fa = ("رزرو تمدید" if reserve else
                     "تمدید دلخواه" if service else "حجم دلخواه")
        lines = [f"🎛 <b>{action_fa} {PLAN_KIND_ICON[kind]} "
                 f"{PLAN_KIND_FA[kind]}</b>",
                 f"حجم: {gb:g} گیگ × {fmt_toman(breakdown['per_gb'])}"
                 f" = {fmt_toman(breakdown['gb_total'])}"]
        if breakdown["per_day"]:
            lines.append(
                f"مدت: {int(days)} روز × "
                f"{fmt_toman(breakdown['per_day'])} = "
                f"{fmt_toman(breakdown['day_total'])}")
        else:
            lines.append(f"مدت: {int(days)} روز")
        if breakdown["rounding"] > 1:
            lines.append("قیمت نهایی به بالا گرد شده است "
                         f"(مضرب {fmt_toman(breakdown['rounding'])}).")
        lines.append(f"💰 مبلغ قابل پرداخت: <b>{fmt_toman(total)}</b>"
                     f"{discount_note}")
        lines.append(f"موجودی کیف پول: {fmt_toman(user['wallet'])}")
        self.tg.send_message(chat_id, "\n".join(lines), kb(rows))

    def checkout_custom(self, chat_id, user, method, nonce,
                        gateway=""):
        """Wallet/card/gateway payment for a previewed custom order.
        Re-validates everything before any charge: a panel that went
        broken or a type the admin just disabled never takes money."""
        data = self.db.state_data(user)
        spec = data.get("custom") or {}
        if not spec or data.get("nonce") != nonce:
            self.tg.send_message(
                chat_id, "این سفارش منقضی شده؛ دوباره از حجم دلخواه "
                         "شروع کنید.",
                kb([[("🎛 حجم دلخواه", "custom_plan")],
                    [("🏠 خانه", "home")]]))
            return
        kind, gb, days = spec["kind"], float(spec["gb"]), int(spec["days"])
        service = None
        if spec.get("service_id"):
            service = self.db.one(
                "SELECT * FROM services WHERE id=? AND tg_id=?",
                (spec["service_id"], user["tg_id"]))
            panel_id = service["panel_id"] if service else None
            usable = bool(service) and                 service_kind_of(service) == kind and                 self._custom_renew_cfg(service)
        else:
            usable, _cfg, panel_id = self.custom_available(kind)
        error = self.validate_custom_volume(kind, gb, days)
        if not usable or error:
            self.db.set_state(user["tg_id"], "")
            self.tg.send_message(
                chat_id, "⚠️ این سرویس موقتاً در دسترس نیست و مبلغی "
                         "از شما گرفته نشد؛ کمی بعد دوباره تلاش کنید.",
                kb([[("🛒 خرید سرویس", "buy")], [("🏠 خانه", "home")]]))
            return
        amount = int(data.get("price") or 0)
        order_kind = ("reserve" if spec.get("reserve") else
                      "renew" if service else "buy")
        if method == "wallet":
            return self.checkout_wallet(
                chat_id, user, None, nonce, kind=order_kind,
                service=service, gb=gb, days=days, amount=amount,
                reserve_for=service["id"] if service else None,
                panel_id=panel_id, product_kind=kind)
        if method == "gateway":
            if spec.get("reserve") or \
                    gateway not in self.active_gateways():
                self.tg.send_message(
                    chat_id, "⚠️ این درگاه فعال نیست؛ روش دیگری "
                             "انتخاب کنید.")
                return
            if data.get("discount_code") and not self.consume_code(
                    data["discount_code"]):
                self.tg.send_message(
                    chat_id, "کد تخفیف دیگر معتبر نیست؛ دوباره شروع "
                             "کنید.")
                return
            self.db.set_state(user["tg_id"], "")
            order = self.create_order(
                user["tg_id"], order_kind, amount, service=service,
                gb=gb, days=days, panel_id=panel_id,
                paid_via=f"gateway:{gateway}",
                discount_code=data.get("discount_code", ""),
                reserve_for=service["id"] if service else None,
                product_kind=kind)
            return self.start_gateway_payment(
                chat_id, user, order, gateway)
        # card-to-card
        if not self._card_guard(chat_id, user, nonce):
            return
        if data.get("discount_code") and not self.consume_code(
                data["discount_code"]):
            self.tg.send_message(
                chat_id, "کد تخفیف دیگر معتبر نیست؛ دوباره شروع کنید.")
            return
        order = self.create_order(
            user["tg_id"], order_kind, amount, service=service,
            gb=gb, days=days, panel_id=panel_id, paid_via="card",
            discount_code=data.get("discount_code", ""),
            reserve_for=service["id"] if service else None,
            product_kind=kind)
        return self.start_card_payment(chat_id, user, order)

    def start_card_payment(self, chat_id, user, order):
        card, name = self.next_card()
        if not card:
            self.tg.send_message(
                chat_id, "⚠️ شماره کارت هنوز توسط مدیریت تنظیم نشده است؛ "
                         "از پشتیبانی کمک بگیرید.")
            return
        self._send_banner(chat_id, "banner_card_file_id")
        self.db.set_state(user["tg_id"], "awaiting_last4", {"order_id": order["id"]})
        self.tg.send_message(
            chat_id,
            f"💳 مبلغ دقیق <b>{fmt_toman(order['amount'])}</b> را به کارت زیر واریز کنید:\n\n"
            f"<code>{esc(card)}</code>\nبه نام: {esc(name)}\n\n"
            "بعد از واریز، ۴ رقم آخر کارت خودتان را همین‌جا بفرستید؛ "
            "سپس عکس رسید را می‌فرستید.",
            kb([[("❌ لغو پرداخت", "home")]]))

    def checkout_card(self, chat_id, user, plan_id, nonce):
        data = self.db.state_data(user)
        if data.get("nonce") != nonce:
            self.tg.send_message(chat_id, "این سفارش منقضی شده؛ دوباره از خرید شروع کنید.")
            return
        if not self.next_card()[0]:
            self.tg.send_message(
                chat_id, "⚠️ پرداخت کارت‌به‌کارت فعلاً تنظیم نشده است؛ "
                "از کیف پول پرداخت کنید یا با پشتیبانی در تماس باشید.",
                kb([[("💳 کیف پول", "wallet")], [("🏠 خانه", "home")]]))
            return
        plan = self.db.one("SELECT * FROM plans WHERE id=?", (plan_id,))
        if not plan or not plan["active"] or \
                not self.panel_healthy(plan["panel_id"]):
            self.tg.send_message(
                chat_id, "⚠️ این سرویس موقتاً در دسترس نیست و مبلغی "
                         "از شما گرفته نشد؛ کمی بعد دوباره تلاش کنید.")
            return
        price = data.get("price", self.plan_price(user, plan))
        if data.get("discount_code") and \
                not self.consume_code(data["discount_code"]):
            self.tg.send_message(chat_id, "کد تخفیف دیگر معتبر نیست؛ "
                                 "دوباره از خرید شروع کنید.")
            return
        self.db.set_state(user["tg_id"], "")
        order = self.create_order(user["tg_id"], "buy", price, plan=plan,
                                  panel_id=plan["panel_id"], paid_via="card",
                                  discount_code=data.get("discount_code", ""))
        self.start_card_payment(chat_id, user, order)

    def _card_guard(self, chat_id, user, nonce):
        """True if a card checkout may proceed: fresh nonce + card set."""
        if self.db.state_data(user).get("nonce") != nonce:
            self.tg.send_message(chat_id, "این سفارش منقضی شده؛ دوباره تلاش کنید.")
            return False
        if not self.next_card()[0]:
            self.tg.send_message(
                chat_id, "⚠️ پرداخت کارت‌به‌کارت فعلاً تنظیم نشده است؛ "
                "از کیف پول پرداخت کنید یا با پشتیبانی در تماس باشید.")
            return False
        self.db.set_state(user["tg_id"], "")
        return True

    def checkout_wallet(self, chat_id, user, plan_id, nonce, kind="buy",
                        service=None, gb=None, days=None, amount=None,
                        reserve_for=None, panel_id=None,
                        product_kind=None):
        data = self.db.state_data(user)
        if not nonce or data.get("nonce") != nonce:
            self.tg.send_message(chat_id, "این سفارش منقضی شده؛ دوباره تلاش کنید.")
            return False
        self.db.set_state(user["tg_id"], "")  # one-time: double-tap dies here
        plan = self.db.one("SELECT * FROM plans WHERE id=?", (plan_id,)) if plan_id else None
        # Never charge for a plan whose panel is disabled/broken, or
        # a renew/extra on such a panel — checked BEFORE deduction.
        if kind in ("buy", "renew", "extra", "extra_time",
                    "extra_device", "reserve"):
            guard_panel_id = (plan["panel_id"] if plan else
                              service["panel_id"] if service else
                              panel_id or 1)
            if (kind == "buy" and plan_id and
                    (not plan or not plan["active"])) or \
                    not self.panel_healthy(guard_panel_id):
                self.tg.send_message(
                    chat_id, "⚠️ این سرویس موقتاً در دسترس نیست و "
                             "مبلغی از کیف پول شما کم نشد؛ کمی بعد "
                             "دوباره تلاش کنید.")
                return False
        if amount is None:
            amount = data.get("price", self.plan_price(user, plan))
        if not amount or amount <= 0:
            self.tg.send_message(chat_id, "مبلغ سفارش معتبر نیست؛ دوباره تلاش کنید.")
            return False
        # Atomic deduction: never double-charge on double-tap.
        cur = self.db.conn.execute(
            "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
            (amount, user["tg_id"], amount))
        self.db.conn.commit()
        if cur.rowcount != 1:
            self.tg.send_message(
                chat_id, "موجودی کیف پول کافی نیست. از بخش کیف پول شارژ کنید.",
                kb([[("💳 شارژ کیف پول", "wallet")]]))
            return False
        self.db.set_state(user["tg_id"], "")
        order = self.create_order(
            user["tg_id"], kind, amount, plan=plan, service=service, gb=gb,
            days=days, panel_id=(plan["panel_id"] if plan else
                                 service["panel_id"] if service else
                                 panel_id or 1),
            paid_via="wallet", discount_code=data.get("discount_code", ""),
            reserve_for=reserve_for, product_kind=product_kind)
        self.db.run("INSERT INTO wallet_txns(tg_id,amount,reason,order_id,created_at)"
                    " VALUES(?,?,?,?,?)",
                    (user["tg_id"], -amount, "خرید از کیف پول", order["id"], now_ts()))
        if data.get("discount_code"):
            self.consume_code(data["discount_code"])
        if kind == "reserve":
            self.db.run("UPDATE orders SET status='reserved' WHERE id=?", (order["id"],))
            self.log_order_event(order, "paid")
            self.tg.send_message(
                chat_id, "✅ سرویس رزرو ثبت شد و به‌محض پایان سرویس فعلی فعال می‌شود.")
            return True
        ok, msg = self.provision_order(order["id"])
        if not ok:
            self.db.run("UPDATE orders SET refunded=1 WHERE id=?",
                        (order["id"],))
            self.wallet_change(user["tg_id"], amount, "بازگشت وجه سفارش ناموفق",
                               order_id=order["id"])
            reason = str(msg or "").replace("خطا در تحویل: ", "").strip()
            self.tg.send_message(
                chat_id, "⚠️ تحویل سرویس ناموفق بود و مبلغ به کیف پول شما برگشت. "
                         "مدیریت در جریان قرار گرفت."
                         + (f"\nعلت: {esc(reason[:300])}" if reason else ""))
        return ok

    def show_wallet(self, chat_id, user):
        minimum = int(self.db.setting("wallet_min_charge", "10000") or 0)
        maximum = int(self.db.setting("wallet_max_charge", "0") or 0)
        presets = [int(x) for x in self.db.setting(
            "wallet_topup_presets", "50000,100000,200000").split(",")
            if x.strip().isdigit()
            and int(x) >= minimum and (not maximum or int(x) <= maximum)]
        quick = [(f"⚡ {fmt_toman(amount)}", f"topup:{amount}")
                 for amount in presets]
        rows = [quick[i:i + 2] for i in range(0, len(quick), 2)]
        rows.append([("✏️ مبلغ دلخواه", "topup_custom"),
                     ("🔁 انتقال موجودی", "wallet_transfer")])
        rows.append([("🏠 خانه", "home")])
        note = ("\nبرای پرداخت هزینه ساخت و تمدید میزبانی رباتتان."
                if self.builder_mode else
                "\nبا موجودی کیف پول، خرید بدون رسید و در لحظه انجام می‌شود.")
        self.tg.send_message(
            chat_id,
            f"💳 موجودی کیف پول: <b>{fmt_toman(user['wallet'])}</b>{note}",
            kb(rows))

    def start_topup(self, chat_id, user, amount):
        minimum = int(self.db.setting("wallet_min_charge", "10000") or 0)
        maximum = int(self.db.setting("wallet_max_charge", "0") or 0)
        if amount < minimum:
            self.tg.send_message(
                chat_id, f"حداقل مبلغ شارژ {fmt_toman(minimum)} است.")
            return
        if maximum and amount > maximum:
            self.tg.send_message(
                chat_id, f"حداکثر مبلغ شارژ {fmt_toman(maximum)} است.")
            return
        if not self.next_card()[0]:
            self.tg.send_message(
                chat_id, "⚠️ شماره کارت شارژ هنوز تنظیم نشده است؛ "
                "با پشتیبانی در تماس باشید.",
                kb([[("🆘 پشتیبانی", "support")], [("🏠 خانه", "home")]]))
            return
        order = self.create_order(user["tg_id"], "wallet_topup", amount,
                                  paid_via="card")
        self.start_card_payment(chat_id, user, order)

    def show_services(self, chat_id, user, page=0):
        services = self.db.all(
            "SELECT * FROM services WHERE tg_id=? ORDER BY id DESC", (user["tg_id"],))
        if not services:
            self.tg.send_message(chat_id, "هنوز سرویسی ندارید.",
                                 kb([[("🛒 خرید سرویس", "buy", "primary")],
                                 [("🏠 خانه", "home")]]))
            return
        page_items, page, pages = paginate(services, page)
        rows = [[(f"{PLAN_KIND_ICON[service_kind_of(s)]} سرویس "
                  f"#{s['id']} — {PLAN_KIND_FA[service_kind_of(s)]}"
                  + (f" | {s['gb']:g} گیگ" if s['gb'] else "")
                  + (f" | {_row_get(s, 'devices') or 1} دستگاه"
                     if service_kind_of(s) == "unlimited" else ""),
                  f"svc:{s['id']}")] for s in page_items]
        pager = pager_row("services", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🏠 خانه", "home")])
        self.tg.send_message(chat_id, "سرویس‌های شما:", kb(rows))

    def show_service(self, chat_id, user, service_id):
        service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                              (service_id, user["tg_id"]))
        if not service:
            self.tg.send_message(chat_id, "سرویس پیدا نشد.")
            return
        kind = service_kind_of(service)
        info, live = None, False
        try:
            info = self.service_live_info(service)
            live = info is not None
        except Exception:
            info = None
        if info:
            used, limit = info.used_bytes, info.limit_bytes
            expire, status = info.expire_ts, info.status
            sub = info.sub_url or service["sub_url"]
            if expire:
                self.db.run("UPDATE services SET expires_at=? WHERE id=?",
                            (expire, service_id))
        else:
            used, limit = 0, int((service["gb"] or 0) * GB)
            expire = _row_get(service, "expires_at")
            status, sub = service["status"], service["sub_url"]
        days_left = "نامحدود" if not expire else \
            f"{max(0, round((expire - now_ts()) / DAY))} روز"
        status_fa = {"active": "فعال ✅", "disabled": "غیرفعال ⛔",
                     "expired": "منقضی ⏰", "limited": "حجم تمام‌شده ⚠️"}.get(
                         status, status)
        if info and kind != "unlimited":
            self.record_usage_snapshot(service_id, used, limit)
        devices = _row_get(service, "devices") or 1
        details = {}
        try:
            details = json.loads(_row_get(service, "details") or "{}")
        except ValueError:
            details = {}
        if kind == "unlimited":
            body = (f"حجم: نامحدود ♾️\nدستگاه‌ها: {devices}\n"
                    f"زمان باقی‌مانده: {days_left}\n")
            link_label = "لینک اشتراک"
        elif kind in ("proxy", "dns"):
            remaining = max(0, limit - used)
            bar = usage_bar(used, limit)
            body = (f"مصرف: {fmt_gb(used)} از {fmt_gb(limit)}\n"
                    + (f"{bar}\n" if bar else "")
                    + f"باقی‌مانده: {fmt_gb(remaining)}\n"
                    f"زمان باقی‌مانده: {days_left}\n")
            if details.get("server"):
                body += (f"سرور: <code>{esc(details['server'])}</code> | "
                         f"پورت: <code>{esc(details.get('port') or '')}"
                         "</code>\n")
            if details.get("username"):
                body += (f"نام کاربری: "
                         f"<code>{esc(details['username'])}</code>\n")
            if details.get("password"):
                body += (f"رمز عبور: "
                         f"<code>{esc(details['password'])}</code>\n")
            if kind == "dns":
                for line in self._dns_detail_lines(details):
                    body += line + "\n"
            link_label = ("لینک اشتراک DNS" if kind == "dns"
                          else "لینک اتصال پروکسی")
        else:
            bar = usage_bar(used, limit)
            remaining = max(0, limit - used) if limit else 0
            body = (f"دستگاه‌ها: {devices}\n"
                    f"مصرف: {fmt_gb(used)} از "
                    f"{fmt_gb(limit) if limit else 'نامحدود'}\n"
                    + (f"{bar}\n" if bar else "")
                    + (f"باقی‌مانده: {fmt_gb(remaining)}\n"
                       if limit else "")
                    + f"زمان باقی‌مانده: {days_left}\n")
            link_label = "لینک اشتراک"
        text = (f"{PLAN_KIND_ICON[kind]} <b>سرویس #{service['id']} — "
                f"{PLAN_KIND_FA[kind]}</b>\nوضعیت: {status_fa}\n"
                + body
                + ("" if live else
                   "ℹ️ اطلاعات زنده در دسترس نیست؛ آخرین اطلاعات "
                   "ذخیره‌شده نمایش داده شد.\n")
                + f"\n{link_label}:\n<code>{esc(sub)}</code>")
        renew_label = ("🔄 خرید پلن نامحدود جدید" if kind == "unlimited"
                       else "🔄 تمدید پلن")
        rows = [[(renew_label, f"renew:{service_id}", "primary")]]
        if kind in CUSTOM_KINDS and self._custom_renew_cfg(service):
            rows.append([("🎛 تمدید دلخواه",
                          f"custom_renew:{service_id}")])
        if kind in ("metered", "proxy", "dns"):
            rows.append([("➕ حجم اضافه", f"extra:{service_id}"),
                         ("⏳ زمان اضافه", f"extra_time:{service_id}")])
        rows += [[("🖼 کارت سرویس", f"card:{service_id}"),
                  ("📷 QR اشتراک", f"svc_qr:{service_id}")],
                 [("⋯ بیشتر", f"svc_more:{service_id}")],
                 [("🔙 سرویس‌ها", "services"), ("🏠 خانه", "home")]]
        self.tg.send_message(chat_id, text, kb(rows))

    def show_service_more(self, chat_id, user, service_id):
        service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                              (service_id, user["tg_id"]))
        if not service:
            self.tg.send_message(chat_id, "سرویس پیدا نشد.")
            return
        kind = service_kind_of(service)
        rows = []
        if kind != "unlimited":
            rows.append([("📅 رزرو تمدید", f"reserve:{service_id}"),
                         ("⏰ تمدید خودکار", f"svc_autorenew:{service_id}")])
        else:
            rows.append([("⏰ تمدید خودکار (پلن جدید)",
                          f"svc_autorenew:{service_id}")])
        if kind != "unlimited":
            rows.append([("📈 نمودار مصرف", f"svc_chart:{service_id}")])
        if kind == "metered":
            rows.append([("📁 فایل وایرگارد", f"svc_wg:{service_id}"),
                         ("📱 دستگاه اضافه",
                          f"extra_device:{service_id}")])
        if kind in ("metered", "unlimited", "dns"):
            action_rows = []
            if kind in ("metered", "dns") and \
                    self.db.setting("customer_reset_enabled", "1") == "1":
                action_rows.append(
                    ("♻️ ریست مصرف", f"svc_reset:{service_id}"))
            if self.db.setting("customer_pause_enabled", "1") == "1":
                if (service["status"] or "active") == "disabled":
                    action_rows.append(
                        ("▶️ ادامه سرویس", f"svc_resume:{service_id}"))
                else:
                    action_rows.append(
                        ("⏸ توقف سرویس", f"svc_pause:{service_id}"))
            if action_rows:
                rows.append(action_rows)
        rows.append([("🔁 انتقال سرویس", f"svc_transfer:{service_id}")])
        if kind != "proxy":
            rows.append([("🔀 تغییر لینک", f"svc_revoke:{service_id}"),
                         ("🔗 افزودن با لینک", "import_service")])
        rows.append([("🔙 سرویس", f"svc:{service_id}"),
                     ("🏠 خانه", "home")])
        self.tg.send_message(
            chat_id,
            f"{PLAN_KIND_ICON[kind]} سرویس #{service_id} — "
            f"{PLAN_KIND_FA[kind]} — گزینه‌های بیشتر:", kb(rows))

    def send_service_card(self, chat_id, user, service_id):
        service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                              (service_id, user["tg_id"]))
        if not service:
            return
        used_gb, total_gb, days_left = 0, float(service["gb"] or 0), 0
        try:
            info = self.driver_for(service["panel_id"]).get_service(
                service["panel_username"], service["external_id"])
            if info:
                used_gb = info.used_bytes / GB
                total_gb = info.limit_bytes / GB if info.limit_bytes else total_gb
                days_left = max(0, round(((info.expire_ts or now_ts()) - now_ts()) / DAY))
        except Exception:
            pass
        png = service_card_png(used_gb, total_gb, days_left,
                               brand=self.brand() if self.brand().isascii() else "SHOP")
        try:
            self.tg.send_photo_bytes(
                chat_id, "service-card.png", png,
                caption=f"📦 سرویس #{service_id}\nلینک اشتراک:\n"
                        f"<code>{esc(service['sub_url'])}</code>")
        except Exception:
            self.tg.send_message(chat_id, f"لینک اشتراک:\n<code>{esc(service['sub_url'])}</code>")
        if self.db.setting("qr_on_card", "1") == "1":
            self.send_qr(chat_id, service["sub_url"])

    def claim_test(self, chat_id, user, captcha_passed=False):
        if self.db.setting("captcha_enabled") == "1" and not captcha_passed:
            a, b = secrets.randbelow(8) + 2, secrets.randbelow(8) + 2
            self.db.set_state(user["tg_id"], "awaiting_captcha",
                              {"answer": a + b, "next": "test"})
            self.tg.send_message(chat_id, f"برای جلوگیری از اسپم: {a} + {b} = ؟")
            return
        if self.db.setting("test_enabled") != "1":
            self.tg.send_message(chat_id, "اکانت تست فعلاً غیرفعال است.")
            return
        if self.rate_limited(user["tg_id"], "test", limit=3):
            self.tg.send_message(chat_id, "درخواست‌های تست شما زیاد شده؛ بعداً تلاش کنید.")
            return
        panels = self.db.all(
            "SELECT * FROM panels WHERE active=1 AND type!='manual' "
            "AND base_url!=''")
        rows = []
        for panel in panels:
            opts = json.loads(panel["options"] or "{}")
            if opts.get("test_enabled") is False:
                continue
            claimed = self.db.one(
                "SELECT 1 FROM test_claims WHERE tg_id=? AND panel_id=?",
                (user["tg_id"], panel["id"]))
            if not claimed:
                rows.append([(f"🧪 تست {panel['name']}", f"test_panel:{panel['id']}")])
        if not rows:
            claimed_any = self.db.one(
                "SELECT 1 FROM test_claims WHERE tg_id=?", (user["tg_id"],))
            self.tg.send_message(
                chat_id,
                "اکانت تست خود را قبلاً دریافت کرده‌اید." if claimed_any
                else "اکانت تست فعلاً در دسترس نیست؛ کمی بعد سر بزنید.",
                kb([[("🛒 خرید سرویس", "buy", "primary")],
                    [("🏠 خانه", "home")]]))
            return
        gb, days = self.db.setting("test_gb"), self.db.setting("test_days")
        self.tg.send_message(
            chat_id, f"اکانت تست {gb} گیگ / {days} روز (یک‌بار برای هر پنل):", kb(rows))

    def do_claim_test(self, chat_id, user, panel_id):
        panel = self.panel_row(panel_id)
        if self.db.setting("test_enabled") != "1" or not panel or \
                not panel["active"] or not panel["base_url"]:
            self.tg.send_message(chat_id, "اکانت تست فعلاً در دسترس نیست.",
                                 kb([[("🏠 خانه", "home")]]))
            return
        cur = self.db.conn.execute(
            "INSERT OR IGNORE INTO test_claims(tg_id,panel_id) VALUES(?,?)",
            (user["tg_id"], panel_id))
        self.db.conn.commit()
        if cur.rowcount != 1:
            self.tg.send_message(chat_id, "اکانت تست این پنل را قبلاً گرفته‌اید.")
            return
        opts = json.loads(panel["options"] or "{}")
        order = self.create_order(
            user["tg_id"], "test", 0,
            gb=float(opts.get("test_gb", self.db.setting("test_gb", "1"))),
            days=int(opts.get("test_days", self.db.setting("test_days", "1"))),
            panel_id=panel_id, paid_via="free")
        ok, _ = self.provision_order(order["id"])
        if not ok:
            self.db.run("DELETE FROM test_claims WHERE tg_id=? AND panel_id=?",
                        (user["tg_id"], panel_id))
            self.tg.send_message(
                chat_id, "⚠️ ساخت اکانت تست ناموفق بود؛ کمی بعد دوباره "
                "تلاش کنید.", kb([[("🧪 تلاش دوباره", "test")],
                                   [("🏠 خانه", "home")]]))

    def show_support_categories(self, chat_id, user):
        if self.builder_mode:
            cats = ["ساخت ربات", "پرداخت و کیف پول", "مشکل ربات من",
                    "سایر"]
            btns = [(f"🎫 {c}", f"ticket_cat:{i}")
                    for i, c in enumerate(cats)]
            rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
            rows.append([("🏠 خانه", "home")])
            self.tg.send_message(chat_id, "موضوع پشتیبانی را انتخاب کنید:",
                                 kb(rows))
            return
        cats = [c.strip() for c in
                self.db.setting("support_categories").split(",") if c.strip()]
        btns = [(f"🎫 {c}", f"ticket_cat:{i}") for i, c in enumerate(cats)]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        rows.append([("🏠 خانه", "home")])
        support = self.db.setting("support_username")
        self.tg.send_message(
            chat_id, "موضوع پشتیبانی را انتخاب کنید:"
            + (f"\nپشتیبانی مستقیم: @{esc(support)}" if support else ""), kb(rows))

    # -- stateful message input ----------------------------------------------
    def handle_state(self, chat_id, user, msg, text):
        state, data = user["state"], self.db.state_data(user)
        tg_id = user["tg_id"]
        if state == "awaiting_last4":
            digits = digits_only(text)
            if len(digits) != 4:
                self.tg.send_message(
                    chat_id, "لطفاً دقیقاً ۴ رقم آخر کارت را بفرستید.",
                    kb([[("❌ لغو", "home")]]))
                return
            self.db.run("UPDATE orders SET card_last4=? WHERE id=?",
                        (digits, data["order_id"]))
            self.db.set_state(tg_id, "awaiting_receipt", data)
            self.tg.send_message(chat_id, "حالا عکس رسید واریز را بفرستید. 🧾",
                                 kb([[("❌ لغو", "home")]]))
            return
        if state == "awaiting_receipt":
            photos = msg.get("photo") or []
            doc = msg.get("document") or {}
            if not photos and str(doc.get("mime_type", "")).startswith(
                    "image/"):
                photos = [doc]  # receipt sent as file still counts
            if not photos:
                self.tg.send_message(chat_id, "لطفاً عکس رسید را ارسال کنید.",
                                     kb([[("❌ لغو", "home")]]))
                return
            if self.rate_limited(tg_id, "receipt", limit=10):
                self.tg.send_message(chat_id, "تعداد رسیدها زیاد شده؛ کمی صبر کنید.")
                return
            file_id = photos[-1]["file_id"]
            unique_id = photos[-1].get("file_unique_id", "")
            duplicate_of = None
            if unique_id and self.db.setting(
                    "receipt_duplicate_check", "1") == "1":
                duplicate_of = self.db.one(
                    "SELECT id FROM orders WHERE receipt_unique_id=? "
                    "AND id!=? AND status IN ('pending_review','completed')",
                    (unique_id, data["order_id"]))
            if duplicate_of and self.db.setting(
                    "receipt_duplicate_block") == "1":
                # keep state: user can send the correct receipt next
                self.tg.send_message(
                    chat_id, "⚠️ این رسید قبلاً استفاده شده است؛ رسید "
                             "جدید واریز را بفرستید.",
                    kb([[("❌ لغو", "home")]]))
                self.alert_admins(
                    f"🚨 رسید تکراری مسدود شد: کاربر {tg_id}، "
                    f"سفارش قبلی #{duplicate_of['id']}")
                self.db.audit(tg_id, "receipt_duplicate_blocked",
                              f"order={data['order_id']}")
                return
            cur = self.db.conn.execute(
                "UPDATE orders SET status='pending_review', receipt_file_id=?, "
                "receipt_unique_id=?, updated_at=? "
                "WHERE id=? AND status='awaiting_receipt'",
                (file_id, unique_id, now_ts(), data["order_id"]))
            self.db.conn.commit()
            self.db.set_state(tg_id, "")
            if cur.rowcount != 1:
                self.tg.send_message(chat_id, "این سفارش قبلاً ثبت شده است.")
                return
            order = self.db.one("SELECT * FROM orders WHERE id=?", (data["order_id"],))
            done_text = ("✅ رسید ثبت شد؛ پس از تأیید مدیریت، رباتتان "
                         "ساخته و تحویل داده می‌شود."
                         if order["kind"].startswith("builder_") else
                         "✅ رسید شما ثبت شد و پس از بررسی مدیریت، "
                         "سرویس فعال می‌شود.")
            self.tg.send_message(chat_id, done_text)
            dup_note = (f"\n🚨 هشدار: همین رسید قبلاً برای سفارش "
                        f"#{duplicate_of['id']} ارسال شده!" if duplicate_of
                        else "")
            caption = (f"🧾 رسید جدید — سفارش #{order['id']}{dup_note}\n"
                       f"کاربر: {tg_id} (@{esc(user['username'])})\n"
                       f"نوع: {self.KIND_FA.get(order['kind'], order['kind'])}"
                       f" | مبلغ: {fmt_toman(order['amount'])}\n"
                       f"۴ رقم آخر کارت: {esc(order['card_last4'])}")
            buttons = kb([[("✅ تأیید", f"adm_approve:{order['id']}"),
                           ("❌ رد رسید", f"adm_reject:{order['id']}")]])
            for admin_id in self.admin_ids():
                try:
                    self.tg.send_photo(admin_id, file_id, caption, buttons)
                except Exception:
                    self.notify(admin_id, caption, buttons)
            self.log_receipt(order, user, duplicate_of)
            return
        if state == "awaiting_topup_amount":
            amount = int(digits_only(text) or 0)
            self.db.set_state(tg_id, "")
            return self.start_topup(chat_id, user, amount)
        if state == "awaiting_code":
            self.db.set_state(tg_id, "")
            code = text.strip().upper()
            ok, message = self.redeem_gift_code(tg_id, code)
            if ok:
                self.tg.send_message(chat_id, message)
                return
            # Maybe a discount code: remember it for the next checkout.
            row = self.db.one("SELECT * FROM codes WHERE code=? AND kind='discount' "
                              "AND active=1", (code,))
            if row:
                self.db.set_state(tg_id, "discount_ready", {"discount_code": code})
                self.tg.send_message(
                    chat_id, f"🎟 کد تخفیف {row['percent']}٪ برای خرید بعدی شما ثبت شد.",
                    kb([[("🛒 خرید سرویس", "buy", "primary")],
                                 [("🏠 خانه", "home")]]))
            else:
                self.tg.send_message(
                    chat_id, message,
                    kb([[("🎁 تلاش دوباره", "code")],
                        [("🏠 خانه", "home")]]))
            return
        if state == "awaiting_support":
            if not text:
                self.tg.send_message(
                    chat_id, "متن پیام پشتیبانی را بنویسید:",
                    kb([[("❌ لغو", "home")]]))
                return
            if self.rate_limited(tg_id, "support", limit=20):
                self.tg.send_message(chat_id, "پیام‌های پشتیبانی زیاد شده؛ کمی صبر کنید.")
                return
            self.db.set_state(tg_id, "")
            cur = self.db.run(
                "INSERT INTO tickets(tg_id,category,body,created_at) "
                "VALUES(?,?,?,?)",
                (tg_id, data.get("category", ""), text[:3500], now_ts()))
            ticket_id = cur.lastrowid
            self.tg.send_message(chat_id, f"✅ تیکت #{ticket_id} ثبت شد؛ پاسخ همین‌جا می‌آید.")
            self.alert_admins(
                f"🎫 تیکت #{ticket_id} ({esc(data.get('category',''))})\n"
                f"کاربر: {tg_id} (@{esc(user['username'])})\n\n"
                f"{esc(text[:3000])}",
                kb([[("✉️ پاسخ", f"adm_ticket_reply:{ticket_id}")]]))
            self.log_ticket_event(ticket_id, user,
                                  data.get("category", ""), "opened",
                                  text)
            return
        if state == "awaiting_custom_gb":
            kind = data.get("kind") or "metered"
            service_id = data.get("service_id")
            gb = parse_gb_input(text)
            cfg = self.custom_config(kind)
            if gb is None or not cfg or \
                    not cfg["min_gb"] <= gb <= cfg["max_gb"]:
                self.tg.send_message(
                    chat_id,
                    f"⚠️ حجم معتبر نیست؛ عددی بین {cfg['min_gb']:g} تا "
                    f"{cfg['max_gb']:g} گیگ بفرستید (مثال: <code>۲٫۵</code>).",
                    kb([[("❌ لغو", "home")]]))
                return
            return self.prompt_custom_days(
                chat_id, user, kind, gb, service_id)
        if state == "awaiting_custom_days":
            kind = data.get("kind") or "metered"
            gb, service_id = data.get("gb"), data.get("service_id")
            cfg = self.custom_config(kind)
            digits = normalize_digits(text).strip()
            days = int(digits) if digits.isdigit() else None
            error = self.validate_custom_volume(kind, gb, days, cfg) \
                if days is not None else "مدت را عددی بفرستید."
            if error:
                hint = ("مدت‌های مجاز: " + "، ".join(
                    str(d) for d in cfg["days_options"]) + " روز."
                    if cfg["days_options"] else
                    f"بین {cfg['min_days']} تا {cfg['max_days']} روز.")
                self.tg.send_message(
                    chat_id, f"⚠️ {esc(error)}\n{hint}",
                    kb([[("❌ لغو", "home")]]))
                return
            return self.show_custom_preview(
                chat_id, user, kind, float(gb), days, service_id)
        if state == "awaiting_custom_plan":
            # Legacy in-flight flow (pre-3.5): "20 30" -> metered
            # custom preview with the new pricing/guards.
            parts = normalize_digits(text).replace("٫", ".").split()
            try:
                gb, days = float(parts[0]), int(float(parts[1]))
            except (ValueError, IndexError):
                self.tg.send_message(
                    chat_id, "قالب درست: <code>20 30</code>",
                    kb([[("🎛 حجم دلخواه", "custom_plan")],
                        [("❌ لغو", "home")]]))
                return
            return self.show_custom_preview(
                chat_id, user, "metered", gb, days)
        if state == "awaiting_wallet_transfer":
            parts = normalize_digits(text).split()
            if len(parts) != 2 or not parts[0].isdigit():
                self.tg.send_message(chat_id, "قالب: <code>آیدی مبلغ</code>",
                                     kb([[("❌ لغو", "home")]]))
                return
            target, amount = int(parts[0]), int(digits_only(parts[1]) or 0)
            recipient = self.db.one("SELECT * FROM users WHERE tg_id=?",
                                    (target,))
            if not recipient:
                self.db.set_state(tg_id, "")
                self.tg.send_message(
                    chat_id, "⚠️ چنین کاربری در ربات ثبت نشده است؛ "
                    "آیدی را بررسی کنید تا پول گم نشود.",
                    kb([[("💳 کیف پول", "wallet")], [("🏠 خانه", "home")]]))
                return
            if amount <= 0 or amount > user["wallet"]:
                self.tg.send_message(
                    chat_id, f"مبلغ معتبر نیست؛ موجودی شما "
                    f"{fmt_toman(user['wallet'])} است.",
                    kb([[("❌ لغو", "home")]]))
                return
            nonce = secrets.token_hex(4)
            self.db.set_state(tg_id, "wallet_transfer_confirm",
                              {"target": target, "amount": amount,
                               "nonce": nonce})
            name = ("@" + recipient["username"]) if recipient["username"] \
                else (recipient["first_name"] or str(target))
            self.tg.send_message(
                chat_id,
                f"🔁 انتقال <b>{fmt_toman(amount)}</b> به {esc(name)} "
                f"(<code>{target}</code>) قطعی است؟",
                kb([[("✅ بله، منتقل کن",
                      f"wallet_transfer_confirm:{nonce}", "success")],
                    [("لغو", "wallet")]]))
            return
        if state == "awaiting_svc_transfer":
            self.db.set_state(tg_id, "")
            if not normalize_digits(text.strip()).isdigit():
                self.tg.send_message(chat_id, "آیدی عددی معتبر نیست.")
                return
            target = int(normalize_digits(text.strip()))
            self.db.ensure_user(target)
            cur = self.db.conn.execute(
                "UPDATE services SET tg_id=? WHERE id=? AND tg_id=?",
                (target, data.get("service_id"), tg_id))
            self.db.conn.commit()
            self.db.audit(tg_id, "service_transfer",
                          f"service={data.get('service_id')} to={target}")
            self.tg.send_message(chat_id, "✅ سرویس منتقل شد." if cur.rowcount
                                 else "سرویس پیدا نشد.")
            if cur.rowcount:
                self.notify(target, "📦 یک سرویس به حساب شما منتقل شد؛ "
                                    "در «سرویس‌های من» ببینید.")
            return
        if state == "awaiting_import":
            self.db.set_state(tg_id, "")
            link = text.strip()
            # Ownership proof = the full subscription link exactly as
            # issued; a bare panel username must never hijack a service.
            service = self.db.one(
                "SELECT * FROM services WHERE sub_url=? AND sub_url!=''",
                (link,)) if link.startswith("http") else None
            if not service:
                self.tg.send_message(
                    chat_id, "⚠️ این لینک اشتراک در سیستم پیدا نشد. لینک "
                    "کامل اشتراک را بفرستید یا از پشتیبانی کمک بگیرید.",
                    kb([[("🆘 پشتیبانی", "support")],
                        [("🏠 خانه", "home")]]))
                return
            if service["tg_id"] == tg_id:
                self.tg.send_message(chat_id, "این سرویس از قبل در حساب شماست.")
                return
            self.db.run("UPDATE services SET tg_id=? WHERE id=?",
                        (tg_id, service["id"]))
            self.db.audit(tg_id, "service_imported",
                          f"service={service['id']}")
            self.tg.send_message(
                chat_id, "✅ سرویس به حسابتان منتقل شد.",
                kb([[("📦 سرویس‌های من", "services")],
                    [("🏠 خانه", "home")]]))
            return
        if state == "awaiting_captcha":
            expected = data.get("answer")
            self.db.set_state(tg_id, "")
            if text.strip() != str(expected):
                self.tg.send_message(chat_id, "پاسخ درست نبود؛ دوباره تلاش کنید.")
                return
            if data.get("next") == "test":
                return self.claim_test(chat_id, user, captcha_passed=True)
            return self.show_support_categories(chat_id, user)
        if state.startswith("adm_"):
            return self.handle_admin_state(chat_id, user, text, state, data, msg)
        self.db.set_state(tg_id, "")
        self.show_main(chat_id, user)

    # -- admin panel v2.1.0: dashboard, sections, checklist ---------------
    def num(self, value):
        """Dashboard number, Persian digits when the admin enabled them."""
        text = f"{int(value or 0):,}"
        if self.db.setting("admin_persian_digits", "1") == "1":
            return fa_num(text)
        return text

    def money(self, amount):
        text = fmt_toman(amount)
        if self.db.setting("admin_persian_digits", "1") == "1":
            return fa_num(text)
        return text

    def dashboard_stats(self):
        one = lambda sql, args=(): self.db.one(sql, args)["c"]
        day = tehran_day_start()
        month = day - 29 * DAY
        rev = ("SELECT COALESCE(SUM(amount),0) c FROM orders WHERE "
               "status='completed' AND kind!='wallet_topup' AND created_at>=?")
        out = {
            "users": one("SELECT COUNT(*) c FROM users"),
            "users_today": one("SELECT COUNT(*) c FROM users WHERE created_at>=?", (day,)),
            "orders": one("SELECT COUNT(*) c FROM orders"),
            "orders_today": one("SELECT COUNT(*) c FROM orders WHERE created_at>=?", (day,)),
            "services": one("SELECT COUNT(*) c FROM services"),
            "services_active": one(
                "SELECT COUNT(*) c FROM services WHERE "
                "COALESCE(status,'active')='active'"),
            "services_metered": one(
                "SELECT COUNT(*) c FROM services WHERE "
                "COALESCE(kind,'metered')='metered'"),
            "services_unlimited": one(
                "SELECT COUNT(*) c FROM services WHERE kind='unlimited'"),
            "services_proxy": one(
                "SELECT COUNT(*) c FROM services WHERE kind='proxy'"),
            "services_dns": one(
                "SELECT COUNT(*) c FROM services WHERE kind='dns'"),
            "pending": one("SELECT COUNT(*) c FROM orders WHERE "
                           "status IN ('pending_review','provision_failed')"),
            "tickets_open": one("SELECT COUNT(*) c FROM tickets WHERE status='open'"),
            "revenue": one(rev.replace(" AND created_at>=?", "")),
            "revenue_today": one(rev, (day,)),
            "revenue_month": one(rev, (month,)),
            "agents": one("SELECT COUNT(*) c FROM users WHERE is_agent=1"),
            "panels_down": sum(
                1 for p in self.db.all(
                    "SELECT * FROM panels WHERE active=1 "
                    "AND last_health_ok=0")
                if self.panel_is_configured(p)),
            "maintenance": self.db.setting("maintenance_mode") == "1",
        }
        if self.builder_mode:
            out.update(self.builder_platform_stats())
            out["tenants_today"] = one(
                "SELECT COUNT(*) c FROM tenants WHERE status!='deleted' "
                "AND created_at>=?", (day,))
            brev = ("SELECT COALESCE(SUM(amount),0) c FROM orders WHERE "
                    "status='completed' AND kind IN "
                    "('builder_create','builder_renew')")
            out["builder_revenue"] = one(brev)
            out["builder_revenue_today"] = one(
                brev + " AND created_at>=?", (day,))
        return out

    def setup_items(self):
        """(done, label, callback) checklist; platform or shop flavour."""
        one = lambda sql, args=(): self.db.one(sql, args)["c"]
        support = bool(self.db.setting("support_username")
                       or self.db.setting("support_id"))
        channel = bool(self.db.setting("required_channel_id"))
        backup = int(self.db.setting("backup_interval_hours", "24") or 0) > 0
        if self.builder_mode:
            price = self.builder_int("builder_creation_price")
            monthly = self.builder_int("builder_monthly_price")
            card = one("SELECT COUNT(*) c FROM cards WHERE active=1") or \
                bool(self.db.setting("card_number"))
            return [
                (self.db.setting("builder_creation_enabled", "1") == "1",
                 "ساخت ربات برای کاربران روشن است", "adm_settings_group:builder"),
                (True, f"سقف هر کاربر: {self.num(self.builder_int('builder_max_bots_per_user', 1))} ربات",
                 "adm_settings_group:builder"),
                (price == 0 and monthly == 0 or bool(card),
                 ("قیمت ساخت/میزبانی: رایگان" if price == 0 and monthly == 0
                  else f"قیمت ساخت {self.money(price)} | ماهانه {self.money(monthly)}"
                       + ("" if card else " — کارت پرداخت لازم است")),
                 "adm_cards" if (price or monthly) and not card
                 else "adm_settings_group:builder"),
                (support, "پشتیبانی پلتفرم تنظیم شده", "adm_settings_group:identity"),
                (channel, "عضویت اجباری کانال (اختیاری)", "adm_settings_group:channels"),
                (backup, "بکاپ خودکار روشن است", "adm_settings_group:system"),
                (one("SELECT COUNT(*) c FROM tenants WHERE status='active'") > 0,
                 "اولین ربات ساخته شده", "adm_tenants"),
            ]
        panel_ok = one(
            "SELECT COUNT(*) c FROM panels WHERE active=1 AND "
            "(type='manual' OR (base_url!='' AND (username!='' OR "
            "password!='' OR token!='' OR api_key!='' OR "
            "last_health_ok=1)))") > 0
        stock_ok = one("SELECT COUNT(*) c FROM stock WHERE status='available'") > 0
        card = one("SELECT COUNT(*) c FROM cards WHERE active=1") or \
            bool(self.db.setting("card_number"))
        return [
            (panel_ok or stock_ok, "پنل فروش وصل است (یا انبار پر است)",
             "adm_panels"),
            (one("SELECT COUNT(*) c FROM plans WHERE active=1") > 0,
             "پلن فعال برای فروش دارید", "adm_plans"),
            (bool(card), "شماره کارت برای کارت‌به‌کارت ثبت شده", "adm_cards"),
            (self.db.setting("test_enabled", "1") == "1",
             "اکانت تست روشن است", "adm_settings_group:test"),
            (support, "آیدی پشتیبانی فروشگاه تنظیم شده",
             "adm_settings_group:identity"),
            (channel, "عضویت اجباری کانال (اختیاری)",
             "adm_settings_group:channels"),
            (backup, "بکاپ خودکار روشن است", "adm_settings_group:system"),
        ]

    def setup_progress(self):
        items = [i for i in self.setup_items()
                 if "(اختیاری)" not in i[1]]
        done = sum(1 for ok, _, _ in items if ok)
        return done, len(items)

    def admin_setup(self, chat_id):
        items = self.setup_items()
        done, total = self.setup_progress()
        rows = [[(("✅ " if ok else "⬜ ") + label, cb)] for ok, label, cb in items]
        rows.append([("🔙 داشبورد", "admin"), ("🏠 خانه", "home")])
        title = ("🚀 راه‌اندازی پلتفرم ربات‌ساز" if self.builder_mode
                 else "🚀 راه‌اندازی فروشگاه")
        self.tg.send_message(
            chat_id,
            f"🛠 مدیریت ← {title}\n"
            f"پیشرفت: {self.num(done)} از {self.num(total)} انجام شده"
            + (" 🎉 همه‌چیز آماده فروش است!" if done == total else
               "\nروی هر مورد بزنید تا مستقیم به بخشش بروید."),
            kb(rows))

    def admin_section(self, chat_id, user, name):
        """Categorized section screens; short labels, 2 per row,
        at most 8 actions + back/home. Old section names (stats,
        panels, plans, codes, appearance) still resolve."""
        b = self.builder_mode
        sections = {
            "sales": ("🛒 فروش", [
                [("📦 پلن‌ها", "adm_plans"), ("🖥 پنل‌ها", "adm_panels")],
                [("➕ افزودن پنل", "adm_panel_add_choose")],
                [("🎁 کد و نماینده", "adm_sec_codes"),
                 ("📦 انبار", "adm_stock")],
                [("📊 آمار", "adm_stats"), ("📤 خروجی CSV", "adm_export")],
                [("⚙️ فروش و قیمت", "adm_settings_group:sales")]]),
            "stats": ("📊 آمار", [
                [("📈 آمار تفصیلی", "adm_stats")],
                [("🧾 سفارش‌ها", "adm_orders"),
                 ("🧾 رسیدها", "adm_receipts")],
                [("📤 خروجی CSV", "adm_export"),
                 ("📜 لاگ حسابرسی", "adm_audit")]]),
            "orders": ("🧾 سفارش‌ها", [
                [("🧾 رسیدها", "adm_receipts"),
                 ("📋 همه سفارش‌ها", "adm_orders")],
                [("💳 کارت‌ها", "adm_cards"),
                 ("⚙️ پرداخت و درگاه", "adm_settings_group:payment")]]),
            "users": ("👥 کاربران", [
                [("👥 کاربران", "adm_users"), ("🔎 جستجو", "adm_user_search")],
                [("➕ کاربر جدید", "adm_add_user"),
                 ("🤝 نماینده‌ها", "adm_agents")],
                [("👑 ادمین‌ها", "adm_admins"),
                 ("📤 خروجی CSV", "adm_export")]]),
            "panels": ("🖥 پنل‌ها", [
                [("🖥 پنل‌ها", "adm_panels"),
                 ("➕ افزودن پنل", "adm_panel_add_choose")],
                [("📦 انبار", "adm_stock"), ("🩺 سلامت سیستم", "adm_health")]]),
            "plans": ("📦 پلن‌ها", [
                [("📦 پلن‌ها", "adm_plans"), ("➕ پلن جدید", "adm_plan_add")],
                [("📦 انبار", "adm_stock"),
                 ("⚙️ فروش و قیمت", "adm_settings_group:sales")]]),
            "codes": ("🎁 کد و نماینده", [
                [("🎟 کدها", "adm_codes"), ("➕ کد جدید", "adm_code_add")],
                [("🤝 نماینده‌ها", "adm_agents"),
                 ("⚙️ تخفیف و کش‌بک", "adm_settings_group:sales")]]),
            "tickets": ("🎫 تیکت‌ها", [
                [("🎫 تیکت‌های باز", "adm_tickets"),
                 ("🗂 همه تیکت‌ها", "adm_tickets:all")],
                [("📝 دسته‌ها", "adm_settings_group:texts")]]),
            "broadcast": ("📣 پیام‌ها", [
                [("📣 پیام همگانی", "adm_broadcast")],
                [("🕒 پیام زمان‌دار", "adm_broadcast_schedule"),
                 ("🗂 زمان‌دارها", "adm_broadcast_list")]] +
                ([[("🤖 پیام به مالکان", "adm_builder_broadcast")]]
                 if b else [])),
            "appearance": ("🎨 ظاهر و منو", [
                [("🎨 چیدمان منو", "adm_menu_editor")],
                [("🖼 بنر و رسانه", "adm_settings_group:media")],
                [("🏷 هویت", "adm_settings_group:identity"),
                 ("📝 متن‌ها", "adm_settings_group:texts")]]),
            "system": ("🔧 سیستم", [
                [("➕ افزودن پنل", "adm_panel_add_choose")],
                [("🗄 گرفتن بکاپ", "adm_backup"), ("♻️ وارد کردن بکاپ", "adm_restore")],
                [("🩺 سلامت سیستم", "adm_health"),
                 ("🆕 نسخه جدید", "adm_update_check")],
                [("👑 ادمین‌ها", "adm_admins"),
                 ("🔑 تعویض توکن", "adm_token_rotate")],
                [("⚙️ تنظیمات سیستم", "adm_settings_group:system")]]),
        }
        if name == "setup":
            return self.admin_setup(chat_id)
        if name == "settings":
            return self.admin_settings(chat_id)
        if name == "tenants":
            if not b:
                self.tg.send_message(chat_id, "حالت ربات‌ساز فعال نیست.")
                return
            return self.admin_tenants(chat_id, query="")
        entry = sections.get(name)
        if not entry:
            return self.show_admin(chat_id, user)
        title, rows = entry
        rows = [list(r) for r in rows]
        rows.append([("🔙 داشبورد", "admin"), ("🏠 خانه", "home")])
        self.tg.send_message(chat_id, f"🛠 مدیریت ← {title}", kb(rows))

    def admin_stats_detail(self, chat_id):
        d = self.dashboard_stats()
        day = tehran_day_start()
        sales = []
        for i in range(6, -1, -1):
            start = day - i * DAY
            row = self.db.one(
                "SELECT COALESCE(SUM(amount),0) s, COUNT(*) c FROM orders "
                "WHERE status='completed' AND kind!='wallet_topup' "
                "AND created_at>=? AND created_at<?", (start, start + DAY))
            sales.append((jalali_date(start)[5:], row["s"], row["c"]))
        peak = max((s for _, s, _ in sales), default=0) or 1
        blocks = "▁▂▃▄▅▆▇█"
        chart = "\n".join(
            f"{fa_num(date)} {blocks[min(7, int(amount / peak * 8))] * 3} "
            f"{self.money(amount)} ({self.num(count)} سفارش)"
            for date, amount, count in sales)
        top = self.db.all(
            "SELECT p.name, COUNT(*) c, COALESCE(SUM(o.amount),0) s "
            "FROM orders o JOIN plans p ON p.id=o.plan_id "
            "WHERE o.status='completed' GROUP BY p.id ORDER BY c DESC LIMIT 5")
        top_text = "\n".join(
            f"• {esc(t['name'])}: {self.num(t['c'])} فروش — {self.money(t['s'])}"
            for t in top) or "هنوز فروشی ثبت نشده."
        text = (
            "🛠 مدیریت ← 📊 <b>آمار و گزارش</b>\n"
            f"📅 امروز {fa_num(jalali_date())}\n"
            "━━━━━━━━━━━━━━\n"
            f"👥 کاربران: {self.num(d['users'])} "
            f"(امروز +{self.num(d['users_today'])})\n"
            f"📦 سرویس فعال: {self.num(d['services_active'])} از "
            f"{self.num(d['services'])}\n"
            f"📦 حجمی: {self.num(d.get('services_metered', 0))}\n"
            f"♾️ نامحدود: {self.num(d.get('services_unlimited', 0))}\n"
            f"✈️ پروکسی: {self.num(d.get('services_proxy', 0))}\n"
            f"🌐 DNS: {self.num(d.get('services_dns', 0))}\n"
            f"🧾 سفارش امروز: {self.num(d['orders_today'])}\n"
            f"🧾 سفارش کل: {self.num(d['orders'])}\n"
            f"💰 درآمد امروز: {self.money(d['revenue_today'])}\n"
            f"💰 درآمد ۳۰ روز اخیر: {self.money(d['revenue_month'])}\n"
            f"💰 درآمد کل: {self.money(d['revenue'])}\n"
            f"🤝 نماینده‌ها: {self.num(d['agents'])}\n"
            f"🧾 رسید در انتظار: {self.num(d['pending'])}\n"
            f"🎫 تیکت باز: {self.num(d['tickets_open'])}\n"
            "━━━━━━━━━━━━━━\n📈 فروش ۷ روز اخیر:\n" + chart +
            "\n━━━━━━━━━━━━━━\n🏆 پلن‌های پرفروش:\n" + top_text)
        if self.builder_mode:
            text += (
                "\n━━━━━━━━━━━━━━\n🤖 پلتفرم: "
                f"{self.num(d['total'])} ربات\n"
                f"✅ فعال: {self.num(d['active'])}\n"
                f"🚨 خطا: {self.num(d['error'])}\n"
                f"👑 مالکان: {self.num(d['owners'])}\n"
                f"💰 درآمد ربات‌ساز امروز: {self.money(d['builder_revenue_today'])}\n"
                f"💰 درآمد کل ربات‌ساز: {self.money(d['builder_revenue'])}")
        self.tg.send_message(chat_id, text, kb([
            [("📤 خروجی CSV", "adm_export"), ("🧾 سفارش‌ها", "adm_orders")],
            [("🔙 آمار", "adm_sec_stats"), ("🏠 داشبورد", "admin")]]))

    def admin_tickets(self, chat_id, page=0, show_all=False):
        where = "" if show_all else "WHERE status='open'"
        tickets = self.db.all(
            f"SELECT * FROM tickets {where} ORDER BY id DESC")
        items, page, pages = paginate(tickets, page)
        rows = [[(f"{'🎫' if t['status'] == 'open' else '✅'} تیکت "
                  f"#{self.num(t['id'])} | {esc(t['category'] or '—')} | "
                  f"کاربر {t['tg_id']} | {fa_num(jalali_date(t['created_at']))}",
                  f"adm_ticket:{t['id']}")] for t in items]
        if not tickets:
            rows.append([("📝 دسته‌ها", "adm_settings_group:texts")])
        pager = pager_row("adm_tickets:all" if show_all else "adm_tickets",
                          page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 تیکت‌ها", "adm_sec_tickets"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🎫 <b>تیکت‌ها</b>"
            + (" (همه)" if show_all else " (باز)")
            + (f"\n{self.num(len(tickets))} تیکت" if tickets
               else "\nتیکت بازی نیست. ✅"),
            kb(rows))

    def admin_ticket_detail(self, chat_id, ticket_id):
        t = self.db.one("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        if not t:
            self.tg.send_message(chat_id, "تیکت پیدا نشد.")
            return
        user = self.db.one("SELECT username FROM users WHERE tg_id=?",
                           (t["tg_id"],))
        rows = [[("✉️ پاسخ", f"adm_ticket_reply:{ticket_id}")]]
        if t["status"] == "open":
            rows[0].append(("✅ بستن تیکت", f"adm_ticket_close:{ticket_id}"))
        rows.append([("👤 پروفایل", f"adm_user:{t['tg_id']}"),
                     ("🔙 تیکت‌ها", "adm_tickets")])
        self.tg.send_message(
            chat_id,
            f"🛠 مدیریت ← 🎫 تیکت #{self.num(ticket_id)}\n"
            f"دسته: {esc(t['category'] or '—')} | وضعیت: "
            f"{'باز 🎫' if t['status'] == 'open' else 'پاسخ‌داده‌شده ✅'}\n"
            f"کاربر: {t['tg_id']} (@{esc(user['username'] if user else '')})\n"
            f"تاریخ: {fa_num(jalali_date(t['created_at']))}"
            + (f"\n\n💬 {esc(t['body'][:3000])}"
               if "body" in t.keys() and t["body"] else ""),
            kb(rows))

    def admin_audit(self, chat_id, page=0):
        entries = self.db.all("SELECT * FROM audit ORDER BY id DESC")
        items, page, pages = paginate(entries, page, size=10)
        lines = [f"• {fa_num(jalali_date(e['created_at']))} | "
                 f"{esc(e['action'])} | {esc(e['details'][:80])} | "
                 f"عامل: {e['actor'] or 'سیستم'}" for e in items]
        rows = []
        pager = pager_row("adm_audit", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 سیستم", "adm_sec_system"), ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🔧 سیستم ← 📜 <b>لاگ حسابرسی</b>\n"
            + ("\n".join(lines) or "هنوز رویدادی ثبت نشده."),
            kb(rows))

    def admin_health(self, chat_id):
        panels = self.db.all("SELECT * FROM panels ORDER BY id")
        lines = []
        for p in panels:
            icon = ("⚪" if not p["active"] else
                    "❔" if p["last_health_ok"] is None else
                    "✅" if p["last_health_ok"] else "🚨")
            when = (fa_num(jalali_date(p["last_health"]))
                    if p["last_health"] else "بررسی نشده")
            lines.append(f"{icon} {esc(panel_display_name(p['name'], p['type']))} — {when}")
        try:
            db_size = Path(self.db.path).stat().st_size // 1024
        except Exception:
            db_size = 0
        d = self.dashboard_stats()
        text = (
            "🛠 مدیریت ← 🔧 سیستم ← 🩺 <b>سلامت سیستم</b>\n"
            f"نسخه مشتی‌بات: {fa_num(VERSION)}\n"
            f"دیتابیس: {self.num(db_size)} KB\n"
            f"حالت تعمیر: {'🚧 روشن' if d['maintenance'] else 'خاموش ✅'}\n"
            f"بکاپ خودکار: هر {self.num(self.db.setting('backup_interval_hours', '24'))} ساعت\n"
            "━━━━━━━━━━━━━━\n🖥 پنل‌ها:\n"
            + ("\n".join(lines) or "پنلی ثبت نشده."))
        if self.builder_mode:
            text += (f"\n━━━━━━━━━━━━━━\n🤖 ربات‌ها: فعال {self.num(d['active'])}"
                     f" | خطا {self.num(d['error'])} | متوقف {self.num(d['paused'])}"
                     f" | منقضی {self.num(d['expired'])}")
        self.tg.send_message(chat_id, text, kb([
            [("🔌 تست پنل‌ها", "adm_health_test")],
            [("🗄 بکاپ", "adm_backup"),
             ("🆕 نسخه جدید", "adm_update_check")],
            [("🔙 سیستم", "adm_sec_system"), ("🏠 داشبورد", "admin")]]))

    def admin_stock(self, chat_id, page=0):
        summary = self.db.all(
            "SELECT category, status, COUNT(*) c FROM stock "
            "GROUP BY category, status ORDER BY category, status")
        lines = [f"• {esc(r['category'])} / {esc(r['status'])}: "
                 f"{self.num(r['c'])}" for r in summary]
        items_all = self.db.all(
            "SELECT * FROM stock WHERE status='available' ORDER BY id")
        items, page, pages = paginate(items_all, page)
        rows = [[(f"📦 #{self.num(i['id'])} {esc(i['category'])} | "
                  f"پنل {i['panel_id']} | {esc(str(i['content'])[:24])}…",
                  f"adm_stock_del:{i['id']}")] for i in items]
        if not items_all:
            rows.append([("🖥 افزودن موجودی", "adm_panels")])
        pager = pager_row("adm_stock", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 پلن‌ها", "adm_sec_plans"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 📦 <b>انبار و موجودی</b>\n"
            + ("\n".join(lines) or "انبار خالی است؛ از جزئیات هر پنل موجودی اضافه کنید.")
            + ("\nبرای حذف یک قلم موجود، روی آن بزنید." if items_all else ""),
            kb(rows))

    def admin_agents(self, chat_id, page=0):
        agents = self.db.all(
            "SELECT * FROM users WHERE is_agent=1 ORDER BY created_at DESC")
        items, page, pages = paginate(agents, page)
        rows = [[(f"🤝 {u['tg_id']} @{u['username'] or '-'} | "
                  f"هر گیگ: {self.money(u['agent_price_per_gb'] or 0)}",
                  f"adm_user:{u['tg_id']}")] for u in items]
        if not agents:
            rows.append([("👥 کاربران",
                          "adm_users")])
        pager = pager_row("adm_agents", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 کد و نماینده", "adm_sec_codes"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🎁 ← 🤝 <b>نماینده‌ها</b>"
            + (f"\n{self.num(len(agents))} نماینده" if agents
               else "\nهنوز نماینده‌ای ندارید."),
            kb(rows))

    def admin_orders_list(self, chat_id, page=0):
        orders = self.db.all("SELECT * FROM orders ORDER BY id DESC")
        items, page, pages = paginate(orders, page)
        rows = [[(f"🧾 #{self.num(o['id'])} {esc(o['kind'])} | "
                  f"{self.money(o['amount'])} | {esc(o['status'])} | "
                  f"کاربر {o['tg_id']}", f"adm_order:{o['id']}")]
                for o in items]
        if not orders:
            rows.append([("📦 پلن‌ها", "adm_plans")])
        pager = pager_row("adm_orders", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 سفارش‌ها", "adm_sec_orders"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🧾 <b>سفارش‌ها</b>"
            + (f"\n{self.num(len(orders))} سفارش" if orders
               else "\nهنوز سفارشی ثبت نشده."),
            kb(rows))

    def admin_order_detail(self, chat_id, order_id):
        o = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not o:
            self.tg.send_message(chat_id, "سفارش پیدا نشد.")
            return
        rows = []
        if o["status"] in ("pending_review", "provision_failed"):
            rows.append([("✅ تأیید", f"adm_approve:{order_id}",
                          "success"),
                         ("❌ رد رسید", f"adm_reject:{order_id}", "danger")])
        rows.append([("👤 پروفایل", f"adm_user:{o['tg_id']}"),
                     ("🔙 سفارش‌ها", "adm_orders")])
        self.tg.send_message(
            chat_id,
            f"🛠 مدیریت ← 🧾 سفارش #{self.num(order_id)}\n"
            f"نوع: {esc(o['kind'])}\n"
            f"مبلغ: {self.money(o['amount'])}\n"
            f"وضعیت: {esc(o['status'])}\n"
            f"کاربر: {o['tg_id']}\n"
            f"پرداخت: {esc(o['paid_via'] or '—')}\n"
            f"تاریخ: {fa_num(jalali_date(o['created_at']))}"
            + (f"\nخطا: {esc(o['last_error'])}" if o["last_error"] else ""),
            kb(rows))

    def admin_codes_list(self, chat_id, page=0):
        codes = self.db.all("SELECT * FROM codes ORDER BY created_at DESC")
        items, page, pages = paginate(codes, page)
        rows = [[(f"{'✅' if c['active'] else '⛔'} {esc(c['code'])} | "
                  f"{esc(c['kind'])} | "
                  f"{self.num(c['percent'] or c['amount'])} | "
                  f"{self.num(c['used_count'])}/{self.num(c['max_uses'])}",
                  f"adm_code:{c['code']}")] for c in items]
        if not codes:
            rows.append([("➕ کد جدید", "adm_code_add")])
        pager = pager_row("adm_codes", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("➕ کد جدید", "adm_code_add"),
                     ("🔙 کد و نماینده", "adm_sec_codes")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🎁 <b>کدهای تخفیف/هدیه</b>"
            + (f"\n{self.num(len(codes))} کد" if codes
               else "\nهنوز کدی نساخته‌اید."),
            kb(rows))

    def admin_code_detail(self, chat_id, code):
        c = self.db.one("SELECT * FROM codes WHERE code=?", (code,))
        if not c:
            self.tg.send_message(chat_id, "کد پیدا نشد.")
            return
        self.tg.send_message(
            chat_id,
            f"🛠 مدیریت ← 🎁 کد <code>{esc(c['code'])}</code>\n"
            f"نوع: {esc(c['kind'])}\n"
            f"مقدار: {self.num(c['percent'] or c['amount'])}\n"
            f"استفاده: {self.num(c['used_count'])} از {self.num(c['max_uses'])}\n"
            f"وضعیت: {'فعال ✅' if c['active'] else 'غیرفعال ⛔'}",
            kb([[("⛔ غیرفعال" if c["active"] else "✅ فعال",
                   f"adm_code_toggle:{c['code']}"),
                  ("🗑 حذف کد", f"adm_code_del:{c['code']}")],
                 [("🔙 کدها", "adm_codes"), ("🏠 داشبورد", "admin")]]))

    def admin_broadcast_list(self, chat_id):
        rows_db = self.db.all(
            "SELECT * FROM scheduled_broadcasts WHERE sent=0 "
            "ORDER BY send_at LIMIT 20")
        rows = [[(f"🕒 #{self.num(r['id'])} {esc(r['segment'])} | "
                  f"{fa_num(jalali_date(r['send_at']))} | "
                  f"{esc(r['text'][:30])}…",
                  f"adm_broadcast_cancel:{r['id']}")] for r in rows_db]
        if not rows_db:
            rows.append([("🕒 پیام زمان‌دار", "adm_broadcast_schedule")])
        rows.append([("🔙 پیام‌ها", "adm_sec_broadcast"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 📣 <b>پیام‌های زمان‌دار</b>"
            + ("\nبرای لغو هر پیام روی آن بزنید." if rows_db
               else "\nپیام زمان‌داری در صف نیست."),
            kb(rows))

    def panel_status_lines(self):
        """One dashboard line per panel: healthy/broken/disabled/
        untested + last known Redox credit (stored, never a live
        call from the dashboard)."""
        lines = []
        for panel in self.db.all("SELECT * FROM panels ORDER BY id"):
            if not self.panel_is_configured(panel):
                state = "⚪ تنظیم نشده"
            elif not panel["active"]:
                state = "⛔ غیرفعال"
            elif panel["last_health_ok"] is None:
                state = "❔ تست نشده"
            elif panel["last_health_ok"]:
                state = "✅ سالم"
            else:
                state = "🚨 خراب (فروش متوقف)"
            line = (f"🖥 {esc(panel_display_name(panel['name'], panel['type']))}"
                    f": {state}")
            credit = _row_get(panel, "last_credit_gb")
            if credit is not None and (
                    (panel["type"] or "").lower() == "redox" or
                    self._cpw_is_custom_panel(panel)):
                line += f" — اعتبار: {fa_num(f'{float(credit):g}')} گیگ"
            lines.append(line)
        return lines

    def show_admin(self, chat_id, user):
        if not self.is_admin(user["tg_id"]):
            self.tg.send_message(chat_id, "⛔ فقط ادمین‌ها.")
            return
        d = self.dashboard_stats()
        done, total = self.setup_progress()
        alerts = []
        if d["maintenance"]:
            alerts.append("🚧 حالت تعمیر روشن است؛ کاربران فعلاً نمی‌توانند "
                          + ("ربات بسازند." if self.builder_mode
                             else "خرید کنند."))
        # Only ENABLED, configured panels alert; a disabled/removed
        # or never-configured placeholder panel is quiet.
        down_panels = [] if self.builder_mode else [
            p for p in self.db.all(
                "SELECT * FROM panels WHERE active=1 "
                "AND last_health_ok=0 ORDER BY id")
            if self.panel_is_configured(p)]
        for panel in down_panels:
            alerts.append(
                f"🚨 پنل «{esc(panel_display_name(panel['name'], panel['type']))}»"
                " پاسخ نمی‌دهد؛ فروش پلن‌هایش متوقف است.")
        if self.builder_mode and d.get("error"):
            alerts.append(f"🚨 {self.num(d['error'])} ربات ساخته‌شده در وضعیت خطاست.")
        if d["pending"]:
            alerts.append(f"🧾 {self.num(d['pending'])} رسید منتظر بررسی شماست.")
        if d["tickets_open"]:
            alerts.append(f"🎫 {self.num(d['tickets_open'])} تیکت باز دارید.")
        lines = [f"🛠 <b>داشبورد مدیریت</b> — {esc(self.brand())}",
                 f"📅 {fa_num(jalali_date())}",
                 "━━━━━━━━━━━━━━"]
        if self.builder_mode:
            lines += [
                f"🤖 ربات‌ها: {self.num(d['total'])}",
                f"✅ فعال: {self.num(d['active'])}",
                f"⏸ متوقف: {self.num(d['paused'])}",
                f"🚨 خطا: {self.num(d['error'])}",
                f"⌛ منقضی: {self.num(d['expired'])}",
                f"🆕 ربات جدید امروز: {self.num(d['tenants_today'])}",
                f"👑 مالکان: {self.num(d['owners'])}",
                f"👥 کاربران پلتفرم: {self.num(d['users'])}"
                f" (+{self.num(d['users_today'])} امروز)",
                f"💰 درآمد ربات‌ساز امروز: {self.money(d['builder_revenue_today'])}",
                f"💰 درآمد کل ربات‌ساز: {self.money(d['builder_revenue'])}",
            ]
        else:
            lines += [
                f"👥 کاربران: {self.num(d['users'])}"
                f" (+{self.num(d['users_today'])} امروز)",
                f"📦 سرویس فعال: {self.num(d['services_active'])}",
                f"🧾 سفارش امروز: {self.num(d['orders_today'])}",
                f"💰 فروش امروز: {self.money(d['revenue_today'])}",
                f"💰 فروش ۳۰ روز اخیر: {self.money(d['revenue_month'])}",
                f"💰 فروش کل: {self.money(d['revenue'])}",
            ]
        lines.append(f"🧾 رسید در انتظار: {self.num(d['pending'])}")
        lines.append(f"🎫 تیکت باز: {self.num(d['tickets_open'])}")
        lines.append(f"🚀 راه‌اندازی: {self.num(done)} از {self.num(total)}"
                     + (" 🎉 کامل است." if done == total else
                        " — از بخش «راه‌اندازی» کاملش کنید."))
        if not self.builder_mode:
            lines += self.panel_status_lines()[:10]
        if alerts:
            lines.append("━━━━━━━━━━━━━━")
            lines += alerts
        text = "\n".join(lines)
        # v2.2.0: no duplicated quick actions — pending counts ride as
        # badges on the section buttons themselves (inline mode), red
        # only when something actually waits.
        inline = self.menu_markup("admin", user, "inline")
        badges = {"adm_sec_orders": d["pending"],
                  "adm_sec_tickets": d["tickets_open"]}
        for row in inline["inline_keyboard"]:
            for btn in row:
                count = badges.get(btn.get("callback_data"), 0)
                if count:
                    btn["text"] = f"{btn['text']} ({self.num(count)})"
                    btn["style"] = "danger"
        if not self.builder_mode:
            inline["inline_keyboard"].insert(0, [
                {"text": "➕ افزودن پنل",
                 "callback_data": "adm_panel_add_choose",
                 "style": "primary"}])
        for panel in down_panels[:3]:
            inline["inline_keyboard"].insert(0, [
                {"text": f"⛔ غیرفعال‌کردن «{panel['name']}»",
                 "callback_data": f"adm_panel_toggle:{panel['id']}"},
                {"text": "🔁 اتصال مجدد",
                 "callback_data": f"adm_panel_reconnect:{panel['id']}"}])
        style = self.menu_style()
        if style == "reply":
            self.tg.send_message(chat_id, text,
                                 self.menu_markup("admin", user, "reply"))
        elif style == "both":
            self.tg.send_message(chat_id, text, inline)
            self.tg.send_message(chat_id, "⌨️ منوی کیبوردی مدیریت:",
                                 self.menu_markup("admin", user, "reply"))
        else:
            self.tg.send_message(chat_id, text, inline)

    def stats(self):
        one = lambda sql: self.db.one(sql)["c"]
        return {
            "users": one("SELECT COUNT(*) c FROM users"),
            "orders": one("SELECT COUNT(*) c FROM orders"),
            "pending": one("SELECT COUNT(*) c FROM orders WHERE status='pending_review'"),
            "revenue": one("SELECT COALESCE(SUM(amount),0) c FROM orders "
                           "WHERE status='completed' AND kind!='wallet_topup'"),
            "services": one("SELECT COUNT(*) c FROM services"),
            "agents": one("SELECT COUNT(*) c FROM users WHERE is_agent=1"),
        }

    def admin_receipts(self, chat_id):
        orders = self.db.all(
            "SELECT * FROM orders WHERE status IN "
            "('pending_review','provision_failed') ORDER BY id")
        if not orders:
            self.tg.send_message(
                chat_id,
                "🛠 مدیریت ← 🧾 <b>رسیدهای در انتظار</b>\n"
                "رسید در انتظاری نیست. ✅",
                kb([[("📋 همه سفارش‌ها", "adm_orders")],
                    [("🔙 سفارش‌ها", "adm_sec_orders"),
                     ("🏠 داشبورد", "admin")]]))
            return
        shown = orders[:ADMIN_PAGE_SIZE]
        if len(orders) > len(shown):
            self.tg.send_message(
                chat_id,
                f"🛠 مدیریت ← 🧾 رسیدهای در انتظار: {self.num(len(orders))} مورد؛ "
                f"اول {self.num(len(shown))} مورد نمایش داده می‌شود، "
                "بقیه بعد از بررسی این‌ها می‌آیند.")
        for o in shown:
            plan = self.db.one("SELECT * FROM plans WHERE id=?", (o["plan_id"],))
            caption = (f"🧾 سفارش #{o['id']} | {o['kind']}\n"
                       f"کاربر: {o['tg_id']}\n"
                       f"پلن: {esc(plan['name']) if plan else '—'}\n"
                       f"مبلغ: {self.money(o['amount'])}\n"
                       f"وضعیت: {o['status']}"
                       + (f"\nخطا: {esc(o['last_error'])}" if o["last_error"] else ""))
            markup = kb([[("✅ تأیید", f"adm_approve:{o['id']}", "success"),
                          ("❌ رد", f"adm_reject:{o['id']}", "danger")],
                         [("👤 کاربر", f"adm_user:{o['tg_id']}"),
                          ("🏠 داشبورد", "admin")]])
            if o["receipt_file_id"]:
                self.tg.send_photo(chat_id, o["receipt_file_id"], caption, markup)
            else:
                self.tg.send_message(chat_id, caption, markup)

    def admin_users(self, chat_id, query="", page=0):
        if query:
            q = f"%{query}%"
            users = self.db.all(
                "SELECT * FROM users WHERE CAST(tg_id AS TEXT) LIKE ? OR "
                "username LIKE ? OR name LIKE ? ORDER BY created_at DESC",
                (q, q, q))
        else:
            users = self.db.all("SELECT * FROM users ORDER BY created_at DESC")
        items, page, pages = paginate(users, page)
        rows = [[(f"{'⛔' if u['banned'] else '👤'} {u['tg_id']} "
                  f"@{u['username'] or '-'} | کیف: {self.money(u['wallet'])}",
                  f"adm_user:{u['tg_id']}")] for u in items]
        if not users:
            rows.append([("➕ کاربر جدید", "adm_add_user")])
        pager = pager_row("adm_users", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔎 جستجو", "adm_user_search"),
                     ("➕ افزودن کاربر", "adm_add_user")])
        rows.append([("🔙 کاربران", "adm_sec_users"), ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 👥 <b>کاربران</b>"
            + (f" (جستجو: {esc(query)})" if query else "")
            + (f"\n{self.num(len(users))} کاربر" if users
               else "\nکاربری پیدا نشد."),
            kb(rows))

    def admin_user_detail(self, chat_id, tg_id):
        user = self.db.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        if not user:
            self.tg.send_message(chat_id, "کاربر پیدا نشد.")
            return
        services = self.db.all("SELECT * FROM services WHERE tg_id=?", (tg_id,))
        orders = self.db.all(
            "SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT 5", (tg_id,))
        txns = self.db.all(
            "SELECT * FROM wallet_txns WHERE tg_id=? ORDER BY id DESC LIMIT 5", (tg_id,))
        agent_sales = self.db.one(
            "SELECT COUNT(*) c, COALESCE(SUM(amount),0) s FROM orders "
            "WHERE tg_id=? AND status='completed'", (tg_id,))
        text = (f"👤 <b>{tg_id}</b> @{esc(user['username'])}\n"
                f"کیف پول: {fmt_toman(user['wallet'])} | تخفیف: {user['discount_percent']}٪\n"
                f"نماینده: {'بله' if user['is_agent'] else 'خیر'}"
                + (f" | قیمت هر گیگ نماینده: {fmt_toman(user['agent_price_per_gb'])}"
                   if user["agent_price_per_gb"] else "")
                + f"\nوضعیت: {'مسدود ⛔' if user['banned'] else 'فعال ✅'}\n"
                f"سرویس‌ها: {len(services)} | خریدهای تکمیل‌شده: {agent_sales['c']} "
                f"({fmt_toman(agent_sales['s'])})\n")
        if orders:
            text += "\nآخرین سفارش‌ها:\n" + "\n".join(
                f"#{o['id']} {self.KIND_FA.get(o['kind'], o['kind'])} "
                f"{fmt_toman(o['amount'])} "
                f"{self.STATUS_FA.get(o['status'], o['status'])}"
                for o in orders)
        if txns:
            text += "\nتراکنش‌های کیف پول:\n" + "\n".join(
                f"{t['amount']:+,} — {esc(t['reason'])}" for t in txns)
        tenants = []
        if self.builder_mode:
            tenants = self.db.all(
                "SELECT * FROM tenants WHERE owner_id=? AND "
                "status!='deleted' ORDER BY id DESC", (tg_id,))
            if tenants:
                text += "\n🤖 ربات‌های این کاربر: " + "، ".join(
                    f"@{esc(t['username'])} "
                    f"({self.TENANT_STATUS_FA.get(t['status'], t['status'])})"
                    for t in tenants)
        rows = [[("➕ ساخت سرویس", f"adm_create_svc:{tg_id}"),
                 ("🔗 اتصال سرویس", f"adm_attach:{tg_id}")],
                [("💰 تنظیم کیف پول", f"adm_wallet_adj:{tg_id}"),
                 ("🎟 تنظیم تخفیف", f"adm_discount:{tg_id}")],
                [("👑 نماینده", f"adm_agent:{tg_id}"),
                 (("✅ رفع مسدودی" if user["banned"] else "⛔ مسدود کردن"),
                  f"adm_ban:{tg_id}")]]
        for t in tenants[:4]:
            rows.append([(f"🤖 @{t['username']}", f"adm_tenant:{t['id']}")])
        for s in services[:4]:
            rows.append([(f"📦 سرویس #{s['id']} {esc(s['panel_username'])}",
                          f"adm_svc:{s['id']}")])
        rows.append([("🔙 کاربران", "adm_users"), ("🏠 داشبورد", "admin")])
        self.tg.send_message(chat_id, text, kb(rows))

    def admin_service_detail(self, chat_id, service_id):
        s = self.db.one("SELECT * FROM services WHERE id=?", (service_id,))
        if not s:
            self.tg.send_message(chat_id, "سرویس پیدا نشد.")
            return
        rows = [[("⏳ +۳۰ روز", f"adm_svc_act:{service_id}:extend_days:30"),
                 ("➕ +۱۰ گیگ", f"adm_svc_act:{service_id}:add_gb:10")],
                [("♻️ ریست مصرف", f"adm_svc_act:{service_id}:reset:0"),
                 ("📨 ارسال لینک", f"adm_svc_act:{service_id}:resend:0")],
                [("⛔ غیرفعال", f"adm_svc_act:{service_id}:disable:0"),
                 ("✅ فعال", f"adm_svc_act:{service_id}:enable:0")],
                [("🗑 حذف سرویس", f"adm_svc_del:{service_id}"),
                 ("🔙 کاربر", f"adm_user:{s['tg_id']}")]]
        self.tg.send_message(
            chat_id,
            f"{PLAN_KIND_ICON[service_kind_of(s)]} سرویس #{s['id']} — "
            f"{PLAN_KIND_FA[service_kind_of(s)]} | کاربر {s['tg_id']}\n"
            f"نام پنل: <code>{esc(s['panel_username'])}</code>\n"
            + (f"دستگاه‌ها: {_row_get(s, 'devices') or 1}\n"
               if service_kind_of(s) == "unlimited" else
               f"حجم: {s['gb'] or 0:g} گیگ\n" if s['gb'] else "")
            + f"لینک:\n<code>{esc(s['sub_url'])}</code>", kb(rows))

    def admin_plans(self, chat_id, page=0):
        plans = self.db.all("SELECT * FROM plans ORDER BY sort, id")
        items, page, pages = paginate(plans, page)
        rows = []
        for plan in items:
            panel = self.db.one("SELECT name FROM panels WHERE id=?",
                                (plan["panel_id"],)) if plan["panel_id"] else None
            rows.append([(f"{'✅' if plan['active'] else '⛔'} {plan['name']} | "
                          f"{plan_spec_fa(plan)} | "
                          f"{self.money(plan['price'])}"
                          + (f" | {panel['name']}" if panel else ""),
                          f"adm_plan:{plan['id']}")])
        if not plans:
            rows.append([("➕ پلن جدید", "adm_plan_add")])
        pager = pager_row("adm_plans", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("➕ پلن جدید", "adm_plan_add"),
                     ("📦 انبار", "adm_stock")])
        rows.append([("🔙 پلن‌ها", "adm_sec_plans"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 📦 <b>پلن‌ها</b>"
            + (f"\n{self.num(len(plans))} پلن" if plans
               else "\nهنوز پلنی ندارید؛ اولین پلن را بسازید."),
            kb(rows))

    # -- plan-add wizard: ask one question at a time -----------------------
    # The one-line form («نام | گیگ | روز | قیمت») kept tripping admins
    # up live (Hero vpn, 2026-12-17: «نه ببین بپرسه، چن گیگ، چند
    # روزه، اینارو سوال کنه»). «➕ پلن جدید» now asks step by step:
    # name -> kind -> GB/devices -> days -> price -> panel ->
    # category -> (Redox protocol) -> confirm. The one-line parser
    # stays for anyone who pastes a full line at the name step.
    def plan_wizard_start(self, chat_id, tg_id):
        return self._plan_wizard_ask(chat_id, tg_id, {}, "name")

    def _plan_wizard_steps(self, draft):
        steps = ["name", "kind", "amount", "days", "price", "panel",
                 "category"]
        panel = self.panel_row(draft.get("panel_id")) \
            if draft.get("panel_id") else None
        if draft.get("kind") == "metered" and panel and \
                (panel["type"] or "").lower() == "redox":
            steps.append("proto")
        steps.append("confirm")
        return steps

    def _plan_wizard_ask(self, chat_id, tg_id, draft, step, error=None):
        self.db.set_state(tg_id, "adm_plan_wizard",
                          {"step": step, "draft": draft})
        head = f"⚠️ {esc(error)}\n" if error else ""
        cancel = [("❌ لغو", "adm_plan_wiz_cancel")]
        kind = draft.get("kind") or "metered"
        if step == "name":
            text = ("➕ <b>پلن جدید</b>\n"
                    "اسم پلن چیه؟\nمثال: <code>تانل</code>")
            rows = [cancel]
        elif step == "kind":
            text = (f"پلن «{esc(draft.get('name', ''))}» چه نوعیه؟")
            rows = [[("📦 حجمی", "adm_plan_wiz_kind:metered"),
                     ("♾️ نامحدود", "adm_plan_wiz_kind:unlimited")],
                    [("✈️ پروکسی تلگرام", "adm_plan_wiz_kind:proxy"),
                     ("🌐 DNS", "adm_plan_wiz_kind:dns")],
                    cancel]
        elif step == "amount":
            if kind == "unlimited":
                text = "چند دستگاه؟\nمثال: <code>2</code>"
            else:
                text = "چند گیگ؟\nمثال: <code>10</code> یا <code>۱۰ گیگ</code>"
            rows = [cancel]
        elif step == "days":
            text = ("چند روزه؟\nمثال: <code>30</code> یا "
                    "<code>۱ ماه</code>")
            rows = [cancel]
        elif step == "price":
            text = ("قیمتش چند تومان؟\nمثال: <code>60000</code> یا "
                    "<code>۶۰ هزار تومان</code>")
            rows = [cancel]
        elif step == "panel":
            text = "روی کدوم پنل ساخته بشه؟"
            rows = []
            for panel in self.db.all(
                    "SELECT * FROM panels ORDER BY id LIMIT 20"):
                health = ("⚪ تنظیم نشده"
                          if not self.panel_is_configured(panel)
                          else "✅" if panel["last_health_ok"]
                          else "🚨" if panel["last_health_ok"] is not None
                          else "❔")
                rows.append([(
                    f"{health} {panel_display_name(panel['name'], panel['type'])}",
                    f"adm_plan_wiz_panel:{panel['id']}")])
            rows.append(cancel)
        elif step == "category":
            text = ("دسته‌بندیش چیه؟\nاگه دسته خاصی نداره «عمومی» "
                    "رو بزن، یا اسم دسته رو بنویس.")
            rows = [[("عمومی", "adm_plan_wiz_cat_default")], cancel]
        elif step == "proto":
            text = "پروتکل ردوکس کدوم باشه؟"
            rows = [[("همه", "adm_plan_wiz_proto:both"),
                     ("Xray", "adm_plan_wiz_proto:xray")],
                    [("WireGuard", "adm_plan_wiz_proto:wireguard"),
                     ("OpenVPN", "adm_plan_wiz_proto:openvpn")],
                    cancel]
        else:  # confirm
            panel = self.panel_row(draft.get("panel_id"))
            amount = (f"{self.num(draft.get('devices') or 1)} دستگاه"
                      if kind == "unlimited" else
                      f"{draft.get('gb') or 0:g} گیگ")
            text = ("پلن رو با این مشخصات بسازم؟\n"
                    f"نام: <b>{esc(draft.get('name', ''))}</b>\n"
                    f"نوع: {PLAN_KIND_ICON[kind]} {PLAN_KIND_FA[kind]}\n"
                    f"حجم/دستگاه: {amount}\n"
                    f"مدت: {self.num(draft.get('days') or 0)} روز\n"
                    f"قیمت: {self.money(draft.get('price') or 0)}\n"
                    f"دسته: {esc(draft.get('category') or 'عمومی')}\n"
                    "پنل: " + esc(panel_display_name(
                        panel["name"], panel["type"]) if panel else "؟"))
            if draft.get("proto") and draft["proto"] != "both":
                text += f"\nپروتکل: {esc(draft['proto'])}"
            rows = [[("✅ ساخت پلن", "adm_plan_wiz_confirm", "success")],
                    [("🔄 از اول", "adm_plan_add"),
                     ("❌ لغو", "adm_plan_wiz_cancel")]]
        self.tg.send_message(chat_id, head + text, kb(rows))

    def _plan_wizard_advance(self, chat_id, tg_id, draft, step):
        steps = self._plan_wizard_steps(draft)
        idx = steps.index(step) if step in steps else -1
        nxt = steps[idx + 1] if 0 <= idx < len(steps) - 1 else "confirm"
        return self._plan_wizard_ask(chat_id, tg_id, draft, nxt)

    def plan_wizard_text(self, chat_id, user, text, data):
        tg_id = user["tg_id"]
        step = data.get("step") or "name"
        draft = dict(data.get("draft") or {})
        value = normalize_digits(text.strip())
        if value in ("لغو", "cancel", "/cancel"):
            self.db.set_state(tg_id, "")
            self.tg.send_message(chat_id, "ساخت پلن لغو شد.")
            return self.admin_plans(chat_id)
        try:
            if step == "name":
                if "|" in text:
                    # A pasted one-line form still works.
                    return self.handle_admin_state(
                        chat_id, user, text, "adm_plan_add", {})
                if not value or len(value) > 40:
                    raise ValueError("اسم پلن رو بنویس (حداکثر ۴۰ حرف).")
                draft["name"] = value
            elif step == "kind":
                kind = plan_kind_token(value)
                if not kind:
                    raise ValueError(
                        "یکی از دکمه‌ها رو بزن: حجمی، نامحدود، "
                        "پروکسی یا DNS.")
                draft["kind"] = kind
            elif step == "amount":
                if draft.get("kind") == "unlimited":
                    devices = parse_amount(value, "number")
                    if devices != int(devices) or \
                            not 1 <= int(devices) <= 10:
                        raise ValueError(
                            "تعداد دستگاه باید بین ۱ تا ۱۰ باشه.")
                    draft["devices"] = int(devices)
                    draft["gb"] = 0
                else:
                    gb = parse_amount(value, "gb")
                    if not 0 < gb <= 1000:
                        raise ValueError(
                            "حجم باید بیشتر از صفر و حداکثر "
                            "۱۰۰۰ گیگ باشه.")
                    draft["gb"] = gb
                    draft["devices"] = 1
            elif step == "days":
                days = int(parse_amount(value, "days"))
                if not 1 <= days <= 3650:
                    raise ValueError("مدت باید بین ۱ تا ۳۶۵۰ روز باشه.")
                draft["days"] = days
            elif step == "price":
                price = int(parse_amount(value, "price"))
                if price < 0:
                    raise ValueError("قیمت نمی‌تونه منفی باشه.")
                draft["price"] = price
            elif step == "panel":
                panel_id = int(parse_amount(value, "number"))
                return self._plan_wizard_set_panel(
                    chat_id, tg_id, draft, panel_id)
            elif step == "category":
                category = "عمومی" if value in ("-", "عمومی") else value
                if not category or len(category) > 40:
                    raise ValueError("اسم دسته حداکثر ۴۰ حرفه.")
                draft["category"] = category
            elif step == "proto":
                proto = PLAN_PROTO_ALIASES.get(value.lower())
                if not proto:
                    raise ValueError(
                        "یکی از دکمه‌های پروتکل رو بزن.")
                draft["proto"] = proto
            elif step == "confirm":
                if value in ("بله", "تأیید", "تایید", "ساخت", "بساز"):
                    return self._plan_wizard_confirm(
                        chat_id, tg_id, draft)
                raise ValueError(
                    "برای ساخت دکمه «✅ ساخت پلن» رو بزن، "
                    "یا «لغو» بنویس.")
            else:
                return self.plan_wizard_start(chat_id, tg_id)
        except ValueError as e:
            return self._plan_wizard_ask(
                chat_id, tg_id, draft, step, error=str(e))
        return self._plan_wizard_advance(chat_id, tg_id, draft, step)

    def _plan_wizard_set_panel(self, chat_id, tg_id, draft, panel_id):
        panel = self.panel_row(panel_id)
        if not panel:
            return self._plan_wizard_ask(
                chat_id, tg_id, draft, "panel",
                error="این پنل وجود نداره؛ یکی از دکمه‌ها رو بزن.")
        error = self.validate_plan_kind_panel(
            draft.get("kind") or "metered", panel_id)
        if error:
            return self._plan_wizard_ask(
                chat_id, tg_id, draft, "panel", error=error)
        draft["panel_id"] = panel_id
        return self._plan_wizard_advance(chat_id, tg_id, draft, "panel")

    def _plan_wizard_confirm(self, chat_id, tg_id, draft):
        kind = draft.get("kind") or "metered"
        gb = 0 if kind == "unlimited" else float(draft.get("gb") or 0)
        devices = int(draft.get("devices") or 1)
        proto = draft.get("proto") or "both"
        error = None
        if not draft.get("name") or not draft.get("panel_id"):
            error = "مشخصات پلن کامل نیست؛ از اول شروع کن."
        else:
            error = self.validate_plan_values(
                kind, gb, draft.get("days") or 0,
                draft.get("price") or 0, devices,
                draft["panel_id"], None, proto=proto)
        if error:
            return self._plan_wizard_ask(
                chat_id, tg_id, draft, "panel", error=error)
        self.db.run(
            "INSERT INTO plans(name,gb,days,price,category,panel_id,"
            "price_usd,sort,kind,devices,proto) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (draft["name"], gb, int(draft["days"]),
             int(draft["price"]), draft.get("category") or "عمومی",
             int(draft["panel_id"]), None, 0, kind, devices, proto))
        self.db.audit(tg_id, "plan_add",
                      f"{draft['name']} kind={kind} wizard=1")
        self.db.set_state(tg_id, "")
        self.tg.send_message(
            chat_id,
            f"✅ پلن «{esc(draft['name'])}» ساخته شد.")
        return self.admin_plans(chat_id)

    def plan_wizard_callback(self, chat_id, user, action, parts):
        tg_id = user["tg_id"]
        if action == "adm_plan_wiz_cancel":
            self.db.set_state(tg_id, "")
            self.tg.send_message(chat_id, "ساخت پلن لغو شد.")
            return self.admin_plans(chat_id)
        data = self.db.state_data(user)
        draft = dict(data.get("draft") or {})
        if user["state"] != "adm_plan_wizard" or not draft:
            self.tg.send_message(
                chat_id, "این فرم دیگه فعال نیست؛ از اول شروع کن.")
            return self.plan_wizard_start(chat_id, tg_id)
        if action == "adm_plan_wiz_kind":
            kind = parts[1] if len(parts) > 1 else ""
            if kind not in PLAN_KINDS:
                return self._plan_wizard_ask(
                    chat_id, tg_id, draft, "kind",
                    error="نوع پلن معتبر نیست.")
            draft["kind"] = kind
            return self._plan_wizard_advance(
                chat_id, tg_id, draft, "kind")
        if action == "adm_plan_wiz_panel":
            panel_id = int(parts[1]) if len(parts) > 1 and \
                parts[1].isdigit() else 0
            return self._plan_wizard_set_panel(
                chat_id, tg_id, draft, panel_id)
        if action == "adm_plan_wiz_cat_default":
            draft["category"] = "عمومی"
            return self._plan_wizard_advance(
                chat_id, tg_id, draft, "category")
        if action == "adm_plan_wiz_proto":
            proto = parts[1] if len(parts) > 1 else ""
            if proto not in PLAN_PROTOS:
                return self._plan_wizard_ask(
                    chat_id, tg_id, draft, "proto",
                    error="پروتکل معتبر نیست.")
            draft["proto"] = proto
            return self._plan_wizard_advance(
                chat_id, tg_id, draft, "proto")
        if action == "adm_plan_wiz_confirm":
            return self._plan_wizard_confirm(chat_id, tg_id, draft)
        return self.admin_plans(chat_id)

    def admin_panels(self, chat_id, page=0):
        panels = self.db.all("SELECT * FROM panels ORDER BY id")
        items, page, pages = paginate(panels, page)
        rows = []
        for panel in items:
            health = ("⚪" if not self.panel_is_configured(panel)
                      else "❔" if panel["last_health_ok"] is None
                      else "✅" if panel["last_health_ok"] else "🚨")
            rows.append([(f"{health} {'✅' if panel['active'] else '⛔'} "
                          f"{panel_display_name(panel['name'], panel['type'])}",
                          f"adm_panel:{panel['id']}")])
        if not panels:
            rows.append([("➕ افزودن پنل", "adm_panel_add_choose")])
        pager = pager_row("adm_panels", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("➕ افزودن پنل", "adm_panel_add_choose"),
                     ("🩺 سلامت پنل‌ها", "adm_health")])
        rows.append([("🧩 پنل سفارشی (API دلخواه)", "adm_cpw:start"),
                     ("📥 وارد کردن دستور JSON", "adm_cpw:import")])
        rows.append([("🔙 پنل‌ها", "adm_sec_panels"), ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🖥 <b>پنل‌ها</b>"
            + (f"\n{self.num(len(panels))} پنل" if panels
               else "\nهنوز پنلی وصل نکرده‌اید؛ برای شروع فروش یک پنل اضافه کنید."),
            kb(rows))

    PANEL_FIELDS = [
        ("name", "نام پنل", False), ("type", "نوع پنل", False),
        ("base_url", "آدرس پنل", False), ("username", "نام کاربری", False),
        ("password", "رمز عبور", True), ("token", "توکن API", True),
        ("api_key", "کلید API", True), ("cred_ref", "مرجع رمز", False),
        ("group_ids", "شناسه گروه‌ها", False),
        ("group_name", "نام گروه", False),
        ("expire_format", "قالب انقضا", False),
        ("ca_file", "مسیر گواهی CA", False),
        ("test_gb", "حجم تست", False),
        ("usd_coefficient", "ضریب دلار", False),
        ("test_days", "مدت تست", False),
        ("recipe", "دستور سفارشی", False),
        ("options", "گزینه‌ها", False),
    ]

    PANEL_TYPE_ALIASES = {
        "ردوکس": "redox", "پاسارگارد": "pasarguard",
        "مرزبان": "marzban", "مرزنشین": "marzneshin",
        "سنایی": "3x-ui", "هیدیفای": "hiddify",
        "رمناویو": "remnawave", "دستی": "manual",
        "انبار دستی": "manual", "سفارشی": "custom",
        "ربکا": "rebecca", "گارد": "guard",
        "3xui": "3x-ui", "xui": "x-ui", "sui": "s-ui",
        "nxpanel": "nx-panel", "hm-panel": "hmpanel",
    }

    @classmethod
    def normalize_panel_type(cls, raw):
        """Canonical panel type from admin input (code or Persian
        name, any case, zero-width/space noise) or None."""
        text = panel_drivers.clean_secret_input(raw).lower()
        text = text.replace("‌", " ").strip()
        if text in panel_drivers.PANEL_TYPES:
            return text
        compact = re.sub(r"[\s_]+", "", text)
        for known in panel_drivers.PANEL_TYPES:
            if re.sub(r"[\s_\-]+", "", known) == \
                    re.sub(r"[\s_\-]+", "", text):
                return known
        return cls.PANEL_TYPE_ALIASES.get(text) or \
            cls.PANEL_TYPE_ALIASES.get(compact)

    def _panel_add_steps(self, fields=None):
        # Redox needs only a name + API key; its API base URL is the
        # known default, so don't march the admin through 15 fields.
        fields = fields or {}
        if (fields.get("type") or "").lower() == "redox":
            steps = ["name", "type", "token"]
        else:
            steps = [f for f, _, _ in self.PANEL_FIELDS
                     if f not in ("options", "cred_ref",
                                  "usd_coefficient")]
            steps.insert(steps.index("recipe"), "allow_lan")
        if fields.get("type_preset"):
            # Type already chosen by tapping a button — don't ask again.
            steps = [f for f in steps if f != "type"]
        return steps

    # Built-in panel types offered as one-tap buttons (v3.5.1).
    PANEL_ADD_TYPES = ("redox", "pasarguard", "marzban", "marzneshin",
                       "3x-ui", "hiddify", "remnawave", "manual")

    def admin_panel_add_choose(self, chat_id):
        """«➕ افزودن پنل»: pick a built-in type or any custom API."""
        rows, row = [], []
        for ptype in self.PANEL_ADD_TYPES:
            row.append((panel_drivers.panel_type_label(ptype),
                        f"adm_panel_add_type:{ptype}"))
            if len(row) == 2:
                rows.append(row); row = []
        if row:
            rows.append(row)
        rows.append([("🧩 پنل سفارشی (API دلخواه)", "adm_cpw:start")])
        rows.append([("📥 وارد کردن دستور JSON", "adm_cpw:import")])
        rows.append([("🔙 پنل‌ها", "adm_panels"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(
            chat_id,
            "➕ <b>افزودن پنل</b>\n"
            "نوع پنل را انتخاب کنید؛ قدم‌به‌قدم راهنمایی‌تان می‌کنم و "
            "آخرش اتصال را تست می‌گیرم.\n"
            "اگر پنل‌تان در فهرست نیست، «پنل سفارشی (API دلخواه)» را "
            "بزنید تا هر APIای را از همین‌جا اضافه کنید.",
            kb(rows))

    def _panel_add_prompt(self, fields, nxt):
        if nxt == "type":
            return ("نوع پنل را بفرستید (کد انگلیسی):\n" +
                    panel_drivers.panel_type_choices_text())
        if nxt == "base_url" and (fields.get("type") or "").lower() in \
                ("pasarguard", "marzban", "marzneshin"):
            return ("آدرس پنل را بفرستید؛ فقط ریشه پنل، بدون "
                    "/dashboard و بدون /api در انتها.\n"
                    "مثال درست: https://panel.example.com:8000\n"
                    "(اگر آدرس داشبورد را بفرستید، خودکار اصلاحش "
                    "می‌کنم.)")
        if nxt == "token" and \
                (fields.get("type") or "").lower() == "redox":
            return ("کلید API ردوکس را بفرستید (sk_live_...؛ از بخش "
                    "«توسعه» پنل ردوکس بسازید). آدرس API خودکار تنظیم "
                    "می‌شود.\n🔒 این مقدار محرمانه است؛ پیام شما بعد از "
                    "ذخیره حذف می‌شود.")
        labels = {f: label for f, label, _ in self.PANEL_FIELDS}
        labels["allow_lan"] = "اجازه شبکه محلی LAN (1/0)"
        secret_note = ("\n🔒 این مقدار محرمانه است؛ پیام شما بعد از "
                       "ذخیره حذف می‌شود." if nxt in
                       ("password", "token", "api_key") else "")
        return f"{labels[nxt]} را بفرستید (برای رد کردن: -){secret_note}"

    def panel_field_value(self, panel, field_name):
        opts = json.loads(panel["options"] or "{}")
        if field_name in ("group_ids",):
            return ",".join(str(x) for x in opts.get("group_ids", []))
        if field_name in ("group_name", "expire_format", "ca_file",
                          "test_gb", "test_days", "usd_coefficient"):
            return str(opts.get(field_name, ""))
        if field_name == "recipe":
            return panel["recipe"] or "{}"
        if field_name == "options":
            return panel["options"] or "{}"
        keys = panel.keys()
        return str(panel[field_name] or "") if field_name in keys else ""

    def admin_panel_detail(self, chat_id, panel_id):
        p = self.panel_row(panel_id)
        if not p:
            return
        stock = self.db.one(
            "SELECT COUNT(*) c FROM stock WHERE panel_id=? AND status='available'",
            (panel_id,))["c"]
        lines = [f"🖥 <b>{esc(panel_display_name(p['name'], p['type']))}</b>",
                 f"وضعیت: {'فعال ✅' if p['active'] else 'غیرفعال ⛔'}",
                 f"شبکه محلی (LAN): {'مجاز' if p['allow_lan'] else 'غیرمجاز'}",
                 f"موجودی انبار: {fa_num(stock)}",
                 "سلامت اتصال: " + (
                     "⚪ تنظیم نشده؛ از «افزودن پنل» وصلش کنید"
                     if not self.panel_is_configured(p)
                     else "❔ هنوز تست نشده" if p["last_health_ok"] is None
                     else "✅ برقرار" if p["last_health_ok"]
                     else "🚨 قطع (فروش پلن‌هایش متوقف است)")]
        for field_name, label, secret in self.PANEL_FIELDS:
            value = self.panel_field_value(p, field_name)
            if field_name == "recipe" and self._cpw_is_custom_panel(p):
                # Never echo a raw recipe here (an old hand-pasted one
                # might contain a secret); summarize it instead.
                try:
                    recipe = json.loads(value or "{}")
                except ValueError:
                    recipe = {}
                auth = (recipe.get("auth") or {}).get("type", "none")
                shown = (f"{panel_drivers.AUTH_TYPES_FA.get(auth, auth)} | "
                         f"{len(recipe.get('endpoints') or {})} اندپوینت")
            else:
                shown = mask_secret(value) if secret else (value[:60] or "—")
            lines.append(f"{label}: <code>{esc(shown)}</code>")
        rows = [[("🔌 تست اتصال", f"adm_panel_test:{panel_id}"),
                 (("⛔ غیرفعال" if p["active"] else "✅ فعال"),
                  f"adm_panel_toggle:{panel_id}")],
                [(("🔒 ممنوع‌کردن LAN" if p["allow_lan"] else "🔓 اجازه LAN"),
                  f"adm_panel_lan:{panel_id}"),
                 ("📦 افزودن موجودی", f"adm_stock_add:{panel_id}")]]
        rows.append([("🔁 اتصال مجدد", f"adm_panel_reconnect:{panel_id}"),
                     ("✏️ ویرایش مشخصات", f"adm_panel_fields:{panel_id}")])
        if (p["type"] or "").lower() == "redox":
            rows.append([("💰 کیف پول و سرورهای ردوکس",
                          f"adm_panel_redox:{panel_id}")])
        if self._cpw_is_custom_panel(p):
            rows.append([("🧩 ویرایش با ویزارد API",
                          f"adm_cpw:edit:{panel_id}"),
                         ("📤 خروجی دستور JSON",
                          f"adm_cpw:export:{panel_id}")])
            rows.append([("📄 کپی پنل", f"adm_cpw:dup:{panel_id}"),
                         ("⚠️ تست ساخت+حذف", f"adm_cpw:live:{panel_id}")])
        rows.append([("🗑 حذف پنل", f"adm_panel_del:{panel_id}", "danger")])
        rows.append([("🔙 پنل‌ها", "adm_panels"), ("🏠 داشبورد", "admin")])
        self.tg.send_message(chat_id, "\n".join(lines), kb(rows))

    def admin_panel_redox(self, chat_id, panel_id):
        """Redox wallet/credit/billing/price + server locations."""
        panel = self.panel_row(panel_id)
        if not panel or (panel["type"] or "").lower() != "redox":
            self.tg.send_message(chat_id, "این پنل ردوکس نیست.")
            return
        try:
            summary = self.driver_for(panel_id).account_summary()
        except Exception as e:
            self.tg.send_message(
                chat_id, f"🚨 خواندن کیف پول ردوکس ناموفق بود:\n{esc(e)}",
                kb([[("🔁 اتصال مجدد", f"adm_panel_reconnect:{panel_id}")],
                    [("🔙 پنل", f"adm_panel:{panel_id}")]]))
            return
        if summary.get("credit_gb") is not None:
            try:
                self.db.run(
                    "UPDATE panels SET last_credit_gb=? WHERE id=?",
                    (float(summary["credit_gb"]), panel_id))
            except Exception:
                pass
        if summary.get("credit_gb") is not None:
            self.check_low_credit(panel, summary["credit_gb"])
        mode = summary.get("billing_mode")
        mode_fa = {"live": "به‌ازای مصرف (live)",
                   "prepaid": "پیش‌پرداخت (prepaid)"}.get(
                       mode, "نامشخص")
        credit = summary.get("credit_gb")
        price = summary.get("toman_per_gb")
        lines = [f"💰 <b>کیف پول ردوکس — {esc(panel['name'])}</b>"]
        if summary.get("shop_name"):
            lines.append(f"فروشگاه: {esc(summary['shop_name'])}")
        lines.append("اعتبار: " + (f"{credit:g} گیگ"
                                   if credit is not None else "نامشخص"))
        lines.append(f"حالت صورتحساب: {mode_fa}")
        lines.append("قیمت خرید هر گیگ: " + (
            fmt_toman(int(price)) if price is not None else "نامشخص"))
        if summary.get("active_configs") is not None:
            lines.append(f"کانفیگ‌های فعال: {summary['active_configs']}")
        servers = summary.get("servers") or []
        if servers:
            lines.append("\n🖥 سرورها/لوکیشن‌ها:")
            for server in servers[:30]:
                label = (server.get("name") or server.get("location")
                         or server.get("country") or server.get("city")
                         or server.get("id") or "سرور")
                extra = " | ".join(str(server[k]) for k in
                                   ("country", "city", "status")
                                   if server.get(k) and
                                   str(server[k]) != str(label))
                lines.append(f"• {esc(label)}" +
                             (f" ({esc(extra)})" if extra else ""))
        else:
            lines.append("\n🖥 فهرست سرورها از API خوانده نشد.")
        self.tg.send_message(
            chat_id, "\n".join(lines),
            kb([[("🔄 تازه‌سازی", f"adm_panel_redox:{panel_id}")],
                [("🔙 پنل", f"adm_panel:{panel_id}"),
                 ("🏠 داشبورد", "admin")]]))

    def admin_panel_fields(self, chat_id, panel_id, page=0):
        edit = [(f"✏️ {label}", f"adm_panel_field:{panel_id}:{field_name}")
                for field_name, label, _ in self.PANEL_FIELDS]
        items, page, pages = paginate(edit, page, size=8)
        rows = [items[i:i + 2] for i in range(0, len(items), 2)]
        pager = pager_row(f"adm_panel_fields:{panel_id}", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 پنل", f"adm_panel:{panel_id}"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(chat_id, "✏️ کدام مشخصه ویرایش شود؟", kb(rows))

    def reconnect_panel(self, panel_id):
        """Test a panel now; on success record health and re-activate
        a panel that was inactive because it was broken. Returns
        (ok, Persian message)."""
        panel = self.panel_row(panel_id)
        if not panel:
            return False, "پنل پیدا نشد."
        self._drivers.pop(panel_id, None)
        try:
            ok, msg = self.driver_for(panel_id).test_connection()
        except Exception as e:
            ok, msg = False, str(e)
        credit = getattr(self._drivers.get(panel_id),
                         "last_credit_gb", None)
        if credit is not None:
            try:
                self.db.run(
                    "UPDATE panels SET last_credit_gb=? WHERE id=?",
                    (float(credit), panel_id))
            except Exception:
                pass
        # Persist auto-discovered PasarGuard group_ids so orders do
        # not depend on rediscovery after every restart.
        discovered = getattr(self._drivers.get(panel_id),
                             "_discovered_group_ids", None)
        if ok and discovered:
            try:
                opts = json.loads(panel["options"] or "{}")
                if not opts.get("group_ids"):
                    opts["group_ids"] = [int(i) for i in discovered]
                    self.db.run(
                        "UPDATE panels SET options=? WHERE id=?",
                        (json.dumps(opts), panel_id))
            except Exception:
                pass
        if credit is not None and (
                (panel["type"] or "").lower() == "redox" or
                self._cpw_is_custom_panel(panel)):
            self.check_low_credit(panel, credit)
        was_ok = panel["last_health_ok"]
        if ok and was_ok is not None and not was_ok:
            self.log_panel_event(panel, True, msg)
        elif not ok and was_ok:
            self.log_panel_event(panel, False, msg)
        was_broken_inactive = (not panel["active"]) and \
            panel["last_health_ok"] is not None and \
            not panel["last_health_ok"]
        if ok and was_broken_inactive:
            self.db.run(
                "UPDATE panels SET last_health=?, last_health_ok=1, "
                "active=1 WHERE id=?", (now_ts(), panel_id))
            return True, f"اتصال برقرار شد و پنل فعال شد. {msg}"
        self.db.run(
            "UPDATE panels SET last_health=?, last_health_ok=? WHERE id=?",
            (now_ts(), 1 if ok else 0, panel_id))
        return ok, msg

    def update_panel_field(self, actor, panel_id, field_name, raw):
        """Validate + save one panel field. Returns (ok, message).
        Secret values are never audited/echoed."""
        panel = self.panel_row(panel_id)
        if not panel:
            return False, "پنل پیدا نشد."
        value = str(raw if raw is not None else "").strip()
        if value == "-":
            value = ""
        opts = json.loads(panel["options"] or "{}")
        try:
            if field_name in ("name", "type", "base_url", "username",
                              "password", "token", "api_key", "cred_ref"):
                if field_name == "type":
                    canonical = self.normalize_panel_type(value)
                    if not canonical:
                        return False, ("نوع پنل معتبر نیست. یکی از این‌ها را "
                                       "بفرستید:\n" +
                                       panel_drivers.panel_type_choices_text())
                    value = canonical
                if field_name in ("token", "api_key") and value:
                    if (panel["type"] or "").lower() == "redox":
                        value, key_error = \
                            panel_drivers.clean_redox_api_key(value)
                        if key_error:
                            return False, key_error
                    else:
                        value = panel_drivers.clean_secret_input(
                            value, strip_internal=True)
                if field_name == "password" and value:
                    value = panel_drivers.clean_secret_input(value)
                if field_name == "username" and value:
                    value = panel_drivers.clean_secret_input(value)
                if field_name == "base_url":
                    if (panel["type"] or "").lower() == "redox":
                        # Empty/shop-domain/host-only all mean the
                        # default Seller API base.
                        value = panel_drivers.RedoxDriver._normalize_base(
                            value)
                    elif value and (panel["type"] or "").lower() in \
                            ("pasarguard", "marzban", "marzneshin"):
                        value = panel_drivers.\
                            normalize_marzban_family_base_url(value)
                    elif value:
                        value = panel_drivers.normalize_panel_base_url(
                            value)
                    if value and not (
                            (panel["type"] or "").lower() == "redox" and
                            value == panel_drivers.RedoxDriver.DEFAULT_BASE):
                        panel_drivers.assert_public_url(
                            value, allow_lan=bool(panel["allow_lan"]))
                if field_name == "name" and not value:
                    return False, "نام پنل نمی‌تواند خالی باشد."
                self.db.run(f"UPDATE panels SET {field_name}=? WHERE id=?",
                            (value, panel_id))
                if field_name == "type" and value == "redox":
                    self.db.run(
                        "UPDATE panels SET base_url=?, cred_ref='REDOX' "
                        "WHERE id=?",
                        (panel_drivers.RedoxDriver._normalize_base(
                            panel["base_url"] or ""), panel_id))
            elif field_name == "group_ids":
                ids = [int(x) for x in re.split(r"[,\s]+", value) if x]
                opts["group_ids"] = ids
                self.db.run("UPDATE panels SET options=? WHERE id=?",
                            (json.dumps(opts), panel_id))
            elif field_name in ("group_name", "ca_file"):
                opts[field_name] = value
                self.db.run("UPDATE panels SET options=? WHERE id=?",
                            (json.dumps(opts), panel_id))
            elif field_name == "expire_format":
                if value and value not in ("unix", "iso", "ms"):
                    return False, "قالب انقضا: unix یا iso یا ms"
                opts["expire_format"] = value or "unix"
                self.db.run("UPDATE panels SET options=? WHERE id=?",
                            (json.dumps(opts), panel_id))
            elif field_name in ("test_gb", "test_days", "usd_coefficient"):
                opts[field_name] = int(value) if field_name == "test_days" \
                    else float(value)
                self.db.run("UPDATE panels SET options=? WHERE id=?",
                            (json.dumps(opts), panel_id))
            elif field_name in ("recipe", "options"):
                parsed = json.loads(value or "{}")
                if not isinstance(parsed, dict):
                    return False, "JSON باید یک آبجکت باشد."
                if field_name == "recipe" and parsed:
                    problems = panel_drivers.validate_recipe(
                        parsed, require_base=False)
                    if problems:
                        return False, "دستور نامعتبر: " + "; ".join(problems)
                self.db.run(f"UPDATE panels SET {field_name}=? WHERE id=?",
                            (json.dumps(parsed), panel_id))
            else:
                return False, "فیلد نامعتبر."
        except (ValueError, panel_drivers.PanelError) as e:
            return False, str(e)
        self._drivers.pop(panel_id, None)
        secret = field_name in ("password", "token", "api_key")
        self.db.audit(actor, "panel_field_change",
                      f"panel={panel_id} {field_name}" + ("" if secret
                                                          else f"={value}"[:160]))
        # Connection-relevant edits re-test immediately (reconnect
        # flow): fixing a key/base must not need a second hunt for
        # the test button, and a broken-inactive panel reactivates
        # itself once it answers again.
        if field_name in ("type", "base_url", "username", "password",
                          "token", "api_key", "recipe", "options",
                          "cred_ref"):
            ok, msg = self.reconnect_panel(panel_id)
            return True, ("ذخیره شد. تست اتصال: " +
                          (f"✅ {msg}" if ok else f"🚨 {msg}"))
        return True, "ذخیره شد."

    def delete_panel(self, actor, panel_id):
        panel = self.panel_row(panel_id)
        if not panel:
            return False, "پنل پیدا نشد."
        services = self.db.one(
            "SELECT COUNT(*) c FROM services WHERE panel_id=?", (panel_id,))["c"]
        if services:
            return False, (f"این پنل {services} سرویس دارد و حذف نمی‌شود؛ "
                           "ابتدا سرویس‌ها را منتقل/حذف کنید.")
        self.db.run("UPDATE plans SET active=0 WHERE panel_id=?", (panel_id,))
        self.db.run("DELETE FROM panels WHERE id=?", (panel_id,))
        self._drivers.pop(panel_id, None)
        self.db.audit(actor, "panel_deleted", f"panel={panel_id} {panel['name']}")
        return True, "پنل حذف شد و پلن‌هایش غیرفعال شدند."

    # -- custom panel wizard (پنل سفارشی / API دلخواه) -------------------
    # Any panel API can be added from the admin panel: preset or blank
    # -> name/base -> auth (+secret, message deleted) -> endpoints
    # (method/path/body, key=value or JSON) -> response mapping with a
    # redacted live sample + auto-suggested fields -> test -> save.
    # The draft (incl. freshly typed secrets) lives encrypted in
    # users.state_data via _wizard_enc, exactly like the panel-add
    # flow; secrets are stored only in the panels credential columns,
    # masked in every screen, and never audited/logged.
    CPW_SECRET_STEPS = ("secret", "secret_user", "secret_pass")

    def _cpw_new_draft(self, step="preset"):
        return {"step": step, "panel_id": None, "ptype": "custom",
                "name": "", "base_url": "", "allow_lan": False,
                "preset": "", "recipe": {"version": 2, "base_url": "",
                                         "auth": {"type": "bearer",
                                                  "secret_ref": "TOKEN"},
                                         "endpoints": {}, "response": {},
                                         "units": {}},
                "secrets": {}, "secrets_set": [], "ep": "", "map_field": "",
                "sample": None, "suggestions": {}, "suggestion_values": {},
                "test_ok": None, "test_msg": "", "return_step": "",
                "warnings": []}

    def _cpw_save_state(self, tg_id, draft):
        self.db.set_state(tg_id, "adm_cpw",
                          {"step": draft.get("step", ""),
                           "wiz_enc": self._wizard_enc(draft)})

    def _cpw_load(self, tg_id):
        user = self.db.one("SELECT * FROM users WHERE tg_id=?", (tg_id,))
        if not user or user["state"] != "adm_cpw":
            return None
        draft = self._wizard_dec(self.db.state_data(user).get("wiz_enc"))
        return draft or None

    def _cpw_recipe(self, draft):
        recipe = panel_drivers.normalize_recipe(draft.get("recipe") or {})
        recipe["base_url"] = draft.get("base_url") or ""
        recipe["allow_lan"] = bool(draft.get("allow_lan"))
        if draft.get("preset"):
            recipe["preset"] = draft["preset"]
        draft["recipe"] = recipe
        return recipe

    def _cpw_credentials(self, draft):
        creds = {"USERNAME": "", "PASSWORD": "", "TOKEN": "",
                 "API_KEY": ""}
        if draft.get("panel_id"):
            panel = self.panel_row(draft["panel_id"])
            if panel:
                for kind, col in (("USERNAME", "username"),
                                  ("PASSWORD", "password"),
                                  ("TOKEN", "token"),
                                  ("API_KEY", "api_key")):
                    creds[kind] = panel[col] or ""
        for kind in draft.get("secrets_set") or []:
            creds[kind] = (draft.get("secrets") or {}).get(kind, "")
        return creds

    def _cpw_driver(self, draft):
        recipe = self._cpw_recipe(draft)
        cfg = panel_drivers.PanelConfig(
            type="custom", name=draft.get("name") or "پنل سفارشی",
            base_url=draft.get("base_url") or "", cred_ref="MAIN",
            options={}, recipe=recipe,
            allow_lan=bool(draft.get("allow_lan")),
            credentials=self._cpw_credentials(draft))
        return panel_drivers.CustomPanelDriver(cfg, transport=self.transport)

    def _cpw_secret_kind(self, draft):
        auth = (draft.get("recipe") or {}).get("auth") or {}
        kind = auth.get("type", "none")
        if kind == "bearer":
            return "TOKEN"
        if kind in ("api_key", "query"):
            return "API_KEY"
        return ""

    def _cpw_after_auth(self, draft):
        auth = (draft.get("recipe") or {}).get("auth") or {}
        kind = auth.get("type", "none")
        if kind in ("api_key", "query", "login"):
            return "auth_detail"
        if kind in ("bearer",):
            return "secret"
        if kind == "basic":
            return "secret_user"
        return self._cpw_section_done(draft, "endpoints")

    def _cpw_section_done(self, draft, default_next):
        if draft.get("return_step") == "summary":
            draft["return_step"] = ""
            return "summary"
        return default_next

    def _cpw_nav(self, draft, back_step=None, extra_rows=None):
        rows = list(extra_rows or [])
        nav = []
        if back_step:
            nav.append(("🔙 قبلی", f"adm_cpw:goto:{back_step}"))
        nav.append(("❌ لغو", "adm_cpw:cancel"))
        rows.append(nav)
        return kb(rows)

    def _cpw_show(self, chat_id, tg_id, draft, notice=""):
        self._cpw_recipe(draft)
        self._cpw_save_state(tg_id, draft)
        step = draft.get("step") or "preset"
        recipe = draft["recipe"]
        auth = recipe.get("auth") or {}
        head = "🧩 <b>پنل سفارشی (API دلخواه)</b>"
        if draft.get("name"):
            head += f" — {esc(draft['name'])}"
        prefix = (notice + "\n\n") if notice else ""
        send = lambda text, markup: self.tg.send_message(
            chat_id, prefix + text, markup)

        if step == "preset":
            rows = []
            items = [(preset["label"], f"adm_cpw:preset:{key}")
                     for key, preset in panel_drivers.CUSTOM_PRESETS.items()]
            rows += [items[i:i + 2] for i in range(0, len(items), 2)]
            rows.append([("🛠 از صفر (دستی)", "adm_cpw:preset:blank"),
                         ("📥 وارد کردن دستور JSON", "adm_cpw:goto:import")])
            send(f"{head}\nهر API از هر پنلی را همین‌جا اضافه کنید؛ "
                 "بدون فایل و بدون کدنویسی. اول قالب شروع را انتخاب "
                 "کنید (بعداً همه‌چیز قابل ویرایش است):",
                 self._cpw_nav(draft, extra_rows=rows))
            return
        if step == "import":
            send(f"{head}\nدستور JSON پنل را بچسبانید یا فایل .json آن را "
                 "بفرستید. کلید/رمز داخل فایل ذخیره نمی‌شود؛ در قدم "
                 "بعد داخل ربات واردش می‌کنید.",
                 self._cpw_nav(draft, "preset"))
            return
        if step == "name":
            rows = []
            if draft.get("name"):
                rows.append([(f"✅ همین نام: {draft['name'][:30]}",
                              "adm_cpw:keep")])
            send(f"{head}\nنام پنل را بفرستید (مثلاً: پنل فروش من):",
                 self._cpw_nav(draft, "preset", rows))
            return
        if step == "base":
            rows = []
            if draft.get("base_url"):
                rows.append([("✅ همین آدرس", "adm_cpw:keep")])
            send(f"{head}\nآدرس پایه API پنل را بفرستید، مثال:\n"
                 f"<code>https://panel.example.com</code>\n"
                 f"بدون https هم می‌شود؛ خودم کاملش می‌کنم."
                 + (f"\nفعلی: <code>{esc(draft['base_url'])}</code>"
                    if draft.get("base_url") else ""),
                 self._cpw_nav(draft, "name", rows))
            return
        if step == "lan_warn":
            send(f"{head}\n⚠️ این آدرس به شبکه محلی/داخلی اشاره می‌کند:\n"
                 f"<code>{esc(draft.get('base_url'))}</code>\n"
                 "برای امنیت، آدرس‌های داخلی به‌صورت پیش‌فرض مسدودند. "
                 "فقط اگر پنل واقعاً روی LAN خودتان است اجازه بدهید.",
                 kb([[("🔓 اجازه LAN برای این پنل", "adm_cpw:lan:1")],
                     [("✏️ آدرس دیگر", "adm_cpw:goto:base"),
                      ("❌ لغو", "adm_cpw:cancel")]]))
            return
        if step == "auth":
            rows = []
            items = []
            for kind, label in panel_drivers.AUTH_TYPES_FA.items():
                mark = "✅ " if auth.get("type") == kind else ""
                items.append((mark + label, f"adm_cpw:auth:{kind}"))
            rows += [items[i:i + 2] for i in range(0, len(items), 2)]
            send(f"{head}\nپنل چطور احراز هویت می‌کند؟ (از مستندات API "
                 "پنلتان؛ اگر کلید API دارید معمولاً Bearer یا هدر است)",
                 self._cpw_nav(draft, "base", rows))
            return
        if step == "auth_detail":
            kind = auth.get("type")
            if kind == "api_key":
                text = ("نام هدر کلید API را بفرستید، مثال: "
                        "<code>X-API-Key</code>\n"
                        f"فعلی: <code>{esc(auth.get('header', 'X-API-Key'))}</code>")
            elif kind == "query":
                text = ("نام پارامتر کلید در آدرس را بفرستید، مثال: "
                        "<code>api_key</code> (یعنی ?api_key=...)\n"
                        f"فعلی: <code>{esc(auth.get('param', 'api_key'))}</code>")
            else:
                text = ("مسیر لاگین پنل را بفرستید، مثال: "
                        "<code>/api/login</code>\n"
                        f"فعلی: <code>{esc(auth.get('path', '/api/login'))}</code>")
            rows = [[("✅ همین مقدار", "adm_cpw:keep")]]
            send(f"{head}\n{text}", self._cpw_nav(draft, "auth", rows))
            return
        if step == "auth_detail2":
            send(f"{head}\nتوکن در پاسخ لاگین کجاست؟ مسیر JSON را "
                 "بفرستید، مثال: <code>data.token</code>\n"
                 f"فعلی: <code>{esc(auth.get('token_path', 'data.token'))}</code>",
                 self._cpw_nav(draft, "auth_detail",
                               [[("✅ همین مقدار", "adm_cpw:keep")]]))
            return
        if step in self.CPW_SECRET_STEPS:
            creds = self._cpw_credentials(draft)
            if step == "secret_user":
                label, current = "نام کاربری پنل", creds["USERNAME"]
            elif step == "secret_pass":
                label, current = "رمز عبور پنل", creds["PASSWORD"]
            else:
                kind = self._cpw_secret_kind(draft)
                label = ("توکن Bearer" if kind == "TOKEN"
                         else "کلید API")
                current = creds.get(kind, "")
            rows = []
            if draft.get("panel_id") and current:
                rows.append([("✅ بدون تغییر بماند", "adm_cpw:keep")])
            send(f"{head}\n{label} را بفرستید.\n"
                 f"🔒 پیام شما بلافاصله بعد از خواندن حذف می‌شود؛ مقدار "
                 f"ماسک‌شده ذخیره می‌شود و هیچ‌جا نمایش داده نمی‌شود."
                 + (f"\nفعلی: {mask_secret(current)}" if current else ""),
                 self._cpw_nav(draft, "auth", rows))
            return
        if step == "endpoints":
            endpoints = recipe.get("endpoints") or {}
            lines = [head, "اندپوینت‌ها را یکی‌یکی بررسی کنید؛ فقط "
                     "«ساخت کانفیگ» اجباری است، بقیه قابل رد کردن‌اند:"]
            rows = []
            for action, label, required, _m, _p in \
                    panel_drivers.ENDPOINT_ACTIONS:
                spec = endpoints.get(action) or (
                    endpoints.get("modify") if action == "renew" else None)
                if spec:
                    lines.append(
                        f"✅ {label}: <code>{esc(spec.get('method', 'GET'))} "
                        f"{esc(spec.get('path', ''))}</code>")
                    btn = f"✅ {label}"
                else:
                    lines.append(f"⏭ {label}: تعریف نشده"
                                 + (" (اجباری!)" if required else ""))
                    btn = f"➕ {label}"
                rows.append([(btn, f"adm_cpw:ep:{action}")])
            rows.append([("➡️ ادامه: نگاشت پاسخ", "adm_cpw:endpoints_done")])
            send("\n".join(lines), self._cpw_nav(draft, "auth", rows))
            return
        if step == "endpoint":
            action = draft.get("ep") or "create"
            label = panel_drivers.ENDPOINT_LABELS_FA.get(action, action)
            spec = (recipe.get("endpoints") or {}).get(action) or {}
            body = spec.get("body")
            body_lines = panel_drivers.body_to_kv(body) \
                if isinstance(body, dict) else \
                ([str(body)] if body else [])
            lines = [head, f"🔌 <b>{label}</b>",
                     f"روش: <code>{esc(spec.get('method', 'GET'))}</code> | "
                     f"مسیر: <code>{esc(spec.get('path', '—'))}</code>"]
            if body_lines:
                lines.append("بدنه:\n<code>" +
                             esc("\n".join(body_lines)) + "</code>")
            else:
                lines.append("بدنه: ندارد")
            lines.append("جای‌نگهدارها: <code>{username} {id} {label} "
                         "{gb} {days} {note} {devices} "
                         "{data_limit_bytes} {expire_ts}</code>")
            methods = [(("✅ " if spec.get("method", "GET") == m else "") + m,
                        f"adm_cpw:ep_method:{m}")
                       for m in ("GET", "POST", "PUT", "DELETE")]
            rows = [methods[:2], methods[2:],
                    [("✏️ مسیر", "adm_cpw:ep_path_edit"),
                     ("✏️ بدنه (کلید=مقدار)", "adm_cpw:ep_body_kv")],
                    [("✏️ بدنه JSON", "adm_cpw:ep_body_json"),
                     ("🧹 بدون بدنه", "adm_cpw:ep_body_none")],
                    [("♻️ بدنه پیش‌فرض", "adm_cpw:ep_body_preset"),
                     ("✅ تأیید و بعدی", "adm_cpw:ep_ok")]]
            if action != "create":
                rows.append([("⏭ رد کردن این اندپوینت", "adm_cpw:ep_skip")])
            send("\n".join(lines), self._cpw_nav(draft, "endpoints", rows))
            return
        if step == "ep_path":
            action = draft.get("ep") or "create"
            spec = (recipe.get("endpoints") or {}).get(action) or {}
            send(f"{head}\nمسیر «{panel_drivers.ENDPOINT_LABELS_FA.get(action, action)}» "
                 f"را بفرستید، مثال:\n<code>/api/users/{{username}}</code>\n"
                 f"فعلی: <code>{esc(spec.get('path', ''))}</code>",
                 self._cpw_nav(draft, "endpoint"))
            return
        if step in ("ep_body_kv", "ep_body_json"):
            action = draft.get("ep") or "create"
            spec = (recipe.get("endpoints") or {}).get(action) or {}
            if step == "ep_body_kv":
                current = "\n".join(panel_drivers.body_to_kv(
                    spec.get("body"))) if isinstance(
                        spec.get("body"), dict) else ""
                text = ("بدنه را خط‌به‌خط «کلید=مقدار» بفرستید؛ خودم "
                        "JSON می‌سازم. مثال:\n<code>username={username}\n"
                        "data_limit={data_limit_bytes}\n"
                        "expire={expire_ts}\nnote={note}</code>\n"
                        "عدد و true/false خودکار شناخته می‌شوند؛ "
                        "کلید نقطه‌دار یعنی تودرتو (limits.gb={gb}).")
            else:
                current = json.dumps(spec.get("body"), ensure_ascii=False) \
                    if spec.get("body") is not None else ""
                text = ("بدنه JSON را بفرستید، مثال:\n<code>{\"username\": "
                        "\"{username}\", \"data_limit\": "
                        "\"{data_limit_bytes}\"}</code>")
            if current:
                text += f"\nفعلی:\n<code>{esc(current)}</code>"
            send(f"{head}\n{text}\nبرای بدون بدنه: -",
                 self._cpw_nav(draft, "endpoint"))
            return
        if step == "mapping":
            response = recipe.get("response") or {}
            units = recipe.get("units") or {}
            lines = [head, "نگاشت پاسخ: هر فیلد در پاسخ JSON پنل "
                     "کجاست؟ (مسیر نقطه‌ای، مثال <code>data.0.link</code>)"]
            rows = [[("🧪 گرفتن نمونه از پنل", "adm_cpw:map_sample")]]
            if draft.get("sample") is not None:
                rows.append([("✨ پر کردن خودکار از نمونه",
                              "adm_cpw:map_autofill")])
            for field_name, label in panel_drivers.RESPONSE_FIELDS:
                path = response.get(field_name) or "—"
                unit = ""
                if field_name in ("used_traffic", "data_limit", "balance"):
                    unit = " (" + panel_drivers.UNIT_LABELS_FA.get(
                        units.get(field_name, "auto"), "خودکار") + ")"
                lines.append(f"• {label}: <code>{esc(path)}</code>{unit}")
                rows.append([(f"✏️ {label}", f"adm_cpw:map:{field_name}")])
            if draft.get("sample") is not None:
                lines.append("\n📄 نمونه پاسخ (اسرار ماسک شده):\n<code>" +
                             esc(panel_drivers.sample_preview_text(
                                 draft["sample"], limit=1200)) + "</code>")
            rows.append([("➡️ ادامه: تست اتصال", "adm_cpw:mapping_done")])
            send("\n".join(lines), self._cpw_nav(draft, "endpoints", rows))
            return
        if step == "map_field":
            field_name = draft.get("map_field") or "subscription_url"
            label = panel_drivers.RESPONSE_LABELS_FA.get(field_name,
                                                         field_name)
            response = recipe.get("response") or {}
            units = recipe.get("units") or {}
            lines = [head, f"فیلد «{label}» در پاسخ کجاست؟",
                     f"فعلی: <code>{esc(response.get(field_name) or '—')}</code>"]
            rows = []
            for idx, path in enumerate(
                    (draft.get("suggestions") or {}).get(field_name) or []):
                value = (draft.get("suggestion_values") or {}).get(
                    field_name, {}).get(path)
                shown = f" = {value}" if value is not None else ""
                rows.append([(f"💡 {path}{shown}"[:60],
                              f"adm_cpw:map_pick:{idx}")])
            if not rows:
                lines.append("پیشنهادی ندارم؛ اول از صفحه نگاشت «گرفتن "
                             "نمونه از پنل» را بزنید یا مسیر را دستی "
                             "بنویسید.")
            rows.append([("✏️ نوشتن دستی مسیر", "adm_cpw:map_manual"),
                         ("🧹 پاک کردن", "adm_cpw:map_clear")])
            if field_name in ("used_traffic", "data_limit", "balance"):
                current_unit = units.get(field_name, "auto")
                unit_btns = [
                    (("✅ " if current_unit == unit else "") +
                     panel_drivers.UNIT_LABELS_FA[unit],
                     f"adm_cpw:unit:{unit}")
                    for unit in ("bytes", "mb", "gb", "auto")]
                rows += [unit_btns[:2], unit_btns[2:]]
                lines.append("واحد این فیلد در پاسخ پنل چیست؟")
            send("\n".join(lines), self._cpw_nav(draft, "mapping", rows))
            return
        if step == "map_text":
            field_name = draft.get("map_field") or "subscription_url"
            label = panel_drivers.RESPONSE_LABELS_FA.get(field_name,
                                                         field_name)
            send(f"{head}\nمسیر JSON فیلد «{label}» را بفرستید، مثال: "
                 f"<code>data.subscription_url</code> یا "
                 f"<code>data.0.link</code>\nبرای پاک کردن: -",
                 self._cpw_nav(draft, "map_field"))
            return
        if step == "unit_confirm":
            field_name = draft.get("map_field") or "used_traffic"
            label = panel_drivers.RESPONSE_LABELS_FA.get(field_name,
                                                         field_name)
            path = (recipe.get("response") or {}).get(field_name, "")
            value = (draft.get("suggestion_values") or {}).get(
                field_name, {}).get(path)
            detected = panel_drivers.guess_unit(path, value)
            lines = [head,
                     f"واحد «{label}» را تأیید کنید. مقدار نمونه: "
                     f"<code>{esc(value)}</code> در مسیر "
                     f"<code>{esc(path)}</code>",
                     f"حدس خودکار: {panel_drivers.UNIT_LABELS_FA[detected]}"]
            rows = []
            for unit in ("bytes", "kb", "mb", "gb", "auto"):
                converted = panel_drivers.convert_to_bytes(
                    value, unit, path) / GB
                mark = "💡 " if unit == detected else ""
                rows.append([(f"{mark}{panel_drivers.UNIT_LABELS_FA[unit]}"
                              f" (= {converted:g} گیگ)",
                              f"adm_cpw:unit:{unit}")])
            send("\n".join(lines), self._cpw_nav(draft, "mapping", rows))
            return
        if step == "test":
            lines = [head, "🧪 تست اتصال فقط اندپوینت تست/موجودی را "
                     "صدا می‌زند و چیزی نمی‌سازد."]
            if draft.get("test_msg"):
                lines.append(("✅ " if draft.get("test_ok") else "🚨 ") +
                             esc(draft["test_msg"]))
            rows = [[("🧪 تست اتصال", "adm_cpw:test_run")],
                    [("⚠️ تست ساخت+حذف کانفیگ", "adm_cpw:live_test")],
                    [("➡️ ادامه: خلاصه و ذخیره", "adm_cpw:goto:summary")],
                    [("✏️ اندپوینت‌ها", "adm_cpw:goto:endpoints"),
                     ("✏️ نگاشت پاسخ", "adm_cpw:goto:mapping")]]
            send("\n".join(lines), self._cpw_nav(draft, "mapping", rows))
            return
        if step == "live_confirm":
            send(f"{head}\n⚠️ این تست یک کانفیگ واقعی ۱ گیگ/۱ روزه روی "
                 "پنل می‌سازد و بعد حذفش می‌کند؛ ممکن است از اعتبار "
                 "پنل کم شود. ادامه می‌دهید؟",
                 kb([[("⚠️ بله، بساز و حذف کن", "adm_cpw:live_confirm")],
                     [("🔙 برگشت", "adm_cpw:goto:test"),
                      ("❌ لغو", "adm_cpw:cancel")]]))
            return
        # summary (default)
        draft["step"] = "summary"
        self._cpw_save_state(tg_id, draft)
        endpoints = recipe.get("endpoints") or {}
        response = recipe.get("response") or {}
        creds = self._cpw_credentials(draft)
        secret_kind = self._cpw_secret_kind(draft)
        secret_shown = mask_secret(creds.get(secret_kind, "")) \
            if secret_kind else (
                mask_secret(creds["PASSWORD"])
                if auth.get("type") in ("basic", "login") else "—")
        lines = [head, "📋 <b>خلاصه پنل</b>",
                 f"نام: {esc(draft.get('name') or '—')}",
                 f"آدرس: <code>{esc(draft.get('base_url') or '—')}</code>"
                 + (" (LAN مجاز)" if draft.get("allow_lan") else ""),
                 f"احراز هویت: {panel_drivers.AUTH_TYPES_FA.get(auth.get('type'), auth.get('type'))}"
                 f" | راز: {secret_shown}",
                 "اندپوینت‌ها: " + ("، ".join(
                     panel_drivers.ENDPOINT_LABELS_FA.get(a, a)
                     for a in endpoints) or "—"),
                 "نگاشت: " + ("، ".join(
                     f"{panel_drivers.RESPONSE_LABELS_FA.get(k, k)}="
                     f"{v}" for k, v in response.items() if v) or "—")]
        if draft.get("warnings"):
            lines += ["⚠️ " + esc(w) for w in draft["warnings"]]
        if draft.get("test_msg"):
            lines.append("آخرین تست: " +
                         ("✅ " if draft.get("test_ok") else "🚨 ") +
                         esc(draft["test_msg"]))
        problems = panel_drivers.validate_recipe(recipe)
        if problems:
            lines.append("⚠️ هنوز کامل نیست: " + "؛ ".join(problems))
        rows = [[("💾 ذخیره پنل", "adm_cpw:save", "success")],
                [("✏️ نام/آدرس", "adm_cpw:goto:name"),
                 ("✏️ احراز هویت/راز", "adm_cpw:goto:auth")],
                [("✏️ اندپوینت‌ها", "adm_cpw:goto:endpoints"),
                 ("✏️ نگاشت پاسخ", "adm_cpw:goto:mapping")],
                [("🧪 تست اتصال", "adm_cpw:test_run")]]
        send("\n".join(lines), self._cpw_nav(draft, "test", rows))

    def _cpw_start(self, chat_id, tg_id, draft, notice=""):
        self._cpw_show(chat_id, tg_id, draft, notice)

    def _cpw_edit_draft(self, panel):
        recipe = panel_drivers.normalize_recipe(
            json.loads(panel["recipe"] or "{}"))
        if not recipe.get("base_url"):
            recipe["base_url"] = panel["base_url"] or ""
        draft = self._cpw_new_draft("summary")
        draft.update({"panel_id": panel["id"], "ptype": panel["type"],
                      "name": panel["name"],
                      "base_url": panel["base_url"] or
                      recipe.get("base_url") or "",
                      "allow_lan": bool(panel["allow_lan"]),
                      "preset": recipe.get("preset", ""),
                      "recipe": recipe,
                      "test_ok": bool(panel["last_health_ok"])
                      if panel["last_health_ok"] is not None else None})
        return draft

    def _cpw_is_custom_panel(self, panel):
        return panel and (panel["type"] or "").lower() in (
            {"custom"} | panel_drivers.RECIPE_PANEL_TYPES)

    def _cpw_run_test(self, draft):
        try:
            ok, msg = self._cpw_driver(draft).test_connection()
        except Exception as e:
            ok, msg = False, str(e)
        draft["test_ok"], draft["test_msg"] = ok, msg
        return ok, msg

    def _cpw_save(self, chat_id, tg_id, draft):
        recipe = self._cpw_recipe(draft)
        problems = panel_drivers.validate_recipe(recipe)
        if problems:
            draft["step"] = "summary"
            return self._cpw_show(
                chat_id, tg_id, draft,
                "⚠️ ذخیره نشد: " + "؛ ".join(problems))
        try:
            panel_drivers.assert_public_url(
                draft["base_url"], allow_lan=bool(draft.get("allow_lan")))
        except panel_drivers.PanelError as e:
            draft["step"] = "base"
            return self._cpw_show(chat_id, tg_id, draft, f"⚠️ {esc(e)}")
        creds = self._cpw_credentials(draft)
        keep = {"bearer": ("TOKEN",), "api_key": ("API_KEY",),
                "query": ("API_KEY",),
                "basic": ("USERNAME", "PASSWORD"),
                "login": ("USERNAME", "PASSWORD"),
                "none": ()}.get(
                    (recipe.get("auth") or {}).get("type", "none"), ())
        creds = {kind: (value if kind in keep else "")
                 for kind, value in creds.items()}
        recipe_json = json.dumps(recipe, ensure_ascii=False)
        if draft.get("panel_id"):
            panel_id = draft["panel_id"]
            self.db.run(
                "UPDATE panels SET name=?, base_url=?, recipe=?, "
                "username=?, password=?, token=?, api_key=?, allow_lan=? "
                "WHERE id=?",
                (draft["name"], draft["base_url"], recipe_json,
                 creds["USERNAME"], creds["PASSWORD"], creds["TOKEN"],
                 creds["API_KEY"], 1 if draft.get("allow_lan") else 0,
                 panel_id))
            action = "panel_custom_edit"
        else:
            cur = self.db.run(
                "INSERT INTO panels(name,type,base_url,cred_ref,options,"
                "recipe,username,password,token,api_key,allow_lan,active,"
                "created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (draft["name"], "custom", draft["base_url"], "MAIN", "{}",
                 recipe_json, creds["USERNAME"], creds["PASSWORD"],
                 creds["TOKEN"], creds["API_KEY"],
                 1 if draft.get("allow_lan") else 0, 0, now_ts()))
            panel_id = cur.lastrowid
            action = "panel_custom_add"
        self._drivers.pop(panel_id, None)
        self.db.audit(tg_id, action,
                      f"panel={panel_id} preset={draft.get('preset', '')}")
        # Final test decides activation, exactly like built-in panels:
        # a broken panel stays inactive/blocked until a test passes.
        panel = self.panel_row(panel_id)
        was_active = bool(panel["active"]) if panel else False
        try:
            ok, msg = self.driver_for(panel_id).test_connection()
        except Exception as e:
            ok, msg = False, str(e)
        credit = getattr(self._drivers.get(panel_id), "last_credit_gb",
                         None)
        if credit is not None:
            try:
                self.db.run("UPDATE panels SET last_credit_gb=? WHERE id=?",
                            (float(credit), panel_id))
            except Exception:
                pass
        active = 1 if ok else (1 if was_active and draft.get("panel_id")
                               else 0)
        self.db.run(
            "UPDATE panels SET last_health=?, last_health_ok=?, active=? "
            "WHERE id=?", (now_ts(), 1 if ok else 0, active, panel_id))
        self.db.set_state(tg_id, "")
        if ok:
            self.tg.send_message(
                chat_id, "✅ پنل سفارشی ذخیره و فعال شد. تست اتصال: "
                f"✅ {esc(msg)}\nحالا می‌توانید برایش پلن بسازید یا در "
                "حجم دلخواه انتخابش کنید.")
        else:
            self.tg.send_message(
                chat_id, "⚠️ پنل ذخیره شد ولی اتصال برقرار نشد و فروش "
                f"پلن‌هایش متوقف است:\n🚨 {esc(msg)}\nاز «🧩 ویرایش با "
                "ویزارد API» اصلاحش کنید؛ با اولین تست موفق خودکار "
                "فعال می‌شود.")
        return self.admin_panel_detail(chat_id, panel_id)

    def _cpw_callback(self, chat_id, user, action, parts):
        tg_id = user["tg_id"]
        verb = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        # Entry points (no draft needed).
        if verb == "start":
            return self._cpw_start(chat_id, tg_id, self._cpw_new_draft())
        if verb == "import":
            return self._cpw_start(chat_id, tg_id,
                                   self._cpw_new_draft("import"))
        if verb in ("edit", "export", "dup", "live", "live_confirm"):
            panel = self.panel_row(int(arg)) if arg.isdigit() else None
            if not self._cpw_is_custom_panel(panel):
                self.tg.send_message(chat_id, "این پنل سفارشی نیست.")
                return self.admin_panels(chat_id)
            if verb == "edit":
                return self._cpw_start(chat_id, tg_id,
                                       self._cpw_edit_draft(panel))
            if verb == "export":
                exported = panel_drivers.export_recipe(
                    json.loads(panel["recipe"] or "{}"),
                    name=panel["name"], base_url=panel["base_url"] or "")
                self.tg.send_document_bytes(
                    chat_id, f"custom-panel-{panel['id']}.json",
                    json.dumps(exported, ensure_ascii=False,
                               indent=2).encode(),
                    caption="📤 دستور پنل سفارشی (بدون هیچ کلید/رمزی؛ "
                            "برای وارد کردن در ربات دیگر از «📥 وارد "
                            "کردن دستور JSON» استفاده کنید).")
                self.db.audit(tg_id, "panel_custom_export",
                              f"panel={panel['id']}")
                return
            if verb == "dup":
                cur = self.db.run(
                    "INSERT INTO panels(name,type,base_url,cred_ref,"
                    "options,recipe,username,password,token,api_key,"
                    "allow_lan,active,created_at) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (panel["name"] + " (کپی)", panel["type"],
                     panel["base_url"], panel["cred_ref"] or "MAIN",
                     panel["options"] or "{}", panel["recipe"] or "{}",
                     panel["username"] or "", panel["password"] or "",
                     panel["token"] or "", panel["api_key"] or "",
                     panel["allow_lan"], 0, now_ts()))
                new_id = cur.lastrowid
                self.db.audit(tg_id, "panel_custom_duplicate",
                              f"panel={panel['id']} new={new_id}")
                ok, msg = self.reconnect_panel(new_id)
                self.tg.send_message(
                    chat_id, "📄 کپی پنل ساخته شد (با همان مشخصات و "
                    "رازها). تست اتصال: " +
                    (f"✅ {esc(msg)}" if ok else
                     f"🚨 {esc(msg)} — فعلاً غیرفعال است."))
                return self.admin_panel_detail(chat_id, new_id)
            if verb == "live":
                self.tg.send_message(
                    chat_id,
                    "⚠️ تست ساخت+حذف یک کانفیگ واقعی ۱ گیگ/۱ روزه روی "
                    "پنل می‌سازد و بعد حذفش می‌کند؛ ممکن است از اعتبار "
                    "پنل کم شود. ادامه می‌دهید؟",
                    kb([[("⚠️ بله، بساز و حذف کن",
                          f"adm_cpw:live_confirm:{panel['id']}")],
                        [("🔙 پنل", f"adm_panel:{panel['id']}")]]))
                return
            # live_confirm for a saved panel
            try:
                _ok, msg = self.driver_for(panel["id"]).create_delete_test()
                self.tg.send_message(chat_id, f"✅ {esc(msg)}",
                                     kb([[("🔙 پنل",
                                           f"adm_panel:{panel['id']}")]]))
            except Exception as e:
                self.tg.send_message(
                    chat_id, f"🚨 تست ساخت+حذف ناموفق بود:\n{esc(e)}",
                    kb([[("🔙 پنل", f"adm_panel:{panel['id']}")]]))
            return
        draft = self._cpw_load(tg_id)
        if draft is None:
            self.tg.send_message(
                chat_id, "این ویزارد منقضی شده است؛ دوباره شروع کنید.",
                kb([[("🧩 پنل سفارشی (API دلخواه)", "adm_cpw:start")],
                    [("🖥 پنل‌ها", "adm_panels")]]))
            return
        recipe = self._cpw_recipe(draft)
        notice = ""
        if verb == "cancel":
            self.db.set_state(tg_id, "")
            self.tg.send_message(chat_id, "ویزارد پنل سفارشی لغو شد؛ "
                                 "چیزی ذخیره نشد.")
            return self.admin_panels(chat_id)
        elif verb == "goto":
            if draft.get("step") == "summary" and arg in (
                    "name", "auth", "endpoints", "mapping"):
                # Section edit from the summary returns there when
                # the section finishes (edit-in-place).
                draft["return_step"] = "summary"
            draft["step"] = arg or "summary"
        elif verb == "preset":
            if arg == "blank":
                draft["preset"] = ""
                draft["recipe"] = {
                    "version": 2, "base_url": "",
                    "auth": {"type": "bearer", "secret_ref": "TOKEN"},
                    "endpoints": {"create": {
                        "method": "POST", "path": "/api/users",
                        "body": dict(panel_drivers
                                     .DEFAULT_ENDPOINT_BODIES["create"])}},
                    "response": {}, "units": {}}
            else:
                preset = panel_drivers.CUSTOM_PRESETS.get(arg)
                if not preset:
                    return self._cpw_show(chat_id, tg_id, draft)
                draft["preset"] = arg
                draft["recipe"] = panel_drivers.preset_recipe(arg)
                if not draft.get("name"):
                    draft["name"] = preset["label"]
                notice = "ℹ️ " + preset["note"]
            draft["step"] = "name"
        elif verb == "keep":
            step = draft.get("step")
            if step == "name" and not draft.get("name"):
                notice = "⚠️ اول نام پنل را بفرستید."
            elif step == "base" and not draft.get("base_url"):
                notice = "⚠️ اول آدرس پنل را بفرستید."
            elif step == "name":
                draft["step"] = self._cpw_section_done(draft, "base")
            elif step == "base":
                draft["step"] = self._cpw_section_done(draft, "auth")
            elif step == "auth_detail":
                auth = recipe.get("auth") or {}
                draft["step"] = "auth_detail2" \
                    if auth.get("type") == "login" else "secret"
            elif step == "auth_detail2":
                draft["step"] = "secret_user"
            elif step in self.CPW_SECRET_STEPS:
                if step == "secret_user":
                    draft["step"] = "secret_pass"
                else:
                    draft["step"] = self._cpw_section_done(
                        draft, "endpoints")
        elif verb == "lan":
            draft["allow_lan"] = arg == "1"
            draft["step"] = self._cpw_section_done(draft, "auth")
            notice = "🔓 اجازه LAN برای این پنل فعال شد."
        elif verb == "auth":
            if arg not in panel_drivers.AUTH_TYPES_FA:
                return self._cpw_show(chat_id, tg_id, draft)
            auth = {"type": arg}
            if arg == "bearer":
                auth["secret_ref"] = "TOKEN"
            elif arg == "api_key":
                auth.update({"header": "X-API-Key",
                             "secret_ref": "API_KEY"})
            elif arg == "query":
                auth.update({"param": "api_key", "secret_ref": "API_KEY"})
            elif arg == "login":
                auth.update({"path": "/api/login",
                             "token_path": "data.token"})
            recipe["auth"] = auth
            draft["recipe"] = recipe
            draft["step"] = self._cpw_after_auth(draft)
        elif verb == "ep":
            action = arg
            endpoints = recipe.setdefault("endpoints", {})
            if action not in endpoints:
                defaults = {a: (m, p) for a, _l, _r, m, p in
                            panel_drivers.ENDPOINT_ACTIONS}
                method, path = defaults.get(action, ("GET", "/api/users"))
                spec = {"method": method, "path": path}
                if action in panel_drivers.DEFAULT_ENDPOINT_BODIES:
                    spec["body"] = dict(
                        panel_drivers.DEFAULT_ENDPOINT_BODIES[action])
                endpoints[action] = spec
                draft["recipe"] = recipe
            draft["ep"] = action
            draft["step"] = "endpoint"
        elif verb == "ep_method":
            spec = (recipe.get("endpoints") or {}).get(draft.get("ep"))
            if spec is not None and arg in ("GET", "POST", "PUT",
                                            "PATCH", "DELETE"):
                spec["method"] = arg
                draft["recipe"] = recipe
            draft["step"] = "endpoint"
        elif verb == "ep_path_edit":
            draft["step"] = "ep_path"
        elif verb == "ep_body_kv":
            draft["step"] = "ep_body_kv"
        elif verb == "ep_body_json":
            draft["step"] = "ep_body_json"
        elif verb == "ep_body_none":
            spec = (recipe.get("endpoints") or {}).get(draft.get("ep"))
            if spec is not None:
                spec.pop("body", None)
                draft["recipe"] = recipe
            draft["step"] = "endpoint"
        elif verb == "ep_body_preset":
            spec = (recipe.get("endpoints") or {}).get(draft.get("ep"))
            if spec is not None:
                body = panel_drivers.DEFAULT_ENDPOINT_BODIES.get(
                    draft.get("ep"))
                if body:
                    spec["body"] = dict(body)
                else:
                    spec.pop("body", None)
                draft["recipe"] = recipe
            draft["step"] = "endpoint"
        elif verb in ("ep_ok", "ep_skip"):
            action = draft.get("ep") or "create"
            if verb == "ep_skip" and action != "create":
                (recipe.get("endpoints") or {}).pop(action, None)
                if action == "renew":
                    (recipe.get("endpoints") or {}).pop("modify", None)
                draft["recipe"] = recipe
            order = [a for a, *_ in panel_drivers.ENDPOINT_ACTIONS]
            idx = order.index(action) if action in order else -1
            if draft.get("return_step") == "summary" or \
                    idx + 1 >= len(order):
                draft["step"] = "endpoints"
            else:
                draft["ep"] = order[idx + 1]
                # Materialize the next endpoint with its default so
                # the guided flow shows something confirmable; the
                # admin can still skip it.
                endpoints = recipe.setdefault("endpoints", {})
                if draft["ep"] not in endpoints:
                    defaults = {a: (m, p) for a, _l, _r, m, p in
                                panel_drivers.ENDPOINT_ACTIONS}
                    method, path = defaults[draft["ep"]]
                    spec = {"method": method, "path": path}
                    if draft["ep"] in panel_drivers.DEFAULT_ENDPOINT_BODIES:
                        spec["body"] = dict(panel_drivers
                                            .DEFAULT_ENDPOINT_BODIES[
                                                draft["ep"]])
                    endpoints[draft["ep"]] = spec
                    draft["recipe"] = recipe
                draft["step"] = "endpoint"
        elif verb == "endpoints_done":
            if "create" not in (recipe.get("endpoints") or {}):
                notice = "⚠️ اندپوینت ساخت کانفیگ اجباری است."
                draft["step"] = "endpoints"
            else:
                draft["step"] = self._cpw_section_done(draft, "mapping")
        elif verb == "map":
            draft["map_field"] = arg
            draft["step"] = "map_field"
        elif verb == "map_manual":
            draft["step"] = "map_text"
        elif verb == "map_clear":
            (recipe.get("response") or {}).pop(draft.get("map_field"), None)
            draft["recipe"] = recipe
            draft["step"] = "mapping"
        elif verb == "map_pick":
            field_name = draft.get("map_field") or ""
            paths = (draft.get("suggestions") or {}).get(field_name) or []
            if arg.isdigit() and int(arg) < len(paths):
                path = paths[int(arg)]
                recipe.setdefault("response", {})[field_name] = path
                draft["recipe"] = recipe
                value = (draft.get("suggestion_values") or {}).get(
                    field_name, {}).get(path)
                if field_name in ("used_traffic", "data_limit",
                                  "balance") and \
                        panel_drivers.parse_number(value) is not None:
                    draft["step"] = "unit_confirm"
                else:
                    draft["step"] = "mapping"
            else:
                draft["step"] = "map_field"
        elif verb == "unit":
            field_name = draft.get("map_field") or ""
            if arg in panel_drivers.UNIT_LABELS_FA and field_name:
                recipe.setdefault("units", {})[field_name] = arg
                draft["recipe"] = recipe
            draft["step"] = "mapping"
        elif verb == "map_sample":
            notice = self._cpw_take_sample(draft)
            draft["step"] = "mapping"
        elif verb == "map_autofill":
            filled = []
            for field_name, paths in (draft.get("suggestions")
                                      or {}).items():
                response = recipe.setdefault("response", {})
                if paths and not response.get(field_name):
                    response[field_name] = paths[0]
                    filled.append(panel_drivers.RESPONSE_LABELS_FA.get(
                        field_name, field_name))
                    if field_name in ("used_traffic", "data_limit",
                                      "balance"):
                        value = (draft.get("suggestion_values") or {}) \
                            .get(field_name, {}).get(paths[0])
                        recipe.setdefault("units", {})[field_name] = \
                            panel_drivers.guess_unit(paths[0], value)
            draft["recipe"] = recipe
            notice = ("✨ پر شد: " + "، ".join(filled)) if filled else \
                "چیزی برای پر کردن خودکار پیدا نشد."
            draft["step"] = "mapping"
        elif verb == "mapping_done":
            draft["step"] = self._cpw_section_done(draft, "test")
        elif verb == "test_run":
            ok, msg = self._cpw_run_test(draft)
            notice = ("✅ تست اتصال موفق: " if ok else
                      "🚨 تست اتصال ناموفق: ") + esc(msg)
            if draft.get("step") not in ("test", "summary"):
                draft["step"] = "test"
        elif verb == "live_test":
            draft["step"] = "live_confirm"
        elif verb == "live_confirm":
            try:
                _ok, msg = self._cpw_driver(draft).create_delete_test()
                draft["test_ok"], draft["test_msg"] = True, msg
                notice = "✅ " + esc(msg)
            except Exception as e:
                draft["test_ok"], draft["test_msg"] = False, str(e)
                notice = "🚨 تست ساخت+حذف ناموفق بود: " + esc(e)
            draft["step"] = "test"
        elif verb == "save":
            return self._cpw_save(chat_id, tg_id, draft)
        else:
            draft["step"] = draft.get("step") or "summary"
        return self._cpw_show(chat_id, tg_id, draft, notice)

    def _cpw_take_sample(self, draft):
        """Call a read-only endpoint, store the redacted sample +
        field suggestions. Returns a Persian notice."""
        try:
            driver = self._cpw_driver(draft)
        except Exception as e:
            return f"⚠️ نمونه گرفته نشد: {esc(e)}"
        last_error = ""
        for action in ("balance", "test", "list", "get"):
            if not driver.has_endpoint(action):
                continue
            try:
                status, resp = driver.sample_response(action)
            except Exception as e:
                last_error = str(e)
                continue
            if 200 <= status < 300 and isinstance(resp, (dict, list)):
                suggestions = panel_drivers.suggest_response_fields(resp)
                values = {}
                for field_name, paths in suggestions.items():
                    values[field_name] = {}
                    for path in paths:
                        value = panel_drivers.json_path(resp, path)
                        if isinstance(value, (int, float, str)) and \
                                not isinstance(value, bool):
                            values[field_name][path] = "••••" if \
                                field_name == "subscription_url" else \
                                panel_drivers.redact_text(
                                    str(value)[:60],
                                    driver._secret_values())
                draft["suggestions"] = suggestions
                draft["suggestion_values"] = values
                draft["sample"] = panel_drivers.redact_sample(
                    resp, driver._secret_values())
                label = panel_drivers.ENDPOINT_LABELS_FA.get(action, action)
                return (f"📄 نمونه از «{label}» گرفته شد؛ برای هر فیلد "
                        "پیشنهادها را ببینید یا «پر کردن خودکار» را "
                        "بزنید.")
            last_error = driver._fail_text("گرفتن نمونه", status, resp)
        return "⚠️ نمونه گرفته نشد: " + esc(
            last_error or "اندپوینت خواندنی (تست/موجودی/فهرست) تعریف "
            "نشده است.")

    def _download_telegram_file(self, file_id, max_bytes=262144):
        info = self.tg.get_file(file_id)
        file_path = (info or {}).get("file_path", "")
        url = (f"https://api.telegram.org/file/bot{self.tg.token}/"
               f"{file_path}")
        req = urllib.request.Request(url)
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(max_bytes + 1)
        if len(data) > max_bytes:
            raise ValueError("فایل دستور بیش از حد بزرگ است (سقف ۲۵۶KB).")
        return data

    def _cpw_handle_text(self, chat_id, user, text, data, msg=None):
        tg_id = user["tg_id"]
        draft = self._cpw_load(tg_id)
        if draft is None:
            self.db.set_state(tg_id, "")
            return self.admin_panels(chat_id)
        step = draft.get("step") or ""
        recipe = self._cpw_recipe(draft)
        value = (text or "").strip()
        notice = ""
        if step == "import":
            raw = value
            document = (msg or {}).get("document") or {}
            if document.get("file_id"):
                try:
                    raw = self._download_telegram_file(
                        document["file_id"]).decode("utf-8", "replace")
                except Exception as e:
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        f"⚠️ دریافت فایل ناموفق بود: {esc(e)}")
            try:
                imported, warnings = panel_drivers.parse_recipe_import(raw)
            except panel_drivers.PanelError as e:
                return self._cpw_show(chat_id, tg_id, draft,
                                      f"⚠️ {esc(e)}")
            draft["recipe"] = imported
            draft["preset"] = imported.get("preset", "")
            draft["warnings"] = warnings
            if imported.get("name"):
                draft["name"] = str(imported["name"])[:60]
            if imported.get("base_url") and \
                    "example.com" not in str(imported["base_url"]):
                draft["base_url"] = panel_drivers.normalize_panel_base_url(
                    imported["base_url"])
            draft["allow_lan"] = bool(imported.get("allow_lan"))
            draft["step"] = "name"
            notice = "📥 دستور وارد شد؛ نام و آدرس را تأیید کنید و بعد " \
                     "کلید/رمز را داخل ربات بدهید."
            if warnings:
                notice += "\n⚠️ " + "\n⚠️ ".join(warnings)
            return self._cpw_show(chat_id, tg_id, draft, notice)
        if step == "name":
            if not value or len(value) > 60:
                return self._cpw_show(chat_id, tg_id, draft,
                                      "⚠️ نام پنل را بفرستید (حداکثر ۶۰ حرف).")
            draft["name"] = value
            draft["step"] = self._cpw_section_done(draft, "base")
        elif step == "base":
            base = panel_drivers.normalize_panel_base_url(value)
            if not base:
                return self._cpw_show(chat_id, tg_id, draft,
                                      "⚠️ آدرس پنل را بفرستید.")
            draft["base_url"] = base
            try:
                panel_drivers.assert_public_url(
                    base, allow_lan=bool(draft.get("allow_lan")))
            except panel_drivers.PanelError as e:
                try:
                    panel_drivers.assert_public_url(base, allow_lan=True)
                    draft["step"] = "lan_warn"  # private but well-formed
                    return self._cpw_show(chat_id, tg_id, draft)
                except panel_drivers.PanelError:
                    return self._cpw_show(chat_id, tg_id, draft,
                                          f"⚠️ {esc(e)}")
            draft["step"] = self._cpw_section_done(draft, "auth")
        elif step == "auth_detail":
            auth = recipe.get("auth") or {}
            kind = auth.get("type")
            if kind == "api_key":
                if not re.fullmatch(r"[A-Za-z0-9\-_]+", value):
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        "⚠️ نام هدر معتبر نیست؛ مثال: X-API-Key")
                auth["header"] = value
                draft["step"] = "secret"
            elif kind == "query":
                if not re.fullmatch(r"[A-Za-z0-9_\-]+", value):
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        "⚠️ نام پارامتر معتبر نیست؛ مثال: api_key")
                auth["param"] = value
                draft["step"] = "secret"
            else:  # login path
                if not value.startswith("/"):
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        "⚠️ مسیر لاگین باید با / شروع شود؛ مثال: /api/login")
                auth["path"] = value
                draft["step"] = "auth_detail2"
            recipe["auth"] = auth
            draft["recipe"] = recipe
        elif step == "auth_detail2":
            if not re.fullmatch(r"[A-Za-z0-9_.\[\]$]+", value):
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ مسیر توکن معتبر نیست؛ مثال: data.token")
            auth = recipe.get("auth") or {}
            auth["token_path"] = value
            recipe["auth"] = auth
            draft["recipe"] = recipe
            draft["step"] = "secret_user"
        elif step in self.CPW_SECRET_STEPS:
            if step == "secret_user":
                kind = "USERNAME"
                cleaned = panel_drivers.clean_secret_input(value)
            elif step == "secret_pass":
                kind = "PASSWORD"
                cleaned = panel_drivers.clean_secret_input(value)
            else:
                kind = self._cpw_secret_kind(draft)
                cleaned = panel_drivers.clean_secret_input(
                    value, strip_internal=True)
            if value == "-" and draft.get("panel_id"):
                pass  # keep existing
            elif not cleaned and step != "secret_pass":
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ مقدار خالی است؛ دوباره بفرستید.")
            else:
                draft.setdefault("secrets", {})[kind] = \
                    "" if value == "-" else cleaned
                if kind not in draft.setdefault("secrets_set", []):
                    draft["secrets_set"].append(kind)
            if step == "secret_user":
                draft["step"] = "secret_pass"
            else:
                draft["step"] = self._cpw_section_done(draft, "endpoints")
        elif step == "ep_path":
            action = draft.get("ep") or "create"
            if not (value.startswith("/") or value.startswith("http")):
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ مسیر باید با / شروع شود؛ مثال: /api/users/{username}")
            unknown = panel_drivers._placeholders_in(value) - \
                panel_drivers.RECIPE_PLACEHOLDERS
            if unknown:
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ جای‌نگهدار ناشناخته: " + "، ".join(
                        "{%s}" % n for n in sorted(unknown)) +
                    "\nمجازها: {username} {id} {label} {gb} {days} "
                    "{note} {devices}")
            spec = (recipe.get("endpoints") or {}).setdefault(
                action, {"method": "GET", "path": value})
            spec["path"] = value
            draft["recipe"] = recipe
            draft["step"] = "endpoint"
        elif step in ("ep_body_kv", "ep_body_json"):
            action = draft.get("ep") or "create"
            spec = (recipe.get("endpoints") or {}).setdefault(
                action, {"method": "POST", "path": "/api/users"})
            if value == "-":
                spec.pop("body", None)
            elif step == "ep_body_kv":
                body, error = panel_drivers.parse_kv_body(text)
                if error:
                    return self._cpw_show(chat_id, tg_id, draft,
                                          f"⚠️ {esc(error)}")
                spec["body"] = body
            else:
                try:
                    body = json.loads(value)
                except ValueError:
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        "⚠️ JSON بدنه معتبر نیست؛ دوباره بفرستید.")
                if not isinstance(body, (dict, list, str)):
                    return self._cpw_show(
                        chat_id, tg_id, draft,
                        "⚠️ بدنه باید آبجکت JSON باشد.")
                spec["body"] = body
            unknown = panel_drivers._placeholders_in(spec.get("body")) - \
                panel_drivers.RECIPE_PLACEHOLDERS
            if unknown:
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ جای‌نگهدار ناشناخته در بدنه: " + "، ".join(
                        "{%s}" % n for n in sorted(unknown)))
            draft["recipe"] = recipe
            draft["step"] = "endpoint"
        elif step == "map_text":
            field_name = draft.get("map_field") or ""
            if value == "-":
                (recipe.get("response") or {}).pop(field_name, None)
                draft["recipe"] = recipe
                draft["step"] = "mapping"
            elif not re.fullmatch(r"[A-Za-z0-9_.\[\]$]+", value):
                return self._cpw_show(
                    chat_id, tg_id, draft,
                    "⚠️ مسیر معتبر نیست؛ مثال: data.subscription_url")
            else:
                recipe.setdefault("response", {})[field_name] = value
                draft["recipe"] = recipe
                sample_value = panel_drivers.json_path(
                    draft.get("sample"), value) \
                    if draft.get("sample") is not None else None
                if field_name in ("used_traffic", "data_limit",
                                  "balance") and \
                        panel_drivers.parse_number(sample_value) \
                        is not None:
                    draft.setdefault("suggestion_values", {}) \
                        .setdefault(field_name, {})[value] = sample_value
                    draft["step"] = "unit_confirm"
                else:
                    draft["step"] = "mapping"
        else:
            notice = "از دکمه‌های همین صفحه ادامه بدهید."
        return self._cpw_show(chat_id, tg_id, draft, notice)

    def admin_settings(self, chat_id, page=0):
        # Group index screen: short labels, strict 2-per-row; the
        # layout editor stays one tap away (not paginated away).
        items = [(label, f"adm_settings_group:{group}")
                 for group, label in SETTING_GROUPS
                 if group != "builder" or self.builder_mode]
        items += [("🎨 چیدمان منو", "adm_menu_editor"),
                  ("🎨 ظاهر و منو", "adm_sec_appearance"),
                  ("🗄 گرفتن بکاپ", "adm_backup"),
                  ("♻️ وارد کردن بکاپ", "adm_restore")]
        rows = [items[i:i + 2] for i in range(0, len(items), 2)]
        rows.append([("🔙 داشبورد", "admin"), ("🏠 خانه", "home")])
        self.tg.send_message(
            chat_id, "🛠 مدیریت ← ⚙️ <b>تنظیمات</b>",
            kb(rows))

    def admin_settings_group(self, chat_id, group, page=0):
        label = dict(SETTING_GROUPS).get(group, group)
        items = []
        for key, (key_label, key_group, kind) in SETTING_DEFS.items():
            if key_group != group:
                continue
            value = self.db.setting(
                key, DEFAULT_SETTINGS.get(key, ""))
            if kind == "secret":
                items.append((f"{key_label}: {mask_secret(value)}",
                              f"adm_setting:{key}"))
            elif kind == "toggle":
                items.append((("✅ " if value == "1" else "⛔ ") + key_label,
                              f"adm_setting_toggle:{key}"))
            elif kind.startswith("choice:"):
                items.append((f"{key_label}: {value}",
                              f"adm_setting_cycle:{key}"))
            else:
                shown = value[:16] + ("…" if len(value) > 16 else "")
                items.append((f"{key_label}: {shown or '—'}",
                              f"adm_setting:{key}"))
        if group == "notifications":
            items.insert(0, ("🔔 گروه لاگ مدیریت", "adm_loggroup"))
        if group == "payment":
            items.append(("💳 کارت‌ها", "adm_cards"))
            items.insert(0, ("📩 پیامک بانکی (تأیید خودکار)", "adm_sms"))
        if group == "media":
            items += [("🖼 بنر شروع", "adm_media:banner_start"),
                      ("🖼 بنر محصولات", "adm_media:banner_products"),
                      ("🖼 بنر کارت‌به‌کارت", "adm_media:banner_card"),
                      ("🪄 استیکر شروع", "adm_media:sticker"),
                      ("🎞 GIF شروع", "adm_media:animation")]
        page_items, page, pages = paginate(items, page, size=8)
        rows = [[(label, data + f":{page}"
                  if data.startswith(("adm_setting_toggle:",
                                      "adm_setting_cycle:")) else data)]
                for label, data in page_items]
        pager = pager_row(f"adm_settings_group:{group}", page, pages)
        if pager:
            rows.append(pager)
        rows.append([("🔙 تنظیمات", "adm_settings"),
                     ("🏠 داشبورد", "admin")])
        note = ("\nℹ️ درگاه آنلاین به دامنه HTTPS نیاز دارد."
                if group == "payment" else
                "\n🎛 حجم دلخواه: برای هر نوع (حجمی/پروکسی/DNS) قیمت "
                "هر گیگ را بگذارید و «فعال»ش کنید؛ روزهای مجاز خالی "
                "= مشتری خودش روز وارد می‌کند (بین حداقل/حداکثر)؛ "
                "شماره پنل ۰ = خودکار (پروکسی/DNS فقط ردوکس)."
                if group == "sales" else
                "\n🔔 گروه لاگ خصوصی: رسید، سفارش، بکاپ و هشدارها "
                "در یک گروه خصوصی فقط برای ادمین‌ها. از «گروه لاگ "
                "مدیریت» تنظیمش کنید؛ گروه باید خصوصی بماند و فایل "
                "بکاپ حساس است."
                if group == "notifications" else "")
        self.tg.send_message(chat_id, f"🛠 مدیریت ← ⚙️ تنظیمات ← {label}{note}", kb(rows))

    LOG_DEST_FA = {"dm": "پیام خصوصی ادمین‌ها", "group": "فقط گروه لاگ",
                   "both": "گروه لاگ + پیام خصوصی"}

    def admin_log_group(self, chat_id, note=""):
        group_id = self.log_group_id()
        title = self.db.setting("log_group_title", "")
        enabled = self.db.setting("log_group_enabled", "1") == "1"
        destination = self.db.setting("log_backup_destination", "both")
        lines = ["🛠 مدیریت ← ⚙️ تنظیمات ← 🔔 <b>گروه لاگ مدیریت</b>"]
        if note:
            lines.append(note)
        if group_id:
            lines.append(
                f"گروه فعلی: <code>{group_id}</code>"
                + (f" ({esc(title)})" if title else "")
                + (" ✅ فعال" if enabled else " ⛔ غیرفعال"))
        else:
            lines.append("گروه لاگی تنظیم نشده است.")
        lines += [
            "",
            "📘 <b>راه‌اندازی:</b>",
            "۱) یک گروه <b>خصوصی</b> بسازید و فقط ادمین‌ها را عضو کنید.",
            "۲) این ربات را به گروه اضافه کنید.",
            "۳) داخل گروه دستور <code>/setlog</code> را بفرستید؛ "
            "ربات خودش گروه را ثبت و پیام تست ارسال می‌کند.",
            "یا آیدی عددی گروه را با دکمه زیر دستی وارد کنید؛ "
            "قبل از ذخیره، ارسال تست انجام می‌شود.",
            "",
            "⚠️ گروه حتماً خصوصی بماند: رسیدها، سفارش‌ها و به‌خصوص "
            "<b>فایل بکاپ دیتابیس حساس</b> است. لینک اشتراک مشتری، "
            "رمز پروکسی و شماره کامل کارت هیچ‌وقت در گروه نمی‌آید.",
            "ربات در گروه‌ها ساکت است؛ فقط دستور /setlog از ادمین و "
            "دکمه‌های تأیید/رد رسید (فقط ادمین) کار می‌کند.",
            f"🗄 مقصد بکاپ: {self.LOG_DEST_FA.get(destination, destination)}"
            f" | هشدار اعتبار ردوکس زیر "
            f"{esc(self.db.setting('log_low_credit_gb', '10'))} گیگ"
            f" | خلاصه انقضا: {esc(self.db.setting('log_expiry_summary_days', '3'))} روز",
        ]
        rows = [[("✏️ واردکردن آیدی گروه", "adm_loggroup_id")]]
        if group_id:
            rows[0].append(("🧪 تست ارسال", "adm_loggroup_test"))
            rows.append([("🗄 بکاپ الان", "adm_loggroup_backup"),
                         ("🗑 حذف گروه لاگ", "adm_loggroup_remove")])
        rows.append([
            (f"{'✅' if enabled else '⛔'} اعلان گروه لاگ",
             "adm_log_toggle:log_group_enabled"),
            ("🗄 مقصد بکاپ", "adm_log_dest")])
        toggles = []
        for cat, label in LOG_CATEGORIES:
            on = self.db.setting(f"log_notify_{cat}", "1") == "1"
            toggles.append((f"{'✅' if on else '⛔'} {label}",
                            f"adm_log_toggle:log_notify_{cat}"))
        rows += [toggles[i:i + 2] for i in range(0, len(toggles), 2)]
        rows.append([("💰 آستانه اعتبار", "adm_setting:log_low_credit_gb"),
                     ("⏰ روزهای خلاصه انقضا",
                      "adm_setting:log_expiry_summary_days")])
        rows.append([("🔙 اعلان و لاگ", "adm_settings_group:notifications"),
                     ("🏠 داشبورد", "admin")])
        self.tg.send_message(chat_id, "\n".join(lines), kb(rows))

    def admin_admins(self, chat_id):
        owner = self.owner_id()
        rows = []
        for admin_id in sorted(self.admin_ids()):
            tag = "👑 مالک" if admin_id == owner else \
                ("🔒 .env" if admin_id in self.cfg.admin_ids else "🛠 ادمین")
            row = [(f"{tag} {admin_id}", f"adm_user:{admin_id}")]
            if admin_id != owner and admin_id not in self.cfg.admin_ids:
                row.append(("🗑 حذف", f"adm_admin_remove:{admin_id}"))
            rows.append(row)
        rows.append([("➕ ادمین جدید", "adm_admin_add")])
        rows.append([("👑 انتقال مالکیت ربات", "adm_owner_transfer")])
        rows.append([("🔙 داشبورد", "admin"), ("🏠 خانه", "home")])
        self.tg.send_message(
            chat_id,
            "🛠 مدیریت ← 🔧 سیستم ← 👑 <b>ادمین‌های ربات</b>\n"
            "صاحب ربات (مالک توکن BotFather) دسترسی کامل دارد؛ "
            "ادمین‌های کمکی نمی‌توانند مالک را حذف یا مالکیت را "
            "منتقل کنند.", kb(rows))

    def admin_sms(self, chat_id, note=""):
        """تنظیمات ← 💳 پرداخت ← 📩 پیامک بانکی: everything the
        installer needs, no .env editing."""
        enabled = self.db.setting("sms_auto_enabled", "0") == "1"
        test_mode = self.db.setting("sms_test_mode", "1") == "1"
        secret = self.sms_webhook_secret()
        base = (self.db.setting("public_base_url", "") or "").rstrip("/")
        webhook = f"{base}/sms-webhook" if base else "/sms-webhook"
        last_status = self.db.setting("sms_last_status", "")
        last_at = self.db.setting("sms_last_at", "")
        lines = ["🛠 مدیریت ← ⚙️ تنظیمات ← 💳 پرداخت ← "
                 "📩 <b>تأیید خودکار پیامک بانکی</b>"]
        if note:
            lines.append(note)
        lines += [
            f"وضعیت: {'✅ فعال' if enabled else '⛔ غیرفعال'}"
            + (" (🧪 حالت تست: فقط گزارش، بدون تأیید)"
               if enabled and test_mode else ""),
            f"پنجره تطبیق: {esc(self.db.setting('sms_match_window_minutes', '180'))} دقیقه",
            "کارت‌های مقصد: " + (", ".join(
                f"****{t}" for t in sorted(
                    self.sms_destination_tails())) or "—"),
            f"آخرین پیامک: {esc(last_status) if last_status else 'هنوز پیامکی نرسیده'}",
            "",
            "📘 <b>چطور کار می‌کند؟</b>",
            "مشتری کارت‌به‌کارت می‌زند؛ پیامک واریز بانک که برسد، "
            "ربات مبلغ را با سفارش منتظر تطبیق می‌دهد و خودش "
            "تأیید و تحویل می‌کند. اگر چند سفارش هم‌مبلغ باشد، "
            "برای امنیت تأیید نمی‌کند و به شما هشدار می‌دهد.",
            "",
            "📱 <b>راه ۱ — خودکار با گوشی:</b> روی گوشی‌ای که سیم‌کارت "
            "بانکی در آن است یک اپ فوروارد پیامک نصب کنید "
            "(MacroDroid / Tasker / SMS Forwarder)، قانون بسازید: "
            "پیامک‌های بانک ← ارسال POST به آدرس زیر با هدر "
            "<code>X-SMS-Secret</code> و بدنه JSON شامل "
            "<code>from</code> و <code>text</code>.",
            f"آدرس وب‌هوک: <code>{esc(webhook)}</code>",
            "کلید محرمانه: " + (f"<code>{esc(secret)}</code>"
                                 if secret else
                                 "هنوز ساخته نشده؛ دکمه زیر را بزنید."),
            "اگر دامنه HTTPS ندارید، «دامنه فروشگاه» را در تنظیمات "
            "پرداخت بگذارید تا آدرس کامل نمایش داده شود؛ یا از راه ۲ "
            "استفاده کنید.",
            "",
            "✉️ <b>راه ۲ — بدون دامنه:</b> پیامک بانک را همین‌جا در "
            "چت خصوصی ربات (یا گروه لاگ) فوروارد کنید؛ ربات خودش "
            "تطبیق و تأیید می‌کند.",
            "",
            "⚠️ اول با حالت تست و یک پرداخت کوچک امتحان کنید، بعد "
            "حالت تست را خاموش کنید.",
        ]
        rows = [
            [(f"{'✅' if enabled else '⛔'} تأیید خودکار پیامک",
              "adm_sms_toggle:sms_auto_enabled"),
             (f"{'🧪' if test_mode else '✅'} حالت تست: "
              f"{'روشن' if test_mode else 'خاموش'}",
              "adm_sms_toggle:sms_test_mode")],
            [("🧪 تست پیامک", "adm_sms_test"),
             ("🔑 ساخت/تغییر کلید وب‌هوک", "adm_sms_secret")],
            [("⏱ پنجره تطبیق (دقیقه)",
              "adm_setting:sms_match_window_minutes"),
             ("💳 ۴ رقم آخر کارت‌ها", "adm_setting:sms_card_last4")],
            [("📨 فرستنده‌های مجاز",
              "adm_setting:sms_sender_allowlist"),
             ("💳 کارت‌ها", "adm_cards")],
            [("🔙 پرداخت", "adm_settings_group:payment"),
             ("🏠 داشبورد", "admin")],
        ]
        self.tg.send_message(chat_id, "\n".join(lines), kb(rows))

    def admin_cards(self, chat_id):
        cards = self.db.all("SELECT * FROM cards ORDER BY sort, id")
        rows = []
        for card in cards:
            rows.append([
                (f"{'✅' if card['active'] else '⛔'} ****{card['number'][-4:]} "
                 f"{card['name']}", f"adm_card_toggle:{card['id']}"),
                ("🗑 حذف", f"adm_card_del:{card['id']}")])
        rows.append([("➕ کارت جدید", "adm_card_add")])
        rows.append([(f"🔁 چرخش کارت‌ها: "
                      f"{'روشن' if self.db.setting('card_rotation') == '1' else 'خاموش'}",
                      "adm_setting_toggle:card_rotation")])
        rows.append([("🔙 داشبورد", "admin"), ("🏠 خانه", "home")])
        self.tg.send_message(
            chat_id, "🛠 مدیریت ← 🧾 ← 💳 <b>کارت‌های پرداخت</b> (برای فعال/غیرفعال بزنید):", kb(rows))

    MEDIA_STATES = {
        "adm_media_banner_start": "banner_start_file_id",
        "adm_media_banner_products": "banner_products_file_id",
        "adm_media_banner_card": "banner_card_file_id",
        "adm_media_sticker": "start_sticker_file_id",
        "adm_media_animation": "start_animation_file_id"}

    def handle_admin_media(self, chat_id, user, msg, state):
        key = self.MEDIA_STATES.get(state)
        self.db.set_state(user["tg_id"], "")
        file_id = ""
        if msg.get("photo"):
            file_id = msg["photo"][-1]["file_id"]
        elif msg.get("sticker"):
            file_id = msg["sticker"]["file_id"]
        elif msg.get("animation"):
            file_id = msg["animation"]["file_id"]
        elif (msg.get("text") or "").strip() == "-":
            file_id = ""
        elif (msg.get("text") or "").strip():
            file_id = msg["text"].strip()
        else:
            self.tg.send_message(chat_id, "⚠️ عکس/استیکر/GIF بفرستید یا - برای حذف.")
            return
        self.db.set_setting(key, file_id)
        self.db.audit(user["tg_id"], "media_setting", key)
        self.tg.send_message(chat_id, "✅ ذخیره شد." if file_id else "✅ حذف شد.")
        return self.admin_settings_group(chat_id, "media")

    def handle_admin_restore(self, chat_id, user, msg):
        self.db.set_state(user["tg_id"], "")
        document = msg.get("document") or {}
        if not document.get("file_id"):
            self.tg.send_message(chat_id, "⚠️ فایل بکاپ (.db) را به‌صورت سند بفرستید.")
            return
        try:
            info = self.tg.get_file(document["file_id"])
            file_path = info.get("file_path", "")
            url = (f"https://api.telegram.org/file/bot{self.tg.token}/"
                   f"{file_path}")
            req = urllib.request.Request(url)
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = resp.read(64 * 1024 * 1024)
        except Exception as e:
            self.tg.send_message(chat_id, f"⚠️ دریافت فایل ناموفق: {esc(e)}")
            return
        ok, message = self.restore_backup_bytes(user["tg_id"], data)
        self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))

    def _wizard_crypt(self, payload: bytes, nonce: bytes) -> bytes:
        key = hashlib.sha256(
            (self.cfg.bot_token or "mashti").encode()).digest()
        stream = b""
        counter = 0
        while len(stream) < len(payload):
            stream += hashlib.sha256(
                key + nonce + counter.to_bytes(4, "big")).digest()
            counter += 1
        return bytes(a ^ b for a, b in zip(payload, stream))

    def _wizard_enc(self, fields) -> str:
        nonce = secrets.token_bytes(8)
        raw = json.dumps(fields).encode()
        return base64.b64encode(
            nonce + self._wizard_crypt(raw, nonce)).decode()

    def _wizard_dec(self, blob) -> dict:
        try:
            raw = base64.b64decode(blob or "")
            return json.loads(self._wizard_crypt(raw[8:], raw[:8]))
        except Exception:
            return {}

    def handle_admin_state(self, chat_id, user, text, state, data, msg=None):
        tg_id = user["tg_id"]
        if not self.is_admin(tg_id):
            self.db.set_state(tg_id, "")
            self.tg.send_message(chat_id, "⛔ فقط مدیریت.")
            return
        # Secret-bearing admin messages are deleted right after reading.
        secret_state = state in ("adm_token_rotate",) or (
            state == "adm_setting" and data.get("key") in SECRET_SETTING_KEYS) or (
            state == "adm_panel_field" and
            data.get("field") in ("password", "token", "api_key")) or (
            state == "adm_panel_add_step" and
            data.get("step") in ("password", "token", "api_key")) or (
            state == "adm_cpw" and
            data.get("step") in self.CPW_SECRET_STEPS)
        if secret_state and msg and msg.get("message_id"):
            delete = getattr(self.tg, "delete_message", None)
            if delete:
                delete(chat_id, msg["message_id"])
        if state == "adm_cpw":
            return self._cpw_handle_text(chat_id, user, text, data, msg)
        if state == "adm_plan_wizard":
            return self.plan_wizard_text(chat_id, user, text, data)
        if state != "adm_panel_add_step":
            self.db.set_state(tg_id, "")
        if state == "adm_add_user":
            parts = text.split()
            if not parts or not parts[0].isdigit():
                self.tg.send_message(chat_id, "آیدی عددی تلگرام را بفرستید.")
                return
            username = parts[1].lstrip("@") if len(parts) > 1 else ""
            note = " ".join(parts[2:])
            self.admin_add_user(tg_id, int(parts[0]), username, note)
            self.tg.send_message(chat_id, "✅ کاربر اضافه شد.")
            return self.admin_user_detail(chat_id, int(parts[0]))
        if state == "adm_user_search":
            return self.admin_users(chat_id, text)
        if state == "adm_wallet_adj":
            parts = text.split(maxsplit=1)
            try:
                amount = int(parts[0].replace(",", ""))
            except (ValueError, IndexError):
                self.tg.send_message(chat_id, "مبلغ معتبر نیست. مثال: 50000 شارژ دستی")
                return
            reason = parts[1] if len(parts) > 1 else "تنظیم دستی ادمین"
            balance = self.admin_adjust_wallet(tg_id, data["target"], amount, reason)
            self.tg.send_message(chat_id, f"✅ موجودی جدید: {fmt_toman(balance)}")
            return self.admin_user_detail(chat_id, data["target"])
        if state == "adm_discount":
            percent = int(re.sub(r"\D", "", text) or 0)
            self.db.run("UPDATE users SET discount_percent=? WHERE tg_id=?",
                        (max(0, min(100, percent)), data["target"]))
            self.db.audit(tg_id, "set_discount", f"tg={data['target']} {percent}%")
            return self.admin_user_detail(chat_id, data["target"])
        if state == "adm_agent":
            # Format: "1 5000" = agent with 5000 toman/GB; "0" = remove agent.
            parts = text.split()
            is_agent = parts and parts[0] == "1"
            per_gb = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else None
            self.db.run("UPDATE users SET is_agent=?, agent_price_per_gb=? WHERE tg_id=?",
                        (1 if is_agent else 0, per_gb, data["target"]))
            self.db.audit(tg_id, "set_agent", f"tg={data['target']} agent={is_agent}")
            return self.admin_user_detail(chat_id, data["target"])
        if state == "adm_create_svc":
            # Format: panel_id gb days mode(free|wallet|cash)  OR  plan:ID mode
            parts = text.split()
            try:
                if parts[0].startswith("plan:"):
                    plan = self.db.one("SELECT * FROM plans WHERE id=?",
                                       (int(parts[0][5:]),))
                    if not plan:
                        raise ValueError
                    ok, msg = self.admin_create_service(
                        tg_id, data["target"], plan["panel_id"], plan=plan,
                        price_mode=parts[1] if len(parts) > 1 else "free")
                else:
                    ok, msg = self.admin_create_service(
                        tg_id, data["target"], int(parts[0]), gb=float(parts[1]),
                        days=int(parts[2]),
                        price_mode=parts[3] if len(parts) > 3 else "free")
            except (ValueError, IndexError):
                self.tg.send_message(
                    chat_id, "قالب درست: «panel_id gb days free|wallet|cash» "
                             "یا «plan:ID free|wallet|cash»")
                return
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(msg))
            return self.admin_user_detail(chat_id, data["target"])
        if state == "adm_attach":
            parts = text.split(maxsplit=1)
            if len(parts) != 2 or not parts[0].isdigit():
                self.tg.send_message(chat_id, "قالب: «panel_id panel_username»")
                return
            ok, msg = self.admin_attach_service(tg_id, data["target"],
                                                int(parts[0]), parts[1].strip())
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(msg))
            return self.admin_user_detail(chat_id, data["target"])
        if state == "adm_plan_add":
            # Metered (legacy): name | gb | days | price | category |
            #   panel_id | price_usd | sort
            # Typed: name | kind | gb-or-devices | days | price |
            #   category | panel_id | price_usd | sort
            # kind: metered/حجمی, unlimited/نامحدود, proxy/پروکسی,
            #   dns (Redox only, like proxy format)
            parts = normalize_plan_add_parts(
                [p.strip() for p in normalize_digits(text).split("|")])
            kind_alias = PLAN_KIND_ALIASES
            try:
                name = parts[0]
                if len(parts) > 1 and parts[1].lower() in kind_alias:
                    kind = kind_alias[parts[1].lower()]
                    amount = parse_amount(parts[2], "gb")
                    days = int(parse_amount(parts[3], "days"))
                    price = int(parse_amount(parts[4], "price"))
                    category = parts[5] if len(parts) > 5 and parts[5] else "عمومی"
                    panel_id = int(parse_amount(parts[6])) if len(parts) > 6 and parts[6] else 1
                    price_usd = parse_amount(parts[7]) if len(parts) > 7 and parts[7] else None
                    sort = int(parse_amount(parts[8])) if len(parts) > 8 and parts[8] else 0
                    proto = PLAN_PROTO_ALIASES.get(
                        parts[9].lower()) if len(parts) > 9 and parts[9] \
                        else "both"
                else:
                    kind = "metered"
                    amount = parse_amount(parts[1], "gb")
                    days = int(parse_amount(parts[2], "days"))
                    price = int(parse_amount(parts[3], "price"))
                    category = parts[4] if len(parts) > 4 and parts[4] else "عمومی"
                    panel_id = int(parse_amount(parts[5])) if len(parts) > 5 and parts[5] else 1
                    price_usd = parse_amount(parts[6]) if len(parts) > 6 and parts[6] else None
                    sort = int(parse_amount(parts[7])) if len(parts) > 7 and parts[7] else 0
                    # Optional trailing Redox protocol:
                    # ... | ترتیب | xray|wireguard|openvpn|both
                    proto = PLAN_PROTO_ALIASES.get(
                        parts[8].lower()) if len(parts) > 8 and parts[8] \
                        else "both"
                    if len(parts) > 8 and parts[8] and proto is None:
                        raise ValueError(
                            "پروتکل پلن: both یا xray یا wireguard یا "
                            "openvpn")
                devices = int(amount) if kind == "unlimited" else 1
                gb = 0 if kind == "unlimited" else amount
                if not name or len(name) > 40 or len(category) > 40 or \
                        not self.db.one("SELECT 1 FROM panels WHERE id=?",
                                        (panel_id,)):
                    raise ValueError("نام/دسته/پنل معتبر نیست.")
                if proto is None:
                    raise ValueError(
                        "پروتکل پلن: both یا xray یا wireguard یا openvpn")
                error = self.validate_plan_values(
                    kind, gb, days, price, devices, panel_id, price_usd,
                    proto=proto)
                if error:
                    raise ValueError(error)
            except (ValueError, IndexError) as e:
                msg = str(e)
                if "could not convert" in msg or \
                        "invalid literal" in msg or not msg:
                    msg = ("عددها را درست وارد کنید؛ مثال: "
                           "پلن ده گیگ | 10 گیگ | 30 روز | "
                           "50000 تومان")
                self.tg.send_message(
                    chat_id,
                    f"⚠️ {esc(msg)}\n" +
                    "مثال آماده: <code>تانل 10 گیگ | حجمی | 10 گیگ | "
                    "30 روز | 60000 تومان</code>\n"
                    "قالب پلن حجمی: نام | گیگ | روز | قیمت | دسته | "
                    "شماره پنل | قیمت دلاری | ترتیب | پروتکل ردوکس "
                    "(both/xray/wireguard/openvpn، اختیاری)\n"
                    "قالب نامحدود: نام | unlimited | تعداد دستگاه | "
                    "روز | قیمت | دسته | شماره پنل ردوکس\n"
                    "قالب پروکسی: نام | proxy | گیگ | روز | قیمت | "
                    "دسته | شماره پنل ردوکس\n"
                    "قالب DNS: نام | dns | گیگ | روز | قیمت | "
                    "دسته | شماره پنل ردوکس")
                return
            self.db.run(
                "INSERT INTO plans(name,gb,days,price,category,panel_id,"
                "price_usd,sort,kind,devices,proto) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (name, gb, days, price, category, panel_id, price_usd,
                 sort, kind, devices, proto))
            self.db.audit(tg_id, "plan_add", f"{name} kind={kind}")
            return self.admin_plans(chat_id)
        if state == "adm_plan_edit":
            plan_id, field_name = data["plan_id"], data["field"]
            if field_name not in ("name", "gb", "days", "price",
                                  "price_usd", "category", "panel_id",
                                  "sort", "kind", "devices", "proto"):
                return self.admin_plans(chat_id)
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (plan_id,))
            if not plan:
                return self.admin_plans(chat_id)
            value = normalize_digits(text.strip())
            kind_alias = PLAN_KIND_ALIASES
            try:
                if field_name == "kind":
                    value = kind_alias.get(value.lower())
                    if not value:
                        raise ValueError(
                            "نوع پلن: metered یا unlimited یا proxy "
                            "یا dns")
                elif field_name == "proto":
                    value = PLAN_PROTO_ALIASES.get(value.lower())
                    if not value:
                        raise ValueError(
                            "پروتکل پلن: both (همه) یا xray یا "
                            "wireguard یا openvpn")
                elif field_name in ("gb", "price_usd"):
                    value = parse_amount(value, "gb") \
                        if value not in ("", "-") else None
                elif field_name in ("days", "price", "panel_id",
                                    "sort", "devices"):
                    value = int(parse_amount(
                        value, "days" if field_name == "days" else
                        "price" if field_name == "price" else "number"))
                if field_name in ("name", "category") and \
                        (not value or len(value) > 40):
                    raise ValueError("نام/دسته معتبر نیست.")
                merged = dict(plan)
                merged[field_name] = value
                if field_name == "kind" and value == "unlimited":
                    merged["gb"] = 0
                error = self.validate_plan_values(
                    merged.get("kind") or "metered",
                    merged.get("gb") or 0, merged.get("days") or 0,
                    merged.get("price") or 0,
                    merged.get("devices") or 1,
                    merged.get("panel_id") or 1,
                    merged.get("price_usd"),
                    proto=merged.get("proto") or "both")
                if error:
                    raise ValueError(error)
                if field_name == "panel_id" and not self.db.one(
                        "SELECT 1 FROM panels WHERE id=?", (value,)):
                    raise ValueError("پنل انتخاب‌شده وجود ندارد.")
            except ValueError as e:
                self.tg.send_message(
                    chat_id, f"⚠️ {esc(e) or 'مقدار معتبر نیست.'}")
                return
            self.db.run(f"UPDATE plans SET {field_name}=? WHERE id=?",
                        (value, plan_id))
            if field_name == "kind" and value == "unlimited":
                self.db.run("UPDATE plans SET gb=0 WHERE id=?",
                            (plan_id,))
            self.db.audit(tg_id, "plan_edit",
                          f"plan={plan_id} {field_name}={value}")
            return self.admin_plans(chat_id)
        if state == "adm_panel_add_step":
            # Secrets never sit plaintext in users.state_data: the
            # whole field bag is encrypted with a token-derived key.
            fields = self._wizard_dec(data.get("fields_enc")) or \
                dict(data.get("fields") or {})
            steps = self._panel_add_steps(fields)
            step = data.get("step") or steps[0]
            value = text.strip()
            if step == "type":
                canonical = self.normalize_panel_type(value)
                if not canonical:
                    self.tg.send_message(
                        chat_id, "⚠️ نوع پنل معتبر نیست. یکی از این‌ها را "
                        "بفرستید:\n" +
                        panel_drivers.panel_type_choices_text(),
                        kb([[("❌ لغو", "adm_panels")]]))
                    return
                value = canonical
                if canonical == "custom" or canonical in \
                        panel_drivers.RECIPE_PANEL_TYPES:
                    # Custom/recipe panels go through the guided API
                    # wizard (preset, auth, endpoints, mapping, test)
                    # instead of fifteen raw fields + pasted JSON.
                    draft = self._cpw_new_draft("name")
                    preset_key = canonical if canonical in \
                        panel_drivers.CUSTOM_PRESETS else "generic-rest"
                    draft["preset"] = preset_key
                    draft["recipe"] = panel_drivers.preset_recipe(
                        preset_key)
                    if fields.get("name") and fields["name"] != "-":
                        draft["name"] = fields["name"]
                    return self._cpw_start(
                        chat_id, tg_id, draft,
                        "🧩 برای پنل سفارشی، ویزارد API را قدم‌به‌قدم "
                        "با هم کامل می‌کنیم.")
            elif step in ("token", "api_key") and value != "-":
                if (fields.get("type") or "").lower() == "redox":
                    value, key_error = \
                        panel_drivers.clean_redox_api_key(value)
                    if key_error:
                        self.tg.send_message(
                            chat_id, f"⚠️ {esc(key_error)}\n" +
                            self._panel_add_prompt(fields, step),
                            kb([[("❌ لغو", "adm_panels")]]))
                        return
                else:
                    value = panel_drivers.clean_secret_input(
                        value, strip_internal=True)
            elif step == "password" and value != "-":
                value = panel_drivers.clean_secret_input(value)
            elif step == "base_url" and value != "-":
                if (fields.get("type") or "").lower() in \
                        ("pasarguard", "marzban", "marzneshin"):
                    value = panel_drivers.\
                        normalize_marzban_family_base_url(value)
                else:
                    value = panel_drivers.normalize_panel_base_url(value)
            elif step == "username":
                value = panel_drivers.clean_secret_input(value)
            fields[step] = value
            steps = self._panel_add_steps(fields)  # type may shorten flow
            if step not in steps:  # e.g. re-asked base_url after an error
                steps = steps + [step]
            idx = steps.index(step)
            if idx + 1 < len(steps):
                nxt = steps[idx + 1]
                self.db.set_state(
                    tg_id, "adm_panel_add_step",
                    {"step": nxt, "fields_enc": self._wizard_enc(fields)})
                self.tg.send_message(
                    chat_id, self._panel_add_prompt(fields, nxt),
                    kb([[("❌ لغو", "adm_panels")]]))
                return
            self.db.set_state(tg_id, "")
            opts = {}
            for opt_key in ("group_name", "expire_format", "ca_file"):
                if fields.get(opt_key) and fields[opt_key] != "-":
                    opts[opt_key] = fields[opt_key]
            if fields.get("group_ids") and fields["group_ids"] != "-":
                try:
                    opts["group_ids"] = [int(x) for x in re.split(
                        r"[,\s]+", fields["group_ids"]) if x]
                except ValueError:
                    self.db.set_state(
                        tg_id, "adm_panel_add_step",
                        {"step": "group_ids",
                         "fields_enc": self._wizard_enc(fields)})
                    self.tg.send_message(
                        chat_id, "⚠️ شناسه گروه‌ها عددی نیست؛ دوباره بفرستید:")
                    return
            for opt_key in ("test_gb", "test_days"):
                if fields.get(opt_key) and fields[opt_key] != "-":
                    try:
                        opts[opt_key] = float(fields[opt_key]) \
                            if opt_key == "test_gb" else int(fields[opt_key])
                    except ValueError:
                        pass
            recipe = {}
            if fields.get("recipe") and fields["recipe"] != "-":
                try:
                    recipe = json.loads(fields["recipe"])
                    problems = panel_drivers.validate_recipe(recipe)
                    if problems:
                        raise ValueError("; ".join(problems))
                except Exception as e:
                    self.db.set_state(
                        tg_id, "adm_panel_add_step",
                        {"step": "recipe",
                         "fields_enc": self._wizard_enc(fields)})
                    self.tg.send_message(
                        chat_id, f"⚠️ دستور پنل نامعتبر: {esc(e)}\n"
                        "دستور اصلاح‌شده را بفرستید:")
                    return
            ptype = (fields.get("type") or "").lower()
            if ptype not in panel_drivers.PANEL_TYPES:
                self.db.set_state(
                    tg_id, "adm_panel_add_step",
                    {"step": "type", "fields_enc": self._wizard_enc(fields)})
                self.tg.send_message(
                    chat_id, "⚠️ نوع پنل معتبر نیست:\n" +
                    panel_drivers.panel_type_choices_text())
                return
            def clean(key):
                value = fields.get(key) or ""
                return "" if value == "-" else value
            if ptype == "redox" and not (clean("token") or clean("api_key")):
                self.db.set_state(
                    tg_id, "adm_panel_add_step",
                    {"step": "token", "fields_enc": self._wizard_enc(fields)})
                self.tg.send_message(
                    chat_id, "⚠️ برای ردوکس کلید API لازم است.\n" +
                    self._panel_add_prompt(fields, "token"),
                    kb([[("❌ لغو", "adm_panels")]]))
                return
            base_url = (fields.get("base_url") or "").rstrip("/")
            allow_lan = 1 if fields.get("allow_lan") == "1" else 0
            if ptype == "redox":
                base_url = panel_drivers.RedoxDriver._normalize_base(
                    "" if base_url == "-" else base_url)
            if base_url and base_url != "-" and not (
                    ptype == "redox" and
                    base_url == panel_drivers.RedoxDriver.DEFAULT_BASE):
                try:
                    panel_drivers.assert_public_url(base_url,
                                                    allow_lan=bool(allow_lan))
                except panel_drivers.PanelError as e:
                    self.db.set_state(
                        tg_id, "adm_panel_add_step",
                        {"step": "base_url",
                         "fields_enc": self._wizard_enc(fields)})
                    self.tg.send_message(
                        chat_id, f"⚠️ {esc(e)}\nآدرس درست را بفرستید:")
                    return
            elif ptype != "redox":
                base_url = ""
            cur = self.db.run(
                "INSERT INTO panels(name,type,base_url,cred_ref,options,recipe,"
                "username,password,token,api_key,allow_lan,active,created_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (clean("name") or "پنل جدید", ptype, base_url,
                 "REDOX" if ptype == "redox" else "MAIN",
                 json.dumps(opts), json.dumps(recipe), clean("username"),
                 clean("password"), clean("token"), clean("api_key"),
                 allow_lan, 0, now_ts()))
            panel_id = cur.lastrowid
            self._drivers.pop(panel_id, None)
            self.db.audit(tg_id, "panel_add", f"panel={panel_id} {ptype}")
            try:
                ok, msg_text = self.driver_for(panel_id).test_connection()
            except Exception as e:
                ok, msg_text = False, str(e)
            # A panel that cannot connect stays INACTIVE (its plans
            # cannot be sold) until the admin fixes it and a test /
            # reconnect succeeds; the test detail (shop name, credit,
            # billing mode for Redox) is shown either way.
            self.db.run(
                "UPDATE panels SET last_health=?, last_health_ok=?, "
                "active=? WHERE id=?",
                (now_ts(), 1 if ok else 0, 1 if ok else 0, panel_id))
            if ok:
                self.tg.send_message(
                    chat_id, "✅ پنل اضافه و فعال شد. تست اتصال: "
                    f"✅ برقرار است. {esc(msg_text)}")
            else:
                self.tg.send_message(
                    chat_id, "⚠️ پنل ذخیره شد ولی اتصال برقرار نشد و "
                    "فعلاً غیرفعال است (پلن‌هایش فروخته نمی‌شوند):\n"
                    f"🚨 {esc(msg_text)}\n"
                    "مشخصات را از «✏️ ویرایش مشخصات» اصلاح کنید؛ بعد "
                    "از ذخیره، اتصال خودکار دوباره تست و در صورت "
                    "موفقیت پنل فعال می‌شود.")
            return self.admin_panel_detail(chat_id, panel_id)
        if state == "adm_panel_field":
            ok, message = self.update_panel_field(
                tg_id, data["panel_id"], data["field"], text)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_panel_detail(chat_id, data["panel_id"])
        if state == "adm_admin_add":
            ok, message = self.add_admin(tg_id, text.strip())
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_admins(chat_id)
        if state == "adm_card_add":
            parts = [p.strip() for p in text.split("|")]
            ok, message = self.add_card(
                tg_id, parts[0], parts[1] if len(parts) > 1 else "")
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_cards(chat_id)
        if state == "adm_token_rotate":
            ok, message = self.rotate_bot_token(tg_id, text)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_settings(chat_id)
        if state == "adm_stock_add":
            lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
            for line in lines:
                category = "normal"
                for prefix, cat in (("emergency:", "emergency"),
                                    ("اضطراری:", "emergency"),
                                    ("national:", "national"),
                                    ("ملی:", "national")):
                    if line.startswith(prefix):
                        category, line = cat, line[len(prefix):].strip()
                        break
                self.db.run("INSERT INTO stock(panel_id,content,category,"
                            "created_at) VALUES(?,?,?,?)",
                            (data["panel_id"], line, category, now_ts()))
            self.db.audit(tg_id, "stock_add", f"panel={data['panel_id']} n={len(lines)}")
            self.tg.send_message(chat_id, f"✅ {len(lines)} مورد به انبار اضافه شد.")
            return self.admin_panel_detail(chat_id, data["panel_id"])
        if state == "adm_code_add":
            # CODE discount percent max_uses  OR  CODE gift amount max_uses
            parts = text.split()
            try:
                code, kind, value = parts[0].upper(), parts[1], int(parts[2])
                max_uses = int(parts[3]) if len(parts) > 3 else 1
                if kind not in ("discount", "gift") or \
                        not re.fullmatch(r"[A-Za-z0-9_-]{2,24}", code) or \
                        max_uses < 1 or \
                        (kind == "discount" and not 1 <= value <= 100) or \
                        (kind == "gift" and value <= 0):
                    raise ValueError
            except (ValueError, IndexError):
                self.tg.send_message(
                    chat_id, "قالب: «CODE discount 20 100» یا «CODE gift 50000 1»"
                    "\nکد: ۲ تا ۲۴ حرف انگلیسی/عدد/خط تیره.")
                return
            if self.db.one("SELECT 1 FROM codes WHERE code=?", (code,)):
                self.tg.send_message(
                    chat_id, "⚠️ این کد از قبل وجود دارد؛ کد دیگری بفرستید.")
                return
            self.db.run(
                "INSERT INTO codes(code,kind,percent,amount,max_uses,created_at)"
                " VALUES(?,?,?,?,?,?)",
                (code, kind, value if kind == "discount" else 0,
                 value if kind == "gift" else 0, max_uses, now_ts()))
            self.db.audit(tg_id, "code_add", code)
            self.tg.send_message(chat_id, "✅ کد ساخته شد.")
            return self.admin_codes(chat_id)
        if state == "adm_sms_test":
            self.db.set_state(tg_id, "")
            parsed = bank_sms.parse_bank_sms(text)
            if not parsed:
                return self.admin_sms(
                    chat_id, "⚠️ پیامک واریز بانکی تشخیص داده نشد.")
            result = self.process_bank_sms(
                text, source="telegram_test", actor=tg_id,
                preview=True)
            detail = (
                f"🧪 نتیجه تست پیامک:\n"
                f"مبلغ: {fmt_toman(parsed['amount_toman'])}\n"
                + (f"بانک: {esc(parsed['bank'])}\n"
                   if parsed.get("bank") else "")
                + (f"کارت مقصد: ****{parsed['card_last4']}\n"
                   if parsed.get("card_last4") else "")
                + (f"پیگیری: <code>{esc(parsed['tracking'])}</code>\n"
                   if parsed.get("tracking") else "")
                + result["message"])
            live = self.db.setting("sms_auto_enabled", "0") == "1" \
                and self.db.setting("sms_test_mode", "1") != "1"
            if live and result["status"] == "test_match":
                self.db.set_state(tg_id, "adm_sms_confirm",
                                  {"sms_text": text})
                self.tg.send_message(
                    chat_id, detail + "\n\nتأیید واقعی انجام شود؟",
                    kb([[("✅ بله، تأیید کن", "adm_sms_do", "success"),
                         ("لغو", "adm_sms")]]))
                return
            return self.admin_sms(chat_id, detail)
        if state == "adm_owner_transfer":
            self.db.set_state(tg_id, "")
            raw = normalize_digits(text).strip()
            if not raw.isdigit():
                self.tg.send_message(
                    chat_id, "⚠️ آیدی عددی معتبر بفرستید.")
                return self.admin_admins(chat_id)
            self.tg.send_message(
                chat_id,
                f"👑 مالکیت ربات به <code>{raw}</code> منتقل شود؟ "
                "او صاحب کامل ربات و پنل مدیریت می‌شود.",
                kb([[("👑 بله، منتقل کن",
                      f"adm_owner_transfer_confirm:{raw}", "danger"),
                     ("لغو", "adm_admins")]]))
            return
        if state == "adm_loggroup_id":
            raw = normalize_digits(text).strip().replace(" ", "")
            try:
                chat_id_value = int(raw)
            except ValueError:
                self.tg.send_message(
                    chat_id, "⚠️ آیدی گروه باید عدد منفی باشد "
                    "(مثل <code>-1001234567890</code>).")
                return self.admin_log_group(chat_id)
            ok, message = self.set_log_group(tg_id, chat_id_value)
            return self.admin_log_group(
                chat_id, ("✅ " if ok else "⚠️ ") + message)
        if state == "adm_setting":
            ok, message = self.set_setting_validated(tg_id, data["key"], text)
            if not ok:
                self.tg.send_message(chat_id, f"⚠️ {esc(message)}")
            group = SETTING_DEFS.get(data["key"], ("", "system", ""))[1]
            return self.admin_settings_group(chat_id, group)
        if state == "adm_broadcast_text":
            self.db.set_state(tg_id, "adm_broadcast_confirm", {"text": text})
            count = self.db.one("SELECT COUNT(*) c FROM users WHERE banned=0")["c"]
            self.tg.send_message(
                chat_id, f"پیش‌نمایش پیام همگانی برای {count} کاربر:\n\n{esc(text)}",
                kb([[("✅ ارسال", "adm_broadcast_send", "success"), ("❌ لغو", "admin")]]))
            return
        if state == "adm_broadcast_schedule":
            parts = text.split(maxsplit=2)
            try:
                delay_h, segment, body = float(parts[0]), parts[1], parts[2]
                if segment not in ("all", "agents"):
                    raise ValueError
            except (ValueError, IndexError):
                self.tg.send_message(chat_id, "قالب: <code>24 all متن</code>")
                return
            self.db.run("INSERT INTO scheduled_broadcasts(text,segment,send_at,"
                        "created_by) VALUES(?,?,?,?)",
                        (body, segment, now_ts() + int(delay_h * 3600), tg_id))
            self.db.audit(tg_id, "broadcast_scheduled", segment)
            self.tg.send_message(chat_id, "✅ پیام زمان‌دار ثبت شد.")
            return
        if state == "adm_menu_rename":
            ok, message = self.menu_rename(tg_id, data["which"],
                                           data["btn_id"], text)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_menu_button(chat_id, data["which"],
                                          data["btn_id"])
        if state == "adm_menu_add_label":
            ok, label, error = validate_menu_label(text)
            if not ok or label in self._menu_labels_taken():
                self.tg.send_message(
                    chat_id, "⚠️ " + esc(error or
                                         "این نام قبلاً استفاده شده است."))
                return self.admin_menu_edit(chat_id, data["which"])
            self.db.set_state(tg_id, "adm_menu_add_content",
                              {"which": data["which"], "kind": data["kind"],
                               "label": label})
            prompt = {"url": "لینک دکمه را بفرستید. مثال: https://example.com",
                      "text": "متنی که با زدن دکمه برای مشتری ارسال "
                              "می‌شود را بفرستید:",
                      "submenu": "متن زیرمنو را بفرستید:"}[data["kind"]]
            self.tg.send_message(chat_id, prompt)
            return
        if state == "adm_menu_add_content":
            ok, result = self.menu_add_custom(tg_id, data["which"],
                                              data["kind"], data["label"],
                                              text)
            self.tg.send_message(
                chat_id, "✅ دکمه سفارشی اضافه شد." if ok
                else "⚠️ " + esc(result))
            return self.admin_menu_edit(chat_id, data["which"])
        if state == "adm_menu_content":
            ok, message = self.menu_edit_custom_content(
                tg_id, data["which"], data["btn_id"], text)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_menu_button(chat_id, data["which"],
                                          data["btn_id"])
        if state == "adm_menu_btn_emoji":
            layout = self.menu_layout(data["which"])
            found = self._find_menu_button(layout, data["btn_id"])
            if found:
                btn = found[2]
                value = text.strip()
                if value == "-":
                    btn.pop("emoji_id", None)
                elif value.isdigit():
                    btn["emoji_id"] = value
                else:
                    self.tg.send_message(chat_id, "⚠️ شناسه باید عددی باشد.")
                    return self.admin_menu_button(
                        chat_id, data["which"], data["btn_id"])
                self.save_menu_layout(tg_id, data["which"], layout,
                                      f"button emoji {data['btn_id']}")
            return self.admin_menu_button(chat_id, data["which"],
                                          data["btn_id"])
        if state == "adm_ticket_reply":
            ticket = self.db.one("SELECT * FROM tickets WHERE id=?", (data["ticket_id"],))
            if ticket:
                first_reply = ticket["status"] == "open"
                self.notify(ticket["tg_id"],
                            f"✉️ پاسخ پشتیبانی (تیکت #{ticket['id']}):\n{esc(text)}")
                self.db.run("UPDATE tickets SET status='answered' WHERE id=?",
                            (ticket["id"],))
                if first_reply:
                    owner = self.db.one(
                        "SELECT * FROM users WHERE tg_id=?",
                        (ticket["tg_id"],))
                    self.log_ticket_event(
                        ticket["id"], owner or user,
                        ticket["category"], "answered")
                self.tg.send_message(chat_id, "✅ پاسخ ارسال شد.")
            return
        self.show_admin(chat_id, user)

    def spin_wheel(self, chat_id, user):
        if self.db.setting("wheel_enabled") != "1":
            self.tg.send_message(chat_id, "گردونه شانس فعلاً غیرفعال است.")
            return
        if self.rate_limited(user["tg_id"], "wheel", limit=1, window=86400):
            self.tg.send_message(chat_id, "امروز قبلاً گردونه را چرخانده‌اید. 🎡")
            return
        prizes = [int(x) for x in self.db.setting(
            "wheel_prizes_toman", "0").split(",") if x.strip().isdigit()]
        prize = secrets.choice(prizes or [0])
        if prize:
            self.wallet_change(user["tg_id"], prize, "جایزه گردونه شانس")
        self.tg.send_message(
            chat_id, f"🎡 نتیجه گردونه: {fmt_toman(prize)}" if prize
            else "🎡 این بار جایزه‌ای نبود؛ فردا دوباره تلاش کنید.")

    def transfer_wallet(self, from_id, to_id, amount):
        if amount <= 0 or from_id == to_id:
            return False, "مبلغ یا گیرنده نامعتبر است."
        self.db.ensure_user(to_id)
        cur = self.db.conn.execute(
            "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
            (amount, from_id, amount))
        self.db.conn.commit()
        if cur.rowcount != 1:
            return False, "موجودی کافی نیست."
        self.wallet_change(to_id, amount, f"انتقال از کاربر {mask_id(from_id)}")
        self.db.run("INSERT INTO wallet_txns(tg_id,amount,reason,created_at)"
                    " VALUES(?,?,?,?)",
                    (from_id, -amount, f"انتقال به کاربر {mask_id(to_id)}", now_ts()))
        self.db.audit(from_id, "wallet_transfer", f"to={to_id} amount={amount}")
        return True, "انجام شد."

    # -- callbacks ---------------------------------------------------------------
    def handle_callback(self, cb):
        msg = cb.get("message") or {}
        if msg.get("message_id") and (msg.get("chat") or {}).get("id"):
            try:
                self.tg._nav_edit = (msg["chat"]["id"], msg["message_id"])
            except Exception:
                pass
        try:
            return self._handle_callback(cb)
        except (ValueError, IndexError, KeyError, TypeError):
            # Stale/malformed button from an old message: explain,
            # don't die silently.
            try:
                self.tg._nav_edit = None
            except Exception:
                pass
            chat_id = (msg.get("chat") or {}).get("id")
            if chat_id:
                self.tg.send_message(
                    chat_id,
                    "این دکمه قدیمی شده است. از منوی اصلی ادامه بدهید 👇",
                    kb([[("🏠 خانه", "home")]]))

    def handle_group_callback(self, cb, tg_id, username, first_name,
                              chat_id, action, parts):
        """Buttons inside the log group: only receipt approve/reject
        and ticket-reply, only in the configured log group, only by
        admins. Everything else is silently ignored (a popup for a
        non-admin pressing an admin button; no group message)."""
        try:
            self.tg._nav_edit = None  # never edit-in-place in a group
        except Exception:
            pass
        if action not in ("adm_approve", "adm_reject",
                          "adm_ticket_reply") or \
                chat_id != self.log_group_id():
            if cb.get("id") not in (None, "0"):
                self.tg.answer_callback(cb.get("id"))
            return
        if not self.is_admin(tg_id):
            if cb.get("id") not in (None, "0"):
                self.tg.answer_callback(
                    cb.get("id"),
                    "⛔ فقط ادمین‌ها می‌توانند این دکمه را بزنند.")
            return
        if cb.get("id") not in (None, "0"):
            self.tg.answer_callback(cb.get("id"))
        user = self.db.ensure_user(tg_id, username, first_name)
        if action == "adm_ticket_reply":
            # The reply text is collected in the admin's private
            # chat, never in the group.
            self.db.set_state(tg_id, "adm_ticket_reply",
                              {"ticket_id": int(parts[1])})
            if not self.notify(
                    tg_id, f"✉️ پاسخ تیکت #{parts[1]} را همین‌جا "
                    "بنویسید:"):
                self.db.set_state(tg_id, "")
            return
        msg = cb.get("message") or {}
        self._receipt_cb = (
            chat_id, msg.get("message_id"),
            msg.get("caption") or msg.get("text") or "",
            bool(msg.get("caption") or msg.get("photo")))
        return self.handle_admin_callback(chat_id, user, action, parts)

    def _handle_callback(self, cb):
        tg_id, username, first_name = self._sender(cb)
        chat = ((cb.get("message") or {}).get("chat") or {})
        chat_id = chat.get("id", tg_id)
        data = cb.get("data") or ""
        parts = data.split(":")
        action = parts[0]
        if chat.get("type") in ("group", "supergroup", "channel"):
            return self.handle_group_callback(
                cb, tg_id, username, first_name, chat_id, action, parts)
        if cb.get("id") not in (None, "0"):
            self.tg.answer_callback(cb.get("id"))
        existed = self.db.one("SELECT 1 FROM users WHERE tg_id=?",
                              (tg_id,))
        user = self.db.ensure_user(tg_id, username, first_name)
        if not existed:
            self.log_new_user(user)
        if action in ("adm_approve", "adm_reject"):
            msg = cb.get("message") or {}
            self._receipt_cb = (
                chat_id, msg.get("message_id"),
                msg.get("caption") or msg.get("text") or "",
                bool(msg.get("caption") or msg.get("photo")))
        if user["banned"] and not self.is_admin(tg_id):
            self.tg.send_message(chat_id, "⛔ دسترسی شما محدود شده است.")
            return
        if not self.is_admin(tg_id) and \
                self.db.setting("maintenance_mode") == "1":
            self.tg.send_message(chat_id, "🛠 ربات موقتاً در حال به‌روزرسانی است.")
            return
        # Navigating away cancels any half-finished input flow, so the
        # next plain text is not swallowed as e.g. a receipt/last4.
        # (discount_ready survives: it is meant for the next checkout.)
        if action in ("home", "admin", "buy", "services", "wallet",
                      "support", "faq", "orders", "agent_panel", "code",
                      "referral", "test", "custom_plan", "wheel") or \
                (action.startswith(("builder_", "adm_")) and action not in
                 ("builder_renew_confirm", "builder_transfer_confirm",
                  "adm_builder_broadcast_confirm", "adm_sms_do",
                  "wallet_transfer_confirm") and
                 not action.startswith(("adm_cpw", "adm_plan_wiz"))):
            if (user["state"] or "") not in ("", "discount_ready"):
                self.db.set_state(tg_id, "")
                user = self.db.one("SELECT * FROM users WHERE tg_id=?",
                                   (tg_id,))
        if self.builder_mode and action.startswith("builder_"):
            return self.handle_builder_callback(chat_id, user, action, parts)
        # customer actions
        if action == "home":
            return self.show_main(chat_id, user)
        if action == "buy":
            return self.show_categories(chat_id, user)
        if action == "cat":
            arg = ":".join(parts[1:])
            if parts[1].isdigit():  # v3.0.0 index form (+ optional page)
                cats = [c["category"] for c in self.db.all(
                    "SELECT DISTINCT category FROM plans WHERE active=1 "
                    "ORDER BY category")]
                idx = int(parts[1])
                arg = cats[idx] if idx < len(cats) else ""
                page = int(parts[2]) if len(parts) > 2 else 0
                return self.show_plans(chat_id, user, arg, page, idx)
            return self.show_plans(chat_id, user, arg)
        if action == "kindcat":
            return self.show_plans_by_kind(
                chat_id, user, parts[1] if len(parts) > 1 else "",
                int(parts[2]) if len(parts) > 2 and
                parts[2].isdigit() else 0)
        if action == "plan":
            return self.show_plan_detail(chat_id, user, int(parts[1]))
        if action == "pay_card":
            return self.checkout_card(chat_id, user, int(parts[1]), parts[2])
        if action == "pay_wallet":
            return self.checkout_wallet(chat_id, user, int(parts[1]), parts[2])
        if action == "pay_gateway" and len(parts) >= 4:
            data = self.db.state_data(user)
            if data.get("nonce") != parts[2]:
                self.tg.send_message(chat_id, "این سفارش منقضی شده؛ دوباره شروع کنید.")
                return
            if parts[3] not in self.active_gateways():
                self.tg.send_message(
                    chat_id, "⚠️ این درگاه فعال نیست؛ روش دیگری انتخاب کنید.")
                return
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (int(parts[1]),))
            if not plan or not plan["active"] or \
                    not self.panel_healthy(plan["panel_id"]):
                self.tg.send_message(
                    chat_id, "⚠️ این سرویس موقتاً در دسترس نیست و "
                             "مبلغی از شما گرفته نشد.")
                return
            price = data.get("price", self.plan_price(user, plan))
            if data.get("discount_code") and \
                    not self.consume_code(data["discount_code"]):
                self.tg.send_message(chat_id, "کد تخفیف دیگر معتبر نیست.")
                return
            self.db.set_state(tg_id, "")
            order = self.create_order(
                tg_id, "buy", price, plan=plan, panel_id=plan["panel_id"],
                paid_via=f"gateway:{parts[3]}",
                discount_code=data.get("discount_code", ""))
            return self.start_gateway_payment(chat_id, user, order, parts[3])
        if action == "orders":
            return self.show_orders(chat_id, user)
        if action == "order":
            return self.show_order_detail(chat_id, user, int(parts[1]))
        if action == "agent_panel":
            return self.show_agent_panel(chat_id, user)
        if action == "wallet":
            return self.show_wallet(chat_id, user)
        if action == "topup":
            return self.start_topup(chat_id, user, int(parts[1]))
        if action == "topup_custom":
            self.db.set_state(tg_id, "awaiting_topup_amount")
            self.tg.send_message(chat_id, "مبلغ شارژ را به تومان بفرستید:",
                                 kb([[("❌ لغو", "home")]]))
            return
        if action == "services":
            return self.show_services(
                chat_id, user, int(parts[1]) if len(parts) > 1 else 0)
        if action == "svc":
            return self.show_service(chat_id, user, int(parts[1]))
        if action == "svc_more":
            return self.show_service_more(chat_id, user, int(parts[1]))
        if action == "card":
            return self.send_service_card(chat_id, user, int(parts[1]))
        if action in ("svc_qr", "svc_wg", "svc_chart", "svc_revoke",
                      "svc_revoke_confirm", "svc_reset",
                      "svc_reset_confirm", "svc_pause", "svc_pause_confirm",
                      "svc_resume", "svc_resume_confirm", "extra_device",
                      "extra_device_wallet", "extra_device_card"):
            service = self.db.one(
                "SELECT * FROM services WHERE id=? AND tg_id=?",
                (int(parts[1]), tg_id))
            if not service:
                self.tg.send_message(chat_id, "سرویس پیدا نشد.")
                return
            if action == "svc_qr":
                if not self.send_qr(chat_id, service["sub_url"]):
                    self.tg.send_message(chat_id, "⚠️ ساخت QR ممکن نشد.")
                return
            if action == "svc_wg":
                if not self.send_wireguard_file(chat_id, service):
                    self.tg.send_message(
                        chat_id, "⚠️ کانفیگ وایرگارد در این سرویس پیدا نشد.")
                return
            if action == "svc_chart":
                points = [(r["created_at"], r["used_bytes"] / GB)
                          for r in self.db.all(
                              "SELECT * FROM usage_snapshots WHERE "
                              "service_id=? ORDER BY id DESC LIMIT 30",
                              (service["id"],))][::-1]
                if not points:
                    points = [(now_ts(), 0)]
                try:
                    self.tg.send_photo_bytes(
                        chat_id, "usage-chart.png",
                        usage_chart_png(points),
                        caption=f"📈 نمودار مصرف سرویس #{service['id']}")
                except Exception:
                    self.tg.send_message(chat_id, "⚠️ ساخت نمودار ممکن نشد.")
                return
            if action == "svc_revoke":
                self.tg.send_message(
                    chat_id, "🔀 لینک اشتراک فعلی باطل و لینک جدید ساخته "
                             "شود؟ لینک قبلی دیگر کار نمی‌کند.",
                    kb([[("✅ بله، تغییر بده",
                          f"svc_revoke_confirm:{service['id']}", "success"),
                         ("لغو", f"svc:{service['id']}")]]))
                return
            if action == "svc_revoke_confirm":
                ok, result = self.revoke_service_link(
                    tg_id, service["id"], owner_id=tg_id)
                self.tg.send_message(
                    chat_id, ("✅ لینک جدید اشتراک:\n<code>"
                              f"{esc(result)}</code>") if ok and result
                    else ("✅ لینک اشتراک تغییر کرد." if ok
                          else f"⚠️ {esc(result)}"))
                if ok and result:
                    self.send_qr(chat_id, result, "📷 QR لینک جدید")
                return
            if action == "svc_reset":
                allowed, quote_text = self.customer_reset_quote(service)
                if not allowed:
                    self.tg.send_message(chat_id, f"⚠️ {esc(quote_text)}")
                    return
                self.tg.send_message(
                    chat_id, esc(quote_text),
                    kb([[("✅ بله، ریست کن",
                          f"svc_reset_confirm:{service['id']}", "success"),
                         ("لغو", f"svc:{service['id']}")]]))
                return
            if action in ("svc_pause", "svc_resume"):
                verb = "متوقف" if action == "svc_pause" else "دوباره فعال"
                self.tg.send_message(
                    chat_id, f"سرویس {verb} شود؟",
                    kb([[("✅ بله",
                          f"{action}_confirm:{service['id']}", "success"),
                         ("لغو", f"svc:{service['id']}")]]))
                return
            if action in ("svc_reset_confirm", "svc_pause_confirm",
                          "svc_resume_confirm"):
                verb = action.split("_")[1]
                ok, message = self.customer_service_action(
                    tg_id, service["id"], verb, owner_id=tg_id)
                self.tg.send_message(
                    chat_id, ("✅ " if ok else "⚠️ ") + esc(message),
                    kb([[("🔙 سرویس", f"svc:{service['id']}")]]))
                return
            # extra device purchase (1 device)
            if service_kind_of(service) in ("unlimited", "proxy",
                                            "dns"):
                self.tg.send_message(
                    chat_id, "دستگاه اضافه برای این نوع سرویس "
                             "فروخته نمی‌شود.")
                return
            if self.db.setting("extra_devices_enabled", "1") != "1":
                self.tg.send_message(chat_id, "دستگاه اضافه غیرفعال است.")
                return
            price = discounted(
                int(self.db.setting("extra_price_per_device", "20000") or 0),
                user["discount_percent"])
            if action == "extra_device":
                nonce = secrets.token_hex(4)
                self.db.set_state(tg_id, "checkout",
                                  {"nonce": nonce, "price": price})
                self.tg.send_message(
                    chat_id, f"📱 یک دستگاه اضافه: {fmt_toman(price)}\n"
                             f"موجودی کیف پول: {fmt_toman(user['wallet'])}",
                    kb([[("👛 کیف پول",
                          f"extra_device_wallet:{service['id']}:{nonce}"),
                         ("💳 کارت‌به‌کارت",
                          f"extra_device_card:{service['id']}:{nonce}")],
                        [("🔙 سرویس", f"svc:{service['id']}")]]))
                return
            if action == "extra_device_wallet":
                return self.checkout_wallet(
                    chat_id, user, None, parts[2] if len(parts) > 2 else "",
                    kind="extra_device", service=service, gb=1, amount=price)
            if not self._card_guard(chat_id, user,
                                    parts[2] if len(parts) > 2 else ""):
                return
            order = self.create_order(
                tg_id, "extra_device", price, service=service, gb=1,
                panel_id=service["panel_id"], paid_via="card")
            return self.start_card_payment(chat_id, user, order)
        if action in ("renew", "reserve"):
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if not service:
                return
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (service["plan_id"],)) if service["plan_id"] else None
            if action == "reserve" and \
                    service_kind_of(service) == "unlimited":
                self.tg.send_message(
                    chat_id, "رزرو برای پلن نامحدود نیست؛ تمدیدش با "
                             "خرید پلن جدید و لینک تازه انجام می‌شود.")
                return
            amount = self.service_renew_amount(user, service, plan)
            nonce = secrets.token_hex(4)
            self.db.set_state(tg_id, "checkout", {"nonce": nonce, "price": amount})
            label = "تمدید" if action == "renew" else "رزرو تمدید"
            note = ""
            if service_kind_of(service) == "unlimited":
                label = "خرید پلن نامحدود جدید"
                note = ("\n♾️ پلن نامحدود تمدید مستقیم ندارد؛ پلن "
                        "جدید با لینک تازه تحویل می‌شود و پلن فعلی "
                        "تا پایان مدتش کار می‌کند و حذف نمی‌شود.")
            self.tg.send_message(
                chat_id, f"{label} سرویس #{service['id']}: "
                         f"{fmt_toman(amount)}{note}",
                kb([[("👛 کیف پول",
                      f"{action}_wallet:{service['id']}:{nonce}")],
                    [("💳 کارت‌به‌کارت", f"{action}_card:{service['id']}:{nonce}")]]))
            return
        if action in ("renew_wallet", "reserve_wallet", "renew_card", "reserve_card"):
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if not service:
                return
            kind = "renew" if action.startswith("renew") else "reserve"
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (service["plan_id"],)) if service["plan_id"] else None
            amount = self.service_renew_amount(user, service, plan)
            if service_kind_of(service) == "unlimited":
                # Renew = buy a new unlimited plan (new link); the
                # old paid plan stays untouched until its expiry.
                if kind == "reserve":
                    self.tg.send_message(
                        chat_id, "رزرو برای پلن نامحدود نیست.")
                    return
                if action.endswith("_wallet"):
                    return self.checkout_wallet(
                        chat_id, user, service["plan_id"], parts[2],
                        kind="buy", service=service,
                        gb=0, days=service["days"], amount=amount)
                if not self._card_guard(chat_id, user, parts[2]):
                    return
                order = self.create_order(
                    tg_id, "buy", amount, plan=plan, service=service,
                    gb=0, days=service["days"],
                    panel_id=service["panel_id"], paid_via="card")
                return self.start_card_payment(chat_id, user, order)
            if action.endswith("_wallet"):
                return self.checkout_wallet(
                    chat_id, user, service["plan_id"], parts[2], kind=kind,
                    service=service, gb=service["gb"], days=service["days"],
                    amount=amount, reserve_for=service["id"])
            if not self._card_guard(chat_id, user, parts[2]):
                return
            order = self.create_order(
                tg_id, kind, amount, service=service, gb=service["gb"],
                days=service["days"], panel_id=service["panel_id"], paid_via="card",
                reserve_for=service["id"])
            if kind == "reserve":
                # Paid reserve waits for activation after receipt approval:
                # approval moves it to 'reserved' (see adm_approve).
                pass
            return self.start_card_payment(chat_id, user, order)
        if action == "extra":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if not service:
                return
            if service_kind_of(service) == "unlimited":
                self.tg.send_message(
                    chat_id, "پلن نامحدود حجم ندارد که اضافه شود.")
                return
            rows = [[(f"➕ {gb} گیگ — {fmt_toman(self.extra_price(user, gb))}",
                      f"extra_buy:{service['id']}:{gb}")] for gb in (5, 10, 20, 50)]
            self.tg.send_message(chat_id, "حجم اضافه را انتخاب کنید:", kb(rows))
            return
        if action == "extra_buy":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            gb = float(parts[2])
            if gb not in (5, 10, 20, 50):
                self.tg.send_message(chat_id, "حجم انتخابی معتبر نیست.")
                return
            amount = self.extra_price(user, gb)
            nonce = secrets.token_hex(4)
            self.db.set_state(tg_id, "checkout", {"nonce": nonce, "price": amount})
            self.tg.send_message(
                chat_id, f"خرید {gb:g} گیگ اضافه: {fmt_toman(amount)}",
                kb([[("👛 کیف پول", f"extra_wallet:{service['id']}:{gb}:{nonce}")],
                    [("💳 کارت‌به‌کارت",
                      f"extra_card:{service['id']}:{gb}:{nonce}")]]))
            return
        if action == "extra_wallet":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if float(parts[2]) not in (5, 10, 20, 50):
                return
            return self.checkout_wallet(
                chat_id, user, None, parts[3], kind="extra", service=service,
                gb=float(parts[2]),
                amount=self.extra_price(user, float(parts[2])))
        if action == "extra_card":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            gb = float(parts[2])
            if gb not in (5, 10, 20, 50) or not self._card_guard(
                    chat_id, user, parts[3] if len(parts) > 3 else ""):
                return
            order = self.create_order(tg_id, "extra", self.extra_price(user, gb),
                                      service=service, gb=gb,
                                      panel_id=service["panel_id"], paid_via="card")
            return self.start_card_payment(chat_id, user, order)
        if action == "extra_time":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if not service:
                return
            if service_kind_of(service) == "unlimited":
                self.tg.send_message(
                    chat_id, "پلن نامحدود زمان اضافه ندارد؛ تمدیدش "
                             "خرید پلن جدید است.")
                return
            rows = [[(f"⏳ {days} روز — {fmt_toman(self.extra_time_price(user, days))}",
                      f"extra_time_buy:{service['id']}:{days}")]
                    for days in (7, 30, 90)]
            self.tg.send_message(chat_id, "زمان اضافه را انتخاب کنید:", kb(rows))
            return
        if action == "extra_time_buy":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            days = int(parts[2])
            if days not in (7, 30, 90):
                self.tg.send_message(chat_id, "مدت انتخابی معتبر نیست.")
                return
            amount = self.extra_time_price(user, days)
            nonce = secrets.token_hex(4)
            self.db.set_state(tg_id, "checkout", {"nonce": nonce, "price": amount})
            self.tg.send_message(
                chat_id, f"خرید {days} روز اضافه: {fmt_toman(amount)}",
                kb([[("👛 کیف پول",
                      f"extra_time_wallet:{service['id']}:{days}:{nonce}")],
                    [("💳 کارت‌به‌کارت",
                      f"extra_time_card:{service['id']}:{days}:{nonce}")]]))
            return
        if action == "extra_time_wallet":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if int(parts[2]) not in (7, 30, 90):
                return
            return self.checkout_wallet(
                chat_id, user, None, parts[3], kind="extra_time",
                service=service, days=int(parts[2]),
                amount=self.extra_time_price(user, int(parts[2])))
        if action == "extra_time_card":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            days = int(parts[2])
            if days not in (7, 30, 90) or not self._card_guard(
                    chat_id, user, parts[3] if len(parts) > 3 else ""):
                return
            order = self.create_order(
                tg_id, "extra_time", self.extra_time_price(user, days),
                service=service, days=days, panel_id=service["panel_id"],
                paid_via="card")
            return self.start_card_payment(chat_id, user, order)
        if action == "test":
            return self.claim_test(chat_id, user)
        if action == "test_panel":
            return self.do_claim_test(chat_id, user, int(parts[1]))
        if action == "code":
            self.db.set_state(tg_id, "awaiting_code")
            self.tg.send_message(chat_id, "کد هدیه یا تخفیف را بفرستید:",
                                 kb([[("❌ لغو", "home")]]))
            return
        if action == "referral":
            if self.db.setting("referral_enabled", "1") != "1":
                self.tg.send_message(
                    chat_id, "👥 زیرمجموعه‌گیری فعلاً غیرفعال است.",
                    kb([[("🏠 خانه", "home")]]))
                return
            reward = int(self.db.setting("referral_reward_toman", "0") or 0)
            self.tg.send_message(
                chat_id,
                f"👥 کد دعوت شما: <code>{esc(user['referral_code'])}</code>\n"
                "دوستانتان با لینک ربات و این کد وارد شوند: "
                f"<code>/start ref_{tg_id}</code>\n"
                + (f"پاداش اولین خرید دوست: {fmt_toman(reward)}" if reward
                   else "پاداش معرفی فعلاً غیرفعال است."),
                kb([[("🏠 خانه", "home")]]))
            return
        if action == "support":
            return self.show_support_categories(chat_id, user)
        if action == "ticket_cat":
            cats = (["ساخت ربات", "پرداخت و کیف پول", "مشکل ربات من",
                     "سایر"] if self.builder_mode else
                    [c.strip() for c in
                     self.db.setting("support_categories").split(",")
                     if c.strip()])
            category = cats[int(parts[1])] if int(parts[1]) < len(cats) else "سایر"
            self.db.set_state(tg_id, "awaiting_support", {"category": category})
            self.tg.send_message(
                chat_id, f"موضوع «{esc(category)}» — پیام خود را بنویسید:",
                kb([[("❌ لغو", "home")]]))
            return
        if action == "faq":
            self.tg.send_message(
                chat_id, esc(self.db.setting("faq_text")),
                kb([[("🆘 پشتیبانی", "support")], [("🏠 خانه", "home")]]))
            return
        if action == "custom_plan":
            return self.show_custom_kinds(chat_id, user)
        if action == "custom_kind":
            kind = parts[1] if len(parts) > 1 else ""
            if kind not in CUSTOM_KINDS:
                return self.show_custom_kinds(chat_id, user)
            return self.prompt_custom_gb(chat_id, user, kind)
        if action == "custom_renew":
            service = self.db.one(
                "SELECT * FROM services WHERE id=? AND tg_id=?",
                (int(parts[1]), tg_id))
            if not service:
                self.tg.send_message(chat_id, "سرویس پیدا نشد.")
                return
            return self.prompt_custom_gb(
                chat_id, user, service_kind_of(service), service)
        if action == "custom_days":
            data = self.db.state_data(user)
            if user["state"] != "awaiting_custom_days" or \
                    data.get("kind") != (parts[1] if len(parts) > 1
                                         else ""):
                self.tg.send_message(
                    chat_id, "این انتخاب منقضی شده؛ دوباره از حجم "
                             "دلخواه شروع کنید.",
                    kb([[("🎛 حجم دلخواه", "custom_plan")],
                        [("🏠 خانه", "home")]]))
                return
            return self.show_custom_preview(
                chat_id, user, data["kind"], float(data["gb"]),
                int(parts[2]), data.get("service_id"))
        if action == "custom_reserve":
            data = self.db.state_data(user)
            spec = data.get("custom") or {}
            if not spec or data.get("nonce") != parts[1]:
                self.tg.send_message(chat_id, "این سفارش منقضی شده است.")
                return
            return self.show_custom_preview(
                chat_id, user, spec["kind"], float(spec["gb"]),
                int(spec["days"]), spec.get("service_id"),
                reserve=True)
        if action == "custom_pay":
            # custom_pay:wallet|card:<nonce> |
            # custom_pay:gateway:<nonce>:<gateway>
            method = parts[1] if len(parts) > 1 else ""
            nonce = parts[2] if len(parts) > 2 else ""
            gateway = parts[3] if len(parts) > 3 else ""
            if method not in ("wallet", "card", "gateway"):
                return self.show_custom_kinds(chat_id, user)
            return self.checkout_custom(
                chat_id, user, method, nonce, gateway)
        if action == "wallet_transfer_confirm" and len(parts) > 1:
            data = self.db.state_data(user)
            if user["state"] != "wallet_transfer_confirm" or \
                    data.get("nonce") != parts[1]:
                self.tg.send_message(chat_id, "این تأیید منقضی شده است.")
                return
            self.db.set_state(tg_id, "")
            ok, msg = self.transfer_wallet(
                tg_id, int(data["target"]), int(data["amount"]))
            self.tg.send_message(
                chat_id, ("✅ انتقال انجام شد." if ok
                          else f"⚠️ {esc(msg)}"),
                kb([[("💳 کیف پول", "wallet")], [("🏠 خانه", "home")]]))
            return
        if action == "wallet_transfer":
            self.db.set_state(tg_id, "awaiting_wallet_transfer")
            self.tg.send_message(
                chat_id, "آیدی عددی گیرنده و مبلغ را بفرستید: <code>123456 50000</code>",
                kb([[("❌ لغو", "home")]]))
            return
        if action == "wheel":
            return self.spin_wheel(chat_id, user)
        if action == "svc_transfer":
            self.db.set_state(tg_id, "awaiting_svc_transfer",
                              {"service_id": int(parts[1])})
            self.tg.send_message(chat_id, "آیدی عددی کاربر مقصد را بفرستید:",
                                 kb([[("❌ لغو", "home")]]))
            return
        if action == "svc_autorenew":
            service = self.db.one("SELECT * FROM services WHERE id=? AND tg_id=?",
                                  (int(parts[1]), tg_id))
            if service:
                self.db.run("UPDATE services SET auto_renew=1-auto_renew WHERE id=?",
                            (service["id"],))
                self.tg.send_message(chat_id, "🔄 وضعیت تمدید خودکار تغییر کرد.")
            return
        if action == "import_service":
            self.db.set_state(tg_id, "awaiting_import")
            self.tg.send_message(
                chat_id, "لینک اشتراک سرویس موجود را بفرستید تا به حسابتان اضافه شود:",
                kb([[("❌ لغو", "home")]]))
            return
        if action == "menu_custom" and len(parts) >= 3:
            return self.handle_custom_menu_button(
                chat_id, user, parts[1], parts[2])
        # admin actions (guarded)
        if action.startswith("adm_") or action == "admin":
            if not self.is_admin(tg_id):
                self.tg.send_message(chat_id, "⛔ فقط مدیریت.")
                return
            return self.handle_admin_callback(chat_id, user, action, parts)
        self.show_main(chat_id, user)

    def handle_admin_callback(self, chat_id, user, action, parts):
        tg_id = user["tg_id"]
        if action.startswith("adm_cpw"):
            return self._cpw_callback(chat_id, user, action, parts)
        if action.startswith("adm_plan_wiz"):
            return self.plan_wizard_callback(chat_id, user, action, parts)
        if action == "admin":
            return self.show_admin(chat_id, user)
        if action.startswith("adm_sec_"):
            return self.admin_section(chat_id, user, action[len("adm_sec_"):])
        if action == "adm_setup":
            return self.admin_setup(chat_id)
        if action == "adm_tickets":
            # adm_tickets[:all][:page]
            rest = parts[1:]
            show_all = bool(rest and rest[0] == "all")
            if show_all:
                rest = rest[1:]
            return self.admin_tickets(
                chat_id, int(rest[0]) if rest and rest[0].isdigit() else 0,
                show_all)
        if action == "adm_ticket":
            return self.admin_ticket_detail(chat_id, int(parts[1]))
        if action == "adm_ticket_close":
            self.db.run("UPDATE tickets SET status='closed' WHERE id=?",
                        (int(parts[1]),))
            self.db.audit(tg_id, "ticket_closed", f"ticket={parts[1]}")
            self.tg.send_message(chat_id, "✅ تیکت بسته شد.")
            return self.admin_tickets(chat_id)
        if action == "adm_audit":
            return self.admin_audit(
                chat_id, int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0)
        if action == "adm_health":
            return self.admin_health(chat_id)
        if action == "adm_health_test":
            results = []
            for panel in self.db.all("SELECT * FROM panels WHERE active=1"):
                if not self.panel_is_configured(panel):
                    results.append(
                        f"⚪ {esc(panel['name'])}: تنظیم نشده")
                    continue
                try:
                    ok, message = self.driver_for(panel["id"]).test_connection()
                except Exception as exc:
                    ok, message = False, str(exc)
                was_ok = panel["last_health_ok"]
                self.db.run(
                    "UPDATE panels SET last_health=?, last_health_ok=? WHERE id=?",
                    (now_ts(), 1 if ok else 0, panel["id"]))
                if not ok and was_ok != 0:
                    self.log_panel_event(panel, False, message)
                elif ok and was_ok == 0:
                    self.log_panel_event(panel, True, message)
                credit = getattr(self._drivers.get(panel["id"]),
                                 "last_credit_gb", None)
                if credit is not None and (
                        (panel["type"] or "").lower() == "redox" or
                        self._cpw_is_custom_panel(panel)):
                    self.check_low_credit(panel, credit)
                results.append(f"{'✅' if ok else '🚨'} {esc(panel['name'])}: "
                               f"{esc(str(message)[:220])}")
            self.db.audit(tg_id, "health_test_all", f"panels={len(results)}")
            self.tg.send_message(chat_id, "\n".join(results)
                                 or "پنل فعالی برای تست نیست.")
            return self.admin_health(chat_id)
        if action == "adm_stock":
            return self.admin_stock(
                chat_id, int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0)
        if action == "adm_stock_del":
            item = self.db.one("SELECT * FROM stock WHERE id=?", (int(parts[1]),))
            if item:
                self.tg.send_message(
                    chat_id,
                    f"🗑 حذف قلم انبار #{item['id']} ({esc(item['category'])}) "
                    "قطعی است؟ این لینک دیگر فروخته نمی‌شود.",
                    kb([[("🗑 بله، حذف کن", f"adm_stock_del_confirm:{item['id']}", "danger"),
                         ("لغو", "adm_stock")]]))
            return
        if action == "adm_stock_del_confirm":
            self.db.run("DELETE FROM stock WHERE id=? AND status='available'",
                        (int(parts[1]),))
            self.db.audit(tg_id, "stock_deleted", f"stock={parts[1]}")
            return self.admin_stock(chat_id)
        if action == "adm_agents":
            return self.admin_agents(
                chat_id, int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0)
        if action == "adm_order":
            return self.admin_order_detail(chat_id, int(parts[1]))
        if action == "adm_code":
            return self.admin_code_detail(chat_id, ":".join(parts[1:]))
        if action == "adm_code_toggle":
            code = ":".join(parts[1:])
            self.db.run("UPDATE codes SET active=1-active WHERE code=?", (code,))
            self.db.audit(tg_id, "code_toggle", code)
            return self.admin_code_detail(chat_id, code)
        if action == "adm_code_del":
            code = ":".join(parts[1:])
            self.tg.send_message(
                chat_id, f"🗑 حذف کد <code>{esc(code)}</code> قطعی است؟",
                kb([[("🗑 بله، حذف کن", f"adm_code_del_confirm:{code}", "danger"),
                     ("لغو", f"adm_code:{code}")]]))
            return
        if action == "adm_code_del_confirm":
            code = ":".join(parts[1:])
            self.db.run("DELETE FROM codes WHERE code=?", (code,))
            self.db.audit(tg_id, "code_deleted", code)
            return self.admin_codes_list(chat_id)
        if action == "adm_broadcast_list":
            return self.admin_broadcast_list(chat_id)
        if action == "adm_broadcast_cancel":
            self.db.run("DELETE FROM scheduled_broadcasts WHERE id=? AND sent=0",
                        (int(parts[1]),))
            self.db.audit(tg_id, "broadcast_cancelled", f"id={parts[1]}")
            self.tg.send_message(chat_id, "✅ پیام زمان‌دار لغو شد.")
            return self.admin_broadcast_list(chat_id)
        if action == "adm_receipts":
            return self.admin_receipts(chat_id)
        if action == "adm_stats":
            return self.admin_stats_detail(chat_id)
        if action == "adm_approve":
            order = self.db.one("SELECT * FROM orders WHERE id=?",
                                (int(parts[1]),))
            ok, msg = self.approve_order(int(parts[1]), actor=tg_id)
            if ok:
                self._update_receipt_message(
                    f"✅ تأیید شد — ادمین <code>{tg_id}</code>")
            else:
                # Keep the buttons: the admin may retry from here.
                self._receipt_cb = None
            # In the log group never echo the provision result: for
            # a new service it IS the customer's subscription link.
            shown = ("سفارش انجام و تحویل شد." if ok else
                     "تحویل ناموفق بود؛ از پنل مدیریت دوباره تلاش کنید.") \
                if chat_id and chat_id < 0 else msg
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ")
                                 + esc(shown))
            return
        if action == "adm_reject":
            cur = self.db.conn.execute(
                "UPDATE orders SET status='rejected', updated_at=? WHERE id=? "
                "AND status IN ('pending_review','awaiting_receipt','provision_failed')",
                (now_ts(), int(parts[1])))
            self.db.conn.commit()
            if cur.rowcount == 1:
                order = self.db.one("SELECT * FROM orders WHERE id=?", (int(parts[1]),))
                self.db.audit(tg_id, "receipt_rejected", f"order={parts[1]}")
                if self.builder_mode and order["kind"] == "builder_create" \
                        and order["tenant_id"]:
                    self.db.run(
                        "DELETE FROM tenants WHERE id=? AND "
                        "status='pending_payment'", (order["tenant_id"],))
                self.notify(order["tg_id"],
                            "❌ رسید شما تأیید نشد. برای پیگیری با پشتیبانی در تماس باشید.")
                self.log_order_event(order, "rejected")
                self._update_receipt_message(
                    f"❌ رد شد — ادمین <code>{tg_id}</code>")
            else:
                self._receipt_cb = None
            self.tg.send_message(chat_id, "رد شد.")
            return
        if action == "adm_users":
            return self.admin_users(
                chat_id, page=int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_user":
            return self.admin_user_detail(chat_id, int(parts[1]))
        if action == "adm_add_user":
            self.db.set_state(tg_id, "adm_add_user")
            self.tg.send_message(
                chat_id, "آیدی عددی کاربر را بفرستید (اختیاری: یوزرنیم و یادداشت):\n"
                         "مثال: <code>123456789 ali مشتری حضوری</code>")
            return
        if action == "adm_user_search":
            self.db.set_state(tg_id, "adm_user_search")
            self.tg.send_message(chat_id, "آیدی، یوزرنیم یا نام سرویس پنل را بفرستید:")
            return
        if action == "adm_wallet_adj":
            self.db.set_state(tg_id, "adm_wallet_adj", {"target": int(parts[1])})
            self.tg.send_message(chat_id, "مبلغ (مثبت/منفی) و دلیل را بفرستید:\n"
                                          "مثال: <code>50000 شارژ دستی</code>")
            return
        if action == "adm_discount":
            self.db.set_state(tg_id, "adm_discount", {"target": int(parts[1])})
            self.tg.send_message(chat_id, "درصد تخفیف (۰ تا ۱۰۰) را بفرستید:")
            return
        if action == "adm_agent":
            self.db.set_state(tg_id, "adm_agent", {"target": int(parts[1])})
            self.tg.send_message(
                chat_id, "برای نماینده کردن: <code>1 قیمت_هر_گیگ</code>\n"
                         "برای حذف نمایندگی: <code>0</code>")
            return
        if action == "adm_ban":
            target = self.db.one("SELECT banned FROM users WHERE tg_id=?",
                                 (int(parts[1]),))
            if target and not target["banned"]:
                self.tg.send_message(
                    chat_id,
                    f"⛔ کاربر {parts[1]} مسدود شود؟ دیگر نمی‌تواند از ربات "
                    "استفاده کند (قابل برگشت است).",
                    kb([[("⛔ بله، مسدود کن", f"adm_ban_confirm:{parts[1]}", "danger"),
                         ("لغو", f"adm_user:{parts[1]}")]]))
                return
            self.admin_set_ban(tg_id, int(parts[1]), False)
            return self.admin_user_detail(chat_id, int(parts[1]))
        if action == "adm_ban_confirm":
            self.admin_set_ban(tg_id, int(parts[1]), True)
            return self.admin_user_detail(chat_id, int(parts[1]))
        if action == "adm_create_svc":
            self.db.set_state(tg_id, "adm_create_svc", {"target": int(parts[1])})
            self.tg.send_message(
                chat_id, "قالب ساخت سرویس:\n<code>panel_id gb days free|wallet|cash</code>\n"
                         "یا <code>plan:ID free|wallet|cash</code>")
            return
        if action == "adm_attach":
            self.db.set_state(tg_id, "adm_attach", {"target": int(parts[1])})
            self.tg.send_message(chat_id, "قالب: <code>panel_id panel_username</code>")
            return
        if action == "adm_svc":
            return self.admin_service_detail(chat_id, int(parts[1]))
        if action == "adm_svc_act":
            ok, msg = self.admin_service_action(
                tg_id, int(parts[1]), parts[2], float(parts[3]))
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(msg))
            return self.admin_service_detail(chat_id, int(parts[1]))
        if action == "adm_svc_del":
            self.tg.send_message(
                chat_id, "حذف سرویس قطعی است؟",
                kb([[("🗑 بله، حذف کن", f"adm_svc_act:{parts[1]}:delete:0", "danger"),
                     ("لغو", f"adm_svc:{parts[1]}")]]))
            return
        if action == "adm_plans":
            return self.admin_plans(
                chat_id, int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_plan":
            plan = self.db.one("SELECT * FROM plans WHERE id=?", (int(parts[1]),))
            if not plan:
                return
            rows = [[("✏️ ویرایش پلن", f"adm_plan_fields:{plan['id']}")],
                    [(("⛔ غیرفعال" if plan["active"] else "✅ فعال"),
                      f"adm_plan_toggle:{plan['id']}")],
                    [("🗑 حذف پلن", f"adm_plan_del:{plan['id']}", "danger")],
                    [("🔙 پلن‌ها", "adm_plans"), ("🏠 داشبورد", "admin")]]
            self.tg.send_message(
                chat_id,
                f"{PLAN_KIND_ICON[plan_kind_of(plan)]} {esc(plan['name'])} | "
                f"{plan_spec_fa(plan)} | "
                f"{fmt_toman(plan['price'])} | دسته {esc(plan['category'])} | "
                f"پنل {plan['panel_id']} | دلار {plan['price_usd'] or '—'} | "
                f"ترتیب {plan['sort']} | پروتکل: "
                f"{PLAN_PROTO_FA.get(str(_row_get(plan, 'proto', 'both') or 'both').lower(), 'both')}",
                kb(rows))
            return
        if action == "adm_plan_fields":
            pid = int(parts[1])
            fields = [("✏️ نام", "name"), ("✏️ نوع پلن", "kind"),
                      ("✏️ حجم", "gb"), ("✏️ دستگاه", "devices"),
                      ("✏️ روز", "days"), ("✏️ قیمت", "price"),
                      ("✏️ دسته", "category"), ("✏️ شماره پنل", "panel_id"),
                      ("✏️ قیمت دلاری", "price_usd"),
                      ("✏️ ترتیب", "sort"),
                      ("✏️ پروتکل ردوکس", "proto")]
            rows = [[(label, f"adm_plan_field:{pid}:{field}")
                     for label, field in fields[i:i + 2]]
                    for i in range(0, len(fields), 2)]
            rows.append([("🔙 پلن", f"adm_plan:{pid}"),
                         ("🏠 داشبورد", "admin")])
            self.tg.send_message(chat_id, "✏️ کدام مورد ویرایش شود؟", kb(rows))
            return
        if action == "adm_plan_field":
            self.db.set_state(tg_id, "adm_plan_edit",
                              {"plan_id": int(parts[1]), "field": parts[2]})
            self.tg.send_message(chat_id, "مقدار جدید را بفرستید:")
            return
        if action == "adm_plan_toggle":
            plan = self.db.one("SELECT * FROM plans WHERE id=?",
                               (int(parts[1]),))
            if plan and not plan["active"]:
                error = self.validate_plan_values(
                    plan_kind_of(plan), plan["gb"], plan["days"],
                    plan["price"], _row_get(plan, "devices") or 1,
                    plan["panel_id"], plan["price_usd"])
                if error:
                    self.tg.send_message(chat_id, f"⚠️ {esc(error)}")
                    return self.admin_plans(chat_id)
            self.db.run("UPDATE plans SET active=1-active WHERE id=?", (int(parts[1]),))
            return self.admin_plans(chat_id)
        if action == "adm_plan_del":
            self.tg.send_message(
                chat_id, "حذف این پلن قطعی است؟",
                kb([[("🗑 بله، حذف کن", f"adm_plan_del_confirm:{parts[1]}", "danger"),
                     ("لغو", "adm_plans")]]))
            return
        if action == "adm_plan_del_confirm":
            self.db.run("DELETE FROM plans WHERE id=?", (int(parts[1]),))
            self.db.audit(tg_id, "plan_deleted", f"plan={parts[1]}")
            return self.admin_plans(chat_id)
        if action == "adm_plan_add":
            # Step-by-step questions (name/kind/GB/days/price/panel),
            # not the one-line form admins kept mistyping.
            return self.plan_wizard_start(chat_id, tg_id)
        if action == "adm_panels":
            return self.admin_panels(
                chat_id, int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_panel":
            return self.admin_panel_detail(chat_id, int(parts[1]))
        if action == "adm_panel_fields":
            return self.admin_panel_fields(
                chat_id, int(parts[1]),
                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        if action == "adm_panel_toggle":
            self.db.run("UPDATE panels SET active=1-active WHERE id=?", (int(parts[1]),))
            self._drivers.clear()
            return self.admin_panels(chat_id)
        if action in ("adm_panel_test", "adm_panel_reconnect"):
            ok, msg = self.reconnect_panel(int(parts[1]))
            self.tg.send_message(
                chat_id, ("✅ اتصال برقرار است. " if ok else "🚨 ") +
                esc(msg),
                kb([[("🔙 پنل", f"adm_panel:{parts[1]}")]]))
            return
        if action == "adm_panel_redox":
            return self.admin_panel_redox(chat_id, int(parts[1]))
        if action in ("adm_panel_add", "adm_panel_add_choose"):
            return self.admin_panel_add_choose(chat_id)
        if action == "adm_panel_add_type":
            ptype = self.normalize_panel_type(parts[1]) \
                if len(parts) > 1 else None
            if not ptype:
                return self.admin_panel_add_choose(chat_id)
            if ptype == "custom" or ptype in \
                    panel_drivers.RECIPE_PANEL_TYPES:
                draft = self._cpw_new_draft("name")
                preset_key = ptype if ptype in \
                    panel_drivers.CUSTOM_PRESETS else "generic-rest"
                draft["preset"] = preset_key
                draft["recipe"] = panel_drivers.preset_recipe(preset_key)
                return self._cpw_start(
                    chat_id, tg_id, draft,
                    "🧩 ویزارد API پنل سفارشی را قدم‌به‌قدم کامل می‌کنیم.")
            fields = {"type": ptype, "type_preset": "1"}
            self.db.set_state(
                tg_id, "adm_panel_add_step",
                {"step": "name",
                 "fields_enc": self._wizard_enc(fields)})
            label = panel_drivers.panel_type_label(ptype)
            hint = ("\nبعدش فقط کلید API را می‌پرسم."
                    if ptype == "redox" else
                    "\nقدم‌به‌قدم مشخصات اتصال را می‌پرسم "
                    "(برای رد کردن هر فیلد: -).")
            self.tg.send_message(
                chat_id,
                f"➕ افزودن پنل {esc(label)}\nنام پنل را بفرستید:{hint}",
                kb([[("❌ لغو", "adm_panels")]]))
            return
        if action == "adm_panel_field":
            panel_id, field_name = int(parts[1]), parts[2]
            labels = {f: label for f, label, _ in self.PANEL_FIELDS}
            secrets_ = {f for f, _, sec in self.PANEL_FIELDS if sec}
            self.db.set_state(tg_id, "adm_panel_field",
                              {"panel_id": panel_id, "field": field_name})
            panel = self.panel_row(panel_id)
            current = self.panel_field_value(panel, field_name) if panel else ""
            shown = mask_secret(current) if field_name in secrets_ else current
            hint = ""
            if field_name == "type":
                hint = ("\nنوع‌ها:\n" +
                        panel_drivers.panel_type_choices_text())
            if field_name in secrets_:
                hint += ("\n🔒 مقدار محرمانه است؛ پیام شما بعد از ذخیره حذف "
                         "می‌شود و مقدار هیچ‌جا نمایش داده نمی‌شود.")
            self.tg.send_message(
                chat_id, f"مقدار جدید «{labels.get(field_name, field_name)}» "
                         f"را بفرستید (برای پاک‌کردن: -).\n"
                         f"فعلی: <code>{esc(shown or '—')}</code>{hint}")
            return
        if action == "adm_panel_lan":
            self.db.run("UPDATE panels SET allow_lan=1-allow_lan WHERE id=?",
                        (int(parts[1]),))
            self._drivers.pop(int(parts[1]), None)
            self.db.audit(tg_id, "panel_lan_toggle", f"panel={parts[1]}")
            return self.admin_panel_detail(chat_id, int(parts[1]))
        if action == "adm_panel_del":
            self.tg.send_message(
                chat_id, "حذف این پنل قطعی است؟ پلن‌هایش غیرفعال می‌شوند.",
                kb([[("🗑 بله، حذف کن", f"adm_panel_del_confirm:{parts[1]}", "danger"),
                     ("لغو", f"adm_panel:{parts[1]}")]]))
            return
        if action == "adm_panel_del_confirm":
            ok, message = self.delete_panel(tg_id, int(parts[1]))
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_panels(chat_id)
        if action == "adm_stock_add":
            self.db.set_state(tg_id, "adm_stock_add", {"panel_id": int(parts[1])})
            self.tg.send_message(
                chat_id, "لینک‌های اشتراک/کانفیگ را هر کدام در یک خط بفرستید:")
            return
        if action == "adm_codes":
            return self.admin_codes_list(
                chat_id, int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_code_add":
            self.db.set_state(tg_id, "adm_code_add")
            self.tg.send_message(
                chat_id, "قالب:\n<code>CODE discount 20 100</code>\n"
                         "<code>CODE gift 50000 1</code>")
            return
        if action == "adm_orders":
            return self.admin_orders_list(
                chat_id, int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_settings":
            return self.admin_settings(
                chat_id,
                int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0)
        if action == "adm_settings_group":
            return self.admin_settings_group(
                chat_id, parts[1],
                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        if action == "adm_setting_toggle":
            key = parts[1]
            if key not in SETTING_DEFS:
                return self.admin_settings(chat_id)
            new_value = "0" if self.db.setting(key) == "1" else "1"
            self.set_setting_validated(tg_id, key, new_value)
            return self.admin_settings_group(
                chat_id, SETTING_DEFS[key][1],
                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        if action == "adm_setting_cycle":
            key = parts[1]
            kind = SETTING_DEFS.get(key, ("", "", ""))[2]
            choices = kind.split(":", 1)[1].split(",") if ":" in kind else []
            current = self.db.setting(key)
            nxt = choices[(choices.index(current) + 1) % len(choices)] \
                if choices and current in choices else (choices[0] if choices else current)
            self.set_setting_validated(tg_id, key, nxt)
            return self.admin_settings_group(
                chat_id, SETTING_DEFS[key][1],
                int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0)
        if action == "adm_setting":
            key = parts[1]
            label, group, kind = SETTING_DEFS.get(key, (key, "system", "text"))
            self.db.set_state(tg_id, "adm_setting", {"key": key})
            current = self.db.setting(
                key, DEFAULT_SETTINGS.get(key, ""))
            shown = mask_secret(current) if kind == "secret" else current
            hint = ("\n🔒 مقدار محرمانه است؛ پیام شما بعد از ذخیره حذف می‌شود."
                    if kind == "secret" else "")
            self.tg.send_message(
                chat_id, f"مقدار جدید «{esc(label)}» را بفرستید.\n"
                         f"فعلی: <code>{esc(shown or '—')}</code>{hint}")
            return
        if action == "adm_token_rotate":
            if tg_id != self.owner_id():
                self.tg.send_message(
                    chat_id, "⛔ فقط ادمین اصلی (مالک) می‌تواند توکن را عوض کند.")
                return
            self.db.set_state(tg_id, "adm_token_rotate")
            self.tg.send_message(
                chat_id, "🔑 توکن جدید ربات را از BotFather بفرستید.\n"
                         "پیام شما بعد از ذخیره حذف می‌شود و توکن هیچ‌جا "
                         "نمایش داده نمی‌شود. از چرخه بعدی اجرا اعمال می‌شود.")
            return
        if action == "adm_admins":
            return self.admin_admins(chat_id)
        if action == "adm_admin_add":
            self.db.set_state(tg_id, "adm_admin_add")
            self.tg.send_message(chat_id, "آیدی عددی تلگرام ادمین جدید را بفرستید:")
            return
        if action == "adm_admin_remove":
            self.tg.send_message(
                chat_id,
                f"🗑 دسترسی مدیریت {parts[1]} حذف شود؟",
                kb([[("🗑 بله، حذف کن", f"adm_admin_remove_confirm:{parts[1]}", "danger"),
                     ("لغو", "adm_admins")]]))
            return
        if action == "adm_admin_remove_confirm":
            ok, message = self.remove_admin(tg_id, int(parts[1]))
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_admins(chat_id)
        if action == "adm_sms":
            return self.admin_sms(chat_id)
        if action == "adm_sms_toggle":
            key = parts[1]
            if key in ("sms_auto_enabled", "sms_test_mode"):
                current = self.db.setting(
                    key, "1" if key == "sms_test_mode" else "0")
                self.db.set_setting(
                    key, "0" if current == "1" else "1")
                self.db.audit(tg_id, "sms_setting", key)
            return self.admin_sms(chat_id)
        if action == "adm_sms_secret":
            self.db.set_setting("sms_webhook_secret",
                                secrets.token_urlsafe(24))
            self.db.audit(tg_id, "sms_secret_rotated")
            return self.admin_sms(
                chat_id, "🔑 کلید جدید ساخته شد؛ در اپ فوروارد "
                         "پیامک هم همین را بگذارید.")
        if action == "adm_sms_test":
            self.db.set_state(tg_id, "adm_sms_test")
            self.tg.send_message(
                chat_id,
                "🧪 متن یک پیامک واریز بانکی را بفرستید تا تجزیه و "
                "تطبیقش را نشان بدهم (بدون تأیید):")
            return
        if action == "adm_sms_do":
            data = self.db.state_data(user)
            text = data.get("sms_text", "")
            self.db.set_state(tg_id, "")
            if not text:
                return self.admin_sms(chat_id, "⚠️ پیامکی در انتظار نیست.")
            result = self.process_bank_sms(
                text, source="telegram_test", actor=tg_id)
            return self.admin_sms(chat_id, result["message"])
        if action == "adm_owner_transfer":
            if tg_id != self.owner_id():
                self.tg.send_message(
                    chat_id, "⚠️ فقط صاحب ربات می‌تواند مالکیت را "
                             "منتقل کند.")
                return self.admin_admins(chat_id)
            self.db.set_state(tg_id, "adm_owner_transfer")
            self.tg.send_message(
                chat_id,
                "👑 آیدی عددی تلگرام مالک جدید را بفرستید:")
            return
        if action == "adm_owner_transfer_confirm":
            ok, message = self.transfer_ownership(
                tg_id, int(parts[1]))
            self.tg.send_message(
                chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_admins(chat_id)
        if action == "adm_cards":
            return self.admin_cards(chat_id)
        if action == "adm_card_add":
            self.db.set_state(tg_id, "adm_card_add")
            self.tg.send_message(
                chat_id, "قالب کارت جدید:\n<code>شماره کارت | نام صاحب کارت</code>")
            return
        if action == "adm_card_toggle":
            self.db.run("UPDATE cards SET active=1-active WHERE id=?",
                        (int(parts[1]),))
            self.db.audit(tg_id, "card_toggle", f"card={parts[1]}")
            return self.admin_cards(chat_id)
        if action == "adm_card_del":
            card = self.db.one("SELECT * FROM cards WHERE id=?", (int(parts[1]),))
            label = f"****{card['number'][-4:]}" if card else parts[1]
            self.tg.send_message(
                chat_id, f"🗑 حذف کارت {label} قطعی است؟",
                kb([[("🗑 بله، حذف کن", f"adm_card_del_confirm:{parts[1]}", "danger"),
                     ("لغو", "adm_cards")]]))
            return
        if action == "adm_card_del_confirm":
            card = self.db.one("SELECT * FROM cards WHERE id=?", (int(parts[1]),))
            self.db.run("DELETE FROM cards WHERE id=?", (int(parts[1]),))
            self.db.audit(tg_id, "card_deleted",
                          f"****{card['number'][-4:]}" if card else parts[1])
            return self.admin_cards(chat_id)
        if action == "adm_broadcast":
            self.db.set_state(tg_id, "adm_broadcast_text")
            self.tg.send_message(chat_id, "متن پیام همگانی را بفرستید:")
            return
        if action == "adm_broadcast_send":
            data = self.db.state_data(user)
            text = data.get("text", "")
            self.db.set_state(tg_id, "")
            sent = failed = 0
            for row in self.db.all("SELECT tg_id FROM users WHERE banned=0"):
                try:
                    self.tg.send_message(row["tg_id"], esc(text))
                    sent += 1
                except Exception:
                    failed += 1
            self.db.audit(tg_id, "broadcast", f"sent={sent} failed={failed}")
            self.tg.send_message(chat_id, f"✅ ارسال شد: {sent} | ناموفق: {failed}")
            return
        if action == "adm_export":
            import csv as _csv
            import io as _io
            for name, sql in (("users", "SELECT tg_id,username,wallet,is_agent,"
                              "discount_percent,banned,created_at FROM users"),
                              ("orders", "SELECT id,tg_id,kind,amount,status,"
                              "paid_via,created_at FROM orders"),
                              ("tenants", "SELECT id,bot_id,username,owner_id,"
                              "shop_name,status,expires_at,created_at "
                              "FROM tenants") if self.builder_mode else
                              ("services", "SELECT id,tg_id,panel_id,gb,days,"
                              "status,created_at FROM services")):
                rows = self.db.all(sql)
                buf = _io.StringIO()
                writer = _csv.writer(buf)
                if rows:
                    writer.writerow(rows[0].keys())
                    for r in rows:
                        writer.writerow(list(r))
                self.tg.send_document_bytes(chat_id, f"{name}.csv",
                                            buf.getvalue().encode("utf-8-sig"))
            self.db.audit(tg_id, "export_csv")
            return
        if action == "adm_broadcast_schedule":
            self.db.set_state(tg_id, "adm_broadcast_schedule")
            self.tg.send_message(
                chat_id, "قالب: <code>ساعت_تاخیر segment متن</code>\n"
                         "segment: all یا agents\nمثال: <code>24 all سلام!</code>")
            return
        if action == "adm_backup":
            result = self.send_backup()
            where = ("گروه لاگ و پیام خصوصی" if result["group"]
                     and result["dm"] else
                     "گروه لاگ" if result["group"] else "پیام خصوصی")
            self.tg.send_message(chat_id, f"🗄 بکاپ ارسال شد ({where}).")
            return
        if action == "adm_loggroup":
            return self.admin_log_group(chat_id)
        if action == "adm_loggroup_id":
            self.db.set_state(tg_id, "adm_loggroup_id")
            self.tg.send_message(
                chat_id,
                "آیدی عددی گروه خصوصی را بفرستید "
                "(مثل <code>-1001234567890</code>).\n"
                "ربات باید عضو گروه باشد؛ قبل از ذخیره، پیام تست "
                "در گروه ارسال می‌شود. راه ساده‌تر: داخل خود گروه "
                "<code>/setlog</code> بفرستید.")
            return
        if action == "adm_loggroup_test":
            ok, message = self.test_log_group(tg_id)
            return self.admin_log_group(
                chat_id, ("✅ " if ok else "⚠️ ") + message)
        if action == "adm_loggroup_backup":
            if not self.log_group_id():
                return self.admin_log_group(
                    chat_id, "⚠️ اول گروه لاگ را تنظیم کنید.")
            if not self.log_category_enabled("backup"):
                return self.admin_log_group(
                    chat_id, "⚠️ اعلان بکاپ خاموش است؛ اول روشنش کنید.")
            result = self.send_backup(
                destination="group",
                caption="🗄 بکاپ دیتابیس (دستی)")
            return self.admin_log_group(
                chat_id,
                "✅ بکاپ در گروه لاگ ارسال شد." if result["group"]
                else "⚠️ ارسال به گروه ناموفق بود؛ بکاپ به پیام "
                     "خصوصی ادمین‌ها رفت.")
        if action == "adm_loggroup_remove":
            self.tg.send_message(
                chat_id,
                "🗑 گروه لاگ حذف شود؟ اعلان‌ها دیگر به گروه نمی‌روند "
                "(بکاپ دوباره فقط به پیام خصوصی ادمین‌ها می‌رود).",
                kb([[("🗑 بله، حذف کن", "adm_loggroup_remove_confirm",
                      "danger"),
                     ("لغو", "adm_loggroup")]]))
            return
        if action == "adm_loggroup_remove_confirm":
            _ok, message = self.remove_log_group(tg_id)
            return self.admin_log_group(chat_id, "✅ " + message)
        if action == "adm_log_toggle":
            key = parts[1] if len(parts) > 1 else ""
            if key == "log_group_enabled" or \
                    key in {f"log_notify_{c}" for c, _ in LOG_CATEGORIES}:
                new_value = "0" if self.db.setting(key, "1") == "1" \
                    else "1"
                self.set_setting_validated(tg_id, key, new_value)
            return self.admin_log_group(chat_id)
        if action == "adm_log_dest":
            order = ["both", "group", "dm"]
            current = self.db.setting("log_backup_destination", "both")
            nxt = order[(order.index(current) + 1) % len(order)] \
                if current in order else "both"
            self.set_setting_validated(
                tg_id, "log_backup_destination", nxt)
            return self.admin_log_group(
                chat_id,
                f"🗄 مقصد بکاپ: {self.LOG_DEST_FA[nxt]}")
        if action == "adm_restore":
            self.db.set_state(tg_id, "adm_restore")
            self.tg.send_message(
                chat_id, "♻️ فایل بکاپ دیتابیس (.db) را به‌صورت سند "
                         "بفرستید. قبل از بازیابی، از وضعیت فعلی هم بکاپ "
                         "گرفته و برای ادمین‌ها ارسال می‌شود.")
            return
        if action == "adm_update_check":
            ok, message = self.check_update(actor=tg_id)
            self.tg.send_message(chat_id, esc(message))
            return
        if action == "adm_media" and len(parts) >= 2:
            state = f"adm_media_{parts[1]}"
            if state in self.MEDIA_STATES:
                self.db.set_state(tg_id, state)
                self.tg.send_message(
                    chat_id, "عکس/استیکر/GIF را بفرستید، یا file_id را "
                             "بنویسید، یا - برای حذف:")
            return
        if action == "adm_menu_editor":
            return self.admin_menu_editor(chat_id)
        if action == "adm_menu_style":
            order = list(MENU_STYLES)
            nxt = order[(order.index(self.menu_style()) + 1) % len(order)]
            ok, message = self.set_menu_style(tg_id, nxt)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_menu_editor(chat_id)
        if action == "adm_menu_kb_toggle":
            key = parts[1]
            if key in ("menu_resize_keyboard", "menu_one_time_keyboard",
                       "menu_persistent_keyboard"):
                new_value = "0" if self.db.setting(key, "1") == "1" else "1"
                self.set_setting_validated(tg_id, key, new_value)
            return self.admin_menu_editor(chat_id)
        if action in ("adm_menu_edit", "adm_menu_preview", "adm_menu_add",
                      "adm_menu_reset", "adm_menu_reset_confirm") and \
                len(parts) >= 2 and parts[1] in ("main", "admin"):
            which = parts[1]
            if action == "adm_menu_edit":
                return self.admin_menu_edit(chat_id, which)
            if action == "adm_menu_preview":
                return self.admin_menu_preview(chat_id, which, user)
            if action == "adm_menu_add":
                self.tg.send_message(
                    chat_id, "➕ نوع دکمه سفارشی را انتخاب کنید:",
                    kb([[("🔗 لینک", f"adm_menu_add_kind:{which}:url"),
                         ("📝 متن", f"adm_menu_add_kind:{which}:text")],
                        [("📂 زیرمنو", f"adm_menu_add_kind:{which}:submenu")],
                        [("🔙 دکمه‌ها", f"adm_menu_edit:{which}")]]))
                return
            if action == "adm_menu_reset":
                self.tg.send_message(
                    chat_id, "چیدمان این منو به حالت پیش‌فرض برگردد؟ "
                             "دکمه‌های سفارشی حذف می‌شوند.",
                    kb([[("♻️ بله، برگردان",
                          f"adm_menu_reset_confirm:{which}"),
                         ("لغو", f"adm_menu_edit:{which}")]]))
                return
            ok, message = self.menu_reset(tg_id, which)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_menu_edit(chat_id, which)
        if action == "adm_menu_add_kind" and len(parts) >= 3 and \
                parts[1] in ("main", "admin") and \
                parts[2] in ("url", "text", "submenu"):
            self.db.set_state(tg_id, "adm_menu_add_label",
                              {"which": parts[1], "kind": parts[2]})
            self.tg.send_message(
                chat_id, "نام دکمه را با ایموجی بفرستید. مثال: 🌐 سایت ما")
            return
        if action == "adm_menu_cols" and len(parts) >= 3 and \
                parts[1] in ("main", "admin"):
            ok, message = self.menu_set_columns(tg_id, parts[1],
                                                int(parts[2]))
            if not ok:
                self.tg.send_message(chat_id, "⚠️ " + esc(message))
            return self.admin_menu_edit(chat_id, parts[1])
        if action in ("adm_menu_btn_style", "adm_menu_btn_emoji") and \
                len(parts) >= 3 and parts[1] in ("main", "admin"):
            which, btn_id = parts[1], parts[2]
            if action == "adm_menu_btn_emoji":
                self.db.set_state(tg_id, "adm_menu_btn_emoji",
                                  {"which": which, "btn_id": btn_id})
                self.tg.send_message(
                    chat_id, "شناسه ایموجی پرمیوم (custom_emoji_id) را "
                             "بفرستید، یا - برای حذف:")
                return
            layout = self.menu_layout(which)
            found = self._find_menu_button(layout, btn_id)
            if found:
                btn = found[2]
                order = list(BUTTON_STYLES)
                nxt = order[(order.index(btn.get("style", "")) + 1)
                            % len(order)]
                if nxt:
                    btn["style"] = nxt
                else:
                    btn.pop("style", None)
                self.save_menu_layout(tg_id, which, layout,
                                      f"button style {btn_id}={nxt}")
            return self.admin_menu_button(chat_id, which, btn_id)
        if action in ("adm_menu_btn", "adm_menu_move", "adm_menu_toggle",
                      "adm_menu_rename", "adm_menu_content", "adm_menu_del",
                      "adm_menu_del_confirm") and len(parts) >= 3 and \
                parts[1] in ("main", "admin"):
            which, btn_id = parts[1], parts[2]
            if action == "adm_menu_btn":
                return self.admin_menu_button(chat_id, which, btn_id)
            if action == "adm_menu_move":
                ok, message = self.menu_move(
                    tg_id, which, btn_id, parts[3] if len(parts) > 3 else "")
                if not ok:
                    self.tg.send_message(chat_id, "⚠️ " + esc(message))
                return self.admin_menu_button(chat_id, which, btn_id)
            if action == "adm_menu_toggle":
                ok, message = self.menu_toggle_button(tg_id, which, btn_id)
                if not ok:
                    self.tg.send_message(chat_id, "⚠️ " + esc(message))
                return self.admin_menu_button(chat_id, which, btn_id)
            if action == "adm_menu_rename":
                self.db.set_state(tg_id, "adm_menu_rename",
                                  {"which": which, "btn_id": btn_id})
                self.tg.send_message(
                    chat_id, "نام جدید دکمه را با ایموجی بفرستید. "
                             "مثال: 🚀 شروع خرید")
                return
            if action == "adm_menu_content":
                self.db.set_state(tg_id, "adm_menu_content",
                                  {"which": which, "btn_id": btn_id})
                self.tg.send_message(
                    chat_id, "محتوای جدید را بفرستید "
                             "(لینک با https:// یا متن دکمه):")
                return
            if action == "adm_menu_del":
                self.tg.send_message(
                    chat_id, "حذف این دکمه سفارشی قطعی است؟",
                    kb([[("🗑 بله، حذف کن",
                          f"adm_menu_del_confirm:{which}:{btn_id}", "danger"),
                         ("لغو", f"adm_menu_btn:{which}:{btn_id}")]]))
                return
            ok, message = self.menu_delete_custom(tg_id, which, btn_id)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_menu_edit(chat_id, which)
        if action == "adm_tenants":
            if not self.builder_mode:
                self.tg.send_message(chat_id, "حالت ربات‌ساز فعال نیست (BUILDER_MODE=1).")
                return
            return self.admin_tenants(
                chat_id, page=int(parts[1]) if len(parts) > 1
                and parts[1].isdigit() else 0)
        if action == "adm_tenant" and len(parts) > 1:
            return self.builder_bot_detail(chat_id, user, int(parts[1]),
                                           admin_view=True)
        if action in ("adm_tenant_pause", "adm_tenant_resume") and len(parts) > 1:
            ok, message = self.builder_pause_tenant(
                tg_id, int(parts[1]), action.endswith("pause"), admin=True)
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.builder_bot_detail(chat_id, user, int(parts[1]),
                                           admin_view=True)
        if action == "adm_tenant_extend" and len(parts) > 1:
            tenant = self.tenant_row(int(parts[1]))
            self.tg.send_message(
                chat_id,
                f"تمدید ۳۰ روزه میزبانی @{esc(tenant['username'] if tenant else '')} "
                "قطعی است؟",
                kb([[("✅ بله، تمدید کن",
                      f"adm_tenant_extend_confirm:{parts[1]}", "success")],
                    [("لغو", f"adm_tenant:{parts[1]}")]]))
            return
        if action == "adm_tenant_extend_confirm" and len(parts) > 1:
            self.extend_tenant(int(parts[1]), 30, actor=tg_id)
            tenant = self.tenant_row(int(parts[1]))
            if tenant:
                self.notify(tenant["owner_id"],
                            f"⏳ میزبانی ربات @{esc(tenant['username'])} "
                            "۳۰ روز توسط مدیریت تمدید شد.")
            self.tg.send_message(chat_id, "✅ ۳۰ روز تمدید شد.")
            return self.builder_bot_detail(chat_id, user, int(parts[1]),
                                           admin_view=True)
        if action == "adm_tenant_del" and len(parts) > 1:
            tenant = self.tenant_row(int(parts[1]))
            if tenant:
                self.tg.send_message(
                    chat_id,
                    f"🗑 حذف ربات @{esc(tenant['username'])} (مالک "
                    f"{tenant['owner_id']}) قطعی است؟ دیتابیس بایگانی می‌شود.",
                    kb([[("🗑 بله، حذف کن",
                          f"adm_tenant_del_confirm:{tenant['id']}", "danger"),
                         ("لغو", f"adm_tenant:{tenant['id']}")]]))
            return
        if action == "adm_tenant_del_confirm" and len(parts) > 1:
            tenant = self.tenant_row(int(parts[1]))
            ok, message = self.builder_delete_tenant(tg_id, int(parts[1]))
            if ok and tenant:
                self.notify(tenant["owner_id"],
                            f"🗑 ربات @{esc(tenant['username'])} توسط "
                            "مدیریت پلتفرم حذف شد.")
            self.tg.send_message(chat_id, ("✅ " if ok else "⚠️ ") + esc(message))
            return self.admin_tenants(chat_id, query="")
        if action == "adm_tenant_search":
            self.db.set_state(tg_id, "adm_tenant_search")
            self.tg.send_message(chat_id, "یوزرنیم ربات، نام فروشگاه یا آیدی مالک را بفرستید:")
            return
        if action == "adm_builder_broadcast_confirm":
            data = self.db.state_data(user)
            text = data.get("text", "")
            self.db.set_state(tg_id, "")
            if user["state"] != "adm_builder_broadcast_confirm" or not text:
                self.tg.send_message(chat_id, "این پیام منقضی شده است.")
                return
            owners = [r["owner_id"] for r in self.db.all(
                "SELECT DISTINCT owner_id FROM tenants WHERE status NOT IN "
                "('deleted','pending','pending_payment')")]
            sent = 0
            for owner_id in owners:
                try:
                    self.tg.send_message(owner_id, esc(text))
                    sent += 1
                except Exception:
                    pass
            self.db.audit(tg_id, "builder_broadcast", f"owners={sent}")
            self.tg.send_message(
                chat_id, f"✅ پیام به {sent} مالک ربات ارسال شد.",
                kb([[("🔙 پیام‌ها", "adm_sec_broadcast"),
                     ("🏠 داشبورد", "admin")]]))
            return
        if action == "adm_builder_broadcast":
            self.db.set_state(tg_id, "adm_builder_broadcast")
            self.tg.send_message(chat_id, "متن پیام به همه مالکان ربات‌ها را بفرستید:")
            return
        if action == "adm_ticket_reply":
            self.db.set_state(tg_id, "adm_ticket_reply",
                              {"ticket_id": int(parts[1])})
            self.tg.send_message(chat_id, "پاسخ خود را بنویسید:")
            return
        self.show_admin(chat_id, user)


# ---------------------------------------------------------------------------
# Polling runners + CLI
# ---------------------------------------------------------------------------

def _get_updates(tg, offset, timeout, deadline=None):
    """get_updates with cycle deadline; fake transports in tests may
    only accept (offset, timeout)."""
    try:
        return tg.get_updates(offset, timeout, deadline=deadline)
    except TypeError:
        return tg.get_updates(offset, timeout)


def poll_once(bot: ShopBot, timeout=0, deadline=None):
    offset = int(bot.db.meta_get("update_offset", "0") or 0)
    try:
        updates = _get_updates(bot.tg, offset, timeout, deadline)
    except HttpError as e:
        if e.status != 401:
            raise
        # A stale/wrong DB token override must never silently kill the
        # bot (live host: repeated cron 401s): fall back to the .env
        # token, clear the override, alert admins, retry once.
        override = bot.db.setting("bot_token_override")
        env_token = getattr(bot, "env_token", "") or ""
        if override and env_token and override != env_token:
            log_line("[auth] توکن ذخیره‌شده در دیتابیس رد شد (401)؛ "
                     "برگشت به توکن .env")
            bot.db.set_setting("bot_token_override", "")
            bot.cfg.bot_token = env_token
            bot.tg = Telegram(env_token,
                              transport=getattr(bot.tg, "transport", None))
            bot.alert_admins(
                "🚨 توکن ذخیره‌شده ربات نامعتبر بود و حذف شد؛ ربات با "
                "توکن اصلی (.env) ادامه می‌دهد. اگر توکن را عوض کرده‌اید، "
                "از پنل مدیریت دوباره با توکن درست ثبت کنید.")
            updates = _get_updates(bot.tg, offset, timeout, deadline)
        else:
            last = int(bot.db.meta_get("last_401_alert", "0") or 0)
            if now_ts() - last > 6 * 3600:
                bot.db.meta_set("last_401_alert", now_ts())
                log_line("[auth] توکن ربات توسط تلگرام رد شد (401)؛ "
                         "توکن .env را در BotFather بررسی کنید")
            raise
    for update in updates:
        uid = int(update.get("update_id", 0))
        if not bot.handle_update(update):
            # Don't silently drop a failed update (receipt photo!):
            # retry next cycles; after 3 attempts skip it (poison
            # protection) with a log line.
            key = f"update_fail_{uid}"
            tries = int(bot.db.meta_get(key, "0") or 0) + 1
            if tries < 3:
                bot.db.meta_set(key, tries)
                break
            log_line(f"[error] update {uid} failed 3 times; skipped")
            bot.db.meta_set(key, "")
        offset = max(offset, uid + 1)
        bot.db.meta_set("update_offset", offset)
    return len(updates)


def run_continuous(bot: ShopBot):
    print(f"{PROJECT_NAME} {VERSION} polling…")
    while True:
        try:
            poll_once(bot, timeout=25)
            bot.periodic_tasks()
        except KeyboardInterrupt:
            return
        except Exception as e:
            log_line(f"[poll error] {e}")
            time.sleep(5)


def acquire_cron_lock(lock_path, wait_seconds=5):
    """Exclusive cycle lock with a short wait (v3.1.0 staggered
    crons): if the previous 12s slot overran slightly, wait up to
    ~5s and take over seamlessly instead of dropping the slot;
    if it is truly stuck, exit gracefully — updates stay queued
    (offset only advances after handling) for the next slot.
    Never two pollers at once (Telegram 409). Returns the open
    lock file (caller closes) or None."""
    lock_file = open(lock_path, "w")
    if fcntl is None:
        return lock_file
    deadline = time.monotonic() + max(0, float(wait_seconds or 0))
    while True:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock_file
        except OSError:
            if time.monotonic() >= deadline:
                lock_file.close()
                return None
            time.sleep(0.1)


def periodic_due(db, force=False, now=None, interval=50):
    if force:
        return True
    now = int(now if now is not None else now_ts())
    last = int(db.meta_get("last_periodic_claim", "0") or 0)
    return now - last >= interval


def claim_periodic(db, force=False, now=None, interval=50):
    """Periodic work runs once per minute even with 4 staggered
    cycles: the first slot claims it via a DB marker (safe under
    the cycle lock), the other slots skip reminders/backups.
    Claim at execution time, not when reserving the slot tail,
    so a killed cycle does not eat the minute's periodic work."""
    if not periodic_due(db, force=force, now=now, interval=interval):
        return False
    db.meta_set("last_periodic_claim",
                int(now if now is not None else now_ts()))
    return True


def _cycle_deadline(started, seconds):
    """Deadline anchored at process start so a lock wait eats into
    this slot instead of pushing every later slot; but always
    leave >=2s to sweep queued updates after a takeover."""
    return max(started + seconds, time.monotonic() + 2)


def run_cron(bot: ShopBot, seconds=55, force_periodic=False):
    """One cron cycle: lock (short wait), queued sweep first,
    adaptive long-polls until the deadline, periodic work once
    per minute near the end of its designated slot."""
    seconds = resolve_cron_seconds(seconds)
    rotate_log()
    started = time.monotonic()
    lock_path = Path(bot.cfg.db_path).with_suffix(".lock")
    lock_file = acquire_cron_lock(
        lock_path, wait_seconds=min(5, max(1, seconds / 3)))
    if lock_file is None:
        return False  # previous slot still running; next slot retries
    try:
        deadline = _cycle_deadline(started, seconds)
        try:
            poll_once(bot, timeout=0, deadline=deadline)
        except Exception as e:
            log_line(f"[cron poll error] {e}")
            return True
        due = periodic_due(bot.db, force=force_periodic)
        reserve = min(8, max(2, seconds * 0.25)) if due else 0
        while time.monotonic() < deadline - reserve:
            segment = deadline - reserve - time.monotonic()
            if segment <= 0.3:
                break
            try:
                count = poll_once(
                    bot, timeout=adaptive_poll_timeout(segment),
                    deadline=deadline - reserve)
            except Exception as e:
                log_line(f"[cron poll error] {e}")
                break
            if count == 0 and segment < 2:
                break
        if due and claim_periodic(bot.db, force=force_periodic):
            bot.periodic_tasks()
        if time.monotonic() < deadline:
            try:
                poll_once(bot, timeout=0, deadline=deadline)
            except Exception as e:
                log_line(f"[cron poll error] {e}")
        return True
    finally:
        lock_file.close()



class BotManager:
    """Multi-tenant runtime: polls the builder bot plus every active
    tenant bot round-robin inside one cron cycle / continuous loop.

    Isolation: each tenant has its own SQLite DB, token, update offset
    and ShopBot instance; one tenant's error (e.g. revoked token ->
    401) marks only that tenant and never stops the others.
    """

    def __init__(self, builder: ShopBot):
        self.builder = builder
        self._tenants = {}  # tenant_id -> (fingerprint, ShopBot)

    def _fingerprint(self, tenant):
        return (tenant["token"], tenant["owner_id"], tenant["brand"],
                tenant["db_path"])

    def tenant_bot(self, tenant):
        cached = self._tenants.get(tenant["id"])
        fingerprint = self._fingerprint(tenant)
        if cached and cached[0] == fingerprint:
            return cached[1]
        shop = self.builder.make_tenant_bot(tenant)
        self._tenants[tenant["id"]] = (fingerprint, shop)
        return shop

    def _sanitize(self, tenant, error):
        text = str(error)
        if tenant["token"]:
            text = text.replace(tenant["token"], "••••")
        return text[:300]

    def active_tenants(self):
        return self.builder.db.all(
            "SELECT * FROM tenants WHERE status='active' ORDER BY id")

    def poll_tenant(self, tenant, timeout=0, deadline=None):
        """Poll one tenant once. Returns updates handled count."""
        builder = self.builder
        if tenant["expires_at"] and tenant["expires_at"] < now_ts() and \
                builder.builder_int("builder_monthly_price"):
            builder.builder_periodic()
            return 0
        shop = self.tenant_bot(tenant)
        offset = int(tenant["update_offset"] or 0)
        try:
            updates = _get_updates(shop.tg, offset, timeout, deadline)
        except Exception as e:
            status = getattr(e, "status", None)
            message = self._sanitize(tenant, e)
            if status in (401, 403):
                builder.db.run(
                    "UPDATE tenants SET status='error', last_error=?, "
                    "updated_at=? WHERE id=?",
                    (message, now_ts(), tenant["id"]))
                if not tenant["error_notified"]:
                    builder.db.run(
                        "UPDATE tenants SET error_notified=1 WHERE id=?",
                        (tenant["id"],))
                    builder.notify(
                        tenant["owner_id"],
                        f"🚨 ربات @{esc(tenant['username'])} پاسخ نمی‌دهد "
                        "(توکن باطل یا ربات حذف شده؟). از «ربات‌های من» "
                        "توکن جدید بگذارید تا دوباره فعال شود.")
                builder.db.audit(None, "tenant_token_error",
                                 f"tenant={tenant['id']}")
            else:
                builder.db.run(
                    "UPDATE tenants SET last_error=?, updated_at=? WHERE id=?",
                    (message, now_ts(), tenant["id"]))
            return 0
        handled = 0
        for update in updates:
            shop.handle_update(update)
            offset = max(offset, int(update.get("update_id", 0)) + 1)
            builder.db.run(
                "UPDATE tenants SET update_offset=?, last_polled=?, "
                "last_error='' WHERE id=?",
                (offset, now_ts(), tenant["id"]))
            handled += 1
        if not updates:
            builder.db.run(
                "UPDATE tenants SET last_polled=? WHERE id=?",
                (now_ts(), tenant["id"]))
        return handled

    def ordered_tenants(self):
        """Fair rotation: start point moves every cycle; cap per cycle."""
        tenants = self.active_tenants()
        if not tenants:
            return []
        cap = self.builder.builder_int("builder_tenants_per_cycle", 20)
        start = int(self.builder.db.meta_get("builder_rotation", "0") or 0)
        start %= len(tenants)
        rotated = tenants[start:] + tenants[:start]
        self.builder.db.meta_set("builder_rotation", start + 1)
        return rotated[:cap] if cap > 0 else rotated

    def poll_once_all(self, timeout=0, tenant_timeout=None,
                      deadline=None):
        """One fair pass: builder FIRST (its users are creating
        bots), then capped rotated tenants. In short staggered
        cycles tenants get a smaller long-poll than the builder
        and the pass stops at the deadline; rotation makes the
        next slot continue where this one stopped."""
        total = 0
        try:
            total += poll_once(self.builder, timeout=timeout,
                               deadline=deadline)
        except Exception as e:
            log_line(f"[builder poll error] {e}")
        if tenant_timeout is None:
            tenant_timeout = min(timeout, 1)
        for tenant in self.ordered_tenants():
            if deadline is not None and \
                    time.monotonic() >= deadline - 0.3:
                break
            t_timeout = tenant_timeout
            if deadline is not None:
                left = deadline - time.monotonic()
                t_timeout = max(0, min(t_timeout, int(left - 1))) \
                    if left > 1.2 else 0
            try:
                total += self.poll_tenant(tenant, timeout=t_timeout,
                                          deadline=deadline)
            except Exception as e:  # isolation: never stop other tenants
                log_line(f"[tenant {tenant['id']} poll error] "
                     f"{self._sanitize(tenant, e)}")
        return total

    def periodic_all(self, force=False, claim=True):
        """Builder + tenant periodic work, claimed once per minute
        (marker on the builder DB) so staggered slots don't repeat
        reminders/backups 4x. Returns True if it ran."""
        if claim and not claim_periodic(self.builder.db, force=force):
            return False
        try:
            self.builder.periodic_tasks()
        except Exception as e:
            log_line(f"[builder periodic error] {e}")
        for tenant in self.active_tenants():
            try:
                self.tenant_bot(tenant).periodic_tasks()
            except Exception as e:
                log_line(f"[tenant {tenant['id']} periodic error] "
                     f"{self._sanitize(tenant, e)}")
        return True


def run_manager_cron(manager: BotManager, seconds=55,
                     force_periodic=False):
    """One cron cycle for builder + tenants within the budget.
    Staggered short cycles (12s x4/min): queued sweep first
    (builder first), adaptive long-polls, periodic work claimed
    once per minute in the tail of its designated slot."""
    seconds = resolve_cron_seconds(seconds)
    rotate_log()
    builder = manager.builder
    started = time.monotonic()
    lock_path = Path(builder.cfg.db_path).with_suffix(".lock")
    lock_file = acquire_cron_lock(
        lock_path, wait_seconds=min(5, max(1, seconds / 3)))
    if lock_file is None:
        return False
    try:
        deadline = _cycle_deadline(started, seconds)
        try:
            manager.poll_once_all(timeout=0, tenant_timeout=0,
                                  deadline=deadline)
        except Exception as e:
            log_line(f"[builder poll error] {e}")
        due = periodic_due(builder.db, force=force_periodic)
        reserve = min(8, max(2, seconds * 0.25)) if due else 0
        while time.monotonic() < deadline - reserve:
            segment = deadline - reserve - time.monotonic()
            if segment <= 0.3:
                break
            bots = 1 + len(manager.active_tenants())
            if bots == 1:
                builder_timeout = adaptive_poll_timeout(segment, bots=1)
                tenant_timeout = 0
            else:
                # Builder keeps a short long-poll; tenants share
                # the rest in 0-1s polls, rotated every pass.
                builder_timeout = max(
                    0, min(2, adaptive_poll_timeout(segment, bots=bots)))
                tenant_timeout = adaptive_poll_timeout(segment, bots=bots)
            count = manager.poll_once_all(
                timeout=builder_timeout, tenant_timeout=tenant_timeout,
                deadline=deadline - reserve)
            if count == 0 and segment < 2:
                break
            if count == 0 and builder_timeout == 0 and \
                    tenant_timeout == 0:
                # No long-poll possible (many bots / tiny segment):
                # brief pause instead of hammering the API.
                time.sleep(min(0.3, max(0, segment - 0.3)))
        if due:
            manager.periodic_all(force=force_periodic)
        if time.monotonic() < deadline:
            try:
                manager.poll_once_all(timeout=0, tenant_timeout=0,
                                      deadline=deadline)
            except Exception as e:
                log_line(f"[builder poll error] {e}")
        return True
    finally:
        lock_file.close()


def run_manager_continuous(manager: BotManager):
    print(f"{PROJECT_NAME} {VERSION} builder mode polling…")
    last_periodic = 0
    while True:
        try:
            if time.time() - last_periodic > 60:
                manager.periodic_all()
                last_periodic = time.time()
            count = manager.poll_once_all(timeout=2)
            if count == 0:
                time.sleep(0.5)
        except KeyboardInterrupt:
            return
        except Exception as e:
            log_line(f"[manager poll error] {e}")
            time.sleep(5)


def setup_check(cfg: Config):
    print(f"{PROJECT_NAME_FA} ({PROJECT_NAME}) {VERSION} — بررسی راه‌اندازی")
    ok = True
    print(f"Python: {sys.version.split()[0]}", "✅" if sys.version_info >= (3, 10) else "❌ 3.10+ لازم است")
    ok &= sys.version_info >= (3, 10)
    for name in ("TELEGRAM_BOT_TOKEN", "ADMIN_TELEGRAM_IDS"):
        present = bool(os.environ.get(name))
        print(f"{name}: {'✅ تنظیم شده' if present else '❌ تنظیم نشده'}")
        ok &= present
    print("حالت ربات‌ساز (BUILDER_MODE):",
          "✅ فعال" if cfg.builder_mode else "خاموش (فروشگاه تکی)")
    print(f"طول چرخه کرون: {cfg.cron_cycle_seconds} ثانیه",
          "(حالت سرعت: ۴ کرون پلکانی ۱۲ ثانیه‌ای)" 
          if cfg.cron_cycle_seconds <= 15 else
          "(برای سرعت بیشتر: ۴ کرون پلکانی با --cron-seconds 12)")
    db_dir = Path(cfg.db_path).expanduser().parent
    writable = os.access(db_dir if str(db_dir) else ".", os.W_OK)
    print(f"مسیر دیتابیس قابل نوشتن: {'✅' if writable else '❌'} ({cfg.db_path})")
    ok &= writable
    try:
        db = DB(cfg.db_path)
        migrate(db)
        bot = ShopBot(db, Telegram(cfg.bot_token or "0:x"), cfg)
        for panel in db.all("SELECT * FROM panels WHERE active=1"):
            if panel["type"] == "manual":
                print(f"پنل {panel['name']}: انبار دستی ✅")
                continue
            try:
                healthy, msg = bot.driver_for(panel["id"]).test_connection()
            except Exception as e:
                healthy, msg = False, str(e)
            print(f"پنل {panel['name']} ({panel['type']}): "
                  f"{'✅' if healthy else '❌'} {msg}")
    except Exception as e:
        print(f"❌ خطای دیتابیس/پنل: {e}")
        ok = False
    print("نتیجه:", "آماده اجرا ✅" if ok else "موارد بالا را کامل کنید ❌")
    return 0 if ok else 1


def make_setup_code(cfg: Config):
    db = DB(cfg.db_path)
    migrate(db)
    code = secrets.token_urlsafe(9)
    db.meta_set("setup_code_hash", hashlib.sha256(code.encode()).hexdigest())
    db.meta_set("setup_code_expiry", now_ts() + 3600)
    print("کد راه‌اندازی یک‌بارمصرف (۱ ساعت اعتبار):")
    print(f"/setup {code}")
    print("این کد را در ربات بفرستید تا ادمین شوید. هرگز رمز پیش‌فرض وجود ندارد.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=f"{PROJECT_NAME} sales bot")
    parser.add_argument("--cron", action="store_true",
                        help="run one polling cycle (shared hosting); "
                             "stagger 4x --cron-seconds 12 with "
                             "sleep 0/15/30/45 for near-continuous "
                             "polling")
    parser.add_argument("--cron-seconds", type=int, default=None,
                        help="cycle length in seconds (default: "
                             "CRON_CYCLE_SECONDS env or 55; clamped "
                             "to 1..58)")
    parser.add_argument("--periodic", action="store_true",
                        help="force periodic tasks this cycle "
                             "(default: claimed once per minute)")
    parser.add_argument("--setup-check", action="store_true")
    parser.add_argument("--make-setup-code", action="store_true")
    parser.add_argument("--set-commands", action="store_true")
    parser.add_argument("--env", default=".env")
    args = parser.parse_args(argv)
    load_dotenv(Path(args.env))
    cfg = Config.from_env()
    cron_seconds = resolve_cron_seconds(
        args.cron_seconds, os.environ.get("CRON_CYCLE_SECONDS"))
    cfg.cron_cycle_seconds = cron_seconds
    if args.setup_check:
        return setup_check(cfg)
    if args.make_setup_code:
        return make_setup_code(cfg)
    db = DB(cfg.db_path)
    migrate(db)
    # Owner-rotated token (admin panel) wins over .env from next cycle.
    cfg.env_token = cfg.bot_token
    override = db.setting("bot_token_override")
    if override and valid_bot_token(override):
        cfg.bot_token = override
    has_admin = bool(cfg.admin_ids) or bool(
        [x for x in re.split(r"[,\s]+", db.setting("extra_admin_ids", ""))
         if x.isdigit()])
    missing = []
    if not cfg.bot_token:
        missing.append("TELEGRAM_BOT_TOKEN")
    if not has_admin:
        missing.append("ADMIN_TELEGRAM_IDS")
    if missing:
        print("متغیرهای محیطی تنظیم نشده:", ", ".join(missing), file=sys.stderr)
        print("فایل .env.example را ببینید.", file=sys.stderr)
        return 2
    tg = Telegram(cfg.bot_token)
    bot = ShopBot(db, tg, cfg)
    # Defer command/description sync to the periodic slot in cron
    # mode so a version bump never delays the first reply of a
    # short staggered cycle.
    commands_due = db.meta_get("commands_version") != VERSION and \
        now_ts() - int(db.meta_get("commands_attempt", "0") or 0) > 3600 and \
        (not args.cron or args.periodic or periodic_due(db))
    if args.set_commands or commands_due:
        db.meta_set("commands_attempt", now_ts())
        try:
            tg.set_commands(builder=cfg.builder_mode)
            if cfg.builder_mode:
                tg.set_description(
                    "مشتی بات — ربات‌ساز فروش اشتراک. توکن BotFather را "
                    "بدهید، ربات فروش آماده‌تان را تحویل بگیرید.")
                tg.set_short_description("مشتی بات | ربات‌ساز فروش اشتراک")
            else:
                tg.set_description(f"{bot.brand()} — فروش اشتراک")
                tg.set_short_description(f"{bot.brand()} | فروش اشتراک")
            db.meta_set("commands_version", VERSION)
        except Exception:
            pass  # best effort; retried next cycle
    if cfg.builder_mode:
        bot._protect_registry_db()
        manager = BotManager(bot)
        if args.cron:
            run_manager_cron(manager, cron_seconds,
                             force_periodic=args.periodic)
        else:
            run_manager_continuous(manager)
    elif args.cron:
        run_cron(bot, cron_seconds, force_periodic=args.periodic)
    else:
        run_continuous(bot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
