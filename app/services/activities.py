import logging

from app.database import get_db
from app.services.actor import AGENT, SYSTEM, USER, as_system, current_actor
from app.services.auth import sanitize_text

VALID_TYPES = {"call", "email", "meeting", "note", "system", "research"}
SOURCE_URL_MAX = 2000

logger = logging.getLogger(__name__)


def clean_source_url(value):
    """http/https only, max 2,000 characters. Invalid input becomes None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > SOURCE_URL_MAX:
        return None
    lower = text.lower()
    if not (lower.startswith("http://") or lower.startswith("https://")):
        return None
    return text


def insert_activity(db, partner_id, deal_id, activity_type, body, source_url=None) -> int:
    """The one place that writes an activity, so every entry gets its actor. The caller commits."""
    actor = current_actor()
    if actor.type is None:
        # Better no author than a wrong one.
        logger.error("Activity written by a request with no user or API key")
    return db.execute(
        """INSERT INTO activities (partner_id, deal_id, type, body, source_url,
                                   actor_type, actor_id, actor_name, set_off_by)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (partner_id or None, deal_id, activity_type, body, source_url,
         actor.type, actor.id, actor.name, actor.set_off_by),
    ).lastrowid


def log_activity(partner_id: int, activity_type: str, body: str = "", deal_id: int = None,
                 source_url: str = None) -> int:
    """Write an activity. partner_id may be null when deal_id is set (D5).

    Raises ValueError with a code: partner_not_found, deal_mismatch, deal_partner_mismatch."""
    if activity_type not in VALID_TYPES:
        activity_type = "note"
    if not partner_id and not deal_id:
        raise ValueError("activity needs a partner_id or a deal_id")
    from app.services.deals import get_deal
    from app.services.partners import get_partner
    if partner_id and not get_partner(partner_id):
        raise ValueError("partner_not_found")
    if deal_id and partner_id:
        deal = get_deal(deal_id)
        if deal and deal.get("partner_id") and int(deal["partner_id"]) != int(partner_id):
            raise ValueError("deal_mismatch")
        if deal and not deal.get("partner_id"):
            raise ValueError("deal_partner_mismatch")  # a lead has no partner until it is converted
    url = clean_source_url(source_url)
    with get_db() as db:
        activity_id = insert_activity(
            db, partner_id, deal_id, activity_type,
            sanitize_text(body, max_len=4000, allow_newlines=True) or None, url,
        )
        db.commit()
        return activity_id


# For what the app did by itself: a webhook it sent, not the move that set it off.
log_system_activity = as_system()(log_activity)


def list_activities_for_partner(partner_id: int):
    with get_db() as db:
        rows = db.execute("""
            SELECT * FROM activities WHERE partner_id = ? ORDER BY occurred_at DESC, id DESC
        """, (partner_id,)).fetchall()
        return [dict(r) for r in rows]


def list_activities_for_deal(deal_id: int, *, research_first: bool = False):
    order = (
        "ORDER BY CASE WHEN type = 'research' THEN 0 ELSE 1 END, occurred_at DESC, id DESC"
        if research_first
        else "ORDER BY occurred_at DESC, id DESC"
    )
    with get_db() as db:
        rows = db.execute(
            f"SELECT * FROM activities WHERE deal_id = ? {order}",
            (deal_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def _recent_where(by, user_id, since):
    """(SQL, params) for the filters of `list_recent_activities`."""
    where, params = [], []
    if by == "you":
        where.append("a.actor_type = ? AND a.actor_id = ?")
        params += [USER, user_id]
    elif by in (AGENT, SYSTEM):
        where.append("a.actor_type = ?")
        params.append(by)
    if since:
        where.append("a.occurred_at >= ?")
        params.append(since)
    return ("WHERE " + " AND ".join(where) if where else ""), params


def count_recent_activities(*, by=None, user_id=None, since=None) -> int:
    """How many `list_recent_activities` would find without a limit."""
    where, params = _recent_where(by, user_id, since)
    with get_db() as db:
        return db.execute(f"SELECT COUNT(*) FROM activities a {where}", params).fetchone()[0]


def list_recent_activities(*, by=None, user_id=None, since=None, limit=50, offset=0):
    """Activity on every record, newest first, each with what a link to its record needs.

    `by` is "agent" (any API key), "system", or "you" (the user `user_id`).
    `since` is a UTC timestamp, "YYYY-MM-DD HH:MM:SS".
    """
    from app.services.deal_fields import attach_custom_fields

    where, params = _recent_where(by, user_id, since)
    with get_db() as db:
        rows = [dict(r) for r in db.execute(
            f"""SELECT a.*, p.name AS partner_name, d.type AS deal_type, d.custom_fields,
                       s.name AS service_name,
                       COALESCE(NULLIF(d.company_name, ''), NULLIF(d.contact_name, ''),
                                NULLIF(d.name, ''), NULLIF(d.email, '')) AS lead_name
                FROM activities a
                LEFT JOIN deals d ON d.id = a.deal_id
                LEFT JOIN partners p ON p.id = a.partner_id
                LEFT JOIN services s ON s.id = d.service_id
                {where}
                ORDER BY a.occurred_at DESC, a.id DESC LIMIT ? OFFSET ?""",
            (*params, limit, offset),
        ).fetchall()]
    return attach_custom_fields(rows)
