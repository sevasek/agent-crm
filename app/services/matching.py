"""One rule for what a search box finds, used by the partner and lead lists
and by the search in the top bar."""
import re

from app.services.phone import phone_digits, phone_matches

_PHONE_TEXT = re.compile(r"[0-9\s()+./-]+")


def _is_phone(text: str) -> bool:
    return bool(_PHONE_TEXT.fullmatch(text)) and len(phone_digits(text)) >= 3


def matcher(query):
    """`matches(phones, texts)` for a query: every word must be in one of the
    values, in any case, or the query must be part of a phone number.

    Runs in Python because SQLite's LIKE ignores case for ASCII only. The
    values are compared as plain text, so `%` and `_` are not wildcards.
    """
    # ponytail: reads every row. Fine for tens of thousands; use FTS5 beyond that.
    query = str(query or "").strip().casefold()
    words = [(word, _is_phone(word)) for word in query.split()]
    whole = _is_phone(query)

    def matches(phones, texts):
        phones = [p for p in phones if p]
        if whole and any(phone_matches(query, p) for p in phones):
            return True
        text = "\n".join(str(t) for t in (*phones, *texts) if t).casefold()
        return all(
            word in text or (number and any(phone_matches(word, p) for p in phones))
            for word, number in words
        )

    return matches
