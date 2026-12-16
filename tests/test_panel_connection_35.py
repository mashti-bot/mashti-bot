"""v3.5.0 phase 1 regression tests: panel connection debugging +
complete Redox services. Mocked transports only — no live calls,
fake keys only.

Bugs pinned here (all reproduced against v3.4.3 behaviour):
dirty key pastes sent verbatim (401), scheme-less / shop-domain base
URLs never connecting, English-only errors, health checks that
reported "ok" on a generic 404 (wrong base_url), known-broken panels
re-opening for sale after the 5-minute health cache, wizard success
detail discarded, failed panels left active/sellable, no plan-level
Redox protocol, no metered credit guard, no admin wallet view, no
customer reset/pause/resume.
"""
import json
import os
import socket
import ssl
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
import panels as panelmod
from panels import PanelConfig, PanelError, make_driver
from test_bot import make_bot, ADMIN, USER
from test_redox_admin import RedoxTransport, FAKE_KEY, cb

GB = 1024 ** 3
BASE = "https://su.randomatic.ir/api/v1"


class Recorder:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body))
        for (m, suffix), resp in self.routes.items():
            if m == method and url.endswith(suffix):
                return resp
        return 404, {"detail": "Not Found"}, {}


def cfg(ptype="redox", **kw):
    kw.setdefault("base_url", "https://panel.example.com")
    kw.setdefault("cred_ref", "TEST")
    kw.setdefault("credentials", {"TOKEN": FAKE_KEY,
                                  "API_KEY": FAKE_KEY,
                                  "USERNAME": "admin",
                                  "PASSWORD": "x"})
    kw.setdefault("allow_lan", True)
    return PanelConfig(type=ptype, **kw)


class TestInputCleaning(unittest.TestCase):
    def test_redox_key_paste_variants(self):
        cases = [
            "sk_live_abc12345",
            "  sk_live_abc12345\n",
            "Bearer sk_live_abc12345",
            "API Key: sk_live_abc12345",
            "`sk_live_abc12345`",
            "sk_live_abc1\n2345",
            "​sk_live_abc12345‌",
            "sk_live_۱۲۳۴۵۶۷۸",          # Persian digits
            "sk_live_١٢٣٤٥٦٧٨",          # Arabic digits
        ]
        for raw in cases:
            key, err = panelmod.clean_redox_api_key(raw)
            self.assertIsNone(err, raw)
            self.assertTrue(key.startswith("sk_live_"), raw)
            self.assertNotIn(" ", key)
            self.assertNotIn("\n", key)

    def test_redox_key_rejected_with_persian_error(self):
        for raw in ("", "hello", "sk_test_abc12345",
                    "https://su.randomatic.ir/api/sub/xyz", "sk_live_ab"):
            key, err = panelmod.clean_redox_api_key(raw)
            self.assertEqual(key, "")
            self.assertIn("sk_live_", err)

    def test_generic_base_url_normalization(self):
        self.assertEqual(
            panelmod.normalize_panel_base_url("panel.example.com:8000/"),
            "https://panel.example.com:8000")
        self.assertEqual(
            panelmod.normalize_panel_base_url(" `https://x.example.com/` "),
            "https://x.example.com")
        self.assertEqual(panelmod.normalize_panel_base_url("-"), "")
        self.assertEqual(panelmod.normalize_panel_base_url(""), "")

    def test_redox_base_normalization_variants(self):
        for raw in ("", "-", "redox.covsl.shop",
                    "https://redox.covsl.shop",
                    "https://www.redox.covsl.shop/login",
                    "su.randomatic.ir", "https://su.randomatic.ir",
                    "https://su.randomatic.ir/api",
                    "https://su.randomatic.ir/v1",
                    "https://su.randomatic.ir/api/v1/",
                    "https://su.randomatic.ir/api/v1/me",
                    "https://su.randomatic.ir/api/sub/cfg1"):
            self.assertEqual(
                panelmod.RedoxDriver._normalize_base(raw), BASE, raw)
        self.assertEqual(
            panelmod.RedoxDriver._normalize_base("example.com/api"),
            "https://example.com/api/v1")

    def test_dirty_stored_key_cleaned_before_send(self):
        rec = Recorder({("GET", "/me"): (200, {"shopName": "x",
                                               "isSeller": True}, {})})
        d = make_driver(cfg(credentials={
            "TOKEN": "Bearer sk_live_dirty_key\n"}), rec)
        ok, _ = d.test_connection()
        self.assertTrue(ok)
        self.assertEqual(rec.calls[0][2]["Authorization"],
                         "Bearer sk_live_dirty_key")

    def test_missing_key_persian_with_env_hint(self):
        for key in ("PANEL_REDOX_TOKEN", "PANEL_REDOX_API_KEY"):
            os.environ.pop(key, None)
        d = make_driver(cfg(cred_ref="MAIN", credentials={}),
                        Recorder({}))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("کلید API ردوکس", msg)
        self.assertIn("PANEL_REDOX_TOKEN", msg)


class TestRedoxErrorsFa(unittest.TestCase):
    def driver(self, routes):
        return make_driver(cfg(), Recorder(routes))

    def test_bad_key_and_not_seller(self):
        ok, msg = self.driver({("GET", "/me"): (
            401, {"error": "invalid_key", "message": "bad"}, {})}
        ).test_connection()
        self.assertFalse(ok)
        self.assertIn("invalid_key", msg)
        self.assertIn("کلید API ردوکس اشتباه", msg)
        ok, msg = self.driver({("GET", "/me"): (
            403, {"error": "not_a_seller", "message": "no"}, {})}
        ).test_connection()
        self.assertFalse(ok)
        self.assertIn("فروشنده نیست", msg)
        # /me 200 but isSeller=false must not report healthy.
        ok, msg = self.driver({("GET", "/me"): (
            200, {"shopName": "x", "isSeller": False}, {})}
        ).test_connection()
        self.assertFalse(ok)
        self.assertIn("not_a_seller", msg)

    def test_rate_limit_non_json_and_wrong_service(self):
        ok, msg = self.driver({("GET", "/me"): (
            429, {"error": "rate_limited", "message": "slow"}, {})}
        ).test_connection()
        self.assertFalse(ok)
        self.assertIn("429", msg)
        self.assertIn("یک دقیقه", msg)
        ok, msg = self.driver({("GET", "/me"): (
            502, "<html>bad gateway</html>", {})}).test_connection()
        self.assertFalse(ok)
        self.assertIn("JSON نبود", msg)
        ok, msg = self.driver({("GET", "/me"): (
            200, {"hello": "world"}, {})}).test_connection()
        self.assertFalse(ok)
        self.assertIn("su.randomatic.ir/api/v1", msg)

    def test_detail_shop_credit_billing_price(self):
        d = self.driver({
            ("GET", "/me"): (200, {"shopName": "GOLDEN NET",
                                   "isSeller": True, "creditGb": 221.5,
                                   "activeConfigs": 3}, {}),
            ("GET", "/wallet"): (200, {
                "creditGb": 221.5, "tomanPerGb": 3500,
                "billing": {"mode": "live"}}, {}),
        })
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        for needle in ("GOLDEN NET", "221.5", "به‌ازای مصرف", "3500"):
            self.assertIn(needle, msg)

    def test_transport_error_classes(self):
        cases = [
            (TimeoutError("timed out"), "timeout"),
            (socket.gaierror("nope"), "DNS"),
            (ssl.SSLError("bad cert"), "SSL"),
            (ConnectionRefusedError("refused"), "connection refused"),
        ]
        for exc, needle in cases:
            def boom(*a, _exc=exc, **k):
                raise _exc
            ok, msg = make_driver(cfg(), boom).test_connection()
            self.assertFalse(ok)
            self.assertIn("unreachable", msg)
            self.assertIn(needle, msg)

    def test_type_error_not_retried(self):
        calls = []

        def boom(method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
            calls.append(url)
            raise TypeError("internal bug")

        with self.assertRaises(PanelError):
            make_driver(cfg(), boom).get_service("u", "cfg1")
        self.assertEqual(len(calls), 1)  # no double-send


class TestOtherDriversHealth(unittest.TestCase):
    def test_marzban_admin_endpoint_and_false_404(self):
        d = make_driver(cfg("marzban"), Recorder({
            ("GET", "/api/admin"): (200, {"username": "root"}, {})}))
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("root", msg)
        # Generic 404 everywhere (wrong base_url) is NOT healthy.
        d = make_driver(cfg("marzban"), Recorder({}))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("404", msg)
        # User-not-found 404 proves auth + API path.
        d = make_driver(cfg("marzban"), Recorder({
            ("GET", "/api/user/__healthcheck_nonexistent__"): (
                404, {"detail": "User not found"}, {})}))
        self.assertTrue(d.test_connection()[0])
        d = make_driver(cfg("marzban"), Recorder({
            ("GET", "/api/admin"): (401, {"detail": "no"}, {})}))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("احراز هویت", msg)

    def test_marzban_429_persian(self):
        d = make_driver(cfg("marzban"), Recorder({
            ("GET", "/api/admin"): (429, {"detail": "slow"}, {})}))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("محدود", msg)

    def test_marzneshin_and_remnawave(self):
        d = make_driver(cfg("marzneshin"), Recorder({
            ("GET", "/api/admins/me"): (200, {"username": "a"}, {})}))
        self.assertTrue(d.test_connection()[0])
        d = make_driver(cfg("marzneshin"), Recorder({}))
        self.assertFalse(d.test_connection()[0])
        d = make_driver(cfg("remnawave"), Recorder({
            ("GET", "/api/internal-squads"): (200, {"response": []}, {})}))
        self.assertTrue(d.test_connection()[0])
        d = make_driver(cfg("remnawave"), Recorder({}))
        self.assertFalse(d.test_connection()[0])

    def test_xui_hiddify_custom_manual(self):
        d = make_driver(cfg("3x-ui"), Recorder({
            ("GET", "/panel/api/inbounds/list"): (
                200, {"success": True, "obj": [{}, {}]}, {})}))
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("2", msg)
        d = make_driver(cfg("3x-ui"), Recorder({}))
        self.assertFalse(d.test_connection()[0])

        d = make_driver(cfg("hiddify"), Recorder({
            ("GET", "/api/v2/panel/info/"): (401, {"detail": "no"}, {})}))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("احراز هویت", msg)
        d = make_driver(cfg("hiddify"), Recorder({
            ("GET", "/api/v2/panel/info/"): (200, "<html>login</html>", {})}))
        self.assertFalse(d.test_connection()[0])

        recipe = {
            "base_url": "panel.example.com",
            "auth": {"type": "bearer", "secret_ref": "TOKEN"},
            "endpoints": {
                "create": {"method": "POST", "path": "/api/users"},
                "get": {"method": "GET", "path": "/api/users/{username}"},
                "test": {"method": "GET", "path": "/api/health"}},
            "response": {}}
        d = make_driver(cfg("custom", recipe=recipe), Recorder({
            ("GET", "/api/health"): (200, "<html>login</html>", {})}))
        self.assertFalse(d.test_connection()[0])
        d = make_driver(cfg("custom", recipe=recipe), Recorder({
            ("GET", "/api/health"): (200, {"ok": True}, {})}))
        self.assertTrue(d.test_connection()[0])
        self.assertEqual(d.base, "https://panel.example.com")

        d = make_driver(cfg("manual", base_url=""), Recorder({}))
        self.assertTrue(d.test_connection()[0])


class TestRedoxServicesComplete(unittest.TestCase):
    def driver(self, routes, **kw):
        rec = Recorder(routes)
        return make_driver(cfg(**kw), rec), rec

    def test_proto_override_and_dns_errors(self):
        body = {"id": "c1", "label": "mb_1", "status": "active",
                "limitGb": 10, "usedGb": 0,
                "subUrl": "https://su.randomatic.ir/api/sub/c1"}
        for proto in ("both", "xray", "wireguard", "openvpn", "dns"):
            d, rec = self.driver({("POST", "/configs"): (201, body, {})})
            d.create_service("mb_1", 10, 30, proto=proto)
            self.assertEqual(rec.calls[0][3]["proto"], proto)
        d, rec = self.driver({("POST", "/configs"): (201, body, {})})
        d.create_service("mb_1", 10, 30, proto="both",
                         channels=["xray", "dns"])
        self.assertEqual(rec.calls[0][3]["channels"], ["xray", "dns"])
        for code in ("dns_unavailable", "dns_off_for_seller",
                     "proto_unavailable", "no_channels"):
            d, _ = self.driver({("POST", "/configs"): (
                400, {"error": code, "message": "m"}, {})})
            with self.assertRaises(PanelError) as cm:
                d.create_service("mb_1", 10, 30, proto="dns")
            self.assertIn(code, str(cm.exception))
            # Persian explanation present
            self.assertTrue(any("\u0600" <= ch <= "\u06ff"
                                for ch in str(cm.exception)))

    def test_servers_wrappers_and_account_summary(self):
        for payload in ([{"name": "DE"}], {"servers": [{"name": "DE"}]},
                        {"data": [{"name": "DE"}]},
                        {"items": [{"name": "DE"}]}):
            d, _ = self.driver({("GET", "/servers"): (200, payload, {})})
            self.assertEqual(d.servers()[0]["name"], "DE")
        d, _ = self.driver({
            ("GET", "/me"): (200, {"shopName": "GOLDEN NET",
                                   "isSeller": True, "creditGb": 100,
                                   "activeConfigs": 2}, {}),
            ("GET", "/wallet"): (200, {"creditGb": 100,
                                       "tomanPerGb": 3500,
                                       "billing": {"mode": "prepaid"}}, {}),
            ("GET", "/servers"): (200, {"servers": [
                {"name": "Germany", "country": "DE"}]}, {}),
        })
        summary = d.account_summary()
        self.assertEqual(summary["credit_gb"], 100)
        self.assertEqual(summary["billing_mode"], "prepaid")
        self.assertEqual(summary["toman_per_gb"], 3500)
        self.assertEqual(summary["servers"][0]["name"], "Germany")

    def test_pause_resume_driver(self):
        cfg_body = {"id": "c1", "label": "mb_1", "status": "paused",
                    "limitGb": 10, "usedGb": 1,
                    "subUrl": "https://su.randomatic.ir/api/sub/c1"}
        d, rec = self.driver({
            ("GET", "/configs/c1"): (200, cfg_body, {}),
            ("POST", "/configs/c1/pause"): (200, {"ok": True}, {}),
            ("POST", "/configs/c1/resume"): (200, {"ok": True}, {}),
        })
        d.pause_service("mb_1", "c1")
        d.resume_service("mb_1", "c1")
        paths = [c[1] for c in rec.calls]
        self.assertTrue(any(p.endswith("/pause") for p in paths))
        self.assertTrue(any(p.endswith("/resume") for p in paths))


class BotCase(unittest.TestCase):
    def setUp(self):
        for key in ("PANEL_REDOX_TOKEN", "PANEL_REDOX_API_KEY"):
            os.environ.pop(key, None)
        self.shop, self.tg, _ = make_bot()
        self.shop.cfg.admin_ids_ordered = [ADMIN]
        self.transport = RedoxTransport()
        self.shop.transport = self.transport
        self.shop._drivers.clear()
        self.deleted = []
        self.tg.delete_message = lambda c, m: self.deleted.append((c, m))
        self.admin_user = self.shop.db.ensure_user(ADMIN)

    def wizard(self, values):
        data = {"step": "name", "fields": {}}
        for i, value in enumerate(values):
            self.shop.handle_admin_state(
                ADMIN, self.admin_user, value, "adm_panel_add_step", data,
                msg={"message_id": 100 + i, "chat": {"id": ADMIN}})
            row = self.shop.db.one(
                "SELECT * FROM users WHERE tg_id=?", (ADMIN,))
            data = json.loads(row["state_data"] or "{}")
        return data

    def add_redox(self, key=FAKE_KEY):
        self.wizard(["ردوکس من", "redox", key])
        return self.shop.db.one("SELECT * FROM panels WHERE type='redox'")

    def shown(self):
        return "\n".join(t for _, t, _ in self.tg.messages)


class TestWizardConnection(BotCase):
    def test_persian_type_and_dirty_key(self):
        panel = None
        self.wizard(["ردوکس من", "ردوکس", f"Bearer {FAKE_KEY}\n"])
        panel = self.shop.db.one("SELECT * FROM panels WHERE type='redox'")
        self.assertIsNotNone(panel)
        self.assertEqual(panel["token"], FAKE_KEY)      # cleaned
        self.assertEqual(panel["active"], 1)
        self.assertEqual(panel["last_health_ok"], 1)
        shown = self.shown()
        self.assertIn("GOLDEN NET", shown)              # test detail
        self.assertIn("260", shown)                     # credit shown
        self.assertNotIn(FAKE_KEY, shown)
        self.assertTrue(self.deleted)                   # key msg deleted

    def test_invalid_key_format_reasks_no_panel(self):
        self.wizard(["ردوکس من", "redox", "not-a-key"])
        self.assertIsNone(self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'"))
        self.assertIn("sk_live_", self.shown())

    def test_bad_key_panel_inactive_then_field_fix_reactivates(self):
        self.transport.valid_key = "sk_live_the_real_one"
        panel = self.add_redox("sk_live_wrong_key")
        self.assertEqual(panel["active"], 0)            # cannot sell
        self.assertEqual(panel["last_health_ok"], 0)
        self.assertIn("غیرفعال", self.shown())
        self.assertIn("کلید API ردوکس اشتباه", self.shown())
        # Fixing the key re-tests and reactivates automatically.
        ok, msg = self.shop.update_panel_field(
            ADMIN, panel["id"], "token", "sk_live_the_real_one")
        self.assertTrue(ok)
        self.assertIn("✅", msg)
        panel = self.shop.panel_row(panel["id"])
        self.assertEqual(panel["active"], 1)
        self.assertEqual(panel["last_health_ok"], 1)

    def test_update_field_rejects_bad_redox_key_keeps_old(self):
        panel = self.add_redox()
        ok, msg = self.shop.update_panel_field(
            ADMIN, panel["id"], "token", "garbage")
        self.assertFalse(ok)
        self.assertIn("sk_live_", msg)
        self.assertEqual(self.shop.panel_row(panel["id"])["token"],
                         FAKE_KEY)

    def test_update_base_url_normalization(self):
        panel = self.add_redox()
        ok, _ = self.shop.update_panel_field(
            ADMIN, panel["id"], "base_url", "redox.covsl.shop")
        self.assertTrue(ok)
        self.assertEqual(self.shop.panel_row(panel["id"])["base_url"],
                         BASE)
        ok, _ = self.shop.update_panel_field(
            ADMIN, 1, "base_url", "panel.example.com:8000")
        self.assertTrue(ok)
        self.assertEqual(self.shop.panel_row(1)["base_url"],
                         "https://panel.example.com:8000")

    def test_reconnect_callback(self):
        self.transport.valid_key = "sk_live_the_real_one"
        panel = self.add_redox("sk_live_wrong_key")
        self.shop.db.run("UPDATE panels SET token=? WHERE id=?",
                         ("sk_live_the_real_one", panel["id"]))
        self.shop.handle_callback(cb(ADMIN, f"adm_panel_reconnect:{panel['id']}"))
        self.assertEqual(self.shop.panel_row(panel["id"])["active"], 1)
        self.assertIn("فعال شد", self.shown())


class TestBrokenPanelShop(BotCase):
    def _plan_on_redox(self):
        panel = self.add_redox()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run(
            "UPDATE plans SET active=1, panel_id=?, category='عمومی' "
            "WHERE id=?", (panel["id"], plan["id"]))
        return panel, self.shop.db.one(
            "SELECT * FROM plans WHERE id=?", (plan["id"],))

    def test_broken_panel_stays_blocked_and_hidden(self):
        panel, plan = self._plan_on_redox()
        # Known-broken, health check long ago: still blocked.
        self.shop.db.run(
            "UPDATE panels SET last_health=?, last_health_ok=0 WHERE id=?",
            (botmod.now_ts() - 86400, panel["id"]))
        self.assertFalse(self.shop.panel_healthy(panel["id"]))
        user = self.shop.db.ensure_user(USER, "ali", "علی")
        self.tg.messages.clear()
        self.shop.show_plans(USER, user, "عمومی")
        self.assertIn("در دسترس نیستند", self.shown())
        # Wallet checkout: no charge.
        self.shop.wallet_change(USER, 500_000, "seed")
        self.shop.db.set_state(USER, "checkout", {"nonce": "n1"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        ok = self.shop.checkout_wallet(USER, user, plan["id"], "n1")
        self.assertFalse(ok)
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"],
            500_000)
        # Card checkout: no order created.
        self.shop.db.set_state(USER, "checkout", {"nonce": "n2"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        orders_before = self.shop.db.one(
            "SELECT COUNT(*) c FROM orders")["c"]
        self.shop.checkout_card(USER, user, plan["id"], "n2")
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM orders")["c"], orders_before)

    def test_disabled_panel_plan_hidden(self):
        panel, plan = self._plan_on_redox()
        self.shop.db.run("UPDATE panels SET active=0 WHERE id=?",
                         (panel["id"],))
        self.assertFalse(self.shop.panel_healthy(panel["id"]))


class TestPlanProtoAndCredit(BotCase):
    def test_plan_proto_add_edit_and_provision(self):
        panel = self.add_redox()
        self.shop.handle_admin_state(
            ADMIN, self.admin_user,
            f"وایرگارد ۱۰ | 10 | 30 | 99000 | عمومی | {panel['id']} | | | wireguard",
            "adm_plan_add", {})
        plan = self.shop.db.one(
            "SELECT * FROM plans WHERE name LIKE 'وایرگارد%'")
        self.assertIsNotNone(plan, self.shown())
        self.assertEqual(plan["proto"], "wireguard")
        self.assertIn("وایرگارد", botmod.plan_spec_fa(plan))
        # Provisioning sends the plan protocol.
        self.shop.db.ensure_user(USER, "ali", "علی")
        order = self.shop.create_order(
            USER, "buy", plan["price"], plan=plan, paid_via="wallet",
            panel_id=panel["id"])
        ok, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok, self.shown())
        creates = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/configs")]
        self.assertEqual(creates[-1][3]["proto"], "wireguard")
        # Edit proto via admin plan edit state.
        self.shop.handle_admin_state(
            ADMIN, self.admin_user, "openvpn", "adm_plan_edit",
            {"plan_id": plan["id"], "field": "proto"})
        self.assertEqual(self.shop.db.one(
            "SELECT proto FROM plans WHERE id=?", (plan["id"],))["proto"],
            "openvpn")

    def test_proto_rejected_on_non_redox_panel(self):
        error = self.shop.validate_plan_values(
            "metered", 10, 30, 1000, 1, 1, proto="xray")
        self.assertIn("ردوکس", error)
        error = self.shop.validate_plan_values(
            "metered", 10, 30, 1000, 1, 1, proto="dns")
        self.assertIsNotNone(error)

    def test_metered_credit_guard_refunds(self):
        panel = self.add_redox()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run(
            "UPDATE plans SET active=1, gb=10, days=30, panel_id=? "
            "WHERE id=?", (panel["id"], plan["id"]))
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (plan["id"],))
        # Wallet credit 5GB < plan 10GB (prepaid): guard blocks.
        orig = self.transport.__call__

        def low_credit(method, url, **kw):
            if url.endswith("/wallet"):
                return 200, {"creditGb": 5.0, "tomanPerGb": 3500,
                             "billing": {"mode": "prepaid"}}, {}
            return orig(method, url, **kw)

        self.shop.transport = low_credit
        self.shop._drivers.clear()
        self.shop.db.ensure_user(USER, "ali", "علی")
        self.shop.wallet_change(USER, 500_000, "seed")
        self.shop.db.set_state(USER, "checkout", {"nonce": "c1"})
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        ok = self.shop.checkout_wallet(USER, user, plan["id"], "c1")
        self.assertFalse(ok)
        self.assertEqual(self.shop.db.one(
            "SELECT wallet FROM users WHERE tg_id=?", (USER,))["wallet"],
            500_000)                                    # full refund
        self.assertEqual(self.shop.db.one(
            "SELECT COUNT(*) c FROM services WHERE tg_id=?",
            (USER,))["c"], 0)
        creates = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/configs")]
        self.assertEqual(creates, [])                   # never created


class TestAdminWalletAndCustomerActions(BotCase):
    def _buy_service(self):
        panel = self.add_redox()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run(
            "UPDATE plans SET active=1, gb=10, days=30, panel_id=? "
            "WHERE id=?", (panel["id"], plan["id"]))
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (plan["id"],))
        self.shop.db.ensure_user(USER, "ali", "علی")
        order = self.shop.create_order(
            USER, "buy", plan["price"], plan=plan, paid_via="wallet",
            panel_id=panel["id"])
        ok, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        service = self.shop.db.one(
            "SELECT * FROM services WHERE order_id=?", (order["id"],))
        return panel, service

    def test_admin_redox_wallet_view(self):
        panel = self.add_redox()
        orig = self.transport.__call__

        def with_servers(method, url, **kw):
            if url.endswith("/servers"):
                return 200, {"servers": [
                    {"name": "Germany", "country": "DE"},
                    {"name": "Finland", "country": "FI"}]}, {}
            return orig(method, url, **kw)

        self.shop.transport = with_servers
        self.shop._drivers.clear()
        self.tg.messages.clear()
        self.shop.handle_callback(cb(ADMIN, f"adm_panel_redox:{panel['id']}"))
        shown = self.shown()
        for needle in ("کیف پول ردوکس", "260", "پیش‌پرداخت",
                       "Germany", "Finland"):
            self.assertIn(needle, shown)

    def test_customer_reset_quote_pause_resume(self):
        panel, service = self._buy_service()
        self.transport.configs["cfg1"]["usedGb"] = 4.0
        allowed, quote = self.shop.customer_reset_quote(service)
        self.assertTrue(allowed)
        self.assertIn("4", quote)                       # cost shown
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "reset", owner_id=USER)
        self.assertTrue(ok)
        self.assertEqual(self.transport.configs["cfg1"]["usedGb"], 0.0)
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "pause", owner_id=USER)
        self.assertTrue(ok)
        self.assertEqual(self.transport.configs["cfg1"]["status"],
                         "paused")
        self.assertEqual(self.shop.db.one(
            "SELECT status FROM services WHERE id=?",
            (service["id"],))["status"], "disabled")
        ok, _ = self.shop.customer_service_action(
            USER, service["id"], "resume", owner_id=USER)
        self.assertTrue(ok)
        self.assertEqual(self.transport.configs["cfg1"]["status"],
                         "active")
        # Ownership: another user cannot act on this service.
        ok, _ = self.shop.customer_service_action(
            222, service["id"], "pause", owner_id=222)
        self.assertFalse(ok)

    def test_customer_buttons_and_callbacks(self):
        panel, service = self._buy_service()
        user = self.shop.db.one("SELECT * FROM users WHERE tg_id=?",
                                (USER,))
        self.tg.messages.clear()
        self.shop.show_service_more(USER, user, service["id"])
        buttons = json.dumps(self.tg.messages[-1][2], ensure_ascii=False)
        self.assertIn("svc_reset", buttons)
        self.assertIn("svc_pause", buttons)
        self.shop.handle_callback(cb(USER, f"svc_pause:{service['id']}"))
        self.assertIn("متوقف شود", self.shown())
        self.shop.handle_callback(
            cb(USER, f"svc_pause_confirm:{service['id']}"))
        self.assertEqual(self.transport.configs["cfg1"]["status"],
                         "paused")

    def test_health_recovery_alert(self):
        panel = self.add_redox()
        self.shop.db.run(
            "UPDATE panels SET last_health_ok=0 WHERE id=?", (panel["id"],))
        self.shop.db.meta_set("last_health_run", 0)
        self.tg.messages.clear()
        self.shop._health_checks()
        self.assertIn("دوباره وصل شد", self.shown())
        self.assertEqual(self.shop.panel_row(panel["id"])["last_health_ok"],
                         1)


if __name__ == "__main__":
    unittest.main()
