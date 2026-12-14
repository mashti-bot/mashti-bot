"""Redox Seller API driver tests — mocked transport only.

No network: every driver is built with allow_lan=True (skips the DNS
SSRF check) and an injected Recorder transport, so nothing here can
reach su.randomatic.ir.
"""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import panels
from panels import PanelConfig, PanelError, RedoxDriver, make_driver

GB = 1024 ** 3
DAY = 86400
BASE = "https://su.randomatic.ir/api/v1"
EXPIRE = 1893456000  # 2030-01-01


class Recorder:
    """Mock transport. Route replies may be a single tuple or a list
    of tuples consumed in order (for state-changing sequences)."""
    def __init__(self, routes):
        self.routes = {k: (list(v) if isinstance(v, list) else [v])
                       for k, v in routes.items()}
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
        self.calls.append((method, url, headers or {}, json_body, form_body))
        for (m, suffix), replies in self.routes.items():
            if m == method and url.endswith(suffix):
                return replies.pop(0) if len(replies) > 1 else replies[0]
        return 404, {"error": "not_found", "message": "no route"}, {}

    def bodies(self, method, suffix):
        return [c[3] for c in self.calls
                if c[0] == method and c[1].endswith(suffix)]


def cfg(**kw):
    kw.setdefault("base_url", BASE)
    kw.setdefault("cred_ref", "TEST")
    return PanelConfig(type="redox", name="redox",
                       allow_lan=True, **kw)


def config_body(**over):
    body = {"id": "cfg1", "label": "mb_1_abc123", "status": "active",
            "proto": "both", "limitGb": 10.0, "usedGb": 0.0,
            "remainingGb": 10.0, "expiresAt": "2030-01-01T00:00:00Z",
            "subUrl": "https://su.randomatic.ir/api/sub/cfg1"}
    body.update(over)
    return body


class RedoxCase(unittest.TestCase):
    def setUp(self):
        os.environ["PANEL_TEST_TOKEN"] = "sk_live_test_fake"
        os.environ.pop("PANEL_TEST_API_KEY", None)


class TestCreate(RedoxCase):
    def test_create_mapping_and_request(self):
        rec = Recorder({("POST", "/configs"): (201, config_body(
            trafficLimitBytes=10 * GB), {})})
        d = make_driver(cfg(), rec)
        info = d.create_service("mb_1_abc123", 10, 30, note="order 7")
        body = rec.bodies("POST", "/configs")[0]
        self.assertEqual(body, {"gb": 10.0, "proto": "both",
                                "expiryDays": 30, "note": "order 7",
                                "label": "mb_1_abc123"})
        self.assertEqual(rec.calls[0][1], BASE + "/configs")
        self.assertEqual(rec.calls[0][2]["Authorization"],
                         "Bearer sk_live_test_fake")
        self.assertEqual(info.external_id, "cfg1")
        self.assertEqual(info.sub_url, "https://su.randomatic.ir/api/sub/cfg1")
        self.assertEqual(info.limit_bytes, 10 * GB)
        self.assertEqual(info.expire_ts, EXPIRE)
        self.assertEqual(info.status, "active")

    def test_create_no_expiry_and_label_rules(self):
        rec = Recorder({("POST", "/configs"): (201, config_body(), {})})
        d = make_driver(cfg(options={"proto": "xray", "device_limit": 9}), rec)
        long_name = "mb_123456789_" + "x" * 60
        d.create_service(long_name, 0.5, 0)
        body = rec.bodies("POST", "/configs")[0]
        self.assertTrue(body["noExpiry"])
        self.assertNotIn("expiryDays", body)
        self.assertEqual(body["proto"], "xray")
        self.assertEqual(body["deviceLimit"], 5)  # clamped to API max
        self.assertLessEqual(len(body["label"]), 40)
        self.assertEqual(RedoxDriver.make_label("a b/c", 1), "a_b_c")
        self.assertEqual(RedoxDriver.make_label("x" * 50, 2),
                         "x" * 38 + "_2")

    def test_label_duplicate_retries_with_suffix(self):
        rec = Recorder({("POST", "/configs"): [
            (409, {"error": "label_duplicate",
                   "message": "label already used"}, {}),
            (201, config_body(label="mb_1_abc123_2"), {}),
        ]})
        d = make_driver(cfg(), rec)
        info = d.create_service("mb_1_abc123", 10, 30)
        labels = [b["label"] for b in rec.bodies("POST", "/configs")]
        self.assertEqual(labels, ["mb_1_abc123", "mb_1_abc123_2"])
        self.assertEqual(info.username, "mb_1_abc123_2")

    def test_label_duplicate_exhausted_is_distinguishable(self):
        rec = Recorder({("POST", "/configs"): (
            409, {"error": "label_duplicate",
                  "message": "label already used"}, {})})
        d = make_driver(cfg(), rec)
        with self.assertRaises(PanelError) as cm:
            d.create_service("mb_1_abc123", 10, 30)
        self.assertIn("label_duplicate", str(cm.exception))
        self.assertIn("409", str(cm.exception))
        self.assertEqual(len(rec.bodies("POST", "/configs")), 5)

    def test_create_rejects_zero_gb_and_missing_key(self):
        d = make_driver(cfg(), Recorder({}))
        with self.assertRaises(PanelError):
            d.create_service("mb_1", 0, 30)
        os.environ["PANEL_TEST_TOKEN"] = ""
        with self.assertRaises(PanelError) as cm:
            d.create_service("mb_1", 1, 30)
        self.assertIn("PANEL_TEST_TOKEN", str(cm.exception))


class TestGet(RedoxCase):
    def test_get_usage_gb_to_bytes_and_expiry_alias(self):
        body = config_body(usedGb=2.5, limitGb=10.0)
        del body["expiresAt"]
        body["expiry"] = "2030-01-01T00:00:00Z"
        rec = Recorder({("GET", "/configs/cfg1"): (200, body, {})})
        info = make_driver(cfg(), rec).get_service("mb_1_abc123", "cfg1")
        self.assertEqual(info.used_bytes, round(2.5 * GB))
        self.assertEqual(info.limit_bytes, 10 * GB)
        self.assertEqual(info.expire_ts, EXPIRE)

    def test_get_404_is_none(self):
        rec = Recorder({("GET", "/configs/nope"): (
            404, {"error": "not_found", "message": "gone"}, {})})
        self.assertIsNone(make_driver(cfg(), rec).get_service("u", "nope"))

    def test_get_by_username_searches_label_exactly(self):
        rec = Recorder({
            ("GET", "limit=50"): (200, {"items": [
                {"id": "other", "label": "mb_1_abc123_extra"},
                {"id": "cfg1", "label": "mb_1_abc123"}]}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(usedGb=1.0), {}),
        })
        info = make_driver(cfg(), rec).get_service("mb_1_abc123")
        self.assertEqual(info.external_id, "cfg1")
        self.assertEqual(info.used_bytes, GB)
        self.assertIn("q=mb_1_abc123", rec.calls[0][1])

    def test_get_by_username_no_match_is_none_auth_error_raises(self):
        rec = Recorder({("GET", "limit=50"): (200, {"items": []}, {})})
        self.assertIsNone(make_driver(cfg(), rec).get_service("mb_9"))
        rec = Recorder({("GET", "limit=50"): (
            401, {"error": "invalid_key", "message": "bad key"}, {})})
        with self.assertRaises(PanelError) as cm:
            make_driver(cfg(), rec).get_service("mb_9")
        self.assertIn("invalid_key", str(cm.exception))

    def test_paused_status_maps_to_disabled(self):
        rec = Recorder({("GET", "/configs/cfg1"): (
            200, config_body(status="paused"), {})})
        info = make_driver(cfg(), rec).get_service("u", "cfg1")
        self.assertEqual(info.status, "disabled")


class TestModify(RedoxCase):
    def test_extend_delta_gb_and_days(self):
        rec = Recorder({
            ("GET", "/configs/cfg1"): [
                (200, config_body(), {}),
                (200, config_body(limitGb=15.0,
                                  expiresAt="2030-01-31T00:00:00Z"), {}),
            ],
            ("POST", "/configs/cfg1/extend"): (200, {
                "id": "cfg1", "trafficLimitBytes": 15 * GB,
                "limitGb": 15.0, "expiresAt": "2030-01-31T00:00:00Z",
                "creditGbLeft": 245.0}, {}),
        })
        d = make_driver(cfg(), rec)
        info = d.modify_service("mb_1_abc123", "cfg1",
                                data_limit_bytes=15 * GB,
                                expire_ts=EXPIRE + 30 * DAY, enable=True)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"),
                         [{"gb": 5.0, "days": 30}])
        self.assertEqual(info.limit_bytes, 15 * GB)
        self.assertEqual(info.expire_ts, EXPIRE + 30 * DAY)
        self.assertEqual(info.sub_url,
                         "https://su.randomatic.ir/api/sub/cfg1")

    def test_extend_fractional_delta_ceils_to_centi_gb(self):
        rec = Recorder({
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("POST", "/configs/cfg1/extend"): (200, {"id": "cfg1"}, {}),
        })
        d = make_driver(cfg(), rec)
        d.modify_service("u", "cfg1",
                         data_limit_bytes=10 * GB + 1024 * 1024,
                         expire_ts=EXPIRE, enable=True)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"),
                         [{"gb": 0.01}])

    def test_shrink_volume_or_expiry_raises_without_mutating(self):
        rec = Recorder({("GET", "/configs/cfg1"): (200, config_body(), {})})
        d = make_driver(cfg(), rec)
        with self.assertRaises(PanelError) as cm:
            d.modify_service("u", "cfg1", data_limit_bytes=5 * GB)
        self.assertIn("shrink", str(cm.exception))
        with self.assertRaises(PanelError):
            d.modify_service("u", "cfg1", expire_ts=EXPIRE - 10 * DAY)
        self.assertEqual([c for c in rec.calls if c[0] == "POST"], [])

    def test_pause_and_resume(self):
        rec = Recorder({
            ("GET", "/configs/cfg1"): [
                (200, config_body(), {}),
                (200, config_body(status="paused"), {}),
                (200, config_body(status="paused"), {}),
                (200, config_body(), {}),
            ],
            ("POST", "/configs/cfg1/pause"): (200, {"ok": True}, {}),
            ("POST", "/configs/cfg1/resume"): (200, {"ok": True}, {}),
        })
        d = make_driver(cfg(), rec)
        info = d.modify_service("u", "cfg1", enable=False)
        self.assertEqual(info.status, "disabled")
        info = d.modify_service("u", "cfg1", enable=True)
        self.assertEqual(info.status, "active")
        posts = [c[1].rsplit("/", 1)[-1] for c in rec.calls if c[0] == "POST"]
        self.assertEqual(posts, ["pause", "resume"])

    def test_no_change_makes_no_mutation_calls(self):
        rec = Recorder({("GET", "/configs/cfg1"): (200, config_body(), {})})
        info = make_driver(cfg(), rec).modify_service(
            "u", "cfg1", data_limit_bytes=10 * GB, expire_ts=EXPIRE,
            enable=True)
        self.assertEqual(info.limit_bytes, 10 * GB)
        self.assertEqual([c for c in rec.calls if c[0] == "POST"], [])


class TestDeleteResetRotate(RedoxCase):
    def test_delete_and_404_idempotent(self):
        rec = Recorder({("DELETE", "/configs/cfg1"): (
            200, {"ok": True, "refundedGb": 7.5, "creditGb": 267.5}, {})})
        self.assertTrue(make_driver(cfg(), rec).delete_service("u", "cfg1"))
        rec = Recorder({("DELETE", "/configs/gone"): (
            404, {"error": "not_found"}, {})})
        self.assertTrue(make_driver(cfg(), rec).delete_service("u", "gone"))

    def test_reset_usage(self):
        rec = Recorder({
            ("GET", "/configs/cfg1/reset-traffic/quote"): (200, {
                "id": "cfg1", "mode": "reset", "billing": "prepaid",
                "costGb": 9.0, "allowed": True}, {}),
            ("GET", "/configs/cfg1"): [
                (200, config_body(usedGb=9.0), {}),
                (200, config_body(usedGb=0.0), {}),
            ],
            ("POST", "/configs/cfg1/reset-traffic"): (200, {"ok": True}, {}),
        })
        info = make_driver(cfg(), rec).reset_usage("u", "cfg1")
        self.assertEqual(info.used_bytes, 0)
        # quote is fetched before the mutating POST
        methods = [(c[0], c[1].rsplit("/", 1)[-1]) for c in rec.calls]
        self.assertLess(methods.index(("GET", "quote")),
                        methods.index(("POST", "reset-traffic")))

    def test_rotate_link_changes_external_id(self):
        rec = Recorder({
            ("GET", "/configs/cfg1"): (200, config_body(usedGb=3.0), {}),
            ("POST", "/configs/cfg1/rotate-link"): (200, {
                "id": "cfg2",
                "subUrl": "https://su.randomatic.ir/api/sub/cfg2"}, {}),
        })
        info = make_driver(cfg(), rec).revoke_sub_url("u", "cfg1")
        self.assertEqual(info.external_id, "cfg2")
        self.assertEqual(info.sub_url, "https://su.randomatic.ir/api/sub/cfg2")
        self.assertEqual(info.used_bytes, 3 * GB)   # preserved
        self.assertEqual(info.limit_bytes, 10 * GB)  # preserved


class TestConnectionAndRegistration(RedoxCase):
    def test_test_connection_ok_and_unauthorized(self):
        rec = Recorder({("GET", "/me"): (200, {
            "sellerId": 1, "displayName": "Taha", "isSeller": True,
            "shopName": "GOLDEN NET", "creditGb": 260.0}, {})})
        ok, msg = make_driver(cfg(), rec).test_connection()
        self.assertTrue(ok)
        self.assertIn("GOLDEN NET", msg)
        self.assertIn("260", msg)
        rec = Recorder({("GET", "/me"): (
            401, {"error": "invalid_key", "message": "bad key"}, {})})
        ok, msg = make_driver(cfg(), rec).test_connection()
        self.assertFalse(ok)
        self.assertIn("invalid_key", msg)

    def test_registered_and_base_normalization(self):
        self.assertIn("redox", panels.PANEL_TYPES)
        d = make_driver(cfg(base_url=""), Recorder({}))
        self.assertIsInstance(d, RedoxDriver)
        self.assertEqual(d.base, BASE)
        d = make_driver(cfg(base_url="https://redox.covsl.shop"), Recorder({}))
        self.assertEqual(d.base, BASE)
        d = make_driver(cfg(base_url="https://su.randomatic.ir"), Recorder({}))
        self.assertEqual(d.base, BASE)

    def test_main_cred_ref_never_uses_pasarguard_token(self):
        os.environ["PASARGUARD_API_TOKEN"] = "pasarguard-secret"
        os.environ.pop("PANEL_REDOX_TOKEN", None)
        os.environ.pop("PANEL_REDOX_API_KEY", None)
        rec = Recorder({("GET", "/me"): (200, {"shopName": "x"}, {})})
        d = make_driver(cfg(cred_ref="MAIN"), rec)
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("PANEL_REDOX_TOKEN", msg)
        self.assertEqual(rec.calls, [])  # nothing sent anywhere
        os.environ["PANEL_REDOX_TOKEN"] = "sk_live_env_fake"
        try:
            ok, _ = d.test_connection()
            self.assertTrue(ok)
            self.assertEqual(rec.calls[-1][2]["Authorization"],
                             "Bearer sk_live_env_fake")
        finally:
            os.environ.pop("PANEL_REDOX_TOKEN", None)
            os.environ.pop("PASARGUARD_API_TOKEN", None)

    def test_unauthorized_create_surfaces_server_message(self):
        rec = Recorder({("POST", "/configs"): (
            403, {"error": "not_a_seller",
                  "message": "account is not a seller"}, {})})
        with self.assertRaises(PanelError) as cm:
            make_driver(cfg(), rec).create_service("mb_1", 1, 30)
        self.assertIn("not_a_seller", str(cm.exception))
        self.assertIn("account is not a seller", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
