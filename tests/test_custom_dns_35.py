"""Phase 2 of v3.5.0: custom volume (حجم دلخواه) + DNS product + UI.

Everything mocked (fake Redox transport incl. /configs); no live
calls, fake tokens only, nothing deployed.
"""
import json
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as botmod  # noqa: E402
from test_bot import ADMIN, USER, FakePanel, make_bot  # noqa: E402
from test_redox_products import ProductTransport, callback  # noqa: E402

DAY = 86400


class FakeRedox(ProductTransport):
    """ProductTransport + metered/DNS configs + credit wallet."""

    def __init__(self):
        super().__init__()
        self.configs = {}
        self.credit = 500.0
        self.dns_error = None      # e.g. "dns_off_for_seller"
        self.fail_configs = False

    def _handle(self, method, url, json_body=None):
        path = url.split("/api/v1", 1)[-1]
        body = json_body or {}
        if path == "/wallet":
            self.calls.append((method, path, body))
            return 200, {"creditGb": self.credit,
                         "billing": {"mode": "prepaid"},
                         "balances": {"gb": self.credit,
                                      "proxyGb": self.proxy_credit,
                                      "unlimitedUnits": self.units,
                                      "vpoints": self.vpoints}}
        if path.startswith("/configs"):
            self.calls.append((method, path, body))
            return self._configs(method, path, body)
        return super()._handle(method, url, json_body)

    def _configs(self, method, path, body):
        clean = path.split("?", 1)[0]
        if clean == "/configs" and method == "GET":
            return 200, {"items": [dict(c) for c in
                                   self.configs.values()]}
        if clean == "/configs" and method == "POST":
            if self.fail_configs:
                return 500, {"error": "server_error", "message": "boom"}
            if body.get("proto") == "dns" and self.dns_error:
                return 403, {"error": self.dns_error,
                             "message": self.dns_error}
            gb = float(body.get("gb") or 0)
            if gb > self.credit:
                return 400, {"error": "insufficient_credit"}
            self.credit -= gb
            self.seq += 1
            cid = f"c{self.seq}"
            days = int(body.get("expiryDays") or 30)
            cfg = {"id": cid, "label": body.get("label") or "",
                   "proto": body.get("proto") or "both",
                   "status": "active", "usedGb": 0.0, "limitGb": gb,
                   "expiresAt": self._expiry(days),
                   "subUrl": f"https://su.randomatic.ir/api/sub/{cid}"}
            if cfg["proto"] == "dns":
                cfg.update({
                    "dnsServers": ["185.51.200.2", "185.51.200.4"],
                    "primaryDns": "185.51.200.2",
                    "dohUrl": "https://dns.example/dns-query",
                    "secretInternal": "must-not-be-stored"})
            self.configs[cid] = cfg
            return 201, dict(cfg)
        rest = clean[len("/configs/"):]
        cid, _, action = rest.partition("/")
        cfg = self.configs.get(cid)
        if cfg is None:
            return 404, {"error": "not_found"}
        if method == "GET" and not action:
            return 200, dict(cfg)
        if action == "extend":
            gb = float(body.get("gb") or 0)
            if gb > self.credit:
                return 400, {"error": "insufficient_credit"}
            self.credit -= gb
            cfg["limitGb"] += gb
            days = int(body.get("days") or 0)
            if days:
                base = max(time.time(), time.mktime(time.strptime(
                    cfg["expiresAt"], "%Y-%m-%dT%H:%M:%SZ"))
                    - time.timezone)
                cfg["expiresAt"] = time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ",
                    time.gmtime(base + days * DAY))
            return 200, dict(cfg)
        if action == "pause":
            cfg["status"] = "paused"
            return 200, {"ok": True}
        if action == "resume":
            cfg["status"] = "active"
            return 200, {"ok": True}
        if action == "reset-traffic":
            cfg["usedGb"] = 0.0
            return 200, {"ok": True}
        if action == "reset-traffic/quote":
            return 200, {"allowed": True, "costGb": cfg["usedGb"],
                         "billing": "prepaid"}
        if action == "rotate-link":
            del self.configs[cid]
            self.seq += 1
            cfg = dict(cfg, id=f"c{self.seq}",
                       subUrl="https://su.randomatic.ir/api/sub/"
                              f"c{self.seq}")
            self.configs[cfg["id"]] = cfg
            return 200, dict(cfg)
        if method == "DELETE":
            del self.configs[cid]
            return 200, {"ok": True}
        return 404, {"error": "not_found", "message": path}


class DispatchTransport:
    """Redox fake for su.randomatic.ir, PasarGuard fake elsewhere."""

    def __init__(self, redox):
        self.redox = redox
        self.panel = FakePanel()

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        if "randomatic" in url:
            return self.redox(method, url, headers, json_body,
                              form_body, timeout, ssl_context)
        return self.panel(method, url, headers, json_body,
                          form_body, timeout, ssl_context)


def make_shop():
    shop, tg, _panel = make_bot()
    shop.cfg.admin_ids_ordered = [ADMIN]
    transport = FakeRedox()
    shop.db.run(
        "INSERT INTO panels(id,name,type,base_url,token,active,"
        "created_at) VALUES(2,'ردوکس','redox',"
        "'https://su.randomatic.ir/api/v1','sk_live_fake',1,0)")
    shop.transport = DispatchTransport(transport)
    shop._drivers.clear()
    shop.db.ensure_user(USER)
    shop.db.run("UPDATE users SET wallet=10000000 WHERE tg_id=?",
                (USER,))
    return shop, tg, transport


def enable_custom(shop, kind, price, panel_id=2, days_options="7,30,90",
                  min_gb="1", max_gb="100", per_day="0"):
    s = shop.db.set_setting
    s(f"custom_{kind}_enabled", "1")
    s(f"custom_{kind}_price_per_gb", str(price))
    s(f"custom_{kind}_price_per_day", per_day)
    s(f"custom_{kind}_panel_id", str(panel_id))
    s(f"custom_{kind}_days_options", days_options)
    s(f"custom_{kind}_min_gb", min_gb)
    s(f"custom_{kind}_max_gb", max_gb)


def text_msg(shop, text, tg_id=USER):
    shop.handle_message({"chat": {"id": tg_id},
                         "from": {"id": tg_id, "username": "u",
                                  "first_name": "کاربر"},
                         "text": text})


def buttons(tg):
    return str(tg.messages[-1][2])


def all_text(tg):
    return "\n".join(t for _c, t, _k in tg.messages)


def wallet(shop):
    return shop.db.one("SELECT wallet FROM users WHERE tg_id=?",
                       (USER,))["wallet"]


def custom_flow_to_preview(shop, kind, gb_text, days):
    callback(shop, USER, "custom_plan")
    callback(shop, USER, f"custom_kind:{kind}")
    text_msg(shop, gb_text)
    callback(shop, USER, f"custom_days:{kind}:{days}")
    user = shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
    return shop.db.state_data(user)["nonce"]


class TestCustomPricing(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()
        self.user = self.shop.db.one(
            "SELECT * FROM users WHERE tg_id=?", (USER,))

    def test_parse_gb_persian_decimal(self):
        self.assertEqual(botmod.parse_gb_input("۲٫۵"), 2.5)
        self.assertEqual(botmod.parse_gb_input("2,5"), 2.5)
        self.assertEqual(botmod.parse_gb_input("۱۰ گیگ"), 10.0)
        self.assertIsNone(botmod.parse_gb_input("abc"))
        self.assertIsNone(botmod.parse_gb_input("-5"))
        self.assertIsNone(botmod.parse_gb_input(""))

    def test_price_rounding_up(self):
        enable_custom(self.shop, "proxy", 3333)
        self.shop.db.set_setting("custom_rounding_toman", "1000")
        total, _b = self.shop.custom_volume_price(
            self.user, "proxy", 2.5, 30)
        self.assertEqual(total, 9000)  # 8332.5 -> up to 9000
        self.shop.db.set_setting("custom_rounding_toman", "100")
        total, _b = self.shop.custom_volume_price(
            self.user, "proxy", 2.5, 30)
        self.assertEqual(total, 8400)
        self.shop.db.set_setting("custom_rounding_toman", "0")
        total, _b = self.shop.custom_volume_price(
            self.user, "proxy", 2.5, 30)
        self.assertEqual(total, 8333)

    def test_per_day_and_discounts_and_agent(self):
        enable_custom(self.shop, "dns", 10000, per_day="1000")
        self.shop.db.set_setting("custom_rounding_toman", "0")
        total, b = self.shop.custom_volume_price(
            self.user, "dns", 10, 30)
        self.assertEqual(total, 10 * 10000 + 30 * 1000)
        self.assertEqual(b["day_total"], 30000)
        # user discount applies; agent per-GB only for metered
        self.shop.db.run(
            "UPDATE users SET discount_percent=10, is_agent=1,"
            " agent_price_per_gb=1000 WHERE tg_id=?", (USER,))
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        total, _b = self.shop.custom_volume_price(user, "dns", 10, 30)
        self.assertEqual(total, int(130000 * 0.9))
        enable_custom(self.shop, "metered", 9000, panel_id=1)
        total, b = self.shop.custom_volume_price(
            user, "metered", 10, 30)
        self.assertTrue(b["agent"])
        self.assertEqual(total, int(10 * 1000 * 0.9))

    def test_min_max_days_validation(self):
        enable_custom(self.shop, "proxy", 5000, min_gb="2",
                      max_gb="50")
        cfg = self.shop.custom_config("proxy")
        self.assertIsNotNone(self.shop.validate_custom_volume(
            "proxy", 1, 30, cfg))
        self.assertIsNotNone(self.shop.validate_custom_volume(
            "proxy", 51, 30, cfg))
        self.assertIsNotNone(self.shop.validate_custom_volume(
            "proxy", 10, 45, cfg))  # not in allowed days
        self.assertIsNone(self.shop.validate_custom_volume(
            "proxy", 10, 30, cfg))
        # empty days_options = free entry within min/max
        self.shop.db.set_setting("custom_proxy_days_options", "")
        self.shop.db.set_setting("custom_proxy_min_days", "5")
        self.shop.db.set_setting("custom_proxy_max_days", "60")
        cfg = self.shop.custom_config("proxy")
        self.assertIsNone(self.shop.validate_custom_volume(
            "proxy", 10, 45, cfg))
        self.assertIsNotNone(self.shop.validate_custom_volume(
            "proxy", 10, 61, cfg))

    def test_settings_validation(self):
        v = botmod.validate_setting
        self.assertEqual(v("custom_proxy_days_options", "۷, ۳۰"),
                         (True, "7,30", ""))
        self.assertEqual(v("custom_proxy_days_options", ""),
                         (True, "", ""))
        self.assertFalse(v("custom_proxy_days_options", "0")[0])
        self.assertEqual(v("custom_rounding_toman", "500"),
                         (True, "500", ""))
        self.assertFalse(v("custom_rounding_toman", "250")[0])

    def test_availability_guards(self):
        # proxy custom off/unpriced by default -> unavailable
        self.assertNotIn("proxy", self.shop.custom_available_kinds())
        enable_custom(self.shop, "proxy", 5000)
        self.assertIn("proxy", self.shop.custom_available_kinds())
        # broken panel hides it again
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=0 WHERE id=2")
        self.assertNotIn("proxy", self.shop.custom_available_kinds())
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=1 WHERE id=2")
        # proxy on a non-redox panel is not sellable
        self.shop.db.set_setting("custom_proxy_panel_id", "1")
        self.assertNotIn("proxy", self.shop.custom_available_kinds())
        # master switch off hides everything
        self.shop.db.set_setting("custom_proxy_panel_id", "2")
        self.shop.db.set_setting("custom_plan_enabled", "0")
        self.assertEqual(self.shop.custom_available_kinds(), [])


class TestCustomBuy(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()

    def test_wallet_buy_proxy_custom_persian_digits(self):
        enable_custom(self.shop, "proxy", 10000)
        self.shop.db.set_setting("custom_rounding_toman", "1000")
        nonce = custom_flow_to_preview(self.shop, "proxy", "۲٫۵", 30)
        preview = self.tg.messages[-1][1]
        self.assertIn("2.5 گیگ × 10,000 تومان", preview)
        self.assertIn("30 روز", preview)
        self.assertIn("25,000 تومان", preview)
        before = wallet(self.shop)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        service = self.shop.db.one("SELECT * FROM services")
        self.assertEqual(service["kind"], "proxy")
        self.assertEqual(service["gb"], 2.5)
        self.assertEqual(wallet(self.shop), before - 25000)
        self.assertEqual(self.transport.count("POST", "/proxies"), 1)
        self.assertIn("پروکسی تلگرام شما آماده شد", all_text(self.tg))

    def test_wallet_buy_metered_custom_any_panel(self):
        enable_custom(self.shop, "metered", 8000, panel_id=1)
        nonce = custom_flow_to_preview(self.shop, "metered", "10", 7)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        service = self.shop.db.one("SELECT * FROM services")
        self.assertEqual(service["kind"], "metered")
        self.assertEqual(service["panel_id"], 1)
        self.assertEqual(service["gb"], 10)

    def test_card_buy_custom_dns(self):
        enable_custom(self.shop, "dns", 12000)
        nonce = custom_flow_to_preview(self.shop, "dns", "5", 30)
        callback(self.shop, USER, f"custom_pay:card:{nonce}")
        order = self.shop.db.one("SELECT * FROM orders")
        self.assertEqual(order["product_kind"], "dns")
        self.assertEqual(order["status"], "awaiting_receipt")
        self.assertEqual(order["amount"], 60000)
        # receipt approval provisions (admin path)
        self.shop.db.run(
            "UPDATE orders SET status='pending_review' WHERE id=?",
            (order["id"],))
        ok, _msg = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        service = self.shop.db.one("SELECT * FROM services")
        self.assertEqual(service["kind"], "dns")

    def test_broken_panel_no_charge(self):
        enable_custom(self.shop, "proxy", 10000)
        nonce = custom_flow_to_preview(self.shop, "proxy", "5", 30)
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=0 WHERE id=2")
        before = wallet(self.shop)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        self.assertEqual(wallet(self.shop), before)
        self.assertIsNone(self.shop.db.one("SELECT * FROM orders"))
        self.assertIn("مبلغی از شما گرفته نشد", all_text(self.tg))

    def test_provision_failure_auto_refund(self):
        enable_custom(self.shop, "dns", 10000)
        self.transport.dns_error = "dns_off_for_seller"
        nonce = custom_flow_to_preview(self.shop, "dns", "5", 30)
        before = wallet(self.shop)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        self.assertEqual(wallet(self.shop), before)  # full refund
        self.assertIsNone(self.shop.db.one("SELECT * FROM services"))
        order = self.shop.db.one("SELECT * FROM orders")
        self.assertEqual(order["refunded"], 1)
        self.assertIn("DNS برای حساب فروشندگی شما خاموش است",
                      all_text(self.tg))

    def test_credit_guard_no_charge(self):
        enable_custom(self.shop, "dns", 10000, max_gb="1000")
        self.transport.credit = 3.0
        nonce = custom_flow_to_preview(self.shop, "dns", "10", 30)
        before = wallet(self.shop)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        self.assertEqual(wallet(self.shop), before)
        self.assertEqual(self.transport.count("POST", "/configs"), 0)

    def test_discount_code_applies(self):
        enable_custom(self.shop, "proxy", 10000)
        self.shop.db.set_setting("custom_rounding_toman", "0")
        self.shop.db.run(
            "INSERT INTO codes(code,kind,percent,max_uses,created_at)"
            " VALUES('OFF20','discount',20,5,0)")
        self.shop.db.set_state(USER, "discount_ready",
                               {"discount_code": "OFF20"})
        nonce = custom_flow_to_preview(self.shop, "proxy", "10", 30)
        self.assertIn("80,000 تومان", self.tg.messages[-1][1])
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        code = self.shop.db.one("SELECT * FROM codes")
        self.assertEqual(code["used_count"], 1)

    def test_free_days_entry(self):
        enable_custom(self.shop, "proxy", 10000, days_options="")
        callback(self.shop, USER, "custom_kind:proxy")
        text_msg(self.shop, "5")
        text_msg(self.shop, "۴۵")
        self.assertIn("45 روز", self.tg.messages[-1][1])
        self.assertIn("50,000 تومان", self.tg.messages[-1][1])

    def test_gb_out_of_range_reprompt(self):
        enable_custom(self.shop, "proxy", 10000, min_gb="2",
                      max_gb="50")
        callback(self.shop, USER, "custom_kind:proxy")
        text_msg(self.shop, "100")
        self.assertIn("حجم معتبر نیست", self.tg.messages[-1][1])
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        self.assertEqual(user["state"], "awaiting_custom_gb")


class TestCustomRenew(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()
        enable_custom(self.shop, "dns", 10000)
        nonce = custom_flow_to_preview(self.shop, "dns", "10", 30)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        self.service = self.shop.db.one("SELECT * FROM services")

    def test_custom_renew_extends_same_config(self):
        callback(self.shop, USER, f"svc:{self.service['id']}")
        self.assertIn("تمدید دلخواه", buttons(self.tg))
        callback(self.shop, USER,
                 f"custom_renew:{self.service['id']}")
        text_msg(self.shop, "۵")
        callback(self.shop, USER, "custom_days:dns:7")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        before = wallet(self.shop)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        self.assertEqual(wallet(self.shop), before - 50000)
        cfg = list(self.transport.configs.values())[0]
        self.assertEqual(cfg["limitGb"], 15)
        order = self.shop.db.one(
            "SELECT * FROM orders ORDER BY id DESC")
        self.assertEqual((order["kind"], order["product_kind"],
                          order["gb"], order["days"]),
                         ("renew", "dns", 5.0, 7))

    def test_custom_reserve_wallet(self):
        callback(self.shop, USER,
                 f"custom_renew:{self.service['id']}")
        text_msg(self.shop, "5")
        callback(self.shop, USER, "custom_days:dns:30")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER, f"custom_reserve:{nonce}")
        self.assertIn("رزرو تمدید", self.tg.messages[-1][1])
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        order = self.shop.db.one(
            "SELECT * FROM orders ORDER BY id DESC")
        self.assertEqual((order["kind"], order["status"]),
                         ("reserve", "reserved"))
        self.assertEqual(order["reserve_for_service_id"],
                         self.service["id"])


class TestDnsProduct(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()

    def add_dns_plan(self, panel_id=2, price=90000):
        cur = self.shop.db.run(
            "INSERT INTO plans(name,gb,days,price,category,panel_id,"
            "active,kind,devices) VALUES('DNS پایه',20,30,?,"
            "'عمومی',?,1,'dns',1)", (price, panel_id))
        return cur.lastrowid

    def test_admin_create_dns_plan(self):
        user = self.shop.db.ensure_user(ADMIN)
        self.shop.handle_admin_state(
            ADMIN, user, "DNS طلایی | dns | 20 | 30 | 90000 | عمومی | 2",
            "adm_plan_add", {})
        plan = self.shop.db.one("SELECT * FROM plans WHERE kind='dns'")
        self.assertIsNotNone(plan)
        self.assertEqual((plan["gb"], plan["price"]), (20, 90000))
        # wrong panel rejected in Persian
        self.shop.handle_admin_state(
            ADMIN, user, "DNS اشتباه | dns | 20 | 30 | 90000 | عمومی | 1",
            "adm_plan_add", {})
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM plans WHERE kind='dns'")["c"], 1)
        self.assertIn("ردوکس", self.tg.messages[-1][1])

    def test_wallet_buy_dns_delivers_addresses(self):
        pid = self.add_dns_plan()
        callback(self.shop, USER, f"plan:{pid}")
        self.assertIn("سرویس DNS", self.tg.messages[-1][1])
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        before = wallet(self.shop)
        callback(self.shop, USER, f"pay_wallet:{pid}:{nonce}")
        service = self.shop.db.one("SELECT * FROM services")
        self.assertEqual(service["kind"], "dns")
        self.assertEqual(service["gb"], 20)
        self.assertEqual(wallet(self.shop), before - 90000)
        texts = all_text(self.tg)
        self.assertIn("سرویس DNS شما آماده شد", texts)
        self.assertIn("185.51.200.2", texts)
        self.assertIn("https://dns.example/dns-query", texts)
        self.assertNotIn("must-not-be-stored", texts)
        details = json.loads(service["details"])
        self.assertEqual(details["primaryDns"], "185.51.200.2")
        self.assertNotIn("secretInternal", details)
        body = [c for c in self.transport.calls
                if c[0] == "POST" and c[1] == "/configs"][0][2]
        self.assertEqual(body["proto"], "dns")

    def test_dns_unavailable_no_charge(self):
        pid = self.add_dns_plan()
        self.transport.dns_error = "dns_unavailable"
        callback(self.shop, USER, f"plan:{pid}")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        before = wallet(self.shop)
        callback(self.shop, USER, f"pay_wallet:{pid}:{nonce}")
        self.assertEqual(wallet(self.shop), before)
        self.assertIsNone(self.shop.db.one("SELECT * FROM services"))
        self.assertIn("سرویس DNS ردوکس در دسترس نیست",
                      all_text(self.tg))

    def test_dns_service_actions(self):
        pid = self.add_dns_plan()
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (pid,))
        order = self.shop.create_order(
            USER, "buy", 90000, plan=plan, panel_id=2,
            paid_via="wallet")
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        service = self.shop.db.one("SELECT * FROM services")
        # pause / resume / reset / rotate via customer actions
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "pause", owner_id=USER)
        self.assertTrue(ok)
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "resume", owner_id=USER)
        self.assertTrue(ok)
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "reset", owner_id=USER)
        self.assertTrue(ok)
        ok, new_url = self.shop.revoke_service_link(
            USER, service["id"], owner_id=USER)
        self.assertTrue(ok)
        self.assertIn("/api/sub/", new_url)
        # renew (plan) extends the same config
        order2 = self.shop.create_order(
            USER, "renew", 90000, plan=plan, service=service,
            gb=20, days=30, panel_id=2, paid_via="wallet")
        ok, _ = self.shop.provision_order(order2["id"])
        self.assertTrue(ok)
        cfg = list(self.transport.configs.values())[0]
        self.assertEqual(cfg["limitGb"], 40)


class TestShopUi(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()

    def add_plan(self, kind, panel_id=2, name=None):
        cur = self.shop.db.run(
            "INSERT INTO plans(name,gb,days,price,category,panel_id,"
            "active,kind,devices) VALUES(?,?,?,?,?, ?,1,?,?)",
            (name or f"پلن {kind}", 0 if kind == "unlimited" else 10,
             30, 50000, "عمومی", panel_id, kind,
             2 if kind == "unlimited" else 1))
        return cur.lastrowid

    def test_categories_by_type_visibility(self):
        self.add_plan("metered", panel_id=1)
        self.add_plan("dns")
        user = self.shop.db.ensure_user(USER)
        self.shop.show_categories(USER, user)
        btns = buttons(self.tg)
        self.assertIn("📦 حجمی", btns)
        self.assertIn("🌐 DNS", btns)
        self.assertIn("🎛 حجم دلخواه", btns)  # metered legacy on
        self.assertNotIn("♾️ نامحدود", btns)
        self.assertNotIn("✈️ پروکسی", btns)
        # broken redox panel hides DNS category
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=0 WHERE id=2")
        self.shop.show_categories(USER, user)
        self.assertNotIn("🌐 DNS", buttons(self.tg))
        # kind listing
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=1 WHERE id=2")
        callback(self.shop, USER, "kindcat:dns")
        self.assertIn("پلن‌های DNS", self.tg.messages[-1][1])
        self.assertIn("پلن dns", buttons(self.tg))

    def test_empty_shop_friendly(self):
        self.shop.db.set_setting("custom_plan_enabled", "0")
        user = self.shop.db.ensure_user(USER)
        self.shop.show_categories(USER, user)
        self.assertIn("فعلاً پلنی برای فروش فعال نیست",
                      self.tg.messages[-1][1])

    def test_service_card_usage_bar(self):
        self.assertEqual(botmod.usage_bar(5 * botmod.GB,
                                          10 * botmod.GB),
                         "▓▓▓▓▓░░░░░ 50٪")
        enable_custom(self.shop, "dns", 10000)
        nonce = custom_flow_to_preview(self.shop, "dns", "10", 30)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        service = self.shop.db.one("SELECT * FROM services")
        cfg = list(self.transport.configs.values())[0]
        cfg["usedGb"] = 2.5
        callback(self.shop, USER, f"svc:{service['id']}")
        text = self.tg.messages[-1][1]
        self.assertIn("🌐", text)
        self.assertIn("DNS", text)
        self.assertIn("▓", text)
        self.assertIn("25٪", text)
        self.assertIn("باقی‌مانده", text)
        self.assertIn("185.51.200.2", text)
        self.assertIn("وضعیت: فعال", text)

    def test_admin_dashboard_panels_and_progress(self):
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=1, last_credit_gb=221"
            " WHERE id=2")
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=0 WHERE id=1")
        admin = self.shop.db.ensure_user(ADMIN)
        self.shop.show_admin(ADMIN, admin)
        text = self.tg.messages[-1][1]
        self.assertIn("راه‌اندازی:", text)
        self.assertIn("/۶", text.replace("6", "۶"))
        self.assertIn("🚨 خراب", text)
        self.assertIn("✅ سالم", text)
        self.assertIn("اعتبار ردوکس: 221 گیگ", text)

    def test_schema_12_and_settings_seeded(self):
        self.assertEqual(self.shop.db.meta_get("schema_version"),
                         "12")
        cols = [r[1] for r in self.shop.db.conn.execute(
            "PRAGMA table_info(panels)")]
        self.assertIn("last_credit_gb", cols)
        for kind in botmod.CUSTOM_KINDS:
            self.assertIn(f"custom_{kind}_price_per_gb",
                          botmod.SETTING_DEFS)
            self.assertIn(f"custom_{kind}_price_per_gb",
                          botmod.DEFAULT_SETTINGS)


class TestCustomGatewayAndReserveCard(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.transport = make_shop()

    def test_gateway_custom_buy(self):
        enable_custom(self.shop, "proxy", 10000)
        self.shop.active_gateways = lambda: ["zarinpal"]
        started = {}
        def fake_start(chat_id, user, order, name):
            started.update(order=dict(order), name=name)
            return True
        self.shop.start_gateway_payment = fake_start
        nonce = custom_flow_to_preview(self.shop, "proxy", "5", 30)
        self.assertIn("custom_pay:gateway", buttons(self.tg))
        callback(self.shop, USER,
                 f"custom_pay:gateway:{nonce}:zarinpal")
        self.assertEqual(started["name"], "zarinpal")
        self.assertEqual(started["order"]["product_kind"], "proxy")
        self.assertEqual(started["order"]["amount"], 50000)
        self.assertEqual(started["order"]["gb"], 5)

    def test_card_reserve_custom_renew(self):
        enable_custom(self.shop, "proxy", 10000)
        nonce = custom_flow_to_preview(self.shop, "proxy", "10", 30)
        callback(self.shop, USER, f"custom_pay:wallet:{nonce}")
        service = self.shop.db.one("SELECT * FROM services")
        callback(self.shop, USER, f"custom_renew:{service['id']}")
        text_msg(self.shop, "5")
        callback(self.shop, USER, "custom_days:proxy:30")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER, f"custom_reserve:{nonce}")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        nonce = self.shop.db.state_data(user)["nonce"]
        callback(self.shop, USER, f"custom_pay:card:{nonce}")
        order = self.shop.db.one(
            "SELECT * FROM orders ORDER BY id DESC")
        self.assertEqual((order["kind"], order["status"],
                          order["product_kind"]),
                         ("reserve", "awaiting_receipt", "proxy"))
        # admin approval parks it as reserved; activation extends
        self.shop.db.run(
            "UPDATE orders SET status='pending_review' WHERE id=?",
            (order["id"],))
        callback(self.shop, ADMIN, f"adm_approve:{order['id']}")
        order = self.shop.db.one("SELECT * FROM orders WHERE id=?",
                                 (order["id"],))
        self.assertEqual(order["status"], "reserved")
        self.shop.db.run(
            "UPDATE orders SET status='provisioning' WHERE id=?",
            (order["id"],))
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        proxy = list(self.transport.proxies.values())[0]
        self.assertEqual(proxy["limitGb"], 15)


if __name__ == "__main__":
    unittest.main()
