"""v3.6.0: bank-SMS auto-approval + BotFather-owner claim.

Mocked transport only; fake tokens/SMS samples, no live calls.
"""
import hashlib
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bank_sms  # noqa: E402
import bot as botmod  # noqa: E402
from test_bot import ADMIN, USER, make_bot, plan_row  # noqa: E402

SMS_50000 = ("بانک ملت\nواریز به حساب: 500,000 ریال\n"
             "حساب: 1234567890\nموجودی: 5,000,000 ریال\n"
             "پیگیری: 987654321")


def pending_order(shop, amount=50000, user=USER, status="pending_review"):
    plan = plan_row(shop)
    order = shop.create_order(user, "wallet_topup", amount,
                              plan=plan, paid_via="card")
    shop.db.run("UPDATE orders SET status=?, updated_at=? WHERE id=?",
                (status, botmod.now_ts(), order["id"]))
    return shop.db.one("SELECT * FROM orders WHERE id=?",
                       (order["id"],))


def enable_sms(shop, test_mode=False):
    shop.db.set_setting("sms_auto_enabled", "1")
    shop.db.set_setting("sms_test_mode", "1" if test_mode else "0")


class TestParser(unittest.TestCase):
    def test_bank_samples(self):
        cases = [
            (SMS_50000, 50000, "7890", "987654321"),
            ("بانک ملی ایران\nواریز: 500,000 ریال به حساب "
             "0101234567001\nمانده: 2,500,000 ریال", 50000, "7001", ""),
            ("واریز ۲۵۰٬۰۰۰ تومان به کارت ****1234\n"
             "موجودی: ۱٬۰۰۰٬۰۰۰ تومان", 250000, "1234", ""),
            ("بانک سامان\nمبلغ واریز: 750,000 تومان\n"
             "کارت: 621986******5678", 750000, "5678", ""),
            ("بانک پاسارگاد\nواریزی به کارت 502229******4321 "
             "مبلغ 1,000,000 ریال\nشماره پیگیری: 11223344",
             100000, "4321", "11223344"),
            ("حساب شما بستانکار شد: 3000000 ریال\n"
             "مانده: 8000000 ریال", 300000, "", ""),
            ("بانک تجارت\nواریز وجه ٤٥٠٬٠٠٠ تومان\n"
             "مانده: ٩٠٠٬٠٠٠ تومان", 450000, "", ""),
        ]
        for text, amount, tail, tracking in cases:
            parsed = bank_sms.parse_bank_sms(text)
            self.assertIsNotNone(parsed, text)
            self.assertEqual(parsed["amount_toman"], amount, text)
            self.assertEqual(
                parsed["card_last4"] or parsed["account_tail"],
                tail, text)
            self.assertEqual(parsed["tracking"], tracking, text)

    def test_balance_is_not_amount(self):
        parsed = bank_sms.parse_bank_sms(SMS_50000)
        self.assertEqual(parsed["balance_toman"], 500000)
        self.assertEqual(parsed["amount_toman"], 50000)

    def test_withdrawal_never_parses(self):
        for text in ("برداشت از حساب: 500,000 ریال\n"
                     "موجودی: 1,000,000 ریال",
                     "خرید اینترنتی 200,000 تومان از کارت ****1234",
                     "سلام، فردا واریز می‌کنم",
                     ""):
            self.assertIsNone(bank_sms.parse_bank_sms(text), text)

    def test_fingerprint_stable(self):
        a = bank_sms.sms_fingerprint(SMS_50000)
        b = bank_sms.sms_fingerprint(SMS_50000.replace("\n", " \n"))
        self.assertEqual(a, b)


class TestAutoApprove(unittest.TestCase):
    def setUp(self):
        self.shop, self.tg, self.panel = make_bot()
        self.shop.db.ensure_user(USER, "ali", "علی")
        enable_sms(self.shop)

    def wallet(self):
        return self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"]

    def test_exact_match_approves_once(self):
        order = pending_order(self.shop)
        result = self.shop.process_bank_sms(SMS_50000, sender="Mellat")
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["order_id"], order["id"])
        self.assertEqual(self.wallet(), 50000)
        again = self.shop.process_bank_sms(SMS_50000, sender="Mellat")
        self.assertEqual(again["status"], "duplicate")
        self.assertEqual(self.wallet(), 50000)  # never twice

    def test_awaiting_receipt_also_matches(self):
        order = pending_order(self.shop, status="awaiting_receipt")
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["order_id"], order["id"])

    def test_ambiguous_never_approves(self):
        pending_order(self.shop)
        pending_order(self.shop, user=222)
        self.shop.db.ensure_user(222)
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "ambiguous")
        self.assertEqual(self.wallet(), 0)
        alerts = [t for _c, t, _m in self.tg.messages
                  if "هم‌مبلغ" in t]
        self.assertTrue(alerts)

    def test_no_match_and_expired_window(self):
        order = pending_order(self.shop)
        self.shop.db.run(
            "UPDATE orders SET updated_at=? WHERE id=?",
            (botmod.now_ts() - 10 * 3600, order["id"]))
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "no_match")
        self.assertEqual(self.wallet(), 0)

    def test_test_mode_reports_only_then_live_same_sms(self):
        pending_order(self.shop)
        enable_sms(self.shop, test_mode=True)
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "test_match")
        self.assertEqual(self.wallet(), 0)
        enable_sms(self.shop, test_mode=False)
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.wallet(), 50000)

    def test_disabled_never_approves(self):
        pending_order(self.shop)
        self.shop.db.set_setting("sms_auto_enabled", "0")
        self.shop.db.set_setting("sms_test_mode", "0")
        result = self.shop.process_bank_sms(SMS_50000)
        self.assertEqual(result["status"], "test_match")
        self.assertEqual(self.wallet(), 0)

    def test_card_tail_mismatch(self):
        pending_order(self.shop)
        self.shop.db.set_setting("sms_card_last4", "9999")
        result = self.shop.process_bank_sms(
            "واریز 50,000 تومان به کارت ****1234")
        self.assertEqual(result["status"], "card_mismatch")
        self.assertEqual(self.wallet(), 0)

    def test_sender_allowlist(self):
        pending_order(self.shop)
        self.shop.db.set_setting("sms_sender_allowlist", "Mellat,ملت")
        result = self.shop.process_bank_sms(SMS_50000, sender="Spam")
        self.assertEqual(result["status"], "sender_rejected")
        self.assertEqual(self.wallet(), 0)

    def test_telegram_forward_from_admin(self):
        pending_order(self.shop)
        self.shop.handle_message({
            "from": {"id": ADMIN, "first_name": "ادمین"},
            "chat": {"id": ADMIN, "type": "private"},
            "text": SMS_50000})
        self.assertEqual(self.wallet(), 50000)
        self.assertTrue(any("تأیید خودکار" in t
                            for _c, t, _m in self.tg.messages))

    def test_customer_sms_text_does_nothing(self):
        pending_order(self.shop)
        self.shop.handle_message({
            "from": {"id": USER, "first_name": "علی"},
            "chat": {"id": USER, "type": "private"},
            "text": SMS_50000})
        self.assertEqual(self.wallet(), 0)


class TestWebhook(unittest.TestCase):
    def setUp(self):
        import webapp
        self.webapp = webapp
        self.shop, self.tg, self.panel = make_bot()
        self.shop.db.ensure_user(USER)
        enable_sms(self.shop)
        self.shop.db.set_setting("sms_webhook_secret", "s3cret-test")
        self.app = webapp.WebApp(self.shop, admin_password="")

    def test_webhook_approves_and_replay_safe(self):
        pending_order(self.shop)
        out = self.app.sms_webhook(
            {"X-SMS-Secret": "s3cret-test"},
            {"from": "Mellat", "text": SMS_50000}, ip="1.2.3.4")
        self.assertEqual(out["status"], "approved")
        out = self.app.sms_webhook(
            {"Authorization": "Bearer s3cret-test"},
            {"sender": "Mellat", "body": SMS_50000}, ip="1.2.3.4")
        self.assertEqual(out["status"], "duplicate")

    def test_webhook_auth_and_form_fields(self):
        pending_order(self.shop)
        with self.assertRaises(self.webapp.ApiError) as ctx:
            self.app.sms_webhook({}, {"text": SMS_50000})
        self.assertEqual(ctx.exception.status, 401)
        with self.assertRaises(self.webapp.ApiError):
            self.app.sms_webhook({"X-SMS-Secret": "wrong"},
                                 {"text": SMS_50000})
        out = self.app.sms_webhook(
            {}, {"secret": "s3cret-test", "message": "سلام"})
        self.assertEqual(out["status"], "unparsed")


def fresh_shop():
    os.environ.pop("ADMIN_TELEGRAM_IDS", None)
    cfg = botmod.Config(bot_token="123456789:FAKE-TOKEN-NOT-REAL",
                        admin_ids=set(), admin_ids_ordered=[],
                        db_path=":memory:", brand="تازه")
    db = botmod.DB(":memory:")
    from test_bot import FakeTG
    tg = FakeTG()
    return botmod.ShopBot(db, tg, cfg), tg


class TestOwnerClaim(unittest.TestCase):
    def test_first_start_claims_and_locks(self):
        shop, tg = fresh_shop()
        self.assertIsNone(shop.owner_id())
        shop.handle_message({
            "from": {"id": 555, "first_name": "صاحب"},
            "chat": {"id": 555, "type": "private"}, "text": "/start"})
        self.assertEqual(shop.owner_id(), 555)
        self.assertTrue(shop.is_admin(555))
        self.assertTrue(any("صاحب ربات شدید" in t
                            for _c, t, _m in tg.messages))
        ok, _ = shop.claim_owner(666)
        self.assertFalse(ok)
        shop.handle_message({
            "from": {"id": 666, "first_name": "دوم"},
            "chat": {"id": 666, "type": "private"}, "text": "/start"})
        self.assertEqual(shop.owner_id(), 555)
        self.assertFalse(shop.is_admin(666))

    def test_claim_code_required_when_set(self):
        shop, tg = fresh_shop()
        shop.db.meta_set(
            "setup_code_hash",
            hashlib.sha256(b"123456").hexdigest())
        shop.db.meta_set("setup_code_expiry",
                         str(botmod.now_ts() + 3600))
        shop.handle_message({
            "from": {"id": 555}, "chat": {"id": 555, "type": "private"},
            "text": "/start"})
        self.assertIsNone(shop.owner_id())
        shop.handle_message({
            "from": {"id": 555}, "chat": {"id": 555, "type": "private"},
            "text": "/claim 000000"})
        self.assertIsNone(shop.owner_id())
        shop.handle_message({
            "from": {"id": 555}, "chat": {"id": 555, "type": "private"},
            "text": "/claim 123456"})
        self.assertEqual(shop.owner_id(), 555)

    def test_existing_install_never_reclaimed(self):
        shop, _tg, _panel = make_bot()  # env admin ADMIN
        self.assertEqual(shop.owner_id(), ADMIN)
        ok, _ = shop.claim_owner(777)
        self.assertFalse(ok)
        self.assertEqual(shop.owner_id(), ADMIN)

    def test_transfer_and_helper_limits(self):
        shop, _tg = fresh_shop()
        shop.claim_owner(555)
        shop.add_admin(555, 666)  # helper
        ok, _ = shop.transfer_ownership(666, 777)
        self.assertFalse(ok)  # helper cannot transfer
        ok, _ = shop.remove_admin(666, 555)
        self.assertFalse(ok)  # helper cannot remove owner
        ok, _ = shop.remove_admin(666, 666)
        self.assertFalse(ok)  # only owner removes admins
        ok, _ = shop.transfer_ownership(555, 777)
        self.assertTrue(ok)
        self.assertEqual(shop.owner_id(), 777)
        self.assertTrue(shop.is_admin(777))
        ok, _ = shop.remove_admin(777, 666)
        self.assertTrue(ok)


if __name__ == "__main__":
    unittest.main()
