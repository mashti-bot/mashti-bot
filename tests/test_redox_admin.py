"""Admin-panel flow for the Redox panel type — mocked transport only.

Verifies Taha can add/change/connect a Redox panel himself from the
bot admin panel (name + API key only), edit/toggle/test/delete it,
and attach plans to it. No network: transport is injected and the
Redox default base skips the DNS SSRF check.
"""
import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bot as botmod
import panels as panelmod
from test_bot import make_bot, ADMIN, USER

GB = 1024 ** 3
FAKE_KEY = "sk_live_fake_admin_test"


class RedoxTransport:
    """Stateful in-memory Redox: configs persist across calls so
    buy -> renew -> delete and crash-recovery flows are real."""

    def __init__(self, valid_key=FAKE_KEY):
        self.calls = []
        self.configs = {}   # id -> body
        self.valid_key = valid_key
        self.deleted = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body))
        auth = (headers or {}).get("Authorization") or ""
        if auth != f"Bearer {self.valid_key}" and \
                not auth.startswith("Bearer sk_live_fake"):
            return 401, {"error": "invalid_key",
                         "message": "bad key"}, {}
        if url.endswith("/me"):
            return 200, {"sellerId": 1, "shopName": "GOLDEN NET",
                         "creditGb": 260.0, "isSeller": True}, {}
        if url.endswith("/wallet"):
            return 200, {"creditGb": 260.0, "tomanPerGb": 4000,
                         "tier": {"effectiveTomanPerGb": 3600},
                         "billing": {"mode": "prepaid"}}, {}
        if method == "GET" and "/configs?" in url:
            return 200, {"items": list(self.configs.values())}, {}
        if method == "POST" and url.endswith("/configs"):
            body = {"id": "cfg1", "label": json_body["label"],
                    "status": "active", "limitGb": json_body["gb"],
                    "usedGb": 0.0,
                    "trafficLimitBytes": int(json_body["gb"] * GB),
                    "expiresAt": "2030-01-01T00:00:00Z",
                    "subUrl": "https://su.randomatic.ir/api/sub/cfg1"}
            self.configs["cfg1"] = body
            return 201, dict(body), {}
        if "/configs/cfg1" in url:
            cfg = self.configs.get("cfg1")
            if cfg is None:
                return 404, {"error": "not_found",
                             "message": "gone"}, {}
            if url.endswith("/reset-traffic/quote"):
                return 200, {"allowed": True, "billing": "prepaid",
                             "costGb": cfg["usedGb"]}, {}
            if url.endswith("/extend"):
                cfg["limitGb"] += json_body.get("gb", 0)
                cfg["trafficLimitBytes"] = int(cfg["limitGb"] * GB)
                return 200, {"id": "cfg1", "limitGb": cfg["limitGb"],
                             "trafficLimitBytes":
                                 cfg["trafficLimitBytes"],
                             "expiresAt": cfg["expiresAt"],
                             "creditGbLeft": 250.0}, {}
            if url.endswith("/reset-traffic"):
                cfg["usedGb"] = 0.0
                return 200, {"ok": True}, {}
            if url.endswith("/device-limit"):
                cfg["deviceLimit"] = json_body["limit"]
                return 200, {"ok": True}, {}
            if url.endswith("/pause"):
                cfg["status"] = "paused"
                return 200, {"ok": True}, {}
            if url.endswith("/resume"):
                cfg["status"] = "active"
                return 200, {"ok": True}, {}
            if method == "DELETE":
                refund = cfg["limitGb"] - cfg["usedGb"]
                self.deleted.append("cfg1")
                del self.configs["cfg1"]
                return 200, {"ok": True, "refundedGb": refund,
                             "creditGb": 260.0}, {}
            if method == "GET":
                return 200, dict(cfg), {}
        return 404, {"error": "not_found", "message": "no route"}, {}


def cb(tg_id, data):
    return {"id": "1", "from": {"id": tg_id, "username": "u",
                                "first_name": "کاربر"},
            "message": {"message_id": 5, "chat": {"id": tg_id}},
            "data": data}


class RedoxAdminBase(unittest.TestCase):
    def setUp(self):
        for key in ("PANEL_REDOX_TOKEN", "PANEL_REDOX_API_KEY",
                    "PASARGUARD_API_TOKEN", "PANEL_MAIN_TOKEN"):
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
        """Drive adm_panel_add_step; return list of prompt texts."""
        data = {"step": "name", "fields": {}}
        prompts = []
        for i, value in enumerate(values):
            before = len(self.tg.messages)
            self.shop.handle_admin_state(
                ADMIN, self.admin_user, value, "adm_panel_add_step", data,
                msg={"message_id": 100 + i, "chat": {"id": ADMIN}})
            prompts += [t for _, t, _ in self.tg.messages[before:]]
            row = self.shop.db.one(
                "SELECT * FROM users WHERE tg_id=?", (ADMIN,))
            data = json.loads(row["state_data"] or "{}")
        return prompts

    def add_redox_panel(self):
        self.wizard(["ردوکس من", "redox", FAKE_KEY])
        panel = self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'")
        self.assertIsNotNone(panel)
        return panel


class TestTypeChoices(RedoxAdminBase):
    def test_redox_listed_with_persian_label(self):
        text = panelmod.panel_type_choices_text()
        self.assertIn("ردوکس (Redox) — کد: redox", text)
        for ptype in panelmod.PANEL_TYPES:
            self.assertIn(ptype, panelmod.PANEL_TYPE_LABELS_FA)
        # every pre-existing panel family is still selectable
        for ptype in ("pasarguard", "marzban", "marzneshin", "3x-ui",
                      "sanaei", "hiddify", "remnawave", "custom",
                      "manual", "rebecca", "guard", "hmpanel",
                      "nx-panel", "s-ui", "jovadpanel"):
            self.assertIn(ptype, panelmod.PANEL_TYPES)


class TestAddWizard(RedoxAdminBase):
    def test_short_flow_name_type_key_only(self):
        prompts = self.wizard(["ردوکس من", "redox"])
        joined = "\n".join(prompts)
        self.assertIn("ردوکس (Redox) — کد: redox", joined)   # type choices
        self.assertIn("کلید API ردوکس", joined)               # key prompt
        self.assertNotIn("نام کاربری را بفرستید", joined)
        self.assertNotIn("شناسه گروه‌ها", joined)
        # secret not plaintext in wizard state
        row = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (ADMIN,))
        self.assertNotIn(FAKE_KEY, row["state_data"] or "")
        # continue from stored state
        data = json.loads(row["state_data"] or "{}")
        self.shop.handle_admin_state(
            ADMIN, self.admin_user, FAKE_KEY, "adm_panel_add_step", data,
            msg={"message_id": 200, "chat": {"id": ADMIN}})
        panel = self.shop.db.one("SELECT * FROM panels WHERE type='redox'")
        self.assertIsNotNone(panel)
        self.assertEqual(panel["name"], "ردوکس من")
        self.assertEqual(panel["base_url"],
                         "https://su.randomatic.ir/api/v1")
        self.assertEqual(panel["cred_ref"], "REDOX")
        # same storage convention as other panels: DB column, masked
        # in UI, absent from audit/messages, admin message deleted
        self.assertEqual(panel["token"], FAKE_KEY)
        self.assertIn((ADMIN, 200), self.deleted)
        audit = " ".join(r["details"] for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn(FAKE_KEY, audit)
        shown = "\n".join(t for _, t, _ in self.tg.messages)
        self.assertNotIn(FAKE_KEY, shown)
        self.assertIn("••••", shown)
        self.assertIn("ردوکس (Redox)", shown)
        # connection was tested against /me with the entered key
        me_calls = [c for c in self.transport.calls if c[1].endswith("/me")]
        self.assertTrue(me_calls)
        self.assertEqual(me_calls[-1][2]["Authorization"],
                         f"Bearer {FAKE_KEY}")
        self.assertEqual(panel["last_health_ok"], 1)

    def test_key_required_reasks(self):
        self.wizard(["ردوکس من", "redox", "-"])
        self.assertIsNone(self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'"))
        row = self.shop.db.one("SELECT * FROM users WHERE tg_id=?", (ADMIN,))
        data = json.loads(row["state_data"] or "{}")
        self.assertEqual(data.get("step"), "token")
        self.shop.handle_admin_state(
            ADMIN, self.admin_user, FAKE_KEY, "adm_panel_add_step", data,
            msg={"message_id": 201, "chat": {"id": ADMIN}})
        self.assertIsNotNone(self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'"))


class TestEditToggleTestDelete(RedoxAdminBase):
    def test_edit_name_key_base_and_toggle_test_delete(self):
        panel = self.add_redox_panel()
        pid = panel["id"]
        ok, _ = self.shop.update_panel_field(ADMIN, pid, "name", "ردوکس ۲")
        self.assertTrue(ok)
        ok, _ = self.shop.update_panel_field(
            ADMIN, pid, "token", "sk_live_fake_rotated")
        self.assertTrue(ok)
        self.assertEqual(self.shop.panel_row(pid)["token"],
                         "sk_live_fake_rotated")
        audit = " ".join(r["details"] for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn("sk_live_fake_rotated", audit)
        # shop URL entered by mistake is normalized to the API base
        ok, _ = self.shop.update_panel_field(
            ADMIN, pid, "base_url", "https://redox.covsl.shop")
        self.assertTrue(ok)
        self.assertEqual(self.shop.panel_row(pid)["base_url"],
                         "https://su.randomatic.ir/api/v1")
        # test connection button
        self.shop.handle_callback(cb(ADMIN, f"adm_panel_test:{pid}"))
        self.assertIn("اتصال برقرار است", self.tg.messages[-1][1])
        # enable/disable toggle
        self.shop.handle_callback(cb(ADMIN, f"adm_panel_toggle:{pid}"))
        self.assertEqual(self.shop.panel_row(pid)["active"], 0)
        self.shop.handle_callback(cb(ADMIN, f"adm_panel_toggle:{pid}"))
        self.assertEqual(self.shop.panel_row(pid)["active"], 1)
        # delete refused while services exist, then succeeds and
        # deactivates its plans
        self.shop.db.run(
            "INSERT INTO services(tg_id,panel_username,panel_id,created_at)"
            " VALUES(?,?,?,0)", (USER, "svc1", pid))
        ok, _ = self.shop.delete_panel(ADMIN, pid)
        self.assertFalse(ok)
        self.shop.db.run("DELETE FROM services WHERE panel_id=?", (pid,))
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run("UPDATE plans SET panel_id=?, active=1 WHERE id=?",
                         (pid, plan["id"]))
        ok, _ = self.shop.delete_panel(ADMIN, pid)
        self.assertTrue(ok)
        self.assertIsNone(self.shop.panel_row(pid))
        self.assertEqual(self.shop.db.one(
            "SELECT active FROM plans WHERE id=?", (plan["id"],))["active"], 0)


class TestTypeSwitchToRedox(RedoxAdminBase):
    def test_switch_type_to_redox_fills_default_base(self):
        panel = self.shop.db.one("SELECT * FROM panels ORDER BY id LIMIT 1")
        self.shop.db.run("UPDATE panels SET base_url='' WHERE id=?",
                         (panel["id"],))
        ok, _ = self.shop.update_panel_field(
            ADMIN, panel["id"], "type", "redox")
        self.assertTrue(ok)
        row = self.shop.panel_row(panel["id"])
        self.assertEqual(row["type"], "redox")
        self.assertEqual(row["base_url"],
                         "https://su.randomatic.ir/api/v1")


class TestPlanOnRedox(RedoxAdminBase):
    def test_plan_attached_and_provisions_via_redox(self):
        panel = self.add_redox_panel()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        # attach plan to the Redox panel through the admin plan editor
        self.shop.handle_admin_state(
            ADMIN, self.admin_user, str(panel["id"]), "adm_plan_edit",
            {"plan_id": plan["id"], "field": "panel_id"},
            msg={"message_id": 300, "chat": {"id": ADMIN}})
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (plan["id"],))
        self.assertEqual(plan["panel_id"], panel["id"])
        self.shop.db.run("UPDATE plans SET gb=10, days=30, active=1 "
                         "WHERE id=?", (plan["id"],))
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (plan["id"],))
        self.shop.db.ensure_user(USER, "ali", "علی")
        # checkout passes the plan's panel_id, like the buy flow does
        order = self.shop.create_order(USER, "buy", plan["price"],
                                       plan=plan, paid_via="card",
                                       panel_id=plan["panel_id"])
        self.assertEqual(order["panel_id"], panel["id"])
        self.shop.db.run(
            "UPDATE orders SET status='pending_review' WHERE id=?",
            (order["id"],))
        ok, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        service = self.shop.db.one(
            "SELECT * FROM services WHERE order_id=?", (order["id"],))
        self.assertEqual(service["panel_id"], panel["id"])
        self.assertEqual(service["external_id"], "cfg1")
        self.assertEqual(service["sub_url"],
                         "https://su.randomatic.ir/api/sub/cfg1")
        create = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/configs")]
        self.assertEqual(len(create), 1)
        self.assertEqual(create[0][3]["gb"], 10.0)
        self.assertEqual(create[0][3]["expiryDays"], 30)
        self.assertEqual(create[0][3]["label"], order["panel_username"])


class TestRedoxEndToEnd(RedoxAdminBase):
    def _buy(self):
        panel = self.add_redox_panel()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run(
            "UPDATE plans SET gb=10, days=30, active=1, panel_id=? "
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
        return panel, plan, order, service

    def test_buy_renew_delete_refund(self):
        panel, plan, order, service = self._buy()
        self.assertEqual(service["external_id"], "cfg1")
        # renew: extend is incremental on Redox (+10 GB / +30 days)
        renew = self.shop.create_order(
            USER, "renew", plan["price"], plan=plan, service=service,
            gb=plan["gb"], days=plan["days"], paid_via="wallet",
            panel_id=panel["id"])
        ok, _ = self.shop.provision_order(renew["id"], actor=ADMIN)
        self.assertTrue(ok)
        extends = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/extend")]
        self.assertEqual(len(extends), 1)
        self.assertEqual(extends[0][3], {"gb": 10.0, "days": 30})
        self.assertEqual(self.transport.configs["cfg1"]["limitGb"], 20.0)
        # duplicate renew provision must not extend twice
        ok, _ = self.shop.provision_order(renew["id"], actor=ADMIN)
        self.assertTrue(ok)
        extends = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/extend")]
        self.assertEqual(len(extends), 1)
        # admin delete: config deleted on Redox, service row gone
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "delete")
        self.assertTrue(ok)
        self.assertEqual(self.transport.deleted, ["cfg1"])
        self.assertIsNone(self.shop.db.one(
            "SELECT * FROM services WHERE id=?", (service["id"],)))

    def test_duplicate_buy_provision_creates_once(self):
        panel, plan, order, service = self._buy()
        ok, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        creates = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/configs")]
        self.assertEqual(len(creates), 1)

    def test_crash_recovery_finds_existing_config_by_label(self):
        # Config was created on Redox but the bot crashed before
        # recording the service: retry must reuse it, not re-buy.
        panel = self.add_redox_panel()
        plan = self.shop.db.one("SELECT * FROM plans ORDER BY id LIMIT 1")
        self.shop.db.run(
            "UPDATE plans SET gb=10, days=30, active=1, panel_id=? "
            "WHERE id=?", (panel["id"], plan["id"]))
        plan = self.shop.db.one("SELECT * FROM plans WHERE id=?",
                                (plan["id"],))
        self.shop.db.ensure_user(USER, "ali", "علی")
        order = self.shop.create_order(
            USER, "buy", plan["price"], plan=plan, paid_via="wallet",
            panel_id=panel["id"])
        self.transport.configs["cfg1"] = {
            "id": "cfg1", "label": order["panel_username"],
            "status": "active", "limitGb": 10.0, "usedGb": 0.0,
            "expiresAt": "2030-01-01T00:00:00Z",
            "subUrl": "https://su.randomatic.ir/api/sub/cfg1"}
        ok, _ = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        creates = [c for c in self.transport.calls
                   if c[0] == "POST" and c[1].endswith("/configs")]
        self.assertEqual(creates, [])  # no second purchase
        service = self.shop.db.one(
            "SELECT * FROM services WHERE order_id=?", (order["id"],))
        self.assertEqual(service["external_id"], "cfg1")

    def test_wizard_bad_key_reports_failure_in_persian(self):
        self.transport.valid_key = "sk_live_the_real_one"
        self.wizard(["ردوکس من", "redox", "sk_live_wrong_key"])
        shown = "\n".join(t for _, t, _ in self.tg.messages)
        self.assertIn("🚨", shown)
        self.assertIn("invalid_key", shown)
        self.assertNotIn("sk_live_wrong_key", shown)
        panel = self.shop.db.one(
            "SELECT * FROM panels WHERE type='redox'")
        self.assertEqual(panel["last_health_ok"], 0)

    def test_extra_device_and_reset_via_admin(self):
        panel, plan, order, service = self._buy()
        self.transport.configs["cfg1"]["usedGb"] = 9.0
        extra = self.shop.create_order(
            USER, "extra_device", 1000, service=service, gb=1,
            paid_via="wallet", panel_id=panel["id"])
        ok, _ = self.shop.provision_order(extra["id"], actor=ADMIN)
        self.assertTrue(ok)
        puts = [c for c in self.transport.calls
                if c[0] == "PUT" and c[1].endswith("/device-limit")]
        self.assertEqual(len(puts), 1)
        ok, _ = self.shop.admin_service_action(
            ADMIN, service["id"], "reset")
        self.assertTrue(ok)
        self.assertEqual(self.transport.configs["cfg1"]["usedGb"], 0.0)
        # quote was consulted before reset
        self.assertTrue(any(c[1].endswith("/reset-traffic/quote")
                            for c in self.transport.calls))


if __name__ == "__main__":
    unittest.main()
