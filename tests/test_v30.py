"""v3.0.0 quality-overhaul regression tests."""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bot as botmod

ADMIN, USER = 999, 111


class FakeTG:
    def __init__(self):
        self.messages = []
        self.answered = []

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption="", reply_markup=None):
        return {}

    def answer_callback(self, cb_id, text=""):
        self.answered.append(cb_id)

    def delete_message(self, chat_id, message_id):
        return True


def make(builder=False, brand="فروشگاه نمونه"):
    cfg = botmod.Config(bot_token="1:x", admin_ids={ADMIN},
                        db_path=":memory:", brand=brand,
                        builder_mode=builder)
    db = botmod.DB(":memory:")
    tg = FakeTG()
    shop = botmod.ShopBot(db, tg, cfg)
    # Since v3.6.1 an unconfigured placeholder panel starts inactive
    # and quiet; this fixture is a shop WITH a configured panel.
    db.run("UPDATE panels SET active=1, "
           "base_url='https://panel.example.com', username='admin', "
           "password='x' WHERE id=1")
    return shop, tg


def msg(tg_id, text, chat_type="private", **kw):
    m = {"message_id": 1, "from": {"id": tg_id, "username": "u",
                                   "first_name": "کاربر"},
         "chat": {"id": tg_id, "type": chat_type}, "text": text}
    m.update(kw)
    return m


class TestPersianDigits(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(botmod.normalize_digits("۵۰۰۰۰"), "50000")
        self.assertEqual(botmod.digits_only("۱۲۳۴"), "1234")
        self.assertEqual(botmod.digits_only("١٢٣٤"), "1234")

    def test_validate_setting_persian(self):
        ok, value, _ = botmod.validate_setting("wallet_min_charge", "۵۰۰۰۰")
        self.assertTrue(ok)
        self.assertEqual(value, "50000")
        ok, value, _ = botmod.validate_setting(
            "card_number", "۶۰۳۷۰۰۰۰۰۰۰۰۰۰۰۰")
        self.assertTrue(ok)
        self.assertEqual(len(value), 16)
        ok, value, _ = botmod.validate_setting(
            "wallet_topup_presets", "۵۰۰۰۰،۱۰۰۰۰۰")
        self.assertTrue(ok)
        self.assertEqual(value, "50000,100000")

    def test_last4_persian_digits(self):
        shop, tg = make()
        user = shop.db.ensure_user(USER)
        order = shop.create_order(USER, "buy", 1000, paid_via="card")
        shop.db.set_state(USER, "awaiting_last4", {"order_id": order["id"]})
        user = shop.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        shop.handle_state(USER, user, msg(USER, "۱۲۳۴"), "۱۲۳۴")
        row = shop.db.one("SELECT * FROM orders WHERE id=?", (order["id"],))
        self.assertEqual(row["card_last4"], "1234")


class TestDefaults(unittest.TestCase):
    def test_seed_plans_inactive_samples(self):
        shop, _ = make()
        plans = shop.db.all("SELECT * FROM plans")
        self.assertTrue(plans)
        self.assertTrue(all(not p["active"] for p in plans))
        self.assertTrue(all("(نمونه)" in p["name"] for p in plans))

    def test_migration_deactivates_untouched_old_samples(self):
        shop, _ = make()
        shop.db.run("UPDATE plans SET name='اقتصادی', gb=10, days=30, "
                    "price=99000, active=1 WHERE id=1")
        # Simulate a pre-fast-path DB (v3.1.0 migrate runs fully
        # once per version, then takes the fast path).
        shop.db.meta_set("migrate_fast_ready", "")
        botmod.migrate(shop.db)
        plan = shop.db.one("SELECT * FROM plans WHERE id=1")
        self.assertEqual(plan["active"], 0)
        self.assertIn("(نمونه)", plan["name"])

    def test_migration_keeps_ordered_sample(self):
        shop, _ = make()
        shop.db.run("UPDATE plans SET name='اقتصادی', gb=10, days=30, "
                    "price=99000, active=1 WHERE id=1")
        shop.create_order(USER, "buy", 99000,
                          plan=shop.db.one("SELECT * FROM plans WHERE id=1"))
        botmod.migrate(shop.db)
        self.assertEqual(
            shop.db.one("SELECT active FROM plans WHERE id=1")["active"], 1)

    def test_builder_brand_is_mashti_not_env_shop(self):
        shop, _ = make(builder=True, brand="GOLDEN NET")
        self.assertEqual(shop.brand(), "مشتی بات")

    def test_builder_menu_has_no_legacy_shop_button(self):
        shop, _ = make(builder=True)
        user = shop.db.ensure_user(USER)
        labels = [item[0] for row in shop.builder_rows(user) for item in row]
        self.assertNotIn("🛒 فروشگاه", labels)
        self.assertIn("🤖 ساخت ربات من", labels)

    def test_menu_style_default_inline(self):
        shop, _ = make(builder=True)
        self.assertEqual(shop.menu_style(), "inline")


class TestRobustness(unittest.TestCase):
    def test_unknown_command_friendly(self):
        shop, tg = make()
        shop.handle_message(msg(USER, "/nosuchthing"))
        self.assertIn("نمی‌شناسم", tg.messages[-1][1])

    def test_cancel_clears_state(self):
        shop, tg = make()
        shop.db.ensure_user(USER)
        shop.db.set_state(USER, "awaiting_receipt", {"order_id": 1})
        shop.handle_message(msg(USER, "/cancel"))
        self.assertEqual(
            shop.db.one("SELECT state FROM users WHERE tg_id=?",
                        (USER,))["state"], "")

    def test_group_chat_ignored(self):
        shop, tg = make()
        shop.handle_message(msg(USER, "/start", chat_type="supergroup"))
        self.assertEqual(tg.messages, [])

    def test_sticker_no_menu_flood(self):
        shop, tg = make()
        shop.handle_message(msg(USER, "", sticker={"file_id": "x"}))
        self.assertEqual(len(tg.messages), 1)
        self.assertIn("منو", tg.messages[0][1])

    def test_stale_callback_friendly(self):
        shop, tg = make()
        shop.handle_callback({
            "id": "1", "from": {"id": USER, "username": "u",
                                "first_name": "x"},
            "message": {"chat": {"id": USER}, "message_id": 5},
            "data": "plan:notanumber"})
        self.assertIn("قدیمی", tg.messages[-1][1])

    def test_home_clears_flow_state(self):
        shop, tg = make()
        shop.db.ensure_user(USER)
        shop.db.set_state(USER, "awaiting_last4", {"order_id": 1})
        shop.handle_callback({
            "id": "1", "from": {"id": USER, "username": "u",
                                "first_name": "x"},
            "message": {"chat": {"id": USER}, "message_id": 5},
            "data": "home"})
        self.assertEqual(
            shop.db.one("SELECT state FROM users WHERE tg_id=?",
                        (USER,))["state"], "")

    def test_handle_update_error_friendly_and_no_crash(self):
        shop, tg = make()

        def boom(_msg):
            raise RuntimeError("boom 123456:AAAAAAAAAAAAAAAAAAAAAA")
        shop.handle_message = boom
        shop.handle_update({"message": msg(USER, "/start")})
        texts = [t for _, t, _ in tg.messages]
        self.assertTrue(any("خطای موقت" in t for t in texts))
        self.assertFalse(any("AAAA" in t for t in texts))


class TestTelegramClient(unittest.TestCase):
    def transport_recorder(self):
        calls = []

        def transport(method, url, headers=None, json_body=None,
                      form_body=None, timeout=30, ssl_context=None):
            calls.append((url, json_body))
            return 200, {"ok": True, "result": {"message_id": 9}}
        return calls, transport

    def test_nav_edit_in_place(self):
        calls, transport = self.transport_recorder()
        tg = botmod.Telegram("1:x", transport=transport)
        tg._nav_edit = (USER, 42)
        tg.send_message(USER, "صفحه بعد", botmod.kb([[("🏠 خانه", "home")]]))
        self.assertIn("editMessageText", calls[0][0])
        self.assertEqual(calls[0][1]["message_id"], 42)
        # second message is a fresh send
        tg.send_message(USER, "پیام دیگر", botmod.kb([[("🏠 خانه", "home")]]))
        self.assertIn("sendMessage", calls[1][0])

    def test_long_message_split(self):
        calls, transport = self.transport_recorder()
        tg = botmod.Telegram("1:x", transport=transport)
        tg.send_message(USER, "خط\n" * 3000,
                        botmod.kb([[("🏠 خانه", "home")]]))
        self.assertGreater(len(calls), 1)
        self.assertTrue(all(len(c[1]["text"]) <= 4096 for c in calls))
        self.assertIsNone(calls[0][1].get("reply_markup"))
        self.assertIsNotNone(calls[-1][1].get("reply_markup"))

    def test_builder_commands(self):
        calls, transport = self.transport_recorder()
        tg = botmod.Telegram("1:x", transport=transport)
        tg.set_commands(builder=True)
        cmds = [c["command"] for c in calls[0][1]["commands"]]
        self.assertIn("create", cmds)
        self.assertIn("mybots", cmds)
        self.assertNotIn("buy", cmds)


class TestCategoryCallback(unittest.TestCase):
    def test_long_persian_category_callback_within_64_bytes(self):
        shop, tg = make()
        long_cat = "دسته‌بندی بسیار طولانی فروشگاه اشتراک ویژه"
        shop.db.run("UPDATE plans SET active=1, category=? WHERE id=1",
                    (long_cat,))
        user = shop.db.ensure_user(USER)
        shop.show_categories(USER, user)
        markup = tg.messages[-1][2]
        for row in markup["inline_keyboard"]:
            for btn in row:
                self.assertLessEqual(
                    len(btn["callback_data"].encode()), 64)
        # index resolves back to the category
        shop.handle_callback({
            "id": "1", "from": {"id": USER, "username": "u",
                                "first_name": "x"},
            "message": {"chat": {"id": USER}, "message_id": 5},
            "data": "cat:0"})
        self.assertIn(long_cat, tg.messages[-1][1])


if __name__ == "__main__":
    unittest.main()


class TestAuthAndNetwork(unittest.TestCase):
    def test_get_updates_timeout_retry(self):
        attempts = {"n": 0}

        def flaky(method, url, headers=None, json_body=None,
                  form_body=None, timeout=30, ssl_context=None):
            attempts["n"] += 1
            if attempts["n"] < 3:
                raise TimeoutError("timed out")
            return 200, {"ok": True, "result": [{"update_id": 7}]}
        tg = botmod.Telegram("1:x", transport=flaky)
        self.assertEqual(tg.get_updates(0, 1), [{"update_id": 7}])
        self.assertEqual(attempts["n"], 3)

    def test_401_fallback_to_env_token(self):
        shop, tg = make()
        shop.env_token = "111:envtoken"
        shop.db.set_setting("bot_token_override", "222:badtoken")
        shop.cfg.bot_token = "222:badtoken"

        class BadTG:
            transport = None

            def get_updates(self, offset, timeout):
                raise botmod.HttpError(401, "Unauthorized")
        shop.tg = BadTG()
        # fallback constructs Telegram(env) with BadTG.transport=None ->
        # patch Telegram to a working fake
        orig = botmod.Telegram

        class GoodTG:
            def __init__(self, token, transport=None):
                self.token = token

            def get_updates(self, offset, timeout):
                return []

            def send_message(self, chat_id, text, reply_markup=None):
                tg.messages.append((chat_id, text, reply_markup))
                return {}
        botmod.Telegram = GoodTG
        try:
            self.assertEqual(botmod.poll_once(shop, timeout=0), 0)
        finally:
            botmod.Telegram = orig
        self.assertEqual(shop.db.setting("bot_token_override"), "")
        self.assertEqual(shop.cfg.bot_token, "111:envtoken")
        self.assertTrue(any("نامعتبر" in t for _, t, _ in tg.messages))

    def test_rotate_token_validates_getme(self):
        shop, _ = make()

        class BadFactory:
            def get_me(self):
                raise RuntimeError("401")
        shop.telegram_factory = lambda token: BadFactory()
        ok, _ = shop.rotate_bot_token(ADMIN, "123456:AAAAAAAAAAAAAAAAAAAA")
        self.assertFalse(ok)
        self.assertEqual(shop.db.setting("bot_token_override"), "")

    def test_log_dedupe_and_rotate(self):
        import io
        from contextlib import redirect_stderr
        botmod._LOG_STATE.update(last="", count=0, at=0)
        buf = io.StringIO()
        with redirect_stderr(buf):
            botmod.log_line("[cron poll error] timeout")
            botmod.log_line("[cron poll error] timeout")
            botmod.log_line("[cron poll error] timeout")
        self.assertEqual(buf.getvalue().count("timeout"), 1)
        self.assertIn("تهران", buf.getvalue())


def cb(tg_id, data):
    return {"id": "1", "from": {"id": tg_id, "username": "u",
                                "first_name": "کاربر"},
            "message": {"message_id": 5, "chat": {"id": tg_id}}, "data": data}


def seed_service(bot, tg_id=USER, wallet=1000000):
    bot.db.ensure_user(tg_id)
    bot.db.run("UPDATE users SET wallet=? WHERE tg_id=?", (wallet, tg_id))
    bot.db.run("UPDATE panels SET base_url='https://panel.example.com' "
               "WHERE id=1")
    cur = bot.db.run(
        "INSERT INTO services(tg_id,panel_username,sub_url,gb,days,panel_id,"
        "created_at) VALUES(?,?,?,?,?,?,?)",
        (tg_id, "mb_x", "https://sub.example.com/abc", 10, 30, 1,
         botmod.now_ts()))
    return cur.lastrowid


class TestMoneySafety(unittest.TestCase):
    def test_negative_extra_rejected(self):
        bot, tg = make()
        sid = seed_service(bot)
        bot.handle_callback(cb(USER, f"extra_buy:{sid}:-10"))
        user = bot.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(user["wallet"], 1000000)

    def test_forged_renew_card_no_free_order(self):
        bot, tg = make()
        sid = seed_service(bot)
        bot.handle_callback(cb(USER, f"renew_card:{sid}:forged"))
        self.assertEqual(bot.db.one(
            "SELECT COUNT(*) c FROM orders WHERE kind='renew'")["c"], 0)

    def test_double_tap_renew_wallet_charges_once(self):
        bot, tg = make()
        sid = seed_service(bot)
        bot.db.run("INSERT INTO plans(name,gb,days,price,category,panel_id,"
                   "active) VALUES('p',10,30,99000,'عمومی',1,1)")
        plan_id = bot.db.one("SELECT MAX(id) i FROM plans")["i"]
        bot.db.run("UPDATE services SET plan_id=? WHERE id=?", (plan_id, sid))
        bot.provision_order = lambda oid, actor=None: (True, "ok")
        bot.handle_callback(cb(USER, f"renew:{sid}"))
        nonce = bot.db.state_data(bot.db.ensure_user(USER))["nonce"]
        bot.handle_callback(cb(USER, f"renew_wallet:{sid}:{nonce}"))
        bot.handle_callback(cb(USER, f"renew_wallet:{sid}:{nonce}"))
        user = bot.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(user["wallet"], 1000000 - 99000)
        self.assertEqual(bot.db.one(
            "SELECT COUNT(*) c FROM orders WHERE kind='renew'")["c"], 1)

    def test_no_card_checkout_keeps_discount(self):
        bot, tg = make()
        bot.db.ensure_user(USER)
        bot.db.run("INSERT INTO plans(name,gb,days,price,category,panel_id,"
                   "active) VALUES('p',10,30,99000,'عمومی',1,1)")
        plan_id = bot.db.one("SELECT MAX(id) i FROM plans")["i"]
        bot.db.run("INSERT INTO codes(code,kind,percent,max_uses,created_at)"
                   " VALUES('OFF20','discount',20,1,?)", (botmod.now_ts(),))
        bot.db.set_state(USER, "checkout",
                         {"nonce": "n1", "price": 79200,
                          "discount_code": "OFF20"})
        bot.handle_callback(cb(USER, f"pay_card:{plan_id}:n1"))
        code = bot.db.one("SELECT * FROM codes WHERE code='OFF20'")
        self.assertEqual(code["used_count"], 0)
        self.assertEqual(bot.db.one("SELECT COUNT(*) c FROM orders")["c"], 0)

    def test_discount_display_matches_charge(self):
        bot, tg = make()
        user = bot.db.ensure_user(USER)
        bot.db.run("UPDATE panels SET base_url='https://p.example.com' "
                   "WHERE id=1")
        bot.db.run("INSERT INTO plans(name,gb,days,price,category,panel_id,"
                   "active) VALUES('p',10,30,99000,'عمومی',1,1)")
        plan_id = bot.db.one("SELECT MAX(id) i FROM plans")["i"]
        bot.db.run("INSERT INTO codes(code,kind,percent,max_uses,created_at)"
                   " VALUES('OFF20','discount',20,1,?)", (botmod.now_ts(),))
        bot.db.set_state(USER, "awaiting_code", {"discount_code": "OFF20"})
        bot.show_plan_detail(USER, bot.db.ensure_user(USER), plan_id)
        self.assertIn("۷۹,۲۰۰", tg.messages[-1][1])
        state = bot.db.state_data(bot.db.ensure_user(USER))
        self.assertEqual(state["price"], 79200)

    def test_refunded_order_admin_approve_rededucts(self):
        bot, tg = make()
        bot.db.ensure_user(USER)
        bot.db.run("UPDATE users SET wallet=500000 WHERE tg_id=?", (USER,))
        order = bot.create_order(USER, "buy", 99000, paid_via="wallet")
        bot.db.run("UPDATE orders SET status='provision_failed',"
                   "refunded=1 WHERE id=?", (order["id"],))
        bot.provision_order = lambda oid, actor=None: (True, "ok")
        bot.handle_callback(cb(ADMIN, f"adm_approve:{order['id']}"))
        user = bot.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(user["wallet"], 500000 - 99000)

    def test_wallet_transfer_needs_existing_user(self):
        bot, tg = make()
        seed_service(bot)
        bot.db.set_state(USER, "awaiting_wallet_transfer")
        bot.handle_message(msg(USER, "111999 50000"))
        user = bot.db.one("SELECT * FROM users WHERE tg_id=?", (USER,))
        self.assertEqual(user["wallet"], 1000000)


class TestShopRobustness(unittest.TestCase):
    def test_health_test_uses_test_connection(self):
        bot, tg = make()
        called = []
        class D:
            def test_connection(self):
                called.append(1)
                return True, "ok"
        bot.driver_for = lambda pid: D()
        bot.handle_callback(cb(ADMIN, "adm_health_test"))
        self.assertTrue(called)

    def test_ticket_body_stored_and_empty_rejected(self):
        bot, tg = make()
        bot.db.ensure_user(USER)
        bot.db.set_state(USER, "awaiting_support", {"category": "سایر"})
        bot.handle_message(msg(USER, "", sticker={"file_id": "x"}))
        self.assertEqual(bot.db.one(
            "SELECT COUNT(*) c FROM tickets")["c"], 0)
        bot.handle_message(msg(USER, "سرویس من وصل نمی‌شود"))
        ticket = bot.db.one("SELECT * FROM tickets")
        self.assertEqual(ticket["body"], "سرویس من وصل نمی‌شود")

    def test_import_bare_username_rejected(self):
        bot, tg = make()
        sid = seed_service(bot, tg_id=222)
        bot.db.ensure_user(USER)
        bot.db.set_state(USER, "awaiting_import")
        bot.handle_message(msg(USER, "mb_x"))
        svc = bot.db.one("SELECT * FROM services WHERE id=?", (sid,))
        self.assertEqual(svc["tg_id"], 222)
        bot.db.set_state(USER, "awaiting_import")
        bot.handle_message(msg(USER, "https://sub.example.com/abc"))
        svc = bot.db.one("SELECT * FROM services WHERE id=?", (sid,))
        self.assertEqual(svc["tg_id"], USER)

    def test_maintenance_blocks_callbacks(self):
        bot, tg = make()
        bot.db.ensure_user(USER)
        bot.db.set_setting("maintenance_mode", "1")
        bot.handle_callback(cb(USER, "buy"))
        self.assertIn("به‌روزرسانی", tg.messages[-1][1])

    def test_code_add_validation(self):
        bot, tg = make()
        bot.db.ensure_user(ADMIN)
        for bad in ("BAD discount 150 1", "NEG gift -50000 1",
                    "ZERO gift 1000 0"):
            bot.db.set_state(ADMIN, "adm_code_add")
            bot.handle_message(msg(ADMIN, bad))
        self.assertEqual(bot.db.one(
            "SELECT COUNT(*) c FROM codes")["c"], 0)

    def test_panel_wizard_secrets_encrypted(self):
        bot, tg = make()
        bot.db.ensure_user(ADMIN)
        bot.handle_callback(cb(ADMIN, "adm_panel_add_type:pasarguard"))
        for value in ("پنل من", "https://p.example.com",
                      "admin", "s3cret-pass"):
            bot.handle_message(msg(ADMIN, value))
        user = bot.db.one("SELECT * FROM users WHERE tg_id=?", (ADMIN,))
        self.assertNotIn("s3cret-pass", user["state_data"] or "")

    def test_command_exact_match(self):
        bot, tg = make()
        bot.db.ensure_user(USER)
        bot.handle_message(msg(USER, "/startXYZ"))
        self.assertNotIn("خوش آمدید", tg.messages[-1][1])

    def test_test_claim_unburned_on_failure(self):
        bot, tg = make()
        user = bot.db.ensure_user(USER)
        bot.db.run("UPDATE panels SET base_url='https://p.example.com' "
                   "WHERE id=1")
        bot.db.set_setting("test_enabled", "1")
        bot.provision_order = lambda oid, actor=None: (False, "down")
        bot.do_claim_test(USER, user, 1)
        self.assertEqual(bot.db.one(
            "SELECT COUNT(*) c FROM test_claims")["c"], 0)
