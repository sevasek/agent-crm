"""Dates and times as people read them, for the templates.

Two kinds of value, never mixed up:

- a timestamp is stored in UTC and shown in the install's timezone (`TZ`)
- a date-only value (next action date, deadline) is a calendar date, so it is
  never converted: a conversion could move it to the day before or after

Both render a `<time datetime>` element with the full value on hover.
"""
from datetime import datetime, timedelta, timezone

from markupsafe import Markup, escape

from app.services.staleness import operator_today, operator_zone, parse_action_date


def short_date(value, this_year: int | None = None) -> str:
    """"27 Dec 2026", without the year when it is `this_year`."""
    text = f"{value.day} {value:%b}"
    return text if value.year == this_year else f"{text} {value.year}"


def _time_tag(iso: str, title: str, text: str) -> Markup:
    return Markup('<time datetime="{}" title="{}">{}</time>').format(iso, title, text)


def format_day(value) -> Markup:
    """A date-only value: "27 Dec", with the year when it isn't this year.

    A time suffix is ignored. Text that is not a date comes back as it is.
    """
    if not value:
        return Markup("")
    parsed = parse_action_date(value)
    if parsed is None:
        return escape(value)
    title = f"{parsed:%A} {parsed.day} {parsed:%B} {parsed.year}"
    return _time_tag(parsed.isoformat(), title, short_date(parsed, operator_today().year))


def format_when(value, full: bool = False, now: datetime | None = None) -> Markup:
    """A stored timestamp: "2 hours ago" within a day, then "27 Dec".

    A value with no offset is UTC. `full` shows the date and time in the text
    too, for a moment the reader has to act by. `now` is for tests.
    """
    if not value:
        return Markup("")
    text = str(value).strip()
    if len(text) == 10:
        return format_day(text)
    try:
        moment = datetime.fromisoformat(text)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        moment = moment.astimezone(timezone.utc)
        zone = operator_zone()
        local = moment.astimezone(zone)
    except (ValueError, OverflowError):
        return escape(value)
    now = now or datetime.now(timezone.utc)
    exact = f"{local.day} {local:%b} {local.year}, {local:%H:%M:%S %Z}"
    minutes = (now - moment) // timedelta(minutes=1)
    if full:
        shown = exact
    elif minutes in (-1, 0):  # -1: a clock a few seconds ahead of this one
        shown = "just now"
    elif 0 < minutes < 60:
        shown = f"{minutes} minute{'s' if minutes != 1 else ''} ago"
    elif 0 < minutes < 24 * 60:
        hours = minutes // 60
        shown = f"{hours} hour{'s' if hours != 1 else ''} ago"
    else:
        shown = short_date(local, now.astimezone(zone).year)
    return _time_tag(moment.strftime("%Y-%m-%dT%H:%M:%SZ"), exact, shown)
