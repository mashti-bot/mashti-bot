"""Bot-level Redox unlimited + Telegram-proxy selling (v3.3.0).

Everything is mocked: a stateful fake Redox transport stands in for
su.randomatic.ir. No live calls, no keys, nothing deployed.
"""
import json
import sqlite3
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as botmod  # noqa: E402
import panels  # noqa: E402
from test_bot import ADMIN, USER, make_bot  # noqa: E402

DAY = 86400


class ProductTransport:
    """Stateful fake Redox API incl. unlimited + proxy endpoints."""

    def __init__(self):
        self.calls = []
        self.unlimited = {}      # id -> body
        self.proxies = {}        # id -> body
        self.seq = 0
        self.unlimited_enabled = True
        self.units = 10.0
        self.vpoints = 1000.0
        self.unit_cost = 1.0     # units per unlimited plan
        self.proxy_endpoint = {"host": "px.example", "port": 1080}
        self.proxy_credit = 100.0
        self.fail_create = False

    # -- helpers ------------------------------------------------------
    def paths(self, method=None):
        return [p for m, p, _ in self.calls if method is None or m == method]

    def count(self, method, prefix):
        return sum(1 for m, p, _ in self.calls
                   if m == method and p.startswith(prefix))

    def _expiry(self, days):
        return time.strftime("%Y-%m-%dT%H:%M:%SZ",
                             time.gmtime(time.time() + days * DAY))

    # -- transport ----------------------------------------------------
    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        status, body = self._handle(method, url, json_body)
        return status, body, {}

    def _handle(self, method, url, json_body=None):
        path = url.split("/api/v1", 1)[-1]
        body = json_body or {}
        self.calls.append((method, path, body))
        if self.fail_create and method == "POST" and \
                path in ("/unlimited", "/proxies"):
            return 500, {"error": "server_error", "message": "boom"}
        if path == "/me":
            return 200, {"seller": {"id": 1, "name": "Taha"},
                         "billingMode": "prepaid"}
        if path == "/wallet":
            return 200, {"balances": {
                "gb": 260.0, "unlimitedUnits": self.units,
                "vpoints": self.vpoints, "proxyGb": self.proxy_credit}}
        if path == "/unlimited/status":
            return 200, {
                "enabled": self.unlimited_enabled,
                "options": [{"devices": d,
                             "unitCosts": {"30": self.unit_cost}}
                            for d in (1, 2, 3)],
                "wallet": {"sellerUnlimitedUnits": self.units,
                           "vpoints": self.vpoints}}
        if path.startswith("/unlimited/units/quote"):
            units = int(path.rsplit("=", 1)[-1])
            return 200, {"units": units, "vpSpent": units * 100}
        if path == "/unlimited" and method == "POST":
            label = body.get("label") or ""
            if any(u["label"] == label for u in self.unlimited.values()):
                return 409, {"error": "label_duplicate"}
            if self.units < self.unit_cost and self.vpoints < 100:
                return 400, {"error": "bad_request",
                             "message": "not enough stock"}
            if self.units >= self.unit_cost:
                self.units -= self.unit_cost
            else:
                self.vpoints -= 100
            self.seq += 1
            uid = f"u{self.seq}"
            self.unlimited[uid] = {
                "id": uid, "label": label, "unlimited": True,
                "devices": body.get("devices") or 1,
                "status": "active",
                "expiresAt": self._expiry(body.get("days") or 30),
                "subUrl": f"https://su.randomatic.ir/api/sub/{uid}",
                "links": [{"name": "vless-1",
                           "uri": f"vless://{uid}@example:443"}]}
            return 200, dict(self.unlimited[uid])
        if path == "/unlimited" and method == "GET":
            return 200, {"items": [dict(u) for u in
                                   self.unlimited.values()]}
        if path.startswith("/unlimited/"):
            rest = path[len("/unlimited/"):]
            uid, _, action = rest.partition("/")
            item = self.unlimited.get(uid)
            if item is None:
                return 404, {"error": "not_found"}
            if method == "GET":
                return 200, dict(item)
            if method == "DELETE":
                del self.unlimited[uid]
                self.units += self.unit_cost
                return 200, {"ok": True,
                             "unitsRefunded": self.unit_cost}
            if action == "pause":
                item["status"] = "paused"
                return 200, {"ok": True}
            if action == "resume":
                item["status"] = "active"
                return 200, {"ok": True}
            if action == "rotate-link":
                del self.unlimited[uid]
                self.seq += 1
                new_id = f"u{self.seq}"
                item = dict(item, id=new_id,
                            subUrl=f"https://su.randomatic.ir/api/sub/"
                                   f"{new_id}")
                self.unlimited[new_id] = item
                return 200, dict(item)
            if action == "label":
                item["label"] = body.get("label") or item["label"]
                return 200, {"ok": True}
            if action == "note":
                return 200, {"ok": True}
        if path == "/proxy/wallet":
            return 200, {"proxyGb": self.proxy_credit,
                         "pricePerGb": 1000, "active": len(self.proxies),
                         "endpoint": self.proxy_endpoint}
        if path == "/proxies" and method == "POST":
            label = body.get("label") or ""
            if any(p["label"] == label for p in self.proxies.values()):
                return 409, {"error": "label_duplicate"}
            gb = float(body.get("gb") or 0)
            if gb > self.proxy_credit:
                return 400, {"error": "bad_request",
                             "message": "insufficient credit"}
            self.proxy_credit -= gb
            self.seq += 1
            pid = f"p{self.seq}"
            self.proxies[pid] = {
                "id": pid, "label": label, "status": "active",
                "username": f"user{self.seq}",
                "password": f"pass{self.seq}",
                "limitGb": gb, "usedGb": 0.0,
                "expiresAt": self._expiry(30),
                "server": "px.example", "port": 1080,
                "link": f"https://t.me/socks?server=px.example"
                        f"&port=1080&user=user{self.seq}"
                        f"&pass=pass{self.seq}",
                "proxyGbLeft": self.proxy_credit}
            return 200, dict(self.proxies[pid])
        if path.startswith("/proxies") and method == "GET":
            return 200, {"items": [dict(p) for p in
                                   self.proxies.values()]}
        if path.startswith("/proxies/"):
            rest = path[len("/proxies/"):]
            pid, _, action = rest.partition("/")
            item = self.proxies.get(pid)
            if item is None:
                return 404, {"error": "not_found"}
            if method == "DELETE":
                self.proxy_credit += max(
                    0.0, item["limitGb"] - item["usedGb"])
                del self.proxies[pid]
                return 200, {"ok": True}
            if action == "extend":
                gb = float(body.get("gb") or 0)
                if gb > self.proxy_credit:
                    return 400, {"error": "bad_request"}
                self.proxy_credit -= gb
                item["limitGb"] += gb
                days = int(body.get("days") or 0)
                if days:
                    base = max(time.time(),
                               time.mktime(time.strptime(
                                   item["expiresAt"],
                                   "%Y-%m-%dT%H:%M:%SZ")) -
                               time.timezone)
                    item["expiresAt"] = time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ",
                        time.gmtime(base + days * DAY))
                return 200, dict(item)
        return 404, {"error": "not_found", "message": path}


def cb(tg_id, data):
    return {"id": "1", "from": {"id": tg_id, "username": "u",
                                "first_name": "کاربر"},
            "message": {"message_id": 5, "chat": {"id": tg_id}},
            "data": data}


def callback(shop, tg_id, data):
    shop.handle_callback(cb(tg_id, data))


def admin_text(shop, text, state, data=None):
    user = shop.db.ensure_user(ADMIN)
    shop.handle_admin_state(ADMIN, user, text, state, data or {})


def make_product_bot():
    shop, tg, _panel = make_bot()
    shop.cfg.admin_ids_ordered = [ADMIN]
    transport = ProductTransport()
    shop.db.run(
        "INSERT INTO panels(id,name,type,base_url,token,active,"
        "created_at) VALUES(2,'ردوکس','redox',"
        "'https://su.randomatic.ir/api/v1','sk_live_test',1,0)")
    shop.transport = transport
    shop._drivers.clear()
    return shop, tg, transport


def add_plan(shop, kind="unlimited", price=100000, days=30, gb=0,
             devices=2, panel_id=2, name=None):
    cur = shop.db.run(
        "INSERT INTO plans(name,gb,days,price,category,panel_id,active,"
        "kind,devices) VALUES(?,?,?,?,?,?,?,?,?)",
        (name or f"پلن {kind}", gb, days, price, "عمومی", panel_id, 1,
         kind, devices))
    return cur.lastrowid


def fund(shop, amount=1000000):
    shop.db.ensure_user(USER)
    shop.db.run("UPDATE users SET wallet=? WHERE tg_id=?", (amount, USER))


def buy_wallet(shop, tg, plan_id):
    callback(shop, USER, f"plan:{plan_id}")
    user = shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
    nonce = shop.db.state_data(user)["nonce"]
    callback(shop, USER, f"pay_wallet:{plan_id}:{nonce}")


class TestMigrationBackCompat(unittest.TestCase):
    def test_old_db_defaults_to_metered(self):
        db = botmod.DB(":memory:")
        botmod.migrate(db)
        db.run("INSERT INTO panels(id,name,type,created_at) "
               "VALUES(1,'p','pasarguard',0)")
        db.run("INSERT INTO plans(name,gb,days,price,panel_id) "
               "VALUES('قدیمی',10,30,50000,1)")
        plan = db.one("SELECT * FROM plans")
        self.assertEqual(botmod.plan_kind_of(plan), "metered")
        self.assertEqual(plan["devices"], 1)
        self.assertEqual(db.meta_get("schema_version"), "13")
        # re-running migration is idempotent
        botmod.migrate(db)
        self.assertEqual(db.one(
            "SELECT COUNT(*) c FROM plans WHERE name='قدیمی'")["c"], 1)

    def test_legacy_plan_add_format_still_works(self):
        shop, tg, _t = make_product_bot()
        admin_text(shop, "حجمی قدیمی | 10 | 30 | 50000 | عمومی | 1",
                   "adm_plan_add")
        plan = shop.db.one("SELECT * FROM plans WHERE name='حجمی قدیمی'")
        self.assertIsNotNone(plan)
        self.assertEqual(plan["kind"], "metered")


class TestAdminPlans(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_product_bot()

    def add_via_admin(self, text):
        admin_text(self.shop, text, "adm_plan_add")

    def test_create_unlimited_and_proxy_plans(self):
        self.add_via_admin("نامحدود طلایی | unlimited | 2 | 30 | 150000 | عمومی | 2")
        plan = self.shop.db.one("SELECT * FROM plans WHERE kind='unlimited'")
        self.assertIsNotNone(plan)
        self.assertEqual((plan["devices"], plan["gb"], plan["price"]),
                         (2, 0, 150000))
        self.add_via_admin("پروکسی پایه | proxy | 5 | 30 | 40000 | عمومی | 2")
        plan = self.shop.db.one("SELECT * FROM plans WHERE kind='proxy'")
        self.assertEqual((plan["gb"], plan["price"]), (5, 40000))

    def test_wrong_panel_rejected_persian(self):
        self.add_via_admin("نامحدود اشتباه | unlimited | 2 | 30 | 150000 | عمومی | 1")
        self.assertIsNone(self.shop.db.one(
            "SELECT * FROM plans WHERE kind='unlimited'"))
        self.assertIn("ردوکس", self.tg.messages[-1][1])
        self.add_via_admin("پروکسی اشتباه | proxy | 5 | 30 | 40000 | عمومی | 1")
        self.assertIsNone(self.shop.db.one(
            "SELECT * FROM plans WHERE kind='proxy'"))

    def test_validation(self):
        for text in ("x | unlimited | 0 | 30 | 1000 | عمومی | 2",
                     "x | unlimited | 2 | 0 | 1000 | عمومی | 2",
                     "x | proxy | 0 | 30 | 1000 | عمومی | 2",
                     "x | proxy | 5 | 30 | -1 | عمومی | 2"):
            self.add_via_admin(text)
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM plans WHERE kind!='metered'")["c"], 0)

    def test_edit_kind_and_panel_validation(self):
        pid = add_plan(self.shop, "metered", gb=10, panel_id=1)
        admin_text(self.shop, "unlimited", "adm_plan_edit",
                   {"plan_id": pid, "field": "kind"})
        # rejected: still on non-redox panel 1
        self.assertEqual(self.shop.db.one(
            "SELECT kind FROM plans WHERE id=?", (pid,))["kind"],
            "metered")
        admin_text(self.shop, "2", "adm_plan_edit",
                   {"plan_id": pid, "field": "panel_id"})
        admin_text(self.shop, "unlimited", "adm_plan_edit",
                   {"plan_id": pid, "field": "kind"})
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        self.assertEqual((plan["kind"], plan["gb"]), ("unlimited", 0))
        # moving it back to a non-redox panel is rejected
        admin_text(self.shop, "1", "adm_plan_edit",
                   {"plan_id": pid, "field": "panel_id"})
        self.assertEqual(self.shop.db.one(
            "SELECT panel_id FROM plans WHERE id=?", (pid,))["panel_id"], 2)

    def test_admin_list_labels(self):
        add_plan(self.shop, "unlimited")
        add_plan(self.shop, "proxy", gb=5)
        self.shop.admin_plans(ADMIN)
        buttons = str(self.tg.messages[-1][2])
        self.assertIn("نامحدود", buttons)
        self.assertIn("پروکسی تلگرام", buttons)


class TestCustomerBuy(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_product_bot()
        fund(self.shop)

    def test_listing_distinguishes_kinds(self):
        add_plan(self.shop, "unlimited", name="U")
        add_plan(self.shop, "proxy", gb=5, name="P")
        self.shop.show_plans(USER, self.shop.db.ensure_user(USER), "عمومی")
        buttons = str(self.tg.messages[-1][2])
        self.assertIn("نامحدود", buttons)
        self.assertIn("پروکسی تلگرام", buttons)
        self.assertIn("2 دستگاه", buttons)

    def test_wallet_buy_unlimited_end_to_end(self):
        pid = add_plan(self.shop, "unlimited", price=120000)
        buy_wallet(self.shop, self.tg, pid)
        service = self.shop.db.one("SELECT * FROM services")
        self.assertIsNotNone(service)
        self.assertEqual(service["kind"], "unlimited")
        self.assertEqual(service["devices"], 2)
        self.assertTrue(service["external_id"])
        self.assertIn("/api/sub/", service["sub_url"])
        self.assertGreater(service["expires_at"], time.time())
        self.assertEqual(self.transport.count("POST", "/unlimited"), 1)
        texts = "\n".join(t for _c, t, _k in self.tg.messages)
        self.assertIn("پلن نامحدود شما آماده شد", texts)
        self.assertIn(service["sub_url"], texts)
        self.assertIn("vless://", texts)  # raw links delivered
        wallet = self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"]
        self.assertEqual(wallet, 1000000 - 120000)

    def test_wallet_buy_proxy_end_to_end(self):
        pid = add_plan(self.shop, "proxy", gb=5, price=40000)
        buy_wallet(self.shop, self.tg, pid)
        service = self.shop.db.one("SELECT * FROM services")
        self.assertEqual(service["kind"], "proxy")
        self.assertEqual(service["gb"], 5)
        self.assertIn("t.me/socks", service["sub_url"])
        details = json.loads(service["details"])
        self.assertEqual(details["server"], "px.example")
        texts = "\n".join(t for _c, t, _k in self.tg.messages)
        self.assertIn("پروکسی تلگرام شما آماده شد", texts)
        self.assertIn(details["username"], texts)
        self.assertIn(details["password"], texts)
        self.assertIn("1080", texts)

    def test_duplicate_provision_no_double_buy(self):
        pid = add_plan(self.shop, "unlimited")
        buy_wallet(self.shop, self.tg, pid)
        order = self.shop.db.one("SELECT * FROM orders")
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        self.assertEqual(self.transport.count("POST", "/unlimited"), 1)
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM services")["c"], 1)

    def test_crash_recovery_by_label(self):
        pid = add_plan(self.shop, "proxy", gb=5)
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        order = self.shop.create_order(USER, "buy", plan["price"],
                                       plan=plan, gb=5, days=30,
                                       panel_id=2, paid_via="wallet")
        # simulate: proxy created on Redox, bot crashed before saving
        driver = self.shop.driver_for(2)
        driver.create_proxy(order["panel_username"], 5)
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        self.assertEqual(self.transport.count("POST", "/proxies"), 1)
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM services")["c"], 1)

    def test_card_to_card_approval_provisions(self):
        pid = add_plan(self.shop, "unlimited", price=90000)
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        order = self.shop.create_order(USER, "buy", 90000, plan=plan,
                                       gb=0, days=30, panel_id=2,
                                       paid_via="card")
        self.shop.db.run("UPDATE orders SET status='pending_review' "
                         "WHERE id=?", (order["id"],))
        callback(self.shop, ADMIN, f"adm_approve:{order['id']}")
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM orders WHERE id=?",
            (order["id"],))["status"], "completed")
        self.assertIsNotNone(self.shop.db.one("SELECT * FROM services"))
        self.assertEqual(self.transport.count("POST", "/unlimited"), 1)


class TestGuards(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_product_bot()
        fund(self.shop)

    def wallet(self):
        return self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"]

    def test_unlimited_disabled_refunds(self):
        self.transport.unlimited_enabled = False
        pid = add_plan(self.shop, "unlimited", price=120000)
        buy_wallet(self.shop, self.tg, pid)
        self.assertEqual(self.wallet(), 1000000)
        self.assertEqual(self.transport.count("POST", "/unlimited"), 0)
        self.assertIsNone(self.shop.db.one("SELECT * FROM services"))

    def test_unlimited_no_stock_refunds(self):
        self.transport.units = 0
        self.transport.vpoints = 0
        pid = add_plan(self.shop, "unlimited", price=120000)
        buy_wallet(self.shop, self.tg, pid)
        self.assertEqual(self.wallet(), 1000000)
        self.assertEqual(self.transport.count("POST", "/unlimited"), 0)

    def test_proxy_endpoint_null_refunds(self):
        self.transport.proxy_endpoint = None
        pid = add_plan(self.shop, "proxy", gb=5, price=40000)
        buy_wallet(self.shop, self.tg, pid)
        self.assertEqual(self.wallet(), 1000000)
        self.assertEqual(self.transport.count("POST", "/proxies"), 0)

    def test_proxy_insufficient_credit_refunds(self):
        self.transport.proxy_credit = 1
        pid = add_plan(self.shop, "proxy", gb=5, price=40000)
        buy_wallet(self.shop, self.tg, pid)
        self.assertEqual(self.wallet(), 1000000)
        self.assertEqual(self.transport.count("POST", "/proxies"), 0)

    def test_card_order_guard_failure_stays_retryable(self):
        self.transport.unlimited_enabled = False
        pid = add_plan(self.shop, "unlimited", price=90000)
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        order = self.shop.create_order(USER, "buy", 90000, plan=plan,
                                       gb=0, days=30, panel_id=2,
                                       paid_via="card")
        self.shop.db.run("UPDATE orders SET status='pending_review' "
                         "WHERE id=?", (order["id"],))
        callback(self.shop, ADMIN, f"adm_approve:{order['id']}")
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?",
                               (order["id"],))
        self.assertEqual(row["status"], "provision_failed")
        # enable and retry: succeeds without a second payment
        self.transport.unlimited_enabled = True
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        self.assertIsNotNone(self.shop.db.one("SELECT * FROM services"))


class TestServiceManagement(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_product_bot()
        fund(self.shop)

    def buy(self, kind, **kw):
        pid = add_plan(self.shop, kind, **kw)
        buy_wallet(self.shop, self.tg, pid)
        return self.shop.db.one(
            "SELECT * FROM services ORDER BY id DESC")

    def test_detail_views(self):
        service = self.buy("unlimited")
        self.shop.show_service(USER, self.shop.db.ensure_user(USER),
                               service["id"])
        self.assertIn("نامحدود", self.tg.messages[-1][1])
        self.assertIn("دستگاه", self.tg.messages[-1][1])
        service = self.buy("proxy", gb=5)
        self.shop.show_service(USER, self.shop.db.ensure_user(USER),
                               service["id"])
        self.assertIn("پروکسی تلگرام", self.tg.messages[-1][1])
        self.assertIn("باقی‌مانده", self.tg.messages[-1][1])
        self.shop.show_services(USER, self.shop.db.ensure_user(USER))
        self.assertIn("نامحدود", str(self.tg.messages[-1][2]))

    def test_unlimited_renew_buys_new_plan_keeps_old(self):
        service = self.buy("unlimited", price=100000)
        callback(self.shop, USER, f"renew:{service['id']}")
        self.assertIn("لینک تازه", self.tg.messages[-1][1])
        user = self.shop.db.one(
            "SELECT * FROM users WHERE tg_id=?", (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER,
                 f"renew_wallet:{service['id']}:{nonce}")
        services = self.shop.db.all("SELECT * FROM services ORDER BY id")
        self.assertEqual(len(services), 2)
        self.assertNotEqual(services[0]["sub_url"],
                            services[1]["sub_url"])
        # old plan still exists on Redox (not deleted)
        self.assertEqual(len(self.transport.unlimited), 2)

    def test_proxy_renew_extends_once(self):
        service = self.buy("proxy", gb=5, price=40000)
        callback(self.shop, USER, f"renew:{service['id']}")
        user = self.shop.db.one(
            "SELECT * FROM users WHERE tg_id=?", (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER,
                 f"renew_wallet:{service['id']}:{nonce}")
        proxy = list(self.transport.proxies.values())[0]
        self.assertEqual(proxy["limitGb"], 10)
        order = self.shop.db.one(
            "SELECT * FROM orders ORDER BY id DESC")
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        self.assertEqual(proxy["limitGb"], 10)  # no double extend

    def test_pause_resume_rotate_delete_unlimited(self):
        service = self.buy("unlimited")
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "disable")
        self.assertTrue(ok)
        item = list(self.transport.unlimited.values())[0]
        self.assertEqual(item["status"], "paused")
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "enable")
        self.assertTrue(ok)
        self.assertEqual(item["status"], "active")
        old_link = service["sub_url"]
        ok, msg = self.shop.revoke_service_link(ADMIN, service["id"])
        self.assertTrue(ok, msg)
        service = self.shop.db.one("SELECT * FROM services")
        self.assertNotEqual(service["sub_url"], old_link)
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "delete")
        self.assertTrue(ok)
        self.assertEqual(len(self.transport.unlimited), 0)
        self.assertIsNone(self.shop.db.one("SELECT * FROM services"))

    def test_proxy_delete_and_unsupported_actions(self):
        service = self.buy("proxy", gb=5)
        ok, msg = self.shop.admin_service_action(
            ADMIN, service["id"], "disable")
        self.assertFalse(ok)
        self.assertIn("توقف", msg)
        ok, msg = self.shop.revoke_service_link(ADMIN, service["id"])
        self.assertFalse(ok)
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "delete")
        self.assertTrue(ok)
        self.assertEqual(len(self.transport.proxies), 0)

    def test_extra_device_blocked(self):
        for kind, kw in (("unlimited", {}), ("proxy", {"gb": 5})):
            service = self.buy(kind, **kw)
            callback(self.shop, USER,
                     f"extra_device:{service['id']}")
            self.assertIn("دستگاه اضافه", self.tg.messages[-1][1])

    def test_extra_blocked_for_unlimited_allowed_proxy(self):
        service = self.buy("unlimited")
        callback(self.shop, USER, f"extra:{service['id']}")
        self.assertIn("حجم ندارد", self.tg.messages[-1][1])
        service = self.buy("proxy", gb=5)
        callback(self.shop, USER, f"extra:{service['id']}")
        self.assertNotIn("حجم ندارد", self.tg.messages[-1][1])


class TestAdminAndStats(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_product_bot()
        fund(self.shop)

    def test_manual_create_unlimited_and_proxy(self):
        pid = add_plan(self.shop, "unlimited", price=100000)
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        ok, msg = self.shop.admin_create_service(
            ADMIN, USER, 2, plan=plan, price_mode="free")
        self.assertTrue(ok, msg)
        pid = add_plan(self.shop, "proxy", gb=5, price=40000)
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?", (pid,))
        ok, msg = self.shop.admin_create_service(
            ADMIN, USER, 2, plan=plan, price_mode="free")
        self.assertTrue(ok, msg)
        kinds = [s["kind"] for s in
                 self.shop.db.all("SELECT * FROM services ORDER BY id")]
        self.assertEqual(kinds, ["unlimited", "proxy"])

    def test_stats_and_panel_delete_guard(self):
        pid = add_plan(self.shop, "unlimited", price=100000)
        buy_wallet(self.shop, self.tg, pid)
        stats = self.shop.dashboard_stats()
        self.assertEqual(stats["services_unlimited"], 1)
        self.assertGreaterEqual(stats["revenue"], 100000)
        ok, msg = self.shop.delete_panel(ADMIN, 2)
        self.assertFalse(ok)
        self.assertIn("سرویس", msg)

    def test_webapp_plan_validation(self):
        import webapp
        app = webapp.WebApp(self.shop)
        with self.assertRaises(webapp.ApiError):
            app.admin_create_plan({"name": "x", "kind": "unlimited",
                                   "devices": 2, "days": 30,
                                   "price": 1000, "panel_id": 1})
        result = app.admin_create_plan(
            {"name": "نامحدود وب", "kind": "unlimited", "devices": 3,
             "days": 30, "price": 1000, "panel_id": 2})
        self.assertEqual(result["plan"]["kind"], "unlimited")
        self.assertEqual(result["plan"]["devices"], 3)


class TestDriverLabelRetry(unittest.TestCase):
    def test_label_duplicate_retry_and_find(self):
        transport = ProductTransport()
        cfg = panels.PanelConfig(
            type="redox", name="ردوکس",
            base_url="https://su.randomatic.ir/api/v1",
            credentials={"TOKEN": "sk_live_test"})
        driver = panels.RedoxDriver(cfg, transport=transport)
        first = driver.create_unlimited("user_a", devices=1, days=30)
        second = driver.create_unlimited("user_a", devices=1, days=30)
        self.assertNotEqual(first.external_id, second.external_id)
        found = driver.find_unlimited_by_label("user_a")
        self.assertEqual(found.external_id, first.external_id)
        p1 = driver.create_proxy("user_b", 5)
        p2 = driver.create_proxy("user_b", 5)
        self.assertNotEqual(p1["id"], p2["id"])
        self.assertEqual(driver.find_proxy_by_label("user_b")["id"],
                         p1["id"])
        self.assertEqual(driver.get_proxy(p1["id"])["id"], p1["id"])
        self.assertIsNone(driver.get_proxy("nope"))


if __name__ == "__main__":
    unittest.main()
