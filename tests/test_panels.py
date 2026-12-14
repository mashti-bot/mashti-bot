import json
import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import panels
from panels import PanelConfig, PanelError, make_driver, validate_recipe

GB = 1024 ** 3


class Recorder:
    """Mock transport: routes by (method, path-suffix) to canned replies."""
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body, form_body))
        for (m, suffix), reply in self.routes.items():
            if m == method and url.endswith(suffix):
                return reply
        return 404, {"detail": "not found"}, {}


def cfg(ptype, **kw):
    base = kw.pop("base_url", "https://panel.example.com")
    return PanelConfig(type=ptype, name="t", base_url=base,
                       cred_ref="TEST", allow_lan=True, **kw)


class EnvMixin:
    def setUp(self):
        os.environ.update({
            "PANEL_TEST_USERNAME": "admin", "PANEL_TEST_PASSWORD": "secret",
            "PANEL_TEST_TOKEN": "tok123", "PANEL_TEST_API_KEY": "key123",
        })


class TestPasarGuard(EnvMixin, unittest.TestCase):
    def test_create_get_modify(self):
        rec = Recorder({
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("POST", "/api/user"): (201, {
                "username": "gn_1_x", "subscription_url": "/sub/abc",
                "used_traffic": 0, "data_limit": 10 * GB,
                "expire": 1893456000, "status": "active"}, {}),
            ("GET", "/api/user/gn_1_x"): (200, {
                "username": "gn_1_x", "subscription_url": "https://panel.example.com/sub/abc",
                "used_traffic": GB, "data_limit": 10 * GB,
                "expire": 1893456000, "status": "active"}, {}),
            ("PUT", "/api/user/gn_1_x"): (200, {
                "username": "gn_1_x", "subscription_url": "/sub/abc",
                "used_traffic": GB, "data_limit": 20 * GB,
                "expire": 1896048000, "status": "active"}, {}),
        })
        # token env present -> no auth call; clear it to exercise login
        os.environ["PANEL_TEST_TOKEN"] = ""
        d = make_driver(cfg("pasarguard", options={"group_ids": [2]}), rec)
        info = d.create_service("gn_1_x", 10, 30)
        self.assertEqual(info.sub_url, "https://panel.example.com/sub/abc")
        create_call = [c for c in rec.calls if c[0] == "POST" and c[1].endswith("/api/user")][0]
        self.assertEqual(create_call[3]["group_ids"], [2])
        self.assertEqual(create_call[3]["data_limit"], 10 * GB)
        self.assertEqual(d.get_service("gn_1_x").used_bytes, GB)
        self.assertEqual(d.modify_service("gn_1_x", data_limit_bytes=20 * GB).limit_bytes,
                         20 * GB)

    def test_missing_group_ids_errors_clearly(self):
        os.environ.pop("PASARGUARD_GROUP_IDS", None)
        rec = Recorder({("GET", "/api/groups"): (404, {}, {}),
                        ("GET", "/api/group"): (404, {}, {})})
        d = make_driver(cfg("pasarguard"), rec)
        with self.assertRaises(PanelError):
            d.create_service("x", 1, 1)


class TestMarzbanFamily(EnvMixin, unittest.TestCase):
    def test_marzban_create(self):
        rec = Recorder({("POST", "/api/user"): (200, {
            "username": "u1", "subscription_url": "https://panel.example.com/sub/t",
            "used_traffic": 0, "data_limit": 5 * GB, "expire": 1893456000,
            "status": "active"}, {})})
        d = make_driver(cfg("marzban", options={"proxies": {"vless": {}}}), rec)
        info = d.create_service("u1", 5, 30)
        self.assertIn("/sub/t", info.sub_url)
        self.assertEqual(rec.calls[0][3]["proxies"], {"vless": {}})

    def test_marzneshin_create(self):
        rec = Recorder({("POST", "/api/users"): (201, {
            "username": "u1", "subscription_url": "/sub/t", "used_traffic": 0,
            "data_limit": 5 * GB, "expire_date": "2030-01-01T00:00:00Z",
            "enabled": True}, {})})
        d = make_driver(cfg("marzneshin", options={"service_ids": [1, 2]}), rec)
        info = d.create_service("u1", 5, 30)
        self.assertEqual(rec.calls[0][3]["service_ids"], [1, 2])
        self.assertEqual(rec.calls[0][3]["expire_strategy"], "fixed_date")
        self.assertIsNotNone(info.expire_ts)


class TestXui(EnvMixin, unittest.TestCase):
    def test_add_and_get_client(self):
        rec = Recorder({
            ("POST", "/panel/api/inbounds/addClient"): (200, {"success": True}, {}),
            ("GET", "/panel/api/inbounds/getClientTraffics/gn_1"): (200, {
                "success": True, "obj": {"email": "gn_1", "up": 100, "down": 200,
                                         "total": 10 * GB, "expiryTime": 1893456000000,
                                         "enable": True}}, {}),
        })
        d = make_driver(cfg("3x-ui", options={"inbound_ids": [3]}), rec)
        info = d.create_service("gn_1", 10, 30)
        settings = json.loads(rec.calls[0][3]["settings"])
        self.assertEqual(settings["clients"][0]["totalGB"], 10 * GB)
        self.assertEqual(settings["clients"][0]["subId"], "gn_1")
        got = d.get_service("gn_1", info.external_id)
        self.assertEqual(got.used_bytes, 300)
        self.assertEqual(got.expire_ts, 1893456000)


class TestHiddify(EnvMixin, unittest.TestCase):
    def test_create(self):
        rec = Recorder({("POST", "/api/v2/admin/user/"): (201, {
            "uuid": "u-uuid", "name": "gn_1", "current_usage_GB": 0,
            "usage_limit_GB": 30, "package_days": 30}, {})})
        d = make_driver(cfg("hiddify", base_url="https://panel.example.com/ADMINPATH",
                            options={"client_base_url": "https://panel.example.com/CLIENT"}),
                        rec)
        info = d.create_service("gn_1", 30, 30)
        self.assertEqual(rec.calls[0][3]["usage_limit_GB"], 30.0)
        self.assertEqual(rec.calls[0][2]["Hiddify-API-Key"], "key123")
        self.assertEqual(info.sub_url, "https://panel.example.com/CLIENT/u-uuid/")


class TestRemnawave(EnvMixin, unittest.TestCase):
    def test_create(self):
        rec = Recorder({("POST", "/api/users"): (201, {"response": {
            "uuid": "r-uuid", "username": "gn_1", "status": "ACTIVE",
            "usedTrafficBytes": 0, "trafficLimitBytes": 10 * GB,
            "expireAt": "2030-01-01T00:00:00.000Z",
            "subscriptionUrl": "https://panel.example.com/sub/x"}}, {})})
        d = make_driver(cfg("remnawave", options={"squad_uuids": ["sq1"]}), rec)
        info = d.create_service("gn_1", 10, 30)
        self.assertEqual(rec.calls[0][3]["activeInternalSquads"], ["sq1"])
        self.assertEqual(info.external_id, "r-uuid")
        self.assertEqual(info.limit_bytes, 10 * GB)


RECIPE = {
    "base_url": "https://panel.example.com",
    "auth": {"type": "bearer", "secret_ref": "TOKEN"},
    "endpoints": {
        "create": {"method": "POST", "path": "/api/users",
                   "body": {"username": "{username}",
                            "data_limit": "{data_limit_bytes}",
                            "expire": "{expire_ts}"}},
        "get": {"method": "GET", "path": "/api/users/{username}"},
        "modify": {"method": "PUT", "path": "/api/users/{username}",
                   "body": {"data_limit": "{data_limit_bytes}",
                            "expire": "{expire_ts}", "enabled": "{enable}"}},
        "test": {"method": "GET", "path": "/api/health"},
    },
    "response": {"subscription_url": "data.subscription_url",
                 "used_traffic": "data.used_traffic",
                 "data_limit": "data.data_limit",
                 "expire": "data.expire", "status": "data.status",
                 "external_id": "data.id"},
}


class TestCustomRecipe(EnvMixin, unittest.TestCase):
    def test_recipe_mapping(self):
        self.assertEqual(validate_recipe(RECIPE), [])
        rec = Recorder({
            ("POST", "/api/users"): (201, {"data": {
                "id": 7, "subscription_url": "/sub/z", "used_traffic": 5,
                "data_limit": 10 * GB, "expire": 1893456000,
                "status": "active"}}, {}),
            ("GET", "/api/health"): (200, {"ok": True}, {}),
        })
        d = make_driver(cfg("custom", recipe=RECIPE), rec)
        info = d.create_service("gn_1", 10, 30)
        self.assertEqual(rec.calls[0][3]["data_limit"], 10 * GB)  # native int
        self.assertEqual(info.external_id, "7")
        self.assertEqual(info.sub_url, "https://panel.example.com/sub/z")
        self.assertTrue(d.test_connection()[0])

    def test_invalid_recipe_rejected(self):
        self.assertTrue(validate_recipe({"base_url": "x"}))
        with self.assertRaises(PanelError):
            make_driver(cfg("custom", recipe={"base_url": "https://panel.example.com"}))

    def test_recipe_panel_types_need_recipe(self):
        for ptype in ("rebecca", "guard", "hmpanel", "nx-panel", "s-ui"):
            with self.assertRaises(PanelError):
                make_driver(cfg(ptype))
            d = make_driver(cfg(ptype, recipe=RECIPE),
                            Recorder({("GET", "/api/health"): (200, {}, {})}))
            self.assertTrue(d.test_connection()[0])

    def test_ssrf_guard(self):
        with self.assertRaises(PanelError):
            panels.assert_public_url("http://169.254.169.254/latest/meta-data")
        with self.assertRaises(PanelError):
            panels.assert_public_url("http://localhost:8000")
        panels.assert_public_url("http://localhost:8000", allow_lan=True)


if __name__ == "__main__":
    unittest.main()
