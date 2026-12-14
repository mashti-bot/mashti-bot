#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Copyright (C) 2026 Taha Khosravi
# This program is free software: you can redistribute it and/or modify it
# under the terms of the GNU General Public License v3.0. See LICENSE.
"""
Online payment gateway drivers (standard library only).

Every driver implements:

    create_payment(order, callback_url) -> (redirect_url, authority)
    verify_payment(authority, order)     -> bool

``order`` is a dict like the bot's order rows: ``order["amount"]`` is
the amount in **toman** and ``order["id"]`` the order id.  Drivers
whose provider bills in **rial** (Zibal, NextPay, AqayePardakht)
multiply by 10 before sending and check the rial amount on verify
when the provider returns one; this is noted per class.  ZarinPal's
v4 API takes the amount in toman, so it is sent unchanged.  Crypto
drivers (NOWPayments, Plisio, and the generic ones) cannot convert
toman to a crypto/fiat price by themselves: the caller must put the
converted ``order["price_amount"]`` (and optionally
``order["price_currency"]``, default ``"USD"``) in the order, or
creation raises :class:`GatewayError` instead of guessing a rate.

Transport is injectable and matches ``bot.urllib_transport``::

    transport(method, url, headers=None, json_body=None,
              form_body=None, timeout=30) -> (status, dict)

A driver with no credential (or, for the generic drivers, no
``base_url``) raises :class:`GatewayError`; a failed creation raises
too, and verification returns ``False`` for a declined/unpaid payment.
Nothing here ever fakes a successful payment: provisioning must only
happen after ``verify_payment`` returns ``True`` server-to-server.

ZarinPal, Zibal, NextPay, AqayePardakht, NOWPayments and Plisio use
their publicly documented request/verify shapes.  The remaining
providers (CubePay, BluePal, Tronado, TonPay, AtlasPay, Rialit,
Tetheraminator, Variza, Aban, Forap) have no stable public API
documentation we could rely on, so they share a generic JSON
create/verify shape with a configurable ``base_url``.  **Each of
those must be verified against the provider's own documentation (and
a live test payment) before activation** -- they stay inert until
both a credential and a ``base_url`` are configured.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request

__all__ = [
    "GatewayError", "urllib_transport",
    "ZarinPalGateway", "ZibalGateway", "NextPayGateway",
    "AqayePardakhtGateway", "CubePayGateway", "BluePalGateway",
    "NowPaymentsGateway", "PlisioGateway", "TronadoGateway",
    "TonPayGateway", "AtlasPayGateway", "RialitGateway",
    "TetheraminatorGateway", "VarizaGateway", "AbanGateway",
    "ForapGateway", "GATEWAY_CLASSES", "GATEWAY_SETTING_KEYS",
]


class GatewayError(Exception):
    """Gateway unconfigured, unreachable, or creation rejected."""


def urllib_transport(method, url, headers=None, json_body=None,
                     form_body=None, timeout=30):
    """Default transport, same signature/shape as bot.urllib_transport.

    Returns (status, parsed_json_or_text)."""
    data = None
    hdrs = dict(headers or {})
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, (json.loads(raw) if raw.strip() else {})
            except ValueError:
                return resp.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw


# ---------------------------------------------------------------------------
# Base
# ---------------------------------------------------------------------------

class _BaseGateway:
    name = "base"
    #: Human label used in error messages.
    label = "gateway"

    def __init__(self, credential="", transport=None, base_url=None):
        self.credential = (credential or "").strip() \
            if isinstance(credential, str) else credential
        self.transport = transport or urllib_transport
        if base_url is not None:
            self.base_url = base_url.rstrip("/")

    # -- helpers -----------------------------------------------------------
    def _require_credential(self):
        if not self.credential:
            raise GatewayError(
                f"{self.name}: credential not configured "
                f"(set {GATEWAY_SETTING_KEYS.get(self.name, 'the gateway key')} "
                f"in the admin panel)")

    @staticmethod
    def _amount_toman(order) -> int:
        try:
            amount = int(order["amount"])
        except (KeyError, TypeError, ValueError):
            raise GatewayError("order amount missing or invalid") from None
        if amount <= 0:
            raise GatewayError("order amount must be positive")
        return amount

    @staticmethod
    def _order_id(order) -> str:
        return str(order.get("id", order.get("order_id", "")) or "")

    def _description(self, order) -> str:
        return str(order.get("description")
                   or f"MashtiBot order {self._order_id(order)}")

    def _call(self, method, url, headers=None, json_body=None,
              form_body=None):
        """Transport call -> (status, dict).  Transport failures and
        non-dict bodies become GatewayError / {} respectively; the
        credential is never included in error text."""
        try:
            result = self.transport(method, url, headers=headers,
                                    json_body=json_body,
                                    form_body=form_body, timeout=30)
        except GatewayError:
            raise
        except Exception as exc:  # DNS/TLS/timeout/...
            raise GatewayError(
                f"{self.name}: request failed ({type(exc).__name__})"
            ) from None
        status, body = result[0], result[1] if len(result) > 1 else {}
        return status, body if isinstance(body, dict) else {}

    def create_payment(self, order, callback_url):
        raise NotImplementedError

    def verify_payment(self, authority, order):
        raise NotImplementedError


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------------------
# Documented Iranian gateways
# ---------------------------------------------------------------------------

class ZarinPalGateway(_BaseGateway):
    """ZarinPal API v4.  Amount is sent in **toman** (unchanged).

    Create: POST /pg/v4/payment/request.json
        {merchant_id, amount, callback_url, description}
        -> {data: {code: 100, authority}}; pay at
        https://www.zarinpal.com/pg/StartPay/<authority>
    Verify: POST /pg/v4/payment/verify.json
        {merchant_id, amount, authority} -> data.code 100 (paid) or
        101 (already verified); anything else is not paid.
    """
    name = "zarinpal"
    label = "زرین‌پال"
    API = "https://api.zarinpal.com/pg/v4/payment"

    def __init__(self, merchant_id="", transport=None, base_url=None):
        super().__init__(merchant_id, transport, base_url)
        self.merchant_id = self.credential

    def create_payment(self, order, callback_url):
        self._require_credential()
        amount = self._amount_toman(order)
        status, body = self._call(
            "POST", self.API + "/request.json",
            json_body={"merchant_id": self.merchant_id,
                       "amount": amount,  # تومان
                       "callback_url": callback_url,
                       "description": self._description(order)})
        data = body.get("data") or {}
        authority = data.get("authority")
        if status != 200 or _as_int(data.get("code")) != 100 or not authority:
            raise GatewayError(
                f"zarinpal: payment request rejected (HTTP {status}, "
                f"code {data.get('code')!r})")
        return (f"https://www.zarinpal.com/pg/StartPay/{authority}",
                str(authority))

    def verify_payment(self, authority, order):
        self._require_credential()
        amount = self._amount_toman(order)
        status, body = self._call(
            "POST", self.API + "/verify.json",
            json_body={"merchant_id": self.merchant_id,
                       "amount": amount,  # تومان, must match request
                       "authority": str(authority)})
        code = _as_int((body.get("data") or {}).get("code"))
        return status == 200 and code in (100, 101)


class ZibalGateway(_BaseGateway):
    """Zibal API v1.  Amount is converted toman -> **rial** (x10).

    Create: POST https://gateway.zibal.ir/v1/request
        {merchant, amount(rial), callbackUrl, description, orderId}
        -> {result: 100, trackId}; pay at
        https://gateway.zibal.ir/start/<trackId>
    Verify: POST https://gateway.zibal.ir/v1/verify
        {merchant, trackId} -> result 100 (paid) or 201 (already
        verified); the returned rial amount must match the order.
    """
    name = "zibal"
    label = "زیبال"
    API = "https://gateway.zibal.ir/v1"

    def __init__(self, merchant="", transport=None, base_url=None):
        super().__init__(merchant, transport, base_url)
        self.merchant = self.credential

    def create_payment(self, order, callback_url):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/request",
            json_body={"merchant": self.merchant,
                       "amount": amount_rial,  # ریال
                       "callbackUrl": callback_url,
                       "description": self._description(order),
                       "orderId": self._order_id(order)})
        track_id = body.get("trackId")
        if status != 200 or _as_int(body.get("result")) != 100 \
                or not track_id:
            raise GatewayError(
                f"zibal: payment request rejected (HTTP {status}, "
                f"result {body.get('result')!r})")
        return f"https://gateway.zibal.ir/start/{track_id}", str(track_id)

    def verify_payment(self, authority, order):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/verify",
            json_body={"merchant": self.merchant,
                       "trackId": _as_int(authority)
                       if _as_int(authority) is not None else str(authority)})
        if status != 200 or _as_int(body.get("result")) not in (100, 201):
            return False
        paid = _as_int(body.get("amount"))
        return paid is None or paid == amount_rial


class NextPayGateway(_BaseGateway):
    """NextPay gateway API.  Amount is converted toman -> **rial**
    (x10) per this project's provider table.

    Create: POST https://nextpay.org/nx/gateway/token
        {api_key, amount(rial), order_id, callback_uri}
        -> {code: -1, trans_id}; pay at
        https://nextpay.org/nx/gateway/payment/<trans_id>
    Verify: POST https://nextpay.org/nx/gateway/verify
        {api_key, trans_id, amount(rial)} -> code 0 means paid.
    """
    name = "nextpay"
    label = "نکست‌پی"
    API = "https://nextpay.org/nx/gateway"

    def __init__(self, api_key="", transport=None, base_url=None):
        super().__init__(api_key, transport, base_url)
        self.api_key = self.credential

    def create_payment(self, order, callback_url):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/token",
            json_body={"api_key": self.api_key,
                       "amount": amount_rial,  # ریال
                       "order_id": self._order_id(order),
                       "callback_uri": callback_url})
        trans_id = body.get("trans_id")
        if status != 200 or _as_int(body.get("code")) != -1 or not trans_id:
            raise GatewayError(
                f"nextpay: token request rejected (HTTP {status}, "
                f"code {body.get('code')!r})")
        return (f"https://nextpay.org/nx/gateway/payment/{trans_id}",
                str(trans_id))

    def verify_payment(self, authority, order):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/verify",
            json_body={"api_key": self.api_key,
                       "trans_id": str(authority),
                       "amount": amount_rial})  # ریال
        return status == 200 and _as_int(body.get("code")) == 0


class AqayePardakhtGateway(_BaseGateway):
    """AqayePardakht (آقای پرداخت) API v2.  Amount is converted
    toman -> **rial** (x10).

    Create: POST https://panel.aqayepardakht.ir/api/v2/create
        {pin, amount(rial), callback, invoice_id, description}
        -> {status: "success", transid}; pay at
        https://panel.aqayepardakht.ir/startpay/<transid>
    Verify: POST https://panel.aqayepardakht.ir/api/v2/verify
        {pin, amount(rial), transid}
        -> {status: "success", code: "1"} means paid.
    """
    name = "aqayepardakht"
    label = "آقای پرداخت"
    API = "https://panel.aqayepardakht.ir/api/v2"

    def __init__(self, pin="", transport=None, base_url=None):
        super().__init__(pin, transport, base_url)
        self.pin = self.credential

    def create_payment(self, order, callback_url):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/create",
            json_body={"pin": self.pin,
                       "amount": amount_rial,  # ریال
                       "callback": callback_url,
                       "invoice_id": self._order_id(order),
                       "description": self._description(order)})
        transid = body.get("transid")
        if status != 200 or body.get("status") != "success" or not transid:
            raise GatewayError(
                f"aqayepardakht: payment request rejected (HTTP {status}, "
                f"status {body.get('status')!r})")
        return (f"https://panel.aqayepardakht.ir/startpay/{transid}",
                str(transid))

    def verify_payment(self, authority, order):
        self._require_credential()
        amount_rial = self._amount_toman(order) * 10
        status, body = self._call(
            "POST", self.API + "/verify",
            json_body={"pin": self.pin,
                       "amount": amount_rial,  # ریال
                       "transid": str(authority)})
        return (status == 200 and body.get("status") == "success"
                and str(body.get("code")) == "1")


# ---------------------------------------------------------------------------
# Documented crypto gateways
# ---------------------------------------------------------------------------

class _CryptoGateway(_BaseGateway):
    """Shared price handling: crypto invoices are priced in a fiat /
    crypto currency, never in toman, so the caller must supply the
    converted price.  Refusing to guess an exchange rate is deliberate.
    """

    def _price(self, order):
        price = order.get("price_amount")
        if price is None:
            raise GatewayError(
                f"{self.name}: order['price_amount'] (converted from "
                f"toman by the caller) is required; refusing to guess "
                f"an exchange rate")
        try:
            price = float(price)
        except (TypeError, ValueError):
            raise GatewayError(
                f"{self.name}: invalid price_amount") from None
        if price <= 0:
            raise GatewayError(f"{self.name}: price_amount must be positive")
        currency = str(order.get("price_currency") or "USD").upper()
        return price, currency


class NowPaymentsGateway(_CryptoGateway):
    """NOWPayments invoice API (header ``x-api-key``).

    Create: POST https://api.nowpayments.io/v1/invoice
        {price_amount, price_currency, order_id, order_description,
         ipn_callback_url, success_url, cancel_url}
        -> {id, invoice_url}; the invoice id is the authority.
    Verify: GET https://api.nowpayments.io/v1/payment/?invoiceId=<id>
        -> {data: [{payment_status: ...}]}; only ``finished`` (fully
        paid and confirmed) counts as paid.  ``confirmed``/``sending``
        are still in flight and return False so provisioning waits
        for the IPN / a later re-verify.
    """
    name = "nowpayments"
    label = "NOWPayments"
    API = "https://api.nowpayments.io/v1"

    def __init__(self, api_key="", transport=None, base_url=None):
        super().__init__(api_key, transport, base_url)
        self.api_key = self.credential

    def _headers(self):
        return {"x-api-key": self.api_key}

    def create_payment(self, order, callback_url):
        self._require_credential()
        self._amount_toman(order)  # sanity: a real, positive order
        price, currency = self._price(order)
        status, body = self._call(
            "POST", self.API + "/invoice", headers=self._headers(),
            json_body={"price_amount": price,
                       "price_currency": currency.lower(),
                       "order_id": self._order_id(order),
                       "order_description": self._description(order),
                       "ipn_callback_url": callback_url,
                       "success_url": callback_url,
                       "cancel_url": callback_url})
        invoice_url, invoice_id = body.get("invoice_url"), body.get("id")
        if status not in (200, 201) or not invoice_url or not invoice_id:
            raise GatewayError(
                f"nowpayments: invoice creation rejected (HTTP {status})")
        return str(invoice_url), str(invoice_id)

    def verify_payment(self, authority, order):
        self._require_credential()
        url = (self.API + "/payment/?"
               + urllib.parse.urlencode({"invoiceId": str(authority)}))
        status, body = self._call("GET", url, headers=self._headers())
        if status != 200:
            return False
        payments = body.get("data")
        if isinstance(payments, dict):
            payments = [payments]
        if not isinstance(payments, list):
            # Single-payment shape fallback.
            payments = [body] if body.get("payment_status") else []
        return any(isinstance(p, dict)
                   and p.get("payment_status") == "finished"
                   for p in payments)


class PlisioGateway(_CryptoGateway):
    """Plisio invoice API (``api_key`` query parameter).

    Create: GET https://plisio.net/api/v1/invoices/new
        ?source_currency=USD&source_amount=<price>&order_number=<id>
         &order_name=<desc>&callback_url=<cb>&api_key=<key>
        -> {status: "success", data: {txn_id, invoice_url}}
    Verify: GET https://plisio.net/api/v1/invoices/<txn_id>?api_key=
        -> {status: "success", data: {status: "completed"|...}};
        only ``completed`` counts as paid (``mismatch`` = under/over
        paid and needs manual review, so it returns False).
    """
    name = "plisio"
    label = "Plisio"
    API = "https://plisio.net/api/v1"

    def __init__(self, api_key="", transport=None, base_url=None):
        super().__init__(api_key, transport, base_url)
        self.api_key = self.credential

    def create_payment(self, order, callback_url):
        self._require_credential()
        self._amount_toman(order)
        price, currency = self._price(order)
        query = urllib.parse.urlencode({
            "source_currency": currency,
            "source_amount": price,
            "order_number": self._order_id(order),
            "order_name": self._description(order),
            "callback_url": callback_url,
            "api_key": self.api_key,
        })
        status, body = self._call("GET", f"{self.API}/invoices/new?{query}")
        data = body.get("data") or {}
        invoice_url, txn_id = data.get("invoice_url"), data.get("txn_id")
        if status != 200 or body.get("status") != "success" \
                or not invoice_url or not txn_id:
            raise GatewayError(
                f"plisio: invoice creation rejected (HTTP {status})")
        return str(invoice_url), str(txn_id)

    def verify_payment(self, authority, order):
        self._require_credential()
        query = urllib.parse.urlencode({"api_key": self.api_key})
        url = (f"{self.API}/invoices/"
               f"{urllib.parse.quote(str(authority), safe='')}?{query}")
        status, body = self._call("GET", url)
        if status != 200 or body.get("status") != "success":
            return False
        return (body.get("data") or {}).get("status") == "completed"


# ---------------------------------------------------------------------------
# Generic JSON gateways (obscure providers -- verify before activation)
# ---------------------------------------------------------------------------

class _GenericJsonGateway(_BaseGateway):
    """Generic JSON create/verify shape for providers without stable
    public API documentation.

    WARNING: this shape is a documented *convention*, not a verified
    provider contract.  Before activating any subclass, verify the
    endpoint paths, field names, amount unit and success codes
    against the provider's own documentation and a live test payment,
    then set ``base_url`` accordingly.  Until both an API key and a
    ``base_url`` are configured the driver raises GatewayError, so an
    unverified provider can never silently take (or fake) a payment.

    Create: POST {base_url}/create
        {api_key, amount_toman, amount, order_id, callback_url,
         description}
        -> {status: "success"|"ok"|true, redirect_url|url|payment_url,
            authority|track_id|trans_id|id|token}
        (``amount`` mirrors ``amount_toman``; if the provider bills
        in rial, that conversion must be added when verifying.)
    Verify: POST {base_url}/verify
        {api_key, authority, amount_toman, amount, order_id}
        -> {status: "success"|"ok"|true} or {code: 0|100|1} or
           {paid: true}; anything else is not paid.  If the response
        carries an ``amount``/``amount_toman`` it must match.
    """
    name = "generic"
    base_url = ""  # must be configured after verifying provider docs

    def __init__(self, api_key="", transport=None, base_url=None):
        super().__init__(api_key, transport, base_url)
        self.api_key = self.credential

    def _require_ready(self):
        self._require_credential()
        if not getattr(self, "base_url", ""):
            raise GatewayError(
                f"{self.name}: base_url not configured -- verify this "
                f"provider's API documentation before activation")

    @staticmethod
    def _success(body) -> bool:
        status = body.get("status")
        if status is True or (isinstance(status, str)
                              and status.lower() in ("success", "ok",
                                                     "paid", "completed")):
            return True
        if body.get("paid") is True or body.get("success") is True:
            return True
        return _as_int(body.get("code")) in (0, 1, 100) \
            and "code" in body

    def create_payment(self, order, callback_url):
        self._require_ready()
        amount = self._amount_toman(order)
        status, body = self._call(
            "POST", self.base_url + "/create",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json_body={"api_key": self.api_key,
                       "amount_toman": amount,
                       "amount": amount,
                       "order_id": self._order_id(order),
                       "callback_url": callback_url,
                       "description": self._description(order)})
        data = body.get("data") if isinstance(body.get("data"), dict) \
            else body
        redirect = next((data[k] for k in
                         ("redirect_url", "url", "payment_url", "link")
                         if data.get(k)), None)
        authority = next((data[k] for k in
                          ("authority", "track_id", "trans_id", "id",
                           "token", "invoice_id")
                          if data.get(k) not in (None, "")), None)
        if (status not in (200, 201)
                or not (self._success(body) or self._success(data))
                or not redirect or authority is None):
            raise GatewayError(
                f"{self.name}: payment creation rejected (HTTP {status}); "
                f"verify the provider API shape before activation")
        return str(redirect), str(authority)

    def verify_payment(self, authority, order):
        self._require_ready()
        amount = self._amount_toman(order)
        status, body = self._call(
            "POST", self.base_url + "/verify",
            headers={"Authorization": f"Bearer {self.api_key}"},
            json_body={"api_key": self.api_key,
                       "authority": str(authority),
                       "amount_toman": amount,
                       "amount": amount,
                       "order_id": self._order_id(order)})
        if status != 200:
            return False
        data = body.get("data") if isinstance(body.get("data"), dict) \
            else body
        if not (self._success(body) or self._success(data)):
            return False
        paid = _as_int(data.get("amount_toman", data.get("amount")))
        return paid is None or paid == amount


# Each of these MUST be verified against the provider's documentation
# (endpoints, fields, amount unit, success codes) and a live test
# payment before activation; see _GenericJsonGateway.
class CubePayGateway(_GenericJsonGateway):
    name = "cubepay"; label = "CubePay"


class BluePalGateway(_GenericJsonGateway):
    name = "bluepal"; label = "BluePal"


class TronadoGateway(_GenericJsonGateway):
    name = "tronado"; label = "Tronado"


class TonPayGateway(_GenericJsonGateway):
    name = "tonpay"; label = "TonPay"


class AtlasPayGateway(_GenericJsonGateway):
    name = "atlaspay"; label = "AtlasPay"


class RialitGateway(_GenericJsonGateway):
    name = "rialit"; label = "Rialit"


class TetheraminatorGateway(_GenericJsonGateway):
    name = "tetheraminator"; label = "Tetheraminator"


class VarizaGateway(_GenericJsonGateway):
    name = "variza"; label = "Variza"


class AbanGateway(_GenericJsonGateway):
    name = "aban"; label = "آبان"


class ForapGateway(_GenericJsonGateway):
    name = "forap"; label = "Forap"


# ---------------------------------------------------------------------------
# Registries
# ---------------------------------------------------------------------------

_ALL = (ZarinPalGateway, ZibalGateway, NextPayGateway,
        AqayePardakhtGateway, CubePayGateway, BluePalGateway,
        NowPaymentsGateway, PlisioGateway, TronadoGateway,
        TonPayGateway, AtlasPayGateway, RialitGateway,
        TetheraminatorGateway, VarizaGateway, AbanGateway, ForapGateway)

GATEWAY_CLASSES = {cls.name: cls for cls in _ALL}

#: Admin-panel settings key holding each gateway's credential.
#: ZarinPal/Zibal take a merchant id and AqayePardakht a pin (matching
#: the keys already defined in bot.py); the rest take an API key.
GATEWAY_SETTING_KEYS = {
    "zarinpal": "gateway_zarinpal_merchant",
    "zibal": "gateway_zibal_merchant",
    "aqayepardakht": "gateway_aqayepardakht_pin",
    **{name: f"gateway_{name}_api_key" for name in GATEWAY_CLASSES
       if name not in ("zarinpal", "zibal", "aqayepardakht")},
}


# ---------------------------------------------------------------------------
# webapp.py callback glue
# ---------------------------------------------------------------------------

_AUTHORITY_KEYS = ("Authority", "authority", "trackId", "track_id",
                   "token", "trans_id", "transid", "payment_id",
                   "invoice_id", "txn_id")


def get_gateway(name, shop):
    """Configured driver for *name* via the shop, or None."""
    if name not in GATEWAY_CLASSES:
        return None
    try:
        return shop.gateway_driver(name)
    except Exception:
        return None


def verify_callback(name, params, shop):
    """Verify a gateway callback through the shop (server-to-server
    inside the driver) and provision idempotently.

    Returns (ok, order_id). Callback parameters alone are never
    trusted: shop.confirm_gateway_payment re-verifies with the
    provider and checks the stored authority.
    """
    raw_order = (params.get("order") or params.get("order_id")
                 or params.get("id") or "")
    if not str(raw_order).isdigit():
        return False, None
    authority = ""
    for key in _AUTHORITY_KEYS:
        if params.get(key):
            authority = str(params[key])
            break
    ok = shop.confirm_gateway_payment(name, authority, int(raw_order))
    return bool(ok), int(raw_order)
