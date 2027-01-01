"""Deal tags — labels on a lead or an opportunity, including campaign slugs.

A tag is a lowercase slug of letters, digits, hyphens and colons, for example
`campaign:example-2026-09`, `clinic`, `referral`. Stored in
`deal_tags` (deal_id, tag), not as a column on `deals`.

Every tag is also a row in `tags` (description, pill colour). Applying a
tag never fails for want of a definition: every write to deal_tags goes
through `define_tags`, which adds a blank one.
"""
import json
import re
from datetime import datetime, timezone

from app.database import get_db
from app.services.auth import sanitize_text

# One or more alphanumerics, then optional :segment or -segment repeats.
# Rejects leading/trailing separators and empty segments (`campaign:`, `a--b`).
_TAG_RE = re.compile(r"^[a-z0-9]+(?:[:\-][a-z0-9]+)*$")
TAG_MAX_LEN = 80
TAG_DESCRIPTION_MAX_LEN = 300
MAX_TAGS = 50
CAMPAIGN_PREFIX = "campaign:"
TAG_HELP = (
    "Tags are lowercase slugs of letters, digits, hyphens and colons "
    "(for example campaign:example-2026-09, clinic, referral)."
)


def is_valid_tag(tag: str) -> bool:
    if not tag or len(tag) > TAG_MAX_LEN:
        return False
    return bool(_TAG_RE.match(tag))


def normalize_tag(value):
    """Lowercase and validate. Returns the slug, or None if it cannot be a tag."""
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    if not is_valid_tag(text):
        return None
    return text


def campaign_tag_from_external_ref(external_ref):
    """A `campaign:` slug stored in external_ref, or None.

    The stored external_ref is not rewritten. Only the lowercased form is
    considered, and only when that form is itself a valid tag.
    """
    if not isinstance(external_ref, str):
        return None
    candidate = external_ref.strip().lower()
    if not candidate.startswith(CAMPAIGN_PREFIX):
        return None
    if not is_valid_tag(candidate):
        return None
    return candidate


def parse_tag_list(value):
    """Coerce a tag list for a write.

    None means the caller omitted tags → (None, None).
    A string is comma-separated (the admin form). An array is used as-is.
    Case is normalized. Returns (tags, error_message).
    """
    if value is None:
        return None, None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return [], None
        value = [part.strip() for part in text.split(",") if part.strip()]
    if not isinstance(value, list):
        return None, f"tags must be an array of strings. {TAG_HELP}"
    if len(value) > MAX_TAGS:
        return None, f"At most {MAX_TAGS} tags."
    out = []
    for item in value:
        if not isinstance(item, str):
            return None, f"Invalid tag {item!r}. {TAG_HELP}"
        tag = normalize_tag(item)
        if not tag:
            shown = item.strip() if isinstance(item, str) else item
            return None, f"Invalid tag {shown!r}. {TAG_HELP}"
        if tag not in out:
            out.append(tag)
    return out, None


def tags_from_lead(raw):
    """Ingest: a list of tags, dropping anything that is not a valid slug.

    None (missing, or not a list) means leave the lead or opportunity tags alone.
    An empty list adds nothing. Never raises.
    """
    if not isinstance(raw, list):
        return None
    out = []
    for item in raw:
        if not isinstance(item, str):
            continue
        tag = normalize_tag(item)
        if tag and tag not in out:
            out.append(tag)
        if len(out) >= MAX_TAGS:
            break
    return out


def coerce_tag_filter(tags):
    """Return (wanted_tags, impossible).

    None / empty means no filter. An invalid tag matches nothing, so the
    caller should return an empty list rather than ignore the filter.
    """
    if tags is None or tags == "" or tags == []:
        return [], False
    if isinstance(tags, str):
        tags = [tags]
    if not isinstance(tags, (list, tuple)):
        return [], True
    wanted = []
    for raw in tags:
        if not isinstance(raw, str):
            return [], True
        tag = normalize_tag(raw)
        if not tag:
            return [], True
        if tag not in wanted:
            wanted.append(tag)
    return wanted, False


def tags_for_deal(deal_id: int) -> list:
    with get_db() as db:
        rows = db.execute(
            "SELECT tag FROM deal_tags WHERE deal_id = ? ORDER BY tag",
            (deal_id,),
        ).fetchall()
    return [row["tag"] for row in rows]


def tags_for_deals(deal_ids) -> dict:
    ids = [int(i) for i in deal_ids if i]
    if not ids:
        return {}
    with get_db() as db:
        rows = db.execute(
            "SELECT deal_id, tag FROM deal_tags WHERE deal_id IN (SELECT value FROM json_each(?)) ORDER BY tag",
            (json.dumps(ids),),  # one parameter: SQLite limits how many a query can have
        ).fetchall()
    grouped = {deal_id: [] for deal_id in ids}
    for row in rows:
        grouped.setdefault(row["deal_id"], []).append(row["tag"])
    return grouped


def attach_tags(deals) -> list:
    """Set deal['tags'] to a list (empty when the lead or opportunity has none)."""
    if not deals:
        return deals
    grouped = tags_for_deals([d["id"] for d in deals if d.get("id")])
    for deal in deals:
        deal["tags"] = grouped.get(deal["id"], [])
    return deals


def _now() -> str:
    return datetime.now(timezone.utc).replace(tzinfo=None).isoformat()


def define_tags(db, tags) -> None:
    """Add a blank definition for each tag that has none. Caller commits."""
    now = _now()
    db.executemany(
        "INSERT OR IGNORE INTO tags (tag, created_at, updated_at) VALUES (?, ?, ?)",
        [(tag, now, now) for tag in tags],
    )


def _touch_deal(db, deal_id: int) -> None:
    db.execute(
        "UPDATE deals SET updated_at = ? WHERE id = ?",
        (_now(), deal_id),
    )


def apply_deal_tags(deal_id: int, *, replace=None, add=None, remove=None):
    """Replace and/or merge tags. None means that operation was not requested.

    `replace` runs first, then `add`, then `remove`, so a tag listed in both
    add and remove ends up removed. Returns an error code or None.
    """
    if replace is None and not add and not remove:
        return None
    with get_db() as db:
        exists = db.execute("SELECT 1 FROM deals WHERE id = ?", (deal_id,)).fetchone()
        if not exists:
            return "not_found"
        define_tags(db, [*(replace or []), *(add or [])])
        if replace is not None:
            db.execute("DELETE FROM deal_tags WHERE deal_id = ?", (deal_id,))
            for tag in replace:
                db.execute(
                    "INSERT INTO deal_tags (deal_id, tag) VALUES (?, ?)",
                    (deal_id, tag),
                )
        for tag in add or []:
            db.execute(
                "INSERT OR IGNORE INTO deal_tags (deal_id, tag) VALUES (?, ?)",
                (deal_id, tag),
            )
        if remove:
            placeholders = ",".join("?" * len(remove))
            db.execute(
                f"DELETE FROM deal_tags WHERE deal_id = ? AND tag IN ({placeholders})",
                (deal_id, *remove),
            )
        _touch_deal(db, deal_id)
        db.commit()
    return None


def add_deal_tags(deal_id: int, tags) -> None:
    """Merge tags onto a lead or opportunity. Used by lead ingest. Ignores an unknown id."""
    if not tags:
        return
    apply_deal_tags(deal_id, add=list(tags))


def list_tags() -> list:
    """Tags currently in use, with how many active leads and opportunities carry each one."""
    with get_db() as db:
        rows = db.execute(
            """SELECT deal_tags.tag AS tag, COUNT(*) AS count
               FROM deal_tags
               JOIN deals ON deals.id = deal_tags.deal_id
               WHERE deals.active = 1
               GROUP BY deal_tags.tag
               ORDER BY deal_tags.tag"""
        ).fetchall()
    return [{"tag": row["tag"], "count": row["count"]} for row in rows]


def tag_colors() -> dict:
    """Palette slot name -> the slot (light/dark hex). Lazy import: the
    palette lives with the tag pill colours in the admin router."""
    from app.routers.admin import _PALETTE_SLOTS
    return {slot["name"]: slot for slot in _PALETTE_SLOTS}


def list_tag_definitions() -> list:
    """Every defined tag with its description and colour.

    `count` is active leads and opportunities, including won opportunities
    (as in list_tags); `total` includes lost and merged ones, which a
    rename or delete also changes.
    """
    with get_db() as db:
        rows = db.execute(
            """SELECT tags.tag, tags.description, tags.color,
                      COALESCE(SUM(deals.active = 1), 0) AS count,
                      COUNT(deals.id) AS total
               FROM tags
               LEFT JOIN deal_tags ON deal_tags.tag = tags.tag
               LEFT JOIN deals ON deals.id = deal_tags.deal_id
               GROUP BY tags.tag ORDER BY tags.tag"""
        ).fetchall()
    return [dict(row) for row in rows]


def define_tag(tag, *, description=None, color=None, set_color=False):
    """Create a tag or update its description / colour.

    None description leaves it as it is. `color` is a palette slot name, or
    None / "" for the neutral pill; it is only written when `set_color`.
    Returns (definition, error_code).
    """
    slug = normalize_tag(tag)
    if not slug:
        return None, "invalid_tag"
    if description is not None and not isinstance(description, str):
        return None, "invalid_description"
    if set_color:
        color = color or None
        if color is not None and (not isinstance(color, str) or color not in tag_colors()):
            return None, "invalid_color"
    with get_db() as db:
        define_tags(db, [slug])
        if description is not None:
            db.execute("UPDATE tags SET description = ?, updated_at = ? WHERE tag = ?",
                       (sanitize_text(description, max_len=TAG_DESCRIPTION_MAX_LEN), _now(), slug))
        if set_color:
            db.execute("UPDATE tags SET color = ?, updated_at = ? WHERE tag = ?",
                       (color, _now(), slug))
        db.commit()
    return next(t for t in list_tag_definitions() if t["tag"] == slug), None


def tag_in_use(db, tag) -> bool:
    return db.execute("SELECT 1 FROM tags WHERE tag = ?", (tag,)).fetchone() is not None


def move_tag(db, old: str, new: str) -> None:
    """Rename `old` to `new` on every lead and opportunity and in `tags`. Caller commits.

    When `new` already exists this is a merge: a lead or opportunity that
    had both keeps one row, and `new` keeps its own description and colour.
    """
    if old == new:
        return
    db.execute(
        """DELETE FROM deal_tags
           WHERE tag = ?
             AND deal_id IN (SELECT deal_id FROM deal_tags WHERE tag = ?)""",
        (old, new),
    )
    db.execute("UPDATE deal_tags SET tag = ? WHERE tag = ?", (new, old))
    if tag_in_use(db, new):
        db.execute("DELETE FROM tags WHERE tag = ?", (old,))
    else:
        db.execute("UPDATE tags SET tag = ?, updated_at = ? WHERE tag = ?", (new, _now(), old))


def rename_tag(old, new, *, merge=False):
    """Rename a tag. Returns (merged, error_code).

    If `new` exists the rename is a merge and needs merge=True, otherwise
    the error is "exists" and nothing changes.
    """
    old_slug, new_slug = normalize_tag(old), normalize_tag(new)
    if not old_slug or not new_slug:
        return False, "invalid_tag"
    # campaign:<slug> is campaign membership; renaming it here would orphan
    # the campaign's leads and opportunities. Campaign renames go through update_campaign.
    if old_slug.startswith(CAMPAIGN_PREFIX) or new_slug.startswith(CAMPAIGN_PREFIX):
        return False, "campaign_tag"
    with get_db() as db:
        if not tag_in_use(db, old_slug):
            return False, "not_found"
        if old_slug == new_slug:
            return False, None
        exists = tag_in_use(db, new_slug)
        if exists and not merge:
            return False, "exists"
        move_tag(db, old_slug, new_slug)
        db.commit()
    return exists, None


def delete_tag(tag):
    """Remove a tag from every lead and opportunity and drop its definition.
    Returns (number of records it was removed from, error_code)."""
    slug = normalize_tag(tag) or ""
    if slug.startswith(CAMPAIGN_PREFIX):
        return 0, "campaign_tag"  # would empty the campaign; see rename_tag
    with get_db() as db:
        removed = db.execute("DELETE FROM deal_tags WHERE tag = ?", (slug,)).rowcount
        db.execute("DELETE FROM tags WHERE tag = ?", (slug,))
        db.commit()
    return removed, None


def backfill_campaign_tags(db) -> int:
    """Copy `campaign:` external_refs onto tags. Leaves external_ref unchanged.

    Idempotent (INSERT OR IGNORE). Returns how many tag rows were inserted.
    """
    rows = db.execute(
        """SELECT id, external_ref FROM deals
           WHERE external_ref IS NOT NULL AND external_ref != ''"""
    ).fetchall()
    inserted = 0
    for row in rows:
        tag = campaign_tag_from_external_ref(row["external_ref"])
        if not tag:
            continue
        cursor = db.execute(
            "INSERT OR IGNORE INTO deal_tags (deal_id, tag) VALUES (?, ?)",
            (row["id"], tag),
        )
        inserted += cursor.rowcount
    return inserted
