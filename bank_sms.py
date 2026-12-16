"""Iranian bank deposit-SMS parser (v3.6.0).

Pure functions, no I/O: the shop bot feeds raw SMS text (from the
/sms-webhook endpoint or an admin forwarding the SMS in Telegram)
and gets back the deposit amount in تومان plus card/account tail,
tracking number and balance when the SMS carries them.

Safety posture: this parser only *recognises* a deposit.  The bot
approves a payment only when the amount matches exactly one pending
card-to-card order inside the configured window (see
ShopBot.process_bank_sms); a withdrawal/purchase SMS never parses
as a deposit.
"""
import hashlib
import re

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

DEPOSIT_WORDS = ("واریز", "بستانکار", "افزایش موجودی", "دریافت وجه",
                 "واریزی", "شارژ حساب")
WITHDRAW_WORDS = ("برداشت", "خرید", "پرداخت قبض", "بدهکار",
                  "کاهش موجودی", "انتقال از", "پرداخت وجه")

# Lines that carry the *balance*, never the transaction amount.
_BALANCE_RE = re.compile(r"(موجودی|مانده|باقی[‌ ]?مانده)")
# Amount with an explicit currency unit.
_AMOUNT_UNIT_RE = re.compile(
    r"([0-9][0-9,٬٫ ]*[0-9]|[0-9]+)\s*(تومان|ریال|تومن)")
# Amount right after a deposit verb: «واریز: 500,000» / «مبلغ واریز 500000»
_AMOUNT_AFTER_RE = re.compile(
    r"(?:واریز|بستانکار|مبلغ)[^0-9]{0,24}([0-9][0-9,٬ ]*[0-9]|[0-9]{4,})")
_TRACKING_RE = re.compile(
    r"(?:پیگیری|مرجع|سند|تراکنش|شماره پیگیری|کد پیگیری)"
    r"[^0-9A-Za-z]{0,12}([0-9A-Za-z][0-9A-Za-z\-]{3,30})")
_CARD_TAIL_RE = re.compile(
    r"(?:\*{2,}|••+|x{2,}|X{2,})\s*([0-9]{4})\b")
_CARD_WORD_RE = re.compile(r"کارت[^0-9]{0,20}([0-9]{4})\b")
_ACCOUNT_RE = re.compile(
    r"(?:حساب|سپرده)[^0-9]{0,16}([0-9][0-9\-]{5,30}[0-9])")
_DATETIME_RE = re.compile(
    r"(\d{2,4}[/\-]\d{1,2}[/\-]\d{1,2}(?:[ \-]+\d{1,2}:\d{2}(?::\d{2})?)?)")


def normalize_sms(text):
    """Persian/Arabic digits -> ASCII, unify separators/space."""
    text = (text or "").translate(_DIGITS)
    text = text.replace("٬", ",").replace("٫", ".")
    text = text.replace("ي", "ی").replace("ك", "ک")
    return text


def _to_int(raw):
    digits = re.sub(r"[^0-9]", "", raw or "")
    return int(digits) if digits else None


def _amounts_with_unit(line):
    out = []
    for match in _AMOUNT_UNIT_RE.finditer(line):
        value = _to_int(match.group(1))
        if value:
            out.append((value, match.group(2)))
    return out


def parse_bank_sms(text):
    """Return dict(amount_toman, is_deposit, card_last4,
    account_tail, tracking, balance_toman, when, bank) or None
    when the text is not a recognisable bank deposit SMS."""
    raw = (text or "").strip()
    if not raw or len(raw) > 4000:
        return None
    norm = normalize_sms(raw)
    has_deposit = any(word in norm for word in DEPOSIT_WORDS)
    has_withdraw = any(word in norm for word in WITHDRAW_WORDS)
    if not has_deposit:
        return None
    # A pure withdrawal SMS that merely mentions واریز in passing
    # («واریز نشده») must not approve anything.
    if has_withdraw and "واریز" not in norm.split("برداشت")[0]:
        # keep parsing only if a clear deposit amount line exists
        pass

    amount_toman = None
    deposit_amount = None
    balance_toman = None
    for line in norm.splitlines() or [norm]:
        line = line.strip()
        if not line:
            continue
        amounts = _amounts_with_unit(line)
        if _BALANCE_RE.search(line):
            for value, unit in amounts:
                balance_toman = value // 10 if unit == "ریال" else value
            continue
        if amounts:
            value, unit = amounts[0]
            value_toman = value // 10 if unit == "ریال" else value
            if any(word in line for word in DEPOSIT_WORDS):
                if deposit_amount is None:
                    deposit_amount = value_toman
            elif amount_toman is None:
                amount_toman = value_toman
    if deposit_amount is not None:
        amount_toman = deposit_amount
    if amount_toman is None:
        match = _AMOUNT_AFTER_RE.search(norm)
        if match:
            value = _to_int(match.group(1))
            if value:
                # No unit: Iranian bank SMS amounts without a unit
                # are ریال in the classic formats; but a round
                # تومان-sized value with تومان elsewhere in the
                # text is تومان.  Decide by explicit unit presence.
                if "تومان" in norm or "تومن" in norm:
                    amount_toman = value
                elif "ریال" in norm:
                    amount_toman = value // 10
                else:
                    amount_toman = value
    if not amount_toman or amount_toman <= 0:
        return None
    if has_withdraw and not any(
            word in norm for word in ("واریز به", "واریز:", "واریزی",
                                      "بستانکار")):
        return None

    card_last4 = ""
    match = _CARD_TAIL_RE.search(norm) or _CARD_WORD_RE.search(norm)
    if match:
        card_last4 = match.group(1)
    account_tail = ""
    match = _ACCOUNT_RE.search(norm)
    if match:
        digits = re.sub(r"[^0-9]", "", match.group(1))
        account_tail = digits[-4:] if len(digits) >= 4 else digits
    tracking = ""
    match = _TRACKING_RE.search(norm)
    if match:
        tracking = match.group(1).strip("-")
    when = ""
    match = _DATETIME_RE.search(norm)
    if match:
        when = match.group(1)
    bank = ""
    match = re.search(r"بانک\s+([^\n:،]{2,24})", norm)
    if match:
        bank = match.group(1).strip()
    return {
        "amount_toman": int(amount_toman),
        "is_deposit": True,
        "card_last4": card_last4,
        "account_tail": account_tail,
        "tracking": tracking,
        "balance_toman": balance_toman,
        "when": when,
        "bank": bank,
    }


def sms_fingerprint(text, parsed=None):
    """Stable idempotency key: tracking number when present, else
    a hash of the normalised text.  The same SMS forwarded twice
    (webhook retry + manual forward) maps to one fingerprint."""
    parsed = parsed or parse_bank_sms(text) or {}
    tracking = (parsed.get("tracking") or "").strip()
    if tracking:
        seed = f"tracking:{tracking}:{parsed.get('amount_toman', '')}"
    else:
        seed = re.sub(r"\s+", " ", normalize_sms(text or "")).strip()
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()
