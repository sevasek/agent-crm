"""Follow-up reminder / staleness gate on `deals.next_action_date`.

Same pattern as the daily engagement-gate used elsewhere in our stack, ported
onto this app's deals: a daily check against an explicit clock (here,
`next_action_date`) rather than a learned reminder.
Open opportunities whose date is today or earlier fail the gate; a one-shot
system activity is logged per due-date so re-running the cron is idempotent.
Due leads appear on Today and are not logged by this gate.

"Today" is the operator's calendar (UTC by default, overridable
via `TZ`), not the container's implicit UTC.

See docs/DATA_MODEL.md → Follow-ups.
"""

import logging
import os
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.database import get_db
from app.services.activities import insert_activity
from app.services.actor import as_system
from app.services.auth import sanitize_text
from app.services.deals import list_deals
from app.services import pipeline_stages

DUE = "due"
OVERDUE = "overdue"
DUE_GATE_PREFIX = "due-gate:"
# A deal or lead that can have a follow-up: not lost, merged or won.
_IS_OPEN = """active = 1
    AND IFNULL(stage, '') NOT IN (SELECT key FROM pipeline_stages WHERE is_won = 1)"""

logger = logging.getLogger(__name__)


def operator_zone():
    """Operator timezone from `TZ`. Invalid or missing values fall back to UTC.

    Campaign pacing and the follow-up gate both use this, so "today" is the
    same calendar on both.
    """
    name = os.getenv("TZ", "UTC")
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, Exception):
        logger.warning("Invalid TZ %r; using UTC", name)
        return ZoneInfo("UTC")


def operator_today():
    """Calendar date in the operator timezone — not UTC, not the host cron's TZ."""
    return datetime.now(operator_zone()).date()


def parse_action_date(value):
    """`YYYY-MM-DD`, optionally with a time suffix. None if missing/garbage."""
    if not value:
        return None
    text = str(value).strip().replace("/", "-")[:10]
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return None


def due_gate_key(action_date: date, status: str) -> str:
    """Stable idempotency token, independent of the human-readable sentence."""
    return f"{DUE_GATE_PREFIX}{action_date.isoformat()}:{status}"


def due_activity_prose(action_date: date, status: str) -> str:
    iso = action_date.isoformat()
    if status == DUE:
        return f"Follow-up due today ({iso})"
    return f"Follow-up overdue: next action was due {iso}"


def due_activity_body(action_date: date, status: str) -> str:
    return f"{due_gate_key(action_date, status)}\n{due_activity_prose(action_date, status)}"


def activity_display_body(body: str) -> str:
    """Hide the due-gate marker on the partner timeline."""
    if not body:
        return ""
    first, _, rest = body.partition("\n")
    if first.startswith(DUE_GATE_PREFIX):
        return rest
    return body


def deal_due_status(deal, today=None, action_date=None, won_stage_keys=None,
                    closed_stage_keys=None):
    """`due` / `overdue` / None. Won or lost (active=0) deals are not gated.

    Open is active = 1 and the stage is not is_won.
    `closed_stage_keys` is accepted for older callers and treated as won keys
    when `won_stage_keys` is omitted.
    """
    if not deal.get("active", 1):
        return None
    if won_stage_keys is None:
        won_stage_keys = (
            closed_stage_keys
            if closed_stage_keys is not None
            else pipeline_stages.won_stage_keys()
        )
    if deal.get("stage") in won_stage_keys:
        return None
    if action_date is None:
        action_date = parse_action_date(deal.get("next_action_date"))
    if action_date is None:
        return None
    today = today or operator_today()
    if action_date < today:
        return OVERDUE
    if action_date == today:
        return DUE
    return None


def annotate_deal(deal, today=None, won_stage_keys=None, closed_stage_keys=None):
    today = today or operator_today()
    if won_stage_keys is None:
        won_stage_keys = (
            closed_stage_keys
            if closed_stage_keys is not None
            else pipeline_stages.won_stage_keys()
        )
    action_date = parse_action_date(deal.get("next_action_date"))
    status = deal_due_status(deal, today=today, action_date=action_date, won_stage_keys=won_stage_keys)
    days_overdue = (today - action_date).days if action_date and status else None
    annotated = dict(deal)
    annotated["action_date"] = action_date
    annotated["due_status"] = status
    annotated["days_overdue"] = days_overdue
    if "outcome" not in annotated:
        from app.services.deal_outcome import deal_outcome
        outcome = deal_outcome(annotated, won_stage_keys=won_stage_keys)
        annotated["outcome"] = outcome
        annotated["is_disqualified"] = outcome == "disqualified"
    return annotated


def annotate_deals(deals, today=None):
    today = today or operator_today()
    won = pipeline_stages.won_stage_keys()
    from app.services.deal_outcome import attach_outcomes
    attach_outcomes(deals, won_stage_keys=won)
    return [annotate_deal(d, today=today, won_stage_keys=won) for d in deals]


def list_due_deals(today=None, stage=None, owner_key=None, service_slug=None, tags=None,
                   type="opportunity", include_lost=False, custom_fields=None):
    """Open deals whose `next_action_date` is today or earlier, oldest date first.

    `stage` is applied in SQL via list_deals, so `?due=1&stage=qualified`
    stays qualified-only. `owner_key` / `service_slug` / `tags` /
    `custom_fields` likewise.
    `tags` matches deals that carry every listed tag.
    """
    today = today or operator_today()
    won = pipeline_stages.won_stage_keys()
    due = []
    for deal in list_deals(
        stage=stage or None, owner_key=owner_key, service_slug=service_slug, tags=tags,
        type=type, include_lost=include_lost, custom_fields=custom_fields,
    ):
        annotated = annotate_deal(deal, today=today, won_stage_keys=won)
        if annotated["due_status"]:
            due.append(annotated)
    due.sort(key=lambda d: (
        d.get("action_date") or date.max,
        (d.get("partner_name") or "").lower(),
        d["id"],
    ))
    return due


def next_follow_ups(limit: int, today=None):
    """The `limit` oldest due follow-ups of deals and leads, and how many are due:
    (rows, {"opportunity": n, "lead": n}). Same rule as `list_due_deals`, but it
    looks up names and details only for the rows it returns."""
    today = today or operator_today()
    with get_db() as db:
        rows = db.execute(
            f"""SELECT id, type, next_action_date FROM deals
                WHERE {_IS_OPEN} AND next_action_date IS NOT NULL AND next_action_date != ''"""
        ).fetchall()
    # Many records share a date, and parsing is the slow part.
    dates = {text: parse_action_date(text) for text in {row["next_action_date"] for row in rows}}
    counts = {"opportunity": 0, "lead": 0}
    due = []
    for row in rows:
        day = dates[row["next_action_date"]]
        if day and day <= today:
            counts[row["type"]] += 1
            due.append((day, row["id"]))
    ids = [deal_id for _day, deal_id in sorted(due)[:limit]]
    if not ids:  # list_deals reads an empty list as "any deal"
        return [], counts
    found = {d["id"]: d for d in annotate_deals(list_deals(deal_ids=ids, type="all"), today=today)}
    return [found[deal_id] for deal_id in ids if deal_id in found], counts


def change_follow_up(deal_id: int, seen, move_to: str = None):
    """Move the next action of a deal or lead to the date `move_to`, or complete
    it: clear it, and leave a note on the timeline saying what was done.

    `seen` is the (next_action, next_action_date) the person was looking at. The
    change is refused if either was changed since, or if the record is no longer
    open: returns "changed", "closed" (won, lost or merged) or "not_found", else
    None. A repeat, such as a double-click, is fine and logs no second note.
    """
    action, day = seen
    wanted = (action, move_to) if move_to else ("", "")
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    with get_db() as db:
        # One statement checks and writes, so no other change can come between.
        changed = db.execute(
            f"""UPDATE deals SET next_action = ?, next_action_date = ?, updated_at = ?
                WHERE id = ? AND IFNULL(next_action, '') = ? AND IFNULL(next_action_date, '') = ?
                  AND {_IS_OPEN}""",
            (wanted[0] or None, wanted[1] or None, now, deal_id, action, day),
        ).rowcount
        deal = db.execute(
            f"SELECT partner_id, next_action, next_action_date, {_IS_OPEN} AS is_open FROM deals WHERE id = ?",
            (deal_id,),
        ).fetchone()
        if not deal:
            return "not_found"
        if not deal["is_open"]:
            return "closed"
        if not changed and wanted != (deal["next_action"] or "", deal["next_action_date"] or ""):
            return "changed"
        if changed and not move_to and any(seen):
            insert_activity(db, deal["partner_id"], deal_id, "note", sanitize_text(
                "Follow-up done" + (f": {action}" if action else "") + (f" (due {day})" if day else ""),
                max_len=4000, allow_newlines=True,
            ))
        db.commit()
    return None


def _already_logged(db, deal_id: int, action_date: date, status: str) -> bool:
    key = due_gate_key(action_date, status)
    legacy = due_activity_prose(action_date, status)
    row = db.execute(
        """SELECT id FROM activities
           WHERE deal_id = ? AND type = 'system'
             AND (body LIKE ? OR body = ?)
           LIMIT 1""",
        (deal_id, key + "%", legacy),
    ).fetchone()
    return row is not None


@as_system()
def run_staleness_gate(today=None):
    """Log a one-shot activity per due/overdue deal and return the current set.

    Re-running against the same `next_action_date` does not duplicate the
    activity. Changing the date (or the deal becoming due then overdue on a
    later day) produces a new key, so a new activity is allowed. Dedup is the
    `due-gate:` marker, not the display sentence. Check+insert share one
    IMMEDIATE transaction so overlapping cron/manual runs cannot double-log.
    """
    today = today or operator_today()
    due = list_due_deals(today=today)
    logged_ids = []
    for deal in due:
        action_date = deal.get("action_date") or parse_action_date(deal.get("next_action_date"))
        if action_date is None:
            continue
        status = deal["due_status"]
        body = due_activity_body(action_date, status)
        with get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            if _already_logged(db, deal["id"], action_date, status):
                continue
            insert_activity(
                db, deal["partner_id"], deal["id"], "system",
                sanitize_text(body, max_len=4000, allow_newlines=True),
            )
            db.commit()
        logged_ids.append(deal["id"])
    return {"due": due, "logged_ids": logged_ids}
