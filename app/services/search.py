"""The search in the top bar: partners, leads, deals and campaigns."""
from app.database import get_db
from app.services import deal_fields
from app.services.campaigns import list_campaigns
from app.services.deals import list_deals
from app.services.matching import MAX_QUERY, fold, matcher
from app.services.partners import list_partners

KINDS = ("partners", "leads", "deals", "campaigns")
PER_KIND = 5
ONE_KIND = 200


def _partners(query, limit):
    rows = list_partners(query)
    # list_partners sorts by name. Names that start with the query come first.
    rows.sort(key=lambda p: not fold(p["name"]).startswith(fold(query)))
    return len(rows), rows[:limit]


def deal_search_values(row, card_title):
    """(phones, texts) of a deal or lead, for `matcher`: what finds it here and on the board."""
    return (row["phone"], row["partner_phone"]), (
        row["name"], row["contact_name"], row["company_name"], row["email"], row["website"],
        row["partner_name"], row["partner_email"], row["partner_company"], card_title,
    )


def _deals(query, limit, record_type):
    """Open records first, then lost, then merged, newest change first."""
    title = deal_fields.title_field()
    matches = matcher(query)
    with get_db() as db:
        rows = db.execute("""
            SELECT d.id, d.name, d.contact_name, d.company_name, d.email, d.phone, d.website,
                   d.custom_fields, p.name AS partner_name, p.email AS partner_email,
                   p.phone AS partner_phone, company.name AS partner_company
            FROM deals d
            LEFT JOIN partners p ON p.id = d.partner_id
            LEFT JOIN partners company ON company.id = p.parent_id
            WHERE d.type = ?
            ORDER BY d.merged_into_id IS NOT NULL, d.active DESC, d.updated_at DESC, d.id DESC
        """, (record_type,)).fetchall()
    found = [
        row for row in rows
        if matches(*deal_search_values(
            row, deal_fields.load_values(dict(row)).get(title["key"]) if title else None))
    ]
    shown = found[:limit]
    if not shown:
        return 0, []
    full = {
        d["id"]: d for d in
        list_deals(type=record_type, include_lost=True, deal_ids=[row["id"] for row in shown])
    }
    return len(found), [full[row["id"]] for row in shown if row["id"] in full]


def _campaigns(query, limit):
    matches = matcher(query)
    rows = [c for c in list_campaigns(include_archived=True) if matches((), (c["name"], c["slug"]))]
    return len(rows), rows[:limit]


_FINDERS = {
    "partners": _partners,
    "leads": lambda query, limit: _deals(query, limit, "lead"),
    "deals": lambda query, limit: _deals(query, limit, "opportunity"),
    "campaigns": _campaigns,
}


def search_all(query, kind=None):
    """{"query", "kind", "total", "groups": [{"kind", "total", "rows"}]}, without empty groups.

    A few of each kind, or up to ONE_KIND of the kind asked for.
    """
    query = " ".join(str(query or "").split())[:MAX_QUERY]
    kind = kind if kind in KINDS else None
    groups = []
    for name in ((kind,) if kind else KINDS) if query else ():
        total, rows = _FINDERS[name](query, ONE_KIND if kind else PER_KIND)
        if total:
            groups.append({"kind": name, "total": total, "rows": rows})
    return {"query": query, "kind": kind, "total": sum(g["total"] for g in groups), "groups": groups}
