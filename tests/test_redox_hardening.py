"""Redox completeness/hardening tests — mocked transport only.

Covers the full Seller API surface the driver exposes: every proto/
channel combination, expiry variants, list wrappers/pagination,
extend variants, quote-first reset, revive, PUT setters, wallet/
credit guard, servers/stats, unlimited, proxies, top-ups, every
documented error code, non-JSON/timeout/malformed payloads.
No network: injected Recorder transport only.
"""
import os
import sys
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import panels
from panels import PanelConfig, PanelError, RedoxDriver, make_driver
from test_redox import Recorder, cfg, config_body, GB, DAY, EXPIRE


class HardeningCase(unittest.TestCase):
    def setUp(self):
        os.environ["PANEL_TEST_TOKEN"] = "sk_live_test_fake"
        os.environ.pop("PANEL_TEST_API_KEY", None)

    def driver(self, routes, **kw):
        rec = Recorder(routes)
        return make_driver(cfg(**kw), rec), rec


class TestCreateVariants(HardeningCase):
    def test_every_proto_and_channels_override(self):
        for proto in ("both", "xray", "wireguard", "openvpn", "dns"):
            d, rec = self.driver(
                {("POST", "/configs"): (201, config_body(), {})},
                options={"proto": proto})
            d.create_service("mb_1", 1, 30)
            self.assertEqual(rec.bodies("POST", "/configs")[0]["proto"],
                             proto)
        d, rec = self.driver(
            {("POST", "/configs"): (201, config_body(), {})},
            options={"channels": ["xray", "openvpn"], "dns": True,
                     "tg_proxy_visible": False, "expiry_hours": 5})
        d.create_service("mb_1", 1.5, 30)
        body = rec.bodies("POST", "/configs")[0]
        self.assertEqual(body["channels"], ["xray", "openvpn"])
        self.assertTrue(body["dns"])
        self.assertFalse(body["tgProxyVisible"])
        self.assertEqual(body["expiryHours"], 5)
        self.assertEqual(body["gb"], 1.5)  # fractional GB preserved

    def test_invalid_proto_channels_gb_days_rejected_before_call(self):
        for options, gb, days in (
                ({"proto": "l2tp"}, 1, 30),
                ({"channels": []}, 1, 30),
                ({"channels": ["xray", "pptp"]}, 1, 30),
                ({}, -1, 30), ({}, float("nan"), 30),
                ({}, float("inf"), 30), ({}, "abc", 30),
                ({}, 1, "x")):
            d, rec = self.driver({}, options=options)
            with self.assertRaises(PanelError):
                d.create_service("mb_1", gb, days)
            self.assertEqual(rec.calls, [])  # nothing sent

    def test_device_limit_clamped_low_and_note_truncated(self):
        d, rec = self.driver(
            {("POST", "/configs"): (201, config_body(), {})},
            options={"device_limit": -3})
        d.create_service("mb_1", 1, 30, note="x" * 900)
        body = rec.bodies("POST", "/configs")[0]
        self.assertEqual(body["deviceLimit"], 1)
        self.assertEqual(len(body["note"]), 500)

    def test_label_sanitization(self):
        self.assertEqual(RedoxDriver.make_label("  a@b#c d  "), "a_b_c_d")
        self.assertEqual(RedoxDriver.make_label(""), "mb_service")
        self.assertEqual(RedoxDriver.make_label("..."), "mb_service")
        self.assertLessEqual(len(RedoxDriver.make_label("y" * 100, 5)), 40)

    def test_malformed_success_recovers_by_id(self):
        d, rec = self.driver({
            ("POST", "/configs"): (201, {"id": "cfg1"}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
        })
        info = d.create_service("mb_1_abc123", 10, 30)
        self.assertEqual(info.sub_url,
                         "https://su.randomatic.ir/api/sub/cfg1")

    def test_malformed_success_recovers_by_label(self):
        d, rec = self.driver({
            ("POST", "/configs"): (201, {"ok": True}, {}),
            ("GET", "limit=50"): (200, {"configs": [
                {"id": "cfg1", "label": "mb_1_abc123"}]}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
        })
        info = d.create_service("mb_1_abc123", 10, 30)
        self.assertEqual(info.external_id, "cfg1")

    def test_malformed_success_unrecoverable_raises(self):
        d, _ = self.driver({
            ("POST", "/configs"): (201, {"ok": True}, {}),
            ("GET", "limit=50"): (200, {"items": []}, {}),
        })
        with self.assertRaises(PanelError) as cm:
            d.create_service("mb_1", 10, 30)
        self.assertIn("no id/subUrl", str(cm.exception))

    def test_non_json_success_raises(self):
        d, _ = self.driver({("POST", "/configs"): (201, "<html>ok", {})})
        with self.assertRaises(PanelError):
            d.create_service("mb_1", 10, 30)


class TestGetVariants(HardeningCase):
    def test_every_expiry_alias(self):
        for key in ("expiresAt", "expiry", "expireAt", "expires_at",
                    "expiryDate", "expire"):
            body = config_body()
            del body["expiresAt"]
            body[key] = "2030-01-01T00:00:00Z"
            d, _ = self.driver({("GET", "/configs/cfg1"): (200, body, {})})
            self.assertEqual(
                d.get_service("u", "cfg1").expire_ts, EXPIRE, key)

    def test_status_mapping(self):
        for raw, want in (("active", "active"), ("paused", "disabled"),
                          ("disabled", "disabled"), ("expired", "expired"),
                          ("finished", "expired"), ("limited", "limited"),
                          ("", "unknown")):
            d, _ = self.driver({("GET", "/configs/cfg1"): (
                200, config_body(status=raw), {})})
            self.assertEqual(d.get_service("u", "cfg1").status, want, raw)

    def test_remaining_derives_limit_and_bytes_preferred(self):
        body = config_body(usedGb=2.0, remainingGb=8.0)
        del body["limitGb"]
        d, _ = self.driver({("GET", "/configs/cfg1"): (200, body, {})})
        self.assertEqual(d.get_service("u", "cfg1").limit_bytes, 10 * GB)
        body = config_body(usedGb=2.0, limitGb=99.0,
                           trafficLimitBytes=10 * GB)
        d, _ = self.driver({("GET", "/configs/cfg1"): (200, body, {})})
        self.assertEqual(d.get_service("u", "cfg1").limit_bytes, 10 * GB)

    def test_malformed_numeric_fields_raise_panel_error(self):
        for over in ({"usedGb": "abc"}, {"limitGb": [1]},
                     {"trafficLimitBytes": "x"}, {"usedGb": True}):
            d, _ = self.driver({("GET", "/configs/cfg1"): (
                200, config_body(**over), {})})
            with self.assertRaises(PanelError, msg=str(over)):
                d.get_service("u", "cfg1")

    def test_list_wrappers_and_pagination(self):
        for wrapper in ("configs", "items", "data", "results"):
            payload = {wrapper: [config_body()],
                       "page": 2, "limit": 1, "total": 3, "hasMore": True}
            d, rec = self.driver({("GET", "q=mb"): (200, payload, {})})
            items, meta = d.list_configs(limit=1, page=2, q="mb")
            self.assertEqual(len(items), 1, wrapper)
            self.assertEqual(meta["total"], 3)
            self.assertIn("page=2", rec.calls[0][1])
            self.assertIn("q=mb", rec.calls[0][1])
        d, _ = self.driver({("GET", "page=1"): (
            200, [config_body()], {})})  # bare list
        items, meta = d.list_configs()
        self.assertEqual(len(items), 1)
        self.assertEqual(meta, {})

    def test_list_finished_and_links(self):
        d, rec = self.driver({
            ("GET", "skip=0"): (200, {"configs": [
                config_body(status="expired")], "total": 1}, {}),
            ("GET", "/configs/cfg1/links"): (200, {
                "id": "cfg1", "links": ["vless://x"]}, {}),
        })
        items, meta = d.list_finished(limit=9999)
        self.assertEqual(items[0].status, "expired")
        self.assertIn("limit=200", rec.calls[0][1])  # clamped
        self.assertEqual(d.config_links("cfg1")["links"], ["vless://x"])


class TestModifyVariants(HardeningCase):
    def _routes(self, current, fresh=None):
        return {
            ("GET", "/configs/cfg1"): [
                (200, current, {}),
                (200, fresh or current, {})],
            ("POST", "/configs/cfg1/extend"): (200, {"id": "cfg1"}, {}),
            ("PUT", "/configs/cfg1/expiry"): (200, {"ok": True}, {}),
        }

    def test_extend_gb_only_days_only_both(self):
        d, rec = self.driver(self._routes(config_body()))
        d.modify_service("u", "cfg1", data_limit_bytes=12 * GB,
                         expire_ts=EXPIRE)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"),
                         [{"gb": 2.0}])
        d, rec = self.driver(self._routes(config_body()))
        d.modify_service("u", "cfg1", data_limit_bytes=10 * GB,
                         expire_ts=EXPIRE + 7 * DAY)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"),
                         [{"days": 7}])

    def test_extend_expired_config_counts_from_now(self):
        past = int(time.time()) - 10 * DAY
        body = config_body(status="expired")
        body["expiresAt"] = time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(past))
        d, rec = self.driver(self._routes(body))
        target = int(time.time()) + 30 * DAY
        d.modify_service("u", "cfg1", expire_ts=target)
        days = rec.bodies("POST", "/configs/cfg1/extend")[0]["days"]
        self.assertIn(days, (29, 30, 31))

    def test_no_expiry_config_gets_finite_expiry_via_put(self):
        body = config_body()
        del body["expiresAt"]
        d, rec = self.driver(self._routes(body))
        target = int(time.time()) + 30 * DAY
        d.modify_service("u", "cfg1", expire_ts=target)
        puts = rec.bodies("PUT", "/configs/cfg1/expiry")
        self.assertEqual(len(puts), 1)
        self.assertIn(puts[0]["days"], (29, 30, 31))
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"), [])

    def test_direct_extend_validation(self):
        d, rec = self.driver(
            {("POST", "/configs/cfg1/extend"): (200, {"id": "cfg1"}, {})})
        with self.assertRaises(PanelError):
            d.extend_config("cfg1")
        self.assertEqual(rec.calls, [])
        d.extend_config("cfg1", gb=2.5, days=3)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/extend"),
                         [{"gb": 2.5, "days": 3}])


class TestResetReviveSetters(HardeningCase):
    def test_reset_refused_when_quote_disallows(self):
        d, rec = self.driver({
            ("GET", "/configs/cfg1/reset-traffic/quote"): (200, {
                "allowed": False, "reason": "insufficient credit"}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(usedGb=9.0), {}),
        })
        with self.assertRaises(PanelError) as cm:
            d.reset_usage("u", "cfg1")
        self.assertIn("insufficient credit", str(cm.exception))
        self.assertEqual([c for c in rec.calls if c[0] == "POST"], [])

    def test_reset_live_mode_quote(self):
        d, rec = self.driver({
            ("GET", "/configs/cfg1/reset-traffic/quote"): (200, {
                "allowed": True, "billing": "live",
                "chargedAsUsed": True, "costGb": 0}, {}),
            ("GET", "/configs/cfg1"): [
                (200, config_body(usedGb=9.0), {}),
                (200, config_body(usedGb=0.0), {})],
            ("POST", "/configs/cfg1/reset-traffic"): (200, {"ok": True}, {}),
        })
        self.assertEqual(d.reset_usage("u", "cfg1").used_bytes, 0)
        self.assertEqual(d.last_reset_quote["billing"], "live")

    def test_revive(self):
        d, rec = self.driver({("POST", "/configs/cfg1/revive"): (
            200, config_body(limitGb=20.0), {})})
        info = d.revive_config("cfg1", 20, days=30)
        self.assertEqual(rec.bodies("POST", "/configs/cfg1/revive"),
                         [{"gb": 20.0, "days": 30}])
        self.assertEqual(info.limit_bytes, 20 * GB)
        with self.assertRaises(PanelError):
            d.revive_config("cfg1", 0)

    def test_put_setters(self):
        routes = {(m, f"/configs/cfg1/{s}"): (200, {"ok": True}, {})
                  for m, s in (("PUT", "expiry"), ("PUT", "label"),
                               ("PUT", "note"), ("PUT", "device-limit"),
                               ("PUT", "tg-proxy"))}
        routes[("GET", "/configs/cfg1")] = (200, config_body(), {})
        d, rec = self.driver(routes)
        d.set_expiry("cfg1", days=10, hour=15)
        d.set_expiry("cfg1", no_expiry=True)
        d.set_label("cfg1", "new label!")
        d.set_note("cfg1", "n" * 900)
        d.set_device_limit("cfg1", 99)
        d.set_tg_proxy_visible("cfg1", None)
        self.assertEqual(rec.bodies("PUT", "/configs/cfg1/expiry"),
                         [{"days": 10, "hour": 15}, {"noExpiry": True}])
        self.assertEqual(rec.bodies("PUT", "/configs/cfg1/label"),
                         [{"label": "new_label"}])
        self.assertEqual(len(rec.bodies("PUT", "/configs/cfg1/note")[0]
                             ["note"]), 500)
        self.assertEqual(rec.bodies("PUT", "/configs/cfg1/device-limit"),
                         [{"limit": 5}])
        self.assertEqual(rec.bodies("PUT", "/configs/cfg1/tg-proxy"),
                         [{"visible": None}])
        with self.assertRaises(PanelError):
            d.set_expiry("cfg1", days=99999)
        with self.assertRaises(PanelError):
            d.set_expiry("cfg1", days=10, hour=24)

    def test_modify_devices_uses_put(self):
        d, rec = self.driver({
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("PUT", "/configs/cfg1/device-limit"): (200, {"ok": True}, {}),
        })
        d.modify_devices("u", "cfg1", devices=3)
        self.assertEqual(rec.bodies("PUT", "/configs/cfg1/device-limit"),
                         [{"limit": 3}])

    def test_delete_config_returns_refund(self):
        d, _ = self.driver({("DELETE", "/configs/cfg1"): (200, {
            "ok": True, "refundedGb": 7.5, "creditGb": 267.5}, {})})
        self.assertEqual(d.delete_config("cfg1")["refundedGb"], 7.5)
        d, _ = self.driver({("DELETE", "/configs/gone"): (
            404, {"error": "not_found"}, {})})
        self.assertTrue(d.delete_config("gone")["already_gone"])

    def test_rotate_wrapped_response(self):
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): (200, config_body(usedGb=1.0), {}),
            ("POST", "/configs/cfg1/rotate-link"): (200, {"config": {
                "id": "cfg2",
                "subUrl": "https://su.randomatic.ir/api/sub/cfg2"}}, {}),
        })
        info = d.revoke_sub_url("u", "cfg1")
        self.assertEqual(info.external_id, "cfg2")
        self.assertEqual(info.used_bytes, GB)


class TestWalletAccount(HardeningCase):
    WALLET_PREPAID = {"creditGb": 260.0, "creditBytes": 260 * GB,
                      "tomanPerGb": 4000,
                      "tier": {"effectiveTomanPerGb": 3600},
                      "billing": {"mode": "prepaid"}}
    WALLET_LIVE = {"creditGb": 5.0, "creditBytes": 5 * GB,
                   "tomanPerGb": 4000,
                   "billing": {"mode": "live",
                               "minCreateBytes": 256 * 1024 * 1024}}

    def test_wallet_helpers(self):
        d, _ = self.driver({("GET", "/wallet"): (
            200, self.WALLET_PREPAID, {})})
        self.assertEqual(d.billing_mode(), "prepaid")
        self.assertEqual(d.effective_toman_per_gb(), 3600)
        ok, _msg = d.check_credit(10)
        self.assertTrue(ok)
        ok, msg = d.check_credit(300)
        self.assertFalse(ok)
        self.assertIn("کافی نیست", msg)

    def test_check_credit_live_mode(self):
        d, _ = self.driver({("GET", "/wallet"): (200, self.WALLET_LIVE, {})})
        ok, _ = d.check_credit(100)  # pay-as-used: no upfront charge
        self.assertTrue(ok)
        broke = dict(self.WALLET_LIVE, creditBytes=0)
        d, _ = self.driver({("GET", "/wallet"): (200, broke, {})})
        ok, msg = d.check_credit(1)
        self.assertFalse(ok)
        self.assertIn("شارژ", msg)

    def test_servers_stats_ping_convert_quote(self):
        d, rec = self.driver({
            ("GET", "/servers"): (200, {"servers": [
                {"id": "n1", "name": "DE", "online": True},
                {"id": "dns", "type": "dns"}]}, {}),
            ("GET", "/stats"): (200, {"configsActive": 3}, {}),
            ("GET", "/ping"): (200, {"ok": True, "api": "v1"}, {}),
            ("GET", "amount=70"): (200, {
                "success": True, "toAmount": 2}, {}),
        })
        self.assertEqual(len(d.servers()), 2)
        self.assertEqual(d.stats()["configsActive"], 3)
        self.assertTrue(d.ping()["ok"])
        self.assertEqual(
            d.wallet_convert_quote("config_to_unlimited", 70)["toAmount"], 2)
        self.assertIn("direction=config_to_unlimited", rec.calls[-1][1])

    def test_test_connection_includes_wallet_detail(self):
        d, _ = self.driver({
            ("GET", "/me"): (200, {"shopName": "GOLDEN NET",
                                   "creditGb": 260.0}, {}),
            ("GET", "/wallet"): (200, self.WALLET_LIVE, {}),
        })
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("GOLDEN NET", msg)
        self.assertIn("260", msg)
        self.assertIn("به‌ازای مصرف", msg)

    def test_test_connection_wallet_failure_still_ok(self):
        d, _ = self.driver({
            ("GET", "/me"): (200, {"shopName": "GOLDEN NET",
                                   "creditGb": 260.0}, {}),
            ("GET", "/wallet"): (500, {"error": "server_error"}, {}),
        })
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("GOLDEN NET", msg)


class TestUnlimited(HardeningCase):
    def test_unlimited_lifecycle(self):
        body = {"id": "u1", "label": "mb_1", "unlimited": True,
                "devices": 2, "status": "active",
                "expiresAt": "2030-01-01T00:00:00Z",
                "subUrl": "https://su.randomatic.ir/api/sub/u1"}
        d, rec = self.driver({
            ("GET", "/unlimited/status"): (200, {
                "enabled": True, "options": [{"devices": 1}]}, {}),
            ("GET", "units=10"): (200, {
                "units": 10, "tomanTotal": 1330000}, {}),
            ("POST", "/unlimited"): (201, body, {}),
            ("GET", "/unlimited/u1"): (200, body, {}),
            ("GET", "/unlimited"): (200, {"configs": [body]}, {}),
            ("POST", "/unlimited/u1/pause"): (200, {"ok": True}, {}),
            ("POST", "/unlimited/u1/resume"): (200, {"ok": True}, {}),
            ("POST", "/unlimited/u1/rotate-link"): (200, {
                "id": "u2",
                "subUrl": "https://su.randomatic.ir/api/sub/u2"}, {}),
            ("DELETE", "/unlimited/u1"): (200, {
                "ok": True, "unitsRefunded": 0.7}, {}),
        })
        self.assertTrue(d.unlimited_status()["enabled"])
        self.assertEqual(d.unlimited_units_quote(10)["tomanTotal"], 1330000)
        info = d.create_unlimited("mb_1", devices=2, days=30)
        self.assertEqual(rec.bodies("POST", "/unlimited"),
                         [{"label": "mb_1", "devices": 2, "days": 30}])
        self.assertEqual(info.limit_bytes, 0)
        self.assertEqual(d.get_unlimited("u1").external_id, "u1")
        self.assertEqual(len(d.list_unlimited()), 1)
        d.pause_unlimited("u1")
        d.resume_unlimited("u1")
        self.assertEqual(d.rotate_unlimited("u1").external_id, "u2")
        self.assertEqual(d.delete_unlimited("u1")["unitsRefunded"], 0.7)

    def test_unlimited_404_and_malformed(self):
        d, _ = self.driver({("GET", "/unlimited/no"): (
            404, {"error": "not_found"}, {})})
        self.assertIsNone(d.get_unlimited("no"))
        d, _ = self.driver({("POST", "/unlimited"): (201, {"ok": True}, {})})
        with self.assertRaises(PanelError):
            d.create_unlimited("mb_1")


class TestProxies(HardeningCase):
    def test_proxy_lifecycle(self):
        d, rec = self.driver({
            ("GET", "/proxy/wallet"): (200, {
                "proxyGb": 260.0, "pricePerGbToman": 4000,
                "endpoint": {"host": "1.2.3.4", "port": 443}}, {}),
            ("POST", "/proxies"): (201, {
                "id": "p1", "label": "mb_1", "status": "active",
                "link": "https://t.me/socks?server=1.2.3.4&port=443"}, {}),
            ("GET", "status=active"): (200, {"items": [{"id": "p1"}]}, {}),
            ("POST", "/proxies/p1/extend"): (200, {"ok": True}, {}),
            ("DELETE", "/proxies/p1"): (200, {"ok": True,
                                              "proxyGbLeft": 250.0}, {}),
        })
        self.assertEqual(d.proxy_wallet()["pricePerGbToman"], 4000)
        created = d.create_proxy("mb_1", 10)
        self.assertEqual(created["id"], "p1")
        self.assertEqual(len(d.list_proxies()), 1)
        d.extend_proxy("p1", gb=5, days=30)
        self.assertEqual(rec.bodies("POST", "/proxies/p1/extend"),
                         [{"gb": 5.0, "days": 30}])
        self.assertEqual(d.delete_proxy("p1")["proxyGbLeft"], 250.0)

    def test_proxy_refused_when_endpoint_null(self):
        d, rec = self.driver({("GET", "/proxy/wallet"): (200, {
            "endpoint": None}, {})})
        with self.assertRaises(PanelError) as cm:
            d.create_proxy("mb_1", 10)
        self.assertIn("offline", str(cm.exception))
        self.assertEqual([c for c in rec.calls if c[0] == "POST"], [])


class TestTopups(HardeningCase):
    def test_topup_list_approve_reject(self):
        d, _ = self.driver({
            ("GET", "limit=50"): (200, {"topups": [{"id": "t1"}]}, {}),
            ("POST", "/topups/t1/approve"): (200, {"ok": True}, {}),
            ("POST", "/topups/t1/reject"): (200, {"ok": True}, {}),
        })
        self.assertEqual(d.list_topups()[0]["id"], "t1")
        self.assertTrue(d.approve_topup("t1")["ok"])
        self.assertTrue(d.reject_topup("t1")["ok"])

    def test_topup_not_pending_surfaces(self):
        d, _ = self.driver({("POST", "/topups/t1/approve"): (
            409, {"error": "not_pending",
                  "message": "already decided"}, {})})
        with self.assertRaises(PanelError) as cm:
            d.approve_topup("t1")
        self.assertIn("not_pending", str(cm.exception))


class TestErrorHandling(HardeningCase):
    def test_every_documented_error_code_surfaces(self):
        statuses = {"label_duplicate": 409, "unauthorized": 401,
                    "invalid_key": 401, "not_a_seller": 403,
                    "not_found": 404, "not_pending": 409,
                    "rate_limited": 429, "server_error": 500}
        for code in RedoxDriver.ERROR_CODES:
            status = statuses.get(code, 400)
            # label_duplicate retries 5x on create; use get instead
            d, _ = self.driver({("GET", "/configs/cfg1"): (
                status, {"error": code, "message": f"m-{code}"}, {})})
            if code == "not_found":
                self.assertIsNone(d.get_service("u", "cfg1"))
                continue
            with self.assertRaises(PanelError, msg=code) as cm:
                d.get_service("u", "cfg1")
            self.assertIn(code, str(cm.exception))
            self.assertIn(f"m-{code}", str(cm.exception))
            self.assertIn(str(status), str(cm.exception))

    def test_rate_limit_and_server_error_retry_guidance(self):
        d, _ = self.driver({("GET", "/me"): (
            429, {"error": "rate_limited", "message": "slow down"}, {})})
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("wait a minute", msg)
        d, _ = self.driver({("GET", "/me"): (
            500, {"error": "server_error", "message": "boom"}, {})})
        ok, msg = d.test_connection()
        self.assertFalse(ok)
        self.assertIn("retry later", msg)

    def test_non_json_error_body(self):
        d, _ = self.driver({("GET", "/configs/cfg1"): (
            502, "<html>bad gateway</html>", {})})
        with self.assertRaises(PanelError) as cm:
            d.get_service("u", "cfg1")
        self.assertIn("502", str(cm.exception))

    def test_timeout_and_connection_error(self):
        def boom(method, url, headers=None, json_body=None,
                 form_body=None, timeout=30, ssl_context=None):
            raise TimeoutError("timed out")
        d = make_driver(cfg(), boom)
        with self.assertRaises(PanelError) as cm:
            d.get_service("u", "cfg1")
        self.assertIn("unreachable", str(cm.exception))
        ok, _msg = d.test_connection()
        self.assertFalse(ok)


class TestCoverageBranches(HardeningCase):
    """Branches the trace run flagged uncovered."""

    def test_base_normalization_api_suffix(self):
        d = make_driver(cfg(base_url="https://example.com/api"),
                        Recorder({}))
        self.assertEqual(d.base, "https://example.com/api/v1")

    def test_items_malformed_shapes(self):
        self.assertEqual(RedoxDriver._items({"x": 1}), ([], {}))
        self.assertEqual(RedoxDriver._items("nope"), ([], {}))

    def test_servers_bare_list_and_error(self):
        d, _ = self.driver({("GET", "/servers"): (
            200, [{"id": "n1"}], {})})
        self.assertEqual(len(d.servers()), 1)
        d, _ = self.driver({("GET", "/servers"): (
            500, {"error": "server_error"}, {})})
        with self.assertRaises(PanelError):
            d.servers()

    def test_billing_mode_unknown_and_credit_fallbacks(self):
        d, _ = self.driver({})
        self.assertIsNone(d.billing_mode({"creditGb": 1}))
        ok, _ = d.check_credit(1, wallet={
            "balances": {"sellerCreditGb": 50.0}})
        self.assertTrue(ok)
        ok, msg = d.check_credit(1, wallet={
            "billing": {"mode": "live"}})  # no minCreateBytes reported
        self.assertTrue(ok)
        ok, msg = d.check_credit(1, wallet={})  # credit unreadable
        self.assertTrue(ok)
        self.assertIn("خوانده نشد", msg)

    def test_test_connection_credit_only_in_wallet(self):
        d, _ = self.driver({
            ("GET", "/me"): (200, {"shopName": "GOLDEN NET"}, {}),
            ("GET", "/wallet"): (200, {"creditGb": 42.0}, {}),
        })
        ok, msg = d.test_connection()
        self.assertTrue(ok)
        self.assertIn("42", msg)

    def test_create_tg_proxy_visible_camel_option(self):
        d, rec = self.driver(
            {("POST", "/configs"): (201, config_body(), {})},
            options={"tgProxyVisible": True})
        d.create_service("mb_1", 1, 30)
        self.assertTrue(rec.bodies("POST", "/configs")[0]["tgProxyVisible"])

    def test_create_recovery_get_also_fails(self):
        d, _ = self.driver({
            ("POST", "/configs"): (201, {"id": "cfg1"}, {}),
            ("GET", "/configs/cfg1"): (
                500, {"error": "server_error"}, {}),
        })
        with self.assertRaises(PanelError):
            d.create_service("mb_1", 10, 30)

    def test_get_by_label_item_without_id(self):
        d, _ = self.driver({("GET", "limit=50"): (200, {"items": [
            dict(config_body(), id="")]}, {})})
        info = d.get_service("mb_1_abc123")
        self.assertEqual(info.username, "mb_1_abc123")

    def test_list_errors(self):
        d, _ = self.driver({("GET", "page=1"): (
            500, {"error": "server_error"}, {})})
        with self.assertRaises(PanelError):
            d.list_configs()
        d, _ = self.driver({("GET", "skip=0"): (
            500, {"error": "server_error"}, {})})
        with self.assertRaises(PanelError):
            d.list_finished()

    def test_resolve_not_found_and_past_expiry(self):
        d, _ = self.driver({("GET", "/configs/nope"): (
            404, {"error": "not_found"}, {})})
        with self.assertRaises(PanelError):
            d.modify_service("u", "nope", enable=False)
        body = config_body()
        del body["expiresAt"]
        d, _ = self.driver({("GET", "/configs/cfg1"): (200, body, {})})
        with self.assertRaises(PanelError):
            d.modify_service("u", "cfg1",
                             expire_ts=int(time.time()) - DAY)

    def test_extend_and_pause_server_errors(self):
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("POST", "/configs/cfg1/extend"): (
                400, {"error": "bad_request", "message": "no credit"}, {}),
        })
        with self.assertRaises(PanelError) as cm:
            d.modify_service("u", "cfg1", data_limit_bytes=20 * GB)
        self.assertIn("no credit", str(cm.exception))
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("POST", "/configs/cfg1/pause"): (
                400, {"error": "pause_failed", "message": "nope"}, {}),
        })
        with self.assertRaises(PanelError) as cm:
            d.modify_service("u", "cfg1", enable=False)
        self.assertIn("pause_failed", str(cm.exception))

    def test_modify_merged_fallback_when_fresh_get_fails(self):
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): [
                (200, config_body(), {}),
                (500, {"error": "server_error"}, {})],
            ("POST", "/configs/cfg1/extend"): (200, {
                "id": "cfg1", "trafficLimitBytes": 15 * GB,
                "expiresAt": "2030-01-31T00:00:00Z"}, {}),
        })
        info = d.modify_service("u", "cfg1", data_limit_bytes=15 * GB,
                                expire_ts=EXPIRE + 30 * DAY)
        self.assertEqual(info.limit_bytes, 15 * GB)
        self.assertEqual(info.expire_ts, EXPIRE + 30 * DAY)
        self.assertEqual(info.sub_url,
                         "https://su.randomatic.ir/api/sub/cfg1")

    def test_delete_by_username_and_errors(self):
        d, rec = self.driver({
            ("GET", "limit=50"): (200, {"items": [
                {"id": "cfg1", "label": "mb_1_abc123"}]}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("DELETE", "/configs/cfg1"): (200, {"ok": True}, {}),
        })
        self.assertTrue(d.delete_service("mb_1_abc123"))
        d, _ = self.driver({("GET", "limit=50"): (200, {"items": []}, {})})
        self.assertTrue(d.delete_service("mb_9"))  # already gone
        d, _ = self.driver({("DELETE", "/configs/cfg1"): (
            400, {"error": "delete_failed", "message": "locked"}, {})})
        with self.assertRaises(PanelError):
            d.delete_service("u", "cfg1")
        with self.assertRaises(PanelError):
            d.delete_config("cfg1")

    def test_reset_and_rotate_server_errors(self):
        d, _ = self.driver({
            ("GET", "/configs/cfg1/reset-traffic/quote"): (
                200, {"allowed": True}, {}),
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("POST", "/configs/cfg1/reset-traffic"): (
                500, {"error": "server_error"}, {}),
        })
        with self.assertRaises(PanelError):
            d.reset_usage("u", "cfg1")
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): (200, config_body(), {}),
            ("POST", "/configs/cfg1/rotate-link"): (
                400, {"error": "rotate_failed", "message": "no"}, {}),
        })
        with self.assertRaises(PanelError) as cm:
            d.revoke_sub_url("u", "cfg1")
        self.assertIn("rotate_failed", str(cm.exception))

    def test_unlimited_proxy_topup_error_branches(self):
        d, _ = self.driver({
            ("GET", "/unlimited/u1"): (500, {"error": "server_error"}, {}),
            ("GET", "/unlimited"): (500, {"error": "server_error"}, {}),
            ("DELETE", "/unlimited/u1"): (
                400, {"error": "delete_failed"}, {}),
            ("DELETE", "/unlimited/gone"): (404, {"error": "not_found"}, {}),
            ("POST", "/unlimited"): (201, {
                "id": "u1", "label": "mb_1",
                "subUrl": "https://su.randomatic.ir/api/sub/u1"}, {}),
        })
        with self.assertRaises(PanelError):
            d.get_unlimited("u1")
        with self.assertRaises(PanelError):
            d.list_unlimited()
        with self.assertRaises(PanelError):
            d.delete_unlimited("u1")
        self.assertTrue(d.delete_unlimited("gone")["already_gone"])
        d.create_unlimited("mb_1", note="hello")

        d, _ = self.driver({
            ("GET", "/proxy/wallet"): (200, {
                "endpoint": {"host": "1.2.3.4", "port": 443}}, {}),
            ("POST", "/proxies"): (201, {"ok": True}, {}),
            ("GET", "status=active"): (500, {"error": "server_error"}, {}),
            ("DELETE", "/proxies/p1"): (
                400, {"error": "delete_failed"}, {}),
            ("DELETE", "/proxies/gone"): (404, {"error": "not_found"}, {}),
        })
        with self.assertRaises(PanelError):
            d.create_proxy("mb_1", 0)
        with self.assertRaises(PanelError):
            d.create_proxy("mb_1", 10, note="hi")  # malformed success
        with self.assertRaises(PanelError):
            d.list_proxies()
        with self.assertRaises(PanelError):
            d.extend_proxy("p1")
        with self.assertRaises(PanelError):
            d.delete_proxy("p1")
        self.assertTrue(d.delete_proxy("gone")["already_gone"])

        d, _ = self.driver({("GET", "limit=50"): (
            500, {"error": "server_error"}, {})})
        with self.assertRaises(PanelError):
            d.list_topups()

    def test_modify_fresh_without_sub_url_keeps_current(self):
        fresh = config_body(limitGb=15.0)
        del fresh["subUrl"]
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): [
                (200, config_body(), {}), (200, fresh, {})],
            ("POST", "/configs/cfg1/extend"): (200, {"id": "cfg1"}, {}),
        })
        info = d.modify_service("u", "cfg1", data_limit_bytes=15 * GB)
        self.assertEqual(info.sub_url,
                         "https://su.randomatic.ir/api/sub/cfg1")

    def test_modify_merged_fallback_without_bytes_field(self):
        d, _ = self.driver({
            ("GET", "/configs/cfg1"): [
                (200, config_body(), {}),
                (500, {"error": "server_error"}, {})],
            ("POST", "/configs/cfg1/extend"): (200, {"id": "cfg1"}, {}),
        })
        info = d.modify_service("u", "cfg1", data_limit_bytes=15 * GB,
                                expire_ts=EXPIRE + 30 * DAY)
        self.assertEqual(info.limit_bytes, 15 * GB)
        self.assertEqual(info.expire_ts, EXPIRE + 30 * DAY)


if __name__ == "__main__":
    unittest.main()
