import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

GB = 1024 ** 3
ADMIN = 999
USER = 111


class FakeTG:
    def __init__(self):
        self.messages = []
        self.photos = []
        self.documents = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption="", reply_markup=None):
        self.photos.append((chat_id, photo, caption))
        return {}

    def send_document_bytes(self, chat_id, filename, data, caption=""):
        self.documents.append((chat_id, filename, data))
        return {}

    def answer_callback(self, cb_id, text=""):
        pass


class FakePanel:
    """Stateful PasarGuard-shaped mock behind the driver transport."""
    def __init__(self):
        self.users = {}
        self.create_calls = 0
        self.fail = False

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        if self.fail:
            return 500, {"detail": "boom"}, {}
        if url.endswith("/api/admin/token"):
            return 200, {"access_token": "jwt"}, {}
        if method == "POST" and url.endswith("/api/user"):
            self.create_calls += 1
            u = dict(json_body)
            u.update(used_traffic=0, status="active",
                     subscription_url=f"https://panel.example.com/sub/{u['username']}")
            self.users[u["username"]] = u
            return 201, u, {}
        username = url.rstrip("/").split("/")[-1]
        if method == "GET" and username in self.users:
            return 200, self.users[username], {}
        if method == "PUT" and username in self.users:
            self.users[username].update(json_body)
            return 200, self.users[username], {}
        if method == "DELETE" and username in self.users:
            del self.users[username]
            return 200, {}, {}
        if method == "POST" and url.endswith("/reset"):
            name = url.split("/")[-2]
            if name in self.users:
                self.users[name]["used_traffic"] = 0
                return 200, self.users[name], {}
        return 404, {"detail": "not found"}, {}


def make_bot():
    os.environ.update({
        "PANEL_MAIN_USERNAME": "admin", "PANEL_MAIN_PASSWORD": "x",
        "PASARGUARD_BASE_URL": "https://panel.example.com",
        "PASARGUARD_GROUP_IDS": "1",
    })
    os.environ.pop("PANEL_MAIN_TOKEN", None)
    cfg = botmod.Config(bot_token="0:x", admin_ids={ADMIN},
                        db_path=":memory:", brand="فروشگاه نمونه",
                        panel_base_url="https://panel.example.com",
                        panel_group_ids=[1])
    db = botmod.DB(":memory:")
    tg = FakeTG()
    panel = FakePanel()
    shop = botmod.ShopBot(db, tg, cfg, transport=panel)
    db.run("UPDATE panels SET allow_lan=1")
    db.set_setting("card_number", "6037000000000000")
    db.set_setting("card_name", "نام نمونه")
    return shop, tg, panel


def plan_row(shop, name="پلن تست"):
    return shop.db.one("SELECT * FROM plans WHERE name=?", (name,)) or \
        shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")


class BotTestBase(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.panel = make_bot()
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.plan = plan_row(self.shop)


class TestMoneyPaths(BotTestBase):
    def test_approval_idempotent(self):
        order = self.shop.create_order(USER, "buy", self.plan["price"],
                                       plan=self.plan, paid_via="card")
        self.shop.db.run("UPDATE orders SET status='pending_review' WHERE id=?",
                         (order["id"],))
        ok1, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        ok2, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok1 and ok2)
        self.assertEqual(self.panel.create_calls, 1)
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM services WHERE order_id=?",
            (order["id"],))["c"], 1)

    def test_wallet_purchase_and_double_tap(self):
        self.shop.db.run("UPDATE plans SET active=1 WHERE id=?",
                         (self.plan["id"],))
        self.shop.wallet_change(USER, 500_000, "seed")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        nonce = "n1"
        self.shop.db.set_state(USER, "checkout", {"nonce": nonce})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.checkout_wallet(USER, user, self.plan["id"], nonce)
        balance_after = self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"]
        self.assertEqual(balance_after, 500_000 - self.plan["price"])
        # double-tap with same nonce: no second charge
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.checkout_wallet(USER, user, self.plan["id"], nonce)
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"],
            balance_after)
        self.assertEqual(self.panel.create_calls, 1)

    def test_wallet_refund_on_panel_failure(self):
        self.shop.wallet_change(USER, 500_000, "seed")
        self.panel.fail = True
        self.shop.db.set_state(USER, "checkout", {"nonce": "n2"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.checkout_wallet(USER, user, self.plan["id"], "n2")
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], 500_000)

    def test_topup_credited_once(self):
        order = self.shop.create_order(USER, "wallet_topup", 100_000, paid_via="card")
        self.shop.db.run("UPDATE orders SET status='pending_review' WHERE id=?",
                         (order["id"],))
        self.shop.provision_order(order["id"], actor=ADMIN)
        self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], 100_000)


class TestRenewal(BotTestBase):
    def _service(self):
        order = self.shop.create_order(USER, "buy", self.plan["price"],
                                       plan=self.plan, paid_via="wallet")
        self.shop.db.run("UPDATE orders SET status='provisioning' WHERE id=?", (order["id"],))
        self.shop.provision_order(order["id"])
        return self.shop.db.one("SELECT * FROM services WHERE order_id=?",
                                (order["id"],))

    def test_renewal_extends_from_expiry_once(self):
        service = self._service()
        before = self.panel.users[service["panel_username"]]
        old_expire, old_limit = before["expire"], before["data_limit"]
        order = self.shop.create_order(USER, "renew", self.plan["price"],
                                       plan=self.plan, service=service,
                                       gb=self.plan["gb"], days=self.plan["days"],
                                       paid_via="wallet")
        self.shop.db.run("UPDATE orders SET status='provisioning' WHERE id=?", (order["id"],))
        self.shop.provision_order(order["id"])
        self.shop.provision_order(order["id"])  # retry must not double-extend
        after = self.panel.users[service["panel_username"]]
        self.assertEqual(after["expire"], old_expire + self.plan["days"] * 86400)
        self.assertEqual(after["data_limit"], old_limit + int(self.plan["gb"] * GB))

    def test_reserve_activates_only_when_expired(self):
        service = self._service()
        order = self.shop.create_order(USER, "reserve", self.plan["price"],
                                       plan=self.plan, service=service,
                                       gb=self.plan["gb"], days=self.plan["days"],
                                       paid_via="wallet", reserve_for=service["id"])
        self.shop.db.run("UPDATE orders SET status='reserved' WHERE id=?",
                         (order["id"],))
        self.shop._activate_reserves()
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM orders WHERE id=?", (order["id"],))["status"],
            "reserved")
        # expire the service on the panel
        self.panel.users[service["panel_username"]]["expire"] = int(time.time()) - 10
        self.shop._activate_reserves()
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM orders WHERE id=?", (order["id"],))["status"],
            "completed")


class TestReceiptFlow(BotTestBase):
    def msg(self, text="", photo=None):
        m = {"chat": {"id": USER}, "from": {"id": USER, "username": "ali",
                                            "first_name": "علی"}, "text": text}
        if photo:
            m["photo"] = [{"file_id": photo}]
        return m

    def test_state_transitions(self):
        self.shop.handle_message(self.msg("/start"))
        order = self.shop.create_order(USER, "buy", self.plan["price"],
                                       plan=self.plan, paid_via="card")
        self.shop.start_card_payment(USER, self.user, order)
        self.shop.handle_message(self.msg("1234"))
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        self.assertEqual(row["card_last4"], "1234")
        self.shop.handle_message(self.msg(photo="file123"))
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        self.assertEqual(row["status"], "pending_review")
        # duplicate receipt ignored (state cleared)
        self.shop.handle_message(self.msg(photo="file456"))
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        self.assertEqual(row["receipt_file_id"], "file123")


class TestCodesAndPricing(BotTestBase):
    def test_discount_and_gift(self):
        self.shop.db.run(
            "INSERT INTO codes(code,kind,percent,amount,max_uses,created_at)"
            " VALUES('OFF20','discount',20,0,5,?)", (int(time.time()),))
        price, err = self.shop.apply_discount_code("OFF20", 100_000)
        self.assertEqual((price, err), (80_000, None))
        self.shop.db.run(
            "INSERT INTO codes(code,kind,percent,amount,max_uses,created_at)"
            " VALUES('GIFT1','gift',0,50000,1,?)", (int(time.time()),))
        ok, _ = self.shop.redeem_gift_code(USER, "GIFT1")
        self.assertTrue(ok)
        ok, _ = self.shop.redeem_gift_code(USER, "GIFT1")
        self.assertFalse(ok)  # exhausted
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], 50_000)

    def test_agent_and_usd_pricing(self):
        self.shop.db.run(
            "UPDATE users SET is_agent=1, agent_price_per_gb=5000 WHERE tg_id=?",
            (USER,))
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(self.shop.plan_price(user, self.plan),
                         int(self.plan["gb"] * 5000))
        self.shop.db.run("UPDATE users SET is_agent=0 WHERE tg_id=?", (USER,))
        self.shop.db.set_setting("currency_mode", "usd")
        self.shop.db.set_setting("usd_rate_toman", "100000")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(self.shop.plan_price(user, self.plan),
                         int(self.plan["price_usd"] * 100000))

    def test_reminder_selection(self):
        import panels as pmod
        info = pmod.ServiceInfo(username="x", sub_url="",
                                used_bytes=9 * GB, limit_bytes=10 * GB,
                                expire_ts=int(time.time()) + 2 * 86400)
        row = {"reminded_expiry": 0, "reminded_traffic": 0}
        self.assertEqual(self.shop.reminder_candidates(info, row),
                         ["expiry", "traffic"])
        row = {"reminded_expiry": 1, "reminded_traffic": 0}
        self.assertEqual(self.shop.reminder_candidates(info, row), ["traffic"])
        row = {"reminded_expiry": 1, "reminded_traffic": 1}
        self.assertEqual(self.shop.reminder_candidates(info, row), [])


class TestAdminUsers(BotTestBase):
    def test_manual_add_then_start_links(self):
        self.shop.admin_add_user(ADMIN, 555, "sara", "مشتری حضوری")
        user = self.shop.db.ensure_user(555, "sara", "سارا")
        self.assertEqual(user["note"], "مشتری حضوری")
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM users WHERE tg_id=555")["c"], 1)

    def test_admin_create_and_attach(self):
        self.shop.admin_add_user(ADMIN, 555)
        ok, msg = self.shop.admin_create_service(ADMIN, 555, 1, gb=10, days=30,
                                                 price_mode="free")
        self.assertTrue(ok, msg)
        service = self.shop.db.one("SELECT * FROM services WHERE tg_id=555")
        self.assertIsNotNone(service)
        # attach an existing panel user to another customer
        self.panel.users["external1"] = {
            "username": "external1", "used_traffic": 0,
            "data_limit": 10 * GB, "expire": int(time.time()) + 86400,
            "status": "active",
            "subscription_url": "https://panel.example.com/sub/external1"}
        ok, msg = self.shop.admin_attach_service(ADMIN, USER, 1, "external1")
        self.assertTrue(ok, msg)
        ok, _ = self.shop.admin_attach_service(ADMIN, USER, 1, "missing_user")
        self.assertFalse(ok)

    def test_wallet_adjust_audit_and_ban(self):
        self.shop.admin_adjust_wallet(ADMIN, USER, 70_000, "شارژ دستی")
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], 70_000)
        self.assertIsNotNone(self.shop.db.one(
            "SELECT * FROM audit WHERE action='wallet_adjust'"))
        self.shop.admin_set_ban(ADMIN, USER, True)
        before = len(self.tg.messages)
        self.shop.handle_message({"chat": {"id": USER},
                                  "from": {"id": USER}, "text": "/start"})
        self.assertTrue(any("محدود" in m[1] for m in self.tg.messages[before:]))

    def test_non_admin_blocked(self):
        self.shop.handle_callback({
            "id": "1", "data": "adm_users",
            "from": {"id": USER, "username": "ali"},
            "message": {"chat": {"id": USER}}})
        self.assertTrue(any("فقط مدیریت" in m[1] for m in self.tg.messages))

    def test_setup_code_single_use(self):
        import hashlib
        code = "testcode123"
        self.shop.db.meta_set("setup_code_hash",
                              hashlib.sha256(code.encode()).hexdigest())
        self.shop.db.meta_set("setup_code_expiry", int(time.time()) + 600)
        msg = {"chat": {"id": 777}, "from": {"id": 777}, "text": f"/setup {code}"}
        self.shop.handle_message(msg)
        self.assertTrue(self.shop.is_admin(777))
        msg2 = {"chat": {"id": 778}, "from": {"id": 778}, "text": f"/setup {code}"}
        self.shop.handle_message(msg2)
        self.assertFalse(self.shop.is_admin(778))


class TestStock(BotTestBase):
    def test_manual_stock_atomic_claim(self):
        self.shop.db.run(
            "INSERT INTO panels(id,name,type,base_url,cred_ref,created_at)"
            " VALUES(2,'انبار','manual','','MAIN',?)", (int(time.time()),))
        self.shop.db.run(
            "INSERT INTO stock(panel_id,content,created_at) VALUES(2,?,?)",
            ("https://panel.example.com/sub/stock1", int(time.time())))
        plan = dict(self.plan)
        plan["panel_id"] = 2
        order = self.shop.create_order(USER, "buy", 1000, plan=plan,
                                       panel_id=2, paid_via="wallet")
        self.shop.db.run("UPDATE orders SET status='provisioning' WHERE id=?", (order["id"],))
        ok, _ = self.shop.provision_order(order["id"])
        self.assertTrue(ok)
        order2 = self.shop.create_order(USER, "buy", 1000, plan=plan,
                                        panel_id=2, paid_via="wallet")
        self.shop.db.run("UPDATE orders SET status='provisioning' WHERE id=?", (order2["id"],))
        ok, _ = self.shop.provision_order(order2["id"])
        self.assertFalse(ok)  # out of stock, retryable


class TestExtras(BotTestBase):
    def test_custom_plan_tiered_price(self):
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        # 100GB tier: per_gb 9000*0.7=6300, 30 days*1500
        self.assertEqual(self.shop.custom_plan_price(user, 100, 30),
                         100 * 6300 + 30 * 1500)

    def test_wallet_transfer(self):
        self.shop.wallet_change(USER, 100_000, "seed")
        ok, _ = self.shop.transfer_wallet(USER, 222, 40_000)
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=222")["wallet"], 40_000)
        ok, _ = self.shop.transfer_wallet(USER, 222, 999_999)
        self.assertFalse(ok)

    def test_first_purchase_and_cashback(self):
        self.shop.db.run("UPDATE plans SET active=1 WHERE id=?",
                         (self.plan["id"],))
        self.shop.db.set_setting("first_purchase_discount_percent", "10")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(self.shop.plan_price(user, self.plan),
                         int(self.plan["price"] * 0.9))
        self.shop.db.set_setting("cashback_percent", "5")
        self.shop.wallet_change(USER, 500_000, "seed")
        self.shop.db.set_state(USER, "checkout", {"nonce": "cb"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.checkout_wallet(USER, user, self.plan["id"], "cb")
        expected = 500_000 - int(self.plan["price"] * 0.9) + \
            int(self.plan["price"] * 0.9) * 5 // 100
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], expected)

    def test_maintenance_and_wheel(self):
        self.shop.db.set_setting("maintenance_mode", "1")
        self.shop.handle_message({"chat": {"id": USER},
                                  "from": {"id": USER}, "text": "/start"})
        self.assertTrue(any("به‌روزرسانی" in m[1] for m in self.tg.messages))
        self.shop.db.set_setting("maintenance_mode", "0")
        self.shop.db.set_setting("wheel_enabled", "1")
        self.shop.db.set_setting("wheel_prizes_toman", "7000")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.spin_wheel(USER, user)
        self.shop.spin_wheel(USER, user)  # daily limit
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"], 7000)


if __name__ == "__main__":
    unittest.main()
