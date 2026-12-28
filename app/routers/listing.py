"""What the list pages (Leads, Deals, Partners) share: the sort, the page, and
links that keep the filters. The markup is in templates/admin/_list.html."""
from urllib.parse import urlencode

PAGE_SIZE = 50


class ListPage:
    """`sorts` is {column: whether it runs high to low by default}. `filters`
    are (name, value) pairs as in the URL; a blank one is off."""

    def __init__(self, path, sorts, filters, *, default, sort="", direction="", page=1):
        self.path = path
        self.sorts = sorts
        self.default = default
        self.filters = [(name, value) for name, value in filters if value]
        self.sort = sort if sort in sorts else default
        self.descending = {"asc": False, "desc": True}.get(direction, sorts[self.sort])
        self.page = page

    def show(self, rows):
        """Cut every matching row down to the asked page, or the last one."""
        self.total = len(rows)
        self.pages = max(1, -(-self.total // PAGE_SIZE))
        self.page = min(max(self.page, 1), self.pages)
        start = (self.page - 1) * PAGE_SIZE
        shown = rows[start:start + PAGE_SIZE]
        self.first, self.last = start + 1, start + len(shown)
        return shown

    def order(self, sort=None, descending=None):
        """The sort as URL parameters. The default needs none."""
        if sort is None:
            sort, descending = self.sort, self.descending
        pairs = [("sort", sort)] if sort != self.default else []
        if descending != self.sorts[sort]:
            pairs.append(("dir", "desc" if descending else "asc"))
        return pairs

    def url(self, page=1, order=None, **changes):
        """This list with some filters changed: `tag=""` drops one, a list repeats it."""
        pairs = [(k, v) for k, v in self.filters if k not in changes]
        for name, value in changes.items():
            pairs += [(name, v) for v in ([value] if isinstance(value, str) else value) if v]
        pairs += self.order() if order is None else order
        if page > 1:
            pairs.append(("page", page))
        return self.path + (f"?{urlencode(pairs, safe=":")}" if pairs else "")

    def sort_url(self, column):
        """A column's header link: sort by it, or turn the order around."""
        turn = column == self.sort
        return self.url(order=self.order(column, not self.descending if turn else self.sorts[column]))

    @property
    def clear_url(self):
        return self.url(**{name: "" for name, _ in self.filters})
