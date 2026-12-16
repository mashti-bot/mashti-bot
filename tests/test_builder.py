import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

ADMIN = 999
USER = 111
USER2 = 222
BUILDER_TOKEN = "100000001:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-NO"
TOKEN1 = "200000002:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN"
TOKEN2 = "300000003:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN"
TOKEN3 = "400000004:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN"


class FakeBotTG:
    def __init__(self, token, username=None, display="ربات نمونه"):
        self.token = token
        self.username = username
        self.display = display
        self.messages = []
        self.documents = []
        self.deleted = []
        self.updates = []
        self.updates_error = None
        self.commands_set = False
        self.description = ""

    def get_me(self):
        if not self.username:
            raise botmod.HttpError(401, {"ok": False})
        return {"id": int(self.token.split(":")[0]),
                "username": self.username, "first_name": self.display,
                "is_bot": True}

    def set_commands(self):
        self.commands_set = True

    def set_description(self, description):
        self.description = description

    def set_short_description(self, description):
        self.short_description = description

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption="", reply_markup=None):
        self.messages.append((chat_id, caption, reply_markup))
        return {}

    def send_document_bytes(self, chat_id, filename, data, caption=""):
        self.documents.append((chat_id, filename, data, caption))
        return {}

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def answer_callback(self, cb_id, text=""):
        pass

    def get_updates(self, offset, timeout):
        if self.updates_error:
            raise self.updates_error
        out = [u for u in self.updates if u["update_id"] >= offset]
        return out

    def get_chat_member(self, chat_id, user_id):
        return {"status": "member"}


class BuilderBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.fakes = {
            BUILDER_TOKEN: FakeBotTG(BUILDER_TOKEN, "BuilderSampleBot"),
            TOKEN1: FakeBotTG(TOKEN1, "ShopOneBot", "فروشگاه یک"),
            TOKEN2: FakeBotTG(TOKEN2, "ShopTwoBot", "فروشگاه دو"),
            TOKEN3: FakeBotTG(TOKEN3, "ShopThreeBot", "فروشگاه سه"),
        }
        self.factory = lambda token: self.fakes.setdefault(
            token, FakeBotTG(token))
        cfg = botmod.Config(
            bot_token=BUILDER_TOKEN, admin_ids={ADMIN},
            admin_ids_ordered=[ADMIN], db_path=str(root / "builder.db"),
            brand="فروشگاه نمونه", builder_mode=True,
            tenants_dir=str(root / "tenants"))
        self.db = botmod.DB(cfg.db_path)
        self.tg = self.fakes[BUILDER_TOKEN]
        self.bot = botmod.ShopBot(self.db, self.tg, cfg,
                                  telegram_factory=self.factory)
        self.db.set_setting("card_number", "6037000000000000")
        self.db.set_setting("card_name", "نام نمونه")
        self.user = self.db.ensure_user(USER, "ali", "علی")

    def tearDown(self):
        self.tmp.cleanup()

    def msg(self, tg_id, text, message_id=77):
        self.bot.handle_message({
            "message_id": message_id, "from": {"id": tg_id,
                                               "username": "u",
                                               "first_name": "کاربر"},
            "chat": {"id": tg_id}, "text": text})

    def cb(self, tg_id, data):
        self.bot.handle_callback({
            "id": "1", "from": {"id": tg_id, "username": "u",
                                "first_name": "کاربر"},
            "message": {"chat": {"id": tg_id}}, "data": data})

    def create_bot(self, tg_id=USER, token=TOKEN1, brand="فروشگاه من"):
        self.cb(tg_id, "builder_create")
        self.msg(tg_id, token)
        self.msg(tg_id, brand)
        tenant = self.db.one(
            "SELECT * FROM tenants WHERE owner_id=? ORDER BY id DESC",
            (tg_id,))
        self.cb(tg_id, f"builder_confirm:{tenant['id']}")
        return self.bot.tenant_row(tenant["id"])

    def texts(self, fake=None):
        return "\n".join(t for _, t, _ in (fake or self.tg).messages)


class TestCreationFlow(BuilderBase):
    def test_builder_menu_and_guide(self):
        self.msg(USER, "/start")
        self.assertIn("ربات‌ساز", self.texts())
        markup = self.tg.messages[-1][2]
        labels = [b["text"] for row in markup["inline_keyboard"]
                  for b in row]
        self.assertIn("🤖 ساخت ربات من", labels)
        self.assertIn("📦 ربات‌های من", labels)
        self.cb(USER, "builder_guide")
        self.assertIn("BotFather", self.texts())

    def test_full_creation_delivery_and_isolation(self):
        tenant = self.create_bot()
        self.assertEqual(tenant["status"], "active")
        self.assertEqual(tenant["username"], "ShopOneBot")
        self.assertTrue(Path(tenant["db_path"]).exists())
        # token message deleted, token never echoed/audited/stated
        self.assertIn((USER, 77), self.tg.deleted)
        self.assertNotIn(TOKEN1, self.texts())
        audits = " ".join(r["details"] for r in
                          self.db.all("SELECT details FROM audit"))
        self.assertNotIn(TOKEN1, audits)
        state = self.db.one("SELECT state_data FROM users WHERE tg_id=?",
                            (USER,))["state_data"]
        self.assertNotIn(TOKEN1, state)
        # delivery + welcome from tenant bot + commands/description
        self.assertIn("رباتت آماده‌ست", self.texts())
        tenant_fake = self.fakes[TOKEN1]
        self.assertTrue(tenant_fake.commands_set)
        self.assertIn("خوش آمدید", self.texts(tenant_fake))
        # owner is admin of own bot, not of builder; brand seeded
        shop = self.bot.make_tenant_bot(tenant)
        self.assertTrue(shop.is_admin(USER))
        self.assertFalse(shop.is_admin(USER2))
        self.assertEqual(shop.brand(), "فروشگاه من")
        self.assertFalse(shop.builder_mode)
        self.assertTrue(shop.db.one("SELECT COUNT(*) c FROM plans")["c"])

    def test_invalid_builder_and_duplicate_token(self):
        self.cb(USER, "builder_create")
        self.msg(USER, "not-a-token")
        self.assertIn("قالب توکن", self.texts())
        self.msg(USER, BUILDER_TOKEN)
        self.assertIn("خود ربات‌ساز", self.texts())
        self.msg(USER, "999999999:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN-NO")
        self.assertIn("تأیید نشد", self.texts())
        tenant = self.create_bot()
        self.assertEqual(tenant["status"], "active")
        # another user cannot register the same token
        self.db.set_setting("builder_max_bots_per_user", "5")
        self.cb(USER2, "builder_create")
        self.msg(USER2, TOKEN1)
        self.assertIn("قبلاً توسط کاربر دیگری", self.texts())

    def test_quota_and_rate_limit(self):
        self.create_bot()
        self.cb(USER, "builder_create")
        self.assertIn("سقف 1 ربات", self.texts())
        self.db.set_setting("builder_max_bots_per_user", "5")
        for _ in range(5):
            self.bot.rate_limited(USER2, "builder_create", limit=5)
        self.cb(USER2, "builder_create")
        self.msg(USER2, TOKEN2)
        self.assertIn("زیاد شده", self.texts())


class TestPricing(BuilderBase):
    def test_creation_price_wallet_charge(self):
        self.db.set_setting("builder_creation_price", "50000")
        self.bot.wallet_change(USER, 80000, "seed")
        tenant = self.create_bot()
        self.assertEqual(tenant["status"], "active")
        wallet = self.db.one("SELECT wallet FROM users WHERE tg_id=?",
                             (USER,))["wallet"]
        self.assertEqual(wallet, 30000)

    def test_creation_price_card_flow(self):
        self.db.set_setting("builder_creation_price", "50000")
        self.cb(USER, "builder_create")
        self.msg(USER, TOKEN1)
        self.msg(USER, "فروشگاه من")
        tenant = self.db.one("SELECT * FROM tenants WHERE owner_id=?",
                             (USER,))
        self.cb(USER, f"builder_confirm:{tenant['id']}")
        tenant = self.bot.tenant_row(tenant["id"])
        self.assertEqual(tenant["status"], "pending_payment")
        order = self.db.one(
            "SELECT * FROM orders WHERE kind='builder_create'")
        self.assertEqual(order["tenant_id"], tenant["id"])
        self.db.run("UPDATE orders SET status='pending_review' WHERE id=?",
                    (order["id"],))
        ok, _ = self.bot.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "active")
        self.assertIn("رباتت آماده‌ست", self.texts())

    def test_monthly_trial_expiry_and_renew(self):
        self.db.set_setting("builder_monthly_price", "30000")
        self.db.set_setting("builder_trial_days", "7")
        tenant = self.create_bot()
        self.assertAlmostEqual(tenant["expires_at"] - botmod.now_ts(),
                               7 * botmod.DAY, delta=120)
        # expire it
        self.db.run("UPDATE tenants SET expires_at=? WHERE id=?",
                    (botmod.now_ts() - 10, tenant["id"]))
        self.bot.builder_periodic()
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "expired")
        self.assertIn("اعتبار میزبانی", self.texts())
        # renew from wallet reactivates +30d
        self.bot.wallet_change(USER, 50000, "seed")
        self.cb(USER, f"builder_bot_renew:{tenant['id']}")
        # v3.0.0: renew needs explicit confirmation (no double-charge)
        nonce = self.bot.db.state_data(
            self.db.one("SELECT * FROM users WHERE tg_id=?", (USER,)))["nonce"]
        self.cb(USER, f"builder_renew_confirm:{tenant['id']}:{nonce}")
        tenant = self.bot.tenant_row(tenant["id"])
        self.assertEqual(tenant["status"], "active")
        self.assertGreater(tenant["expires_at"],
                           botmod.now_ts() + 29 * botmod.DAY)


class TestTenantManagement(BuilderBase):
    def test_pause_resume_delete_archive(self):
        tenant = self.create_bot()
        self.cb(USER, f"builder_bot_pause:{tenant['id']}")
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "paused")
        self.cb(USER, f"builder_bot_resume:{tenant['id']}")
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "active")
        db_path = Path(tenant["db_path"])
        self.cb(USER, f"builder_bot_del_confirm:{tenant['id']}")
        tenant = self.bot.tenant_row(tenant["id"])
        self.assertEqual(tenant["status"], "deleted")
        self.assertEqual(tenant["token"], "")
        self.assertFalse(db_path.exists())
        archive = list((Path(self.tmp.name) / "tenants" / "archive")
                       .glob("*.db"))
        self.assertEqual(len(archive), 1)

    def test_replace_token_and_transfer(self):
        tenant = self.create_bot()
        self.cb(USER, f"builder_bot_token:{tenant['id']}")
        self.msg(USER, TOKEN2, message_id=88)
        self.assertIn((USER, 88), self.tg.deleted)
        tenant = self.bot.tenant_row(tenant["id"])
        self.assertEqual(tenant["username"], "ShopTwoBot")
        self.assertNotIn(TOKEN2, self.texts())
        self.cb(USER, f"builder_bot_transfer:{tenant['id']}")
        self.msg(USER, str(USER2))
        # v3.0.0: transfer needs explicit confirmation
        nonce = self.bot.db.state_data(
            self.db.one("SELECT * FROM users WHERE tg_id=?", (USER,)))["nonce"]
        self.cb(USER, f"builder_transfer_confirm:{tenant['id']}:{nonce}")
        tenant = self.bot.tenant_row(tenant["id"])
        self.assertEqual(tenant["owner_id"], USER2)
        shop = self.bot.make_tenant_bot(tenant)
        self.assertTrue(shop.is_admin(USER2))
        self.assertFalse(shop.is_admin(USER))

    def test_owner_guard_stats_backup(self):
        tenant = self.create_bot()
        self.cb(USER2, f"builder_bot:{tenant['id']}")
        self.assertIn("متعلق به شما نیست", self.texts())
        self.cb(USER2, f"builder_bot_pause:{tenant['id']}")
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "active")
        shop = self.bot.make_tenant_bot(tenant)
        shop.db.ensure_user(555, "cust", "مشتری")
        stats = self.bot.tenant_stats(tenant)
        self.assertGreaterEqual(stats["users"], 2)
        self.cb(USER, f"builder_bot_backup:{tenant['id']}")
        self.assertEqual(len(self.tg.documents), 1)
        self.assertTrue(self.tg.documents[0][2].startswith(b"SQLite"))


class TestManager(BuilderBase):
    def _direct_tenant(self, token, username, owner=USER):
        root = self.bot.tenants_root()
        bot_id = int(token.split(":")[0])
        cur = self.db.run(
            "INSERT INTO tenants(owner_id,bot_id,username,display_name,brand,"
            "token,token_hash,db_path,status,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?, 'active',?,?)",
            (owner, bot_id, username, username, "فروشگاه", token,
             botmod.hashlib.sha256(token.encode()).hexdigest(),
             str(root / f"{bot_id}.db"), botmod.now_ts(), botmod.now_ts()))
        return self.bot.tenant_row(cur.lastrowid)

    def test_poll_builder_and_tenant_offset(self):
        tenant = self.create_bot()
        self.fakes[TOKEN1].updates = [{
            "update_id": 10, "message": {
                "message_id": 1, "from": {"id": 555, "username": "c",
                                          "first_name": "مشتری"},
                "chat": {"id": 555}, "text": "/start"}}]
        self.tg.updates = [{
            "update_id": 5, "message": {
                "message_id": 2, "from": {"id": USER, "username": "u",
                                          "first_name": "علی"},
                "chat": {"id": USER}, "text": "/start"}}]
        manager = botmod.BotManager(self.bot)
        handled = manager.poll_once_all(timeout=0)
        self.assertEqual(handled, 2)
        self.assertEqual(self.bot.tenant_row(tenant["id"])["update_offset"],
                         11)
        self.assertEqual(self.db.meta_get("update_offset"), "6")
        self.assertIn("خوش آمدید", self.texts(self.fakes[TOKEN1]))
        # second pass: offsets prevent re-handling
        self.assertEqual(manager.poll_once_all(timeout=0), 0)

    def test_error_isolation_401(self):
        bad = self._direct_tenant(TOKEN1, "ShopOneBot")
        good = self._direct_tenant(TOKEN2, "ShopTwoBot", owner=USER2)
        self.fakes[TOKEN1].updates_error = botmod.HttpError(401, "no")
        self.fakes[TOKEN2].updates = [{
            "update_id": 3, "message": {
                "message_id": 1, "from": {"id": 555, "username": "c",
                                          "first_name": "م"},
                "chat": {"id": 555}, "text": "/start"}}]
        manager = botmod.BotManager(self.bot)
        manager.poll_once_all(timeout=0)
        self.assertEqual(self.bot.tenant_row(bad["id"])["status"], "error")
        self.assertEqual(self.bot.tenant_row(good["id"])["status"], "active")
        self.assertIn("پاسخ نمی‌دهد", self.texts())
        self.assertNotIn(TOKEN1, self.bot.tenant_row(bad["id"])["last_error"])

    def test_fair_rotation_and_cap(self):
        for token, name in ((TOKEN1, "ShopOneBot"), (TOKEN2, "ShopTwoBot"),
                            (TOKEN3, "ShopThreeBot")):
            self._direct_tenant(token, name)
        self.db.set_setting("builder_tenants_per_cycle", "2")
        manager = botmod.BotManager(self.bot)
        first = [t["username"] for t in manager.ordered_tenants()]
        second = [t["username"] for t in manager.ordered_tenants()]
        self.assertEqual(len(first), 2)
        self.assertNotEqual(first, second)


class TestPlatformAdmin(BuilderBase):
    def test_admin_list_extend_pause_delete_broadcast(self):
        tenant = self.create_bot()
        self.cb(ADMIN, "adm_tenants")
        self.assertIn("ربات‌های ساخته‌شده", self.texts())
        self.assertIn("ShopOneBot", self.texts())
        self.cb(ADMIN, f"adm_tenant_extend_confirm:{tenant['id']}")
        self.assertIsNotNone(self.bot.tenant_row(tenant["id"])["expires_at"])
        self.cb(ADMIN, f"adm_tenant_pause:{tenant['id']}")
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "paused")
        self.cb(ADMIN, "adm_builder_broadcast")
        self.msg(ADMIN, "سلام مالکان ربات‌ها")
        self.cb(ADMIN, "adm_builder_broadcast_confirm")  # v3 preview+confirm
        owner_msgs = [t for chat, t, _ in self.tg.messages if chat == USER]
        self.assertTrue(any("سلام مالکان" in t for t in owner_msgs))
        self.cb(ADMIN, f"adm_tenant_del_confirm:{tenant['id']}")
        self.assertEqual(self.bot.tenant_row(tenant["id"])["status"],
                         "deleted")

    def test_builder_settings_validated(self):
        ok, _ = self.bot.set_setting_validated(
            ADMIN, "builder_max_bots_per_user", "3")
        self.assertTrue(ok)
        ok, _ = self.bot.set_setting_validated(
            ADMIN, "builder_creation_price", "-5")
        self.assertFalse(ok)
        self.cb(ADMIN, "adm_settings_group:builder")
        self.assertIn("ربات‌ساز", self.texts())


class TestMigrationAndStandalone(BuilderBase):
    def test_migration_from_v13_shape(self):
        # Simulate live v1.3 DB: shop data + schema 5, no tenants table.
        self.db.run("DROP TABLE tenants")
        self.db.meta_set("schema_version", "5")
        self.db.set_setting("brand_name", "فروشگاه نمونه")
        order = self.bot.create_order(USER, "wallet_topup", 1000,
                                      paid_via="card")
        botmod.migrate(self.db)
        botmod.migrate(self.db)  # idempotent
        self.assertEqual(self.db.meta_get("schema_version"), "12")
        self.assertEqual(self.db.setting("brand_name"), "فروشگاه نمونه")
        self.assertIsNotNone(self.db.one(
            "SELECT * FROM orders WHERE id=?", (order["id"],)))
        self.assertIsNotNone(self.db.one(
            "SELECT name FROM sqlite_master WHERE name='tenants'"))

    def test_standalone_mode_unchanged(self):
        cfg = botmod.Config(bot_token=TOKEN1, admin_ids={ADMIN},
                            admin_ids_ordered=[ADMIN], db_path=":memory:",
                            brand="فروشگاه", builder_mode=False)
        shop = botmod.ShopBot(botmod.DB(":memory:"),
                              self.fakes[TOKEN1], cfg,
                              telegram_factory=self.factory)
        user = shop.db.ensure_user(USER, "ali", "علی")
        shop.show_main(USER, user)
        self.assertIn("خوش آمدید", self.texts(self.fakes[TOKEN1]))
        admin_user = shop.db.ensure_user(ADMIN, "a", "ادمین")
        rows = shop.visible_menu_rows("admin", admin_user)
        ids = [b["id"] for row in rows for b in row]
        self.assertNotIn("adm_tenants", ids)


if __name__ == "__main__":
    unittest.main()
