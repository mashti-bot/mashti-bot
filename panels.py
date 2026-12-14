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

def urllib_transport(method, url, headers=None, json_body=None, form_body=None,
                     timeout=30, ssl_context=None):
    data, hdrs = None, dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode()
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode()
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as r:
            raw = r.read().decode("utf-8", "replace")
            return r.status, _maybe_json(raw), dict(r.headers.items())
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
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
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise PanelError(f"invalid panel URL: {url!r}")
    if allow_lan:
        return
    host = parsed.hostname
    if host in ("localhost",) or host.endswith(".local"):
        raise PanelError("panel URL points to localhost/LAN; enable allow_lan explicitly")
    try:
        infos = socket.getaddrinfo(host, None)
    except OSError:
        return  # DNS failure surfaces later as a connection error
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            raise PanelError(
                "panel URL resolves to a private/metadata address; "
                "enable allow_lan explicitly if this panel is really on LAN")


class BaseDriver:
    type = "base"

    def __init__(self, cfg: PanelConfig, transport=None):
        self.cfg = cfg
        self.transport = transport or urllib_transport
        self.base = (cfg.base_url or "").rstrip("/")
        ca = (cfg.options or {}).get("ca_file") or \
            os.environ.get("PANEL_CA_FILE", "") or \
            os.environ.get("PASARGUARD_CA_FILE", "")
        self._ssl = ssl.create_default_context(cafile=ca) if ca else None

    def http(self, method, url, headers=None, json_body=None, form_body=None):
        if not url.startswith("http"):
            url = self.base + url
        kwargs = {"ssl_context": self._ssl} if self._ssl else {}
        try:
            result = self.transport(method, url, headers=headers or {},
                                    json_body=json_body, form_body=form_body,
                                    timeout=30, **kwargs)
        except TypeError:
            result = self.transport(method, url, headers=headers or {},
                                    json_body=json_body, form_body=form_body, timeout=30)
        except Exception as e:  # connection refused, TLS, timeout...
            raise PanelError(f"panel unreachable: {e.__class__.__name__}") from e
        if len(result) == 2:
            return result[0], result[1], {}
        return result

    def abs_url(self, url):
        if not url:
            return ""
        if url.startswith("/"):
            p = urllib.parse.urlparse(self.base)
            return f"{p.scheme}://{p.netloc}{url}"
        return url

    # interface ---------------------------------------------------------
    def test_connection(self):
        try:
            self.get_service("__healthcheck_nonexistent__")
            return True, "ok"
        except PanelError as e:
            return False, str(e)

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
        self._token = cfg.secret("TOKEN") or None

    def _token_value(self):
        if self._token:
            return self._token
        status, body, _ = self.http(
            "POST", self.auth_path,
            form_body={"username": self.cfg.secret("USERNAME"),
                       "password": self.cfg.secret("PASSWORD"),
                       "grant_type": "password"})
        token = body.get("access_token") if isinstance(body, dict) else None
        if status != 200 or not token:
            raise PanelError(f"{self.type} auth failed (HTTP {status})")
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
        status, body = self._call("POST", "/api/user",
                                  self._create_payload(username, gb, days, note))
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
        ids = self.cfg.options.get("group_ids") or []
        if isinstance(ids, str):
            ids = [int(x) for x in re.split(r"[,\s]+", ids) if x.isdigit()]
        if ids:
            return [int(i) for i in ids]
        env_ids = os.environ.get("PASARGUARD_GROUP_IDS", "")
        ids = [int(x) for x in re.split(r"[,\s]+", env_ids) if x.isdigit()]
        if ids:
            return ids
        name = self.cfg.options.get("group_name") or \
            os.environ.get("PASARGUARD_GROUP_NAME", "Default")
        for path in ("/api/groups", "/api/group"):
            status, body = self._call("GET", path)
            if status != 200:
                continue
            groups = body if isinstance(body, list) else \
                (body.get("groups") or body.get("items") or []) if isinstance(body, dict) else []
            for g in groups:
                if isinstance(g, dict) and str(g.get("name", "")).lower() == name.lower() \
                        and g.get("id") is not None:
                    return [int(g["id"])]
        raise PanelError("PasarGuard group_ids unknown: set panel option "
                         "group_ids or PASARGUARD_GROUP_IDS")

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
            raise PanelError(f"marzneshin auth failed (HTTP {status})")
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
                raise PanelError(f"3x-ui login failed (HTTP {status})")
        self._cookie = headers.get("Set-Cookie", cookie).split(";")[0]
        if not self._cookie:
            raise PanelError("3x-ui login returned no session cookie")

    def _call(self, method, path, json_body=None):
        status, body, _ = self.http(method, path, headers=self._headers(),
                                    json_body=json_body)
        if status in (401, 403) and not self.cfg.secret("TOKEN"):
            self._cookie = ""
            status, body, _ = self.http(method, path, headers=self._headers(),
                                        json_body=json_body)
        return status, body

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
            raise PanelError("hiddify API key (admin UUID) not configured in env")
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
            status, _ = self._call("GET", "/api/v2/panel/info/")
            return (status == 200), f"HTTP {status}"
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
            raise PanelError("remnawave API token not configured in env")
        return self.http(method, path,
                         headers={"Authorization": f"Bearer {token}"},
                         json_body=json_body)[:2]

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
        base = (base or "").rstrip("/")
        if not base:
            return cls.DEFAULT_BASE
        parsed = urllib.parse.urlparse(base)
        host = (parsed.hostname or "").lower()
        path = parsed.path.rstrip("/")
        if host == "redox.covsl.shop":
            # The shop/login domain is not the API host.
            return cls.DEFAULT_BASE
        if host == "su.randomatic.ir" and path in ("", "/api"):
            return cls.DEFAULT_BASE
        if path == "/api":
            return base + "/v1"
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
        if token:
            return token
        ref = re.sub(r"[^A-Z0-9]", "_", (self.cfg.cred_ref or "MAIN").upper())
        if ref == "MAIN":
            return (os.environ.get("PANEL_REDOX_TOKEN", "") or
                    os.environ.get("PANEL_REDOX_API_KEY", ""))
        return self.cfg.secret("TOKEN") or self.cfg.secret("API_KEY")

    def _call(self, method, path, json_body=None):
        token = self._api_key()
        if not token:
            ref = re.sub(r"[^A-Z0-9]", "_", (self.cfg.cred_ref or "MAIN").upper())
            env_name = "PANEL_REDOX_TOKEN" if ref == "MAIN" \
                else f"PANEL_{ref}_TOKEN"
            raise PanelError(
                f"redox API key not configured (set {env_name} "
                f"or enter it in the bot admin panel)")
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

    @staticmethod
    def _error(action, status, body):
        code = message = ""
        if isinstance(body, dict):
            code = str(body.get("error") or "")
            message = str(body.get("message") or body.get("detail") or "")
        text = f"redox {action} failed (HTTP {status}"
        if code:
            text += f" {code}"
        text += ")"
        if message:
            text += f": {message}"
        elif body:
            text += f": {str(body)[:200]}"
        if status == 429 or code == "rate_limited":
            text += (" — rate limited (120 req/min); "
                     "wait a minute and retry")
        elif status >= 500 or code == "server_error":
            text += " — Redox server error; retry later"
        elif status == 401 or code in ("unauthorized", "invalid_key"):
            text += " — check the Redox API key in the admin panel"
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

    def servers(self):
        """Online locations available to this seller (GET /servers)."""
        status, body = self._call("GET", "/servers")
        if status != 200 or not isinstance(body, (dict, list)):
            raise self._error("servers", status, body)
        if isinstance(body, list):
            return body
        servers = body.get("servers")
        return servers if isinstance(servers, list) else []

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
        parts = []
        name = body.get("shopName") or body.get("displayName") or ""
        if name:
            parts.append(f"فروشگاه {name}")
        credit = body.get("creditGb")
        if credit is not None:
            parts.append(f"اعتبار {credit} گیگ")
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

    def create_service(self, username, gb, days, note=""):
        gb_value = self._num(gb, "gb")
        if gb_value is None or gb_value <= 0:
            raise PanelError("redox create needs gb > 0 "
                             "(unlimited-volume plans are not supported)")
        opts = self.cfg.options or {}
        proto = str(opts.get("proto") or "both").lower()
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
        if opts.get("channels") is not None:
            channels = opts["channels"]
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
# Custom panel: generic HTTP driver driven by a JSON recipe
# ---------------------------------------------------------------------------

def json_path(data, path, default=None):
    """Tiny JSON-path: 'a.b.0.c' (no wildcards, by design)."""
    if not path:
        return default
    cur = data
    for part in str(path).split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        elif isinstance(cur, list) and part.isdigit() and int(part) < len(cur):
            cur = cur[int(part)]
        else:
            return default
    return cur


def render_template(template, variables):
    """Recursively substitute {var} placeholders; a string that is
    exactly '{var}' keeps the variable's native type (int/list)."""
    if isinstance(template, str):
        m = re.fullmatch(r"\{(\w+)\}", template)
        if m and m.group(1) in variables:
            return variables[m.group(1)]
        return re.sub(r"\{(\w+)\}",
                      lambda m: str(variables.get(m.group(1), m.group(0))),
                      template)
    if isinstance(template, dict):
        return {k: render_template(v, variables) for k, v in template.items()}
    if isinstance(template, list):
        return [render_template(v, variables) for v in template]
    return template


RECIPE_REQUIRED = ("base_url", "endpoints")


def validate_recipe(recipe):
    """Return a list of human-readable problems (empty = valid)."""
    problems = []
    if not isinstance(recipe, dict):
        return ["recipe must be a JSON object"]
    for key in RECIPE_REQUIRED:
        if not recipe.get(key):
            problems.append(f"missing '{key}'")
    endpoints = recipe.get("endpoints") or {}
    for action in ("create", "get"):
        if action not in endpoints:
            problems.append(f"endpoints.{action} is required")
    for action, spec in endpoints.items():
        if not isinstance(spec, dict) or not spec.get("path"):
            problems.append(f"endpoints.{action}.path is required")
        method = str(spec.get("method", "GET")).upper() if isinstance(spec, dict) else ""
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            problems.append(f"endpoints.{action}.method invalid: {method}")
    auth = recipe.get("auth") or {"type": "none"}
    if auth.get("type") not in ("none", "bearer", "api_key", "basic", "login"):
        problems.append(f"auth.type invalid: {auth.get('type')}")
    if auth.get("type") == "login" and not (auth.get("path") and auth.get("token_path")):
        problems.append("auth login needs path + token_path")
    return problems


class CustomPanelDriver(BaseDriver):
    """«پنل سفارشی»: any HTTP-API panel described by a recipe.

    Recipe sketch (full examples in examples/):
      {"base_url": "https://panel.example.com",
       "auth": {"type": "bearer", "secret_ref": "TOKEN"},
       "endpoints": {
         "create": {"method": "POST", "path": "/api/users",
                    "body": {"username": "{username}",
                             "data_limit": "{data_limit_bytes}",
                             "expire": "{expire_ts}"}},
         "get":    {"method": "GET", "path": "/api/users/{username}"},
         "modify": {"method": "PUT", "path": "/api/users/{username}",
                    "body": {"data_limit": "{data_limit_bytes}",
                             "expire": "{expire_ts}", "enabled": "{enable}"}},
         "delete": {"method": "DELETE", "path": "/api/users/{username}"},
         "test":   {"method": "GET", "path": "/api/health"}},
       "response": {"subscription_url": "data.subscription_url",
                    "used_traffic": "data.used_traffic",
                    "data_limit": "data.data_limit",
                    "expire": "data.expire", "status": "data.status",
                    "external_id": "data.id"}}
    Secrets are referenced by env name via auth.secret_ref and read
    from PANEL_<REF>_<SECRET_REF>; never stored in the recipe.
    """
    type = "custom"

    def __init__(self, cfg, transport=None):
        super().__init__(cfg, transport)
        self.recipe = cfg.recipe or {}
        problems = validate_recipe(self.recipe)
        if problems:
            raise PanelError("invalid custom panel recipe: " + "; ".join(problems))
        self.base = str(self.recipe.get("base_url") or cfg.base_url).rstrip("/")
        assert_public_url(self.base, allow_lan=cfg.allow_lan or
                          bool(self.recipe.get("allow_lan")))
        self._login_token = None

    def _auth_headers(self):
        auth = self.recipe.get("auth") or {"type": "none"}
        kind = auth.get("type", "none")
        secret_name = auth.get("secret_ref", "TOKEN")
        secret = self.cfg.secret(secret_name)
        if kind == "none":
            return {}
        if kind == "bearer":
            if not secret:
                raise PanelError(f"custom panel secret PANEL_*_{secret_name} not set")
            return {"Authorization": f"Bearer {secret}"}
        if kind == "api_key":
            if not secret:
                raise PanelError(f"custom panel secret PANEL_*_{secret_name} not set")
            return {auth.get("header", "X-API-Key"): secret}
        if kind == "basic":
            user = self.cfg.secret("USERNAME")
            raw = f"{user}:{self.cfg.secret('PASSWORD')}".encode()
            return {"Authorization": "Basic " + base64.b64encode(raw).decode()}
        if kind == "login":
            if not self._login_token:
                body = render_template(auth.get("body") or {
                    "username": "{panel_username}", "password": "{panel_password}"},
                    {"panel_username": self.cfg.secret("USERNAME"),
                     "panel_password": self.cfg.secret("PASSWORD")})
                status, resp, _ = self.http(
                    str(auth.get("method", "POST")).upper(), auth["path"],
                    json_body=body if auth.get("body_type") != "form" else None,
                    form_body=body if auth.get("body_type") == "form" else None)
                token = json_path(resp, auth["token_path"])
                if status != 200 or not token:
                    raise PanelError(f"custom panel login failed (HTTP {status})")
                self._login_token = token
            header = auth.get("header", "Authorization")
            prefix = auth.get("prefix", "Bearer ")
            return {header: f"{prefix}{self._login_token}"}
        raise PanelError(f"unknown auth type {kind}")

    def _variables(self, username="", gb=0, days=0, note="",
                   data_limit_bytes=None, expire_ts=None, enable=True,
                   external_id=""):
        return {
            "username": username, "external_id": external_id,
            "gb": gb, "days": days, "note": note,
            "data_limit_bytes": int(data_limit_bytes if data_limit_bytes is not None
                                    else gb * GB),
            "expire_ts": int(expire_ts if expire_ts is not None
                             else now_ts() + int(days) * DAY),
            "expire_iso": iso(expire_ts if expire_ts is not None
                              else now_ts() + int(days) * DAY),
            "enable": bool(enable),
            "group_ids": self.cfg.options.get("group_ids", []),
            "service_ids": self.cfg.options.get("service_ids", []),
            "inbound_ids": self.cfg.options.get("inbound_ids", []),
            "squad_uuids": self.cfg.options.get("squad_uuids", []),
        }

    def _endpoint(self, action, variables):
        spec = (self.recipe.get("endpoints") or {}).get(action)
        if not spec:
            raise PanelError(f"custom recipe has no '{action}' endpoint")
        method = str(spec.get("method", "GET")).upper()
        path = render_template(spec["path"], variables)
        body = render_template(spec["body"], variables) if spec.get("body") else None
        status, resp, _ = self.http(
            method, path, headers=self._auth_headers(),
            json_body=body if spec.get("body_type") != "form" else None,
            form_body=body if spec.get("body_type") == "form" else None)
        return status, resp

    def _info(self, resp, username=""):
        mapping = self.recipe.get("response") or {}
        def pick(key, *fallbacks):
            value = json_path(resp, mapping.get(key, ""))
            if value is None:
                for fb in fallbacks:
                    value = json_path(resp, fb)
                    if value is not None:
                        break
            return value
        return ServiceInfo(
            username=pick("username", "username", "data.username") or username,
            external_id=str(pick("external_id", "id", "uuid", "data.id") or ""),
            sub_url=self.abs_url(str(pick(
                "subscription_url", "subscription_url", "subscriptionUrl",
                "data.subscription_url") or "")),
            used_bytes=int(pick("used_traffic", "used_traffic",
                                "usedTrafficBytes", "data.used_traffic") or 0),
            limit_bytes=int(pick("data_limit", "data_limit",
                                 "trafficLimitBytes", "data.data_limit") or 0),
            expire_ts=parse_expire(pick("expire", "expire", "expireAt",
                                        "expire_date", "data.expire")),
            status=_status(pick("status", "status", "data.status")),
            raw=resp if isinstance(resp, dict) else {})

    def test_connection(self):
        try:
            if (self.recipe.get("endpoints") or {}).get("test"):
                status, _ = self._endpoint("test", self._variables())
                return (200 <= status < 300), f"HTTP {status}"
            self.get_service("__healthcheck_nonexistent__")
            return True, "ok"
        except PanelError as e:
            return False, str(e)

    def create_service(self, username, gb, days, note=""):
        status, resp = self._endpoint(
            "create", self._variables(username, gb, days, note))
        if status not in (200, 201) or not isinstance(resp, (dict, list)):
            raise PanelError(f"custom panel create failed (HTTP {status}): {str(resp)[:200]}")
        return self._info(resp, username)

    def get_service(self, username, external_id=""):
        status, resp = self._endpoint(
            "get", self._variables(username, external_id=external_id))
        if status == 404:
            return None
        if status != 200 or not isinstance(resp, (dict, list)):
            raise PanelError(f"custom panel get failed (HTTP {status})")
        return self._info(resp, username)

    def modify_service(self, username, external_id="", data_limit_bytes=None,
                       expire_ts=None, enable=True):
        status, resp = self._endpoint("modify", self._variables(
            username, data_limit_bytes=data_limit_bytes, expire_ts=expire_ts,
            enable=enable, external_id=external_id))
        if status not in (200, 201) or not isinstance(resp, (dict, list)):
            raise PanelError(f"custom panel modify failed (HTTP {status}): {str(resp)[:200]}")
        info = self._info(resp, username)
        if not info.sub_url:
            existing = self.get_service(username, external_id)
            if existing:
                return existing
        return info

    def delete_service(self, username, external_id=""):
        if not (self.recipe.get("endpoints") or {}).get("delete"):
            return self.modify_service(username, external_id, enable=False)
        status, _ = self._endpoint(
            "delete", self._variables(username, external_id=external_id))
        if status not in (200, 204, 404):
            raise PanelError(f"custom panel delete failed (HTTP {status})")
        return True

    def reset_usage(self, username, external_id=""):
        if not (self.recipe.get("endpoints") or {}).get("reset"):
            raise PanelError("custom recipe has no 'reset' endpoint")
        status, resp = self._endpoint(
            "reset", self._variables(username, external_id=external_id))
        if status != 200:
            raise PanelError(f"custom panel reset failed (HTTP {status})")
        return self.get_service(username, external_id)


# Panels whose public API is not documented well enough to hard-code
# honestly are served through the custom-recipe driver with a shipped
# example recipe (examples/*.json) the admin adapts to their panel.
    def revoke_sub_url(self, username, external_id=""):
        if not (self.recipe.get("endpoints") or {}).get("revoke"):
            raise PanelError("custom recipe has no 'revoke' endpoint")
        status, resp = self._endpoint(
            "revoke", self._variables(username, external_id=external_id))
        if status not in (200, 201):
            raise PanelError(f"custom panel revoke failed (HTTP {status})")
        info = self._info(resp, username) if isinstance(resp, (dict, list)) \
            else None
        return info if info and info.sub_url else \
            self.get_service(username, external_id)

    def modify_devices(self, username, external_id="", devices=1):
        if not (self.recipe.get("endpoints") or {}).get("devices"):
            raise PanelError("custom recipe has no 'devices' endpoint")
        variables = self._variables(username, external_id=external_id)
        variables["devices"] = int(devices)
        status, _ = self._endpoint("devices", variables)
        if status not in (200, 201):
            raise PanelError(f"custom panel devices failed (HTTP {status})")
        return True


RECIPE_PANEL_TYPES = {"rebecca", "guard", "guardcore", "hmpanel",
                      "nx-panel", "nxpanel", "s-ui", "sui", "jovadpanel",
                      "jovad"}


class ManualStockDriver(BaseDriver):
    """Manual inventory: provisioning is handled from DB stock by the
    bot core; this driver only satisfies the interface."""
    type = "manual"

    def test_connection(self):
        return True, "manual stock"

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
    "custom": "پنل سفارشی (دستور JSON)",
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
