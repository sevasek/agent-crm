"""Permanent delete of a partner or a deal record (#209). Also the privacy-erasure path.

Rules (see docs/DATA_MODEL.md "Deleting records"):
- A delete that would orphan records the caller did not name is refused. The
  error code says why and the counts say how much.
- `cascade=True` removes the record's own dependents: activities, delegated
  tasks, tags, metric snapshots.
- Child deals (`parent_deal_id`) and a company's people (`parent_id`) are
  never removed implicitly. Delete or detach them first.
- Another partner's records are never deleted. A deal merged into a deleted
  deal keeps its row; only its `merged_into_id` pointer is cleared. The ids of
  such rows, and of records a deleted deal was merged into (which may hold
  copied contact fields), are returned so the operator can erase them by id.

Each function returns (result, error). On success `error` is None and `result`
is {"deleted": counts, "merge_sources_unlinked": ids, "merge_targets": ids}. On
a refusal `result` is the counts that blocked it. The whole call runs in one
write transaction, checks included.
"""

from app.database import get_db
from app.services.deals import _compact_board_order


def _marks(ids) -> str:
    return ",".join("?" * len(ids))


def _scalar(db, sql, params) -> int:
    return db.execute(sql, params).fetchone()[0]


def _column(db, sql, params) -> list:
    return [r[0] for r in db.execute(sql, params)]


def _own_merged_sources(db, ids: set, partner_id) -> set:
    """`ids` plus deals merged into them that belong to the same partner, transitively."""
    ids = set(ids)
    if not partner_id:
        return ids
    while True:
        found = set(_column(
            db,
            f"SELECT id FROM deals WHERE partner_id = ? AND merged_into_id IN ({_marks(ids)})",
            [partner_id, *ids],
        )) - ids
        if not found:
            return ids
        ids |= found


def _outside_children(db, ids: set) -> int:
    """Deals not in `ids` whose parent is in `ids`."""
    marks = _marks(ids)
    return _scalar(
        db,
        f"SELECT COUNT(*) FROM deals WHERE parent_deal_id IN ({marks}) AND id NOT IN ({marks})",
        list(ids) + list(ids),
    )


def _merge_links(db, ids: set):
    """(ids outside `ids` merged into them, ids outside `ids` that they were merged into)."""
    ids_l, marks = list(ids), _marks(ids)
    sources = _column(
        db, f"SELECT id FROM deals WHERE merged_into_id IN ({marks}) AND id NOT IN ({marks})",
        ids_l + ids_l)
    targets = _column(
        db, f"SELECT DISTINCT merged_into_id FROM deals WHERE id IN ({marks}) "
            f"AND merged_into_id IS NOT NULL AND merged_into_id NOT IN ({marks})",
        ids_l + ids_l)
    return sources, targets


def _dependents(db, ids: set, partner_id=None) -> dict:
    """Non-zero counts of rows that hang off these deals (and the partner, if any)."""
    ids_l, marks = list(ids), _marks(ids)
    by_partner = " OR partner_id = ?" if partner_id else ""
    extra = [partner_id] if partner_id else []
    counts = {
        "activities": _scalar(
            db, f"SELECT COUNT(*) FROM activities WHERE deal_id IN ({marks}){by_partner}", ids_l + extra),
        "delegated_tasks": _scalar(
            db, f"SELECT COUNT(*) FROM delegated_tasks WHERE deal_id IN ({marks}){by_partner}", ids_l + extra),
        "deal_tags": _scalar(db, f"SELECT COUNT(*) FROM deal_tags WHERE deal_id IN ({marks})", ids_l),
    }
    if partner_id:
        counts["partner_tags"] = _scalar(
            db, "SELECT COUNT(*) FROM partner_tags WHERE partner_id = ?", (partner_id,))
        counts["metric_snapshots"] = _scalar(
            db, "SELECT COUNT(*) FROM partner_metric_snapshots WHERE partner_id = ?", (partner_id,))
    return {k: v for k, v in counts.items() if v}


def _remove(db, ids: set, partner_id=None) -> None:
    ids_l, marks = list(ids), _marks(ids)
    boards = db.execute(
        f"SELECT DISTINCT stage, active FROM deals WHERE type = 'opportunity' AND id IN ({marks})", ids_l,
    ).fetchall()
    by_partner = " OR partner_id = ?" if partner_id else ""
    extra = [partner_id] if partner_id else []
    db.execute(
        f"UPDATE deals SET merged_into_id = NULL WHERE merged_into_id IN ({marks}) AND id NOT IN ({marks})",
        ids_l + ids_l)
    db.execute(f"DELETE FROM activities WHERE deal_id IN ({marks}){by_partner}", ids_l + extra)
    db.execute(f"DELETE FROM delegated_tasks WHERE deal_id IN ({marks}){by_partner}", ids_l + extra)
    db.execute(f"DELETE FROM deal_tags WHERE deal_id IN ({marks})", ids_l)
    db.execute(f"DELETE FROM deals WHERE id IN ({marks})", ids_l)
    if partner_id:
        db.execute("DELETE FROM partner_tags WHERE partner_id = ?", (partner_id,))
        db.execute("DELETE FROM partner_metric_snapshots WHERE partner_id = ?", (partner_id,))
        db.execute("DELETE FROM partners WHERE id = ?", (partner_id,))
    for row in boards:
        _compact_board_order(db, row["stage"], active=row["active"])
    db.commit()


def delete_deal(deal_id: int, *, cascade: bool = False):
    """Delete one lead or opportunity. Errors: not_found, has_child_deals, has_dependents."""
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT partner_id FROM deals WHERE id = ?", (deal_id,)).fetchone()
        if not row:
            return None, "not_found"
        # Merged duplicates of the same partner are the deal's own; others are only unlinked.
        ids = _own_merged_sources(db, {deal_id}, row["partner_id"])
        children = _outside_children(db, ids)
        if children:
            return {"child_deals": children}, "has_child_deals"
        sources, targets = _merge_links(db, ids)
        counts = _dependents(db, ids)
        if len(ids) > 1:
            counts["merged_deals"] = len(ids) - 1
        if sources:
            counts["merge_sources_unlinked"] = len(sources)
        if counts and not cascade:
            return counts, "has_dependents"
        _remove(db, ids)
        return {
            "deleted": {"deals": len(ids), **{k: v for k, v in counts.items() if k != "merge_sources_unlinked"}},
            "merge_sources_unlinked": sources, "merge_targets": targets,
        }, None


def delete_partner(partner_id: int, *, cascade: bool = False):
    """Delete one partner. Errors: not_found, has_people, has_child_deals, has_dependents.

    Cascade removes every deal record linked to the partner by `partner_id`
    (leads included) and all their dependents. Nothing keyed to the partner
    survives. A lead that only shares the partner's email, or one of another
    partner that was merged into these deals, is not deleted (see module doc).
    """
    with get_db() as db:
        db.execute("BEGIN IMMEDIATE")
        if not db.execute("SELECT 1 FROM partners WHERE id = ?", (partner_id,)).fetchone():
            return None, "not_found"
        people = _scalar(db, "SELECT COUNT(*) FROM partners WHERE parent_id = ?", (partner_id,))
        if people:
            return {"people": people}, "has_people"
        ids = set(_column(db, "SELECT id FROM deals WHERE partner_id = ?", (partner_id,)))
        sources, targets = [], []
        if ids:
            children = _outside_children(db, ids)
            if children:
                return {"child_deals": children}, "has_child_deals"
            sources, targets = _merge_links(db, ids)
        # id 0 never exists, so an empty deal set still matches by partner_id.
        counts = _dependents(db, ids or {0}, partner_id)
        if ids:
            counts = {"deals": len(ids), **counts}
        blocking = dict(counts)
        if sources:
            blocking["merge_sources_unlinked"] = len(sources)
        if blocking and not cascade:
            return blocking, "has_dependents"
        _remove(db, ids or {0}, partner_id)
        return {"deleted": counts, "merge_sources_unlinked": sources, "merge_targets": targets}, None
