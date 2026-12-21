#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License v3.0. See LICENSE.
"""
Multi-panel drivers.

Every driver normalizes to ServiceInfo and implements:
  test_connection, create_service, get_service, modify_service,
  delete_service (disable where delete is not offered), reset_usage.

Credentials can be entered in the bot's admin panel and stored in
SQLite (the shop owner's explicit choice; shown masked, never
logged). Environment variables PANEL_<REF>_USERNAME / _PASSWORD /
_TOKEN / _API_KEY remain a fallback when the DB value is empty.

Drivers other than PasarGuard are implemented from public API docs
and mock tests; each needs live verification against a real panel
of that type before production use (see README parity table).
"""

from __future__ import annotations

import base64
import ipaddress
import json
import math
import os
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid as uuidlib
from dataclasses import dataclass, field
from datetime import datetime, timezone

GB = 1024 ** 3
DAY = 86400


class PanelError(Exception):
    pass


# ---------------------------------------------------------------------------
# Admin-input hygiene + Persian error text.
#
# Panel credentials/URLs are pasted into Telegram by a human, often from
# a phone keyboard: zero-width joiners, RTL marks, BOMs, surrounding
# quotes, a copied "Bearer " prefix, Persian/Arabic digits and stray
# newlines are all common. Before v3.5 those bytes went to the panel
# verbatim, so a perfectly good key "did not connect" (401) with no
# hint why. Everything below normalizes at the boundary and explains
# failures in Persian first (English code/status kept for support).
# ---------------------------------------------------------------------------

_ZERO_WIDTH_RE = re.compile(
    "[​‌‍⁠﻿‎‏‪-‮⁦-⁩]")
_FA_AR_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩",
                              "01234567890123456789")


def normalize_digits_pa(text):
    """Persian/Arabic digits -> Latin (keys typed on a FA keyboard)."""
    return str(text if text is not None else "").translate(_FA_AR_DIGITS)


def clean_secret_input(value, strip_internal=False):
    """Trim a pasted secret: zero-width/RTL marks, BOM, surrounding
    quotes/backticks and outer whitespace. ``strip_internal`` also
    removes inner whitespace/newlines (tokens/keys never contain any;
    passwords may, so they keep theirs)."""
    text = _ZERO_WIDTH_RE.sub("", str(value if value is not None else ""))
    text = text.strip().strip("`'\"«»").strip()
    if strip_internal:
        text = re.sub(r"\s+", "", text)
    return text


_REDOX_KEY_RE = re.compile(r"sk_live_[A-Za-z0-9_\-]+")


def clean_redox_api_key(value):
    """Normalize a pasted Redox API key -> (key, Persian error|None).

    Accepts the shapes admins actually paste: bare key, ``Bearer
    sk_live_...``, a whole copied line (``API Key: sk_live_...``),
    quoted, split across lines, or typed with Persian digits. The
    ``sk_live_`` prefix is mandatory — anything else is rejected here
    with a clear message instead of a mysterious 401 later."""
    text = normalize_digits_pa(_ZERO_WIDTH_RE.sub(
        "", str(value if value is not None else "")))
    match = _REDOX_KEY_RE.search(re.sub(r"\s+", "", text))
    if match and len(match.group(0)) >= len("sk_live_") + 4:
        return match.group(0), None
    if match:
        return "", ("کلید API ردوکس ناقص به نظر می‌رسد؛ کلید کامل را از "
                    "بخش «توسعه» پنل ردوکس کپی کنید (با sk_live_ شروع "
                    "می‌شود).")
    return "", ("کلید API ردوکس معتبر نیست؛ کلید باید با sk_live_ شروع "
                "شود. از بخش «توسعه» پنل ردوکس یک کلید بسازید و همان "
                "را بفرستید (رمز ورود پنل یا لینک اشتراک، کلید API "
                "نیست).")


def normalize_panel_base_url(value):
    """Normalize an admin-pasted panel base URL.

    ``panel.example.com:8000`` (no scheme), quoted/zero-width pastes
    and trailing slashes/punctuation all become a usable https URL.
    Query/fragment copied from the browser address bar are dropped
    (they can never be part of an API base). Empty stays empty
    (caller decides the default)."""
    text = clean_secret_input(value, strip_internal=True)
    text = text.rstrip(".,;")
    if not text or text == "-":
        return ""
    if "://" not in text:
        # host[:port][/path] pasted without a scheme.
        text = "https://" + text.lstrip("/")
    text = text.split("#", 1)[0].split("?", 1)[0]
    return text.rstrip("/")


# Path segments that mean "the admin pasted a web page of the panel,
# not its API root". PasarGuard/Marzban dashboards live at
# /dashboard/ (login under it), docs at /docs, subscription links
# under /sub/<token>. Appending /api/... after any of those hits the
# static frontend, which answers POST with HTTP 405 — the exact
# «pasarguard auth failed (HTTP 405)» seen live on 2026-12-16.
_WEB_PAGE_SEGMENTS = ("dashboard", "login", "docs", "redoc", "sub")
_API_SUFFIXES = (("api", "admin", "token"), ("api", "admins", "token"),
                 ("api", "admin"), ("api", "admins"), ("api",),
                 ("admin", "token"), ("admins", "token"))


def normalize_marzban_family_base_url(value):
    """API root for PasarGuard/Marzban/Marzneshin drivers.

    These drivers append ``/api/...`` themselves, so a pasted
    dashboard/login/docs/subscription/API URL is reduced to the
    root (keeping any reverse-proxy prefix before it, e.g.
    ``https://host/pg/dashboard`` -> ``https://host/pg``)."""
    base = normalize_panel_base_url(value)
    if not base:
        return ""
    parsed = urllib.parse.urlparse(base)
    if not parsed.netloc:
        return base
    segments = [s for s in parsed.path.split("/") if s]
    lowered = [s.lower() for s in segments]
    for marker in _WEB_PAGE_SEGMENTS:
        if marker in lowered:
            cut = lowered.index(marker)
            segments, lowered = segments[:cut], lowered[:cut]
            break
    changed = True
    while changed and segments:
        changed = False
        for suffix in _API_SUFFIXES:
            n = len(suffix)
            if tuple(lowered[-n:]) == suffix:
                segments, lowered = segments[:-n], lowered[:-n]
                changed = True
                break
    path = "/" + "/".join(segments) if segments else ""
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def http_error_fa(status, body=None, what="پنل"):
    """Persian explanation for an HTTP failure from a panel API."""
    if status == 429:
        return (f"{what} موقتاً درخواست‌ها را محدود کرده است "
                f"(HTTP 429 rate_limited)؛ یک دقیقه صبر کنید و دوباره "
                f"تلاش کنید (wait a minute and retry).")
    if status in (401, 403):
        return (f"احراز هویت {what} رد شد (HTTP {status})؛ نام کاربری/"
                f"رمز یا توکن/کلید API این پنل را در مدیریت بررسی کنید.")
    if status == 404:
        return (f"{what} در این آدرس پیدا نشد (HTTP 404)؛ آدرس پایه پنل "
                f"(base_url) و مسیر API را بررسی کنید.")
    if status == 405:
        return (f"روش درخواست برای این آدرس مجاز نیست (HTTP 405)؛ "
                f"معمولاً یعنی آدرس پایه به صفحه وب پنل اشاره می‌کند "
                f"(مثل .../dashboard یا .../login) یا http است و به "
                f"https ریدایرکت می‌شود. آدرس پایه را فقط ریشه پنل "
                f"بگذارید؛ مثال: https://panel.example.com:8000 "
                f"(بدون /dashboard و بدون /api در انتها).")
    if status >= 500:
        return (f"خطای داخلی {what} (HTTP {status})؛ کمی بعد دوباره "
                f"تلاش کنید (retry later).")
    if isinstance(body, str) and body.strip():
        return (f"پاسخ {what} JSON نبود (HTTP {status})؛ احتمالاً آدرس "
                f"به صفحه وب پنل اشاره می‌کند، نه API آن. آدرس پایه را "
                f"بررسی کنید.")
    return f"درخواست به {what} ناموفق بود (HTTP {status})."


def transport_error_fa(exc, what="پنل"):
    """Classify a transport exception (timeout/DNS/SSL/refused)."""
    name = exc.__class__.__name__
    if isinstance(exc, (TimeoutError, socket.timeout)) or \
            "timed out" in str(exc).lower():
        detail = ("مهلت اتصال تمام شد (timeout)؛ سرور پنل کند است یا "
                  "از این هاست در دسترس نیست.")
    elif isinstance(exc, socket.gaierror):
        detail = ("نام دامنه پنل پیدا نشد (DNS)؛ آدرس پنل را بررسی "
                  "کنید.")
    elif isinstance(exc, ssl.SSLError):
        detail = ("خطای گواهی SSL پنل؛ گواهی دامنه پنل معتبر/مطابق "
                  "نیست (یا مسیر CA را در گزینه‌های پنل تنظیم کنید).")
    elif isinstance(exc, ConnectionRefusedError):
        detail = "اتصال رد شد (connection refused)؛ سرویس پنل روی آن پورت بالا نیست."
    elif isinstance(exc, (ConnectionError, OSError)):
        detail = f"اتصال شبکه به پنل قطع شد ({name})."
    elif isinstance(exc, ValueError):
        detail = "آدرس پنل معتبر نیست؛ آدرس پایه (base_url) را بررسی کنید."
    else:
        detail = f"خطای اتصال ({name})."
    return f"panel unreachable — اتصال به {what} برقرار نشد: {detail}"


def now_ts():
    return int(time.time())


def parse_expire(value):
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)):
        v = int(value)
        if v > 10_000_000_000:
            v //= 1000
        return v or None
    text = str(value).strip()
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return parse_expire(int(text))
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return None


def iso(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass
class ServiceInfo:
    username: str
    external_id: str = ""
    sub_url: str = ""
    used_bytes: int = 0
    limit_bytes: int = 0          # 0 = unlimited/unknown
    expire_ts: int | None = None
    status: str = "active"        # active|disabled|expired|limited|unknown
    raw: dict = field(default_factory=dict)


@dataclass
class PanelConfig:
    type: str
    name: str = ""
    base_url: str = ""
    cred_ref: str = "MAIN"
    options: dict = field(default_factory=dict)   # group_ids, inbound_id, squads...
    recipe: dict = field(default_factory=dict)    # custom panel recipe
    allow_lan: bool = False
    credentials: dict = field(default_factory=dict)  # DB-entered, masked in UI

    def secret(self, kind):
        # DB credential (entered in admin panel) wins; env is fallback.
        value = (self.credentials or {}).get(kind, "")
        if value:
            return value
        ref = re.sub(r"[^A-Z0-9]", "_", (self.cred_ref or "MAIN").upper())
        value = os.environ.get(f"PANEL_{ref}_{kind}", "")
        if not value and ref == "MAIN":
            # Legacy single-panel env names (PasarGuard primary panel).
            legacy = {"USERNAME": "PASARGUARD_ADMIN_USERNAME",
                      "PASSWORD": "PASARGUARD_ADMIN_PASSWORD",
                      "TOKEN": "PASARGUARD_API_TOKEN",
                      "API_KEY": "PASARGUARD_API_KEY"}
            value = os.environ.get(legacy.get(kind, ""), "")
        return value


# ---------------------------------------------------------------------------
# HTTP layer (injectable transport for tests)
# Transport contract: fn(method,url,headers,json_body,form_body,timeout,
# ssl_context) -> (status, body) or (status, body, headers_dict)
# ---------------------------------------------------------------------------

MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """A public panel URL must not redirect the bot into the LAN /
    cloud-metadata range (SSRF via 30x). LAN panels opt in per panel
    (allow_lan), exactly like the initial URL check."""

    def __init__(self, allow_lan=False):
        self.allow_lan = allow_lan

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        assert_public_url(newurl, allow_lan=self.allow_lan)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def urllib_transport(method, url, headers=None, json_body=None, form_body=None,
                     timeout=30, ssl_context=None, allow_lan=False):
    data, hdrs = None, dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode()
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    handlers = [_GuardedRedirectHandler(allow_lan=allow_lan)]
    if ssl_context is not None:
        handlers.append(urllib.request.HTTPSHandler(context=ssl_context))
    opener = urllib.request.build_opener(*handlers)
    try:
        with opener.open(req, timeout=timeout) as r:
            raw_bytes = r.read(MAX_RESPONSE_BYTES + 1)
            if len(raw_bytes) > MAX_RESPONSE_BYTES:
                raise PanelError(
                    "پاسخ پنل بیش از حد بزرگ است (سقف ۲ مگابایت)؛ "
                    "آدرس API را بررسی کنید.")
            raw = raw_bytes.decode("utf-8", "replace")
            return r.status, _maybe_json(raw), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read(MAX_RESPONSE_BYTES + 1)[:MAX_RESPONSE_BYTES] \
            .decode("utf-8", "replace")
        return e.code, _maybe_json(raw), dict(e.headers.items()) if e.headers else {}


def _maybe_json(raw):
    raw = (raw or "").strip()
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def assert_public_url(url, allow_lan=False):
    """SSRF guard for admin-supplied panel URLs / custom recipes."""
    parsed = urllib.parse.urlparse(normalize_panel_base_url(url))
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PanelError(
            f"آدرس پنل معتبر نیست (invalid panel URL): {url!r} — "
            f"مثال درست: https://panel.example.com")
    if allow_lan:
        return
    host = parsed.hostname
    if host in ("localhost",) or host.endswith(".local"):
        raise PanelError(
            "آدرس پنل به localhost/شبکه محلی اشاره می‌کند؛ اگر پنل "
            "واقعاً روی LAN است، «اجازه LAN» را برای این پنل فعال کنید.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        infos = [(None, None, None, None, (str(literal), 0))]
    else:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return  # DNS failure surfaces later as a connection error
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise PanelError(
                "آدرس پنل به یک IP خصوصی/داخلی می‌رسد؛ اگر پنل واقعاً "
                "روی شبکه محلی است، «اجازه LAN» را فعال کنید.")


class BaseDriver:
    type = "base"

    def __init__(self, cfg: PanelConfig, transport=None):
        self.cfg = cfg
        self.transport = transport or urllib_transport
        # A scheme-less host pasted by the admin (panel.example.com)
        # used to produce relative URLs that could never connect.
        self.base = normalize_panel_base_url(cfg.base_url or "")
        ca = (cfg.options or {}).get("ca_file") or \
            os.environ.get("PANEL_CA_FILE", "") or \
            os.environ.get("PASARGUARD_CA_FILE", "")
        self._ssl = ssl.create_default_context(cafile=ca) if ca else None

    def http(self, method, url, headers=None, json_body=None, form_body=None):
        if not url.startswith("http"):
            if not self.base:
                raise PanelError(
                    "آدرس پایه این پنل تنظیم نشده است؛ از مدیریت ← "
                    "پنل‌ها ← ویرایش مشخصات، «آدرس پنل» را وارد کنید.")
            url = self.base + url
        kwargs = {"ssl_context": self._ssl} if self._ssl else {}
        if getattr(self.cfg, "allow_lan", False):
            kwargs["allow_lan"] = True
        timeout = getattr(self, "timeout", 30) or 30
        try:
            result = self.transport(method, url, headers=headers or {},
                                    json_body=json_body, form_body=form_body,
                                    timeout=timeout, **kwargs)
        except TypeError as e:
            # Only a transport that rejects an optional kwarg
            # (ssl_context / allow_lan) may be retried without it.
            # Retrying any other TypeError would re-send the request
            # (double-create risk).
            if "ssl_context" not in str(e) and "allow_lan" not in str(e):
                raise PanelError(transport_error_fa(e)) from e
            try:
                result = self.transport(
                    method, url, headers=headers or {},
                    json_body=json_body, form_body=form_body,
                    timeout=timeout)
            except Exception as e2:
                raise PanelError(transport_error_fa(e2)) from e2
        except PanelError:
            raise
        except Exception as e:  # connection refused, TLS, timeout...
            raise PanelError(transport_error_fa(e)) from e
        if len(result) == 2:
            status, body, hdrs = result[0], result[1], {}
        else:
            status, body, hdrs = result
        if status == 429:
            # Rate-limited on every driver: surface one clear,
            # retryable Persian error instead of each driver's
            # generic "failed (HTTP 429)".
            server_msg = ""
            if isinstance(body, dict):
                server_msg = str(body.get("message") or
                                 body.get("detail") or "")
            raise PanelError(http_error_fa(429, body) +
                             (f" [{server_msg}]" if server_msg else ""))
        return status, body, hdrs

    def abs_url(self, url):
        if not url:
            return ""
        if url.startswith("/"):
            p = urllib.parse.urlparse(self.base)
            return f"{p.scheme}://{p.netloc}{url}"
        return url

    # interface ---------------------------------------------------------
    @staticmethod
    def _not_found_is_user(body, username):
        """True when a 404 body is the panel saying "no such user"
        (auth + API path proven) rather than a generic web-server
        404 (wrong base_url — the old false-positive health check)."""
        if not isinstance(body, dict):
            return False
        text = " ".join(str(body.get(k) or "") for k in
                        ("detail", "message", "error", "msg")).lower()
        return username.lower() in text or "user" in text or \
            "کاربر" in text

    def test_connection(self):
        try:
            info = self.get_service("__healthcheck_nonexistent__")
        except PanelError as e:
            return False, str(e)
        if info is not None:
            return True, "ok"
        # A bare 404 proves nothing: a wrong base_url also 404s.
        # Drivers with a real identity endpoint override this.
        return False, http_error_fa(404)

    def create_service(self, username, gb, days, note=""): raise NotImplementedError
    def get_service(self, username, external_id=""): raise NotImplementedError
    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True): raise NotImplementedError

    def delete_service(self, username, external_id=""):
        return self.modify_service(username, external_id, enable=False)

    def reset_usage(self, username, external_id=""):
        raise PanelError("reset usage not supported by this panel driver")

    def revoke_sub_url(self, username, external_id=""):
        raise PanelError("تغییر لینک اشتراک در این پنل پشتیبانی نمی‌شود")

    def modify_devices(self, username, external_id="", devices=1):
        raise PanelError("محدودیت دستگاه در این پنل پشتیبانی نمی‌شود")


def _status(raw):
    s = str(raw or "").lower()
    if s in ("active", "enable", "enabled", "true"):
        return "active"
    if s in ("disabled", "disable", "inactive", "false"):
        return "disabled"
    if s in ("expired", "expire"):
        return "expired"
    if s in ("limited", "limit"):
        return "limited"
    if s in ("on_hold", "onhold"):
        return "active"
    return s or "unknown"


# ---------------------------------------------------------------------------
# PasarGuard + Marzban (Marzban-family, singular /api/user)
# ---------------------------------------------------------------------------

class MarzbanFamilyDriver(BaseDriver):
    type = "marzban"
    auth_path = "/api/admin/token"

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        # A pasted /dashboard (or /login, /api, sub-link) base made
        # every call hit the web frontend -> HTTP 405 on auth.
        self.base = normalize_marzban_family_base_url(self.base)
        self._stored_token = (cfg.secret("TOKEN")
                              or cfg.secret("API_KEY") or None)
        self._token = self._stored_token

    def _auth_headers(self):
        token = self._token_value()
        # PasarGuard API keys (pg_key_...) authenticate via
        # X-Api-Key / "Authorization: apikey ...", not Bearer.
        if str(token).startswith("pg_key_"):
            return {"X-Api-Key": token}
        return {"Authorization": f"Bearer {token}"}

    def _token_value(self):
        if self._token:
            return self._token
        username = (self.cfg.secret("USERNAME") or "").strip()
        password = (self.cfg.secret("PASSWORD") or "").strip()
        form = {"username": username, "password": password,
                "grant_type": "password"}
        # PasarGuard builds differ: some take form login at
        # /api/admin/token, newer/other builds JSON or the plural
        # /api/admins/token. A panel that 404/405/422s the first
        # shape used to be rejected outright («بعضی پنل‌های
        # پاسارگاد رو قبول نمی‌کنه», 2026-12-21); try each shape
        # until one returns a token. Wrong credentials (401/403)
        # stop immediately — no credential guessing.
        attempts = []
        for path in (self.auth_path, "/api/admins/token"):
            if path not in [a[0] for a in attempts]:
                attempts.append((path, "form"))
                attempts.append((path, "json"))
        status, body = 0, {}
        first_status, first_body = 0, {}
        for path, shape in attempts:
            if shape == "form":
                status, body, _ = self.http("POST", path, form_body=form)
            else:
                status, body, _ = self.http(
                    "POST", path,
                    json_body={"username": username,
                               "password": password})
            if status == 405 and self.base.startswith("http://"):
                https_base = "https://" + self.base[len("http://"):]
                if shape == "form":
                    status, body, _ = self.http(
                        "POST", https_base + path, form_body=form)
                else:
                    status, body, _ = self.http(
                        "POST", https_base + path,
                        json_body={"username": username,
                                   "password": password})
                if status == 200:
                    self.base = https_base
            token = None
            if isinstance(body, dict):
                token = (body.get("access_token") or body.get("token")
                         or (body.get("data") or {}).get("access_token")
                         if isinstance(body.get("data"), dict)
                         else body.get("access_token") or body.get("token"))
            if status == 200 and token:
                self._token = token
                return token
            if not first_status:
                first_status, first_body = status, body
            if status in (401, 403):
                break
        if status == 404 and first_status not in (0, 404):
            # Later fallback paths 404ing must not mask the real
            # first answer (e.g. 405 = dashboard URL as base).
            status, body = first_status, first_body
        raise PanelError(
            f"{self.type} auth failed (HTTP {status}) — " +
            http_error_fa(status, body, "پنل"))

    def _call(self, method, path, json_body=None):
        status, body, _ = self.http(method, path,
                                    headers=self._auth_headers(),
                                    json_body=json_body)
        if status in (401, 403) and self._stored_token:
            # A stale/invalid saved token (or API key) must not block
            # a panel whose username/password are correct: the saved
            # token used to win over login forever, so the panel
            # answered 403 even with right credentials (insanvpn /
            # subs.henlo.ir screenshot, 2026-12-18). Drop it and fall
            # back to username/password login once.
            if self.cfg.secret("USERNAME") and self.cfg.secret("PASSWORD"):
                self._stored_token = None
                self._token = None
                try:
                    status, body, _ = self.http(
                        method, path, headers=self._auth_headers(),
                        json_body=json_body)
                except PanelError:
                    # Login fallback failed too: keep the original
                    # auth-rejected answer, not the login endpoint's.
                    pass
        elif status == 401 and not self._stored_token:
            self._token = None
            status, body, _ = self.http(method, path,
                                        headers=self._auth_headers(),
                                        json_body=json_body)
        return status, body

    def test_connection(self):
        try:
            # Identity endpoint first: proves base_url + credentials.
            for identity in ("/api/admin", "/api/admin/me",
                             "/api/admins/me", "/api/groups"):
                status, body = self._call("GET", identity)
                if status == 200 and isinstance(body, (dict, list)):
                    who = body.get("username") or "" \
                        if isinstance(body, dict) else ""
                    return True, "ok" + (f" (ادمین پنل: {who})"
                                         if who else "")
                if status in (401, 403):
                    return False, http_error_fa(status, body)
            # Builds without /api/admin: a user-not-found 404 from the
            # real user endpoint still proves auth + API path; a
            # generic 404 (wrong base_url) does not.
            probe = "__healthcheck_nonexistent__"
            status, body = self._call(
                "GET", "/api/user/" + urllib.parse.quote(probe, safe=""))
            if status == 200 and isinstance(body, dict):
                return True, "ok"
            if status == 404 and self._not_found_is_user(body, probe):
                return True, "ok"
            return False, http_error_fa(status, body)
        except PanelError as e:
            return False, str(e)

    def _info(self, body, username=""):
        return ServiceInfo(
            username=body.get("username") or username,
            external_id=str(body.get("id") or ""),
            sub_url=self.abs_url(body.get("subscription_url") or ""),
            used_bytes=int(body.get("used_traffic") or 0),
            limit_bytes=int(body.get("data_limit") or 0),
            expire_ts=parse_expire(body.get("expire")),
            status=_status(body.get("status")),
            raw=body if isinstance(body, dict) else {})

    def _create_payload(self, username, gb, days, note):
        payload = {"username": username, "status": "active",
                   "data_limit": int(gb * GB),
                   "expire": now_ts() + int(days) * DAY}
        proxies = self.cfg.options.get("proxies")
        inbounds = self.cfg.options.get("inbounds")
        if proxies:
            payload["proxies"] = proxies
        if inbounds:
            payload["inbounds"] = inbounds
        if note:
            payload["note"] = note
        return payload

    def create_service(self, username, gb, days, note=""):
        payload = self._create_payload(username, gb, days, note)
        status, body = self._call("POST", "/api/user", payload)
        if status in (404, 405):
            # Newer PasarGuard builds create at plural /api/users;
            # 404/405 means nothing was created, so retry is safe.
            status, body = self._call("POST", "/api/users", payload)
        if status not in (200, 201) or not isinstance(body, dict):
            raise PanelError(f"{self.type} create failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def get_service(self, username, external_id=""):
        status, body = self._call(
            "GET", "/api/user/" + urllib.parse.quote(username, safe=""))
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"{self.type} get failed (HTTP {status})")
        return self._info(body, username)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        payload = {"status": "active" if enable else "disabled"}
        if data_limit_bytes is not None:
            payload["data_limit"] = int(data_limit_bytes)
        if expire_ts is not None:
            payload["expire"] = self._expire_value(expire_ts)
        status, body = self._call(
            "PUT", "/api/user/" + urllib.parse.quote(username, safe=""), payload)
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"{self.type} modify failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def _expire_value(self, ts):
        return int(ts)

    def delete_service(self, username, external_id=""):
        status, body = self._call(
            "DELETE", "/api/user/" + urllib.parse.quote(username, safe=""))
        if status not in (200, 204, 404):
            raise PanelError(f"{self.type} delete failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        status, body = self._call(
            "POST", "/api/user/" + urllib.parse.quote(username, safe="") + "/reset")
        if status != 200:
            raise PanelError(f"{self.type} reset failed (HTTP {status})")
        return self._info(body, username) if isinstance(body, dict) and body else \
            self.get_service(username)


    def revoke_sub_url(self, username, external_id=""):
        status, body = self._call(
            "POST", "/api/user/" + urllib.parse.quote(username, safe="")
            + "/revoke_sub")
        if status != 200:
            raise PanelError(
                f"{self.type} revoke_sub failed (HTTP {status}): "
                f"{str(body)[:200]}")
        if isinstance(body, dict) and body:
            return self._info(body, username)
        return self.get_service(username)


class PasarGuardDriver(MarzbanFamilyDriver):
    """PasarGuard v5.x: group_ids required; expire format configurable
    (unix default per v5 SDK helpers; iso/ms for other builds)."""
    type = "pasarguard"

    def _expire_value(self, ts):
        fmt = str(self.cfg.options.get("expire_format")
                  or os.environ.get("PASARGUARD_EXPIRE_FORMAT", "unix")).lower()
        if fmt == "iso":
            return iso(ts)
        if fmt == "ms":
            return int(ts) * 1000
        return int(ts)

    def group_ids(self):
        """Group ids for new users. Explicit option/env wins; else
        auto-discover from the panel: a group matching the configured
        name if there is one, otherwise ALL groups (a sales bot's
        customers need every inbound the panel offers). Before
        v3.6.1 only a group literally named "Default" was accepted,
        so panels whose group had any other name connected fine and
        then failed every order with «group_ids unknown»."""
        ids = self.cfg.options.get("group_ids") or []
        if isinstance(ids, str):
            ids = [int(x) for x in re.split(r"[,\s]+", ids) if x.isdigit()]
        if ids:
            return [int(i) for i in ids]
        env_ids = os.environ.get("PASARGUARD_GROUP_IDS", "")
        ids = [int(x) for x in re.split(r"[,\s]+", env_ids) if x.isdigit()]
        if ids:
            return ids
        cached = getattr(self, "_discovered_group_ids", None)
        if cached:
            return list(cached)
        name = self.cfg.options.get("group_name") or \
            os.environ.get("PASARGUARD_GROUP_NAME", "Default")
        last_status = None
        for path in ("/api/groups", "/api/group"):
            status, body = self._call("GET", path)
            last_status = status
            if status != 200:
                continue
            groups = body if isinstance(body, list) else \
                (body.get("groups") or body.get("items") or
                 body.get("data") or body.get("results") or []) \
                if isinstance(body, dict) else []
            found = []
            for g in groups:
                if not isinstance(g, dict) or g.get("id") is None:
                    continue
                try:
                    gid = int(g["id"])
                except (TypeError, ValueError):
                    continue
                if str(g.get("name", "")).strip().lower() == \
                        str(name).strip().lower():
                    self._discovered_group_ids = [gid]
                    return [gid]
                found.append(gid)
            if found:
                self._discovered_group_ids = found
                return list(found)
        raise PanelError(
            "گروهی در پنل پاسارگارد پیدا نشد"
            + (f" (HTTP {last_status})" if last_status else "")
            + "؛ اول در خود پنل پاسارگارد یک گروه بسازید و اینباندها "
              "را به آن وصل کنید، یا شناسه گروه را در مدیریت ← پنل‌ها "
              "← ویرایش مشخصات ← «شناسه گروه‌ها» وارد کنید. "
              "(PasarGuard group_ids unknown)")

    def test_connection(self):
        ok, msg = super().test_connection()
        if not ok:
            return ok, msg
        # Auth alone is not sellable: creating a user also needs
        # group_ids. Verify discovery now so the admin learns at
        # connect time, not from a failed customer order.
        try:
            ids = self.group_ids()
        except PanelError as e:
            return False, str(e)
        return True, msg + f" (گروه‌های پاسارگارد: {','.join(map(str, ids))})"

    def _create_payload(self, username, gb, days, note):
        payload = {"username": username, "status": "active",
                   "data_limit": int(gb * GB),
                   "expire": self._expire_value(now_ts() + int(days) * DAY),
                   "group_ids": self.group_ids()}
        if note:
            payload["note"] = note
        return payload


class MarzbanDriver(MarzbanFamilyDriver):
    type = "marzban"


# ---------------------------------------------------------------------------
# Marzneshin (plural /api/users, service_ids, expire strategies)
# ---------------------------------------------------------------------------

class MarzneshinDriver(BaseDriver):
    type = "marzneshin"

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        self.base = normalize_marzban_family_base_url(self.base)
        self._token = cfg.secret("TOKEN") or None

    def _token_value(self):
        if self._token:
            return self._token
        status, body, _ = self.http(
            "POST", "/api/admins/token",
            form_body={"username": self.cfg.secret("USERNAME"),
                       "password": self.cfg.secret("PASSWORD"),
                       "grant_type": "password"})
        token = body.get("access_token") if isinstance(body, dict) else None
        if status != 200 or not token:
            raise PanelError(f"marzneshin auth failed (HTTP {status}) — "
                             + http_error_fa(status, body, "پنل"))
        self._token = token
        return token

    def _call(self, method, path, json_body=None):
        headers = {"Authorization": f"Bearer {self._token_value()}"}
        status, body, _ = self.http(method, path, headers=headers, json_body=json_body)
        if status == 401 and not self.cfg.secret("TOKEN"):
            self._token = None
            headers = {"Authorization": f"Bearer {self._token_value()}"}
            status, body, _ = self.http(method, path, headers=headers, json_body=json_body)
        return status, body

    def test_connection(self):
        try:
            status, body = self._call("GET", "/api/admins/me")
            if status == 200 and isinstance(body, dict):
                who = body.get("username") or ""
                return True, "ok" + (f" (ادمین پنل: {who})" if who else "")
            if status in (401, 403):
                return False, http_error_fa(status, body)
            probe = "__healthcheck_nonexistent__"
            status, body = self._call(
                "GET", "/api/users/" + urllib.parse.quote(probe, safe=""))
            if status == 200 and isinstance(body, dict):
                return True, "ok"
            if status == 404 and self._not_found_is_user(body, probe):
                return True, "ok"
            return False, http_error_fa(status, body)
        except PanelError as e:
            return False, str(e)

    def _info(self, body, username=""):
        return ServiceInfo(
            username=body.get("username") or username,
            external_id=str(body.get("id") or ""),
            sub_url=self.abs_url(body.get("subscription_url") or ""),
            used_bytes=int(body.get("used_traffic") or 0),
            limit_bytes=int(body.get("data_limit") or 0),
            expire_ts=parse_expire(body.get("expire_date") or body.get("expire")),
            status=_status(body.get("status") or
                           ("active" if body.get("enabled", True) else "disabled")),
            raw=body)

    def _service_ids(self):
        ids = self.cfg.options.get("service_ids") or []
        if isinstance(ids, str):
            ids = [int(x) for x in re.split(r"[,\s]+", ids) if x.isdigit()]
        return [int(i) for i in ids]

    def create_service(self, username, gb, days, note=""):
        payload = {"username": username, "data_limit": int(gb * GB),
                   "expire_strategy": "fixed_date",
                   "expire_date": iso(now_ts() + int(days) * DAY),
                   "service_ids": self._service_ids()}
        if note:
            payload["note"] = note
        status, body = self._call("POST", "/api/users", payload)
        if status not in (200, 201) or not isinstance(body, dict):
            raise PanelError(f"marzneshin create failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def get_service(self, username, external_id=""):
        status, body = self._call(
            "GET", "/api/users/" + urllib.parse.quote(username, safe=""))
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"marzneshin get failed (HTTP {status})")
        return self._info(body, username)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        payload = {"enabled": bool(enable)}
        if data_limit_bytes is not None:
            payload["data_limit"] = int(data_limit_bytes)
        if expire_ts is not None:
            payload["expire_strategy"] = "fixed_date"
            payload["expire_date"] = iso(expire_ts)
        status, body = self._call(
            "PUT", "/api/users/" + urllib.parse.quote(username, safe=""), payload)
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"marzneshin modify failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def delete_service(self, username, external_id=""):
        status, _ = self._call(
            "DELETE", "/api/users/" + urllib.parse.quote(username, safe=""))
        if status not in (200, 204, 404):
            raise PanelError(f"marzneshin delete failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        status, body = self._call(
            "POST", "/api/users/" + urllib.parse.quote(username, safe="") + "/reset")
        if status != 200:
            raise PanelError(f"marzneshin reset failed (HTTP {status})")
        return self.get_service(username)


# ---------------------------------------------------------------------------
# 3x-ui / Sanaei (clients inside inbounds; Bearer API token or login cookie)
# ---------------------------------------------------------------------------

class XuiDriver(BaseDriver):
    type = "3x-ui"

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        self._cookie = ""
        self._csrf = ""

    def _headers(self):
        token = self.cfg.secret("TOKEN") or self.cfg.secret("API_KEY")
        if token:
            return {"Authorization": f"Bearer {token}"}
        if not self._cookie:
            self._login()
        headers = {"Cookie": self._cookie}
        if self._csrf:
            headers["X-CSRF-Token"] = self._csrf
        return headers

    def _login(self):
        # Newer 3x-ui: GET /csrf-token then POST /login JSON.
        status, body, headers = self.http("GET", "/csrf-token")
        if isinstance(body, dict):
            self._csrf = body.get("obj") or body.get("csrfToken") or ""
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        status, body, headers = self.http(
            "POST", "/login",
            headers={"X-CSRF-Token": self._csrf, "Cookie": cookie},
            json_body={"username": self.cfg.secret("USERNAME"),
                       "password": self.cfg.secret("PASSWORD")})
        if status != 200 or (isinstance(body, dict) and body.get("success") is False):
            # Older builds: form login without CSRF.
            status, body, headers = self.http(
                "POST", "/login",
                form_body={"username": self.cfg.secret("USERNAME"),
                           "password": self.cfg.secret("PASSWORD")})
            if status != 200 or (isinstance(body, dict) and body.get("success") is False):
                raise PanelError(f"3x-ui login failed (HTTP {status}) — "
                                     + http_error_fa(status, body, "پنل"))
        self._cookie = headers.get("Set-Cookie", cookie).split(";")[0]
        if not self._cookie:
            raise PanelError("ورود به پنل 3x-ui انجام شد ولی کوکی نشست "
                             "برنگشت؛ آدرس پنل/مسیر (web base path) را "
                             "بررسی کنید.")

    def _call(self, method, path, json_body=None):
        status, body, _ = self.http(method, path, headers=self._headers(),
                                    json_body=json_body)
        if status in (401, 403) and not self.cfg.secret("TOKEN"):
            self._cookie = ""
            status, body, _ = self.http(method, path, headers=self._headers(),
                                        json_body=json_body)
        return status, body

    def test_connection(self):
        try:
            status, body = self._call("GET", "/panel/api/inbounds/list")
            if status == 200 and isinstance(body, dict) and \
                    body.get("success") is not False:
                obj = body.get("obj")
                count = len(obj) if isinstance(obj, list) else None
                return True, "ok" + (f" ({count} اینباند)" if count is not None else "")
            return False, http_error_fa(status, body)
        except PanelError as e:
            return False, str(e)

    def _inbound_ids(self):
        ids = self.cfg.options.get("inbound_ids") or \
            self.cfg.options.get("inbound_id") or []
        if isinstance(ids, (int, str)):
            ids = [ids]
        ids = [int(i) for i in ids if str(i).isdigit()]
        if not ids:
            raise PanelError("3x-ui inbound_ids not configured for this panel")
        return ids

    def _sub_url(self, username):
        sub_base = self.cfg.options.get("sub_base_url", "").rstrip("/")
        if sub_base:
            return f"{sub_base}/sub/{username}"
        p = urllib.parse.urlparse(self.base)
        return f"{p.scheme}://{p.netloc}/sub/{username}"

    def _client(self, username, gb, days, client_uuid):
        return {"id": client_uuid, "email": username, "enable": True,
                "flow": self.cfg.options.get("flow", ""),
                "limitIp": int(self.cfg.options.get("limit_ip", 0)),
                "totalGB": int(gb * GB),
                "expiryTime": (now_ts() + int(days) * DAY) * 1000,
                "subId": username, "tgId": ""}

    def create_service(self, username, gb, days, note=""):
        client_uuid = str(uuidlib.uuid4())
        client = self._client(username, gb, days, client_uuid)
        for inbound_id in self._inbound_ids():
            status, body = self._call(
                "POST", "/panel/api/inbounds/addClient",
                {"id": inbound_id, "settings": json.dumps({"clients": [client]})})
            if status != 200 or (isinstance(body, dict) and body.get("success") is False):
                raise PanelError(
                    f"3x-ui addClient failed (HTTP {status}): {str(body)[:200]}")
        return ServiceInfo(username=username, external_id=client_uuid,
                           sub_url=self._sub_url(username),
                           limit_bytes=int(gb * GB),
                           expire_ts=now_ts() + int(days) * DAY, status="active")

    def get_service(self, username, external_id=""):
        status, body = self._call(
            "GET", "/panel/api/inbounds/getClientTraffics/" +
            urllib.parse.quote(username, safe=""))
        obj = body.get("obj") if isinstance(body, dict) else None
        if status == 404 or obj in (None, {}):
            if isinstance(body, dict) and body.get("success"):
                return None
            if status == 404:
                return None
            raise PanelError(f"3x-ui getClientTraffics failed (HTTP {status})")
        if isinstance(obj, list):
            obj = obj[0] if obj else None
            if not obj:
                return None
        used = int(obj.get("up") or 0) + int(obj.get("down") or 0)
        return ServiceInfo(
            username=obj.get("email") or username, external_id=external_id,
            sub_url=self._sub_url(username), used_bytes=used,
            limit_bytes=int(obj.get("total") or obj.get("totalGB") or 0),
            expire_ts=parse_expire(obj.get("expiryTime")),
            status="active" if obj.get("enable", True) else "disabled", raw=obj)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        if not external_id:
            raise PanelError("3x-ui modify needs the client UUID (external_id)")
        current = self.get_service(username, external_id)
        client = {"id": external_id, "email": username, "enable": bool(enable),
                  "flow": self.cfg.options.get("flow", ""),
                  "limitIp": int(self.cfg.options.get("limit_ip", 0)),
                  "totalGB": int(data_limit_bytes if data_limit_bytes is not None
                                 else (current.limit_bytes if current else 0)),
                  "expiryTime": int((expire_ts if expire_ts is not None else
                                     (current.expire_ts or 0)) * 1000),
                  "subId": username, "tgId": ""}
        for inbound_id in self._inbound_ids():
            status, body = self._call(
                "POST", f"/panel/api/inbounds/updateClient/{external_id}",
                {"id": inbound_id, "settings": json.dumps({"clients": [client]})})
            if status != 200 or (isinstance(body, dict) and body.get("success") is False):
                raise PanelError(f"3x-ui updateClient failed (HTTP {status})")
        return self.get_service(username, external_id) or ServiceInfo(
            username=username, external_id=external_id, sub_url=self._sub_url(username),
            limit_bytes=client["totalGB"], expire_ts=parse_expire(client["expiryTime"]),
            status="active" if enable else "disabled")

    def delete_service(self, username, external_id=""):
        if not external_id:
            raise PanelError("3x-ui delete needs the client UUID (external_id)")
        for inbound_id in self._inbound_ids():
            status, body = self._call(
                "POST", f"/panel/api/inbounds/{inbound_id}/delClient/{external_id}")
            if status not in (200, 404):
                raise PanelError(f"3x-ui delClient failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        for inbound_id in self._inbound_ids():
            status, _ = self._call(
                "POST", f"/panel/api/inbounds/{inbound_id}/resetClientTraffic/"
                + urllib.parse.quote(username, safe=""))
            if status != 200:
                raise PanelError(f"3x-ui reset failed (HTTP {status})")
        return self.get_service(username, external_id)


# ---------------------------------------------------------------------------
# Hiddify Manager (admin proxy path in base_url, Hiddify-API-Key header)
# ---------------------------------------------------------------------------

class HiddifyDriver(BaseDriver):
    type = "hiddify"

    def _call(self, method, path, json_body=None):
        key = self.cfg.secret("API_KEY") or self.cfg.secret("TOKEN")
        if not key:
            raise PanelError("کلید API هیدیفای (UUID ادمین) برای این پنل "
                             "تنظیم نشده است؛ از مدیریت ← پنل‌ها آن را "
                             "وارد کنید.")
        return self.http(method, path, headers={"Hiddify-API-Key": key},
                         json_body=json_body)[:2]

    def _sub_url(self, user_uuid):
        client_base = self.cfg.options.get("client_base_url", "").rstrip("/")
        if client_base and user_uuid:
            return f"{client_base}/{user_uuid}/"
        return ""

    def _info(self, body, username=""):
        user_uuid = str(body.get("uuid") or "")
        used_gb = float(body.get("current_usage_GB") or 0)
        limit_gb = float(body.get("usage_limit_GB") or 0)
        expire = parse_expire(body.get("expire") or body.get("expiry_date"))
        if expire is None and body.get("start_date") and body.get("package_days"):
            start = parse_expire(body.get("start_date"))
            if start:
                expire = start + int(body["package_days"]) * DAY
        return ServiceInfo(
            username=body.get("name") or username, external_id=user_uuid,
            sub_url=self.abs_url(body.get("subscription_url") or "") or
            self._sub_url(user_uuid),
            used_bytes=int(used_gb * GB), limit_bytes=int(limit_gb * GB),
            expire_ts=expire,
            status="disabled" if body.get("enable") is False else "active",
            raw=body)

    def create_service(self, username, gb, days, note=""):
        payload = {"name": username, "usage_limit_GB": float(gb),
                   "package_days": int(days), "mode": "no_reset"}
        if note:
            payload["comment"] = note
        status, body = self._call("POST", "/api/v2/admin/user/", payload)
        if status not in (200, 201) or not isinstance(body, dict):
            raise PanelError(f"hiddify create failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def get_service(self, username, external_id=""):
        if not external_id:
            # Hiddify is UUID-centric; find by name in the user list.
            status, body = self._call("GET", "/api/v2/admin/user/")
            users = body if isinstance(body, list) else \
                (body.get("users") or []) if isinstance(body, dict) else []
            for u in users:
                if isinstance(u, dict) and u.get("name") == username:
                    return self._info(u, username)
            if status != 200:
                raise PanelError(f"hiddify list failed (HTTP {status})")
            return None
        status, body = self._call("GET", f"/api/v2/admin/user/{external_id}/")
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"hiddify get failed (HTTP {status})")
        return self._info(body, username)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        if not external_id:
            found = self.get_service(username)
            if not found:
                raise PanelError("hiddify user not found")
            external_id = found.external_id
        payload = {"enable": bool(enable)}
        if data_limit_bytes is not None:
            payload["usage_limit_GB"] = data_limit_bytes / GB
        if expire_ts is not None:
            # Hiddify validity = package_days from start; restart the
            # window so the absolute expiry matches the target.
            payload["package_days"] = max(1, round((expire_ts - now_ts()) / DAY))
            payload["start_date"] = datetime.fromtimestamp(
                now_ts(), tz=timezone.utc).date().isoformat()
        status, body = self._call(
            "PATCH", f"/api/v2/admin/user/{external_id}/", payload)
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"hiddify modify failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def delete_service(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            if not found:
                return True
            external_id = found.external_id
        status, _ = self._call("DELETE", f"/api/v2/admin/user/{external_id}/")
        if status not in (200, 204, 404):
            raise PanelError(f"hiddify delete failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            external_id = found.external_id if found else ""
        status, body = self._call(
            "PATCH", f"/api/v2/admin/user/{external_id}/", {"current_usage_GB": 0})
        if status != 200:
            raise PanelError(f"hiddify reset failed (HTTP {status})")
        return self._info(body, username) if isinstance(body, dict) and body else \
            self.get_service(username, external_id)

    def test_connection(self):
        try:
            status, body = self._call("GET", "/api/v2/panel/info/")
            if status == 200 and isinstance(body, (dict, list)):
                return True, "ok"
            return False, http_error_fa(status, body)
        except PanelError as e:
            return False, str(e)


# ---------------------------------------------------------------------------
# Remnawave (Bearer API token, internal squads, UUID-centric)
# ---------------------------------------------------------------------------

class RemnawaveDriver(BaseDriver):
    type = "remnawave"

    def _call(self, method, path, json_body=None):
        token = self.cfg.secret("TOKEN") or self.cfg.secret("API_KEY")
        if not token:
            raise PanelError("توکن API رمناویو برای این پنل تنظیم نشده است؛ "
                             "از مدیریت ← پنل‌ها آن را وارد کنید.")
        return self.http(method, path,
                         headers={"Authorization": f"Bearer {token}"},
                         json_body=json_body)[:2]

    def test_connection(self):
        try:
            status, body = self._call("GET", "/api/internal-squads")
            if status == 200 and isinstance(body, (dict, list)):
                return True, "ok"
            if status in (401, 403):
                return False, http_error_fa(status, body)
            probe = "__healthcheck_nonexistent__"
            status, body = self._call(
                "GET", "/api/users/by-username/" +
                urllib.parse.quote(probe, safe=""))
            if status == 200 and isinstance(body, dict):
                return True, "ok"
            if status == 404 and self._not_found_is_user(body, probe):
                return True, "ok"
            return False, http_error_fa(status, body)
        except PanelError as e:
            return False, str(e)

    @staticmethod
    def _unwrap(body):
        if isinstance(body, dict) and isinstance(body.get("response"), dict):
            return body["response"]
        return body if isinstance(body, dict) else {}

    def _info(self, body, username=""):
        body = self._unwrap(body)
        return ServiceInfo(
            username=body.get("username") or username,
            external_id=str(body.get("uuid") or ""),
            sub_url=self.abs_url(body.get("subscriptionUrl") or
                                 body.get("subscription_url") or ""),
            used_bytes=int(body.get("usedTrafficBytes") or
                           body.get("used_traffic_bytes") or 0),
            limit_bytes=int(body.get("trafficLimitBytes") or
                            body.get("traffic_limit_bytes") or 0),
            expire_ts=parse_expire(body.get("expireAt") or body.get("expire_at")),
            status=_status(body.get("status")), raw=body)

    def _squads(self):
        squads = self.cfg.options.get("squad_uuids") or \
            self.cfg.options.get("active_internal_squads") or []
        if isinstance(squads, str):
            squads = [s.strip() for s in squads.split(",") if s.strip()]
        return list(squads)

    def create_service(self, username, gb, days, note=""):
        payload = {"username": username, "status": "ACTIVE",
                   "trafficLimitBytes": int(gb * GB),
                   "trafficLimitStrategy": "NO_RESET",
                   "expireAt": iso(now_ts() + int(days) * DAY),
                   "activeInternalSquads": self._squads()}
        if note:
            payload["description"] = note
        status, body = self._call("POST", "/api/users", payload)
        if status not in (200, 201) or not isinstance(body, dict):
            raise PanelError(f"remnawave create failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def get_service(self, username, external_id=""):
        if external_id:
            path = f"/api/users/{external_id}"
        else:
            path = "/api/users/by-username/" + urllib.parse.quote(username, safe="")
        status, body = self._call("GET", path)
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"remnawave get failed (HTTP {status})")
        return self._info(body, username)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        if not external_id:
            found = self.get_service(username)
            if not found:
                raise PanelError("remnawave user not found")
            external_id = found.external_id
        payload = {"uuid": external_id,
                   "status": "ACTIVE" if enable else "DISABLED"}
        if data_limit_bytes is not None:
            payload["trafficLimitBytes"] = int(data_limit_bytes)
        if expire_ts is not None:
            payload["expireAt"] = iso(expire_ts)
        status, body = self._call("PATCH", "/api/users", payload)
        if status != 200 or not isinstance(body, dict):
            raise PanelError(f"remnawave modify failed (HTTP {status}): {str(body)[:200]}")
        return self._info(body, username)

    def delete_service(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            if not found:
                return True
            external_id = found.external_id
        status, _ = self._call("DELETE", f"/api/users/{external_id}")
        if status not in (200, 204, 404):
            raise PanelError(f"remnawave delete failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            external_id = found.external_id if found else ""
        status, _ = self._call(
            "POST", f"/api/users/{external_id}/actions/reset-traffic")
        if status not in (200, 201):
            raise PanelError(f"remnawave reset failed (HTTP {status})")
        return self.get_service(username, external_id)


    def revoke_sub_url(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            external_id = found.external_id if found else ""
        status, _ = self._call(
            "POST", f"/api/users/{external_id}/actions/revoke-subscription")
        if status not in (200, 201):
            raise PanelError(f"remnawave revoke failed (HTTP {status})")
        return self.get_service(username, external_id)

    def modify_devices(self, username, external_id="", devices=1):
        if not external_id:
            found = self.get_service(username)
            external_id = found.external_id if found else ""
        status, body = self._call(
            "PATCH", "/api/users",
            {"uuid": external_id, "hwidDeviceLimit": int(devices)})
        if status != 200:
            raise PanelError(
                f"remnawave device limit failed (HTTP {status})")
        return self._info(body, username) if isinstance(body, dict) else None


# ---------------------------------------------------------------------------
# Redox (reseller Seller API, https://su.randomatic.ir/api/v1)
# ---------------------------------------------------------------------------

class RedoxDriver(BaseDriver):
    """Redox reseller panel (Seller API v1, Bearer sk_live_... key).

    Semantics differ from the generic recipe driver, hence a dedicated
    driver:
      * a config is identified by its server ``id`` (external_id); the
        bot's panel_username becomes the config ``label``, which must
        be UNIQUE across the seller's whole customer history (max 40
        chars) — on 409 label_duplicate we retry deterministically
        with _2, _3, ... suffixes;
      * usage/limit are reported in GB floats (usedGb/limitGb), though
        create/extend responses may carry trafficLimitBytes;
      * modify is INCREMENTAL: POST /configs/:id/extend {gb, days}
        only ever adds volume (charged to seller credit) and days
        (free, counted from max(expiry, now)). Shrinking volume or
        expiry is not supported by the API and raises PanelError
        instead of silently pretending success;
      * enable/disable map to POST /configs/:id/resume|pause;
      * delete refunds unused credit server-side.
    Docs: https://su.randomatic.ir/api/documention (87 endpoints).
    Implemented from those docs with mock tests; needs one live
    end-to-end check with a real API key before selling.
    """
    type = "redox"
    DEFAULT_BASE = "https://su.randomatic.ir/api/v1"
    LABEL_MAX = 40

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        self.base = self._normalize_base(self.base)

    @classmethod
    def _normalize_base(cls, base):
        """Anything an admin plausibly pastes -> the real API base.

        Empty, the shop/login domain (redox.covsl.shop, with or
        without scheme/www), the API host alone, /api, /v1, a full
        /api/v1/... endpoint or even a subscription link all mean
        the default Seller API. A genuinely different host is kept
        (scheme added when missing; /api gains its /v1)."""
        base = normalize_panel_base_url(base or "")
        if not base:
            return cls.DEFAULT_BASE
        parsed = urllib.parse.urlparse(base)
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        path = parsed.path.rstrip("/")
        if host == "redox.covsl.shop" or host.endswith(".redox.covsl.shop"):
            # The shop/login domain is not the API host.
            return cls.DEFAULT_BASE
        if host == "su.randomatic.ir":
            # Host-only, /api, /v1, /api/v1, /api/v1/me, /api/sub/<id>
            # pastes all denote this same Seller API.
            return cls.DEFAULT_BASE
        if path == "/api":
            return base + "/v1"
        if path in ("", "/"):
            return base
        return base

    # -- plumbing ------------------------------------------------------
    def _api_key(self):
        # DB-entered credential (bot admin panel) wins, like every
        # other driver. Env fallback is PANEL_<REF>_TOKEN/API_KEY —
        # but never the legacy PasarGuard token: cred_ref MAIN would
        # otherwise resolve to PASARGUARD_API_TOKEN and leak it to
        # the Redox API host. For MAIN, only PANEL_REDOX_* is read.
        creds = self.cfg.credentials or {}
        token = creds.get("TOKEN") or creds.get("API_KEY") or ""
        if not token:
            ref = re.sub(r"[^A-Z0-9]", "_",
                         (self.cfg.cred_ref or "MAIN").upper())
            if ref == "MAIN":
                token = (os.environ.get("PANEL_REDOX_TOKEN", "") or
                         os.environ.get("PANEL_REDOX_API_KEY", ""))
            else:
                token = self.cfg.secret("TOKEN") or \
                    self.cfg.secret("API_KEY")
        # A key stored before input-cleaning existed may still carry
        # "Bearer ", newlines or zero-width marks; extract the real
        # sk_live_... token instead of sending the paste verbatim.
        cleaned, _err = clean_redox_api_key(token)
        return cleaned or clean_secret_input(token, strip_internal=True)

    def _call(self, method, path, json_body=None):
        token = self._api_key()
        if not token:
            ref = re.sub(r"[^A-Z0-9]", "_", (self.cfg.cred_ref or "MAIN").upper())
            env_name = "PANEL_REDOX_TOKEN" if ref == "MAIN" \
                else f"PANEL_{ref}_TOKEN"
            raise PanelError(
                "کلید API ردوکس برای این پنل تنظیم نشده است؛ از "
                "مدیریت ← پنل‌ها ← ویرایش مشخصات ← «توکن API» کلید "
                f"sk_live_... را وارد کنید (یا {env_name} در .env). "
                "(redox API key not configured)")
        return self.http(method, path,
                         headers={"Authorization": f"Bearer {token}"},
                         json_body=json_body)[:2]

    # Documented error codes (docs error table). Every one surfaces
    # distinctly in the PanelError text; 429/500 carry retry guidance
    # so the admin/customer message is actionable, not a dead end.
    ERROR_CODES = (
        "bad_request", "label_required", "label_duplicate",
        "unauthorized", "invalid_key", "not_a_seller",
        "proto_unavailable", "dns_unavailable", "no_channels",
        "dns_off_for_seller", "conversion_unavailable",
        "conversion_failed", "pause_failed", "resume_failed",
        "rotate_failed", "delete_failed", "not_found", "not_pending",
        "rate_limited", "server_error")

    # Persian explanation per documented error code; the raw code +
    # server message stay in the text for support/debugging.
    ERROR_FA = {
        "invalid_key": "کلید API ردوکس اشتباه یا باطل است؛ کلید درست "
                       "(sk_live_...) را از بخش «توسعه» پنل ردوکس "
                       "بردارید و در مدیریت ← پنل‌ها اصلاح کنید.",
        "unauthorized": "احراز هویت ردوکس رد شد؛ کلید API این پنل را "
                        "بررسی کنید.",
        "not_a_seller": "این حساب ردوکس فروشنده نیست؛ با حساب "
                        "فروشندگی وارد شوید یا از پشتیبانی ردوکس "
                        "فروشندگی بگیرید.",
        "rate_limited": "سقف درخواست ردوکس (۱۲۰ در دقیقه) پر شده؛ "
                        "یک دقیقه صبر کنید (wait a minute and retry).",
        "server_error": "خطای داخلی سرور ردوکس؛ کمی بعد دوباره تلاش "
                        "کنید (retry later).",
        "proto_unavailable": "این پروتکل روی حساب/سرورهای ردوکس شما "
                             "فعال نیست؛ پروتکل دیگری برای پلن "
                             "انتخاب کنید.",
        "dns_unavailable": "سرویس DNS ردوکس در دسترس نیست؛ کمی بعد "
                           "دوباره تلاش کنید.",
        "dns_off_for_seller": "DNS برای حساب فروشندگی شما خاموش است؛ "
                              "از پشتیبانی ردوکس فعال‌سازی بخواهید.",
        "no_channels": "هیچ کانال/پروتکلی برای این کانفیگ انتخاب نشده "
                       "است.",
        "label_duplicate": "نام داخلی این سرویس قبلاً در ردوکس ثبت "
                           "شده است.",
        "label_required": "نام داخلی سرویس برای ردوکس ارسال نشد.",
        "not_found": "این سرویس در ردوکس پیدا نشد (شاید حذف شده).",
        "bad_request": "ردوکس درخواست را رد کرد؛ مشخصات پلن/سرویس را "
                       "بررسی کنید.",
    }

    @classmethod
    def _error(cls, action, status, body):
        code = message = ""
        if isinstance(body, dict):
            code = str(body.get("error") or "")
            message = str(body.get("message") or body.get("detail") or "")
        text = f"redox {action} failed (HTTP {status}"
        if code:
            text += f" {code}"
        text += ")"
        fa = cls.ERROR_FA.get(code)
        if not fa and isinstance(body, str) and body.strip():
            # HTML/text instead of JSON: wrong base or a proxy error
            # page — say so even on 5xx.
            fa = ("پاسخ ردوکس JSON نبود؛ احتمالاً آدرس پایه پنل "
                  "اشتباه است (باید https://su.randomatic.ir/api/v1 "
                  "باشد) یا سرور واسط خطا داده است.")
        if not fa:
            if status == 401:
                fa = cls.ERROR_FA["unauthorized"]
            elif status == 403:
                fa = cls.ERROR_FA["not_a_seller"]
            elif status == 429:
                fa = cls.ERROR_FA["rate_limited"]
            elif status >= 500:
                fa = cls.ERROR_FA["server_error"]
        if fa:
            text += f" — {fa}"
        if message:
            text += f" [{message}]"
        elif body and not isinstance(body, str):
            text += f": {str(body)[:200]}"
        return PanelError(text)

    @staticmethod
    def _num(value, field):
        """Coerce an API numeric field; malformed payloads raise
        PanelError instead of crashing with ValueError/TypeError."""
        if value is None:
            return None
        if isinstance(value, bool):
            raise PanelError(f"redox malformed response: {field}={value!r}")
        try:
            out = float(value)
        except (TypeError, ValueError):
            raise PanelError(
                f"redox malformed response: {field}={value!r}") from None
        if not math.isfinite(out):
            raise PanelError(f"redox malformed response: {field}={value!r}")
        return out

    def _call_ok(self, method, path, action, json_body=None,
                 ok_statuses=(200, 201)):
        """Call and require a success status + JSON object body."""
        status, body = self._call(method, path, json_body)
        if status not in ok_statuses or not isinstance(body, dict):
            raise self._error(action, status, body)
        return body

    @staticmethod
    def _items(body):
        """List payloads may be a bare list or wrapped under
        configs/items/data/results (wrapper shape is a live-check
        item; exact-label filtering guards false positives)."""
        if isinstance(body, list):
            return body, {}
        if isinstance(body, dict):
            for key in ("configs", "items", "data", "results", "topups",
                        "proxies"):
                if isinstance(body.get(key), list):
                    meta = {k: body.get(k) for k in
                            ("page", "limit", "total", "hasMore")
                            if k in body}
                    return body[key], meta
            return [], {}
        return [], {}

    @staticmethod
    def _unwrap(body):
        if isinstance(body, dict) and "id" not in body:
            for key in ("config", "data"):
                if isinstance(body.get(key), dict):
                    return body[key]
        return body if isinstance(body, dict) else {}

    def _info(self, body, username=""):
        body = self._unwrap(body)
        used_gb = self._num(body.get("usedGb"), "usedGb")
        if used_gb is not None:
            used = round(used_gb * GB)
        else:
            used_bytes = self._num(
                body.get("usedBytes") if body.get("usedBytes") is not None
                else body.get("trafficUsedBytes"), "usedBytes")
            used = int(used_bytes or 0)
        limit_bytes = self._num(body.get("trafficLimitBytes"),
                                "trafficLimitBytes")
        limit_gb = self._num(body.get("limitGb"), "limitGb")
        remaining_gb = self._num(body.get("remainingGb"), "remainingGb")
        if limit_bytes is not None:
            limit = int(limit_bytes)
        elif limit_gb is not None:
            limit = round(limit_gb * GB)
        elif remaining_gb is not None:
            # Derive the cap from used+remaining when only those ship.
            limit = used + round(remaining_gb * GB)
        else:
            limit = 0
        raw_status = str(body.get("status") or "").lower()
        if raw_status == "paused":
            status = "disabled"
        elif raw_status in ("finished", "traffic_limit", "deleted"):
            status = "expired"
        else:
            status = _status(raw_status)
        expire = None
        for key in ("expiresAt", "expiry", "expireAt", "expires_at",
                    "expiryDate", "expire"):
            if body.get(key) not in (None, ""):
                expire = parse_expire(body.get(key))
                break
        return ServiceInfo(
            username=str(body.get("label") or username),
            external_id=str(body.get("id") or ""),
            sub_url=self.abs_url(str(
                body.get("subUrl") or body.get("sub_url") or
                body.get("subscriptionUrl") or
                body.get("subscription_url") or "")),
            used_bytes=used, limit_bytes=limit,
            expire_ts=expire, status=status, raw=body)

    @classmethod
    def make_label(cls, username, attempt=1):
        """Deterministic unique label from the bot panel_username.

        attempt 1 is the username itself (sanitized, <=40 chars);
        later attempts append _2, _3, ... truncating the base so the
        whole label still fits the 40-char limit."""
        base = re.sub(r"[^A-Za-z0-9_.\-]", "_", str(username or "").strip())
        base = base.strip("._-") or "mb_service"
        if attempt <= 1:
            return base[:cls.LABEL_MAX]
        suffix = f"_{attempt}"
        return base[:cls.LABEL_MAX - len(suffix)] + suffix

    # -- account -------------------------------------------------------
    def ping(self):
        return self._call_ok("GET", "/ping", "ping", ok_statuses=(200,))

    def me(self):
        return self._call_ok("GET", "/me", "me", ok_statuses=(200,))

    def wallet(self):
        return self._call_ok("GET", "/wallet", "wallet",
                             ok_statuses=(200,))

    def account_summary(self):
        """Admin wallet view: shop, credit, billing mode, price/GB,
        active configs and server locations. Servers are best-effort
        (a /servers hiccup must not hide the wallet)."""
        me = self.me()
        if me.get("isSeller") is False:
            raise self._error("me", 403, {"error": "not_a_seller"})
        wallet = self.wallet()
        credit = self._num(wallet.get("creditGb"), "creditGb")
        if credit is None:
            credit = self._num(me.get("creditGb"), "creditGb")
        try:
            servers = self.servers()
        except PanelError:
            servers = []
        return {
            "shop_name": me.get("shopName") or me.get("displayName") or "",
            "seller_id": me.get("sellerId"),
            "credit_gb": credit,
            "billing_mode": self.billing_mode(wallet),
            "toman_per_gb": self.effective_toman_per_gb(wallet),
            "active_configs": me.get("activeConfigs"),
            "servers": servers,
            "wallet": wallet,
        }

    def servers(self):
        """Online locations available to this seller (GET /servers)."""
        status, body = self._call("GET", "/servers")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("servers", status, body)
        if isinstance(body, list):
            return [s for s in body if isinstance(s, dict)]
        for key in ("servers", "data", "items", "results", "locations"):
            servers = body.get(key)
            if isinstance(servers, list):
                return [s for s in servers if isinstance(s, dict)]
        return []

    def stats(self):
        return self._call_ok("GET", "/stats", "stats", ok_statuses=(200,))

    def billing_mode(self, wallet=None):
        """'live' (pay-as-used) or 'prepaid'; None when not reported."""
        wallet = wallet if wallet is not None else self.wallet()
        billing = wallet.get("billing") if isinstance(wallet, dict) else None
        if isinstance(billing, dict) and billing.get("mode"):
            return str(billing["mode"]).lower()
        return None

    def effective_toman_per_gb(self, wallet=None):
        wallet = wallet if wallet is not None else self.wallet()
        tier = wallet.get("tier") if isinstance(wallet, dict) else None
        if isinstance(tier, dict) and \
                tier.get("effectiveTomanPerGb") is not None:
            return self._num(tier["effectiveTomanPerGb"],
                             "effectiveTomanPerGb")
        return self._num(wallet.get("tomanPerGb"), "tomanPerGb")

    def check_credit(self, gb, wallet=None):
        """Low-credit guard helper -> (ok, Persian message).

        No other driver has a pre-create credit hook in the bot, so
        this is driver-level (admin/test surfaces use it); create
        itself still relies on the server refusing when out of
        credit, which surfaces as a PanelError. Live billing needs
        only billing.minCreateBytes headroom; prepaid needs the full
        volume. Unknown billing mode is treated as prepaid (safer).
        """
        wallet = wallet if wallet is not None else self.wallet()
        credit_gb = self._num(wallet.get("creditGb"), "creditGb")
        if credit_gb is None:
            balances = wallet.get("balances") or {}
            credit_gb = self._num(balances.get("sellerCreditGb"),
                                  "sellerCreditGb")
        if credit_gb is not None:
            self.last_credit_gb = credit_gb
        mode = self.billing_mode(wallet)
        if mode == "live":
            billing = wallet.get("billing") or {}
            min_bytes = self._num(billing.get("minCreateBytes"),
                                  "minCreateBytes")
            credit_bytes = self._num(wallet.get("creditBytes"),
                                     "creditBytes")
            if min_bytes is not None and credit_bytes is not None:
                if credit_bytes >= min_bytes:
                    return True, "اعتبار ردوکس کافی است (پرداخت به‌ازای مصرف)."
                return False, ("اعتبار ردوکس برای ساخت کانفیگ جدید کافی "
                               "نیست؛ اعتبار را شارژ کنید.")
            return True, "حالت پرداخت به‌ازای مصرف ردوکس فعال است."
        if credit_gb is None:
            return True, "اعتبار ردوکس خوانده نشد؛ سرور هنگام ساخت بررسی می‌کند."
        if credit_gb >= float(gb):
            return True, f"اعتبار ردوکس کافی است ({credit_gb:g} گیگ)."
        return False, (f"اعتبار ردوکس کافی نیست: {credit_gb:g} گیگ مانده "
                       f"و {float(gb):g} گیگ لازم است؛ اعتبار را شارژ کنید.")

    def wallet_convert_quote(self, direction, amount):
        query = urllib.parse.urlencode(
            {"direction": direction, "amount": amount})
        return self._call_ok("GET", f"/wallet/convert/quote?{query}",
                             "wallet-convert-quote", ok_statuses=(200,))

    def test_connection(self):
        try:
            body = self.me()
        except PanelError as e:
            return False, str(e)
        if not any(body.get(k) is not None for k in
                   ("sellerId", "shopName", "displayName", "isSeller",
                    "creditGb")):
            # 200 + unrelated JSON: some other service answered.
            return False, ("پاسخ این آدرس شبیه API ردوکس نیست؛ آدرس "
                           "پایه باید https://su.randomatic.ir/api/v1 "
                           "باشد (یا خالی بماند تا خودکار تنظیم شود).")
        if body.get("isSeller") is False:
            return False, ("redox me failed (HTTP 403 not_a_seller) — "
                           + self.ERROR_FA["not_a_seller"])
        parts = []
        if body.get("creditGb") is not None:
            try:
                self.last_credit_gb = float(body["creditGb"])
            except (TypeError, ValueError):
                pass
        name = body.get("shopName") or body.get("displayName") or ""
        if name:
            parts.append(f"فروشگاه {name}")
        credit = body.get("creditGb")
        if credit is not None:
            try:
                parts.append(f"اعتبار {float(credit):g} گیگ")
            except (TypeError, ValueError):
                parts.append(f"اعتبار {credit} گیگ")
        if body.get("activeConfigs") is not None:
            parts.append(f"{body['activeConfigs']} کانفیگ فعال")
        # Best-effort wallet detail for the admin test message; a
        # wallet hiccup must not mark a working key as broken.
        try:
            wallet = self.wallet()
            mode = self.billing_mode(wallet)
            if mode:
                parts.append("صورتحساب " + (
                    "به‌ازای مصرف" if mode == "live" else "پیش‌پرداخت"))
            price = self.effective_toman_per_gb(wallet)
            if price is not None:
                parts.append(f"خرید هر گیگ {price:g} تومان")
            if credit is None and wallet.get("creditGb") is not None:
                parts.append(f"اعتبار {wallet['creditGb']} گیگ")
        except PanelError:
            pass
        return True, "ok" + (f" ({'، '.join(parts)})" if parts else "")

    # -- services ------------------------------------------------------
    PROTOS = ("both", "xray", "wireguard", "openvpn", "dns")
    CHANNELS = ("xray", "wireguard", "openvpn", "dns")

    def create_service(self, username, gb, days, note="", proto=None,
                       channels=None):
        gb_value = self._num(gb, "gb")
        if gb_value is None or gb_value <= 0:
            raise PanelError("redox create needs gb > 0 "
                             "(unlimited-volume plans are not supported)")
        opts = self.cfg.options or {}
        proto = str(proto or opts.get("proto") or "both").lower()
        if proto not in self.PROTOS:
            raise PanelError(
                f"redox proto must be one of {', '.join(self.PROTOS)}; "
                f"got {proto!r}")
        payload = {"gb": gb_value, "proto": proto}
        try:
            days_value = int(days) if days is not None else 0
        except (TypeError, ValueError):
            raise PanelError(f"redox days must be an integer; got {days!r}") \
                from None
        if days_value > 0:
            payload["expiryDays"] = days_value
        else:
            payload["noExpiry"] = True
        expiry_hours = opts.get("expiry_hours", opts.get("expiryHours"))
        if expiry_hours:
            payload["expiryHours"] = int(expiry_hours)
        if channels is None:
            channels = opts.get("channels")
        if channels is not None:
            if not isinstance(channels, (list, tuple)) or not channels:
                raise PanelError("redox channels must be a non-empty list "
                                 "(empty array -> no_channels)")
            channels = [str(c).lower() for c in channels]
            bad = [c for c in channels if c not in self.CHANNELS]
            if bad:
                raise PanelError(
                    f"redox channels must be from "
                    f"{', '.join(self.CHANNELS)}; got {bad}")
            payload["channels"] = channels
        if opts.get("dns") is not None:
            payload["dns"] = bool(opts["dns"])
        if opts.get("tg_proxy_visible") is not None:
            payload["tgProxyVisible"] = bool(opts["tg_proxy_visible"])
        elif opts.get("tgProxyVisible") is not None:
            payload["tgProxyVisible"] = bool(opts["tgProxyVisible"])
        device_limit = opts.get("device_limit") or opts.get("deviceLimit")
        if device_limit:
            payload["deviceLimit"] = max(1, min(5, int(device_limit)))
        if note:
            payload["note"] = str(note)[:500]
        last_error = None
        for attempt in range(1, 6):
            label = self.make_label(username, attempt)
            body_payload = dict(payload, label=label)
            status, body = self._call("POST", "/configs", body_payload)
            if status in (200, 201):
                if not isinstance(body, dict):
                    raise PanelError(
                        "redox create returned a non-JSON success "
                        f"response (HTTP {status}): {str(body)[:200]}")
                info = self._info(body, username)
                if info.external_id and info.sub_url:
                    return info
                # Malformed success: the config may exist server-side
                # (and credit may be spent). Recover by id/label
                # instead of reporting failure and double-buying on
                # retry; only raise if recovery finds nothing.
                recovered = None
                try:
                    recovered = self.get_service(
                        username, info.external_id) if info.external_id \
                        else self.get_service(label)
                except PanelError:
                    recovered = None
                if recovered is not None and recovered.sub_url:
                    return recovered
                raise PanelError(
                    "redox create succeeded but the response had no "
                    f"id/subUrl (HTTP {status}): {str(body)[:200]}")
            last_error = self._error("create", status, body)
            code = str(body.get("error") or "") if isinstance(body, dict) else ""
            if status == 409 and code == "label_duplicate":
                continue  # label exists in history; try next suffix
            raise last_error
        raise last_error

    def get_service(self, username, external_id=""):
        if external_id:
            status, body = self._call(
                "GET", "/configs/" + urllib.parse.quote(str(external_id), safe=""))
            if status == 404:
                return None
            if status != 200 or not isinstance(body, dict):
                raise self._error("get", status, body)
            return self._info(body, username)
        # No id yet (provisioning checks before create; admin attach):
        # search by label and require an exact match, so a retry after
        # a crash finds the already-created config instead of buying
        # a second one. Auth/other errors raise — never silently
        # fall through to create.
        label = self.make_label(username)
        query = urllib.parse.urlencode({"q": label, "limit": 50})
        status, body = self._call("GET", f"/configs?{query}")
        if status != 200:
            raise self._error("list", status, body)
        items, _meta = self._items(body)
        for item in items:
            if isinstance(item, dict) and item.get("label") in (label, username):
                if item.get("id"):
                    found = self.get_service(username, str(item["id"]))
                    if found is not None:
                        return found
                return self._info(item, username)
        return None

    def list_configs(self, status_filter="active", limit=100, page=1,
                     q=""):
        """Paginated config list -> (list[ServiceInfo], meta dict)."""
        params = {"status": status_filter,
                  "limit": max(1, min(500, int(limit))),
                  "page": max(1, int(page))}
        if q:
            params["q"] = q
        query = urllib.parse.urlencode(params)
        status, body = self._call("GET", f"/configs?{query}")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("list", status, body)
        items, meta = self._items(body)
        return [self._info(item) for item in items
                if isinstance(item, dict)], meta

    def list_finished(self, limit=60, skip=0):
        """Expired/deleted configs (GET /configs/finished)."""
        query = urllib.parse.urlencode(
            {"limit": max(1, min(200, int(limit))),
             "skip": max(0, int(skip))})
        status, body = self._call("GET", f"/configs/finished?{query}")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("finished", status, body)
        items, meta = self._items(body)
        return [self._info(item) for item in items
                if isinstance(item, dict)], meta

    def config_links(self, external_id):
        """Raw links payload (GET /configs/:id/links)."""
        return self._call_ok(
            "GET",
            f"/configs/{urllib.parse.quote(str(external_id), safe='')}/links",
            "links", ok_statuses=(200,))

    def _resolve(self, username, external_id=""):
        """Return (external_id, current ServiceInfo)."""
        current = self.get_service(username, external_id)
        if current is None:
            raise PanelError("redox config not found for this service")
        return current.external_id or str(external_id), current

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        external_id, current = self._resolve(username, external_id)
        # --- translate absolute targets into incremental deltas ---
        delta_gb = 0.0
        if data_limit_bytes is not None:
            diff = int(data_limit_bytes) - int(current.limit_bytes or 0)
            if diff < -1024 * 1024:
                raise PanelError(
                    "redox cannot shrink volume (extend only adds GB); "
                    f"current {current.limit_bytes / GB:.2f} GB, "
                    f"target {int(data_limit_bytes) / GB:.2f} GB")
            if diff > 0:
                # Ceil to 0.01 GB so the target is always reached.
                delta_gb = math.ceil(diff / GB * 100 - 1e-9) / 100
        delta_days = 0
        set_expiry_days = 0
        if expire_ts is not None:
            if current.expire_ts is None:
                # No-expiry config: PUT /expiry can set a finite term
                # (days counted from now by the server).
                remaining = int(expire_ts) - now_ts()
                if remaining <= 0:
                    raise PanelError(
                        "redox cannot set an expiry in the past")
                set_expiry_days = math.ceil(remaining / DAY - 1e-9)
            else:
                base = max(current.expire_ts, now_ts())
                if int(expire_ts) < current.expire_ts - 3600:
                    raise PanelError(
                        "redox cannot shorten expiry "
                        "(extend only adds days)")
                if int(expire_ts) > base:
                    delta_days = math.ceil(
                        (int(expire_ts) - base) / DAY - 1e-9)
        # --- apply ---
        extend_body = {}
        mutated = False
        if delta_gb > 0 or delta_days > 0:
            payload = {}
            if delta_gb > 0:
                payload["gb"] = delta_gb
            if delta_days > 0:
                payload["days"] = int(delta_days)
            status, body = self._call(
                "POST", f"/configs/{urllib.parse.quote(external_id, safe='')}/extend",
                payload)
            if status not in (200, 201) or not isinstance(body, dict):
                raise self._error("extend", status, body)
            extend_body = self._unwrap(body)
            mutated = True
        if set_expiry_days:
            self.set_expiry(external_id, days=set_expiry_days)
            mutated = True
        want_active = bool(enable)
        if want_active and current.status == "disabled":
            action = "resume"
        elif not want_active and current.status != "disabled":
            action = "pause"
        else:
            action = ""
        if action:
            status, body = self._call(
                "POST",
                f"/configs/{urllib.parse.quote(external_id, safe='')}/{action}")
            if status not in (200, 201) or not isinstance(body, dict):
                raise self._error(action, status, body)
            mutated = True
        if not mutated:
            return current
        # Fresh state (extend/pause responses may lack subUrl/usage).
        try:
            fresh = self.get_service(username, external_id)
        except PanelError:
            fresh = None
        if fresh is not None:
            if not fresh.sub_url:
                fresh.sub_url = current.sub_url
            return fresh
        merged = ServiceInfo(
            username=current.username, external_id=external_id,
            sub_url=self.abs_url(extend_body.get("subUrl") or "") or current.sub_url,
            used_bytes=current.used_bytes,
            limit_bytes=(int(self._num(extend_body["trafficLimitBytes"],
                                       "trafficLimitBytes"))
                         if extend_body.get("trafficLimitBytes") is not None
                         else round((current.limit_bytes or 0) + delta_gb * GB)),
            expire_ts=(parse_expire(extend_body.get("expiresAt") or
                                    extend_body.get("expiry"))
                       or (max(current.expire_ts or now_ts(), now_ts())
                           + delta_days * DAY if delta_days else current.expire_ts)),
            status="active" if want_active else "disabled",
            raw=extend_body or current.raw)
        return merged

    def extend_config(self, external_id, gb=0, days=0):
        """Direct incremental extend (POST /configs/:id/extend)."""
        payload = {}
        if gb and float(gb) > 0:
            payload["gb"] = float(gb)
        if days and int(days) > 0:
            payload["days"] = int(days)
        if not payload:
            raise PanelError("redox extend needs gb and/or days > 0")
        return self._call_ok(
            "POST",
            f"/configs/{urllib.parse.quote(str(external_id), safe='')}/extend",
            "extend", payload)

    def delete_service(self, username, external_id=""):
        if not external_id:
            found = self.get_service(username)
            if found is None:
                return True
            external_id = found.external_id
        status, body = self._call(
            "DELETE", "/configs/" + urllib.parse.quote(str(external_id), safe=""))
        if status not in (200, 204, 404):
            raise self._error("delete", status, body)
        # Refund fields (refundedGb/creditGb) stay available to
        # callers that want them via delete_config(); the bot's
        # delete flow only needs success.
        self.last_delete_result = body if isinstance(body, dict) else {}
        return True

    def delete_config(self, external_id):
        """Delete and return the raw result incl. refund fields."""
        status, body = self._call(
            "DELETE",
            "/configs/" + urllib.parse.quote(str(external_id), safe=""))
        if status == 404:
            return {"ok": True, "already_gone": True}
        if status not in (200, 204) or not isinstance(body, dict):
            raise self._error("delete", status, body)
        return body

    def reset_quote(self, external_id):
        return self._call_ok(
            "GET",
            f"/configs/{urllib.parse.quote(str(external_id), safe='')}"
            "/reset-traffic/quote",
            "reset-traffic-quote", ok_statuses=(200,))

    def pause_service(self, username, external_id=""):
        external_id, _ = self._resolve(username, external_id)
        status, body = self._call(
            "POST",
            f"/configs/{urllib.parse.quote(external_id, safe='')}/pause")
        if status not in (200, 201) or not isinstance(body, dict):
            raise self._error("pause", status, body)
        return self.get_service(username, external_id)

    def resume_service(self, username, external_id=""):
        external_id, _ = self._resolve(username, external_id)
        status, body = self._call(
            "POST",
            f"/configs/{urllib.parse.quote(external_id, safe='')}/resume")
        if status not in (200, 201) or not isinstance(body, dict):
            raise self._error("resume", status, body)
        return self.get_service(username, external_id)

    def reset_usage(self, username, external_id=""):
        external_id, _ = self._resolve(username, external_id)
        # Quote first (docs: financial ops quote-then-execute). In
        # prepaid mode reset costs the used volume; live mode charges
        # as used. Refuse clearly when the server says not allowed —
        # never POST blind and surprise-charge the seller.
        quote = self.reset_quote(external_id)
        if quote.get("allowed") is False:
            reason = quote.get("reason") or quote.get("message") or ""
            raise PanelError(
                "redox reset-traffic not allowed"
                + (f": {reason}" if reason else ""))
        self.last_reset_quote = quote
        status, body = self._call(
            "POST",
            f"/configs/{urllib.parse.quote(external_id, safe='')}/reset-traffic")
        if status not in (200, 201):
            raise self._error("reset-traffic", status, body)
        return self.get_service(username, external_id)

    def revive_config(self, external_id, gb_total, days=None):
        """Reactivate a finished/deleted config on the same link.
        gb_total is the NEW TOTAL balance, not an increment."""
        gb_value = self._num(gb_total, "gb")
        if gb_value is None or gb_value <= 0:
            raise PanelError("redox revive needs gb (new total) > 0")
        payload = {"gb": gb_value}
        if days:
            payload["days"] = int(days)
        body = self._call_ok(
            "POST",
            f"/configs/{urllib.parse.quote(str(external_id), safe='')}/revive",
            "revive", payload)
        return self._info(body)

    # -- per-config setters (PUT) --------------------------------------
    def _put_config(self, external_id, suffix, payload, action):
        return self._call_ok(
            "PUT",
            f"/configs/{urllib.parse.quote(str(external_id), safe='')}"
            f"/{suffix}",
            action, payload)

    def set_expiry(self, external_id, days=None, no_expiry=False,
                   hour=None):
        if no_expiry:
            payload = {"noExpiry": True}
        elif days and 1 <= int(days) <= 3650:
            payload = {"days": int(days)}
        else:
            raise PanelError("redox set_expiry needs days 1..3650 "
                             "or no_expiry=True")
        if hour is not None:
            if not 0 <= int(hour) <= 23:
                raise PanelError("redox expiry hour must be 0..23")
            payload["hour"] = int(hour)
        return self._put_config(external_id, "expiry", payload, "expiry")

    def set_label(self, external_id, label):
        label = self.make_label(label)
        return self._put_config(external_id, "label",
                                {"label": label}, "label")

    def set_note(self, external_id, note):
        return self._put_config(external_id, "note",
                                {"note": str(note)[:500]}, "note")

    def set_device_limit(self, external_id, limit):
        limit = max(0, min(5, int(limit)))
        return self._put_config(external_id, "device-limit",
                                {"limit": limit}, "device-limit")

    def modify_devices(self, username, external_id="", devices=1):
        """Bot extra-device orders land here (PUT device-limit)."""
        external_id, _ = self._resolve(username, external_id)
        self.set_device_limit(external_id, devices)
        return self.get_service(username, external_id)

    def set_tg_proxy_visible(self, external_id, visible):
        return self._put_config(
            external_id, "tg-proxy",
            {"visible": None if visible is None else bool(visible)},
            "tg-proxy")

    def revoke_sub_url(self, username, external_id=""):
        external_id, current = self._resolve(username, external_id)
        status, body = self._call(
            "POST",
            f"/configs/{urllib.parse.quote(external_id, safe='')}/rotate-link")
        if status not in (200, 201) or not isinstance(body, dict):
            raise self._error("rotate-link", status, body)
        rotated = self._unwrap(body)
        info = self._info(rotated, username)
        # rotate-link changes the config id; keep whatever the response
        # omitted from the pre-rotation state. Callers must persist the
        # new external_id (bot.revoke_service_link does).
        info.external_id = info.external_id or external_id
        info.sub_url = info.sub_url or current.sub_url
        info.used_bytes = info.used_bytes or current.used_bytes
        info.limit_bytes = info.limit_bytes or current.limit_bytes
        info.expire_ts = info.expire_ts or current.expire_ts
        if info.status == "unknown":
            info.status = current.status
        return info

    # -- unlimited plans (sold by the bot as kind='unlimited') ------
    def unlimited_status(self):
        return self._call_ok("GET", "/unlimited/status",
                             "unlimited-status", ok_statuses=(200,))

    def unlimited_units_quote(self, units):
        query = urllib.parse.urlencode({"units": int(units)})
        return self._call_ok("GET", f"/unlimited/units/quote?{query}",
                             "unlimited-units-quote", ok_statuses=(200,))

    def create_unlimited(self, username, devices=None, days=None,
                         note=""):
        payload = {}
        if devices:
            payload["devices"] = int(devices)
        if days:
            payload["days"] = int(days)
        if note:
            payload["note"] = str(note)[:500]
        last_error = None
        for attempt in range(1, 6):
            label = self.make_label(username, attempt)
            status, body = self._call(
                "POST", "/unlimited", dict(payload, label=label))
            if status in (200, 201) and isinstance(body, dict):
                info = self._info(body, username)
                if info.external_id and info.sub_url:
                    info.limit_bytes = 0  # unlimited volume
                    return info
                # Malformed success may still have spent stock:
                # recover by label instead of double-buying on retry.
                for found in self.list_unlimited():
                    if found.username in (label, username) and \
                            found.sub_url:
                        return found
                raise PanelError(
                    "redox unlimited create succeeded but the response "
                    f"had no id/subUrl: {str(body)[:200]}")
            last_error = self._error("unlimited-create", status, body)
            code = str(body.get("error") or "") \
                if isinstance(body, dict) else ""
            if status == 409 and code == "label_duplicate":
                continue
            raise last_error
        raise last_error

    def find_unlimited_by_label(self, username):
        """Existing unlimited plan for this bot username (any label
        attempt), or None — crash-retry must not buy a second plan."""
        labels = {self.make_label(username, a) for a in range(1, 6)}
        labels.add(str(username))
        for info in self.list_unlimited():
            if info.username in labels and info.external_id:
                found = self.get_unlimited(info.external_id)
                return found or info
        return None

    def get_unlimited(self, external_id):
        status, body = self._call(
            "GET",
            "/unlimited/" + urllib.parse.quote(str(external_id), safe=""))
        if status == 404:
            return None
        if status != 200 or not isinstance(body, dict):
            raise self._error("unlimited-get", status, body)
        info = self._info(body)
        info.limit_bytes = 0
        return info

    def list_unlimited(self):
        status, body = self._call("GET", "/unlimited")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("unlimited-list", status, body)
        items, _meta = self._items(body)
        out = []
        for item in items:
            if isinstance(item, dict):
                info = self._info(item)
                info.limit_bytes = 0
                out.append(info)
        return out

    def delete_unlimited(self, external_id):
        """Delete; unused term returns to stock (unitsRefunded)."""
        status, body = self._call(
            "DELETE",
            "/unlimited/" + urllib.parse.quote(str(external_id), safe=""))
        if status == 404:
            return {"ok": True, "already_gone": True}
        if status not in (200, 204) or not isinstance(body, dict):
            raise self._error("unlimited-delete", status, body)
        return body

    def _unlimited_action(self, external_id, action):
        return self._call_ok(
            "POST",
            f"/unlimited/{urllib.parse.quote(str(external_id), safe='')}"
            f"/{action}",
            f"unlimited-{action}")

    def pause_unlimited(self, external_id):
        return self._unlimited_action(external_id, "pause")

    def resume_unlimited(self, external_id):
        return self._unlimited_action(external_id, "resume")

    def rotate_unlimited(self, external_id):
        body = self._unlimited_action(external_id, "rotate-link")
        info = self._info(body)
        info.limit_bytes = 0
        return info

    # -- Telegram proxies (sold by the bot as kind='proxy') ----------
    def proxy_wallet(self):
        return self._call_ok("GET", "/proxy/wallet", "proxy-wallet",
                             ok_statuses=(200,))

    def create_proxy(self, username, gb, note=""):
        gb_value = self._num(gb, "gb")
        if gb_value is None or gb_value <= 0:
            raise PanelError("redox proxy create needs gb > 0")
        # Docs: endpoint null = no live proxy node, do not sell.
        wallet = self.proxy_wallet()
        if "endpoint" in wallet and not wallet.get("endpoint"):
            raise PanelError(
                "redox proxy node is offline (endpoint is null); "
                "proxy sales are unavailable right now")
        payload = {"gb": gb_value}
        if note:
            payload["note"] = str(note)[:500]
        last_error = None
        for attempt in range(1, 6):
            label = self.make_label(username, attempt)
            status, body = self._call(
                "POST", "/proxies", dict(payload, label=label))
            if status in (200, 201) and isinstance(body, dict):
                if body.get("id") and body.get("link"):
                    return body
                found = self.find_proxy_by_label(username)
                if found:
                    return found
                raise PanelError(
                    "redox proxy create succeeded but the response had "
                    f"no id/link: {str(body)[:200]}")
            last_error = self._error("proxy-create", status, body)
            code = str(body.get("error") or "") \
                if isinstance(body, dict) else ""
            if status == 409 and code == "label_duplicate":
                continue
            raise last_error
        raise last_error

    def find_proxy_by_label(self, username):
        labels = {self.make_label(username, a) for a in range(1, 6)}
        labels.add(str(username))
        for item in self.list_proxies("all"):
            if item.get("label") in labels and item.get("id"):
                return item
        return None

    def get_proxy(self, external_id):
        for item in self.list_proxies("all"):
            if str(item.get("id")) == str(external_id):
                return item
        return None

    def list_proxies(self, status_filter="active"):
        query = urllib.parse.urlencode({"status": status_filter})
        status, body = self._call("GET", f"/proxies?{query}")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("proxy-list", status, body)
        items, _meta = self._items(body)
        return [i for i in items if isinstance(i, dict)]

    def extend_proxy(self, external_id, gb=0, days=0):
        payload = {}
        if gb and float(gb) > 0:
            payload["gb"] = float(gb)
        if days and int(days) > 0:
            payload["days"] = int(days)
        if not payload:
            raise PanelError("redox proxy extend needs gb and/or days > 0")
        return self._call_ok(
            "POST",
            f"/proxies/{urllib.parse.quote(str(external_id), safe='')}"
            "/extend",
            "proxy-extend", payload)

    def delete_proxy(self, external_id):
        status, body = self._call(
            "DELETE",
            "/proxies/" + urllib.parse.quote(str(external_id), safe=""))
        if status == 404:
            return {"ok": True, "already_gone": True}
        if status not in (200, 204) or not isinstance(body, dict):
            raise self._error("proxy-delete", status, body)
        return body

    # -- customer wallet top-ups (card-to-card review) ----------------
    def list_topups(self, status_filter="awaiting_review", limit=50):
        query = urllib.parse.urlencode(
            {"status": status_filter,
             "limit": max(1, min(200, int(limit)))})
        status, body = self._call("GET", f"/topups?{query}")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("topups", status, body)
        items, _meta = self._items(body)
        return [i for i in items if isinstance(i, dict)]

    def approve_topup(self, topup_id):
        return self._call_ok(
            "POST",
            f"/topups/{urllib.parse.quote(str(topup_id), safe='')}/approve",
            "topup-approve")

    def reject_topup(self, topup_id):
        return self._call_ok(
            "POST",
            f"/topups/{urllib.parse.quote(str(topup_id), safe='')}/reject",
            "topup-reject")


# ---------------------------------------------------------------------------
# Custom panel: generic HTTP driver driven by a JSON recipe.
#
# Recipe v2 (v1 examples/*.json keep working unchanged):
#   {"version": 2, "name": "...", "base_url": "https://panel.example.com",
#    "preset": "rebecca", "allow_lan": false, "timeout": 30,
#    "auth": {"type": "bearer|api_key|basic|query|login|none",
#             "header": "X-API-Key", "param": "api_key",
#             "secret_ref": "TOKEN|API_KEY"},
#    "endpoints": {"test": {...}, "balance": {...}, "create": {...},
#                  "get": {...}, "renew": {...}, "modify": {...},
#                  "delete": {...}, "list": {...}, "reset": {...}},
#    "response": {"subscription_url": "data.subscription_url",
#                 "external_id": "data.id", "used_traffic": "data.used",
#                 "data_limit": "data.total", "expire": "data.expire",
#                 "status": "data.status", "username": "data.username",
#                 "balance": "data.balance"},
#    "units": {"used_traffic": "bytes|kb|mb|gb|auto",
#              "data_limit": "bytes|kb|mb|gb|auto", "balance": "gb"}}
# Endpoint spec: {"method": "GET|POST|PUT|PATCH|DELETE",
#                 "path": "/api/users/{username}", "body": {...}|"json tpl",
#                 "body_type": "json|form", "query": {...}}
# Placeholders: {username} {label} {id} {external_id} {gb} {days}
# {note} {devices} {data_limit_bytes} {data_limit_mb} {data_limit_gb}
# {expire_ts} {expire_iso} {expire_days} {enable} {enabled}.
# Secrets never live in the recipe: auth.secret_ref names the DB/env
# credential slot (TOKEN / API_KEY / USERNAME / PASSWORD).
# ---------------------------------------------------------------------------

RECIPE_PLACEHOLDERS = {
    "username", "label", "id", "external_id", "gb", "days", "note",
    "devices", "data_limit_bytes", "data_limit_mb", "data_limit_gb",
    "expire_ts", "expire_iso", "expire_days", "enable", "enabled",
    "group_ids", "service_ids", "inbound_ids", "squad_uuids",
    "panel_username", "panel_password",
}

# (action, Persian label, required, default method, default path)
ENDPOINT_ACTIONS = [
    ("test", "تست اتصال", False, "GET", "/api/health"),
    ("balance", "موجودی/اعتبار", False, "GET", "/api/me"),
    ("create", "ساخت کانفیگ", True, "POST", "/api/users"),
    ("get", "دریافت مصرف/وضعیت", False, "GET", "/api/users/{username}"),
    ("renew", "تمدید/تغییر", False, "PUT", "/api/users/{username}"),
    ("delete", "حذف", False, "DELETE", "/api/users/{username}"),
    ("list", "فهرست کانفیگ‌ها", False, "GET", "/api/users"),
    ("reset", "ریست مصرف", False, "POST", "/api/users/{username}/reset"),
]
ENDPOINT_LABELS_FA = {a: label for a, label, *_ in ENDPOINT_ACTIONS}

DEFAULT_ENDPOINT_BODIES = {
    "create": {"username": "{username}", "data_limit": "{data_limit_bytes}",
               "expire": "{expire_ts}", "note": "{note}"},
    "renew": {"data_limit": "{data_limit_bytes}", "expire": "{expire_ts}",
              "enabled": "{enable}"},
    "modify": {"data_limit": "{data_limit_bytes}", "expire": "{expire_ts}",
               "enabled": "{enable}"},
}

# (response key, Persian label)
RESPONSE_FIELDS = [
    ("subscription_url", "لینک اشتراک"),
    ("external_id", "شناسه کانفیگ (id)"),
    ("used_traffic", "مصرف‌شده"),
    ("data_limit", "حجم کل"),
    ("expire", "تاریخ انقضا"),
    ("status", "وضعیت"),
    ("username", "نام کاربری روی پنل"),
    ("balance", "موجودی/اعتبار (گیگ)"),
]
RESPONSE_LABELS_FA = dict(RESPONSE_FIELDS)

AUTH_TYPES_FA = {
    "bearer": "توکن Bearer",
    "api_key": "کلید API در هدر",
    "basic": "نام کاربری + رمز (Basic)",
    "query": "کلید در آدرس (query)",
    "login": "لاگین و دریافت توکن",
    "none": "بدون احراز هویت",
}

UNIT_LABELS_FA = {"bytes": "بایت", "kb": "کیلوبایت", "mb": "مگابایت",
                  "gb": "گیگابایت", "auto": "خودکار"}


def json_path(data, path, default=None):
    """Tiny JSON-path: 'a.b.0.c', '$.a.b', 'a[0].b' (no wildcards)."""
    if not path:
        return default
    text = str(path).strip()
    if text.startswith("$."):
        text = text[2:]
    elif text == "$":
        return data
    text = re.sub(r"\[(\d+)\]", r".\1", text)
    cur = data
    for part in text.split("."):
        if part == "":
            continue
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return default
    return cur


def render_template(template, variables):
    """Recursively substitute {var} placeholders; a string that is
    exactly '{var}' keeps the variable's native type (int/list).
    Dict/list templates are serialized by json.dumps afterwards, so a
    value containing quotes/braces can never break out of its JSON
    string (no template injection)."""
    if isinstance(template, str):
        m = re.fullmatch(r"\{(\w+)\}", template)
        if m and m.group(1) in variables:
            return variables[m.group(1)]
        return re.sub(r"\{(\w+)\}",
                      lambda m: str(variables.get(m.group(1), m.group(0))),
                      template)
    if isinstance(template, dict):
        return {render_template(str(k), variables):
                render_template(v, variables) for k, v in template.items()}
    if isinstance(template, list):
        return [render_template(v, variables) for v in template]
    return template


def render_body_template(body, variables):
    """Endpoint body -> Python object ready for json/form encoding.

    A dict/list body renders structurally (injection-proof). A string
    body is a JSON text template: placeholders are substituted with
    JSON-escaped values (a placeholder inside quotes stays a string,
    a bare placeholder keeps its native JSON type), then parsed."""
    if body is None:
        return None
    if isinstance(body, (dict, list)):
        return render_template(body, variables)
    if isinstance(body, str):
        def _sub(match):
            name = match.group(1)
            if name not in variables:
                return match.group(0)
            value = variables[name]
            # Inside a JSON string the surrounding quotes already
            # exist, so escape the value's JSON-special characters;
            # outside quotes emit the native JSON literal. Either way
            # the result parses as exactly one JSON value.
            return json.dumps(str(value))[1:-1] \
                if isinstance(value, str) else json.dumps(value)
        rendered = re.sub(r"\{(\w+)\}", _sub, body)
        try:
            return json.loads(rendered)
        except ValueError:
            raise PanelError(
                "بدنه JSON این اندپوینت بعد از جایگذاری مقادیر معتبر "
                "نشد؛ قالب بدنه را در ویزارد اصلاح کنید.")
    return body


def _kv_value(raw):
    text = raw.strip()
    if re.fullmatch(r"\{\w+\}", text) or "{" in text:
        return text  # placeholder(s): rendered later, type preserved
    low = text.lower()
    if low in ("true", "بله"):
        return True
    if low in ("false", "خیر"):
        return False
    if low in ("null", "none", "هیچ"):
        return None
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text[:1] in "[{":
        try:
            return json.loads(text)
        except ValueError:
            return text
    numeric = normalize_digits_pa(text).replace(",", "")
    if re.fullmatch(r"-?\d+", numeric):
        return int(numeric)
    if re.fullmatch(r"-?\d+\.\d+", numeric):
        return float(numeric)
    return text


def parse_kv_body(text):
    """Simple key=value body entry (one per line) -> (dict, error_fa).

    Dotted keys nest (``limits.gb={gb}``). Numbers/bools/null are
    detected; placeholders stay for render time. This is the wizard's
    no-JSON-needed body editor."""
    out = {}
    for lineno, line in enumerate(str(text or "").splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            return None, (f"خط {lineno} قالب درستی ندارد؛ هر خط باید "
                          f"«کلید=مقدار» باشد، مثال: username={{username}}")
        key, _, raw = line.partition("=")
        parts = [p.strip() for p in key.strip().split(".") if p.strip()]
        if not parts or any(not re.fullmatch(r"[A-Za-z0-9_\-]+", p)
                            for p in parts):
            return None, f"کلید خط {lineno} معتبر نیست: {key.strip()!r}"
        cur = out
        for part in parts[:-1]:
            nxt = cur.get(part)
            if not isinstance(nxt, dict):
                nxt = cur[part] = {}
            cur = nxt
        cur[parts[-1]] = _kv_value(raw)
    return out, None


def body_to_kv(body, prefix=""):
    """Dict body -> key=value lines (wizard edit view)."""
    lines = []
    if isinstance(body, dict):
        for key, value in body.items():
            path = f"{prefix}{key}"
            if isinstance(value, dict):
                lines += body_to_kv(value, path + ".")
            elif isinstance(value, bool):
                lines.append(f"{path}={'true' if value else 'false'}")
            elif value is None:
                lines.append(f"{path}=null")
            elif isinstance(value, (list,)):
                lines.append(f"{path}={json.dumps(value, ensure_ascii=False)}")
            else:
                lines.append(f"{path}={value}")
    return lines


_SECRET_KEY_RE = re.compile(
    r"token|password|passwd|secret|api[_-]?key|authorization|"
    r"subscription|sub[_-]?url|share[_-]?link|config[_-]?link",
    re.IGNORECASE)


def redact_text(text, secrets=()):
    """Strip known secrets + bearer/query credentials from a snippet
    before it reaches an admin message, audit log or error."""
    out = str(text if text is not None else "")
    for secret in secrets or ():
        if secret and len(str(secret)) >= 4:
            out = out.replace(str(secret), "••••")
    out = re.sub(r"(?i)(bearer|basic)\s+[A-Za-z0-9._\-+/=]+",
                 r"\1 ••••", out)
    out = re.sub(r"(?i)(api[_-]?key|token|password|secret)=[^&\s\"']+",
                 r"\1=••••", out)
    out = re.sub(r"sk_live_[A-Za-z0-9_\-]+", "sk_live_••••", out)
    out = re.sub(r"(https?://\S+?/sub/)\S+", r"\1••••", out)
    return out


def redact_sample(data, secrets=(), _depth=0):
    """Sample API response safe to show the admin: secret-looking
    fields masked, known secret values removed, size capped."""
    if _depth > 5:
        return "…"
    if isinstance(data, dict):
        out = {}
        for key, value in list(data.items())[:30]:
            if _SECRET_KEY_RE.search(str(key)):
                out[key] = "••••"
            else:
                out[key] = redact_sample(value, secrets, _depth + 1)
        if len(data) > 30:
            out["…"] = f"({len(data) - 30} فیلد دیگر)"
        return out
    if isinstance(data, list):
        out = [redact_sample(v, secrets, _depth + 1) for v in data[:5]]
        if len(data) > 5:
            out.append(f"… ({len(data) - 5} مورد دیگر)")
        return out
    if isinstance(data, str):
        text = redact_text(data, secrets)
        return text[:160] + ("…" if len(text) > 160 else "")
    return data


def sample_preview_text(data, secrets=(), limit=1800):
    """Truncated, redacted JSON preview for the mapping step."""
    try:
        text = json.dumps(redact_sample(data, secrets),
                          ensure_ascii=False, indent=1)
    except (TypeError, ValueError):
        text = redact_text(str(data), secrets)
    if len(text) > limit:
        text = text[:limit] + "\n… (بریده شد)"
    return text


def flatten_json(data, prefix="", out=None, _depth=0):
    """[(json_path, value)] for every scalar leaf (bounded)."""
    if out is None:
        out = []
    if len(out) >= 600 or _depth > 6:
        return out
    if isinstance(data, dict):
        for key, value in data.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            flatten_json(value, path, out, _depth + 1)
    elif isinstance(data, list):
        for idx, value in enumerate(data[:3]):
            path = f"{prefix}.{idx}" if prefix else str(idx)
            flatten_json(value, path, out, _depth + 1)
    elif prefix:
        out.append((prefix, data))
    return out


_FIELD_PATTERNS = {
    "subscription_url": ("suburl", "subscriptionurl", "subscriptionlink",
                         "sublink", "configlink", "sharelink",
                         "subscription", "link", "url"),
    "external_id": ("externalid", "configid", "serviceid", "userid",
                    "useruuid", "uuid", "id"),
    "used_traffic": ("usedtrafficbytes", "usedbytes", "usedtraffic",
                     "usedgb", "trafficused", "currentusage", "used",
                     "usage", "consumed"),
    "data_limit": ("datalimitbytes", "trafficlimitbytes", "datalimit",
                   "trafficlimit", "totallimit", "totalgb",
                   "totaltraffic", "quota", "limit", "total"),
    "expire": ("expireat", "expiresat", "expiredate", "expirydate",
               "validuntil", "expiration", "expire", "expiry", "enddate"),
    "status": ("status", "state", "isactive", "enabled", "active"),
    "username": ("username", "user", "label", "name", "email"),
    "balance": ("balancegb", "creditgb", "walletbalance",
                "remainingcredit", "balance", "credit", "wallet",
                "remaining"),
}


def _norm_key(path):
    return re.sub(r"[^a-z0-9]", "", str(path).rsplit(".", 1)[-1].lower())


def suggest_response_fields(sample):
    """{response_field: [candidate json paths, best first]} by
    scanning a sample response for well-known field names."""
    leaves = flatten_json(sample)
    suggestions = {}
    for field_name, patterns in _FIELD_PATTERNS.items():
        scored = []
        for path, value in leaves:
            key = _norm_key(path)
            if key not in patterns:
                continue
            score = (len(patterns) - patterns.index(key)) * 10
            score -= path.count(".")  # shallower wins ties
            if field_name == "subscription_url":
                if not (isinstance(value, str) and
                        (value.startswith("http") or
                         value.startswith("/"))):
                    score -= 50
            elif field_name in ("used_traffic", "data_limit", "balance"):
                if not isinstance(value, (int, float)) or \
                        isinstance(value, bool):
                    score -= 50
            elif field_name == "expire":
                if not (isinstance(value, (int, float)) or
                        (isinstance(value, str) and
                         re.search(r"\d{4}-\d{2}-\d{2}", value))):
                    score -= 20
            if score > 0:
                scored.append((score, path))
        scored.sort(key=lambda item: (-item[0], item[1]))
        seen, paths = set(), []
        for _score, path in scored:
            if path not in seen:
                seen.add(path)
                paths.append(path)
        if paths:
            suggestions[field_name] = paths[:5]
    return suggestions


def parse_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    text = normalize_digits_pa(str(value)).strip().replace(",", "")
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*(bytes?|kb|mb|gb|b)?",
                     text, re.IGNORECASE)
    if not m:
        return None
    return float(m.group(1))


def detect_unit(value):
    """Magnitude guess for a traffic number (admin confirms it)."""
    number = parse_number(value)
    if number is None or number == 0:
        return "bytes"
    number = abs(number)
    if number >= 10_000_000:
        return "bytes"
    if number > 1000:
        return "mb"
    return "gb"


def guess_unit(path, value):
    key = _norm_key(path)
    if "bytes" in key or key.endswith("byte"):
        return "bytes"
    if key.endswith("gb") or "gigabyte" in key:
        return "gb"
    if key.endswith("mb") or "megabyte" in key:
        return "mb"
    if key.endswith("kb"):
        return "kb"
    return detect_unit(value)


_UNIT_BYTES = {"bytes": 1, "kb": 1024, "mb": 1024 ** 2, "gb": GB}


def convert_to_bytes(value, unit="auto", path=""):
    number = parse_number(value)
    if number is None or number <= 0:
        return 0
    unit = str(unit or "auto").lower()
    if unit == "auto":
        unit = guess_unit(path, number) if path else detect_unit(number)
    return int(number * _UNIT_BYTES.get(unit, 1))


def normalize_recipe(recipe):
    """Canonical copy: login_path alias, defaults, no mutation of the
    caller's dict. Unknown keys (notes etc.) are preserved."""
    if not isinstance(recipe, dict):
        return {}
    out = json.loads(json.dumps(recipe, ensure_ascii=False))
    auth = out.get("auth") or {"type": "none"}
    if isinstance(auth, dict):
        if auth.get("login_path") and not auth.get("path"):
            auth["path"] = auth.pop("login_path")
        auth.setdefault("type", "none")
        if auth["type"] == "api_key":
            auth.setdefault("header", "X-API-Key")
            auth.setdefault("secret_ref", "API_KEY")
        elif auth["type"] == "query":
            auth.setdefault("param", "api_key")
            auth.setdefault("secret_ref", "API_KEY")
        elif auth["type"] == "bearer":
            auth.setdefault("secret_ref", "TOKEN")
        out["auth"] = auth
    out.setdefault("endpoints", {})
    out.setdefault("response", {})
    out.setdefault("units", {})
    return out


def _placeholders_in(obj):
    found = set()
    if isinstance(obj, str):
        found.update(re.findall(r"\{(\w+)\}", obj))
    elif isinstance(obj, dict):
        for key, value in obj.items():
            found |= _placeholders_in(str(key))
            found |= _placeholders_in(value)
    elif isinstance(obj, list):
        for value in obj:
            found |= _placeholders_in(value)
    return found


def validate_recipe(recipe, require_base=True):
    """List of Persian problems (empty = valid). Only the create
    endpoint is mandatory; every other endpoint is skippable."""
    problems = []
    if not isinstance(recipe, dict):
        return ["دستور پنل باید یک آبجکت JSON باشد"]
    if require_base and not recipe.get("base_url"):
        problems.append("آدرس پایه پنل (base_url) لازم است")
    endpoints = recipe.get("endpoints")
    if not isinstance(endpoints, dict) or not endpoints:
        problems.append("بخش endpoints لازم است")
        endpoints = {}
    if "create" not in endpoints:
        problems.append("اندپوینت ساخت کانفیگ (create) اجباری است")
    for action, spec in endpoints.items():
        if not isinstance(spec, dict) or not spec.get("path"):
            problems.append(f"مسیر اندپوینت {action} لازم است")
            continue
        method = str(spec.get("method", "GET")).upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            problems.append(f"روش اندپوینت {action} معتبر نیست: {method}")
        path = str(spec["path"])
        if not (path.startswith("/") or path.startswith("http")):
            problems.append(f"مسیر اندپوینت {action} باید با / شروع شود")
        if spec.get("body_type") not in (None, "json", "form"):
            problems.append(f"نوع بدنه اندپوینت {action} معتبر نیست")
        unknown = _placeholders_in(spec) - RECIPE_PLACEHOLDERS
        if unknown:
            problems.append(
                f"جای‌نگهدار ناشناخته در {action}: " +
                "، ".join("{%s}" % name for name in sorted(unknown)))
    auth = recipe.get("auth") or {"type": "none"}
    if not isinstance(auth, dict) or \
            auth.get("type") not in AUTH_TYPES_FA:
        problems.append(f"نوع احراز هویت معتبر نیست: "
                        f"{(auth or {}).get('type')}")
    elif auth["type"] == "api_key" and not re.fullmatch(
            r"[A-Za-z0-9\-_]+", str(auth.get("header") or "X-API-Key")):
        problems.append("نام هدر کلید API معتبر نیست")
    elif auth["type"] == "query" and not re.fullmatch(
            r"[A-Za-z0-9_\-]+", str(auth.get("param") or "api_key")):
        problems.append("نام پارامتر query معتبر نیست")
    elif auth["type"] == "login" and not (
            (auth.get("path") or auth.get("login_path")) and
            auth.get("token_path")):
        problems.append("احراز هویت لاگین به مسیر لاگین و مسیر توکن "
                        "(token_path) نیاز دارد")
    response = recipe.get("response") or {}
    if not isinstance(response, dict) or any(
            not isinstance(v, str) for v in response.values()):
        problems.append("نگاشت پاسخ (response) باید مسیرهای متنی باشد")
    units = recipe.get("units") or {}
    if not isinstance(units, dict) or any(
            str(v).lower() not in UNIT_LABELS_FA for v in units.values()):
        problems.append("واحد حجم باید bytes/kb/mb/gb/auto باشد")
    timeout = recipe.get("timeout")
    if timeout is not None and not (
            isinstance(timeout, (int, float)) and 1 <= timeout <= 120):
        problems.append("مهلت اتصال (timeout) باید بین ۱ تا ۱۲۰ ثانیه باشد")
    return problems


_SECRET_VALUE_KEYS = {"token", "password", "passwd", "secret", "api_key",
                      "apikey", "authorization", "username_value"}


def _strip_secrets(obj, removed):
    if isinstance(obj, dict):
        out = {}
        for key, value in obj.items():
            if str(key).lower() in _SECRET_VALUE_KEYS and \
                    isinstance(value, str) and value:
                removed.append(str(key))
                continue
            out[key] = _strip_secrets(value, removed)
        return out
    if isinstance(obj, list):
        return [_strip_secrets(v, removed) for v in obj]
    return obj


def export_recipe(recipe, name="", base_url=""):
    """Recipe JSON safe to share: structure only, never secrets."""
    out = normalize_recipe(recipe)
    removed = []
    out = _strip_secrets(out, removed)
    out.pop("_note", None)
    out.pop("_comment", None)
    out["version"] = 2
    if name:
        out["name"] = name
    if base_url:
        out["base_url"] = base_url
    return out


def parse_recipe_import(text):
    """Imported recipe text -> (recipe, warnings_fa). Secret values
    found in the file are stripped (they belong in the bot, masked),
    never stored from an import."""
    try:
        data = json.loads(str(text or "").strip())
    except ValueError:
        raise PanelError("متن واردشده JSON معتبر نیست؛ دستور را کامل "
                         "بفرستید (از { تا }).")
    if isinstance(data, dict):
        for wrapper in ("recipe", "panel", "custom_panel"):
            if isinstance(data.get(wrapper), dict) and \
                    "endpoints" in data[wrapper]:
                merged = dict(data[wrapper])
                for key in ("name", "base_url"):
                    if data.get(key) and not merged.get(key):
                        merged[key] = data[key]
                data = merged
                break
    if not isinstance(data, dict):
        raise PanelError("دستور پنل باید یک آبجکت JSON باشد.")
    removed = []
    data = _strip_secrets(data, removed)
    recipe = normalize_recipe(data)
    problems = validate_recipe(recipe, require_base=False)
    if problems:
        raise PanelError("دستور نامعتبر است: " + "؛ ".join(problems))
    warnings = []
    if removed:
        warnings.append("مقادیر محرمانه داخل فایل حذف شدند و ذخیره "
                        "نشدند؛ کلید/رمز را در قدم بعدی داخل ربات "
                        "وارد کنید.")
    return recipe, warnings


def _generic_endpoints():
    endpoints = {}
    for action, _label, _req, method, path in ENDPOINT_ACTIONS:
        spec = {"method": method, "path": path}
        if action in DEFAULT_ENDPOINT_BODIES:
            spec["body"] = dict(DEFAULT_ENDPOINT_BODIES[action])
        endpoints[action] = spec
    endpoints["modify"] = {"method": "PUT", "path": "/api/users/{username}",
                           "body": dict(DEFAULT_ENDPOINT_BODIES["modify"])}
    endpoints["revoke"] = {"method": "POST",
                           "path": "/api/users/{username}/revoke"}
    return endpoints


def _generic_response():
    return {"subscription_url": "data.subscription_url",
            "external_id": "data.id", "used_traffic": "data.used_traffic",
            "data_limit": "data.data_limit", "expire": "data.expire",
            "status": "data.status", "username": "data.username",
            "balance": "data.balance"}


def _preset(label, auth, note):
    return {"label": label, "note": note,
            "recipe": {"version": 2, "base_url": "", "auth": auth,
                       "endpoints": _generic_endpoints(),
                       "response": _generic_response(),
                       "units": {"used_traffic": "auto",
                                 "data_limit": "auto", "balance": "gb"}}}


_UNDOCUMENTED_NOTE = (
    "API عمومی این پنل به‌طور کامل مستند نشده است؛ این قالب نقطه شروع "
    "است. مسیرها و فیلدها را با مستندات نسخه پنل خودتان تطبیق دهید و "
    "قبل از فروش، تست اتصال و یک ساخت آزمایشی بگیرید.")

CUSTOM_PRESETS = {
    "generic-rest": _preset(
        "REST عمومی (Bearer)", {"type": "bearer", "secret_ref": "TOKEN"},
        "قالب عمومی REST: فقط آدرس پایه و توکن را بدهید و مسیرها را "
        "با API پنلتان تطبیق دهید."),
    "generic-api-key": _preset(
        "REST عمومی (کلید در هدر)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        "قالب عمومی با کلید API در هدر X-API-Key."),
    "generic-query": _preset(
        "REST عمومی (کلید در آدرس)",
        {"type": "query", "param": "api_key", "secret_ref": "API_KEY"},
        "قالب عمومی با کلید API به‌صورت پارامتر آدرس (?api_key=...)."),
    "generic-basic": _preset(
        "REST عمومی (یوزر/پسورد)", {"type": "basic"},
        "قالب عمومی با نام کاربری و رمز (Basic Auth)."),
    "generic-login": _preset(
        "REST عمومی (لاگین + توکن)",
        {"type": "login", "path": "/api/login", "token_path": "data.token",
         "username_ref": "USERNAME", "password_ref": "PASSWORD"},
        "اول لاگین می‌کند، توکن را از پاسخ می‌خواند و بعد با Bearer "
        "درخواست می‌فرستد."),
    "rebecca": _preset(
        "ربکا (Rebecca)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
    "guard": _preset(
        "گارد (Guard)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
    "hmpanel": _preset(
        "اچ‌ام‌پنل (HMPanel)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
    "nx-panel": _preset(
        "ان‌ایکس‌پنل (NX-Panel)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
    "s-ui": _preset(
        "اس‌یوآی (S-UI)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
    "jovadpanel": _preset(
        "جوادپنل (JovadPanel)",
        {"type": "api_key", "header": "X-API-Key", "secret_ref": "API_KEY"},
        _UNDOCUMENTED_NOTE),
}


def preset_recipe(key):
    """Deep copy of a preset recipe (admin then only pastes base+key
    and adjusts endpoints/mapping in the wizard)."""
    preset = CUSTOM_PRESETS.get(key)
    if not preset:
        return None
    recipe = json.loads(json.dumps(preset["recipe"], ensure_ascii=False))
    recipe["preset"] = key
    return recipe


class CustomPanelDriver(BaseDriver):
    """«پنل سفارشی»: any HTTP-API panel described by a recipe, built
    in the bot admin wizard (or imported JSON). Implements the full
    driver interface — create/get-usage/renew/delete/reset/test/
    balance — so shop plans, custom volume, renewal, the service
    card, health checks and broken-panel blocking all work exactly
    like a built-in panel."""
    type = "custom"

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        self.recipe = normalize_recipe(cfg.recipe or {})
        if not self.recipe.get("base_url") and cfg.base_url:
            self.recipe["base_url"] = cfg.base_url
        problems = validate_recipe(self.recipe)
        if problems:
            raise PanelError("دستور پنل سفارشی نامعتبر است: " +
                             "؛ ".join(problems))
        self.base = normalize_panel_base_url(
            str(self.recipe.get("base_url") or cfg.base_url or ""))
        self.allow_lan = bool(cfg.allow_lan or
                              self.recipe.get("allow_lan"))
        cfg.allow_lan = self.allow_lan  # transport redirect guard
        assert_public_url(self.base, allow_lan=self.allow_lan)
        timeout = self.recipe.get("timeout") or 30
        self.timeout = max(3, min(60, int(timeout)))
        self._login_token = None
        self.last_credit_gb = None

    # -- auth ---------------------------------------------------------
    def _secret_values(self):
        values = [self.cfg.secret(kind) for kind in
                  ("TOKEN", "API_KEY", "PASSWORD")]
        if self._login_token:
            values.append(self._login_token)
        return [v for v in values if v]

    def _auth(self):
        """(headers, query_params) for the recipe's auth type."""
        auth = self.recipe.get("auth") or {"type": "none"}
        kind = auth.get("type", "none")
        if kind == "none":
            return {}, {}
        if kind == "basic":
            user = self.cfg.secret("USERNAME")
            password = self.cfg.secret("PASSWORD")
            if not user and not password:
                raise PanelError(
                    "نام کاربری/رمز این پنل تنظیم نشده است؛ از مدیریت "
                    "← پنل‌ها ← ویرایش با ویزارد وارد کنید.")
            raw = f"{user}:{password}".encode()
            return {"Authorization":
                    "Basic " + base64.b64encode(raw).decode()}, {}
        if kind == "login":
            if not self._login_token:
                body = render_body_template(auth.get("body") or {
                    "username": "{panel_username}",
                    "password": "{panel_password}"},
                    {"panel_username": self.cfg.secret("USERNAME"),
                     "panel_password": self.cfg.secret("PASSWORD")})
                path = auth.get("path") or auth.get("login_path")
                status, resp, _ = self.http(
                    str(auth.get("method", "POST")).upper(), path,
                    json_body=body if auth.get("body_type") != "form"
                    else None,
                    form_body=body if auth.get("body_type") == "form"
                    else None)
                token = json_path(resp, auth.get("token_path", ""))
                if status not in (200, 201) or not token:
                    raise PanelError(
                        self._fail_text("لاگین پنل", status, resp))
                self._login_token = str(token)
            header = auth.get("header", "Authorization")
            prefix = auth.get("prefix", "Bearer ")
            return {header: f"{prefix}{self._login_token}"}, {}
        secret_name = auth.get("secret_ref") or \
            ("TOKEN" if kind == "bearer" else "API_KEY")
        secret = clean_secret_input(self.cfg.secret(secret_name),
                                    strip_internal=True)
        if not secret:
            raise PanelError(
                "کلید/توکن این پنل تنظیم نشده است؛ از مدیریت ← پنل‌ها "
                "← ویرایش با ویزارد وارد کنید (ماسک‌شده ذخیره می‌شود).")
        if kind == "bearer":
            prefix = auth.get("prefix", "Bearer ")
            return {"Authorization": f"{prefix}{secret}"}, {}
        if kind == "api_key":
            return {auth.get("header", "X-API-Key"): secret}, {}
        if kind == "query":
            return {}, {auth.get("param", "api_key"): secret}
        raise PanelError(f"نوع احراز هویت ناشناخته: {kind}")

    def _variables(self, username="", gb=0, days=0, note="",
                   data_limit_bytes=None, expire_ts=None, enable=True,
                   external_id="", devices=1):
        limit = int(data_limit_bytes if data_limit_bytes is not None
                    else float(gb or 0) * GB)
        expire = int(expire_ts if expire_ts is not None
                     else now_ts() + int(days or 0) * DAY)
        remaining_days = max(
            0, int(round((expire - now_ts()) / DAY))) if expire else \
            int(days or 0)
        return {
            "username": username, "label": username,
            "id": external_id or username, "external_id": external_id,
            "gb": float(gb) if gb else round(limit / GB, 4),
            "days": int(days) if days else remaining_days,
            "expire_days": remaining_days,
            "note": note, "devices": int(devices or 1),
            "data_limit_bytes": limit,
            "data_limit_mb": round(limit / (1024 ** 2), 2),
            "data_limit_gb": round(limit / GB, 4),
            "expire_ts": expire, "expire_iso": iso(expire),
            "enable": bool(enable), "enabled": bool(enable),
            "group_ids": self.cfg.options.get("group_ids", []),
            "service_ids": self.cfg.options.get("service_ids", []),
            "inbound_ids": self.cfg.options.get("inbound_ids", []),
            "squad_uuids": self.cfg.options.get("squad_uuids", []),
        }

    def _spec(self, action):
        endpoints = self.recipe.get("endpoints") or {}
        spec = endpoints.get(action)
        if spec is None and action in ("renew", "modify"):
            spec = endpoints.get("modify" if action == "renew"
                                 else "renew")
        return spec

    def has_endpoint(self, action):
        return self._spec(action) is not None

    def _endpoint(self, action, variables):
        spec = self._spec(action)
        if not spec:
            label = ENDPOINT_LABELS_FA.get(action, action)
            raise PanelError(
                f"برای این پنل اندپوینت «{label}» تعریف نشده است؛ از "
                f"ویزارد پنل سفارشی اضافه‌اش کنید.")
        method = str(spec.get("method", "GET")).upper()
        # Path placeholders are URL-quoted: a username/id can never
        # break out of its path segment or inject a query string.
        path = re.sub(
            r"\{(\w+)\}",
            lambda m: urllib.parse.quote(
                str(variables.get(m.group(1), m.group(0))), safe=""),
            str(spec["path"]))
        if path.startswith("http"):
            assert_public_url(path, allow_lan=self.allow_lan)
        headers, query = self._auth()
        for key, value in (spec.get("query") or {}).items():
            query[str(key)] = render_template(value, variables)
        if query:
            sep = "&" if "?" in path else "?"
            path = path + sep + urllib.parse.urlencode(query)
        body = render_body_template(spec.get("body"), variables) \
            if spec.get("body") is not None else None
        status, resp, _ = self.http(
            method, path, headers=headers,
            json_body=body if spec.get("body_type") != "form" else None,
            form_body=body if spec.get("body_type") == "form" else None)
        return status, resp

    def _server_snippet(self, resp):
        if isinstance(resp, dict):
            for key in ("message", "detail", "error", "msg", "title"):
                value = resp.get(key)
                if isinstance(value, str) and value.strip():
                    return redact_text(value.strip(),
                                       self._secret_values())[:200]
                if isinstance(value, dict):
                    inner = self._server_snippet(value)
                    if inner:
                        return inner
        if isinstance(resp, str) and resp.strip() and \
                not resp.lstrip().startswith("<"):
            return redact_text(resp.strip(), self._secret_values())[:200]
        return ""

    def _fail_text(self, what, status, resp):
        text = f"{what} ناموفق بود. " + http_error_fa(status, resp, "پنل")
        snippet = self._server_snippet(resp)
        if snippet and snippet not in text:
            text += f" پیام سرور: {snippet}"
        return redact_text(text, self._secret_values())

    def _info(self, resp, username=""):
        mapping = self.recipe.get("response") or {}
        units = self.recipe.get("units") or {}

        def pick(key, *fallbacks):
            value = json_path(resp, mapping.get(key, ""))
            if value is None:
                for fb in fallbacks:
                    value = json_path(resp, fb)
                    if value is not None:
                        break
            return value

        external_id = str(pick("external_id", "id", "uuid", "data.id",
                               "data.uuid") or "")
        sub_url = str(pick("subscription_url", "subscription_url",
                           "subscriptionUrl", "sub_url", "subUrl",
                           "data.subscription_url", "data.sub_url") or "")
        template = mapping.get("subscription_url_template")
        if not sub_url and template:
            sub_url = render_template(str(template), {
                "username": username, "label": username,
                "id": external_id, "external_id": external_id})
        used_raw = pick("used_traffic", "used_traffic", "usedTrafficBytes",
                        "data.used_traffic")
        limit_raw = pick("data_limit", "data_limit", "trafficLimitBytes",
                         "data.data_limit")
        return ServiceInfo(
            username=str(pick("username", "username", "data.username")
                         or username),
            external_id=external_id,
            sub_url=self.abs_url(sub_url),
            used_bytes=convert_to_bytes(
                used_raw, units.get("used_traffic", "auto"),
                mapping.get("used_traffic", "")),
            limit_bytes=convert_to_bytes(
                limit_raw, units.get("data_limit", "auto"),
                mapping.get("data_limit", "")),
            expire_ts=parse_expire(pick(
                "expire", "expire", "expireAt", "expiresAt", "expire_date",
                "data.expire")),
            status=_status(pick("status", "status", "data.status")),
            raw=resp if isinstance(resp, dict) else {})

    def _balance_from(self, resp):
        mapping = self.recipe.get("response") or {}
        path = mapping.get("balance", "")
        if not path:
            return None
        value = parse_number(json_path(resp, path))
        if value is None:
            return None
        unit = str((self.recipe.get("units") or {}).get(
            "balance", "gb")).lower()
        if unit in _UNIT_BYTES and unit != "gb":
            value = convert_to_bytes(value, unit, path) / GB
        self.last_credit_gb = float(value)
        return float(value)

    # -- interface ------------------------------------------------------
    def test_connection(self):
        try:
            for action in ("test", "balance", "list"):
                if self.has_endpoint(action):
                    status, resp = self._endpoint(
                        action, self._variables())
                    if 200 <= status < 300 and \
                            isinstance(resp, (dict, list)):
                        balance = self._balance_from(resp)
                        detail = "اتصال به پنل برقرار است."
                        if balance is not None:
                            detail += f" موجودی/اعتبار: {balance:g} گیگ."
                        return True, detail
                    # 200 + HTML is a login/web page, not the API.
                    return False, self._fail_text("تست اتصال", status, resp)
            if self.has_endpoint("get"):
                probe = "__healthcheck_nonexistent__"
                status, resp = self._endpoint(
                    "get", self._variables(probe))
                if status == 200 and isinstance(resp, (dict, list)):
                    return True, "اتصال به پنل برقرار است."
                if status == 404 and self._not_found_is_user(resp, probe):
                    return True, "اتصال به پنل برقرار است."
                return False, self._fail_text("تست اتصال", status, resp)
            return False, ("برای این پنل اندپوینت تست/موجودی تعریف نشده "
                           "است؛ از ویزارد یکی اضافه کنید تا اتصال قابل "
                           "بررسی باشد.")
        except PanelError as e:
            return False, redact_text(str(e), self._secret_values())

    def balance(self):
        """(balance_gb|None, raw_response) via balance/test endpoint."""
        for action in ("balance", "test"):
            if self.has_endpoint(action):
                status, resp = self._endpoint(action, self._variables())
                if 200 <= status < 300:
                    return self._balance_from(resp), resp
                raise PanelError(self._fail_text(
                    "خواندن موجودی پنل", status, resp))
        return None, {}

    def account_summary(self):
        balance, _resp = self.balance()
        return {"balance_gb": balance, "credit_gb": balance}

    def check_credit(self, gb):
        """(ok, Persian message). Unknown balance never blocks a sale
        the panel itself might accept; a readable shortfall does."""
        mapping = self.recipe.get("response") or {}
        if not mapping.get("balance") or not (
                self.has_endpoint("balance") or self.has_endpoint("test")):
            return True, ""
        try:
            balance, _resp = self.balance()
        except Exception:
            return True, ""
        if balance is None:
            return True, ""
        if balance + 1e-9 < float(gb or 0):
            return False, (f"اعتبار این پنل کافی نیست: موجودی "
                           f"{balance:g} گیگ، نیاز {float(gb):g} گیگ. "
                           f"مبلغی از مشتری کم نشد.")
        return True, ""

    def sample_response(self, action="test"):
        """(status, raw) for the wizard mapping step — caller redacts
        before display. Only read-only endpoints are sampled."""
        if action not in ("test", "balance", "list", "get"):
            raise PanelError("نمونه فقط از اندپوینت‌های خواندنی گرفته "
                             "می‌شود.")
        variables = self._variables("__healthcheck_nonexistent__")
        return self._endpoint(action, variables)

    def create_service(self, username, gb, days, note="", devices=1,
                       **_ignored):
        status, resp = self._endpoint(
            "create", self._variables(username, gb, days, note,
                                      devices=devices))
        if status not in (200, 201) or not isinstance(resp, (dict, list)):
            raise PanelError(self._fail_text("ساخت کانفیگ", status, resp))
        info = self._info(resp, username)
        if not info.sub_url and self.has_endpoint("get"):
            # Some APIs return only an id on create; the link lives
            # on the get endpoint.
            existing = self.get_service(username, info.external_id)
            if existing and existing.sub_url:
                return existing
        if not info.sub_url:
            raise PanelError(
                "کانفیگ ساخته شد ولی لینک اشتراک در پاسخ پنل پیدا نشد؛ "
                "نگاشت «لینک اشتراک» را در ویزارد پنل بررسی کنید و "
                "دوباره تلاش کنید (سرویس موجود دوباره استفاده می‌شود).")
        return info

    def get_service(self, username, external_id=""):
        if not self.has_endpoint("get"):
            return None
        status, resp = self._endpoint(
            "get", self._variables(username, external_id=external_id))
        if status == 404:
            return None
        if status != 200 or not isinstance(resp, (dict, list)):
            raise PanelError(self._fail_text(
                "دریافت وضعیت سرویس", status, resp))
        return self._info(resp, username)

    def modify_service(self, username, external_id="",
                       data_limit_bytes=None, expire_ts=None, enable=True):
        if not (self.has_endpoint("renew") or self.has_endpoint("modify")):
            raise PanelError(
                "برای این پنل اندپوینت تمدید/تغییر تعریف نشده است؛ از "
                "ویزارد پنل سفارشی اضافه‌اش کنید.")
        status, resp = self._endpoint("renew", self._variables(
            username, data_limit_bytes=data_limit_bytes,
            expire_ts=expire_ts, enable=enable, external_id=external_id))
        if status not in (200, 201, 204) or \
                not isinstance(resp, (dict, list)):
            raise PanelError(self._fail_text(
                "تمدید/تغییر سرویس", status, resp))
        info = self._info(resp, username) if resp else None
        if info is None or not info.sub_url:
            existing = self.get_service(username, external_id)
            if existing:
                return existing
        return info or ServiceInfo(username=username,
                                   external_id=external_id)

    def delete_service(self, username, external_id=""):
        if not self.has_endpoint("delete"):
            return self.modify_service(username, external_id, enable=False)
        status, resp = self._endpoint(
            "delete", self._variables(username, external_id=external_id))
        if status not in (200, 201, 204, 404):
            raise PanelError(self._fail_text("حذف سرویس", status, resp))
        return True

    def reset_usage(self, username, external_id=""):
        if not self.has_endpoint("reset"):
            raise PanelError("ریست مصرف برای این پنل تعریف نشده است؛ "
                             "اندپوینت reset را در ویزارد اضافه کنید.")
        status, resp = self._endpoint(
            "reset", self._variables(username, external_id=external_id))
        if status not in (200, 201, 204):
            raise PanelError(self._fail_text("ریست مصرف", status, resp))
        return self.get_service(username, external_id)

    def revoke_sub_url(self, username, external_id=""):
        if not self.has_endpoint("revoke"):
            raise PanelError("تغییر لینک اشتراک برای این پنل تعریف نشده "
                             "است؛ اندپوینت revoke را در ویزارد اضافه "
                             "کنید.")
        status, resp = self._endpoint(
            "revoke", self._variables(username, external_id=external_id))
        if status not in (200, 201):
            raise PanelError(self._fail_text(
                "تغییر لینک اشتراک", status, resp))
        info = self._info(resp, username) if isinstance(resp, (dict, list)) \
            else None
        return info if info and info.sub_url else \
            self.get_service(username, external_id)

    def modify_devices(self, username, external_id="", devices=1):
        if not self.has_endpoint("devices"):
            raise PanelError("محدودیت دستگاه برای این پنل تعریف نشده "
                             "است.")
        status, resp = self._endpoint(
            "devices", self._variables(username, external_id=external_id,
                                       devices=devices))
        if status not in (200, 201, 204):
            raise PanelError(self._fail_text(
                "تغییر تعداد دستگاه", status, resp))
        return True

    def list_services(self):
        if not self.has_endpoint("list"):
            raise PanelError("اندپوینت فهرست برای این پنل تعریف نشده است.")
        status, resp = self._endpoint("list", self._variables())
        if status != 200 or not isinstance(resp, (dict, list)):
            raise PanelError(self._fail_text(
                "دریافت فهرست کانفیگ‌ها", status, resp))
        mapping = self.recipe.get("response") or {}
        items = json_path(resp, mapping.get("list", ""))
        if not isinstance(items, list):
            items = resp if isinstance(resp, list) else None
        if items is None and isinstance(resp, dict):
            for value in resp.values():
                if isinstance(value, list):
                    items = value
                    break
        return [self._info(item) for item in (items or [])
                if isinstance(item, dict)]

    def create_delete_test(self):
        """Explicit admin-confirmed live test: create a 1GB/1day
        config, then delete it (may spend panel credit). Returns
        (ok, Persian detail) — the subscription link is never shown."""
        username = f"mb_test_{uuidlib.uuid4().hex[:8]}"
        info = self.create_service(username, 1, 1, note="mashtibot test")
        detail = (f"کانفیگ آزمایشی «{username}» ساخته شد و لینک اشتراک "
                  f"دریافت شد.")
        if self.has_endpoint("delete"):
            self.delete_service(username, info.external_id)
            detail += " سپس حذف شد."
        else:
            detail += (" اندپوینت حذف تعریف نشده، پس کانفیگ آزمایشی "
                       "روی پنل باقی ماند؛ دستی حذفش کنید.")
        return True, detail


# Panels whose public API is not documented well enough to hard-code
# honestly are served through the custom-recipe driver; the wizard
# presets (CUSTOM_PRESETS) and examples/*.json are starting points
# the admin adapts to their panel version.
RECIPE_PANEL_TYPES = {"rebecca", "guard", "guardcore", "hmpanel",
                      "nx-panel", "nxpanel", "s-ui", "sui", "jovadpanel",
                      "jovad"}


class ManualStockDriver(BaseDriver):
    """Manual inventory: provisioning is handled from DB stock by the
    bot core; this driver only satisfies the interface."""
    type = "manual"

    def test_connection(self):
        return True, "manual stock — انبار دستی (بدون اتصال شبکه)"

    def create_service(self, username, gb, days, note=""):
        raise PanelError("manual stock is provisioned from inventory, not a panel API")

    def get_service(self, username, external_id=""):
        return None

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        raise PanelError("manual stock services cannot be modified via API")


DRIVERS = {
    "pasarguard": PasarGuardDriver,
    "marzban": MarzbanDriver,
    "marzneshin": MarzneshinDriver,
    "3x-ui": XuiDriver,
    "x-ui": XuiDriver,
    "sanaei": XuiDriver,
    "hiddify": HiddifyDriver,
    "remnawave": RemnawaveDriver,
    "redox": RedoxDriver,
    "custom": CustomPanelDriver,
    "manual": ManualStockDriver,
}

PANEL_TYPES = sorted(set(list(DRIVERS) + list(RECIPE_PANEL_TYPES)))

# Persian labels for the bot admin panel's panel-type choices.
PANEL_TYPE_LABELS_FA = {
    "pasarguard": "پاسارگارد",
    "marzban": "مرزبان",
    "marzneshin": "مرزنشین",
    "3x-ui": "سنایی (3x-ui)",
    "x-ui": "ایکس‌یوآی (x-ui)",
    "sanaei": "سنایی",
    "hiddify": "هیدیفای",
    "remnawave": "رمناویو (Remnawave)",
    "redox": "ردوکس (Redox)",
    "custom": "پنل سفارشی (API دلخواه)",
    "manual": "انبار دستی",
    "rebecca": "ربکا (Rebecca)",
    "guard": "گارد (Guard)",
    "guardcore": "گاردکور (GuardCore)",
    "hmpanel": "اچ‌ام‌پنل (HMPanel)",
    "nx-panel": "ان‌ایکس‌پنل (NX-Panel)",
    "nxpanel": "ان‌ایکس‌پنل (NX-Panel)",
    "s-ui": "اس‌یوآی (S-UI)",
    "sui": "اس‌یوآی (S-UI)",
    "jovadpanel": "جوادپنل (JovadPanel)",
    "jovad": "جوادپنل (JovadPanel)",
}


def panel_type_label(ptype):
    return PANEL_TYPE_LABELS_FA.get((ptype or "").lower(), ptype or "")


def panel_type_choices_text():
    """One '• label — code' line per selectable panel type."""
    return "\n".join(f"• {panel_type_label(t)} — کد: {t}"
                     for t in PANEL_TYPES)


def make_driver(cfg: PanelConfig, transport=None):
    ptype = (cfg.type or "").lower()
    if ptype in RECIPE_PANEL_TYPES:
        if not cfg.recipe:
            raise PanelError(
                f"panel type '{ptype}' is served via a custom recipe: "
                f"attach a recipe JSON (see examples/{ptype}.json) to this panel")
        return CustomPanelDriver(cfg, transport)
    cls = DRIVERS.get(ptype)
    if not cls:
        raise PanelError(f"unknown panel type: {cfg.type}")
    if ptype != "manual" and cfg.base_url:
        # Redox's hard-coded API base is a known public host; only
        # admin-supplied custom bases need the SSRF/DNS check.
        if not (ptype == "redox" and
                RedoxDriver._normalize_base(cfg.base_url) ==
                RedoxDriver.DEFAULT_BASE):
            assert_public_url(cfg.base_url, allow_lan=cfg.allow_lan)
    return cls(cfg, transport)
