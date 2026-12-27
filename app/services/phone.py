import re
from functools import lru_cache


def to_tel_href(phone: str) -> str:
    """`tel:` URIs can't carry raw spaces/punctuation from free-text phone
    fields — keep only digits and a single leading `+` (a stray `+` further
    in, e.g. a typo like "0400+111", is dropped rather than kept mid-number)."""
    phone = phone or ""
    digits = re.sub(r"[^0-9+]", "", phone)
    if digits.startswith("+"):
        digits = "+" + digits[1:].replace("+", "")
    else:
        digits = digits.replace("+", "")
    return f"tel:{digits}"


def phone_digits(phone: str) -> str:
    """Digits only — used to match scraped phones that differ in spaces/dashes."""
    return re.sub(r"[^0-9]", "", phone or "")


def has_callable_phone(phone: str) -> bool:
    """True if the sanitized phone has at least one digit — a phone field
    like "---" or "(ext)" sanitizes to nothing dialable."""
    return bool(phone_digits(phone))


@lru_cache(maxsize=1024)  # a search compares the same few numbers over and over
def _dialled(phone) -> str:
    """The digits, without the (0) of "+61 (0)412 ...", not dialled after a country code."""
    return phone_digits((phone or "").replace("(0)", ""))


def phone_matches(typed: str, stored: str) -> bool:
    """True if `typed` is part of `stored`, however either is punctuated.

    A leading 0 and a country code count as the same: 0412 345 678 finds
    +61 412 345 678, and the other way round. There is no list of country
    codes, so with a code typed against a number stored without one, only the
    whole number matches.
    """
    has_code = (stored or "").strip().startswith(("+", "00"))
    typed, stored = _dialled(typed), _dialled(stored)
    if not typed or not stored:
        return False
    if typed in stored:
        return True
    typed_local, stored_local = typed.lstrip("0"), stored.lstrip("0")
    # The start of a number, such as 0412: only straight after a country code,
    # which has one to three digits.
    if has_code and typed.startswith("0") and typed_local and any(
            stored_local.startswith(typed_local, code) for code in (1, 2, 3)):
        return True
    return (len(typed_local) >= 6 and typed_local in stored) or (
        not has_code and len(stored_local) >= 8 and typed.endswith(stored_local))
