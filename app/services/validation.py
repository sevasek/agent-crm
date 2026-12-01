"""Shared field checks for the service layer, so the UI, REST and scripts get the same rules."""
import math
import re
from datetime import date

MONEY_MAX = 1e15  # far above any real deal; keeps sums of many values finite


class InvalidInput(ValueError):
    """A field failed validation. `code` is the named error (`invalid_date`, `invalid_money`)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def clean_date(value):
    """None or blank -> None; `YYYY-MM-DD` -> itself; anything else raises `invalid_date`."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            raise ValueError
        date.fromisoformat(text)
    except ValueError:
        raise InvalidInput("invalid_date") from None
    return text


def clean_money(value):
    """None or blank -> None; a finite number in [0, MONEY_MAX] -> float; else raises `invalid_money`."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise InvalidInput("invalid_money") from None
    if isinstance(value, bool) or not math.isfinite(number) or not 0 <= number <= MONEY_MAX:
        raise InvalidInput("invalid_money")
    return number


def lenient_date(value):
    """For lenient ingest paths: an ISO date from anything `parse_action_date` reads
    (datetimes, `2026/9/1`), or None."""
    from app.services.staleness import parse_action_date
    parsed = parse_action_date(value)
    return parsed.isoformat() if parsed else None


def drop_invalid(clean, value):
    """For lenient ingest paths: the cleaned value, or None when it is invalid."""
    try:
        return clean(value)
    except InvalidInput:
        return None


# Form-error text, shared by the admin pages.
MESSAGES = {
    "invalid_date": "Dates must be YYYY-MM-DD.",
    "invalid_money": "Amounts must be between 0 and 1,000,000,000,000,000.",
}
