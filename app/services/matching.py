"""One rule for what a search box finds, used by the partner and lead lists
and by the search in the top bar."""
import re
import unicodedata
from itertools import groupby

from app.services.phone import phone_digits, phone_matches

_PHONE_TEXT = re.compile(r"[0-9\s()+./-]+")
# ‘ and ´ only inside a word, as in O´Brien: on their own they are not letters.
_APOSTROPHE = re.compile(r"’|(?<=\w)[‘´](?=\w)")
# A group of digit words is one number, or it splits into words and whole
# numbers. Shorter parts of a number don't count in a split: 0491, 570 and 157
# are each somewhere in 0491 570 156.
_PART_MIN, _PART_MAX = 6, 20


def fold(value) -> str:
    """Text for comparing: no case, no accents, and one kind of apostrophe."""
    text = str(value or "")
    if not text.isascii():
        text = unicodedata.normalize("NFKD", _APOSTROPHE.sub("'", text))
        text = "".join(c for c in text if not unicodedata.combining(c))
    return text.casefold()


def _phone_runs(words):
    """For each word, [(end, "0412 345 678")]: the runs from there that may be a phone number."""
    runs = []
    for start in range(len(words)):
        found = []
        for end in range(start + 1, len(words) + 1):
            run = " ".join(words[start:end])
            digits = len(phone_digits(run))
            if digits > _PART_MAX:
                break
            if digits >= _PART_MIN or (digits >= 3 and end - start == len(words)):
                found.append((end, run))
        runs.append(found)
    return runs


def _fits(words, runs, text, phones):
    """True if the words split into runs that are each a word in the text or a phone number."""
    reached = {0}
    for start, word in enumerate(words):
        if start not in reached:
            continue
        if word in text:
            reached.add(start + 1)
        for end, run in runs[start]:
            if end not in reached and any(phone_matches(run, p) for p in phones):
                reached.add(end)
    return len(words) in reached


def matcher(query):
    """`matches(phones, texts)` for a query: every word must be in one of the
    values. Neighbouring words of digits can also be one phone number.

    Runs in Python because SQLite's LIKE ignores case for ASCII only. The
    values are compared as plain text, so `%` and `_` are not wildcards.
    A blank query matches everything.
    """
    # ponytail: reads every row. Fine for tens of thousands; use FTS5 beyond that.
    folded = fold(query).split()
    if not folded and str(query or "").strip():
        return lambda phones, texts: False  # only accents: nothing to look for
    plain = [word for word in folded if not _PHONE_TEXT.fullmatch(word)]
    numbers = []
    for digits, words in groupby(folded, key=lambda word: bool(_PHONE_TEXT.fullmatch(word))):
        if digits:
            words = list(words)
            numbers.append((words, _phone_runs(words)))

    def matches(phones, texts):
        phones = [p for p in phones if p]
        text = fold("\n".join([str(t) for t in (*phones, *texts) if t]))
        for word in plain:
            if word not in text:
                return False
        for words, runs in numbers:
            if not _fits(words, runs, text, phones):
                return False
        return True

    return matches
