"""Phase 4 of v3.5.0: in-bot custom-panel wizard (API دلخواه).

Mocked Telegram + mocked panel transport only; fake tokens, no live
calls, nothing deployed/pushed/released.
"""
import json
import os
import sys
import unittest
import urllib.parse
from unittest import mock
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot as botmod  # noqa: E402
import panels  # noqa: E402
from panels import PanelConfig, PanelError, make_driver  # noqa: E402

GB = 1024 ** 3
ADMIN = 999
USER = 111
SECRET = "fake-secret-key-123456"


class FakeTG:
    def __init__(self):
        self.messages = []
        self.documents = []
        self.deleted = []
        self.token = "fake-bot-token"

    def send_message(self, chat_id, text, reply_markup=None):
        self.messages.append((chat_id, text, reply_markup))
        return {"message_id": len(self.messages)}

    def send_photo(self, chat_id, photo, caption="", reply_markup=None):
        self.messages.append((chat_id, caption, reply_markup))
        return {}

    def send_photo_bytes(self, chat_id, filename, data, caption="",
                         reply_markup=None):
        self.messages.append((chat_id, caption, reply_markup))
        return {}

    def send_document_bytes(self, chat_id, filename, data, caption=""):
        self.documents.append((chat_id, filename, data, caption))
        return {}

    def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))
        return True

    def answer_callback(self, cb_id, text=""):
        pass

    def get_file(self, file_id):
        return {"file_path": "docs/recipe.json"}

    def get_chat_member(self, chat_id, user_id):
        return {"status": "member"}


class FakeCustomAPI:
    """Stateful generic-REST panel behind the driver transport."""

    def __init__(self):
        self.users = {}
        self.calls = []
        self.balance = 50.0
        self.fail_health = False
        self.seq = 40

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None,
                 allow_lan=False):
        self.calls.append((method, url, headers or {}, json_body))
        path = urllib.parse.urlparse(url).path
        body = json_body or {}
        if path in ("/api/health", "/api/me"):
            if self.fail_health:
                return 500, {"message": "boom " + SECRET}, {}
            return 200, {"data": {
                "balance": self.balance,
                "subUrl": "https://panel.example.com/sub/sample-secret",
                "used": 2048, "total": 10240,
                "token": "sample-token-must-redact"}}, {}
        if path == "/api/login" and method == "POST":
            if body.get("username") and body.get("password"):
                return 200, {"data": {"token": "login-jwt-fake"}}, {}
            return 401, {"message": "bad login"}, {}
        if path == "/api/users" and method == "POST":
            self.seq += 1
            user = {"id": self.seq, "username": body.get("username"),
                    "subscription_url": "/sub/" + str(body.get("username")),
                    "used_traffic": GB, "data_limit": body.get("data_limit"),
                    "expire": body.get("expire"), "status": "active"}
            self.users[user["username"]] = user
            return 201, {"data": dict(user)}, {}
        if path == "/api/users" and method == "GET":
            return 200, {"data": [dict(u) for u in self.users.values()]}, {}
        parts = [p for p in path.split("/") if p]
        if len(parts) >= 3 and parts[:2] == ["api", "users"]:
            username = urllib.parse.unquote(parts[2])
            user = self.users.get(username)
            if len(parts) == 4 and parts[3] == "reset" and method == "POST":
                if user is None:
                    return 404, {"message": "user not found"}, {}
                user["used_traffic"] = 0
                return 200, {"data": dict(user)}, {}
            if user is None:
                return 404, {"message": f"user {username} not found"}, {}
            if method == "GET":
                return 200, {"data": dict(user)}, {}
            if method in ("PUT", "PATCH", "POST"):
                if body.get("data_limit") is not None:
                    user["data_limit"] = body["data_limit"]
                if body.get("expire") is not None:
                    user["expire"] = body["expire"]
                return 200, {"data": dict(user)}, {}
            if method == "DELETE":
                del self.users[username]
                return 204, {}, {}
        return 404, {"message": "not found"}, {}


def make_shop(api=None):
    os.environ.pop("PANEL_MAIN_TOKEN", None)
    cfg = botmod.Config(bot_token="123456:fake", admin_ids={ADMIN},
                        db_path=":memory:", brand="فروشگاه نمونه",
                        panel_base_url="https://panel.example.com",
                        panel_group_ids=[1])
    db = botmod.DB(":memory:")
    tg = FakeTG()
    api = api or FakeCustomAPI()
    shop = botmod.ShopBot(db, tg, cfg, transport=api)
    db.run("UPDATE panels SET allow_lan=1")
    db.ensure_user(ADMIN, "admin", "ادمین")
    db.ensure_user(USER, "ali", "علی")
    return shop, tg, api


def cb(shop, data, tg_id=ADMIN):
    shop.handle_callback({
        "id": "1", "from": {"id": tg_id, "username": "u",
                            "first_name": "کاربر"},
        "message": {"chat": {"id": tg_id}, "message_id": 5},
        "data": data})


def text(shop, value, tg_id=ADMIN, message_id=777, document=None):
    msg = {"message_id": message_id,
           "from": {"id": tg_id, "username": "u", "first_name": "کاربر"},
           "chat": {"id": tg_id, "type": "private"}, "text": value}
    if document:
        msg["document"] = document
    shop.handle_message(msg)


def all_text(tg):
    return "\n".join(str(m[1]) for m in tg.messages)


def last_callbacks(tg):
    markup = tg.messages[-1][2] or {}
    return [b.get("callback_data", "")
            for row in markup.get("inline_keyboard", []) for b in row]


def wizard_to_endpoints(shop, tg, preset="generic-rest", auth="bearer",
                        name="پنل من", base="panel.example.com",
                        secret=SECRET, auth_detail=None):
    cb(shop, "adm_cpw:start")
    cb(shop, f"adm_cpw:preset:{preset}")
    text(shop, name)
    text(shop, base)
    cb(shop, f"adm_cpw:auth:{auth}")
    if auth_detail is not None:
        text(shop, auth_detail)
    if auth == "basic":
        text(shop, "paneladmin")
        text(shop, secret)
    elif auth == "login":
        text(shop, "data.token")       # token_path step
        text(shop, "paneladmin")
        text(shop, secret)
    elif auth != "none":
        text(shop, secret)


def wizard_finish(shop, tg):
    cb(shop, "adm_cpw:endpoints_done")
    cb(shop, "adm_cpw:mapping_done")
    cb(shop, "adm_cpw:test_run")
    cb(shop, "adm_cpw:goto:summary")
    cb(shop, "adm_cpw:save")


def custom_panel_row(shop):
    return shop.db.one(
        "SELECT * FROM panels WHERE type='custom' ORDER BY id DESC")


class TestRecipeHelpers(unittest.TestCase):
    def test_template_escaping_no_json_injection(self):
        evil = 'x", "admin": true, "y": "'
        body = panels.render_body_template(
            {"username": "{username}", "note": "{note}", "gb": "{gb}"},
            {"username": "u1", "note": evil, "gb": 10})
        self.assertEqual(body["note"], evil)
        self.assertNotIn("admin", body)
        self.assertEqual(body["gb"], 10)  # native type preserved
        # String JSON template: placeholder inside quotes is escaped.
        body2 = panels.render_body_template(
            '{"note": "{note}", "gb": {gb}}', {"note": evil, "gb": 10})
        self.assertEqual(body2, {"note": evil, "gb": 10})

    def test_kv_body_parse_and_roundtrip(self):
        body, error = panels.parse_kv_body(
            "username={username}\ndata_limit={data_limit_bytes}\n"
            "days=30\nratio=1.5\nenabled=true\nnote=سلام دنیا\n"
            "limits.gb={gb}\nids=[1, 2]\nempty=null")
        self.assertIsNone(error)
        self.assertEqual(body["username"], "{username}")
        self.assertEqual(body["days"], 30)
        self.assertEqual(body["ratio"], 1.5)
        self.assertIs(body["enabled"], True)
        self.assertEqual(body["limits"], {"gb": "{gb}"})
        self.assertEqual(body["ids"], [1, 2])
        self.assertIsNone(body["empty"])
        again, error = panels.parse_kv_body(
            "\n".join(panels.body_to_kv(body)))
        self.assertIsNone(error)
        self.assertEqual(again, body)
        _body, error = panels.parse_kv_body("no-equals-here")
        self.assertIn("کلید=مقدار", error)

    def test_json_path_nested_arrays(self):
        data = {"data": [{"link": "L1"}, {"link": "L2"}],
                "a": {"b": {"c": 3}}}
        self.assertEqual(panels.json_path(data, "data.0.link"), "L1")
        self.assertEqual(panels.json_path(data, "$.data[1].link"), "L2")
        self.assertEqual(panels.json_path(data, "a.b.c"), 3)
        self.assertIsNone(panels.json_path(data, "a.x.y"))

    def test_suggest_response_fields(self):
        sample = {"data": {"subUrl": "https://x/sub/1", "id": 9,
                           "usedTrafficBytes": 100, "total": 10 * GB,
                           "expireAt": 1893456000, "balance": 42,
                           "status": "active", "username": "u1"},
                  "items": [{"link": "https://x/sub/2"}]}
        sug = panels.suggest_response_fields(sample)
        self.assertEqual(sug["subscription_url"][0], "data.subUrl")
        self.assertEqual(sug["external_id"][0], "data.id")
        self.assertEqual(sug["used_traffic"][0], "data.usedTrafficBytes")
        self.assertEqual(sug["data_limit"][0], "data.total")
        self.assertEqual(sug["expire"][0], "data.expireAt")
        self.assertEqual(sug["balance"][0], "data.balance")
        self.assertEqual(sug["status"][0], "data.status")

    def test_units(self):
        self.assertEqual(panels.convert_to_bytes(2, "gb"), 2 * GB)
        self.assertEqual(panels.convert_to_bytes(2048, "mb"), 2 * GB)
        self.assertEqual(panels.convert_to_bytes(5 * GB, "auto"), 5 * GB)
        self.assertEqual(panels.detect_unit(50), "gb")
        self.assertEqual(panels.detect_unit(20480), "mb")
        self.assertEqual(panels.detect_unit(5 * GB), "bytes")
        self.assertEqual(panels.guess_unit("data.used_gb", 5 * GB), "gb")
        self.assertEqual(panels.guess_unit("usedTrafficBytes", 3), "bytes")

    def test_redaction(self):
        sample = {"data": {"token": "abc", "balance": 5,
                           "subscription_url": "https://x/sub/secret",
                           "note": f"key is {SECRET}"}}
        redacted = panels.redact_sample(sample, [SECRET])
        blob = json.dumps(redacted)
        self.assertNotIn("abc", blob)
        self.assertNotIn("secret", blob)
        self.assertNotIn(SECRET, blob)
        self.assertEqual(redacted["data"]["balance"], 5)
        self.assertNotIn(SECRET, panels.redact_text(
            f"Authorization: Bearer {SECRET} api_key={SECRET}", [SECRET]))

    def test_presets_and_examples_validate(self):
        for key in panels.CUSTOM_PRESETS:
            recipe = panels.preset_recipe(key)
            recipe["base_url"] = "https://panel.example.com"
            self.assertEqual(panels.validate_recipe(recipe), [], key)
        examples = Path(__file__).resolve().parent.parent / "examples"
        for path in sorted(examples.glob("*.json")):
            data = json.loads(path.read_text())
            if "endpoints" in data:
                self.assertEqual(panels.validate_recipe(data), [],
                                 path.name)

    def test_validate_create_only_and_unknown_placeholder(self):
        recipe = {"base_url": "https://panel.example.com",
                  "auth": {"type": "none"},
                  "endpoints": {"create": {"method": "POST",
                                           "path": "/api/users"}}}
        self.assertEqual(panels.validate_recipe(recipe), [])
        recipe["endpoints"]["create"]["path"] = "/api/{bogus}"
        self.assertTrue(any("bogus" in p
                            for p in panels.validate_recipe(recipe)))

    def test_import_export_roundtrip_strips_secrets(self):
        recipe = panels.preset_recipe("rebecca")
        recipe["base_url"] = "https://panel.example.com"
        recipe["auth"]["api_key"] = SECRET
        recipe["token"] = SECRET
        exported = panels.export_recipe(recipe, name="پنل من",
                                        base_url=recipe["base_url"])
        self.assertNotIn(SECRET, json.dumps(exported))
        imported, warnings = panels.parse_recipe_import(
            json.dumps(exported))
        self.assertEqual(imported["preset"], "rebecca")
        self.assertEqual(warnings, [])
        _imported, warnings = panels.parse_recipe_import(
            json.dumps(recipe))
        self.assertTrue(warnings)  # secret values were stripped
        with self.assertRaises(PanelError):
            panels.parse_recipe_import("not json")


def driver_for(recipe, api, credentials=None, allow_lan=True):
    cfg = PanelConfig(type="custom", name="t",
                      base_url=recipe.get("base_url") or
                      "https://panel.example.com",
                      cred_ref="TEST", recipe=recipe,
                      allow_lan=allow_lan,
                      credentials=credentials or {})
    return make_driver(cfg, api)


class TestCustomDriver(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(panels.socket, "getaddrinfo",
                                    side_effect=OSError("no dns in tests"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.api = FakeCustomAPI()
        self.recipe = panels.preset_recipe("generic-rest")
        self.recipe["base_url"] = "https://panel.example.com"

    def test_full_lifecycle_and_balance(self):
        d = driver_for(self.recipe, self.api, {"TOKEN": SECRET})
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("50", msg)  # balance from sample mapping
        self.assertEqual(d.last_credit_gb, 50.0)
        info = d.create_service("mb_1_x", 10, 30, note="order 1")
        self.assertEqual(info.sub_url,
                         "https://panel.example.com/sub/mb_1_x")
        self.assertTrue(info.external_id)
        got = d.get_service("mb_1_x", info.external_id)
        self.assertEqual(got.used_bytes, GB)
        self.assertEqual(got.limit_bytes, 10 * GB)
        renewed = d.modify_service("mb_1_x", info.external_id,
                                   data_limit_bytes=20 * GB,
                                   expire_ts=1893456000)
        self.assertEqual(renewed.limit_bytes, 20 * GB)
        self.assertEqual(len(d.list_services()), 1)
        reset = d.reset_usage("mb_1_x", info.external_id)
        self.assertEqual(reset.used_bytes, 0)
        self.assertEqual(d.balance()[0], 50.0)
        self.assertTrue(d.check_credit(10)[0])
        ok, msg = d.check_credit(999)
        self.assertFalse(ok)
        self.assertIn("اعتبار", msg)
        self.assertTrue(d.delete_service("mb_1_x", info.external_id))
        self.assertIsNone(d.get_service("mb_1_x"))
        # Bearer header actually sent; secret never in errors.
        self.assertTrue(any(
            c[2].get("Authorization") == f"Bearer {SECRET}"
            for c in self.api.calls))

    def test_auth_variants(self):
        cases = [
            ("generic-api-key", {"API_KEY": SECRET},
             lambda c: c[2].get("X-API-Key") == SECRET),
            ("generic-query", {"API_KEY": SECRET},
             lambda c: "api_key=" + SECRET in c[1]),
            ("generic-basic",
             {"USERNAME": "admin", "PASSWORD": SECRET},
             lambda c: c[2].get("Authorization", "").startswith("Basic ")),
            ("generic-login",
             {"USERNAME": "admin", "PASSWORD": SECRET},
             lambda c: c[2].get("Authorization") == "Bearer login-jwt-fake"),
        ]
        for preset, creds, check in cases:
            api = FakeCustomAPI()
            recipe = panels.preset_recipe(preset)
            recipe["base_url"] = "https://panel.example.com"
            d = driver_for(recipe, api, creds)
            ok, _msg = d.test_connection()
            self.assertTrue(ok, preset)
            self.assertTrue(any(check(c) for c in api.calls), preset)
        # none
        recipe = panels.preset_recipe("generic-rest")
        recipe["base_url"] = "https://panel.example.com"
        recipe["auth"] = {"type": "none"}
        d = driver_for(recipe, FakeCustomAPI(), {})
        self.assertTrue(d.test_connection()[0])

    def test_custom_header_and_param_names(self):
        recipe = panels.preset_recipe("generic-api-key")
        recipe["base_url"] = "https://panel.example.com"
        recipe["auth"]["header"] = "X-Custom-Key"
        d = driver_for(recipe, self.api, {"API_KEY": SECRET})
        d.test_connection()
        self.assertEqual(self.api.calls[-1][2].get("X-Custom-Key"), SECRET)
        recipe = panels.preset_recipe("generic-query")
        recipe["base_url"] = "https://panel.example.com"
        recipe["auth"]["param"] = "token"
        d = driver_for(recipe, self.api, {"API_KEY": SECRET})
        d.test_connection()
        self.assertIn("token=" + SECRET, self.api.calls[-1][1])

    def test_units_mapping_mb(self):
        recipe = panels.preset_recipe("generic-rest")
        recipe["base_url"] = "https://panel.example.com"
        recipe["response"]["used_traffic"] = "data.used"
        recipe["response"]["data_limit"] = "data.total"
        recipe["units"] = {"used_traffic": "mb", "data_limit": "mb"}
        # get returns used_traffic/data_limit keys; point mapping at
        # the health-shaped fields via a create on a fresh user is
        # simpler through _info directly.
        d = driver_for(recipe, self.api, {"TOKEN": SECRET})
        info = d._info({"data": {"used": 2048, "total": 10240,
                                 "subscription_url": "/sub/x"}}, "u")
        self.assertEqual(info.used_bytes, 2 * GB)
        self.assertEqual(info.limit_bytes, 10 * GB)

    def test_error_persian_redacted(self):
        self.api.fail_health = True
        d = driver_for(self.recipe, self.api, {"TOKEN": SECRET})
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("500", msg)
        self.assertNotIn(SECRET, msg)

    def test_ssrf_blocks(self):
        recipe = panels.preset_recipe("generic-rest")
        recipe["base_url"] = "http://169.254.169.254"
        with self.assertRaises(PanelError):
            driver_for(recipe, self.api, {"TOKEN": SECRET},
                       allow_lan=False)
        recipe["base_url"] = "http://192.168.1.10:8000"
        with self.assertRaises(PanelError):
            driver_for(recipe, self.api, {"TOKEN": SECRET},
                       allow_lan=False)
        # Explicit LAN allowance works.
        d = driver_for(recipe, self.api, {"TOKEN": SECRET},
                       allow_lan=True)
        self.assertTrue(d.test_connection()[0])
        # Absolute endpoint URL to metadata range is blocked too.
        recipe["base_url"] = "https://panel.example.com"
        recipe["endpoints"]["test"] = {
            "method": "GET", "path": "http://169.254.169.254/latest"}
        d = driver_for(recipe, self.api, {"TOKEN": SECRET},
                       allow_lan=False)
        ok, _msg = d.test_connection()
        self.assertFalse(ok)
        # Redirect guard refuses private targets.
        handler = panels._GuardedRedirectHandler(allow_lan=False)
        with self.assertRaises(PanelError):
            handler.redirect_request(
                None, None, 302, "Found", {},
                "http://169.254.169.254/latest/meta-data")

    def test_create_only_recipe(self):
        recipe = {"base_url": "https://panel.example.com",
                   "auth": {"type": "bearer", "secret_ref": "TOKEN"},
                   "endpoints": {"create": {
                       "method": "POST", "path": "/api/users",
                       "body": {"username": "{username}",
                                "data_limit": "{data_limit_bytes}",
                                "expire": "{expire_ts}"}}},
                   "response": {"subscription_url":
                                "data.subscription_url"}}
        d = driver_for(recipe, self.api, {"TOKEN": SECRET})
        self.assertIsNone(d.get_service("nobody"))
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("تست", msg)
        info = d.create_service("mb_2_y", 5, 30)
        self.assertIn("/sub/mb_2_y", info.sub_url)


class TestWizardFlow(unittest.TestCase):
    def setUp(self):
        # No live DNS in tests: hostname resolution fails soft in
        # assert_public_url (IP literals are still checked directly,
        # so the LAN/SSRF wizard path stays exercised).
        patcher = mock.patch.object(panels.socket, "getaddrinfo",
                                    side_effect=OSError("no dns in tests"))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.shop, self.tg, self.api = make_shop()

    def test_e2e_preset_to_purchase_renew_delete(self):
        wizard_to_endpoints(self.shop, self.tg)
        # Secret message deleted, secret nowhere in bot messages/state.
        self.assertIn((ADMIN, 777), self.tg.deleted)
        self.assertNotIn(SECRET, all_text(self.tg))
        state_data = self.shop.db.one(
            "SELECT state_data FROM users WHERE tg_id=?",
            (ADMIN,))["state_data"]
        self.assertNotIn(SECRET, state_data)
        # Guided endpoints: confirm each in turn.
        cb(self.shop, "adm_cpw:ep:test")
        for _ in range(8):
            cb(self.shop, "adm_cpw:ep_ok")
        cb(self.shop, "adm_cpw:endpoints_done")
        # Mapping: sample + autofill (secrets redacted in preview).
        cb(self.shop, "adm_cpw:map_sample")
        self.assertNotIn("sample-token-must-redact", all_text(self.tg))
        self.assertNotIn("sample-secret", all_text(self.tg))
        cb(self.shop, "adm_cpw:map_autofill")
        cb(self.shop, "adm_cpw:mapping_done")
        cb(self.shop, "adm_cpw:test_run")
        self.assertIn("تست اتصال موفق", all_text(self.tg))
        cb(self.shop, "adm_cpw:goto:summary")
        cb(self.shop, "adm_cpw:save")
        panel = custom_panel_row(self.shop)
        self.assertIsNotNone(panel)
        self.assertEqual(panel["active"], 1)
        self.assertEqual(panel["token"], SECRET)
        self.assertEqual(panel["base_url"], "https://panel.example.com")
        self.assertTrue(self.shop.panel_healthy(panel["id"]))
        audit = " ".join(r["details"] or "" for r in
                         self.shop.db.all("SELECT details FROM audit"))
        self.assertNotIn(SECRET, audit)
        # Plan purchase through the custom panel.
        self.shop.db.run(
            "INSERT INTO plans(name,gb,days,price,category,panel_id,"
            "kind,devices) VALUES('پلن سفارشی',10,30,50000,'عمومی',?,"
            "'metered',1)", (panel["id"],))
        plan = self.shop.db.one(
            "SELECT * FROM plans WHERE panel_id=?", (panel["id"],))
        self.shop.db.run("UPDATE users SET wallet=1000000 WHERE tg_id=?",
                         (USER,))
        order = self.shop.create_order(USER, "buy", 50000, plan=plan,
                                       panel_id=panel["id"],
                                       paid_via="wallet")
        ok, _msg = self.shop.provision_order(order["id"], actor=ADMIN)
        self.assertTrue(ok)
        service = self.shop.db.one("SELECT * FROM services")
        self.assertIn("/sub/", service["sub_url"])
        # Usage via driver (service card path).
        info = self.shop.driver_for(panel["id"]).get_service(
            service["panel_username"], service["external_id"])
        self.assertEqual(info.used_bytes, GB)
        # Custom volume can target this panel.
        for key, value in (("custom_plan_enabled", "1"),
                           ("custom_metered_enabled", "1"),
                           ("custom_metered_price_per_gb", "9000"),
                           ("custom_metered_panel_id", str(panel["id"]))):
            self.shop.db.set_setting(key, value)
        available, _cfg, panel_id = self.shop.custom_available("metered")
        self.assertTrue(available)
        self.assertEqual(panel_id, panel["id"])
        # Renewal order extends through the recipe.
        renew = self.shop.create_order(
            USER, "renew", 50000, plan=plan, service=service, gb=10,
            days=30, panel_id=panel["id"], paid_via="wallet")
        ok, _msg = self.shop.provision_order(renew["id"], actor=ADMIN)
        self.assertTrue(ok)
        info = self.shop.driver_for(panel["id"]).get_service(
            service["panel_username"], service["external_id"])
        self.assertEqual(info.limit_bytes, 20 * GB)
        # Delete through the recipe.
        self.assertTrue(self.shop.driver_for(panel["id"]).delete_service(
            service["panel_username"], service["external_id"]))
        self.assertNotIn(service["panel_username"], self.api.users)

    def test_api_key_custom_header_wizard(self):
        wizard_to_endpoints(self.shop, self.tg, preset="generic-api-key",
                            auth="api_key", auth_detail="X-Custom-Key")
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["active"], 1)
        self.assertEqual(panel["api_key"], SECRET)
        self.assertTrue(any(c[2].get("X-Custom-Key") == SECRET
                            for c in self.api.calls))

    def test_query_and_basic_wizard(self):
        wizard_to_endpoints(self.shop, self.tg, preset="blank",
                            auth="query", auth_detail="token",
                            name="پنل کوئری")
        cb(self.shop, "adm_cpw:ep:test")  # materialize test endpoint
        cb(self.shop, "adm_cpw:goto:endpoints")
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["active"], 1)
        self.assertTrue(any("token=" + SECRET in c[1]
                            for c in self.api.calls))
        self.assertNotIn(SECRET, all_text(self.tg))

        shop, tg, api = make_shop()
        wizard_to_endpoints(shop, tg, preset="generic-basic", auth="basic",
                            name="پنل بیسیک")
        wizard_finish(shop, tg)
        panel = custom_panel_row(shop)
        self.assertEqual(panel["active"], 1)
        self.assertEqual(panel["username"], "paneladmin")
        self.assertEqual(panel["password"], SECRET)
        self.assertIn((ADMIN, 777), tg.deleted)

    def test_login_wizard(self):
        wizard_to_endpoints(self.shop, self.tg, preset="generic-login",
                            auth="login", auth_detail="/api/login",
                            name="پنل لاگین")
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["active"], 1)
        self.assertTrue(any(
            c[2].get("Authorization") == "Bearer login-jwt-fake"
            for c in self.api.calls))

    def test_mapping_manual_pick_and_unit_confirm(self):
        wizard_to_endpoints(self.shop, self.tg)
        cb(self.shop, "adm_cpw:endpoints_done")
        cb(self.shop, "adm_cpw:map_sample")
        cb(self.shop, "adm_cpw:map:used_traffic")
        # Suggestion data.used = 2048 -> unit confirm screen.
        self.assertTrue(any(c.startswith("adm_cpw:map_pick")
                            for c in last_callbacks(self.tg)))
        cb(self.shop, "adm_cpw:map_pick:0")
        self.assertIn("واحد", self.tg.messages[-1][1])
        cb(self.shop, "adm_cpw:unit:mb")
        cb(self.shop, "adm_cpw:mapping_done")
        cb(self.shop, "adm_cpw:goto:summary")
        cb(self.shop, "adm_cpw:save")
        panel = custom_panel_row(self.shop)
        recipe = json.loads(panel["recipe"])
        self.assertEqual(recipe["response"]["used_traffic"], "data.used")
        self.assertEqual(recipe["units"]["used_traffic"], "mb")

    def test_endpoint_body_kv_edit_and_skip(self):
        wizard_to_endpoints(self.shop, self.tg)
        cb(self.shop, "adm_cpw:ep:create")
        cb(self.shop, "adm_cpw:ep_path_edit")
        text(self.shop, "/api/users")  # slash-path is input, not a command
        cb(self.shop, "adm_cpw:ep:create")
        cb(self.shop, "adm_cpw:ep_body_kv")
        text(self.shop, "username={username}\ngb={gb}\ndays={days}\n"
                        "note={note}\ndevices={devices}")
        cb(self.shop, "adm_cpw:goto:endpoints")
        cb(self.shop, "adm_cpw:ep:list")
        cb(self.shop, "adm_cpw:ep_skip")
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        recipe = json.loads(panel["recipe"])
        self.assertEqual(recipe["endpoints"]["create"]["body"]["gb"],
                         "{gb}")
        self.assertNotIn("list", recipe["endpoints"])

    def test_import_paste_export_duplicate_edit(self):
        recipe = panels.preset_recipe("rebecca")
        recipe["base_url"] = "https://my-panel.test"
        recipe["name"] = "پنل وارداتی"
        recipe["auth"]["api_key"] = SECRET  # must be stripped
        cb(self.shop, "adm_cpw:import")
        text(self.shop, json.dumps(recipe))
        self.assertIn("حذف شدند", all_text(self.tg))
        cb(self.shop, "adm_cpw:keep")   # name
        cb(self.shop, "adm_cpw:keep")   # base
        cb(self.shop, "adm_cpw:auth:api_key")
        text(self.shop, "X-API-Key")
        text(self.shop, SECRET)
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["active"], 1)
        self.assertNotIn(SECRET, panel["recipe"])
        # Export: document without secrets.
        cb(self.shop, f"adm_cpw:export:{panel['id']}")
        self.assertTrue(self.tg.documents)
        exported = self.tg.documents[-1][2].decode()
        self.assertNotIn(SECRET, exported)
        self.assertEqual(json.loads(exported)["preset"], "rebecca")
        # Duplicate.
        cb(self.shop, f"adm_cpw:dup:{panel['id']}")
        rows = self.shop.db.all(
            "SELECT * FROM panels WHERE type='custom' ORDER BY id")
        self.assertEqual(len(rows), 2)
        self.assertIn("کپی", rows[1]["name"])
        # Edit via wizard: rename from summary, secret kept.
        cb(self.shop, f"adm_cpw:edit:{panel['id']}")
        cb(self.shop, "adm_cpw:goto:name")
        text(self.shop, "پنل ویرایش‌شده")
        # return_step brings us back to summary
        self.assertIn("خلاصه پنل", self.tg.messages[-1][1])
        cb(self.shop, "adm_cpw:save")
        panel = self.shop.panel_row(panel["id"])
        self.assertEqual(panel["name"], "پنل ویرایش‌شده")
        self.assertEqual(panel["api_key"], SECRET)
        self.assertEqual(panel["active"], 1)

    def test_import_file(self):
        recipe = panels.preset_recipe("generic-rest")
        recipe["base_url"] = "https://panel.example.com"
        recipe["name"] = "پنل فایلی"
        self.shop._download_telegram_file = \
            lambda file_id, max_bytes=262144: json.dumps(recipe).encode()
        cb(self.shop, "adm_cpw:import")
        text(self.shop, "", document={"file_id": "f1",
                                      "file_name": "recipe.json"})
        self.assertIn("دستور وارد شد", all_text(self.tg))
        cb(self.shop, "adm_cpw:cancel")

    def test_lan_warning_and_allowance(self):
        cb(self.shop, "adm_cpw:start")
        cb(self.shop, "adm_cpw:preset:generic-rest")
        text(self.shop, "پنل داخلی")
        text(self.shop, "http://192.168.1.10:8000")
        self.assertIn("شبکه محلی", self.tg.messages[-1][1])
        cb(self.shop, "adm_cpw:lan:1")
        cb(self.shop, "adm_cpw:auth:bearer")
        text(self.shop, SECRET)
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["allow_lan"], 1)
        self.assertEqual(panel["active"], 1)

    def test_broken_panel_saved_inactive(self):
        self.api.fail_health = True
        wizard_to_endpoints(self.shop, self.tg)
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        self.assertEqual(panel["active"], 0)
        self.assertFalse(self.shop.panel_healthy(panel["id"]))
        self.assertNotIn(SECRET, all_text(self.tg))

    def test_live_create_delete_test_requires_confirm(self):
        wizard_to_endpoints(self.shop, self.tg)
        wizard_finish(self.shop, self.tg)
        panel = custom_panel_row(self.shop)
        creates_before = len([c for c in self.api.calls
                              if c[0] == "POST" and
                              c[1].endswith("/api/users")])
        cb(self.shop, f"adm_cpw:live:{panel['id']}")
        self.assertIn("اعتبار", self.tg.messages[-1][1])
        # Nothing created before explicit confirm.
        self.assertEqual(len([c for c in self.api.calls
                              if c[0] == "POST" and
                              c[1].endswith("/api/users")]),
                         creates_before)
        cb(self.shop, f"adm_cpw:live_confirm:{panel['id']}")
        self.assertIn("ساخته شد", all_text(self.tg))
        self.assertEqual(self.api.users, {})  # test config deleted

    def test_cancel_and_back(self):
        cb(self.shop, "adm_cpw:start")
        self.assertTrue(any(c.startswith("adm_cpw:preset:")
                            for c in last_callbacks(self.tg)))
        cb(self.shop, "adm_cpw:preset:guard")
        self.assertIn("adm_cpw:goto:preset", last_callbacks(self.tg))
        cb(self.shop, "adm_cpw:cancel")
        self.assertIsNone(custom_panel_row(self.shop))
        user = self.shop.db.one("SELECT state FROM users WHERE tg_id=?",
                                (ADMIN,))
        self.assertEqual(user["state"], "")

    def test_panels_list_has_custom_entry(self):
        cb(self.shop, "adm_panels")
        callbacks = last_callbacks(self.tg)
        self.assertIn("adm_cpw:start", callbacks)
        self.assertIn("adm_cpw:import", callbacks)
        labels = [b.get("text", "") for row in
                  self.tg.messages[-1][2]["inline_keyboard"] for b in row]
        self.assertIn("➕ پنل سفارشی (API دلخواه)", labels)

    def test_old_add_flow_redirects_custom_to_wizard(self):
        cb(self.shop, "adm_panel_add")
        text(self.shop, "پنل قدیمی")
        text(self.shop, "custom")
        self.assertIn("ویزارد", all_text(self.tg))
        user = self.shop.db.one("SELECT state FROM users WHERE tg_id=?",
                                (ADMIN,))
        self.assertEqual(user["state"], "adm_cpw")


if __name__ == "__main__":
    unittest.main()
