"""The pipeline board: which deals it shows, and what each column adds up to."""
from app.services import pipeline_stages
from app.services.deals import list_deals
from app.services.matching import matcher
from app.services.search import deal_search_values
from app.services.staleness import annotate_deals


def _shown(filters):
    """The deals on the board under `filters` (q, tag, owner, service, due, lost), in card order."""
    filters = filters or {}
    lost = bool(filters.get("lost"))
    deals = list_deals(
        tags=[filters["tag"]] if filters.get("tag") else None,
        owner_key=filters.get("owner"), service_slug=filters.get("service"),
        include_lost=lost, order="board",
    )
    if lost:
        deals = [d for d in deals if not d["active"]]
    if filters.get("q"):
        matches = matcher(filters["q"])
        deals = [d for d in deals if matches(*deal_search_values(d, d["card_title"]))]
    deals = annotate_deals(deals)
    if filters.get("due"):
        deals = [d for d in deals if d["due_status"]]
    return deals


def board_columns(filters=None):
    """One column per stage, and the services and owners there are to filter by.

    A column's `total` adds up the values of the deals shown in it. A deal
    without a value adds nothing and is counted in `without_value`. A value of
    0 is a value.
    """
    # ponytail: loads every deal to count children and list the filter choices,
    # in a fixed number of queries. Use COUNT/DISTINCT queries if it gets slow.
    everything = list_deals(include_lost=True)
    children = {}
    for d in everything:
        if d["active"] and d["parent_deal_id"]:
            children[d["parent_deal_id"]] = children.get(d["parent_deal_id"], 0) + 1
    by_stage = {}
    for d in _shown(filters):
        d["child_count"] = children.get(d["id"], 0)
        by_stage.setdefault(d["stage"], []).append(d)
    columns = []
    for stage in pipeline_stages.list_stages():
        deals = by_stage.get(stage["key"], [])
        values = [d["value_estimate"] for d in deals if d["value_estimate"] is not None]
        columns.append({
            "stage": stage, "deals": deals,
            "total": sum(values), "without_value": len(deals) - len(values),
        })
    choices = {
        "services": sorted({(d["service_name"], d["service_slug"]) for d in everything if d["service_slug"]}),
        "owners": sorted({d["owner_key"] for d in everything if d["owner_key"]}),
    }
    return columns, choices


def full_position(deal_id, stage, position, filters):
    """Where a card dropped at `position` among the cards on screen belongs
    among all open deals of the stage. Under a filter, the two differ."""
    if position is None:
        return None
    everyone = [d["id"] for d in list_deals(stage=stage, order="board") if d["id"] != deal_id]
    shown = [d["id"] for d in _shown({**(filters or {}), "lost": ""}) if d["stage"] == stage and d["id"] != deal_id]
    if not shown:
        return len(everyone)
    if position >= len(shown):
        return everyone.index(shown[-1]) + 1
    return everyone.index(shown[max(position, 0)])
