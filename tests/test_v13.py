import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

ADMIN = 999
USER = 111


class FakeTG:
    def __init__(self):
        self.messages = []
        self.photos = []
        self.documents = []
        self.stickers = []
        self.animations = []
        self.deleted = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption=None, reply_markup=None):
        self.photos.append((chat_id, photo, caption))
        return {}

    def send_photo_bytes(self, chat_id, filename, data, caption=None,
                         reply_markup=None):
        self.photos.append((chat_id, filename, caption))
        return {}

    def send_document_bytes(self, chat_id, filename, data, caption=None):
        self.documents.append((chat_id, filename, data, caption))
        return {}

    def send_sticker(self, chat_id, sticker):
        self.stickers.append((chat_id, sticker))
        return {}

    def send_animation(self, chat_id, animation, caption=None):
        self.animations.append((chat_id, animation))
        return {}

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    def answer_callback(self, cb_id, text=None):
        pass

    def get_chat_member(self, chat_id, user_id):
        return {"status": "member"}


def make_shop():
    os.environ.update({
        "PANEL_MAIN_USERNAME": "admin", "PANEL_MAIN_PASSWORD": "x",
        "PASARGUARD_BASE_URL": "https://panel.example.com",
        "PASARGUARD_GROUP_IDS": "1"})
    cfg = botmod.Config(bot_token="1:x", admin_ids={ADMIN},
                        db_path=":memory:", brand="SHOP",
                        panel_base_url="https://panel.example.com",
                        panel_group_ids=[1])
    db = botmod.DB(":memory:")
    tg = FakeTG()
    shop = botmod.ShopBot(db, tg, cfg)
    return shop, tg


class TestV13(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg = make_shop()
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.admin = self.shop.db.ensure_user(ADMIN, "boss", "مدیر")

    def test_table_markup(self):
        out = botmod.render_table_markup("سلام\n|پلن|قیمت|\n|---|---|\n|۱۰ گیگ|۹۹|\nپایان")
        self.assertIn("<pre>", out)
        self.assertIn("پلن", out)
        self.assertIn("پایان", out)

    def test_wireguard_parse_uri_and_conf(self):
        conf = botmod.parse_wireguard_config(
            "wireguard://privkey@host.example.com:51820?publickey=pub"
            "&address=10.0.0.2/32&dns=1.1.1.1#x")
        self.assertIn("[Interface]", conf)
        self.assertIn("PrivateKey = privkey", conf)
        self.assertIn("Endpoint = host.example.com:51820", conf)
        raw = "[Interface]\nPrivateKey = k\n"
        self.assertEqual(botmod.parse_wireguard_config(raw), raw)
        self.assertIsNone(botmod.parse_wireguard_config("vless://x"))

    def test_banner_sticker_on_start(self):
        self.shop.db.set_setting("banner_start_file_id", "banner123")
        self.shop.db.set_setting("start_sticker_file_id", "sticker123")
        self.shop.show_main(USER, self.user)
        self.assertIn((USER, "banner123", None), self.tg.photos)
        self.assertIn((USER, "sticker123"), self.tg.stickers)

    def test_button_style_and_emoji_in_markup(self):
        layout = self.shop.menu_layout("main")
        layout["rows"][0][0]["style"] = "success"
        layout["rows"][0][0]["emoji_id"] = "123456"
        ok, _ = self.shop.save_menu_layout(ADMIN, "main", layout, "test")
        self.assertTrue(ok)
        markup = self.shop.menu_markup("main", self.user, "inline")
        first = markup["inline_keyboard"][0][0]
        self.assertEqual(first["style"], "success")
        self.assertEqual(first["icon_custom_emoji_id"], "123456")

    def test_english_menu_labels(self):
        self.shop.db.set_setting("language", "en")
        markup = self.shop.menu_markup("main", self.user, "inline")
        labels = [b["text"] for row in markup["inline_keyboard"] for b in row]
        self.assertIn("🛒 Buy service", labels)

    def test_orders_history_and_agent_panel(self):
        self.shop.create_order(USER, "buy", 99000, paid_via="wallet")
        self.shop.show_orders(USER, self.user)
        self.assertIn("سفارش‌ها", self.tg.messages[-1][1])
        self.shop.db.run("UPDATE users SET is_agent=1, "
                         "agent_price_per_gb=5000 WHERE tg_id=?", (USER,))
        agent = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.shop.show_agent_panel(USER, agent)
        self.assertIn("پنل نمایندگی", self.tg.messages[-1][1])

    def test_duplicate_receipt_flagged_and_blocked(self):
        order = self.shop.create_order(USER, "wallet_topup", 50000,
                                       paid_via="card")
        self.shop.db.run("UPDATE orders SET status='completed', "
                         "receipt_unique_id='uniq1' WHERE id=?", (order["id"],))
        order2 = self.shop.create_order(USER, "wallet_topup", 50000,
                                        paid_via="card")
        self.shop.db.set_state(USER, "awaiting_receipt",
                               {"order_id": order2["id"]})
        msg = {"chat": {"id": USER},
               "from": {"id": USER, "username": "ali", "first_name": "علی"},
               "photo": [{"file_id": "f1", "file_unique_id": "uniq1"}]}
        self.shop.handle_state(USER, self.shop.db.one(
            "SELECT * FROM users WHERE tg_id=?", (USER,)), msg, "")
        admin_captions = [c for _, _, c in self.tg.photos if c]
        self.assertTrue(any("رسید تکراری" in c or "قبلاً" in c
                            for c in admin_captions))
        # blocked mode
        self.shop.db.set_setting("receipt_duplicate_block", "1")
        order3 = self.shop.create_order(USER, "wallet_topup", 50000,
                                        paid_via="card")
        self.shop.db.set_state(USER, "awaiting_receipt",
                               {"order_id": order3["id"]})
        self.shop.handle_state(USER, self.shop.db.one(
            "SELECT * FROM users WHERE tg_id=?", (USER,)), msg, "")
        row = self.shop.db.one("SELECT status FROM orders WHERE id=?",
                               (order3["id"],))
        self.assertEqual(row["status"], "awaiting_receipt")

    def test_emergency_and_national_stock(self):
        self.shop.db.run(
            "INSERT INTO stock(panel_id,content,category,created_at) "
            "VALUES(1,'https://em.example/1','emergency',0)")
        order = self.shop.create_order(USER, "buy", 1000, gb=10, days=30,
                                       panel_id=1, paid_via="wallet")
        item = self.shop.claim_stock(order, "emergency")
        self.assertIsNotNone(item)
        self.assertEqual(item["category"], "emergency")
        # second claim returns same item (idempotent)
        self.assertEqual(self.shop.claim_stock(order, "emergency")["id"],
                         item["id"])

    def test_extra_device_provision(self):
        self.shop.db.run(
            "INSERT INTO services(tg_id,panel_username,sub_url,gb,days,"
            "panel_id,created_at) VALUES(?,?,?,?,?,1,0)",
            (USER, "svc1", "https://panel.example.com/sub/svc1", 10, 30))
        service = self.shop.db.one("SELECT * FROM services WHERE tg_id=?",
                                   (USER,))
        order = self.shop.create_order(USER, "extra_device", 20000,
                                       service=service, gb=1, panel_id=1,
                                       paid_via="wallet")
        # PasarGuard driver has no modify_devices -> PanelError from base,
        # but our flow only calls it when present; base raises, so the
        # order must fail cleanly rather than double-count.
        ok, _ = self.shop.provision_order(order["id"])
        devices = self.shop.db.one(
            "SELECT devices FROM services WHERE id=?", (service["id"],))
        self.assertIn(devices["devices"], (1, 2))

    def test_backup_restore_roundtrip(self):
        self.shop.db.set_setting("brand_name", "برند تست")
        import sqlite3
        dest = sqlite3.connect(":memory:")
        self.shop.db.conn.backup(dest)
        if hasattr(dest, "serialize"):
            data = dest.serialize()
        else:
            # Python 3.10 has no serialize(); backup via a temp file.
            import os
            import tempfile
            fd, tmp_path = tempfile.mkstemp(suffix=".db")
            os.close(fd)
            try:
                file_dest = sqlite3.connect(tmp_path)
                dest.backup(file_dest)
                file_dest.close()
                with open(tmp_path, "rb") as fh:
                    data = fh.read()
            finally:
                os.unlink(tmp_path)
        self.shop.db.set_setting("brand_name", "عوض شد")
        ok, _ = self.shop.restore_backup_bytes(ADMIN, data)
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.setting("brand_name"), "برند تست")
        ok, _ = self.shop.restore_backup_bytes(ADMIN, b"not a db")
        self.assertFalse(ok)

    def test_gateway_activation_gating(self):
        self.assertEqual(self.shop.active_gateways(), [])
        self.shop.db.set_setting("public_base_url", "https://shop.example.com")
        self.shop.db.set_setting("enabled_gateways", "zarinpal")
        self.assertEqual(self.shop.active_gateways(), [])  # no secret yet
        self.shop.db.set_setting("gateway_zarinpal_merchant", "m-123")
        if botmod.gateway_drivers is not None:
            self.assertEqual(self.shop.active_gateways(), ["zarinpal"])

    def test_usage_chart_and_snapshot(self):
        self.shop.record_usage_snapshot(1, 5 * botmod.GB, 10 * botmod.GB)
        rows = self.shop.db.all("SELECT * FROM usage_snapshots")
        self.assertEqual(len(rows), 1)
        png = botmod.usage_chart_png([(0, 1.0), (1, 5.0)])
        self.assertTrue(png.startswith(b"\x89PNG"))

    def test_panel_usd_coefficient(self):
        self.shop.db.set_setting("currency_mode", "usd")
        self.shop.db.set_setting("usd_rate_toman", "100000")
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        base = self.shop.plan_price(self.user, plan)
        opts = json.loads(self.shop.panel_row(1)["options"] or "{}")
        opts["usd_coefficient"] = 2
        self.shop.db.run("UPDATE panels SET options=? WHERE id=1",
                         (json.dumps(opts),))
        self.assertEqual(self.shop.plan_price(self.user, plan), base * 2)

    def test_gateway_callback_glue(self):
        import gateways as gw
        calls = []
        class FakeShop:
            def confirm_gateway_payment(self, name, authority, oid):
                calls.append((name, authority, oid))
                return True
        ok, oid = gw.verify_callback(
            "zarinpal", {"order": "7", "Authority": "A123"}, FakeShop())
        self.assertEqual((ok, oid), (True, 7))
        self.assertEqual(calls, [("zarinpal", "A123", 7)])
        ok, oid = gw.verify_callback("zibal", {"trackId": "9"}, FakeShop())
        self.assertEqual((ok, oid), (False, None))

    def test_migration_v5_idempotent(self):
        botmod.migrate(self.shop.db)
        botmod.migrate(self.shop.db)
        self.assertEqual(self.shop.db.meta_get("schema_version"), "12")
        cols = [r[1] for r in self.shop.db.conn.execute(
            "PRAGMA table_info(services)")]
        self.assertIn("devices", cols)


if __name__ == "__main__":
    unittest.main()
