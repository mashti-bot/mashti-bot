"""v1.2.0: menu layout editor — positions, glass vs reply keyboard,
custom buttons, preview, migration from a v1.1.0-shaped DB."""
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
from test_bot import make_bot, ADMIN, USER


def flat_ids(layout):
    return [b["id"] for row in layout["rows"] for b in row]


def row_ids(layout):
    return [[b["id"] for b in row] for row in layout["rows"]]


class MenuBase(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.panel = make_bot()
        self.shop.cfg.admin_ids_ordered = [ADMIN]
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.admin_user = self.shop.db.ensure_user(ADMIN, "boss", "مدیر")

    def msg(self, text, tg_id=USER):
        return {"chat": {"id": tg_id},
                "from": {"id": tg_id, "username": "ali",
                         "first_name": "علی"},
                "text": text}

    def inline_labels(self, markup):
        return [[b["text"] for b in row]
                for row in markup["inline_keyboard"]]


class TestDefaultLayout(MenuBase):
    def test_default_is_v11_menu(self):
        # v2.2.0 clean grid: buy full-width, then two per row.
        markup = self.shop.main_menu(self.user)
        self.assertEqual(
            [[b["callback_data"] for b in row]
             for row in markup["inline_keyboard"]],
            [["buy"], ["services", "wallet"], ["code", "test"],
             ["referral", "custom_plan"], ["faq", "support"],
             ["orders", "agent_panel"]])
        # wheel off by default, admin button only for admins
        admin_markup = self.shop.main_menu(self.admin_user)
        self.assertEqual(admin_markup["inline_keyboard"][-1][0]
                         ["callback_data"], "admin")
        self.assertEqual(self.shop.menu_style(), "inline")
        self.assertEqual(self.shop.db.setting("menu_layout"), "")

    def test_admin_default_layout_has_editor(self):
        # v2.2.0: grouped dashboard (10 buttons); appearance/stats
        # live under تنظیمات/فروش, old section callbacks still work.
        ids = flat_ids(self.shop.menu_layout("admin"))
        self.assertEqual(len(ids), 10)
        self.assertIn("adm_sec_sales", ids)
        self.assertIn("adm_sec_settings", ids)
        self.assertIn("adm_sec_setup", ids)


class TestReorderAndRows(MenuBase):
    def test_move_up_down(self):
        ok, _ = self.shop.menu_move(ADMIN, "main", "wallet", "up")
        self.assertTrue(ok)
        self.assertEqual(flat_ids(self.shop.menu_layout("main"))[:4],
                         ["buy", "wallet", "services", "code"])
        ok, _ = self.shop.menu_move(ADMIN, "main", "wallet", "down")
        self.assertTrue(ok)
        self.assertEqual(flat_ids(self.shop.menu_layout("main"))[:4],
                         ["buy", "services", "wallet", "code"])
        ok, _ = self.shop.menu_move(ADMIN, "main", "buy", "up")
        self.assertFalse(ok)  # already first

    def test_move_between_rows(self):
        ok, _ = self.shop.menu_move(ADMIN, "main", "buy", "next_row")
        self.assertTrue(ok)
        rows = row_ids(self.shop.menu_layout("main"))
        self.assertEqual(rows[0], ["services", "wallet", "buy"])
        ok, _ = self.shop.menu_move(ADMIN, "main", "buy", "prev_row")
        self.assertTrue(ok)
        rows = row_ids(self.shop.menu_layout("main"))
        self.assertEqual(rows[0], ["buy"])
        # button to prev_row joins the row above; first-row button
        # to prev_row creates a new top row
        ok, _ = self.shop.menu_move(ADMIN, "main", "services", "prev_row")
        self.assertTrue(ok)
        self.assertEqual(row_ids(self.shop.menu_layout("main"))[0],
                         ["buy", "services"])
        ok, _ = self.shop.menu_move(ADMIN, "main", "buy", "prev_row")
        self.assertTrue(ok)
        self.assertEqual(row_ids(self.shop.menu_layout("main"))[0], ["buy"])

    def test_columns_presets(self):
        for cols in (1, 3, 2):
            ok, _ = self.shop.menu_set_columns(ADMIN, "main", cols)
            self.assertTrue(ok)
            rows = self.shop.menu_layout("main")["rows"]
            self.assertTrue(all(len(r) <= cols for r in rows))
        ok, _ = self.shop.menu_set_columns(ADMIN, "main", 4)
        self.assertFalse(ok)

    def test_hide_show_syncs_v11_toggle(self):
        ok, _ = self.shop.menu_toggle_button(ADMIN, "main", "wallet")
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.setting("menu_show_wallet"), "0")
        callbacks = [b["callback_data"]
                     for row in self.shop.main_menu(self.user)
                     ["inline_keyboard"] for b in row]
        self.assertNotIn("wallet", callbacks)
        ok, _ = self.shop.menu_toggle_button(ADMIN, "main", "wallet")
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.setting("menu_show_wallet"), "1")

    def test_reset_restores_default(self):
        self.shop.menu_move(ADMIN, "main", "support", "up")
        self.shop.menu_toggle_button(ADMIN, "main", "faq")
        ok, _ = self.shop.menu_reset(ADMIN, "main")
        self.assertTrue(ok)
        self.assertEqual(self.shop.db.setting("menu_layout"), "")
        self.assertEqual(self.shop.db.setting("menu_show_faq"), "1")
        self.assertEqual(flat_ids(self.shop.menu_layout("main"))[:2],
                         ["buy", "services"])


class TestRenameAndReplyRouting(MenuBase):
    def test_rename_validation_and_duplicates(self):
        ok, _ = self.shop.menu_rename(ADMIN, "main", "buy", "🚀 شروع خرید")
        self.assertTrue(ok)
        labels = [b["label"] for row in self.shop.menu_layout("main")["rows"]
                  for b in row]
        self.assertIn("🚀 شروع خرید", labels)
        ok, _ = self.shop.menu_rename(ADMIN, "main", "wallet",
                                      "🚀 شروع خرید")
        self.assertFalse(ok)  # duplicate label blocked
        ok, _ = self.shop.menu_rename(ADMIN, "main", "wallet", "/wallet")
        self.assertFalse(ok)
        ok, _ = self.shop.menu_rename(ADMIN, "main", "wallet", "x" * 41)
        self.assertFalse(ok)
        ok, _ = self.shop.menu_rename(ADMIN, "main", "wallet", "  ")
        self.assertFalse(ok)

    def test_reply_keyboard_markup_and_options(self):
        self.shop.set_menu_style(ADMIN, "reply")
        markup = self.shop.menu_markup("main", self.user)
        self.assertIn("keyboard", markup)
        self.assertEqual(markup["keyboard"][0][0]["text"], "🛒 خرید سرویس")
        self.assertTrue(markup["resize_keyboard"])
        self.assertTrue(markup["is_persistent"])
        self.assertFalse(markup["one_time_keyboard"])
        self.shop.db.set_setting("menu_one_time_keyboard", "1")
        markup = self.shop.menu_markup("main", self.user)
        self.assertTrue(markup["one_time_keyboard"])
        self.assertFalse(markup["is_persistent"])

    def test_reply_press_routes_renamed_label(self):
        self.shop.set_menu_style(ADMIN, "reply")
        self.shop.menu_rename(ADMIN, "main", "wallet", "👛 پول من")
        self.shop.handle_message(self.msg("👛 پول من"))
        self.assertIn("کیف پول", self.tg.messages[-1][1])
        # old label no longer routes
        before = len(self.tg.messages)
        self.shop.handle_message(self.msg("💳 کیف پول"))
        self.assertIn("خوش آمدید", self.tg.messages[-1][1])
        self.assertGreater(len(self.tg.messages), before)

    def test_reply_press_admin_menu_only_for_admins(self):
        self.shop.set_menu_style(ADMIN, "reply")
        # customer pressing an admin label just gets the main menu
        self.shop.handle_message(self.msg("📊 آمار و گزارش"))
        self.assertNotIn("آمار تفصیلی", str(self.tg.messages[-1][2]))
        # admin pressing it gets the stats section
        self.shop.handle_message(self.msg("📊 آمار و گزارش", tg_id=ADMIN))
        self.assertIn("آمار تفصیلی", str(self.tg.messages[-1][2]))

    def test_style_switching_and_both(self):
        ok, _ = self.shop.set_menu_style(ADMIN, "both")
        self.assertTrue(ok)
        self.shop.show_main(USER, self.user)
        markups = [m[2] for m in self.tg.messages[-2:]]
        self.assertIn("inline_keyboard", markups[0])
        self.assertIn("keyboard", markups[1])
        ok, _ = self.shop.set_menu_style(ADMIN, "sideways")
        self.assertFalse(ok)
        # also settable via the generic settings registry
        ok, _ = self.shop.set_setting_validated(ADMIN, "menu_style",
                                                "reply")
        self.assertTrue(ok)
        self.assertEqual(self.shop.menu_style(), "reply")


class TestCustomButtons(MenuBase):
    def test_url_text_submenu_buttons(self):
        ok, url_id = self.shop.menu_add_custom(
            ADMIN, "main", "url", "🌐 سایت ما", "https://example.com")
        self.assertTrue(ok)
        ok, text_id = self.shop.menu_add_custom(
            ADMIN, "main", "text", "📜 قوانین", "قوانین فروشگاه…")
        self.assertTrue(ok)
        ok, sub_id = self.shop.menu_add_custom(
            ADMIN, "main", "submenu", "📂 بیشتر", "متن زیرمنو")
        self.assertTrue(ok)
        # placed above the admin row
        rows = row_ids(self.shop.menu_layout("main"))
        self.assertEqual(rows[-1], ["agent_panel", "admin"])
        # inline rendering: url button is a real URL button
        markup = self.shop.main_menu(self.user)
        flat = [b for row in markup["inline_keyboard"] for b in row]
        url_btn = [b for b in flat if b["text"] == "🌐 سایت ما"][0]
        self.assertEqual(url_btn["url"], "https://example.com")
        # text button via callback and via reply-keyboard label
        self.shop.handle_callback({
            "id": "1", "from": {"id": USER},
            "message": {"chat": {"id": USER}},
            "data": f"menu_custom:main:{text_id}"})
        self.assertIn("قوانین فروشگاه", self.tg.messages[-1][1])
        self.shop.set_menu_style(ADMIN, "reply")
        self.shop.handle_message(self.msg("📂 بیشتر"))
        self.assertIn("متن زیرمنو", self.tg.messages[-1][1])
        self.shop.handle_message(self.msg("🌐 سایت ما"))
        self.assertIn("https://example.com", self.tg.messages[-1][1])

    def test_custom_validation_edit_delete(self):
        ok, _ = self.shop.menu_add_custom(ADMIN, "main", "url", "بد",
                                          "not a url")
        self.assertFalse(ok)
        ok, _ = self.shop.menu_add_custom(ADMIN, "main", "text",
                                          "🛒 خرید سرویس", "متن")
        self.assertFalse(ok)  # duplicate with built-in
        ok, btn_id = self.shop.menu_add_custom(ADMIN, "main", "text",
                                               "📜 قوانین", "نسخه ۱")
        self.assertTrue(ok)
        ok, _ = self.shop.menu_edit_custom_content(ADMIN, "main", btn_id,
                                                   "نسخه ۲")
        self.assertTrue(ok)
        found = self.shop._find_menu_button(
            self.shop.menu_layout("main"), btn_id)
        self.assertEqual(found[2]["text"], "نسخه ۲")
        ok, _ = self.shop.menu_delete_custom(ADMIN, "main", "buy")
        self.assertFalse(ok)  # built-ins cannot be deleted
        ok, _ = self.shop.menu_delete_custom(ADMIN, "main", btn_id)
        self.assertTrue(ok)
        self.assertIsNone(self.shop._find_menu_button(
            self.shop.menu_layout("main"), btn_id))


class TestEditorUiAndPreview(MenuBase):
    def test_editor_screens_and_preview(self):
        self.shop.admin_menu_editor(ADMIN)
        self.assertIn("چیدمان منو", self.tg.messages[-1][1])
        self.shop.admin_menu_edit(ADMIN, "main")
        text, markup = self.tg.messages[-1][1], self.tg.messages[-1][2]
        self.assertIn("ردیف ۱", text)
        callbacks = [b["callback_data"] for row in markup["inline_keyboard"]
                     for b in row]
        self.assertIn("adm_menu_btn:main:buy", callbacks)
        self.assertIn("adm_menu_cols:main:3", callbacks)
        self.shop.admin_menu_button(ADMIN, "main", "buy")
        callbacks = [b["callback_data"]
                     for row in self.tg.messages[-1][2]["inline_keyboard"]
                     for b in row]
        self.assertIn("adm_menu_move:main:buy:down", callbacks)
        self.assertIn("adm_menu_rename:main:buy", callbacks)
        # preview = customer view (no admin button), chosen style
        self.shop.set_menu_style(ADMIN, "reply")
        self.shop.admin_menu_preview(ADMIN, "main", self.admin_user)
        preview_markup = self.tg.messages[-1][2]
        labels = [b["text"] for row in preview_markup["keyboard"]
                  for b in row]
        self.assertIn("🛒 خرید سرویس", labels)
        self.assertNotIn("🛠 مدیریت", labels)

    def test_editor_callbacks_admin_only(self):
        self.shop.handle_callback({
            "id": "1", "from": {"id": USER},
            "message": {"chat": {"id": USER}},
            "data": "adm_menu_editor"})
        self.assertIn("فقط مدیریت", self.tg.messages[-1][1])
        self.shop.handle_callback({
            "id": "2", "from": {"id": ADMIN},
            "message": {"chat": {"id": ADMIN}},
            "data": "adm_menu_move:main:wallet:up"})
        self.assertEqual(flat_ids(self.shop.menu_layout("main"))[:3],
                         ["buy", "wallet", "services"])
        actions = [r["action"] for r in
                   self.shop.db.all("SELECT action FROM audit")]
        self.assertIn("menu_layout_change", actions)

    def test_add_custom_via_admin_states(self):
        self.shop.handle_callback({
            "id": "1", "from": {"id": ADMIN},
            "message": {"chat": {"id": ADMIN}},
            "data": "adm_menu_add_kind:main:url"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (ADMIN,))
        self.shop.handle_admin_state(
            ADMIN, user, "🌐 کانال ما", "adm_menu_add_label",
            {"which": "main", "kind": "url"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (ADMIN,))
        self.assertEqual(user["state"], "adm_menu_add_content")
        self.shop.handle_admin_state(
            ADMIN, user, "https://t.me/example", "adm_menu_add_content",
            {"which": "main", "kind": "url", "label": "🌐 کانال ما"})
        labels = [b["label"] for row in self.shop.menu_layout("main")["rows"]
                  for b in row]
        self.assertIn("🌐 کانال ما", labels)


class TestMigrationFromV110(unittest.TestCase):
    def test_live_db_shape_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "mashti_bot.db")
            conn = sqlite3.connect(path)
            conn.executescript(botmod.SCHEMA)
            for _version, statements in botmod.MIGRATIONS:
                if _version <= 3:  # v1.1.0 schema
                    for sql in statements:
                        conn.execute(sql)
            conn.execute("INSERT INTO meta VALUES('schema_version','3')")
            conn.execute("INSERT INTO settings VALUES('welcome_text','سلام')")
            conn.execute("INSERT INTO settings VALUES('menu_show_wallet','0')")
            conn.execute("INSERT INTO settings VALUES('brand_name','برند من')")
            conn.execute("INSERT INTO users(tg_id,username,wallet,created_at)"
                         " VALUES(111,'ali',5000,1)")
            conn.execute("INSERT INTO plans(name,gb,days,price) "
                         "VALUES('پلن قدیمی',10,30,99000)")
            conn.commit(); conn.close()

            db = botmod.DB(path)
            botmod.migrate(db)
            self.assertEqual(db.meta_get("schema_version"), "12")
            self.assertEqual(db.setting("welcome_text"), "سلام")
            self.assertEqual(db.setting("brand_name"), "برند من")
            self.assertEqual(db.setting("menu_show_wallet"), "0")
            self.assertEqual(db.setting("menu_style"), "inline")
            self.assertEqual(db.setting("menu_layout"), "")  # default
            self.assertEqual(db.one("SELECT wallet FROM users WHERE tg_id=111")
                             ["wallet"], 5000)
            # idempotent
            botmod.migrate(db)
            self.assertEqual(db.meta_get("schema_version"), "12")

    def test_corrupt_layout_falls_back_to_default(self):
        shop, tg, _panel = make_bot()
        shop.db.set_setting("menu_layout", "{not json")
        self.assertEqual(flat_ids(shop.menu_layout("main"))[:2],
                         ["buy", "services"])
        # layout missing built-ins gets them appended back
        shop.db.set_setting("menu_layout", json.dumps({"rows": [[
            {"id": "wallet", "label": "👛", "kind": "builtin",
             "action": "wallet", "visible": True}]]}))
        ids = flat_ids(shop.menu_layout("main"))
        self.assertEqual(ids[0], "wallet")
        self.assertIn("buy", ids)
        self.assertIn("admin", ids)


if __name__ == "__main__":
    unittest.main()
