import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod
from tests.test_v13 import FakeTG, make_shop, ADMIN, USER


class TestReferralAndBackup367(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg = make_shop()
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")

    def test_referral_reward_accepts_units(self):
        for raw, want in [("5000", "5000"), ("5000 تومان", "5000"),
                          ("۵ هزار تومان", "5000"), ("1 میلیون", "1000000"),
                          ("۱۰٬۰۰۰ تومان", "10000")]:
            ok, value, _ = botmod.validate_setting(
                "referral_reward_toman", raw)
            self.assertTrue(ok, raw)
            self.assertEqual(value, want, raw)

    def test_referral_toggle_hides_button_and_blocks_page(self):
        self.shop.db.set_setting("referral_enabled", "0")
        markup = self.shop.menu_markup("main", self.user, "inline")
        labels = [b["text"] for row in markup["inline_keyboard"]
                  for b in row]
        self.assertNotIn("👥 دعوت دوستان", labels)
        self.shop.handle_callback({
            "id": "1", "data": "referral",
            "message": {"chat": {"id": USER}},
            "from": {"id": USER, "username": "ali", "first_name": "علی"}})
        self.assertIn("غیرفعال", self.tg.messages[-1][1])

    def test_referral_reward_pays_only_when_enabled(self):
        inviter = self.shop.db.ensure_user(222, "inv", "دعوت‌کننده")
        self.shop.db.run("UPDATE users SET referred_by=222 WHERE tg_id=?",
                         (USER,))
        self.shop.db.set_setting("referral_reward_toman", "5000")
        self.shop.db.set_setting("referral_enabled", "0")
        order = self.shop.create_order(USER, "buy", 99000, paid_via="wallet")
        self.shop.db.run("UPDATE orders SET status='completed' WHERE id=?",
                         (order["id"],))
        order = self.shop.db.one("SELECT * FROM orders WHERE id=?",
                                 (order["id"],))
        self.shop._after_completed(order)
        wallet = self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=222")["wallet"]
        self.assertEqual(wallet, 0)
        # Turn it on: the same first purchase now pays the inviter.
        self.shop.db.set_setting("referral_enabled", "1")
        self.shop._after_completed(order)
        wallet = self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=222")["wallet"]
        self.assertEqual(wallet, 5000)

    def test_backup_buttons_in_admin_settings(self):
        self.shop.admin_settings(ADMIN)
        markup = self.tg.messages[-1][2]
        pairs = [(b["text"], b["callback_data"])
                 for row in markup["inline_keyboard"] for b in row]
        self.assertIn(("🗄 گرفتن بکاپ", "adm_backup"), pairs)
        self.assertIn(("♻️ وارد کردن بکاپ", "adm_restore"), pairs)


if __name__ == "__main__":
    unittest.main()
