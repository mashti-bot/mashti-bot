"""v1.1.0: everything configurable from the admin panel."""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
import panels as panelmod
from test_bot import make_bot, ADMIN, USER


class TestSettingsRegistry(unittest.TestCase):
    def test_every_default_setting_is_admin_configurable(self):
        for key in botmod.DEFAULT_SETTINGS:
            if key == "bot_token_override":
                continue  # owner-only rotation flow, not a plain setting
            if key in ("log_group_id", "log_group_title",
                       "owner_tg_id", "sms_webhook_secret",
                       "sms_last_status", "sms_last_at"):
                # dedicated flows: owner claim/transfer and the
                # «پیامک بانکی» screen, never the generic editor
                continue
            if key in ():
                continue  # dedicated log-group flow (/setlog / manual
                # id + test send), never the generic settings editor
            self.assertIn(key, botmod.SETTING_DEFS, key)

    def test_validation(self):
        v = botmod.validate_setting
        self.assertEqual(v("test_gb", "2.5"), (True, "2.5", ""))
        self.assertFalse(v("test_gb", "abc")[0])
        self.assertFalse(v("cashback_percent", "101")[0])
        self.assertEqual(v("cashback_percent", "10"), (True, "10", ""))
        self.assertEqual(v("maintenance_mode", "1"), (True, "1", ""))
        self.assertFalse(v("maintenance_mode", "yes")[0])
        self.assertEqual(v("language", "EN"), (True, "en", ""))
        self.assertFalse(v("language", "de")[0])
        self.assertEqual(v("wheel_prizes_toman", "0, 5000"),
                         (True, "0,5000", ""))
        self.assertFalse(v("wheel_prizes_toman", "0,x")[0])
        self.assertEqual(v("card_number", "6037 0000 0000 0000"),
                         (True, "6037000000000000", ""))
        self.assertFalse(v("card_number", "123")[0])
        self.assertEqual(v("support_username", "@ShopSupport"),
                         (True, "ShopSupport", ""))
        self.assertEqual(v("report_channel_id", "-100123"),
                         (True, "-100123", ""))
        self.assertFalse(v("usd_rate_toman", "0")[0])
        self.assertFalse(v("nope", "1")[0])


class AdminConfigBase(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.panel = make_bot()
        self.shop.cfg.admin_ids_ordered = [ADMIN]
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.deleted = []
        self.tg.delete_message = lambda c, m: self.deleted.append((c, m))


class TestAdminManagement(AdminConfigBase):
    def test_add_remove_and_owner_protection(self):
        ok, _ = self.shop.add_admin(ADMIN, 555)
        self.assertTrue(ok)
        self.assertTrue(self.shop.is_admin(555))
        ok, _ = self.shop.remove_admin(ADMIN, 555)
        self.assertTrue(ok)
        self.assertFalse(self.shop.is_admin(555))
        ok, msg = self.shop.remove_admin(ADMIN, ADMIN)  # owner
        self.assertFalse(ok)
        self.shop.cfg.admin_ids.add(888)
        self.shop.cfg.admin_ids_ordered = [ADMIN, 888]
        ok, _ = self.shop.remove_admin(ADMIN, 888)  # env admin
        self.assertFalse(ok)
        actions = [r["action"] for r in
                   self.shop.db.all("SELECT action FROM audit")]
        self.assertIn("admin_added", actions)
        self.assertIn("admin_removed", actions)


class TestPanelCredentials(AdminConfigBase):
    def test_db_credential_wins_masked_and_env_fallback(self):
        secret = "s3cret-panel-pass"
        ok, _ = self.shop.update_panel_field(ADMIN, 1, "password", secret)
        self.assertTrue(ok)
        driver = self.shop.driver_for(1)
        self.assertEqual(driver.cfg.secret("PASSWORD"), secret)
        # masked in detail UI and absent from audit
        self.shop.admin_panel_detail(ADMIN, 1)
        shown = "\n".join(t for _, t, _ in self.tg.messages)
        self.assertNotIn(secret, shown)
        self.assertIn("••••", shown)
        audit = " ".join(r["details"] for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn(secret, audit)
        # clearing DB value falls back to env (make_bot sets PANEL_MAIN_PASSWORD=x)
        ok, _ = self.shop.update_panel_field(ADMIN, 1, "password", "-")
        self.assertTrue(ok)
        self.assertEqual(self.shop.driver_for(1).cfg.secret("PASSWORD"), "x")

    def test_secret_message_deleted(self):
        admin_user = self.shop.db.ensure_user(ADMIN)
        self.shop.db.set_state(ADMIN, "adm_panel_field",
                               {"panel_id": 1, "field": "token"})
        self.shop.handle_admin_state(
            ADMIN, admin_user, "tok-value", "adm_panel_field",
            {"panel_id": 1, "field": "token"},
            msg={"message_id": 42, "chat": {"id": ADMIN}})
        self.assertEqual(self.deleted, [(ADMIN, 42)])
        self.assertEqual(self.shop.panel_row(1)["token"], "tok-value")

    def test_panel_add_stepwise(self):
        admin_user = self.shop.db.ensure_user(ADMIN)
        fields = ["name", "type", "base_url", "username", "password",
                  "token", "api_key", "group_ids", "group_name",
                  "expire_format", "ca_file", "test_gb", "test_days", "allow_lan",
                  "recipe"]
        values = ["پنل دوم", "pasarguard", "https://panel.example.com",
                  "admin2", "pw2", "-", "-", "1", "Default", "unix",
                  "-", "2", "3", "1", "-"]
        data = {"step": "name", "fields": {}}
        for step, value in zip(fields, values):
            self.shop.handle_admin_state(
                ADMIN, admin_user, value, "adm_panel_add_step", data,
                msg={"message_id": 7, "chat": {"id": ADMIN}})
            row = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (ADMIN,))
            data = json.loads(row["state_data"] or "{}")
        panel = self.shop.db.one("SELECT * FROM panels WHERE name='پنل دوم'")
        self.assertIsNotNone(panel)
        self.assertEqual(panel["username"], "admin2")
        self.assertEqual(panel["password"], "pw2")
        opts = json.loads(panel["options"])
        self.assertEqual(opts["group_ids"], [1])
        self.assertEqual(opts["test_gb"], 2.0)

    def test_delete_panel_with_services_refused(self):
        self.shop.db.run(
            "INSERT INTO services(tg_id,panel_username,panel_id,created_at)"
            " VALUES(?,?,1,0)", (USER, "svc1"))
        ok, _ = self.shop.delete_panel(ADMIN, 1)
        self.assertFalse(ok)


class TestCardsAndWallet(AdminConfigBase):
    def test_card_rotation_and_validation(self):
        ok, _ = self.shop.add_card(ADMIN, "6037000000000001", "الف")
        self.assertTrue(ok)
        ok, _ = self.shop.add_card(ADMIN, "6037000000000002", "ب")
        self.assertTrue(ok)
        ok, _ = self.shop.add_card(ADMIN, "123", "بد")
        self.assertFalse(ok)
        first = self.shop.next_card()[0]
        second = self.shop.next_card()[0]
        self.assertNotEqual(first, second)
        self.shop.db.set_setting("card_rotation", "0")
        self.assertEqual(self.shop.next_card()[0], self.shop.next_card()[0])

    def test_wallet_min_max(self):
        self.shop.db.set_setting("wallet_min_charge", "20000")
        self.shop.db.set_setting("wallet_max_charge", "100000")
        self.shop.start_topup(USER, self.user, 5000)
        self.assertIn("حداقل", self.tg.messages[-1][1])
        self.shop.start_topup(USER, self.user, 200000)
        self.assertIn("حداکثر", self.tg.messages[-1][1])


class TestMenuBrandToken(AdminConfigBase):
    def menu_callbacks(self):
        markup = self.shop.main_menu(self.user)
        return [b["callback_data"] for row in markup["inline_keyboard"]
                for b in row]

    def test_menu_toggles_and_wheel(self):
        self.assertNotIn("wheel", self.menu_callbacks())
        self.shop.db.set_setting("wheel_enabled", "1")
        self.assertIn("wheel", self.menu_callbacks())
        self.shop.db.set_setting("menu_show_wheel", "0")
        self.assertNotIn("wheel", self.menu_callbacks())
        self.shop.db.set_setting("menu_show_test", "0")
        self.assertNotIn("test", self.menu_callbacks())

    def test_brand_override(self):
        self.assertEqual(self.shop.brand(), "فروشگاه نمونه")
        self.shop.set_setting_validated(ADMIN, "brand_name", "برند جدید")
        self.assertEqual(self.shop.brand(), "برند جدید")

    def test_token_rotation_owner_only_and_validated(self):
        token = "123456789:" + "A" * 35
        ok, _ = self.shop.rotate_bot_token(USER, token)
        self.assertFalse(ok)
        ok, _ = self.shop.rotate_bot_token(ADMIN, "not-a-token")
        self.assertFalse(ok)
        # v3.0.0: rotation validates the token with getMe before saving
        class FakeMe:
            def get_me(self):
                return {"id": 123456789, "username": "ShopBot"}
        self.shop.telegram_factory = lambda tok: FakeMe()
        ok, _ = self.shop.rotate_bot_token(ADMIN, token)
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.setting("bot_token_override"), token)
        audit = " ".join(r["details"] for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn(token, audit)

    def test_gateway_secret_masked(self):
        self.shop.set_setting_validated(
            ADMIN, "gateway_zarinpal_merchant", "merchant-secret-1")
        self.shop.admin_settings_group(ADMIN, "payment")
        shown = "\n".join(t for _, t, _ in self.tg.messages)
        markup = str(self.tg.messages[-1][2])
        self.assertNotIn("merchant-secret-1", shown + markup)
        audit = " ".join(r["details"] for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn("merchant-secret-1", audit)

    def test_settings_groups_cover_missing_keys(self):
        for group, _ in botmod.SETTING_GROUPS:
            for page in range(6):  # settings screens are paginated
                self.shop.admin_settings_group(ADMIN, group, page)
        markup = str([m[2] for m in self.tg.messages])
        for key in ("reminder_days", "reminder_gb", "support_categories",
                    "custom_plan_enabled", "wheel_prizes_toman", "language"):
            self.assertIn(key, markup)


class TestMigrationFromV100(unittest.TestCase):
    def test_live_db_shape_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "mashti_bot.db")
            conn = sqlite3.connect(path)
            conn.executescript(botmod.SCHEMA)
            # v2 tables exactly as v1.0.0 created them (no cred columns)
            for sql in botmod.MIGRATIONS[0][1]:
                if "cards" not in sql:
                    conn.execute(sql)
            conn.execute("INSERT INTO meta VALUES('schema_version','2')")
            conn.execute("INSERT INTO settings VALUES('card_number',"
                         "'6037000000000009')")
            conn.execute("INSERT INTO settings VALUES('card_name','قدیمی')")
            conn.execute("INSERT INTO settings VALUES('welcome_text','سلام')")
            conn.execute("INSERT INTO users(tg_id,username,wallet,created_at)"
                         " VALUES(111,'ali',5000,1)")
            conn.execute("INSERT INTO plans(name,gb,days,price) "
                         "VALUES('پلن قدیمی',10,30,99000)")
            conn.execute("INSERT INTO panels(id,name,type,base_url,cred_ref,"
                         "options,created_at) VALUES(1,'پنل اصلی','pasarguard',"
                         "'https://panel.example.com','MAIN','{}',1)")
            conn.commit(); conn.close()

            db = botmod.DB(path)
            botmod.migrate(db)
            self.assertEqual(db.setting("welcome_text"), "سلام")
            self.assertEqual(db.one("SELECT wallet FROM users WHERE tg_id=111")
                             ["wallet"], 5000)
            self.assertEqual(db.one("SELECT COUNT(*) c FROM plans")["c"], 1)
            self.assertEqual(db.setting("brand_name"), "")  # new key added
            self.assertEqual(db.one("SELECT COUNT(*) c FROM cards")["c"], 1)
            self.assertEqual(db.one("SELECT number FROM cards")["number"],
                             "6037000000000009")
            cols = [r[1] for r in db.conn.execute("PRAGMA table_info(panels)")]
            for col in ("username", "password", "token", "api_key"):
                self.assertIn(col, cols)
            # idempotent second run
            botmod.migrate(db)
            self.assertEqual(db.one("SELECT COUNT(*) c FROM cards")["c"], 1)


if __name__ == "__main__":
    unittest.main()
