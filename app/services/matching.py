"""One rule for what a search box finds, used by the partner and lead lists
and by the search in the top bar."""
import re
import unicodedata
from itertools import groupby

from app.services.phone import phone_digits, phone_matches

_PHONE_TEXT = re.compile(r"[0-9\s()+./-]+")


def _is_phone(text: str) -> bool:
    return bool(_PHONE_TEXT.fullmatch(text)) and len(phone_digits(text)) >= 3


def fold(value) -> str:
    """Text for comparing: no case, no accents, and one kind of apostrophe."""
    text = str(value or "")
    if not text.isascii():
        text = unicodedata.normalize("NFKD", text.replace("\u2019", "'"))
        text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold()


def matcher(query):
    """`matches(phones, texts)` for a query: every word must be in one of the
    values. Neighbouring words of digits can also be one phone number.

    Runs in Python because SQLite's LIKE ignores case for ASCII only. The
    values are compared as plain text, so `%` and `_` are not wildcards.
    """
    # ponytail: reads every row. Fine for tens of thousands; use FTS5 beyond that.
    terms = []  # (words, the phone number they may be)
    for digits, words in groupby(fold(query).split(), key=lambda w: bool(_PHONE_TEXT.fullmatch(w))):
        words = list(words)
        number = " ".join(words) if digits else ""
        terms.append((words, number if _is_phone(number) else ""))

    def matches(phones, texts):
        phones = [p for p in phones if p]
        text = fold("\n".join(str(t) for t in (*phones, *texts) if t))
        return all(
            all(word in text for word in words)
            or (number and any(phone_matches(number, p) for p in phones))
            for words, number in terms
        )

    return matches
