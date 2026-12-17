"""v3.6.1 regressions, both seen live on 2026-12-16 on every bot:

1. Fresh installs showed «پنل اصلی (پاسارگارد): 🚨 خراب (فروش
   متوقف)» + «پاسخ نمی‌دهد» forever: the placeholder default panel
   was created ACTIVE with no base URL/credentials, so the health
   check failed it and alerted. Unconfigured panels must be quiet
   (inactive, no alert, «تنظیم نشده»), including on existing DBs
   after update; configured-but-dead panels must still alert.
2. «pasarguard auth failed (HTTP 405)»: admins paste the dashboard
   URL (…/dashboard/) as base_url; the driver then POSTed to
   …/dashboard/api/admin/token and the web frontend answered 405.
   The base must be reduced to the API root, an http base that
   redirects to https retried over https, and PasarGuard pg_key_
   API keys sent via X-Api-Key.
"""
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
import panels as panelmod
from panels import PanelConfig, make_driver
from test_bot import FakeTG, ADMIN

ENV_KEYS = ("PANEL_MAIN_USERNAME", "PANEL_MAIN_PASSWORD",
            "PANEL_MAIN_TOKEN", "PANEL_MAIN_API_KEY",
            "PASARGUARD_BASE_URL", "PASARGUARD_ADMIN_USERNAME",
            "PASARGUARD_ADMIN_PASSWORD", "PASARGUARD_API_TOKEN",
            "PASARGUARD_API_KEY", "PASARGUARD_GROUP_IDS")


class FreshBotCase(unittest.TestCase):
    def setUp(self):
        self.saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)
        self.calls = []

        def transport(method, url, headers=None, json_body=None,
                      form_body=None, timeout=30, ssl_context=None):
            self.calls.append((method, url))
            return 500, {"detail": "boom"}, {}

        self.transport = transport

    def tearDown(self):
        for k, v in self.saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def fresh_shop(self, db=None):
        cfg = botmod.Config(bot_token="FAKE-TOKEN-NOT-REAL",
                            admin_ids={ADMIN}, db_path=":memory:",
                            brand="Kishnet")
        tg = FakeTG()
        shop = botmod.ShopBot(db or botmod.DB(":memory:"), tg, cfg,
                              transport=self.transport)
        return shop, tg

    def dashboard_text(self, shop, tg):
        user = shop.db.ensure_user(ADMIN)
        tg.messages.clear()
        shop.show_admin(ADMIN, user)
        return "\n".join(t for _, t, _ in tg.messages)


class TestPlaceholderPanelQuiet(FreshBotCase):
    def test_fresh_install_placeholder_inactive_no_alert(self):
        shop, tg = self.fresh_shop()
        panel = shop.panel_row(1)
        self.assertEqual(panel["active"], 0)
        self.assertFalse(shop.panel_is_configured(panel))
        # Health check must not test it, mark it broken, or alert.
        shop.db.meta_set("last_health_run", 0)
        tg.messages.clear()
        shop._health_checks()
        self.assertEqual(self.calls, [])
        self.assertEqual(tg.messages, [])
        self.assertIsNone(shop.panel_row(1)["last_health_ok"])
        text = self.dashboard_text(shop, tg)
        self.assertIn("تنظیم نشده", text)
        self.assertNotIn("خراب", text)
        self.assertNotIn("پاسخ نمی‌دهد", text)
        self.assertEqual(shop.dashboard_stats()["panels_down"], 0)

    def test_existing_broken_placeholder_quieted_on_update(self):
        shop, tg = self.fresh_shop()
        # Simulate a pre-3.6.1 DB: placeholder active + health failed.
        shop.db.run("UPDATE panels SET active=1, last_health_ok=0, "
                    "base_url='', username='', password='', token='', "
                    "api_key='' WHERE id=1")
        shop2, tg2 = self.fresh_shop(db=shop.db)
        self.assertEqual(shop2.panel_row(1)["active"], 0)
        text = self.dashboard_text(shop2, tg2)
        self.assertNotIn("خراب", text)
        self.assertNotIn("پاسخ نمی‌دهد", text)

    def test_configured_dead_panel_still_alerts(self):
        shop, tg = self.fresh_shop()
        shop.db.run(
            "UPDATE panels SET active=1, last_health_ok=0, "
            "base_url='https://panel.example.com:8000', "
            "username='admin', password='x' WHERE id=1")
        shop2, tg2 = self.fresh_shop(db=shop.db)
        self.assertEqual(shop2.panel_row(1)["active"], 1)
        self.assertTrue(shop2.panel_is_configured(shop2.panel_row(1)))
        text = self.dashboard_text(shop2, tg2)
        self.assertIn("خراب", text)
        self.assertIn("پاسخ نمی‌دهد", text)
        self.assertEqual(shop2.dashboard_stats()["panels_down"], 1)


class Recorder:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body, form_body))
        for (m, suffix), resp in self.routes.items():
            if m == method and url.endswith(suffix):
                return resp
        return 404, {"detail": "Not Found"}, {}


def cfg(base_url, credentials=None):
    return PanelConfig(
        type="pasarguard", name="t", base_url=base_url,
        cred_ref="TEST361", allow_lan=True, options={"group_ids": [1]},
        credentials=credentials if credentials is not None else
        {"USERNAME": "admin", "PASSWORD": "x"})


class TestPasarGuard405(unittest.TestCase):
    def setUp(self):
        self._saved_group_env = os.environ.pop("PASARGUARD_GROUP_IDS", None)
        os.environ.pop("PASARGUARD_GROUP_NAME", None)

    def tearDown(self):
        if self._saved_group_env is not None:
            os.environ["PASARGUARD_GROUP_IDS"] = self._saved_group_env

    def test_dashboard_url_reduced_to_root(self):
        cases = {
            "https://panel.example.com:8000/dashboard/":
                "https://panel.example.com:8000",
            "https://panel.example.com:8000/dashboard/login":
                "https://panel.example.com:8000",
            "panel.example.com:8000/dashboard":
                "https://panel.example.com:8000",
            "https://panel.example.com/api/admin/token":
                "https://panel.example.com",
            "https://panel.example.com/sub/abc123":
                "https://panel.example.com",
            "https://panel.example.com/pg/dashboard":
                "https://panel.example.com/pg",
            "https://panel.example.com:8000":
                "https://panel.example.com:8000",
        }
        for raw, expected in cases.items():
            self.assertEqual(
                panelmod.normalize_marzban_family_base_url(raw),
                expected, raw)

    def test_auth_posts_to_root_not_dashboard(self):
        rec = Recorder({
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/admin"): (200, {"username": "root"}, {}),
        })
        d = make_driver(cfg("https://panel.example.com:8000/dashboard/"), rec)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        self.assertEqual(rec.calls[0][1],
                         "https://panel.example.com:8000/api/admin/token")

    def test_http_405_retried_over_https(self):
        def transport(method, url, headers=None, json_body=None,
                      form_body=None, timeout=30, ssl_context=None):
            if url.startswith("http://"):
                return 405, {"detail": "Method Not Allowed"}, {}
            if url.endswith("/api/admin/token"):
                return 200, {"access_token": "jwt"}, {}
            return 200, {"username": "root"}, {}

        d = make_driver(cfg("http://panel.example.com:8000"), transport)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        self.assertEqual(d.base, "https://panel.example.com:8000")

    def test_405_error_explains_in_persian(self):
        rec = Recorder({
            ("POST", "/api/admin/token"): (405, {"detail": "no"}, {})})
        d = make_driver(cfg("https://panel.example.com:8000"), rec)
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("405", msg)
        self.assertIn("/dashboard", msg)

    def test_group_ids_auto_discovered_all_groups(self):
        # Hero vpn live failure: group not named "Default" -> every
        # order died with «group_ids unknown» after a clean connect.
        rec = Recorder({
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/groups"): (200, {"groups": [
                {"id": 3, "name": "Hero"}, {"id": 5, "name": "VIP"}]}, {}),
            ("POST", "/api/user"): (201, {
                "username": "u1", "subscription_url": "/sub/u1",
                "used_traffic": 0, "data_limit": 10 * 1024 ** 3,
                "expire": 1893456000, "status": "active"}, {}),
        })
        d = make_driver(cfg("https://panel.example.com:8000"), rec)
        d.cfg.options = {}
        info = d.create_service("u1", 10, 30)
        self.assertIn("/sub/u1", info.sub_url)
        create = [c for c in rec.calls if c[1].endswith("/api/user")][0]
        self.assertEqual(create[3]["group_ids"], [3, 5])

    def test_group_ids_named_group_preferred_and_shapes(self):
        rec = Recorder({
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/groups"): (200, {"data": [
                {"id": 3, "name": "Hero"}, {"id": 7, "name": "Default"}]},
                {}),
        })
        d = make_driver(cfg("https://panel.example.com:8000"), rec)
        d.cfg.options = {}
        self.assertEqual(d.group_ids(), [7])

    def test_no_groups_persian_actionable_error(self):
        rec = Recorder({
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/groups"): (200, {"groups": []}, {}),
            ("GET", "/api/group"): (404, {"detail": "no"}, {}),
        })
        d = make_driver(cfg("https://panel.example.com:8000"), rec)
        d.cfg.options = {}
        with self.assertRaises(panelmod.PanelError) as cm:
            d.group_ids()
        self.assertIn("گروهی در پنل پاسارگارد پیدا نشد", str(cm.exception))
        self.assertIn("شناسه گروه‌ها", str(cm.exception))

    def test_pg_api_key_uses_x_api_key(self):
        rec = Recorder({
            ("GET", "/api/admin"): (200, {"username": "root"}, {})})
        d = make_driver(
            cfg("https://panel.example.com:8000/dashboard",
                credentials={"API_KEY": "pg_key_abc-123"}), rec)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        self.assertEqual(rec.calls[0][2].get("X-Api-Key"), "pg_key_abc-123")
        self.assertNotIn("Authorization", rec.calls[0][2])


class TestBackupSnapshotPython310(FreshBotCase):
    def test_snapshot_bytes_without_serialize(self):
        # CI python 3.10: serialize() does not exist and the old
        # fallback read Path(':memory:') -> FileNotFoundError in
        # send_backup. Force the temp-file path on any version.
        shop, tg = self.fresh_shop()
        data = shop._db_snapshot_bytes(shop.db.conn, _force_file=True)
        self.assertTrue(data.startswith(b"SQLite format 3"))
        result = shop.send_backup(destination="dm")
        self.assertIn("dm", result)


class TestPlanUnits(FreshBotCase):
    def test_parse_amount_units(self):
        self.assertEqual(botmod.parse_amount("10 گیگ", "gb"), 10)
        self.assertEqual(botmod.parse_amount("۱۰ گیگابایت", "gb"), 10)
        self.assertAlmostEqual(botmod.parse_amount("512 مگ", "gb"), 0.5)
        self.assertEqual(botmod.parse_amount("30 روز", "days"), 30)
        self.assertEqual(botmod.parse_amount("1 ماه", "days"), 30)
        self.assertEqual(botmod.parse_amount("50000 تومان", "price"),
                         50000)
        self.assertEqual(botmod.parse_amount("50 هزار تومان", "price"),
                         50000)
        with self.assertRaises(ValueError):
            botmod.parse_amount("گیگ", "gb")

    def test_plan_add_with_units(self):
        # Hero vpn live: admin typed «10 گیگ» as the gb field and got
        # raw "could not convert string to float" back.
        shop, tg = self.fresh_shop()
        admin = shop.db.ensure_user(ADMIN)
        shop.handle_admin_state(
            ADMIN, admin,
            "پلن ده گیگ | 10 گیگ | 30 روز | 50 هزار تومان | عمومی | 1",
            "adm_plan_add", {})
        plan = shop.db.one(
            "SELECT * FROM plans WHERE name='پلن ده گیگ'")
        self.assertIsNotNone(plan, [t for _, t, _ in tg.messages])
        self.assertEqual(plan["gb"], 10)
        self.assertEqual(plan["days"], 30)
        self.assertEqual(plan["price"], 50000)

    def test_plan_add_kind_after_name_volume(self):
        # Hero vpn live 2026-12-17, exact screenshot input: name
        # with volume, then «حجمی», then volume/days/price again.
        # The positional parser read «حجمی» as days and rejected it.
        shop, tg = self.fresh_shop()
        admin = shop.db.ensure_user(ADMIN)
        shop.handle_admin_state(
            ADMIN, admin,
            "تانل | ۱۰ گیگ | حجمی | ۱۰ گیگ | ۳۰ روز | ۶۰۰۰۰ تومان",
            "adm_plan_add", {})
        plan = shop.db.one(
            "SELECT * FROM plans WHERE name='تانل 10 گیگ'")
        self.assertIsNotNone(plan, [t for _, t, _ in tg.messages])
        self.assertEqual(plan["kind"], "metered")
        self.assertEqual(plan["gb"], 10)
        self.assertEqual(plan["days"], 30)
        self.assertEqual(plan["price"], 60000)

    def test_plan_add_amount_before_kind_without_duplicate(self):
        shop, tg = self.fresh_shop()
        admin = shop.db.ensure_user(ADMIN)
        shop.handle_admin_state(
            ADMIN, admin,
            "تانل | 10 گیگ | حجمی | 30 روز | 60000 تومان",
            "adm_plan_add", {})
        plan = shop.db.one("SELECT * FROM plans WHERE name='تانل'")
        self.assertIsNotNone(plan, [t for _, t, _ in tg.messages])
        self.assertEqual(plan["gb"], 10)
        self.assertEqual(plan["days"], 30)
        self.assertEqual(plan["price"], 60000)

    def test_normalize_plan_add_parts_variants(self):
        n = botmod.normalize_plan_add_parts
        self.assertEqual(
            n(["تانل", "پلن حجمی", "10 گیگ", "30 روز"]),
            ["تانل", "metered", "10 گیگ", "30 روز"])
        self.assertEqual(
            n(["تانل", "نوع: حجمی", "10 گیگ", "30 روز"]),
            ["تانل", "metered", "10 گیگ", "30 روز"])
        # Legacy positional form is untouched.
        self.assertEqual(
            n(["پلن", "10", "30", "50000", "عمومی", "1"]),
            ["پلن", "10", "30", "50000", "عمومی", "1"])
        # A category literally named «حجمی» late in the form is
        # not mistaken for the kind field.
        self.assertEqual(
            n(["پلن", "10", "30", "50000", "حجمی", "1"]),
            ["پلن", "10", "30", "50000", "حجمی", "1"])


class TestPlanWizard(FreshBotCase):
    """«نه ببین بپرسه، چن گیگ، چند روزه، اینارو سوال کنه»
    (2026-12-17): ➕ پلن جدید asks one question at a time."""

    def wiz_cb(self, shop, data):
        shop.handle_callback({
            "id": "1", "from": {"id": ADMIN, "username": "u",
                                "first_name": "ادمین"},
            "message": {"message_id": 5, "chat": {"id": ADMIN}},
            "data": data})

    def wiz_text(self, shop, text):
        user = shop.db.ensure_user(ADMIN)
        shop.handle_admin_state(ADMIN, user, text, user["state"],
                               shop.db.state_data(user))

    def last(self, tg):
        return tg.messages[-1][1]

    def test_wizard_asks_each_question_and_creates_plan(self):
        shop, tg = self.fresh_shop()
        shop.db.ensure_user(ADMIN)
        self.wiz_cb(shop, "adm_plan_add")
        self.assertIn("اسم پلن چیه؟", self.last(tg))
        self.wiz_text(shop, "تانل")
        self.assertIn("چه نوعیه؟", self.last(tg))
        self.wiz_cb(shop, "adm_plan_wiz_kind:metered")
        self.assertIn("چند گیگ؟", self.last(tg))
        self.wiz_text(shop, "۱۰ گیگ")
        self.assertIn("چند روزه؟", self.last(tg))
        self.wiz_text(shop, "۳۰ روز")
        self.assertIn("قیمتش چند تومان؟", self.last(tg))
        self.wiz_text(shop, "۶۰ هزار تومان")
        self.assertIn("روی کدوم پنل", self.last(tg))
        self.wiz_cb(shop, "adm_plan_wiz_panel:1")
        self.assertIn("دسته‌بندیش چیه؟", self.last(tg))
        self.wiz_cb(shop, "adm_plan_wiz_cat_default")
        self.assertIn("بسازم؟", self.last(tg))
        self.assertIn("تانل", self.last(tg))
        self.wiz_cb(shop, "adm_plan_wiz_confirm")
        plan = shop.db.one("SELECT * FROM plans WHERE name='تانل'")
        self.assertIsNotNone(plan, [t for _, t, _ in tg.messages])
        self.assertEqual(plan["kind"], "metered")
        self.assertEqual(plan["gb"], 10)
        self.assertEqual(plan["days"], 30)
        self.assertEqual(plan["price"], 60000)
        self.assertEqual(plan["category"], "عمومی")
        self.assertEqual(plan["panel_id"], 1)
        self.assertTrue(any("ساخته شد" in t for _, t, _ in tg.messages))

    def test_wizard_bad_answer_reasks_same_question(self):
        shop, tg = self.fresh_shop()
        shop.db.ensure_user(ADMIN)
        self.wiz_cb(shop, "adm_plan_add")
        self.wiz_text(shop, "تانل")
        self.wiz_cb(shop, "adm_plan_wiz_kind:metered")
        self.wiz_text(shop, "حجمی")
        self.assertIn("چند گیگ؟", self.last(tg))
        self.wiz_text(shop, "لغو")
        self.assertIsNone(shop.db.one(
            "SELECT * FROM plans WHERE name='تانل'"))
        user = shop.db.ensure_user(ADMIN)
        self.assertEqual(user["state"], "")

    def test_wizard_unlimited_needs_redox_panel(self):
        shop, tg = self.fresh_shop()
        shop.db.ensure_user(ADMIN)
        self.wiz_cb(shop, "adm_plan_add")
        self.wiz_text(shop, "نامحدود من")
        self.wiz_cb(shop, "adm_plan_wiz_kind:unlimited")
        self.assertIn("چند دستگاه؟", self.last(tg))
        self.wiz_text(shop, "2")
        self.wiz_text(shop, "30")
        self.wiz_text(shop, "100000")
        self.wiz_cb(shop, "adm_plan_wiz_panel:1")
        self.assertIn("فقط روی پنل ردوکس", self.last(tg))
        self.assertIn("روی کدوم پنل", self.last(tg))
        self.wiz_cb(shop, "adm_plan_wiz_cancel")
        self.assertIsNone(shop.db.one(
            "SELECT * FROM plans WHERE name='نامحدود من'"))

    def test_wizard_name_step_accepts_pasted_one_line(self):
        shop, tg = self.fresh_shop()
        shop.db.ensure_user(ADMIN)
        self.wiz_cb(shop, "adm_plan_add")
        self.wiz_text(
            shop, "تانل | ۱۰ گیگ | حجمی | ۱۰ گیگ | ۳۰ روز | ۶۰۰۰۰ تومان")
        plan = shop.db.one(
            "SELECT * FROM plans WHERE name='تانل 10 گیگ'")
        self.assertIsNotNone(plan, [t for _, t, _ in tg.messages])
        self.assertEqual(plan["price"], 60000)


if __name__ == "__main__":
    unittest.main()
