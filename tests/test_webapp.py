"""Phase-2 web layer tests: initData auth, admin session/CSRF,
mini-app + admin APIs, gateway callback idempotency, static files.

Uses a temp DB and a fake Telegram client; no network, no real
credentials. The HTTP tests run the real stdlib server on an
ephemeral localhost port.
"""
import hashlib
import hmac
import http.client
import json
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.parse
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod
import webapp

TOKEN = "123456789:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-NO"
ADMIN_PASSWORD = "test-admin-password"
USER = 111


class FakeTG:
    def __init__(self):
        self.messages = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text))
        return {"message_id": len(self.messages)}


def make_init_data(user_id=USER, token=TOKEN, auth_date=None, **extra):
    fields = {
        "auth_date": str(auth_date if auth_date is not None else int(time.time())),
        "query_id": "AAEtest",
        "user": json.dumps({"id": user_id, "first_name": "Test",
                            "username": "tester"}),
    }
    fields.update(extra)
    check = "\n".join(f"{k}={fields[k]}" for k in sorted(fields))
    secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    fields["hash"] = hmac.new(secret, check.encode(),
                              hashlib.sha256).hexdigest()
    return urllib.parse.urlencode(fields)


class InitDataTests(unittest.TestCase):
    def test_valid(self):
        user = webapp.validate_init_data(make_init_data(), TOKEN)
        self.assertEqual(user["id"], USER)
        self.assertEqual(user["username"], "tester")

    def test_bad_hash_and_wrong_token(self):
        with self.assertRaises(ValueError):
            webapp.validate_init_data(make_init_data(), TOKEN + "x")
        tampered = make_init_data().replace("tester", "hacker")
        with self.assertRaises(ValueError):
            webapp.validate_init_data(tampered, TOKEN)

    def test_expired_and_future(self):
        old = make_init_data(auth_date=int(time.time()) - 90000)
        with self.assertRaises(ValueError):
            webapp.validate_init_data(old, TOKEN, max_age=86400)
        # Same payload is fine with a larger window.
        webapp.validate_init_data(old, TOKEN, max_age=200000)
        future = make_init_data(auth_date=int(time.time()) + 3600)
        with self.assertRaises(ValueError):
            webapp.validate_init_data(future, TOKEN)

    def test_missing_garbage(self):
        for bad in ("", "hash=abc", "not a query string"):
            with self.assertRaises(ValueError):
                webapp.validate_init_data(bad, TOKEN)


class SessionTests(unittest.TestCase):
    def test_sign_verify_tamper_expire(self):
        secret = "unit-test-secret"
        session = webapp.make_session(secret)
        self.assertTrue(webapp.verify_session(secret, session))
        self.assertFalse(webapp.verify_session("other", session))
        self.assertFalse(webapp.verify_session(secret, session[:-2] + "00"))
        self.assertFalse(webapp.verify_session(secret, "garbage"))
        expired = webapp.make_session(secret, ttl=-10)
        self.assertFalse(webapp.verify_session(secret, expired))

    def test_csrf_bound_to_session(self):
        a = webapp.csrf_token("s", webapp.make_session("s"))
        b = webapp.csrf_token("s", webapp.make_session("s"))
        self.assertNotEqual(a, b)


class WebHttpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        db = botmod.DB(str(Path(self.tmp.name) / "test.db"))
        cfg = botmod.Config(bot_token=TOKEN, admin_ids={999},
                            admin_ids_ordered=[999],
                            db_path=str(Path(self.tmp.name) / "test.db"))
        self.tg = FakeTG()
        self.shop = botmod.ShopBot(db, self.tg, cfg)
        self.db = db
        self.app = webapp.WebApp(self.shop, admin_password=ADMIN_PASSWORD,
                                 session_secret="unit-test-secret",
                                 gateways_module=None)
        self.server = webapp.make_server(self.app, "127.0.0.1", 0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def request(self, method, path, body=None, headers=None, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        payload = raw
        if body is not None:
            payload = json.dumps(body)
            hdrs.setdefault("Content-Type", "application/json")
        conn.request(method, path, body=payload, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        try:
            parsed = json.loads(data.decode("utf-8"))
        except ValueError:
            parsed = data.decode("utf-8", "replace")
        return resp.status, parsed, dict(resp.getheaders())

    def mini_headers(self, user_id=USER):
        return {"X-Telegram-Init-Data": make_init_data(user_id)}

    def login(self):
        status, data, headers = self.request(
            "POST", "/api/admin/login", {"password": ADMIN_PASSWORD})
        self.assertEqual(status, 200)
        cookie = headers["Set-Cookie"].split(";")[0]
        return {"Cookie": cookie}, data["csrf_token"]

    # -- static ---------------------------------------------------------
    def test_static_and_traversal_blocked(self):
        for path in ("/", "/admin", "/static/style.css", "/index.html"):
            status, _, _ = self.request("GET", path)
            self.assertEqual(status, 200, path)
        for path in ("/static/../bot.py", "/../bot.py",
                     "/static/%2e%2e/bot.py", "/static/..%2fbot.py",
                     "/.env", "/static/.hidden", "/bot.py"):
            status, body, _ = self.request("GET", path)
            self.assertEqual(status, 404, path)
            self.assertNotIn("ShopBot", str(body))

    # -- mini app ---------------------------------------------------------
    def test_mini_requires_valid_init_data(self):
        status, _, _ = self.request("GET", "/api/me")
        self.assertEqual(status, 401)
        status, _, _ = self.request(
            "GET", "/api/me",
            headers={"X-Telegram-Init-Data": make_init_data(token="bad")})
        self.assertEqual(status, 401)
        status, data, _ = self.request("GET", "/api/me",
                                       headers=self.mini_headers())
        self.assertEqual(status, 200)
        self.assertEqual(data["user"]["tg_id"], USER)
        self.assertEqual(data["wallet"], 0)

    def test_plans_and_wallet_buy_with_manual_stock(self):
        # Manual panel + stock so provisioning needs no network.
        self.db.run(
            "INSERT INTO panels(id,name,type,created_at) VALUES(2,'انبار',"
            "'manual',?)", (botmod.now_ts(),))
        cur = self.db.run(
            "INSERT INTO plans(name,gb,days,price,panel_id,category,sort) "
            "VALUES('تستی',10,30,50000,2,'عمومی',99)")
        plan_id = cur.lastrowid
        self.db.run(
            "INSERT INTO stock(panel_id,plan_id,content,created_at) "
            "VALUES(2,?,'https://sub.example/abc',?)",
            (plan_id, botmod.now_ts()))
        status, data, _ = self.request("GET", "/api/plans",
                                       headers=self.mini_headers())
        self.assertEqual(status, 200)
        self.assertTrue(any(p["id"] == plan_id for p in data["plans"]))
        # Insufficient wallet -> 402, nothing charged.
        status, _, _ = self.request("POST", "/api/buy", {"plan_id": plan_id},
                                    headers=self.mini_headers())
        self.assertEqual(status, 402)
        self.shop.wallet_change(USER, 60000, "test")
        status, data, _ = self.request("POST", "/api/buy",
                                       {"plan_id": plan_id},
                                       headers=self.mini_headers())
        self.assertEqual(status, 200, data)
        self.assertEqual(data["order"]["status"], "completed")
        self.assertEqual(data["service"]["sub_url"],
                         "https://sub.example/abc")
        self.assertEqual(data["wallet"], 10000)
        status, data, _ = self.request("GET", "/api/orders",
                                       headers=self.mini_headers())
        self.assertEqual(len(data["orders"]), 1)

    def test_topup_receipt_then_admin_approve(self):
        self.db.set_setting("card_number", "6037000000000000")
        self.db.set_setting("card_name", "Test")
        status, data, _ = self.request("POST", "/api/topup-request",
                                       {"amount": 1000},
                                       headers=self.mini_headers())
        self.assertEqual(status, 400)  # below wallet_min_charge
        status, data, _ = self.request("POST", "/api/topup-request",
                                       {"amount": 50000},
                                       headers=self.mini_headers())
        self.assertEqual(status, 200, data)
        order_id = data["order"]["id"]
        self.assertEqual(data["card"]["number"], "6037000000000000")
        status, data, _ = self.request(
            "POST", f"/api/orders/{order_id}/receipt",
            {"card_last4": "1234"}, headers=self.mini_headers())
        self.assertEqual(status, 200)
        self.assertEqual(data["order"]["status"], "pending_review")
        headers, csrf = self.login()
        status, data, _ = self.request("GET", "/api/admin/receipts",
                                       headers=headers)
        self.assertEqual([r["id"] for r in data["receipts"]], [order_id])
        status, data, _ = self.request(
            "POST", f"/api/admin/receipts/{order_id}/approve", {},
            headers={**headers, "X-CSRF-Token": csrf})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        status, data, _ = self.request("GET", "/api/me",
                                       headers=self.mini_headers())
        self.assertEqual(data["wallet"], 50000)

    def test_json_only_and_size_limit(self):
        status, _, _ = self.request(
            "POST", "/api/buy", raw="plan_id=1",
            headers={**self.mini_headers(),
                     "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(status, 415)
        status, _, _ = self.request(
            "POST", "/api/buy", raw="x" * (webapp.MAX_BODY_BYTES + 1),
            headers={**self.mini_headers(),
                     "Content-Type": "application/json"})
        self.assertEqual(status, 413)

    # -- web admin ---------------------------------------------------------
    def test_admin_auth_csrf_and_masking(self):
        status, _, _ = self.request("GET", "/api/admin/stats")
        self.assertEqual(status, 401)
        status, _, _ = self.request("POST", "/api/admin/login",
                                    {"password": "wrong"})
        self.assertEqual(status, 401)
        headers, csrf = self.login()
        status, data, _ = self.request("GET", "/api/admin/stats",
                                       headers=headers)
        self.assertEqual(status, 200)
        self.assertIn("users", data)
        # CSRF required on POSTs.
        status, _, _ = self.request(
            "POST", "/api/admin/settings",
            {"key": "brand_name", "value": "X"}, headers=headers)
        self.assertEqual(status, 403)
        status, _, _ = self.request(
            "POST", "/api/admin/settings",
            {"key": "brand_name", "value": "فروشگاه تست"},
            headers={**headers, "X-CSRF-Token": csrf})
        self.assertEqual(status, 200)
        self.assertEqual(self.db.setting("brand_name"), "فروشگاه تست")
        # Invalid value rejected by validate_setting via ShopBot.
        status, _, _ = self.request(
            "POST", "/api/admin/settings",
            {"key": "cashback_percent", "value": "999"},
            headers={**headers, "X-CSRF-Token": csrf})
        self.assertEqual(status, 400)
        # Secrets are masked in responses, never echoed.
        self.db.set_setting("gateway_zarinpal_merchant", "SECRET-MERCHANT-1")
        status, data, _ = self.request("GET", "/api/admin/settings",
                                       headers=headers)
        self.assertEqual(status, 200)
        self.assertNotIn("SECRET-MERCHANT-1", json.dumps(data))
        self.db.run("UPDATE panels SET password='PANEL-PASS-1', "
                    "token='PANEL-TOKEN-1' WHERE id=1")
        status, data, _ = self.request("GET", "/api/admin/panels",
                                       headers=headers)
        self.assertEqual(status, 200)
        blob = json.dumps(data)
        self.assertNotIn("PANEL-PASS-1", blob)
        self.assertNotIn("PANEL-TOKEN-1", blob)

    def test_admin_plans_crud_users_broadcast(self):
        headers, csrf = self.login()
        auth = {**headers, "X-CSRF-Token": csrf}
        status, data, _ = self.request(
            "POST", "/api/admin/plans",
            {"name": "وبی", "gb": 5, "days": 30, "price": 1000,
             "panel_id": 1}, headers=auth)
        self.assertEqual(status, 201, data)
        plan_id = data["plan"]["id"]
        status, data, _ = self.request(
            "POST", f"/api/admin/plans/{plan_id}", {"price": 2000},
            headers=auth)
        self.assertEqual(data["plan"]["price"], 2000)
        status, _, _ = self.request(
            "POST", "/api/admin/plans",
            {"name": "بد", "gb": -1, "days": 30, "price": 1}, headers=auth)
        self.assertEqual(status, 400)
        status, _, _ = self.request(
            "POST", f"/api/admin/plans/{plan_id}/delete", {}, headers=auth)
        self.assertEqual(status, 200)
        # Users + wallet adjust + broadcast via fake TG.
        self.db.ensure_user(USER, username="tester")
        status, data, _ = self.request("GET", "/api/admin/users?q=tester",
                                       headers=headers)
        self.assertEqual([u["tg_id"] for u in data["users"]], [USER])
        status, data, _ = self.request(
            "POST", f"/api/admin/users/{USER}/wallet",
            {"amount": 7000, "reason": "test"}, headers=auth)
        self.assertEqual(data["wallet"], 7000)
        status, data, _ = self.request(
            "POST", "/api/admin/broadcast", {"text": "سلام <b>دنیا</b>"},
            headers=auth)
        self.assertEqual(status, 200)
        self.assertGreaterEqual(data["sent"], 1)
        self.assertIn("&lt;b&gt;", self.tg.messages[-1][1])

    def test_admin_disabled_without_password(self):
        self.app.admin_password = ""
        status, _, _ = self.request("POST", "/api/admin/login",
                                    {"password": "anything"})
        self.assertEqual(status, 503)

    # -- gateway callbacks ---------------------------------------------------
    def test_callback_501_without_gateways(self):
        status, _, _ = self.request("GET", "/callback/zarinpal?order_id=1")
        self.assertEqual(status, 501)

    def test_callback_idempotent_topup(self):
        self.db.ensure_user(USER)
        order = self.shop.create_order(USER, "wallet_topup", 30000,
                                       paid_via="zarinpal")
        # create_order with non-card starts 'provisioning'; a real
        # gateway order awaiting payment looks like awaiting_receipt.
        self.db.run("UPDATE orders SET status='awaiting_receipt' WHERE id=?",
                    (order["id"],))
        calls = []

        def verify_callback(name, params, shop):
            calls.append((name, params))
            return True, int(params["order_id"]), "ok"

        self.app.gateways = types.SimpleNamespace(
            verify_callback=verify_callback)
        for _ in range(2):  # gateway retries must not double-credit
            status, data, _ = self.request(
                "GET", f"/callback/zarinpal?order_id={order['id']}"
                       "&Authority=A123")
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"])
        self.assertTrue(data["already_completed"])
        wallet = self.db.one("SELECT wallet FROM users WHERE tg_id=?",
                             (USER,))["wallet"]
        self.assertEqual(wallet, 30000)
        self.assertEqual(len(calls), 2)

    def test_callback_unverified_does_not_provision(self):
        self.db.ensure_user(USER)
        order = self.shop.create_order(USER, "wallet_topup", 30000,
                                       paid_via="card")
        self.app.gateways = types.SimpleNamespace(
            verify_callback=lambda name, params, shop:
                (False, int(params["order_id"]), "no"))
        status, data, _ = self.request(
            "POST", "/callback/zibal", {"order_id": order["id"]})
        self.assertEqual(status, 200)
        self.assertFalse(data["verified"])
        wallet = self.db.one("SELECT wallet FROM users WHERE tg_id=?",
                             (USER,))["wallet"]
        self.assertEqual(wallet, 0)
        status = self.db.one("SELECT status FROM orders WHERE id=?",
                             (order["id"],))["status"]
        self.assertEqual(status, "awaiting_receipt")


if __name__ == "__main__":
    unittest.main()
