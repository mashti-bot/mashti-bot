"""v3.5.1: RTL/LTR rendering + quiet disabled-panel alerts."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as botmod  # noqa: E402
from test_bot import ADMIN, make_bot  # noqa: E402

RLM, FSI, PDI = "\u200f", "\u2068", "\u2069"


class TestBidiHelpers(unittest.TestCase):
    def test_title_brand_isolated_and_rtl(self):
        out = botmod.bidi_normalize("🛠 داشبورد مدیریت — GOLDEN NET")
        self.assertTrue(out.startswith(RLM))
        self.assertIn(f"{FSI}GOLDEN NET{PDI}", out)

    def test_persian_digits_and_credit(self):
        out = botmod.bidi_normalize("ردوکس: ✅ سالم — اعتبار: 389 گیگ")
        self.assertIn("۳۸۹ گیگ", out)
        self.assertNotIn("389", out)

    def test_code_and_long_numbers_untouched(self):
        out = botmod.bidi_normalize(
            "لینک: <code>https://x.example/sub/abc123</code>\n"
            "کارت: 6037991234567890 سفارش #12 قیمت 50,000 تومان")
        self.assertIn("<code>https://x.example/sub/abc123</code>", out)
        self.assertIn("6037991234567890", out)
        self.assertIn("#12", out)
        self.assertIn("۵۰,۰۰۰ تومان", out)

    def test_username_isolated_each_line_rtl(self):
        out = botmod.bidi_normalize("پشتیبانی: @GoldenNet\nقیمت: 10 گیگ")
        self.assertIn(f"{FSI}@GoldenNet{PDI}", out)
        self.assertTrue(all(line.startswith(RLM)
                            for line in out.split("\n")))
        self.assertIn("۱۰ گیگ", out)

    def test_english_only_unchanged(self):
        self.assertEqual(botmod.bidi_normalize("hello 123"), "hello 123")

    def test_panel_display_name_dedupes(self):
        self.assertEqual(botmod.panel_display_name("ردوکس", "redox"),
                         "ردوکس")
        self.assertEqual(
            botmod.panel_display_name("پنل اصلی", "pasarguard"),
            "پنل اصلی (پاسارگارد)")

    def test_money_and_gb_persian_digits(self):
        self.assertEqual(botmod.fmt_toman(50000), "۵۰,۰۰۰ تومان")
        self.assertIn("۵", botmod.fmt_gb(5 * botmod.GB))


class TestDashboard351(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, _panel = make_bot()
        self.shop.db.run(
            "INSERT INTO panels(id,name,type,active,last_health_ok,"
            "last_credit_gb,created_at) VALUES(90,'ردوکس','redox',1,1,389,0)")
        self.shop.db.run(
            "INSERT INTO panels(id,name,type,active,last_health_ok,created_at)"
            " VALUES(91,'پنل اصلی','pasarguard',1,0,0)")
        self.admin = self.shop.db.ensure_user(ADMIN)

    def dashboard(self):
        self.shop.show_admin(ADMIN, self.admin)
        return self.tg.messages[-1]

    def test_dashboard_clean_lines(self):
        _chat, text, markup = self.dashboard()
        self.assertIn("داشبورد مدیریت</b> —", text)
        self.assertIn("🖥 ردوکس: ✅ سالم — اعتبار: ۳۸۹ گیگ", text)
        self.assertNotIn("ردوکس (ردوکس", text)
        self.assertNotIn("389", text)
        for line in text.split("\n"):
            self.assertNotIn(" | ", line)
        # named alert + disable/reconnect buttons for the down panel
        self.assertIn("پنل «پنل اصلی (پاسارگارد)» پاسخ نمی‌دهد", text)
        callbacks = [b.get("callback_data")
                     for row in markup["inline_keyboard"] for b in row]
        self.assertIn("adm_panel_toggle:91", callbacks)
        self.assertIn("adm_panel_reconnect:91", callbacks)

    def test_disabled_panel_is_quiet(self):
        self.shop.db.run("UPDATE panels SET active=0 WHERE id=91")
        _chat, text, markup = self.dashboard()
        self.assertNotIn("پاسخ نمی‌دهد", text)
        self.assertIn("⛔ غیرفعال", text)
        callbacks = [b.get("callback_data")
                     for row in markup["inline_keyboard"] for b in row]
        self.assertNotIn("adm_panel_toggle:91", callbacks)

    def test_panel_list_no_duplicate_name(self):
        self.shop.admin_panels(ADMIN)
        _chat, _text, markup = self.tg.messages[-1]
        labels = [b["text"] for row in markup["inline_keyboard"]
                  for b in row]
        self.assertTrue(any("ردوکس" in x and "Redox" not in x
                            for x in labels))
        self.assertFalse(any("ردوکس (ردوکس" in x for x in labels))


if __name__ == "__main__":
    unittest.main()


class TestAddPanelButton(unittest.TestCase):
    """«➕ افزودن پنل» prominent + both wizards complete (mocked)."""

    def setUp(self):
        from test_redox_admin import FAKE_KEY, RedoxTransport
        self.fake_key = FAKE_KEY
        self.shop, self.tg, _panel = make_bot()
        self.shop.transport = RedoxTransport()
        self.shop._drivers.clear()
        self.admin = self.shop.db.ensure_user(ADMIN)

    def cb(self, data):
        self.shop.handle_callback(
            {"id": "1", "from": {"id": ADMIN, "username": "u",
                                 "first_name": "ادمین"},
             "message": {"message_id": 5, "chat": {"id": ADMIN}},
             "data": data})

    def text(self, value):
        self.shop.handle_message(
            {"message_id": 7, "from": {"id": ADMIN, "username": "u",
                                       "first_name": "ادمین"},
             "chat": {"id": ADMIN, "type": "private"}, "text": value})

    def callbacks(self):
        markup = self.tg.messages[-1][2] or {}
        return [b.get("callback_data")
                for row in markup.get("inline_keyboard", [])
                for b in row]

    def test_dashboard_has_add_panel_button(self):
        self.shop.show_admin(ADMIN, self.admin)
        self.assertIn("adm_panel_add_choose", self.callbacks())
        labels = [b["text"] for row in
                  self.tg.messages[-1][2]["inline_keyboard"]
                  for b in row]
        self.assertIn("➕ افزودن پنل", labels)

    def test_chooser_offers_types_and_custom_api(self):
        self.cb("adm_panel_add_choose")
        callbacks = self.callbacks()
        for ptype in ("redox", "pasarguard", "marzban", "3x-ui"):
            self.assertIn(f"adm_panel_add_type:{ptype}", callbacks)
        self.assertIn("adm_cpw:start", callbacks)
        self.assertIn("افزودن پنل", self.tg.messages[-1][1])

    def test_add_redox_by_tap_name_key_only(self):
        self.cb("adm_panel_add_type:redox")
        self.text("ردوکس")
        # type was chosen by button: next prompt is the key, not type
        self.assertIn("کلید API ردوکس", self.tg.messages[-1][1])
        self.text(self.fake_key)
        panel = self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'")
        self.assertIsNotNone(panel)
        self.assertEqual(panel["last_health_ok"], 1)
        shown = "\n".join(t for _c, t, _m in self.tg.messages)
        self.assertNotIn(self.fake_key, shown)
        # appears in panel list and can carry a plan
        self.shop.admin_panels(ADMIN)
        labels = [b["text"] for row in
                  self.tg.messages[-1][2]["inline_keyboard"]
                  for b in row]
        self.assertTrue(any("ردوکس" in x for x in labels))
        self.shop.db.run(
            "INSERT INTO plans(name,gb,days,price,category,panel_id,"
            "active) VALUES('پلن ردوکس',10,30,50000,'عمومی',"
            "?,1)", (panel["id"],))
        plan = self.shop.db.one(
            "SELECT * FROM plans WHERE name='پلن ردوکس'")
        self.assertEqual(plan["panel_id"], panel["id"])

    def test_custom_api_wizard_starts_from_chooser(self):
        self.cb("adm_panel_add_choose")
        self.cb("adm_cpw:start")
        user = self.shop.db.one(
            "SELECT state FROM users WHERE tg_id=?", (ADMIN,))
        self.assertEqual(user["state"], "adm_cpw")
