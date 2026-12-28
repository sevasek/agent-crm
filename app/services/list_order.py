"""The order of the rows on a list page."""


def sort_rows(rows, value, descending=False) -> list:
    """Rows sorted by `value(row)`. Equal rows keep the order they came in, and
    rows with no value go last in both directions."""
    pairs = [(value(row), row) for row in rows]
    filled = [pair for pair in pairs if pair[0] not in (None, "")]
    filled.sort(key=lambda pair: pair[0], reverse=descending)
    return [row for _, row in filled] + [row for found, row in pairs if found in (None, "")]
