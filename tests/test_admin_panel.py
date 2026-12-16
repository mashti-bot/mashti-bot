"""v2.1.0 admin-panel rebuild: dashboard, sections, pagination, checklist."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

ADMIN = 999
USER = 111


class FakeTG:
    def __init__(self, token="1:x", username="ShopBot"):
        self.token = token
        self.username = username
        self.messages = []
        self.documents = []
        self.deleted = []

    def get_me(self):
        return {"id": 1, "username": self.username,
                "first_name": "ربات", "is_bot": True}

    def set_commands(self):
        pass

    def set_description(self, description):
        pass

    def set_short_description(self, description):
        pass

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
        return []

    def get_chat_member(self, chat_id, user_id):
        return {"status": "member"}


def callbacks(markup):
    if not markup or "inline_keyboard" not in markup:
        return []
    return [b.get("callback_data", "") for row in markup["inline_keyboard"]
            for b in row]


class AdminBase(unittest.TestCase):
    builder = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        cfg = botmod.Config(
            bot_token="100000001:AABuilderToken_1234567890abcd",
            admin_ids={ADMIN}, admin_ids_ordered=[ADMIN],
            db_path=str(root / "shop.db"), brand="فروشگاه نمونه",
            builder_mode=self.builder,
            tenants_dir=str(root / "tenants"))
        self.db = botmod.DB(cfg.db_path)
        self.tg = FakeTG()
        self.bot = botmod.ShopBot(
            self.db, self.tg, cfg,
            telegram_factory=lambda token: FakeTG(token, "TenantBot"))
        self.admin = self.db.ensure_user(ADMIN, "admin", "ادمین")
        self.user = self.db.ensure_user(USER, "ali", "علی")

    def tearDown(self):
        self.tmp.cleanup()

    def cb(self, tg_id, data):
        self.bot.handle_callback({
            "id": "1", "from": {"id": tg_id, "username": "u",
                                "first_name": "کاربر"},
            "message": {"chat": {"id": tg_id}}, "data": data})

    def last_callbacks(self):
        return callbacks(self.tg.messages[-1][2])

    def explore(self, depth=3):
        """Breadth-first tap exploration from the dashboard."""
        seen = {}
        frontier = ["admin"]
        for level in range(depth):
            nxt = []
            for data in frontier:
                before = len(self.tg.messages)
                self.cb(ADMIN, data)
                for _, _, markup in self.tg.messages[before:]:
                    for cb_data in callbacks(markup):
                        action = cb_data.split(":")[0]
                        if action not in seen:
                            seen[action] = level + 1
                            # Only descend into navigation screens.
                            if action.startswith(("adm_sec_", "adm_settings",
                                                  "adm_setup")):
                                nxt.append(cb_data)
            frontier = nxt
        return seen


class TestShopDashboard(AdminBase):
    def test_dashboard_kpis_alerts_badges_no_duplicates(self):
        now = botmod.now_ts()
        self.db.run(
            "INSERT INTO orders(tg_id,kind,amount,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (USER, "buy", 100000, "completed", now, now))
        self.db.run(
            "INSERT INTO orders(tg_id,kind,amount,status,created_at,updated_at)"
            " VALUES(?,?,?,?,?,?)",
            (USER, "buy", 50000, "pending_review", now, now))
        self.db.run(
            "INSERT INTO tickets(tg_id,category,status,created_at)"
            " VALUES(?,?,?,?)", (USER, "خرید", "open", now))
        self.db.set_setting("maintenance_mode", "1")
        self.bot.show_admin(ADMIN, self.admin)
        text = self.tg.messages[-1][1]
        self.assertIn("داشبورد مدیریت", text)
        self.assertIn("۱۰۰,۰۰۰ تومان", text)          # Persian digits
        self.assertIn("حالت تعمیر روشن است", text)      # alert line
        self.assertIn("رسید منتظر بررسی", text)
        self.assertIn(botmod.fa_num(botmod.jalali_date()), text)
        cbs = self.last_callbacks()
        # v2.2.0 grouped dashboard: 9 visible buttons in a shop (no
        # tenants), no duplicated quick actions.
        for expected in ("adm_sec_setup", "adm_sec_orders",
                         "adm_sec_tickets", "adm_sec_users",
                         "adm_sec_sales", "adm_sec_broadcast",
                         "adm_sec_settings", "adm_sec_system", "home"):
            self.assertIn(expected, cbs)
        self.assertEqual(len(cbs), len(set(cbs)))
        self.assertLessEqual(len(cbs), 10)
        self.assertNotIn("adm_sec_tenants", cbs)  # shop: no platform section
        # pending counts ride as badges on the section buttons
        labels = [b["text"] for row in self.tg.messages[-1][2]
                  ["inline_keyboard"] for b in row]
        self.assertTrue(any("سفارش‌ها (۱)" in l for l in labels), labels)
        self.assertTrue(any("تیکت‌ها (۱)" in l for l in labels), labels)

    def test_navigation_completeness_old_callbacks(self):
        seen = self.explore()
        old = ["adm_receipts", "adm_stats", "adm_users", "adm_add_user",
               "adm_plans", "adm_panels", "adm_codes", "adm_orders",
               "adm_broadcast", "adm_settings", "adm_backup", "adm_export",
               "adm_broadcast_schedule", "adm_admins", "adm_cards",
               "adm_menu_editor"]
        for action in old:
            self.assertIn(action, seen, f"{action} unreachable in 3 taps")
            self.assertLessEqual(seen[action], 3)

    def test_old_callbacks_still_handled(self):
        for data in ("adm_stats", "adm_codes", "adm_orders", "adm_receipts",
                     "adm_users", "adm_plans", "adm_panels", "adm_settings",
                     "adm_admins", "adm_cards", "adm_menu_editor",
                     "adm_broadcast_list", "adm_tickets", "adm_audit",
                     "adm_health", "adm_stock", "adm_agents", "adm_setup"):
            before = len(self.tg.messages)
            self.cb(ADMIN, data)
            self.assertGreater(len(self.tg.messages), before, data)

    def test_non_admin_blocked_everywhere(self):
        for data in ("admin", "adm_sec_users", "adm_sec_system",
                     "adm_tickets", "adm_audit", "adm_health", "adm_setup",
                     "adm_stock", "adm_agents", "adm_orders"):
            self.cb(USER, data)
            self.assertIn("فقط مدیریت", self.tg.messages[-1][1], data)

    def test_pagination_users_orders_codes(self):
        now = botmod.now_ts()
        for i in range(20):
            self.db.ensure_user(1000 + i, f"u{i}", "کاربر")
            self.db.run(
                "INSERT INTO orders(tg_id,kind,amount,status,created_at,"
                "updated_at) VALUES(?,?,?,?,?,?)",
                (USER, "buy", 1000, "completed", now - i, now))
            self.db.run(
                "INSERT INTO codes(code,kind,percent,amount,max_uses,"
                "used_count,active,created_at) VALUES(?,?,?,?,?,?,?,?)",
                (f"CODE{i}", "discount", 10, 0, 5, 0, 1, now - i))
        self.bot.admin_users(ADMIN, page=0)
        page0 = [c for c in self.last_callbacks() if c.startswith("adm_user:")]
        self.assertEqual(len(page0), 8)
        self.assertIn("adm_users:1", self.last_callbacks())
        self.bot.admin_users(ADMIN, page=1)
        page1 = [c for c in self.last_callbacks() if c.startswith("adm_user:")]
        self.assertEqual(len(page1), 8)
        self.assertFalse(set(page0) & set(page1))
        self.bot.admin_orders_list(ADMIN, page=2)
        self.assertEqual(
            len([c for c in self.last_callbacks()
                 if c.startswith("adm_order:")]), 4)
        self.bot.admin_codes_list(ADMIN, page=0)
        self.assertIn("adm_codes:1", self.last_callbacks())
        # out-of-range page clamps instead of crashing
        self.bot.admin_users(ADMIN, page=99)
        self.assertIn("صفحه", str(self.tg.messages[-1][2]))

    def test_checklist_progress(self):
        done, total = self.bot.setup_progress()
        self.assertEqual(total, 6)  # optional channel excluded v3
        self.assertLess(done, total)
        self.db.set_setting("card_number", "6037000000000000")
        self.db.set_setting("support_username", "support")
        self.db.run(
            "INSERT INTO panels(name,type,base_url,active,created_at)"
            " VALUES(?,?,?,?,?)",
            ("پنل اصلی", "pasarguard", "https://panel.example", 1,
             botmod.now_ts()))
        done2, _ = self.bot.setup_progress()
        self.assertGreater(done2, done)
        self.bot.admin_setup(ADMIN)
        self.assertIn("راه‌اندازی فروشگاه", self.tg.messages[-1][1])
        self.assertIn("adm_cards", self.last_callbacks())

    def test_ticket_list_detail_close(self):
        now = botmod.now_ts()
        self.db.run(
            "INSERT INTO tickets(tg_id,category,status,created_at)"
            " VALUES(?,?,?,?)", (USER, "اتصال", "open", now))
        self.bot.admin_tickets(ADMIN)
        self.assertIn("adm_ticket:1", self.last_callbacks())
        self.cb(ADMIN, "adm_ticket:1")
        self.assertIn("adm_ticket_close:1", self.last_callbacks())
        self.cb(ADMIN, "adm_ticket_close:1")
        row = self.db.one("SELECT status FROM tickets WHERE id=1")
        self.assertEqual(row["status"], "closed")

    def test_destructive_confirmations(self):
        self.db.run(
            "INSERT INTO cards(number,name,active,sort,created_at)"
            " VALUES(?,?,?,?,?)",
            ("6037000000001234", "نام", 1, 0, botmod.now_ts()))
        card = self.db.one("SELECT id FROM cards")
        self.cb(ADMIN, f"adm_card_del:{card['id']}")
        # not deleted yet; confirmation shown with masked summary
        self.assertIsNotNone(self.db.one("SELECT id FROM cards"))
        self.assertIn("****1234", self.tg.messages[-1][1])
        self.cb(ADMIN, f"adm_card_del_confirm:{card['id']}")
        self.assertIsNone(self.db.one("SELECT id FROM cards"))
        # ban needs confirmation too
        self.cb(ADMIN, f"adm_ban:{USER}")
        self.assertEqual(
            self.db.one("SELECT banned FROM users WHERE tg_id=?",
                        (USER,))["banned"], 0)
        self.cb(ADMIN, f"adm_ban_confirm:{USER}")
        self.assertEqual(
            self.db.one("SELECT banned FROM users WHERE tg_id=?",
                        (USER,))["banned"], 1)

    def test_jalali_and_digits(self):
        # 2024-03-20 = 1403/01/01 Tehran
        self.assertEqual(botmod.jalali_date(1710892800), "1403/01/01")
        self.assertEqual(botmod.fa_num("1403/01/01"), "۱۴۰۳/۰۱/۰۱")
        self.db.set_setting("admin_persian_digits", "0")
        self.assertEqual(self.bot.num(1234), "1,234")


class TestPlatformDashboard(AdminBase):
    builder = True

    def _tenant(self, username, status, cached_users=0):
        now = botmod.now_ts()
        self.db.run(
            "INSERT INTO tenants(owner_id,bot_id,username,token,token_hash,"
            "brand,db_path,status,created_at,updated_at,cached_users,"
            "stats_cached_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (USER, abs(hash(username)) % 10 ** 9, username, "x:y",
             username, "فروشگاه", "/nonexistent/tenant.db", status, now,
             now, cached_users, now))

    def test_platform_dashboard_and_sections(self):
        self._tenant("ShopABot", "active", cached_users=42)
        self._tenant("ShopBBot", "error")
        self.bot.show_admin(ADMIN, self.admin)
        text = self.tg.messages[-1][1]
        self.assertIn("ربات‌ها:", text)
        self.assertIn("ربات جدید امروز", text)
        self.assertIn("وضعیت خطاست", text)
        self.assertIn("adm_sec_tenants", self.last_callbacks())
        seen = self.explore()
        for action in ("adm_tenants", "adm_builder_broadcast",
                       "adm_settings_group", "adm_receipts", "adm_tickets",
                       "adm_menu_editor", "adm_backup"):
            self.assertIn(action, seen, action)

    def test_tenant_list_uses_cache_not_db_files(self):
        self._tenant("CachedBot", "active", cached_users=42)
        self.bot.admin_tenants(ADMIN)
        # db_path does not exist; cached figure still shown, no crash.
        self.assertIn("۴۲", str(self.tg.messages[-1][2]))
        stats = self.bot.tenant_stats(
            self.db.one("SELECT * FROM tenants"))
        self.assertEqual(stats["users"], 42)

    def test_platform_checklist(self):
        done, total = self.bot.setup_progress()
        self.assertEqual(total, 6)  # optional channel excluded v3
        self.bot.admin_setup(ADMIN)
        self.assertIn("راه‌اندازی پلتفرم", self.tg.messages[-1][1])


class TestMigrationV21(unittest.TestCase):
    def test_v20_shape_migrates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "old.db")
            db = botmod.DB(path)
            botmod.migrate(db)
            db.meta_set("schema_version", "6")
            db.conn.execute(
                "ALTER TABLE tenants DROP COLUMN cached_users")
            db.conn.commit()
            db2 = botmod.DB(path)
            botmod.migrate(db2)
            self.assertEqual(db2.meta_get("schema_version"), "13")
            cols = {r[1] for r in db2.conn.execute(
                "PRAGMA table_info(tenants)")}
            self.assertIn("cached_users", cols)
            idx = {r[1] for r in db2.conn.execute(
                "PRAGMA index_list(orders)")}
            self.assertIn("idx_orders_status_created", idx)


if __name__ == "__main__":
    unittest.main()
