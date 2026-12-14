"""v2.2.0 button redesign: short labels, clean 2-per-row grid, no
duplicate quick actions, layout migration, old reply labels."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
from test_bot import make_bot, ADMIN, USER


def labels_of(markup):
    rows = markup.get("inline_keyboard") or markup.get("keyboard") or []
    return [[b["text"] for b in row] for row in rows]


def flat(markup):
    return [t for row in labels_of(markup) for t in row]


class ButtonBase(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.panel = make_bot()
        self.shop.cfg.admin_ids_ordered = [ADMIN]
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.admin = self.shop.db.ensure_user(ADMIN, "boss", "مدیر")


class TestLabelsAndGrid(ButtonBase):
    def test_builtin_labels_short(self):
        for _bid, label, *_ in botmod.BUILTIN_MAIN_BUTTONS:
            self.assertLessEqual(len(label), 20, label)
        for _bid, label in botmod.BUILTIN_ADMIN_BUTTONS:
            self.assertLessEqual(len(label), 20, label)
        for _key, (label, _g, _k) in botmod.SETTING_DEFS.items():
            self.assertLessEqual(len(label), 20, label)

    def test_kb_enforces_two_per_row_and_dedupes(self):
        markup = botmod.kb([[("الف", "a"), ("ب", "b"), ("ج", "c")],
                            [("الف", "a")]])
        self.assertEqual(labels_of(markup), [["الف", "ب"], ["ج"]])
        pager = botmod.kb([botmod.pager_row("adm_users", 1, 3)])
        self.assertEqual(labels_of(pager),
                         [["◀️ قبلی", "صفحه ۲/۳", "بعدی ▶️"]])

    def test_main_menus_grid_no_duplicates(self):
        for markup in (self.shop.menu_markup("main", self.admin, "inline"),
                       self.shop.menu_markup("main", self.admin, "reply"),
                       self.shop.menu_markup("admin", self.admin, "inline"),
                       self.shop.menu_markup("admin", self.admin, "reply")):
            rows = labels_of(markup)
            self.assertTrue(all(len(r) <= 2 for r in rows), rows)
            texts = flat(markup)
            self.assertEqual(len(texts), len(set(texts)), texts)
        # primary CTA full-width + blue in shop menu
        shop = self.shop.menu_markup("main", self.user, "inline")
        self.assertEqual(labels_of(shop)[0], ["🛒 خرید سرویس"])
        self.assertEqual(shop["inline_keyboard"][0][0]["style"], "primary")

    def test_builder_menu(self):
        self.shop.builder_mode = True
        inline = self.shop.builder_markup(self.admin, "inline")
        self.assertEqual(labels_of(inline)[0], ["🤖 ساخت ربات من"])
        self.assertEqual(inline["inline_keyboard"][0][0]["style"], "primary")
        self.assertTrue(all(len(r) <= 2 for r in labels_of(inline)))
        reply = self.shop.builder_markup(self.user, "reply")
        self.assertEqual(labels_of(reply), labels_of(
            self.shop.builder_markup(self.user, "inline")))
        self.assertTrue(reply["is_persistent"])
        self.assertIn("input_field_placeholder", reply)

    def test_dashboard_no_duplicate_quick_actions(self):
        self.shop.builder_mode = True
        self.shop.db.run(
            "INSERT INTO orders(tg_id,kind,amount,status,created_at,"
            "updated_at) VALUES(?,?,?,?,?,?)",
            (USER, "buy", 1000, "pending_review",
             botmod.now_ts(), botmod.now_ts()))
        self.shop.show_admin(ADMIN, self.admin)
        markup = self.tg.messages[-1][2]
        texts = flat(markup)
        self.assertEqual(len(texts), len(set(texts)), texts)
        self.assertLessEqual(len(texts), 10)
        self.assertTrue(any("سفارش‌ها (۱)" in t for t in texts), texts)
        cbs = [b.get("callback_data") for row in markup["inline_keyboard"]
               for b in row]
        self.assertNotIn("adm_receipts", cbs)   # no quick duplicate
        self.assertNotIn("adm_backup", cbs)
        # reply mode: single clean keyboard message, no quick row
        self.shop.set_menu_style(ADMIN, "reply")
        before = len(self.tg.messages)
        self.shop.show_admin(ADMIN, self.admin)
        self.assertEqual(len(self.tg.messages), before + 1)
        self.assertIn("keyboard", self.tg.messages[-1][2])

    def test_admin_sections_at_most_ten_buttons(self):
        for sec in ("sales", "orders", "users", "tickets", "broadcast",
                    "system", "appearance", "stats", "panels", "plans",
                    "codes"):
            self.shop.admin_section(ADMIN, self.admin, sec)
            markup = self.tg.messages[-1][2]
            self.assertLessEqual(len(flat(markup)), 10, sec)
            self.assertTrue(all(len(r) <= 2
                                for r in labels_of(markup)), sec)
            self.assertEqual(labels_of(markup)[-1],
                             ["🔙 داشبورد", "🏠 خانه"], sec)


class TestMigrationAndOldLabels(ButtonBase):
    def old_layout(self, which):
        labels = {**botmod.OLD_BUILTIN_LABELS,
                  "adm_sec_stats": "📊 آمار و گزارش",
                  "adm_sec_panels": "🖥 پنل‌ها",
                  "adm_sec_plans": "📦 پلن‌ها و انبار",
                  "adm_sec_codes": "🎁 کدها و نماینده‌ها",
                  "adm_sec_appearance": "🎨 ظاهر و منو"}
        new = dict(botmod.BUILTIN_ADMIN_BUTTONS)
        new.update({b: l for b, l, _ in botmod.BUILTIN_MAIN_BUTTONS})
        return {"rows": [[{"id": bid, "kind": "builtin",
                           "label": labels.get(bid, new.get(bid, bid)),
                           "visible": True} for bid in row]
                         for row in botmod.OLD_DEFAULT_PLANS[which]]}

    def test_old_default_layout_becomes_new_default(self):
        for which in ("main", "admin"):
            migrated = botmod.normalize_menu_layout(
                self.old_layout(which), which)
            self.assertEqual(migrated, botmod.default_menu_layout(which))

    def test_customized_layout_kept_labels_shortened(self):
        layout = {"rows": [
            [{"id": "wallet", "kind": "builtin", "label": "👛 پول من",
              "visible": True},
             {"id": "code", "kind": "builtin",
              "label": "🎁 کد هدیه / تخفیف", "visible": True}],
            [{"id": "buy", "kind": "builtin", "label": "🛒 خرید سرویس",
              "visible": True}]]}
        out = botmod.normalize_menu_layout(layout, "main")
        first = out["rows"][0]
        self.assertEqual([b["id"] for b in first], ["wallet", "code"])
        self.assertEqual(first[0]["label"], "👛 پول من")      # rename kept
        self.assertEqual(first[1]["label"], "🎁 کد تخفیف")    # shortened
        self.assertEqual(out["rows"][1][0]["id"], "buy")

    def test_old_admin_sections_fold_into_sales(self):
        layout = {"rows": [[
            {"id": "adm_sec_plans", "kind": "builtin",
             "label": "📦 پلن‌ها و انبار", "visible": True},
            {"id": "adm_sec_users", "kind": "builtin",
             "label": "👥 کاربران", "visible": True}]]}
        out = botmod.normalize_menu_layout(layout, "admin")
        ids = [b["id"] for row in out["rows"] for b in row]
        self.assertIn("adm_sec_sales", ids)
        self.assertNotIn("adm_sec_plans", ids)

    def test_old_reply_labels_still_route(self):
        self.shop.set_menu_style(ADMIN, "reply")
        msg = {"chat": {"id": USER},
               "from": {"id": USER, "username": "ali",
                        "first_name": "علی"},
               "text": "🎁 کد هدیه / تخفیف"}
        self.shop.handle_message(msg)
        self.assertIn("کد", self.tg.messages[-1][1])
        # old admin section label routes for admins only
        msg_admin = {"chat": {"id": ADMIN},
                     "from": {"id": ADMIN, "username": "boss",
                              "first_name": "مدیر"},
                     "text": "📊 آمار و گزارش"}
        self.shop.handle_message(msg_admin)
        self.assertIn("آمار تفصیلی", str(self.tg.messages[-1][2]))
        # builder old labels
        self.shop.builder_mode = True
        msg_builder = dict(msg, text="📘 راهنمای ساخت ربات")
        self.shop.handle_message(msg_builder)
        self.assertIn("BotFather", self.tg.messages[-1][1])


if __name__ == "__main__":
    unittest.main()
