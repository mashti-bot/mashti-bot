"""Phase 3 of v3.5.0: Faoxima-style private admin log group.

Everything mocked (fake Telegram transport, fake panel); no live
calls, fake tokens only, nothing deployed.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot as botmod  # noqa: E402
from test_bot import ADMIN, USER, make_bot, plan_row  # noqa: E402

GROUP = -1001234567890
OTHER_GROUP = -1009999999999
DAY = 86400


class LogTG:
    """Fake Telegram transport recording every payload."""

    def __init__(self):
        self.messages = []    # (chat_id, text, markup)
        self.photos = []      # (chat_id, photo, caption, markup)
        self.documents = []   # (chat_id, filename, data, caption)
        self.edits = []       # (kind, chat_id, message_id, text, markup)
        self.answers = []     # (callback_id, text)
        self.fail_chats = set()
        self._nav_edit = None

    def _check(self, chat_id):
        if chat_id in self.fail_chats:
            raise botmod.HttpError(
                403, {"ok": False,
                      "description": "bot was kicked from the group"})

    def send_message(self, chat_id, text, reply_markup=None):
        self._check(chat_id)
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption="", reply_markup=None):
        self._check(chat_id)
        self.photos.append((chat_id, photo, caption, reply_markup))
        return {"message_id": 1000 + len(self.photos)}

    def send_document_bytes(self, chat_id, filename, data, caption=""):
        self._check(chat_id)
        self.documents.append((chat_id, filename, data, caption))
        return {"message_id": 2000 + len(self.documents)}

    def edit_message(self, chat_id, message_id, text, reply_markup=None):
        self._check(chat_id)
        self.edits.append(("text", chat_id, message_id, text,
                           reply_markup))
        return {"message_id": message_id}

    def edit_caption(self, chat_id, message_id, caption,
                     reply_markup=None):
        self._check(chat_id)
        self.edits.append(("caption", chat_id, message_id, caption,
                           reply_markup))
        return {"message_id": message_id}

    def answer_callback(self, cb_id, text=""):
        self.answers.append((cb_id, text))

    def delete_message(self, chat_id, message_id):
        return True

    def get_chat_member(self, chat_id, user_id):
        return {"status": "member"}


def buttons_of(markup):
    out = []
    for row in (markup or {}).get("inline_keyboard", []):
        for btn in row:
            out.append(btn.get("callback_data", ""))
    return out


class LogBase(unittest.TestCase):
    def setUp(self):
        self.shop, _tg, self.panel = make_bot()
        self.tg = LogTG()
        self.shop.tg = self.tg
        self.user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.plan = plan_row(self.shop)
        self.shop.db.run("UPDATE plans SET active=1 WHERE id=?",
                         (self.plan["id"],))

    def set_group(self, group=GROUP):
        self.shop.db.set_setting("log_group_id", str(group))
        self.shop.db.set_setting("log_group_title", "لاگ مدیریت")
        self.tg.messages.clear()
        self.tg.photos.clear()
        self.tg.documents.clear()

    def group_texts(self):
        return [t for c, t, _m in self.tg.messages if c == GROUP]

    def group_all_text(self):
        parts = list(self.group_texts())
        parts += [cap for c, _p, cap, _m in self.tg.photos
                  if c == GROUP]
        parts += [cap for c, _f, _d, cap in self.tg.documents
                  if c == GROUP]
        return "\n".join(parts)

    def dm_texts(self, who=ADMIN):
        return [t for c, t, _m in self.tg.messages if c == who]

    def msg(self, who, text="", chat_id=None, chat_type="private",
            photo=None, username="ali"):
        m = {"chat": {"id": who if chat_id is None else chat_id,
                      "type": chat_type, "title": "لاگ مدیریت"},
             "from": {"id": who, "username": username,
                      "first_name": "علی"},
             "text": text, "message_id": 42}
        if photo:
            m["photo"] = [{"file_id": photo,
                           "file_unique_id": "uniq-" + photo}]
        return m

    def cb(self, who, data, chat_id=None, chat_type="private",
           message_id=77, caption=None, photo=None):
        message = {"chat": {"id": who if chat_id is None else chat_id,
                            "type": chat_type},
                   "message_id": message_id}
        if caption is not None:
            message["caption"] = caption
        if photo:
            message["photo"] = [{"file_id": photo}]
        return {"id": "cb1", "from": {"id": who, "username": "ali",
                                      "first_name": "علی"},
                "data": data, "message": message}

    def receipt_order(self, kind="buy", amount=None):
        """Card order with a receipt already submitted."""
        if kind == "wallet_topup":
            order = self.shop.create_order(
                USER, kind, amount or 100_000, paid_via="card")
        else:
            order = self.shop.create_order(
                USER, kind, amount or self.plan["price"],
                plan=self.plan, paid_via="card")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        self.shop.start_card_payment(USER, user, order)
        self.shop.handle_message(self.msg(USER, "1234"))
        self.shop.handle_message(self.msg(USER, photo="receipt-file"))
        return self.shop.db.one("SELECT * FROM orders WHERE id=?",
                                (order["id"],))


class TestSetup(LogBase):
    def test_setlog_from_admin_in_group(self):
        self.shop.handle_message(self.msg(
            ADMIN, "/setlog@GoldenNetShopBot", GROUP, "supergroup",
            username="boss"))
        self.assertEqual(self.shop.log_group_id(), GROUP)
        self.assertEqual(self.shop.db.setting("log_group_title"),
                         "لاگ مدیریت")
        self.assertTrue(any("گروه لاگ" in t and "خصوصی" in t
                            for t in self.group_texts()))

    def test_setlog_from_non_admin_is_silent(self):
        self.shop.handle_message(self.msg(
            USER, "/setlog", GROUP, "supergroup"))
        self.assertIsNone(self.shop.log_group_id())
        self.assertEqual(self.tg.messages, [])

    def test_group_silence_otherwise(self):
        self.set_group()
        for who, text in ((USER, "سلام"), (ADMIN, "سلام"),
                          (USER, "/start"), (ADMIN, "/admin"),
                          (USER, "/setlog")):
            self.shop.handle_message(self.msg(
                who, text, OTHER_GROUP, "group"))
        self.assertEqual(
            [m for m in self.tg.messages if m[0] == OTHER_GROUP], [])
        # no user row created for a stranger talking in a group
        self.shop.handle_message(self.msg(
            555, "سلام", GROUP, "supergroup", username="stranger"))
        self.assertIsNone(self.shop.db.one(
            "SELECT 1 FROM users WHERE tg_id=555"))

    def test_setlog_send_failure_not_saved_admin_dmed(self):
        self.tg.fail_chats.add(GROUP)
        self.shop.handle_message(self.msg(
            ADMIN, "/setlog", GROUP, "supergroup", username="boss"))
        self.assertIsNone(self.shop.log_group_id())
        self.assertTrue(any("نتوانست" in t
                            for t in self.dm_texts()))

    def test_unsetlog_admin_only(self):
        self.set_group()
        self.shop.handle_message(self.msg(
            USER, "/unsetlog", GROUP, "supergroup"))
        self.assertEqual(self.shop.log_group_id(), GROUP)
        self.shop.handle_message(self.msg(
            ADMIN, "/unsetlog", GROUP, "supergroup", username="boss"))
        self.assertIsNone(self.shop.log_group_id())

    def test_manual_id_flow_with_test_send(self):
        self.shop.db.ensure_user(ADMIN, "boss", "رئیس")
        self.shop.handle_callback(self.cb(ADMIN, "adm_loggroup_id"))
        self.assertEqual(
            self.shop.db.one("SELECT state FROM users WHERE tg_id=?",
                             (ADMIN,))["state"], "adm_loggroup_id")
        self.shop.handle_message(self.msg(
            ADMIN, "-100555444333", username="boss"))
        self.assertEqual(self.shop.log_group_id(), -100555444333)
        self.assertTrue(any(c == -100555444333
                            for c, _t, _m in self.tg.messages))

    def test_manual_id_invalid_and_unreachable(self):
        self.shop.db.ensure_user(ADMIN, "boss", "رئیس")
        ok, _msg = self.shop.set_log_group(ADMIN, 12345)
        self.assertFalse(ok)
        self.tg.fail_chats.add(GROUP)
        ok, _msg = self.shop.set_log_group(ADMIN, GROUP)
        self.assertFalse(ok)
        self.assertIsNone(self.shop.log_group_id())

    def test_test_button_and_remove_flow(self):
        self.set_group()
        self.shop.handle_callback(self.cb(ADMIN, "adm_loggroup_test"))
        self.assertTrue(any("تست" in t for t in self.group_texts()))
        self.tg.fail_chats.add(GROUP)
        ok, _msg = self.shop.test_log_group(ADMIN)
        self.assertFalse(ok)
        self.tg.fail_chats.clear()
        self.shop.handle_callback(
            self.cb(ADMIN, "adm_loggroup_remove_confirm"))
        self.assertIsNone(self.shop.log_group_id())

    def test_admin_screen_and_settings_entry(self):
        self.set_group()
        self.shop.admin_log_group(ADMIN)
        text, markup = self.tg.messages[-1][1], self.tg.messages[-1][2]
        self.assertIn(str(GROUP), text)
        self.assertIn("خصوصی", text)
        self.assertIn("بکاپ", text)
        cbs = buttons_of(markup)
        for expected in ("adm_loggroup_id", "adm_loggroup_test",
                         "adm_loggroup_backup", "adm_loggroup_remove",
                         "adm_log_dest",
                         "adm_log_toggle:log_notify_receipts",
                         "adm_log_toggle:log_notify_backup"):
            self.assertIn(expected, cbs)
        self.shop.admin_settings_group(ADMIN, "notifications")
        self.assertIn("adm_loggroup",
                      buttons_of(self.tg.messages[-1][2]))
        # toggle flips and persists
        self.shop.handle_callback(
            self.cb(ADMIN, "adm_log_toggle:log_notify_orders"))
        self.assertEqual(
            self.shop.db.setting("log_notify_orders"), "0")
        # destination cycles both -> group -> dm
        self.shop.handle_callback(self.cb(ADMIN, "adm_log_dest"))
        self.assertEqual(
            self.shop.db.setting("log_backup_destination"), "group")

    def test_category_and_master_toggles(self):
        self.set_group()
        for cat, _label in botmod.LOG_CATEGORIES:
            self.assertTrue(
                self.shop.send_log(cat, f"پیام {cat}"), cat)
            self.shop.db.set_setting(f"log_notify_{cat}", "0")
            self.assertFalse(
                self.shop.send_log(cat, "نباید بیاید"), cat)
            self.shop.db.set_setting(f"log_notify_{cat}", "1")
        self.shop.db.set_setting("log_group_enabled", "0")
        self.assertFalse(self.shop.send_log("orders", "خاموش"))
        self.shop.db.set_setting("log_group_enabled", "1")
        self.shop.db.set_setting("log_group_id", "")
        self.assertFalse(self.shop.send_log("orders", "بی‌گروه"))


class TestReceipts(LogBase):
    def test_receipt_to_group_with_buttons(self):
        self.set_group()
        order = self.receipt_order()
        photos = [p for p in self.tg.photos if p[0] == GROUP]
        self.assertEqual(len(photos), 1)
        _c, photo, caption, markup = photos[0]
        self.assertEqual(photo, "receipt-file")
        self.assertIn(f"#{order['id']}", caption)
        self.assertIn(str(USER), caption)
        self.assertIn("@ali", caption)
        self.assertIn("1234", caption)  # card last4 only
        self.assertIn(self.plan["name"], caption)
        self.assertEqual(
            buttons_of(markup),
            [f"adm_approve:{order['id']}", f"adm_reject:{order['id']}"])
        # admin DM copy still sent (existing behaviour)
        self.assertTrue(any(c == ADMIN for c, _p, _cap, _m
                            in self.tg.photos))

    def test_approve_from_group_by_admin(self):
        self.set_group()
        order = self.receipt_order()
        caption = [p[2] for p in self.tg.photos if p[0] == GROUP][0]
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_approve:{order['id']}", GROUP, "supergroup",
            message_id=900, caption=caption, photo="receipt-file"))
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?",
                               (order["id"],))
        self.assertEqual(row["status"], "completed")
        self.assertEqual(self.panel.create_calls, 1)
        # original group message stamped, buttons removed
        edits = [e for e in self.tg.edits if e[1] == GROUP]
        self.assertEqual(len(edits), 1)
        self.assertIn("تأیید شد", edits[0][3])
        self.assertEqual(edits[0][4], {"inline_keyboard": []})
        # delivered log line, without the sub link
        self.assertIn("تحویل شد", self.group_all_text())
        self.assertNotIn("panel.example.com/sub",
                         self.group_all_text())

    def test_non_admin_cannot_press_group_buttons(self):
        self.set_group()
        order = self.receipt_order()
        before = len(self.tg.messages)
        self.shop.handle_callback(self.cb(
            USER, f"adm_approve:{order['id']}", GROUP, "supergroup",
            caption="رسید", photo="receipt-file"))
        row = self.shop.db.one("SELECT * FROM orders WHERE id=?",
                               (order["id"],))
        self.assertEqual(row["status"], "pending_review")
        self.assertEqual(self.panel.create_calls, 0)
        self.assertEqual(len(self.tg.messages), before)  # no spam
        self.assertTrue(any("فقط ادمین" in text
                            for _id, text in self.tg.answers))

    def test_buttons_in_other_group_ignored(self):
        self.set_group()
        order = self.receipt_order()
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_approve:{order['id']}", OTHER_GROUP, "group",
            caption="رسید", photo="receipt-file"))
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM orders WHERE id=?",
            (order["id"],))["status"], "pending_review")

    def test_reject_from_group_wallet_topup(self):
        self.set_group()
        order = self.receipt_order(kind="wallet_topup")
        self.assertIn("درخواست شارژ کیف پول", self.group_all_text())
        caption = [p[2] for p in self.tg.photos if p[0] == GROUP][0]
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_reject:{order['id']}", GROUP, "supergroup",
            caption=caption, photo="receipt-file"))
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM orders WHERE id=?",
            (order["id"],))["status"], "rejected")
        self.assertIn("رد شد", self.group_all_text())
        self.assertTrue(any("رد شد" in e[3] for e in self.tg.edits))
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?",
            (USER,))["wallet"], 0)

    def test_receipts_toggle_off(self):
        self.set_group()
        self.shop.db.set_setting("log_notify_receipts", "0")
        self.receipt_order()
        self.assertEqual([p for p in self.tg.photos if p[0] == GROUP],
                         [])


class TestEvents(LogBase):
    def test_new_user_once_admin_excluded(self):
        self.set_group()
        self.shop.handle_message(self.msg(
            777, "/start", username="newbie"))
        self.assertIn("کاربر جدید", self.group_all_text())
        self.assertIn("777", self.group_all_text())
        count = len(self.group_texts())
        self.shop.handle_message(self.msg(
            777, "/start", username="newbie"))
        self.shop.handle_message(self.msg(
            ADMIN, "/start", username="boss"))
        self.assertEqual(len(self.group_texts()), count)

    def test_order_created_delivered_renewed(self):
        self.set_group()
        self.shop.wallet_change(USER, 1_000_000, "seed")
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        self.shop.db.set_state(USER, "checkout", {"nonce": "n1"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        self.shop.checkout_wallet(USER, user, self.plan["id"], "n1")
        text = self.group_all_text()
        self.assertIn("سفارش جدید", text)
        self.assertIn("تحویل شد", text)
        self.assertIn(self.plan["name"], text)
        self.assertNotIn("panel.example.com/sub", text)
        service = self.shop.db.one(
            "SELECT * FROM services WHERE tg_id=?", (USER,))
        order = self.shop.create_order(
            USER, "renew", self.plan["price"], plan=self.plan,
            service=service, gb=self.plan["gb"],
            days=self.plan["days"], paid_via="wallet")
        self.shop.provision_order(order["id"])
        self.assertIn("تمدید انجام شد", self.group_all_text())

    def test_orders_toggle_off(self):
        self.set_group()
        self.shop.db.set_setting("log_notify_orders", "0")
        order = self.shop.create_order(
            USER, "buy", self.plan["price"], plan=self.plan,
            paid_via="wallet")
        self.shop.provision_order(order["id"])
        self.assertEqual(self.group_texts(), [])

    def test_wallet_topup_approved(self):
        self.set_group()
        order = self.receipt_order(kind="wallet_topup", amount=50_000)
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_approve:{order['id']}", GROUP, "supergroup",
            caption="رسید", photo="receipt-file"))
        self.assertIn("شارژ کیف پول تأیید شد", self.group_all_text())
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?",
            (USER,))["wallet"], 50_000)

    def test_ticket_opened_reply_button_and_first_reply(self):
        self.set_group()
        self.shop.db.set_state(USER, "awaiting_support",
                               {"category": "خرید و پرداخت"})
        self.shop.handle_message(self.msg(USER, "پرداخت کردم ولی نشد"))
        ticket = self.shop.db.one("SELECT * FROM tickets")
        self.assertIn(f"تیکت جدید #{ticket['id']}",
                      self.group_all_text())
        markups = [m for c, _t, m in self.tg.messages if c == GROUP]
        self.assertTrue(any(
            f"adm_ticket_reply:{ticket['id']}" in buttons_of(m)
            for m in markups))
        # admin presses reply in the group: prompt goes to admin DM
        self.shop.db.ensure_user(ADMIN, "boss", "رئیس")
        group_before = len(self.group_texts())
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_ticket_reply:{ticket['id']}", GROUP,
            "supergroup"))
        self.assertEqual(len(self.group_texts()), group_before)
        self.assertTrue(any("پاسخ تیکت" in t
                            for t in self.dm_texts()))
        self.shop.handle_message(self.msg(
            ADMIN, "بررسی شد، فعال است", username="boss"))
        self.assertIn("اولین پاسخ", self.group_all_text())
        # second reply: no duplicate first-reply log
        count = self.group_all_text().count("اولین پاسخ")
        self.shop.db.set_state(ADMIN, "adm_ticket_reply",
                               {"ticket_id": ticket["id"]})
        self.shop.handle_message(self.msg(
            ADMIN, "باز هم پیام", username="boss"))
        self.assertEqual(
            self.group_all_text().count("اولین پاسخ"), count)

    def test_panel_error_and_recovery(self):
        self.set_group()
        self.shop.db.run("UPDATE panels SET last_health_ok=1")

        class StubDriver:
            ok = False
            last_credit_gb = None

            def test_connection(self):
                return self.ok, "ok" if self.ok else "connection refused"

        stub = StubDriver()
        self.shop._drivers[1] = stub
        self.panel.fail = True
        self.shop.db.meta_set("last_health_run", 0)
        self.shop._health_checks()
        self.assertIn("پاسخ نمی‌دهد", self.group_all_text())
        count = len(self.group_texts())
        self.shop.db.meta_set("last_health_run", 0)
        self.shop._health_checks()  # still down: no repeat
        self.assertEqual(len(self.group_texts()), count)
        stub.ok = True
        self.shop.db.meta_set("last_health_run", 0)
        self.shop._health_checks()
        self.assertIn("دوباره وصل شد", self.group_all_text())

    def test_low_credit_dedupe_and_recovery(self):
        self.set_group()
        panel = self.shop.panel_row(1)
        self.assertTrue(self.shop.check_low_credit(panel, 5))
        self.assertIn("اعتبار", self.group_all_text())
        self.assertFalse(self.shop.check_low_credit(panel, 4))
        self.assertFalse(self.shop.check_low_credit(panel, 3))
        self.assertEqual(
            self.group_all_text().count("کم شده است"), 1)
        self.shop.check_low_credit(panel, 50)  # recovered + re-arm
        self.assertIn("برگشت", self.group_all_text())
        self.assertTrue(self.shop.check_low_credit(panel, 2))
        # threshold 0 = off
        self.shop.db.set_setting("log_low_credit_gb", "0")
        self.shop.check_low_credit(panel, 50)
        self.assertFalse(self.shop.check_low_credit(panel, 1))

    def test_low_credit_via_health_check(self):
        self.set_group()
        self.shop.db.run(
            "UPDATE panels SET type='redox', last_health_ok=1")

        class StubDriver:
            last_credit_gb = 3.0

            def test_connection(self):
                return True, "ok"

        self.shop._drivers[1] = StubDriver()
        self.shop.db.meta_set("last_health_run", 0)
        self.shop._health_checks()
        self.assertIn("کم شده است", self.group_all_text())
        self.assertEqual(
            self.shop.panel_row(1)["last_credit_gb"], 3.0)

    def test_expiry_daily_summary_once(self):
        self.set_group()
        now = botmod.now_ts()
        for i, days in enumerate((1, 2, 10)):
            self.shop.db.run(
                "INSERT INTO services(tg_id,panel_username,gb,days,"
                "status,expires_at,created_at) VALUES(?,?,?,?,?,?,?)",
                (USER, f"svc{i}", 10, 30, "active",
                 now + days * DAY, now))
        self.shop._log_expiry_summary()
        self.assertIn("خلاصه انقضا", self.group_all_text())
        self.assertIn("2 سرویس", self.group_all_text())
        count = len(self.group_texts())
        self.shop._log_expiry_summary()  # same day: silent
        self.assertEqual(len(self.group_texts()), count)


class TestBackup(LogBase):
    def group_docs(self):
        return [d for d in self.tg.documents if d[0] == GROUP]

    def dm_docs(self):
        return [d for d in self.tg.documents if d[0] == ADMIN]

    def test_backup_destinations(self):
        self.set_group()
        result = self.shop.send_backup()  # default both
        self.assertTrue(result["group"])
        self.assertEqual(len(self.group_docs()), 1)
        self.assertEqual(len(self.dm_docs()), 1)
        self.assertIn("حساس", self.group_docs()[0][3])
        self.assertTrue(
            self.group_docs()[0][2].startswith(b"SQLite format 3"))
        self.shop.db.set_setting("log_backup_destination", "group")
        self.tg.documents.clear()
        self.shop.send_backup()
        self.assertEqual(len(self.group_docs()), 1)
        self.assertEqual(len(self.dm_docs()), 0)
        self.shop.db.set_setting("log_backup_destination", "dm")
        self.tg.documents.clear()
        self.shop.send_backup()
        self.assertEqual(len(self.group_docs()), 0)
        self.assertEqual(len(self.dm_docs()), 1)

    def test_backup_category_off_and_no_group(self):
        self.set_group()
        self.shop.db.set_setting("log_notify_backup", "0")
        self.shop.send_backup()
        self.assertEqual(len(self.group_docs()), 0)
        self.assertEqual(len(self.dm_docs()), 1)
        self.shop.db.set_setting("log_notify_backup", "1")
        self.shop.db.set_setting("log_group_id", "")
        self.tg.documents.clear()
        self.shop.send_backup()
        self.assertEqual(len(self.group_docs()), 0)
        self.assertEqual(len(self.dm_docs()), 1)

    def test_manual_backup_button_and_scheduled(self):
        self.set_group()
        self.shop.handle_callback(
            self.cb(ADMIN, "adm_loggroup_backup"))
        self.assertEqual(len(self.group_docs()), 1)
        self.tg.documents.clear()
        self.shop.db.set_setting("backup_interval_hours", "24")
        self.shop.db.meta_set("last_backup", 0)
        self.shop._scheduled_backup()
        self.assertEqual(len(self.group_docs()), 1)
        self.tg.documents.clear()
        self.shop._scheduled_backup()  # not due again
        self.assertEqual(len(self.group_docs()), 0)


class TestRobustness(LogBase):
    def test_send_failure_dm_once_and_recovery(self):
        self.set_group()
        self.tg.fail_chats.add(GROUP)
        order = self.shop.create_order(
            USER, "buy", self.plan["price"], plan=self.plan,
            paid_via="card")
        self.assertIsNotNone(order)  # flow not blocked
        failures = [t for t in self.dm_texts()
                    if "گروه لاگ ناموفق" in t]
        self.assertEqual(len(failures), 1)
        self.shop.create_order(
            USER, "buy", self.plan["price"], plan=self.plan,
            paid_via="card")
        failures = [t for t in self.dm_texts()
                    if "گروه لاگ ناموفق" in t]
        self.assertEqual(len(failures), 1)  # no retry/DM storm
        self.assertTrue(self.shop.db.one(
            "SELECT 1 FROM audit WHERE "
            "action='log_group_send_failed'"))
        # recovery clears the marker; a new failure DMs again
        self.tg.fail_chats.clear()
        self.assertTrue(self.shop.send_log("orders", "برگشت"))
        self.tg.fail_chats.add(GROUP)
        self.assertFalse(self.shop.send_log("orders", "دوباره خراب"))
        failures = [t for t in self.dm_texts()
                    if "گروه لاگ ناموفق" in t]
        self.assertEqual(len(failures), 2)

    def test_purchase_not_blocked_by_group_failure(self):
        self.set_group()
        self.tg.fail_chats.add(GROUP)
        self.shop.wallet_change(USER, 1_000_000, "seed")
        self.shop.db.set_state(USER, "checkout", {"nonce": "n9"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        ok = self.shop.checkout_wallet(
            USER, user, self.plan["id"], "n9")
        self.assertTrue(ok)
        self.assertEqual(self.panel.create_calls, 1)

    def test_no_secrets_in_group_payloads(self):
        self.set_group()
        secrets = ["sk_live_FAKESECRET123456", "panel-password-x",
                   "6037000000000000",
                   "https://panel.example.com/sub/secretuser",
                   "proxy-password-x"]
        self.shop.db.run(
            "UPDATE panels SET api_key=?, password=?, token=?",
            (secrets[0], secrets[1], secrets[0]))
        self.shop.db.set_setting("card_number", secrets[2])
        order = self.receipt_order()
        self.shop.handle_callback(self.cb(
            ADMIN, f"adm_approve:{order['id']}", GROUP, "supergroup",
            caption="رسید", photo="receipt-file"))
        self.shop.send_backup()
        self.shop.db.set_state(USER, "awaiting_support",
                               {"category": "سایر"})
        self.shop.handle_message(self.msg(
            USER, "لینکم کار نمی‌کند: "
            "https://panel.example.com/sub/secretuser و کارتم "
            "6037000000000000 است"))
        payload = self.group_all_text()
        for secret in secrets:
            self.assertNotIn(secret, payload)
        # sanity: the events really did reach the group
        self.assertIn("رسید جدید", payload)
        self.assertIn("تحویل شد", payload)

    def test_per_shop_isolation_and_builder(self):
        # tenant-like second shop: own DB/settings/admin
        other, _tg2, _panel2 = make_bot()
        other_tg = LogTG()
        other.tg = other_tg
        self.set_group()
        other.db.ensure_user(USER, "ali", "علی")
        plan2 = plan_row(other)
        other.create_order(USER, "buy", plan2["price"], plan=plan2,
                           paid_via="card")
        self.assertEqual(
            [m for m in other_tg.messages if m[0] == GROUP], [])
        self.assertIsNone(other.log_group_id())
        # builder-mode main bot: platform admin can set its own group
        cfg = botmod.Config(
            bot_token="100000001:FAKE-TOKEN-NOT-REAL-FAKE-TOKEN",
            admin_ids={ADMIN}, db_path=":memory:",
            brand="مشتی بات", builder_mode=True)
        builder = botmod.ShopBot(botmod.DB(":memory:"), LogTG(), cfg,
                                 transport=self.panel)
        builder.handle_message(self.msg(
            ADMIN, "/setlog", GROUP, "supergroup", username="boss"))
        self.assertEqual(builder.log_group_id(), GROUP)
        builder.handle_message(self.msg(888, "/start",
                                        username="seller"))
        self.assertTrue(any("کاربر جدید" in t for _c, t, _m
                            in builder.tg.messages if _c == GROUP))


if __name__ == "__main__":
    unittest.main()
