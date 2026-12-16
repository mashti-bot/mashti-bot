#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# مشتی بات (MashtiBot) — free software under GPL-3.0. See LICENSE.
"""
Phase-2 web layer for MashtiBot: Telegram Mini App + web admin +
payment-gateway callbacks.

DISABLED BY DEFAULT: bot.py never starts this. It is a separate,
opt-in process that only makes sense behind a public HTTPS domain
(Telegram Mini Apps and gateway callbacks both require HTTPS):

    python3 webapp.py --host 127.0.0.1 --port 8080

Put an HTTPS reverse proxy (Caddy/nginx/Cloudflare Tunnel) in front
of it, point the bot's Mini App button (BotFather /setmenubutton or
a web_app keyboard button) at https://your-domain/ and gateway
callback URLs at https://your-domain/callback/<gateway>.

Environment (same .env as the bot, plus):
    WEB_ADMIN_PASSWORD   enables the web admin login (unset = admin
                         login disabled entirely; no default password)
    WEB_SESSION_SECRET   optional; if unset a random secret is
                         generated once and stored in DB meta
    WEB_COOKIE_SECURE=1  force the Secure flag on the session cookie
                         (also set automatically when the proxy sends
                         X-Forwarded-Proto: https)
    WEB_INITDATA_MAX_AGE seconds an initData payload stays valid
                         (default 86400)

Python 3 standard library only. Business logic is reused from
bot.py (ShopBot.create_order / provision_order / plan_price /
stats / set_setting_validated / ...); this file is only transport,
auth and serialization. Secrets are never returned or logged:
settings/panel credentials are masked, request bodies and query
strings are not logged.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import bot as botmod

MAX_BODY_BYTES = 64 * 1024          # JSON request bodies
MAX_BROADCAST_CHARS = 4000
SESSION_COOKIE = "mashti_admin"
SESSION_TTL = 12 * 3600
LOGIN_MAX_FAILURES = 10             # per IP per LOGIN_WINDOW
LOGIN_WINDOW = 300
# Actor id recorded in the audit log for web-admin actions. Real
# Telegram admin ids are positive, so 0 unambiguously means "web".
WEB_ACTOR = 0

STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
    ".ico": "image/x-icon", ".woff2": "font/woff2",
}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status
        self.message = message


# ---------------------------------------------------------------------------
# Telegram Mini App initData validation
# ---------------------------------------------------------------------------

def validate_init_data(init_data, bot_token, max_age=86400, now=None):
    """Validate Telegram WebApp initData; return the parsed user dict.

    Implements the documented algorithm: data-check-string is every
    field except `hash`, sorted by key, "key=value" joined by "\\n";
    secret_key = HMAC_SHA256(key="WebAppData", msg=bot_token);
    expected = HMAC_SHA256(key=secret_key, msg=data-check-string).
    Raises ValueError on any problem (bad hash, stale auth_date,
    missing user). Never log `init_data` itself: it is a credential.
    """
    if not init_data or not bot_token:
        raise ValueError("missing initData or bot token")
    pairs = urllib.parse.parse_qsl(init_data, keep_blank_values=True)
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate field")
        data[key] = value
    received = data.pop("hash", "")
    if not received:
        raise ValueError("missing hash")
    check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(),
                          hashlib.sha256).digest()
    expected = hmac.new(secret_key, check_string.encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        raise ValueError("bad hash")
    now = int(time.time()) if now is None else int(now)
    try:
        auth_date = int(data.get("auth_date", ""))
    except ValueError:
        raise ValueError("bad auth_date") from None
    if auth_date > now + 300:               # clock-skew allowance
        raise ValueError("auth_date in the future")
    if max_age and now - auth_date > int(max_age):
        raise ValueError("initData expired")
    try:
        user = json.loads(data.get("user", ""))
    except ValueError:
        raise ValueError("bad user") from None
    if not isinstance(user, dict) or not str(user.get("id", "")).isdigit():
        raise ValueError("bad user")
    user["id"] = int(user["id"])
    return user


# ---------------------------------------------------------------------------
# Signed admin session cookie + CSRF token
# ---------------------------------------------------------------------------

def make_session(secret, ttl=SESSION_TTL, now=None):
    now = int(time.time()) if now is None else int(now)
    payload = f"v1.{now + int(ttl)}.{secrets.token_hex(16)}"
    sig = hmac.new(secret.encode(), payload.encode(),
                   hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_session(secret, value, now=None):
    if not secret or not value:
        return False
    parts = str(value).split(".")
    if len(parts) != 4 or parts[0] != "v1" or not parts[1].isdigit():
        return False
    payload = ".".join(parts[:3])
    expected = hmac.new(secret.encode(), payload.encode(),
                        hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, parts[3]):
        return False
    now = int(time.time()) if now is None else int(now)
    return int(parts[1]) > now


def csrf_token(secret, session_value):
    """CSRF token bound to the session; sent as X-CSRF-Token header
    on every admin POST (the cookie itself is HttpOnly)."""
    return hmac.new(secret.encode(),
                    ("csrf:" + str(session_value)).encode(),
                    hashlib.sha256).hexdigest()


# ---------------------------------------------------------------------------
# Serializers (explicit field lists: never dump a whole DB row, so
# state_data / credentials / receipt file ids cannot leak)
# ---------------------------------------------------------------------------

def _row_get(row, key, default=None):
    try:
        return row[key]
    except (KeyError, IndexError):
        return default


def user_public(user):
    return {
        "tg_id": user["tg_id"], "username": user["username"] or "",
        "first_name": user["first_name"] or "",
        "wallet": int(user["wallet"] or 0),
        "discount_percent": int(user["discount_percent"] or 0),
        "is_agent": bool(user["is_agent"]),
        "banned": bool(_row_get(user, "banned", 0)),
        "created_at": user["created_at"],
    }


def service_public(service):
    return {
        "id": service["id"], "panel_username": service["panel_username"],
        "plan_id": service["plan_id"], "sub_url": service["sub_url"] or "",
        "gb": service["gb"], "days": service["days"],
        "price": service["price"], "is_test": bool(service["is_test"]),
        "status": _row_get(service, "status", "active") or "active",
        "kind": _row_get(service, "kind", "metered") or "metered",
        "devices": _row_get(service, "devices", 1) or 1,
        "expires_at": _row_get(service, "expires_at"),
        "created_at": service["created_at"],
    }


def order_public(order):
    return {
        "id": order["id"], "tg_id": order["tg_id"], "kind": order["kind"],
        "plan_id": order["plan_id"], "service_id": order["service_id"],
        "amount": int(order["amount"] or 0), "gb": order["gb"],
        "days": order["days"], "status": order["status"],
        "paid_via": order["paid_via"] or "",
        "card_last4": order["card_last4"] or "",
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


def plan_public(plan, price=None):
    return {
        "id": plan["id"], "name": plan["name"], "gb": plan["gb"],
        "days": plan["days"], "price": int(plan["price"]),
        "price_for_you": int(price) if price is not None else int(plan["price"]),
        "price_usd": plan["price_usd"],
        "category": _row_get(plan, "category", "عمومی") or "عمومی",
        "panel_id": _row_get(plan, "panel_id", 1),
        "kind": _row_get(plan, "kind", "metered") or "metered",
        "devices": _row_get(plan, "devices", 1) or 1,
        "active": bool(plan["active"]), "sort": plan["sort"],
    }


# ---------------------------------------------------------------------------
# Application
# ---------------------------------------------------------------------------

class WebApp:
    """Holds the shared ShopBot/DB and implements every endpoint.

    A single lock serializes all DB/shop work: the bot's SQLite
    connection is shared (check_same_thread=False) and shop
    operations are short; correctness beats web concurrency here.
    The cron bot process uses its own connection to the same DB
    file (WAL), exactly as multiple cron cycles already do.
    """

    def __init__(self, shop, web_dir=None, admin_password=None,
                 session_secret=None, gateways_module="auto",
                 init_data_max_age=None):
        self.shop = shop
        self.db = shop.db
        self.cfg = shop.cfg
        self.web_dir = Path(web_dir) if web_dir else \
            Path(__file__).resolve().parent / "web"
        self.admin_password = (os.environ.get("WEB_ADMIN_PASSWORD", "")
                               if admin_password is None
                               else admin_password)
        if session_secret is None:
            session_secret = os.environ.get("WEB_SESSION_SECRET", "")
        if not session_secret:
            session_secret = self.db.meta_get("web_session_secret", "")
            if not session_secret:
                session_secret = secrets.token_hex(32)
                self.db.meta_set("web_session_secret", session_secret)
        self.session_secret = session_secret
        if init_data_max_age is None:
            try:
                init_data_max_age = int(
                    os.environ.get("WEB_INITDATA_MAX_AGE", "86400"))
            except ValueError:
                init_data_max_age = 86400
        self.init_data_max_age = init_data_max_age
        if gateways_module == "auto":
            try:
                import gateways as gateways_module  # phase-2, optional
            except ImportError:
                gateways_module = None
        self.gateways = gateways_module
        self.lock = threading.RLock()
        self._login_failures = {}   # ip -> [timestamps]
        self._sms_hits = {}         # ip -> [timestamps] (webhook)

    # -- auth helpers -----------------------------------------------------

    def bot_token(self):
        """Owner-rotated token (DB) wins over .env, same as bot.py."""
        override = self.db.setting("bot_token_override")
        if override and botmod.valid_bot_token(override):
            return override
        return self.cfg.bot_token or os.environ.get("TELEGRAM_BOT_TOKEN", "")

    def authenticate_mini(self, headers):
        init_data = headers.get("X-Telegram-Init-Data", "")
        if not init_data:
            auth = headers.get("Authorization", "")
            if auth.lower().startswith("tma "):
                init_data = auth[4:].strip()
        try:
            tg_user = validate_init_data(
                init_data, self.bot_token(),
                max_age=self.init_data_max_age)
        except ValueError:
            raise ApiError(401, "احراز هویت تلگرام نامعتبر یا منقضی است.") \
                from None
        user = self.db.ensure_user(
            tg_user["id"], username=tg_user.get("username", "") or "",
            first_name=tg_user.get("first_name", "") or "")
        return user

    def _check_customer(self, user):
        if _row_get(user, "banned", 0) and not self.shop.is_admin(user["tg_id"]):
            raise ApiError(403, "حساب شما مسدود است.")
        if self.db.setting("maintenance_mode") == "1" and \
                not self.shop.is_admin(user["tg_id"]):
            raise ApiError(503, "فروشگاه موقتاً در حالت تعمیر است.")

    # -- mini app API -------------------------------------------------------

    def api_me(self, user):
        services = self.db.all(
            "SELECT * FROM services WHERE tg_id=? ORDER BY id DESC",
            (user["tg_id"],))
        return {
            "brand": self.shop.brand(),
            "user": user_public(user),
            "wallet": int(user["wallet"] or 0),
            "is_admin": self.shop.is_admin(user["tg_id"]),
            "maintenance": self.db.setting("maintenance_mode") == "1",
            "services": [service_public(s) for s in services],
            "topup_presets": [int(x) for x in self.db.setting(
                "wallet_topup_presets", "50000,100000,200000").split(",")
                if x.strip().isdigit()],
            "wallet_min_charge": int(self.db.setting(
                "wallet_min_charge", "10000") or 0),
            "wallet_max_charge": int(self.db.setting(
                "wallet_max_charge", "0") or 0),
        }

    def api_plans(self, user):
        plans = self.db.all(
            "SELECT * FROM plans WHERE active=1 ORDER BY sort, price, id")
        return {"plans": [plan_public(p, self.shop.plan_price(user, p))
                          for p in plans]}

    def api_buy(self, user, body):
        """Wallet purchase (default) or card-to-card order.

        Wallet path mirrors ShopBot.checkout_wallet's atomic
        deduction + refund-on-failure, but without touching the
        user's in-bot conversation state (checkout_wallet is driven
        by a chat nonce); provisioning itself is ShopBot's.
        """
        self._check_customer(user)
        plan_id = body.get("plan_id")
        if not str(plan_id).isdigit():
            raise ApiError(400, "plan_id معتبر نیست.")
        plan = self.db.one("SELECT * FROM plans WHERE id=? AND active=1",
                           (int(plan_id),))
        if not plan:
            raise ApiError(404, "این پلن فعال نیست.")
        if not self.shop.panel_healthy(plan["panel_id"]):
            raise ApiError(503, "این سرویس موقتاً در دسترس نیست.")
        price = self.shop.plan_price(user, plan)
        method = str(body.get("method", "wallet")).lower()
        if method == "card":
            order = self.shop.create_order(
                user["tg_id"], "buy", price, plan=plan,
                panel_id=plan["panel_id"], paid_via="card")
            return {"order": order_public(order), "card": self._card_info(),
                    "next": "receipt"}
        if method != "wallet":
            raise ApiError(400, "method باید wallet یا card باشد.")
        cur = self.db.conn.execute(
            "UPDATE users SET wallet=wallet-? WHERE tg_id=? AND wallet>=?",
            (price, user["tg_id"], price))
        self.db.conn.commit()
        if cur.rowcount != 1:
            raise ApiError(402, "موجودی کیف پول کافی نیست.")
        order = self.shop.create_order(
            user["tg_id"], "buy", price, plan=plan,
            panel_id=plan["panel_id"], paid_via="wallet")
        self.db.run(
            "INSERT INTO wallet_txns(tg_id,amount,reason,order_id,created_at)"
            " VALUES(?,?,?,?,?)",
            (user["tg_id"], -price, "خرید از کیف پول (مینی‌اپ)",
             order["id"], botmod.now_ts()))
        ok, msg = self.shop.provision_order(order["id"])
        if not ok:
            self.shop.wallet_change(user["tg_id"], price,
                                    "بازگشت وجه سفارش ناموفق",
                                    order_id=order["id"])
            raise ApiError(502, "تحویل سرویس ناموفق بود و مبلغ به "
                                "کیف پول شما برگشت.")
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        service = self.db.one("SELECT * FROM services WHERE order_id=?",
                              (order["id"],))
        fresh = self.db.one("SELECT * FROM users WHERE tg_id=?",
                            (user["tg_id"],))
        return {"order": order_public(order),
                "service": service_public(service) if service else None,
                "wallet": int(fresh["wallet"] or 0), "message": msg}

    def _card_info(self):
        number, name = self.shop.next_card()
        if not number:
            raise ApiError(503, "شماره کارت هنوز توسط مدیریت تنظیم نشده است.")
        return {"number": number, "name": name}

    def api_topup_request(self, user, body):
        self._check_customer(user)
        amount = body.get("amount")
        if not isinstance(amount, int) or isinstance(amount, bool):
            raise ApiError(400, "amount باید عدد صحیح (تومان) باشد.")
        minimum = int(self.db.setting("wallet_min_charge", "10000") or 0)
        maximum = int(self.db.setting("wallet_max_charge", "0") or 0)
        if amount < minimum:
            raise ApiError(400, f"حداقل مبلغ شارژ {botmod.fmt_toman(minimum)} است.")
        if maximum and amount > maximum:
            raise ApiError(400, f"حداکثر مبلغ شارژ {botmod.fmt_toman(maximum)} است.")
        card = self._card_info()
        order = self.shop.create_order(user["tg_id"], "wallet_topup",
                                       amount, paid_via="card")
        return {"order": order_public(order), "card": card, "next": "receipt"}

    def api_submit_receipt(self, user, order_id, body):
        """Attach the payer's card last-4 and queue for admin review
        (the web equivalent of the bot's last4+photo flow; no photo
        upload in v1 of the web layer — admin verifies by last4)."""
        last4 = re.sub(r"\D", "", str(body.get("card_last4", "")))
        if len(last4) != 4:
            raise ApiError(400, "۴ رقم آخر کارت را بفرستید.")
        cur = self.db.conn.execute(
            "UPDATE orders SET card_last4=?, status='pending_review',"
            " updated_at=? WHERE id=? AND tg_id=? AND status='awaiting_receipt'",
            (last4, botmod.now_ts(), order_id, user["tg_id"]))
        self.db.conn.commit()
        if cur.rowcount != 1:
            raise ApiError(409, "این سفارش در انتظار رسید نیست.")
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        self.shop.alert_admins(
            f"🧾 رسید جدید (مینی‌اپ) — سفارش #{order['id']}\n"
            f"کاربر: {user['tg_id']} | نوع: {order['kind']} | "
            f"مبلغ: {botmod.fmt_toman(order['amount'])}\n"
            f"۴ رقم آخر کارت: {last4}")
        return {"order": order_public(order)}

    def api_orders(self, user, limit=50):
        orders = self.db.all(
            "SELECT * FROM orders WHERE tg_id=? ORDER BY id DESC LIMIT ?",
            (user["tg_id"], max(1, min(int(limit or 50), 200))))
        return {"orders": [order_public(o) for o in orders]}

    # -- web admin ----------------------------------------------------------

    def admin_login(self, body, ip):
        if not self.admin_password:
            raise ApiError(503, "ورود وب مدیریت غیرفعال است "
                                "(WEB_ADMIN_PASSWORD تنظیم نشده).")
        now = time.time()
        failures = [t for t in self._login_failures.get(ip, [])
                    if now - t < LOGIN_WINDOW]
        self._login_failures[ip] = failures
        if len(failures) >= LOGIN_MAX_FAILURES:
            raise ApiError(429, "تلاش‌های ناموفق زیاد است؛ کمی بعد تلاش کنید.")
        supplied = str(body.get("password", ""))
        if not hmac.compare_digest(supplied, self.admin_password):
            failures.append(now)
            raise ApiError(401, "رمز عبور اشتباه است.")
        self._login_failures.pop(ip, None)
        session = make_session(self.session_secret)
        return session, {"ok": True,
                         "csrf_token": csrf_token(self.session_secret, session)}

    def admin_stats(self):
        stats = self.shop.stats()
        stats["wallet_total"] = self.db.one(
            "SELECT COALESCE(SUM(wallet),0) c FROM users")["c"]
        stats["awaiting_receipt"] = self.db.one(
            "SELECT COUNT(*) c FROM orders WHERE status='awaiting_receipt'")["c"]
        stats["provision_failed"] = self.db.one(
            "SELECT COUNT(*) c FROM orders WHERE status='provision_failed'")["c"]
        stats["brand"] = self.shop.brand()
        return stats

    def admin_users(self, query="", limit=50):
        limit = max(1, min(int(limit or 50), 200))
        if query:
            users = self.shop.search_users(query, limit=limit)
        else:
            users = self.db.all(
                "SELECT * FROM users ORDER BY created_at DESC LIMIT ?",
                (limit,))
        return {"users": [user_public(u) for u in users]}

    def admin_orders(self, status="", limit=100):
        limit = max(1, min(int(limit or 100), 500))
        if status:
            orders = self.db.all(
                "SELECT * FROM orders WHERE status=? ORDER BY id DESC LIMIT ?",
                (status, limit))
        else:
            orders = self.db.all(
                "SELECT * FROM orders ORDER BY id DESC LIMIT ?", (limit,))
        return {"orders": [order_public(o) for o in orders]}

    def admin_receipts(self):
        orders = self.db.all(
            "SELECT * FROM orders WHERE status IN "
            "('pending_review','provision_failed') ORDER BY id")
        out = []
        for order in orders:
            item = order_public(order)
            item["last_error"] = order["last_error"] or ""
            item["has_receipt_photo"] = bool(order["receipt_file_id"])
            out.append(item)
        return {"receipts": out}

    def admin_approve_receipt(self, order_id):
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not order:
            raise ApiError(404, "سفارش پیدا نشد.")
        if order["kind"] == "reserve" and order["status"] == "pending_review":
            self.db.run("UPDATE orders SET status='reserved' WHERE id=?",
                        (order_id,))
            self.db.audit(WEB_ACTOR, "reserve_approved", f"order={order_id}")
            self.shop.notify(order["tg_id"],
                             "✅ پرداخت رزرو تأیید شد؛ با پایان سرویس فعلی فعال می‌شود.")
            return {"ok": True, "message": "رزرو تأیید شد."}
        ok, msg = self.shop.provision_order(order_id, actor=WEB_ACTOR)
        return {"ok": ok, "message": msg}

    def admin_reject_receipt(self, order_id):
        cur = self.db.conn.execute(
            "UPDATE orders SET status='rejected', updated_at=? WHERE id=? "
            "AND status IN ('pending_review','awaiting_receipt',"
            "'provision_failed')", (botmod.now_ts(), order_id))
        self.db.conn.commit()
        if cur.rowcount != 1:
            raise ApiError(409, "این سفارش قابل رد کردن نیست.")
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        self.db.audit(WEB_ACTOR, "receipt_rejected", f"order={order_id}")
        self.shop.notify(order["tg_id"],
                         "❌ رسید شما تأیید نشد. برای پیگیری با پشتیبانی در تماس باشید.")
        return {"ok": True}

    def admin_plans(self):
        plans = self.db.all("SELECT * FROM plans ORDER BY sort, id")
        return {"plans": [plan_public(p) for p in plans]}

    def _validate_plan_body(self, body, existing=None):
        def pick(key, default=None):
            return body[key] if key in body else (
                existing[key] if existing is not None else default)
        name = str(pick("name", "") or "").strip()
        if not name or len(name) > 100:
            raise ApiError(400, "نام پلن معتبر نیست.")
        kind = str(pick("kind", "metered") or "metered").lower()
        if kind not in botmod.PLAN_KINDS:
            raise ApiError(400, "نوع پلن معتبر نیست.")
        try:
            gb = float(pick("gb", 0) or 0)
            days = int(pick("days"))
            price = int(pick("price"))
            devices = int(pick("devices", 1) or 1)
        except (TypeError, ValueError):
            raise ApiError(400, "حجم/مدت/قیمت باید عدد باشد.") from None
        if kind == "unlimited":
            gb = 0
        error = self.shop.validate_plan_values(
            kind, gb, days, price, devices, pick("panel_id", 1))
        if error:
            raise ApiError(400, error)
        price_usd = pick("price_usd")
        if price_usd in ("", None):
            price_usd = None
        else:
            try:
                price_usd = float(price_usd)
            except (TypeError, ValueError):
                raise ApiError(400, "قیمت دلاری معتبر نیست.") from None
            if price_usd < 0:
                raise ApiError(400, "قیمت دلاری نباید منفی باشد.")
        panel_id = pick("panel_id", 1)
        if not str(panel_id).isdigit() or not self.shop.panel_row(int(panel_id)):
            raise ApiError(400, "پنل انتخاب‌شده وجود ندارد.")
        category = str(pick("category", "عمومی") or "عمومی").strip()[:50]
        active = 1 if pick("active", 1) in (1, True, "1") else 0
        try:
            sort = int(pick("sort", 0) or 0)
        except (TypeError, ValueError):
            raise ApiError(400, "ترتیب نمایش باید عدد باشد.") from None
        return (name, gb, days, price, price_usd, category,
                int(panel_id), active, sort, kind, devices)

    def admin_create_plan(self, body):
        values = self._validate_plan_body(body)
        cur = self.db.run(
            "INSERT INTO plans(name,gb,days,price,price_usd,category,"
            "panel_id,active,sort,kind,devices) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?)", values)
        self.db.audit(WEB_ACTOR, "plan_created", f"plan={cur.lastrowid}")
        plan = self.db.one("SELECT * FROM plans WHERE id=?", (cur.lastrowid,))
        return {"plan": plan_public(plan)}

    def admin_update_plan(self, plan_id, body):
        existing = self.db.one("SELECT * FROM plans WHERE id=?", (plan_id,))
        if not existing:
            raise ApiError(404, "پلن پیدا نشد.")
        values = self._validate_plan_body(body, existing)
        self.db.run(
            "UPDATE plans SET name=?,gb=?,days=?,price=?,price_usd=?,"
            "category=?,panel_id=?,active=?,sort=?,kind=?,devices=? "
            "WHERE id=?",
            (*values, plan_id))
        self.db.audit(WEB_ACTOR, "plan_updated", f"plan={plan_id}")
        plan = self.db.one("SELECT * FROM plans WHERE id=?", (plan_id,))
        return {"plan": plan_public(plan)}

    def admin_delete_plan(self, plan_id):
        cur = self.db.run("DELETE FROM plans WHERE id=?", (plan_id,))
        if cur.rowcount != 1:
            raise ApiError(404, "پلن پیدا نشد.")
        self.db.audit(WEB_ACTOR, "plan_deleted", f"plan={plan_id}")
        return {"ok": True}

    def admin_settings(self):
        groups = []
        for group_key, group_label in botmod.SETTING_GROUPS:
            items = []
            for key, (label, group, kind) in botmod.SETTING_DEFS.items():
                if group != group_key:
                    continue
                value = self.db.setting(key, botmod.DEFAULT_SETTINGS.get(key, ""))
                secret = key in botmod.SECRET_SETTING_KEYS
                items.append({
                    "key": key, "label": label, "kind": kind,
                    "secret": secret,
                    "value": botmod.mask_secret(value) if secret else value,
                    "is_set": bool(value),
                })
            if items:
                groups.append({"key": group_key, "label": group_label,
                               "settings": items})
        return {"groups": groups}

    def admin_set_setting(self, body):
        key = str(body.get("key", ""))
        if key not in botmod.SETTING_DEFS:
            raise ApiError(400, "تنظیم ناشناخته است.")
        ok, msg = self.shop.set_setting_validated(
            WEB_ACTOR, key, body.get("value", ""))
        if not ok:
            raise ApiError(400, msg)
        return {"ok": True, "message": msg}

    def admin_panels(self):
        panels = []
        for panel in self.db.all("SELECT * FROM panels ORDER BY id"):
            panels.append({
                "id": panel["id"], "name": panel["name"],
                "type": panel["type"], "base_url": panel["base_url"] or "",
                "active": bool(panel["active"]),
                "allow_lan": bool(panel["allow_lan"]),
                "last_health": panel["last_health"],
                "last_health_ok": (None if panel["last_health_ok"] is None
                                   else bool(panel["last_health_ok"])),
                "username": _row_get(panel, "username", "") or "",
                "password": botmod.mask_secret(_row_get(panel, "password", "")),
                "token": botmod.mask_secret(_row_get(panel, "token", "")),
                "api_key": botmod.mask_secret(_row_get(panel, "api_key", "")),
                # options/recipe are intentionally not returned: a
                # custom recipe may embed credential headers.
            })
        return {"panels": panels}

    def admin_broadcast(self, body):
        text = str(body.get("text", "")).strip()
        if not text:
            raise ApiError(400, "متن پیام خالی است.")
        if len(text) > MAX_BROADCAST_CHARS:
            raise ApiError(400, "متن پیام بیش از حد طولانی است.")
        segment = str(body.get("segment", "all"))
        where = "banned=0" + (" AND is_agent=1" if segment == "agents" else "")
        sent = failed = 0
        for row in self.db.all(f"SELECT tg_id FROM users WHERE {where}"):
            try:
                self.shop.tg.send_message(row["tg_id"], botmod.esc(text))
                sent += 1
            except Exception:
                failed += 1
        self.db.audit(WEB_ACTOR, "broadcast", f"sent={sent} failed={failed}")
        return {"ok": True, "sent": sent, "failed": failed}

    # -- payment gateway callbacks -------------------------------------------

    def sms_webhook(self, headers, params, ip="?"):
        """POST /sms-webhook (v3.6.0): an SMS-forwarder app on the
        phone with the bank SIM posts the deposit SMS here.
        Auth: X-SMS-Secret header, Authorization: Bearer, or
        ?secret= / body secret — constant-time compared with the
        admin-panel secret (SMS_WEBHOOK_SECRET .env fallback).
        Body JSON or form: from/sender + text/body/message.
        Always answers ok:true for authenticated posts (even
        unparsed/no-match) so forwarders do not retry-storm;
        idempotency lives in ShopBot.process_bank_sms."""
        expected = self.shop.sms_webhook_secret()
        supplied = (headers.get("X-SMS-Secret", "")
                    or headers.get("x-sms-secret", ""))
        if not supplied:
            auth = headers.get("Authorization", "")
            if auth.lower().startswith("bearer "):
                supplied = auth[7:].strip()
        if not supplied:
            supplied = str(params.get("secret", "") or "")
        if not expected or not supplied or not hmac.compare_digest(
                str(supplied), str(expected)):
            raise ApiError(401, "unauthorized")
        now = time.time()
        hits = [t for t in self._sms_hits.get(ip, [])
                if now - t < 60]
        if len(hits) >= 30:
            raise ApiError(429, "rate limited")
        hits.append(now)
        self._sms_hits[ip] = hits
        text = ""
        for key in ("text", "body", "message", "sms", "content"):
            if params.get(key):
                text = str(params[key])
                break
        sender = ""
        for key in ("from", "sender", "address", "number"):
            if params.get(key):
                sender = str(params[key])
                break
        if not text or len(text) > 4000:
            return {"ok": True, "status": "ignored"}
        result = self.shop.process_bank_sms(
            text, sender=sender, source="webhook")
        return {"ok": True, "status": result["status"],
                "order_id": result.get("order_id")}

    def gateway_callback(self, name, params):
        """Verify a gateway callback and provision idempotently.

        Expected gateways.py interface (either form):
          verify_callback(name, params, shop) -> (ok, order_id, msg)
              or {"ok"/"verified": bool, "order_id": int, ...}
          get_gateway(name, shop) -> object with
              verify_payment(authority, order) -> bool
              (order id / authority are read from the callback params)
        Without gateways.py (or a handler for this gateway): 501.
        Verification MUST be server-to-server inside gateways.py;
        callback params alone are never trusted here.
        """
        if self.gateways is None:
            raise ApiError(501, "درگاه پرداخت هنوز پیکربندی نشده است.")
        ok, order_id = self._verify_with_gateway(name, params)
        if order_id is None:
            raise ApiError(400, "شناسه سفارش در کال‌بک نیست.")
        order = self.db.one("SELECT * FROM orders WHERE id=?", (order_id,))
        if not order:
            raise ApiError(404, "سفارش پیدا نشد.")
        if not ok:
            return {"ok": False, "verified": False, "order_id": order_id}
        if order["status"] == "completed":
            return {"ok": True, "verified": True, "order_id": order_id,
                    "already_completed": True}
        if order["status"] in ("awaiting_receipt", "pending_review"):
            # provision_order claims from pending_review onwards.
            self.db.run(
                "UPDATE orders SET status='pending_review', paid_via=?,"
                " updated_at=? WHERE id=? AND status IN "
                "('awaiting_receipt','pending_review')",
                (name, botmod.now_ts(), order_id))
        provisioned, msg = self.shop.provision_order(order_id,
                                                     actor=WEB_ACTOR)
        return {"ok": True, "verified": True, "order_id": order_id,
                "provisioned": provisioned, "message": msg}

    def _verify_with_gateway(self, name, params):
        verify_callback = getattr(self.gateways, "verify_callback", None)
        if callable(verify_callback):
            result = verify_callback(name, params, self.shop)
            if isinstance(result, dict):
                ok = bool(result.get("ok", result.get("verified")))
                order_id = result.get("order_id")
            elif isinstance(result, (tuple, list)) and len(result) >= 2:
                ok, order_id = bool(result[0]), result[1]
            else:
                raise ApiError(501, "پاسخ درگاه قابل فهم نیست.")
            return ok, int(order_id) if str(order_id).isdigit() else None
        get_gateway = getattr(self.gateways, "get_gateway", None)
        if callable(get_gateway):
            gateway = get_gateway(name, self.shop)
            if gateway is None:
                raise ApiError(501, "این درگاه پیکربندی نشده است.")
            raw_order = (params.get("order_id") or params.get("order")
                         or params.get("id") or "")
            if not str(raw_order).isdigit():
                return False, None
            order = self.db.one("SELECT * FROM orders WHERE id=?",
                                (int(raw_order),))
            if not order:
                return False, int(raw_order)
            authority = (params.get("Authority") or params.get("authority")
                         or params.get("trackId") or params.get("token")
                         or params.get("trans_id") or "")
            return bool(gateway.verify_payment(authority, order)), int(raw_order)
        raise ApiError(501, "درگاه پرداخت هنوز پیکربندی نشده است.")

    # -- static files ---------------------------------------------------------

    def static_file(self, url_path):
        """Resolve a path inside web/ or raise ApiError. Traversal,
        dotfiles and unknown extensions are refused."""
        rel = urllib.parse.unquote(url_path).lstrip("/")
        if rel in ("", "index.html"):
            rel = "index.html"
        elif rel == "admin":
            rel = "admin.html"
        elif rel.startswith("static/"):
            rel = rel[len("static/"):]
        if not rel or "\\" in rel or "\x00" in rel:
            raise ApiError(404, "پیدا نشد.")
        parts = Path(rel).parts
        if any(p.startswith(".") for p in parts):
            raise ApiError(404, "پیدا نشد.")
        root = self.web_dir.resolve()
        target = (root / rel).resolve()
        if root != target and root not in target.parents:
            raise ApiError(404, "پیدا نشد.")
        if target.suffix.lower() not in STATIC_TYPES or not target.is_file():
            raise ApiError(404, "پیدا نشد.")
        return target, STATIC_TYPES[target.suffix.lower()]


# ---------------------------------------------------------------------------
# HTTP transport
# ---------------------------------------------------------------------------

def make_handler(app: WebApp):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MashtiBotWeb/1.2"
        protocol_version = "HTTP/1.1"

        # Never log query strings (callback authorities live there)
        # and never log headers/bodies (initData, passwords). The
        # default request logging is disabled; _send logs one
        # sanitized line per response instead.
        def log_message(self, fmt, *args):
            pass

        # -- plumbing ---------------------------------------------------
        def _send(self, status, body, content_type, extra_headers=None):
            path = urllib.parse.urlsplit(self.path).path
            sys.stderr.write(f"{self.command} {path} {status}\n")
            data = body if isinstance(body, bytes) else body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'self'; script-src 'self' https://telegram.org "
                "'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
                "img-src 'self' data:; connect-src 'self'; "
                "frame-ancestors 'self' https://web.telegram.org "
                "https://*.telegram.org; base-uri 'none'; "
                "form-action 'self'")
            for key, value in (extra_headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _json(self, status, payload, extra_headers=None):
            headers = {"Cache-Control": "no-store"}
            headers.update(extra_headers or {})
            self._send(status, json.dumps(payload, ensure_ascii=False),
                       "application/json; charset=utf-8", headers)

        def _read_body(self):
            length = self.headers.get("Content-Length")
            if length is None:
                return b""
            try:
                length = int(length)
            except ValueError:
                raise ApiError(400, "Content-Length نامعتبر است.") from None
            if length < 0 or length > MAX_BODY_BYTES:
                raise ApiError(413, "بدنه درخواست بیش از حد بزرگ است.")
            return self.rfile.read(length) if length else b""

        def _json_body(self):
            content_type = (self.headers.get("Content-Type") or "") \
                .split(";")[0].strip().lower()
            if content_type != "application/json":
                raise ApiError(415, "فقط JSON پذیرفته می‌شود.")
            raw = self._read_body()
            if not raw:
                return {}
            try:
                body = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise ApiError(400, "JSON نامعتبر است.") from None
            if not isinstance(body, dict):
                raise ApiError(400, "بدنه باید یک شیء JSON باشد.")
            return body

        def _session_value(self):
            cookie = self.headers.get("Cookie", "")
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == SESSION_COOKIE:
                    return urllib.parse.unquote(value)
            return ""

        def _require_admin(self, csrf=False):
            session = self._session_value()
            if not verify_session(app.session_secret, session):
                raise ApiError(401, "ابتدا وارد پنل مدیریت شوید.")
            if csrf:
                supplied = self.headers.get("X-CSRF-Token", "")
                expected = csrf_token(app.session_secret, session)
                if not hmac.compare_digest(supplied, expected):
                    raise ApiError(403, "توکن CSRF نامعتبر است.")
            return session

        def _cookie_header(self, value, max_age):
            secure = os.environ.get("WEB_COOKIE_SECURE") == "1" or \
                self.headers.get("X-Forwarded-Proto", "").lower() == "https"
            parts = [f"{SESSION_COOKIE}={urllib.parse.quote(value)}",
                     "Path=/", "HttpOnly", "SameSite=Lax",
                     f"Max-Age={max_age}"]
            if secure:
                parts.append("Secure")
            return "; ".join(parts)

        # -- routing ------------------------------------------------------
        def do_GET(self):
            self._dispatch("GET")

        def do_POST(self):
            self._dispatch("POST")

        def do_DELETE(self):
            self._dispatch("DELETE")

        def do_HEAD(self):
            self._dispatch("GET")

        def _dispatch(self, method):
            try:
                with app.lock:
                    self._route(method)
            except ApiError as e:
                self._json(e.status, {"ok": False, "error": e.message})
            except BrokenPipeError:
                pass
            except Exception:
                # No details (and no request data) in the response.
                self._json(500, {"ok": False, "error": "خطای داخلی سرور."})

        def _route(self, method):
            split = urllib.parse.urlsplit(self.path)
            path = split.path.rstrip("/") or "/"
            query = {k: v[0] for k, v in
                     urllib.parse.parse_qs(split.query).items()}

            if path == "/sms-webhook" or \
                    path.startswith("/sms-webhook/"):
                if method != "POST":
                    raise ApiError(405, "روش مجاز نیست.")
                params = dict(query)
                if len(path) > len("/sms-webhook/"):
                    # path-secret form: /sms-webhook/<secret>
                    params.setdefault(
                        "secret",
                        urllib.parse.unquote(
                            path[len("/sms-webhook/"):]))
                raw = self._read_body()
                if len(raw) > 16384:
                    raise ApiError(413, "بدنه بیش از حد بزرگ است.")
                content_type = (self.headers.get("Content-Type")
                                or "").split(";")[0].strip().lower()
                if raw and content_type == "application/json":
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        raise ApiError(400, "بدنه نامعتبر است.") \
                            from None
                    if isinstance(body, dict):
                        params.update(body)
                elif raw:
                    params.update({k: v[0] for k, v in urllib.parse
                                   .parse_qs(raw.decode(
                                       "utf-8", "replace")).items()})
                ip = self.client_address[0] \
                    if self.client_address else "?"
                return self._json(200, app.sms_webhook(
                    self.headers, params, ip))

            if path.startswith("/callback/"):
                name = path[len("/callback/"):]
                if not re.fullmatch(r"[a-z0-9_-]{1,40}", name):
                    raise ApiError(404, "پیدا نشد.")
                params = dict(query)
                if method == "POST":
                    raw = self._read_body()
                    content_type = (self.headers.get("Content-Type") or "") \
                        .split(";")[0].strip().lower()
                    if raw and content_type == "application/json":
                        try:
                            params.update(json.loads(raw.decode("utf-8")))
                        except (ValueError, UnicodeDecodeError):
                            raise ApiError(400, "بدنه نامعتبر است.") from None
                    elif raw:
                        params.update({k: v[0] for k, v in urllib.parse
                                       .parse_qs(raw.decode("utf-8", "replace"))
                                       .items()})
                return self._json(200, app.gateway_callback(name, params))

            if path.startswith("/api/admin/"):
                return self._admin_route(method, path, query)
            if path.startswith("/api/"):
                return self._mini_route(method, path, query)
            if method != "GET":
                raise ApiError(405, "روش مجاز نیست.")
            target, content_type = app.static_file(path)
            self._send(200, target.read_bytes(), content_type,
                       {"Cache-Control": "no-cache"})

        def _mini_route(self, method, path, query):
            user = app.authenticate_mini(self.headers)
            if method == "GET" and path == "/api/me":
                return self._json(200, app.api_me(user))
            if method == "GET" and path == "/api/plans":
                return self._json(200, app.api_plans(user))
            if method == "GET" and path == "/api/orders":
                return self._json(200, app.api_orders(
                    user, query.get("limit", 50)))
            if method == "POST" and path == "/api/buy":
                return self._json(200, app.api_buy(user, self._json_body()))
            if method == "POST" and path == "/api/topup-request":
                return self._json(200, app.api_topup_request(
                    user, self._json_body()))
            match = re.fullmatch(r"/api/orders/(\d+)/receipt", path)
            if method == "POST" and match:
                return self._json(200, app.api_submit_receipt(
                    user, int(match.group(1)), self._json_body()))
            raise ApiError(404, "پیدا نشد.")

        def _admin_route(self, method, path, query):
            if method == "POST" and path == "/api/admin/login":
                ip = self.client_address[0] if self.client_address else "?"
                session, payload = app.admin_login(self._json_body(), ip)
                return self._json(200, payload, {
                    "Set-Cookie": self._cookie_header(session, SESSION_TTL)})
            if method == "GET" and path == "/api/admin/session":
                session = self._session_value()
                authed = verify_session(app.session_secret, session)
                return self._json(200, {
                    "authenticated": authed,
                    "csrf_token": csrf_token(app.session_secret, session)
                    if authed else "",
                    "admin_enabled": bool(app.admin_password)})
            # Everything below requires a session; POST/DELETE also CSRF.
            self._require_admin(csrf=method in ("POST", "DELETE"))
            if method == "POST" and path == "/api/admin/logout":
                self._json_body()
                return self._json(200, {"ok": True}, {
                    "Set-Cookie": self._cookie_header("", 0)})
            if method == "GET" and path == "/api/admin/stats":
                return self._json(200, app.admin_stats())
            if method == "GET" and path == "/api/admin/users":
                return self._json(200, app.admin_users(
                    query.get("q", ""), query.get("limit", 50)))
            if method == "GET" and path == "/api/admin/orders":
                return self._json(200, app.admin_orders(
                    query.get("status", ""), query.get("limit", 100)))
            if method == "GET" and path == "/api/admin/receipts":
                return self._json(200, app.admin_receipts())
            if method == "GET" and path == "/api/admin/plans":
                return self._json(200, app.admin_plans())
            if method == "POST" and path == "/api/admin/plans":
                return self._json(201, app.admin_create_plan(self._json_body()))
            if method == "GET" and path == "/api/admin/settings":
                return self._json(200, app.admin_settings())
            if method == "POST" and path == "/api/admin/settings":
                return self._json(200, app.admin_set_setting(self._json_body()))
            if method == "GET" and path == "/api/admin/panels":
                return self._json(200, app.admin_panels())
            if method == "POST" and path == "/api/admin/broadcast":
                return self._json(200, app.admin_broadcast(self._json_body()))
            match = re.fullmatch(r"/api/admin/receipts/(\d+)/(approve|reject)",
                                 path)
            if method == "POST" and match:
                self._json_body()
                order_id = int(match.group(1))
                if match.group(2) == "approve":
                    return self._json(200, app.admin_approve_receipt(order_id))
                return self._json(200, app.admin_reject_receipt(order_id))
            match = re.fullmatch(r"/api/admin/plans/(\d+)(/delete)?", path)
            if match and (method == "DELETE" or
                          (method == "POST" and match.group(2))):
                if method == "POST":
                    self._json_body()
                return self._json(200, app.admin_delete_plan(
                    int(match.group(1))))
            if method == "POST" and re.fullmatch(r"/api/admin/plans/\d+", path):
                return self._json(200, app.admin_update_plan(
                    int(path.rsplit("/", 1)[1]), self._json_body()))
            match = re.fullmatch(r"/api/admin/users/(\d+)/(wallet|ban)", path)
            if method == "POST" and match:
                tg_id, action = int(match.group(1)), match.group(2)
                body = self._json_body()
                if action == "wallet":
                    amount = body.get("amount")
                    if not isinstance(amount, int) or isinstance(amount, bool) \
                            or amount == 0:
                        raise ApiError(400, "amount باید عدد صحیح غیرصفر باشد.")
                    wallet = app.shop.admin_adjust_wallet(
                        WEB_ACTOR, tg_id, amount,
                        str(body.get("reason", ""))[:200])
                    return self._json(200, {"ok": True, "wallet": wallet})
                app.shop.admin_set_ban(WEB_ACTOR, tg_id,
                                       bool(body.get("banned")))
                return self._json(200, {"ok": True})
            raise ApiError(404, "پیدا نشد.")

    return Handler


def make_server(app, host="127.0.0.1", port=8080):
    return ThreadingHTTPServer((host, port), make_handler(app))


def build_app(env_path=".env", web_dir=None):
    botmod.load_dotenv(Path(env_path))
    cfg = botmod.Config.from_env()
    db = botmod.DB(cfg.db_path)
    botmod.migrate(db)
    override = db.setting("bot_token_override")
    if override and botmod.valid_bot_token(override):
        cfg.bot_token = override
    if not cfg.bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN تنظیم نشده است؛ "
                         "مینی‌اپ بدون توکن ربات کار نمی‌کند.")
    shop = botmod.ShopBot(db, botmod.Telegram(cfg.bot_token), cfg)
    return WebApp(shop, web_dir=web_dir)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="MashtiBot phase-2 web layer (mini app + web admin). "
                    "Run behind an HTTPS reverse proxy/domain.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--env", default=".env")
    parser.add_argument("--web-dir", default=None,
                        help="static frontend directory (default: ./web)")
    args = parser.parse_args(argv)
    app = build_app(args.env, args.web_dir)
    if args.host not in ("127.0.0.1", "localhost", "::1"):
        print("⚠️ روی آدرس عمومی گوش می‌دهید؛ حتماً پشت پروکسی HTTPS "
              "باشد و پورت مستقیم از اینترنت بسته شود.", file=sys.stderr)
    if not app.admin_password:
        print("ℹ️ WEB_ADMIN_PASSWORD تنظیم نشده؛ ورود وب مدیریت غیرفعال است.",
              file=sys.stderr)
    if app.gateways is None:
        print("ℹ️ gateways.py نیست؛ کال‌بک درگاه‌ها 501 برمی‌گردانند.",
              file=sys.stderr)
    server = make_server(app, args.host, args.port)
    print(f"MashtiBot web: http://{args.host}:{args.port} "
          "(mini app: / , web admin: /admin)")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
