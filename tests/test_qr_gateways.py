#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License v3.0. See LICENSE.
"""Tests for qrgen.py and gateways.py (fake transports only)."""

import struct
import sys
import unittest
import zlib
from pathlib import Path
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import gateways
import qrgen
from gateways import (
    GATEWAY_CLASSES, GATEWAY_SETTING_KEYS, GatewayError,
)

CALLBACK = "https://shop.example.com/pay/callback"
ORDER = {"id": 42, "amount": 50000}  # تومان


class FakeTransport:
    """Records calls; replies from routes keyed by URL suffix."""

    def __init__(self, routes):
        self.routes = routes  # suffix -> (status, body)
        self.calls = []

    def __call__(self, method, url, headers=None, json_body=None,
                 form_body=None, timeout=30):
        self.calls.append({"method": method, "url": url,
                           "headers": headers or {},
                           "json": json_body, "form": form_body})
        for suffix, reply in self.routes.items():
            if urlparse(url).path.endswith(suffix):
                return reply
        return 404, {}


# ---------------------------------------------------------------------------
# QR
# ---------------------------------------------------------------------------

class QrMatrixTests(unittest.TestCase):
    def test_sizes_and_version_boundaries(self):
        # (payload bytes, matrix size) at EC level M byte-mode edges.
        cases = [(1, 21), (14, 21), (15, 25), (26, 25), (27, 29),
                 (42, 29), (43, 33), (62, 33), (63, 37), (84, 37),
                 (85, 41), (106, 41), (107, 45), (122, 45),
                 (123, 49), (152, 49), (153, 53), (180, 53),
                 (181, 57), (213, 57)]
        for n, size in cases:
            with self.subTest(n=n):
                matrix = qrgen.qr_matrix("x" * n)
                self.assertEqual(len(matrix), size)
                self.assertTrue(all(len(row) == size for row in matrix))
                self.assertTrue(all(isinstance(c, bool)
                                    for row in matrix for c in row))

    def test_finder_patterns_and_timing(self):
        m = qrgen.qr_matrix("https://example.com/sub/abc")
        size = len(m)
        for ox, oy in ((0, 0), (size - 7, 0), (0, size - 7)):
            for dy in range(7):
                for dx in range(7):
                    dist = max(abs(dx - 3), abs(dy - 3))
                    self.assertEqual(m[oy + dy][ox + dx], dist != 2,
                                     (ox + dx, oy + dy))
        # Separators around the top-left finder are light.
        self.assertFalse(any(m[7][x] for x in range(8)))
        self.assertFalse(any(m[y][7] for y in range(8)))
        # Timing row/column alternate, dark on even coordinates.
        for i in range(8, size - 8):
            self.assertEqual(m[6][i], i % 2 == 0)
            self.assertEqual(m[i][6], i % 2 == 0)
        # Dark module.
        self.assertTrue(m[size - 8][8])

    def test_format_bits_are_valid_bch_for_level_m(self):
        for text in ("a", "HELLO WORLD", "x" * 100, "y" * 213):
            m = qrgen.qr_matrix(text)
            # Read the first format copy back (MSB placement per spec).
            bits = 0
            positions = ([(8, i) for i in range(6)] + [(8, 7), (8, 8),
                         (7, 8)] + [(14 - i, 8) for i in range(9, 15)])
            for i, (x, y) in enumerate(positions):
                if m[y][x]:
                    bits |= 1 << i
            unmasked = bits ^ 0x5412
            data = unmasked >> 10
            self.assertEqual(data >> 3, 0b00)  # EC level M indicator
            self.assertIn(data & 0b111, range(8))  # mask id
            # BCH check: dividing by generator 0x537 leaves remainder 0.
            rem = unmasked
            for i in range(14, 9, -1):
                if rem >> i & 1:
                    rem ^= 0x537 << (i - 10)
            self.assertEqual(rem, 0)
            # Second copy agrees with the first.
            size = len(m)
            bits2 = 0
            for i in range(8):
                if m[8][size - 1 - i]:
                    bits2 |= 1 << i
            for i in range(8, 15):
                if m[size - 15 + i][8]:
                    bits2 |= 1 << i
            self.assertEqual(bits, bits2)

    def test_capacity_error(self):
        with self.assertRaises(ValueError):
            qrgen.qr_matrix("x" * 214)
        with self.assertRaises(ValueError):
            qrgen.qr_png_bytes("x" * 300)
        # Multi-byte UTF-8 counts bytes, not characters.
        with self.assertRaises(ValueError):
            qrgen.qr_matrix("س" * 107)  # 214 UTF-8 bytes
        self.assertEqual(len(qrgen.qr_matrix("س" * 106)), 57)

    def test_deterministic(self):
        text = "vless://example-subscription-link"
        self.assertEqual(qrgen.qr_matrix(text), qrgen.qr_matrix(text))
        self.assertEqual(qrgen.qr_png_bytes(text),
                         qrgen.qr_png_bytes(text))
        self.assertNotEqual(qrgen.qr_matrix(text),
                            qrgen.qr_matrix(text + "2"))


class QrPngTests(unittest.TestCase):
    def test_png_signature_and_structure(self):
        png = qrgen.qr_png_bytes("HELLO", scale=8, border=4)
        self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
        pos, chunks = 8, {}
        while pos < len(png):
            (length,) = struct.unpack(">I", png[pos:pos + 4])
            kind = png[pos + 4:pos + 8]
            data = png[pos + 8:pos + 8 + length]
            (crc,) = struct.unpack(
                ">I", png[pos + 8 + length:pos + 12 + length])
            self.assertEqual(crc, zlib.crc32(kind + data) & 0xFFFFFFFF)
            chunks[kind] = data
            pos += 12 + length
        self.assertEqual(set(chunks), {b"IHDR", b"IDAT", b"IEND"})
        width, height, depth, colour = struct.unpack(
            ">IIBB", chunks[b"IHDR"][:10])
        self.assertEqual((width, height), ((21 + 8) * 8,) * 2)
        self.assertEqual((depth, colour), (8, 0))  # 8-bit greyscale
        raw = zlib.decompress(chunks[b"IDAT"])
        self.assertEqual(len(raw), height * (1 + width))
        # Quiet zone is white; the finder corner module is black.
        self.assertEqual(raw[1], 255)
        finder_row = 4 * 8  # first module row after the border
        self.assertEqual(raw[finder_row * (1 + width) + 1 + 4 * 8], 0)

    def test_png_scale_border_and_validation(self):
        png = qrgen.qr_png_bytes("HELLO", scale=1, border=0)
        width, height = struct.unpack(">II", png[16:24])
        self.assertEqual((width, height), (21, 21))
        with self.assertRaises(ValueError):
            qrgen.qr_png_bytes("HELLO", scale=0)
        with self.assertRaises(ValueError):
            qrgen.qr_png_bytes("HELLO", border=-1)


# ---------------------------------------------------------------------------
# Gateways: documented providers
# ---------------------------------------------------------------------------

class ZarinPalTests(unittest.TestCase):
    def test_create_and_verify_toman_unchanged(self):
        t = FakeTransport({
            "/request.json": (200, {"data": {"code": 100,
                                             "authority": "A0001"}}),
            "/verify.json": (200, {"data": {"code": 100}}),
        })
        gw = gateways.ZarinPalGateway("merchant-1", transport=t)
        url, authority = gw.create_payment(ORDER, CALLBACK)
        self.assertEqual(url, "https://www.zarinpal.com/pg/StartPay/A0001")
        self.assertEqual(authority, "A0001")
        self.assertEqual(t.calls[0]["json"]["amount"], 50000)  # تومان
        self.assertEqual(t.calls[0]["json"]["merchant_id"], "merchant-1")
        self.assertEqual(t.calls[0]["json"]["callback_url"], CALLBACK)
        self.assertTrue(gw.verify_payment(authority, ORDER))
        self.assertEqual(t.calls[1]["json"]["amount"], 50000)

    def test_verify_already_verified_and_failure(self):
        gw = gateways.ZarinPalGateway(
            "m", transport=FakeTransport(
                {"/verify.json": (200, {"data": {"code": 101}})}))
        self.assertTrue(gw.verify_payment("A1", ORDER))
        gw = gateways.ZarinPalGateway(
            "m", transport=FakeTransport(
                {"/verify.json": (200, {"data": {"code": -51}})}))
        self.assertFalse(gw.verify_payment("A1", ORDER))

    def test_create_rejected_raises(self):
        gw = gateways.ZarinPalGateway(
            "m", transport=FakeTransport(
                {"/request.json": (200, {"data": {"code": -9}})}))
        with self.assertRaises(GatewayError):
            gw.create_payment(ORDER, CALLBACK)


class ZibalTests(unittest.TestCase):
    def test_create_and_verify_rial_conversion(self):
        t = FakeTransport({
            "/request": (200, {"result": 100, "trackId": 12345}),
            "/verify": (200, {"result": 100, "amount": 500000}),
        })
        gw = gateways.ZibalGateway("zibal-merchant", transport=t)
        url, authority = gw.create_payment(ORDER, CALLBACK)
        self.assertEqual(url, "https://gateway.zibal.ir/start/12345")
        self.assertEqual(authority, "12345")
        self.assertEqual(t.calls[0]["json"]["amount"], 500000)  # ریال
        self.assertEqual(t.calls[0]["json"]["callbackUrl"], CALLBACK)
        self.assertTrue(gw.verify_payment(authority, ORDER))

    def test_verify_amount_mismatch_and_failure(self):
        gw = gateways.ZibalGateway(
            "m", transport=FakeTransport(
                {"/verify": (200, {"result": 100, "amount": 1})}))
        self.assertFalse(gw.verify_payment("9", ORDER))
        gw = gateways.ZibalGateway(
            "m", transport=FakeTransport(
                {"/verify": (200, {"result": 202})}))
        self.assertFalse(gw.verify_payment("9", ORDER))

    def test_create_rejected_raises(self):
        gw = gateways.ZibalGateway(
            "m", transport=FakeTransport({"/request": (200,
                                                       {"result": 102})}))
        with self.assertRaises(GatewayError):
            gw.create_payment(ORDER, CALLBACK)


class NextPayTests(unittest.TestCase):
    def test_create_and_verify_rial_conversion(self):
        t = FakeTransport({
            "/token": (200, {"code": -1, "trans_id": "tx-1"}),
            "/verify": (200, {"code": 0}),
        })
        gw = gateways.NextPayGateway("key-1", transport=t)
        url, authority = gw.create_payment(ORDER, CALLBACK)
        self.assertEqual(url, "https://nextpay.org/nx/gateway/payment/tx-1")
        self.assertEqual(t.calls[0]["json"]["amount"], 500000)  # ریال
        self.assertEqual(t.calls[0]["json"]["callback_uri"], CALLBACK)
        self.assertTrue(gw.verify_payment(authority, ORDER))
        self.assertEqual(t.calls[1]["json"]["amount"], 500000)

    def test_failures(self):
        gw = gateways.NextPayGateway(
            "k", transport=FakeTransport({"/token": (200, {"code": -2})}))
        with self.assertRaises(GatewayError):
            gw.create_payment(ORDER, CALLBACK)
        gw = gateways.NextPayGateway(
            "k", transport=FakeTransport({"/verify": (200, {"code": -3})}))
        self.assertFalse(gw.verify_payment("tx", ORDER))


class AqayePardakhtTests(unittest.TestCase):
    def test_create_and_verify_rial_conversion(self):
        t = FakeTransport({
            "/create": (200, {"status": "success", "transid": "77"}),
            "/verify": (200, {"status": "success", "code": "1"}),
        })
        gw = gateways.AqayePardakhtGateway("pin-1", transport=t)
        url, authority = gw.create_payment(ORDER, CALLBACK)
        self.assertEqual(
            url, "https://panel.aqayepardakht.ir/startpay/77")
        self.assertEqual(t.calls[0]["json"]["amount"], 500000)  # ریال
        self.assertEqual(t.calls[0]["json"]["pin"], "pin-1")
        self.assertTrue(gw.verify_payment(authority, ORDER))
        self.assertEqual(t.calls[1]["json"]["amount"], 500000)

    def test_failures(self):
        gw = gateways.AqayePardakhtGateway(
            "p", transport=FakeTransport(
                {"/create": (200, {"status": "error"})}))
        with self.assertRaises(GatewayError):
            gw.create_payment(ORDER, CALLBACK)
        gw = gateways.AqayePardakhtGateway(
            "p", transport=FakeTransport(
                {"/verify": (200, {"status": "error", "code": "0"})}))
        self.assertFalse(gw.verify_payment("77", ORDER))


class NowPaymentsTests(unittest.TestCase):
    ORDER_USD = dict(ORDER, price_amount=1.25, price_currency="USD")

    def test_create_and_verify(self):
        t = FakeTransport({
            "/invoice": (200, {"id": "inv-1",
                               "invoice_url": "https://nowpayments.io/"
                                              "payment/?iid=inv-1"}),
            "/payment/": (200, {"data": [
                {"payment_status": "finished"}]}),
        })
        gw = gateways.NowPaymentsGateway("np-key", transport=t)
        url, authority = gw.create_payment(self.ORDER_USD, CALLBACK)
        self.assertIn("iid=inv-1", url)
        self.assertEqual(authority, "inv-1")
        self.assertEqual(t.calls[0]["headers"]["x-api-key"], "np-key")
        self.assertEqual(t.calls[0]["json"]["price_amount"], 1.25)
        self.assertEqual(t.calls[0]["json"]["price_currency"], "usd")
        self.assertTrue(gw.verify_payment(authority, self.ORDER_USD))
        self.assertIn("invoiceId=inv-1", t.calls[1]["url"])

    def test_unfinished_is_not_paid_and_price_required(self):
        gw = gateways.NowPaymentsGateway(
            "k", transport=FakeTransport(
                {"/payment/": (200, {"data": [
                    {"payment_status": "confirming"}]})}))
        self.assertFalse(gw.verify_payment("inv-1", self.ORDER_USD))
        gw = gateways.NowPaymentsGateway("k", transport=FakeTransport({}))
        with self.assertRaises(GatewayError):  # no price_amount: no guess
            gw.create_payment(ORDER, CALLBACK)


class PlisioTests(unittest.TestCase):
    ORDER_USD = dict(ORDER, price_amount=2.5, price_currency="USD")

    def test_create_and_verify(self):
        t = FakeTransport({
            "/invoices/new": (200, {"status": "success", "data": {
                "txn_id": "txn-9",
                "invoice_url": "https://plisio.net/invoice/txn-9"}}),
            "/invoices/txn-9": (200, {"status": "success", "data": {
                "status": "completed"}}),
        })
        gw = gateways.PlisioGateway("pl-key", transport=t)
        url, authority = gw.create_payment(self.ORDER_USD, CALLBACK)
        self.assertEqual(authority, "txn-9")
        query = parse_qs(urlparse(t.calls[0]["url"]).query)
        self.assertEqual(query["source_amount"], ["2.5"])
        self.assertEqual(query["source_currency"], ["USD"])
        self.assertEqual(query["api_key"], ["pl-key"])
        self.assertTrue(gw.verify_payment(authority, self.ORDER_USD))

    def test_mismatch_is_not_paid(self):
        gw = gateways.PlisioGateway(
            "k", transport=FakeTransport(
                {"/invoices/txn-9": (200, {"status": "success", "data": {
                    "status": "mismatch"}})}))
        self.assertFalse(gw.verify_payment("txn-9", self.ORDER_USD))


# ---------------------------------------------------------------------------
# Gateways: generic providers + registries + unconfigured behaviour
# ---------------------------------------------------------------------------

GENERIC = ["cubepay", "bluepal", "tronado", "tonpay", "atlaspay",
           "rialit", "tetheraminator", "variza", "aban", "forap"]


class GenericGatewayTests(unittest.TestCase):
    def test_generic_create_and_verify(self):
        for name in GENERIC:
            with self.subTest(name=name):
                t = FakeTransport({
                    "/create": (200, {"status": "success",
                                      "redirect_url": "https://pay.example"
                                                      "/x",
                                      "authority": "auth-1"}),
                    "/verify": (200, {"status": "success",
                                      "amount_toman": 50000}),
                })
                gw = GATEWAY_CLASSES[name](
                    "key", transport=t,
                    base_url="https://api.example.com/v1")
                url, authority = gw.create_payment(ORDER, CALLBACK)
                self.assertEqual(url, "https://pay.example/x")
                self.assertEqual(authority, "auth-1")
                self.assertEqual(t.calls[0]["json"]["amount_toman"], 50000)
                self.assertTrue(gw.verify_payment(authority, ORDER))

    def test_generic_without_base_url_is_inert(self):
        for name in GENERIC:
            with self.subTest(name=name):
                gw = GATEWAY_CLASSES[name](
                    "key", transport=FakeTransport({}))
                with self.assertRaises(GatewayError):
                    gw.create_payment(ORDER, CALLBACK)
                with self.assertRaises(GatewayError):
                    gw.verify_payment("auth", ORDER)

    def test_generic_failure_shapes(self):
        gw = gateways.CubePayGateway(
            "k", base_url="https://api.example.com",
            transport=FakeTransport(
                {"/create": (200, {"status": "error"})}))
        with self.assertRaises(GatewayError):
            gw.create_payment(ORDER, CALLBACK)
        gw = gateways.CubePayGateway(
            "k", base_url="https://api.example.com",
            transport=FakeTransport(
                {"/verify": (200, {"status": "success",
                                   "amount_toman": 1})}))
        self.assertFalse(gw.verify_payment("a", ORDER))  # amount mismatch


class RegistryAndConfigTests(unittest.TestCase):
    def test_registry_contents(self):
        self.assertEqual(
            set(GATEWAY_CLASSES),
            {"zarinpal", "zibal", "nextpay", "aqayepardakht", "cubepay",
             "bluepal", "nowpayments", "plisio", "tronado", "tonpay",
             "atlaspay", "rialit", "tetheraminator", "variza", "aban",
             "forap"})
        for name, cls in GATEWAY_CLASSES.items():
            self.assertEqual(cls.name, name)

    def test_setting_keys(self):
        self.assertEqual(GATEWAY_SETTING_KEYS["zarinpal"],
                         "gateway_zarinpal_merchant")
        self.assertEqual(GATEWAY_SETTING_KEYS["zibal"],
                         "gateway_zibal_merchant")
        self.assertEqual(GATEWAY_SETTING_KEYS["aqayepardakht"],
                         "gateway_aqayepardakht_pin")
        for name in GATEWAY_CLASSES:
            if name not in ("zarinpal", "zibal", "aqayepardakht"):
                self.assertEqual(GATEWAY_SETTING_KEYS[name],
                                 f"gateway_{name}_api_key")
        self.assertEqual(set(GATEWAY_SETTING_KEYS), set(GATEWAY_CLASSES))

    def test_unconfigured_raises_for_every_gateway(self):
        for name, cls in GATEWAY_CLASSES.items():
            with self.subTest(name=name):
                gw = cls("", transport=FakeTransport({}),
                         base_url="https://api.example.com")
                with self.assertRaises(GatewayError):
                    gw.create_payment(
                        dict(ORDER, price_amount=1), CALLBACK)
                with self.assertRaises(GatewayError):
                    gw.verify_payment("auth", ORDER)

    def test_transport_failure_raises_without_leaking_key(self):
        def boom(*a, **kw):
            raise OSError("network down")

        gw = gateways.ZarinPalGateway("super-secret", transport=boom)
        with self.assertRaises(GatewayError) as ctx:
            gw.create_payment(ORDER, CALLBACK)
        self.assertNotIn("super-secret", str(ctx.exception))

    def test_invalid_amount_raises(self):
        gw = gateways.ZibalGateway("m", transport=FakeTransport({}))
        for bad in ({"id": 1, "amount": 0}, {"id": 1}, {"amount": "x"}):
            with self.assertRaises(GatewayError):
                gw.create_payment(bad, CALLBACK)


if __name__ == "__main__":
    unittest.main()
