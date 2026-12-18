import os
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from panels import PanelConfig, make_driver


class SeqRecorder:
    """Routes by (method, path-suffix); list replies are consumed in order."""
    def __init__(self, routes):
        self.routes = {k: list(v) if isinstance(v, list) else [v]
                       for k, v in routes.items()}
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body, form_body))
        for (m, suffix), replies in self.routes.items():
            if m == method and url.endswith(suffix):
                return replies.pop(0) if len(replies) > 1 else replies[0]
        return 404, {"detail": "not found"}, {}


def cfg(**kw):
    return PanelConfig(type="pasarguard", name="t",
                       base_url="https://subs.example.ir",
                       cred_ref="TEST", allow_lan=True, **kw)


class TestStaleTokenFallback(unittest.TestCase):
    def setUp(self):
        os.environ.update({
            "PANEL_TEST_USERNAME": "admin",
            "PANEL_TEST_PASSWORD": "secret",
            "PANEL_TEST_TOKEN": "stale-token",
            "PANEL_TEST_API_KEY": "",
        })

    def test_403_with_saved_token_falls_back_to_login(self):
        rec = SeqRecorder({
            ("GET", "/api/admin"): [
                (403, {"detail": "Forbidden"}, {}),
                (200, {"username": "admin"}, {})],
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/groups"): (200, [{"id": 1, "name": "Default"}], {}),
        })
        d = make_driver(cfg(), rec)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        login = [c for c in rec.calls if c[1].endswith("/api/admin/token")]
        self.assertEqual(len(login), 1)
        self.assertEqual(login[0][4]["username"], "admin")
        admin_calls = [c for c in rec.calls if c[1].endswith("/api/admin")]
        self.assertEqual(admin_calls[0][2]["Authorization"],
                         "Bearer stale-token")
        self.assertEqual(admin_calls[1][2]["Authorization"], "Bearer jwt")

    def test_401_with_saved_pg_key_falls_back_to_login(self):
        os.environ["PANEL_TEST_TOKEN"] = "pg_key_deadbeef"
        rec = SeqRecorder({
            ("GET", "/api/admin"): [
                (401, {"detail": "Unauthorized"}, {}),
                (200, {"username": "admin"}, {})],
            ("POST", "/api/admin/token"): (200, {"access_token": "jwt"}, {}),
            ("GET", "/api/groups"): (200, [{"id": 1, "name": "Default"}], {}),
        })
        d = make_driver(cfg(), rec)
        ok, msg = d.test_connection()
        self.assertTrue(ok, msg)
        admin_calls = [c for c in rec.calls if c[1].endswith("/api/admin")]
        self.assertEqual(admin_calls[0][2]["X-Api-Key"], "pg_key_deadbeef")
        self.assertEqual(admin_calls[1][2]["Authorization"], "Bearer jwt")

    def test_403_without_password_keeps_error(self):
        os.environ["PANEL_TEST_PASSWORD"] = ""
        rec = SeqRecorder({
            ("GET", "/api/admin"): (403, {"detail": "Forbidden"}, {}),
        })
        d = make_driver(cfg(), rec)
        ok, _msg = d.test_connection()
        self.assertFalse(ok)
        self.assertFalse(
            [c for c in rec.calls if c[1].endswith("/api/admin/token")])


if __name__ == "__main__":
    unittest.main()
