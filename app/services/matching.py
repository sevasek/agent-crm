"""One rule for what a search box finds, used by the partner and lead lists
and by the search in the top bar."""
import re
import unicodedata
from itertools import groupby

from app.services.phone import phone_digits, phone_matches

_PHONE_TEXT = re.compile(r"[0-9\s()+./-]+")
# ‘ and ´ only inside a word, as in O´Brien: on their own they are not letters.
_APOSTROPHE = re.compile(r"’|(?<=\w)[‘´](?=\w)")
# Longer queries are cut here, so every search has the same limit.
MAX_QUERY = 100


def fold(value) -> str:
    """Text for comparing: no case, no accents, and one kind of apostrophe."""
    text = str(value or "")
    if not text.isascii():
        text = unicodedata.normalize("NFKD", _APOSTROPHE.sub("'", text))
        text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold()


def _digits_match(words, names, phones):
    """True if these neighbouring words of digits are one phone number, with
    words of the name before or after it, or whole phone numbers and words of
    the name. Reads the words once: it does not try ways to split them."""
    def is_phone(text, shortest=3):
        return len(phone_digits(text)) >= shortest and any(phone_matches(text, p) for p in phones)

    start, end = 0, len(words)
    while start < end and words[start] in names:
        start += 1
    while end > start and words[end - 1] in names:
        end -= 1
    rest = words[start:end]
    if not rest or any(is_phone(text) for text in {" ".join(words), " ".join(rest)}):
        return True
    # A short word counts only in the name: 570 is in many phone numbers.
    return all(w in names or is_phone(w, 6) for w in rest)


def matcher(query):
    """`matches(phones, texts)` for a query: every word must be in one of the
    values. Neighbouring words of digits can also be a phone number.

    Runs in Python because SQLite's LIKE ignores case for ASCII only. The
    values are compared as plain text, so `%` and `_` are not wildcards.
    A blank query matches everything. Only the first MAX_QUERY characters count.
    """
    # ponytail: reads every row. Fine for tens of thousands; use FTS5 beyond that.
    query = str(query or "").strip()[:MAX_QUERY]
    folded = fold(query).split()
    if query and not folded:
        return lambda phones, texts: False  # only accents: nothing to look for
    plain, numbers = [], []
    for phone_like, words in groupby(folded, key=lambda w: bool(_PHONE_TEXT.fullmatch(w))):
        words = list(words)
        has_digits = phone_like and phone_digits("".join(words))
        (numbers.append if has_digits else plain.extend)(words)

    # One or two digits find a phone number only when nothing else is typed:
    # "unit 5" is not every unit with a 5 in its number.
    digits_only = "" if plain else " ".join(folded)

    def matches(phones, texts):
        phones = [p for p in phones if p]
        if digits_only and any(digits_only in p for p in phones):
            return True
        names = fold("\n".join([str(t) for t in texts if t]))
        if plain:
            text = names + "\n" + fold("\n".join(phones))
            for word in plain:
                if word not in text:
                    return False
        for words in numbers:
            if not _digits_match(words, names, phones):
                return False
        return True

    return matches
