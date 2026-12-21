import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from panels import PanelConfig, PanelError, make_driver
from tests.test_pasarguard_token_fallback_366 import SeqRecorder

GB = 1024 ** 3


def cfg():
    return PanelConfig(type="pasarguard", name="t",
                       base_url="https://panel.example.com:8000",
                       cred_ref="TEST", allow_lan=True,
                       options={"group_ids": [1]})


class TestPasarGuardCompat(unittest.TestCase):
    def setUp(self):
        os.environ.update({
            "PANEL_TEST_USERNAME": " admin ",
            "PANEL_TEST_PASSWORD": " secret ",
            "PANEL_TEST_TOKEN": "",
            "PANEL_TEST_API_KEY": "",
        })

    def test_json_login_on_plural_endpoint(self):
        rec = SeqRecorder({
            ("POST", "/api/admin/token"): [(404, {}, {}), (405, {}, {})],
            ("POST", "/api/admins/token"): [(422, {}, {}),
                                            (200, {"access_token": "jwt"}, {})],
            ("GET", "/api/admin"): (404, {}, {}),
            ("GET", "/api/admin/me"): (200, {"username": "admin"}, {}),
            ("GET", "/api/groups"): (200, [{"id": 1, "name": "Default"}], {}),
        })
        d = make_driver(cfg(), rec)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        json_login = [c for c in rec.calls
                      if c[1].endswith("/api/admins/token") and c[3]][0]
        self.assertEqual(json_login[3]["username"], "admin")
        self.assertEqual(json_login[3]["password"], "secret")

    def test_wrong_credentials_stop_immediately(self):
        rec = SeqRecorder({
            ("POST", "/api/admin/token"): (401, {"detail": "no"}, {}),
        })
        d = make_driver(cfg(), rec)
        ok, _ = d.test_connection()
        self.assertFalse(ok)
        self.assertEqual(len(rec.calls), 1)

    def test_create_falls_back_to_plural_users(self):
        rec = SeqRecorder({
            ("POST", "/api/admin/token"): (200, {"token": "jwt"}, {}),
            ("POST", "/api/user"): (404, {}, {}),
            ("POST", "/api/users"): (201, {
                "username": "u1", "subscription_url": "/sub/x",
                "used_traffic": 0, "data_limit": GB,
                "expire": 1893456000, "status": "active"}, {}),
        })
        d = make_driver(cfg(), rec)
        info = d.create_service("u1", 1, 30)
        self.assertIn("/sub/x", info.sub_url)


if __name__ == "__main__":
    unittest.main()
