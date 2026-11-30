"""/api/v1 partner metrics: list one partner's snapshots, append snapshots.

Recording only appends; history is never updated or deleted.
"""

from pydantic import Field

from app.routers.api_common import (
    ApiModel, DB_MAX, DbInt, DEFAULT_LIMIT, LimitQ, OffsetQ, Out, api_router, json_error, slice_page,
)
from app.services.partner_metrics import (
    ERROR_MESSAGES, latest_snapshots, list_snapshots, record_snapshots,
)
from app.services.partners import get_partner

router = api_router(tags=["partner-metrics"])


class Snapshot(Out):
    id: int
    partner_id: int
    metric_key: str
    numeric_value: int | float | None = None
    text_value: str | None = None
    source: str
    captured_at: str


class SnapshotList(Out):
    partner_id: int
    snapshots: list[Snapshot]
    latest: list[Snapshot]
    has_more: bool


class SnapshotsCreated(Out):
    snapshots: list[Snapshot]


class SnapshotIn(ApiModel):
    partner_id: int = Field(ge=1, le=DB_MAX)
    metric_key: str
    source: str
    numeric_value: float | None = None
    text_value: str | None = None
    captured_at: str | None = None


class SnapshotsIn(ApiModel):
    """1 to 50 snapshots, for one partner or several. All or nothing."""
    snapshots: list[SnapshotIn]


def _fail(code, **extra):
    messages = {**ERROR_MESSAGES, "partner_not_found": "No partner with that id."}
    extra = {k: v for k, v in extra.items() if v is not None}
    return json_error(code, 422, message=messages.get(code, code), **extra)


@router.get("/partners/{partner_id}/metrics", response_model=SnapshotList)
def list_partner_metrics(
    partner_id: DbInt,
    metric_key: str | None = None,
    captured_after: str | None = None,
    captured_before: str | None = None,
    latest_only: bool = False,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """The partner's own snapshots, newest first. `latest` is the newest row of each metric key inside the filter; `latest_only=true` returns just those as `snapshots`. Dates are inclusive and a date alone covers that whole day."""
    if not get_partner(partner_id):
        return json_error("not_found", 404)
    filters = {
        "metric_key": metric_key or None,
        "captured_after": captured_after,
        "captured_before": captured_before,
    }
    latest, error = latest_snapshots(partner_id, **filters)
    if error:
        return _fail(error)
    rows = latest
    if not latest_only:
        rows, error = list_snapshots(partner_id, **filters)
        if error:
            return _fail(error)
    page, has_more = slice_page(rows, limit, offset)
    return {"partner_id": partner_id, "snapshots": page, "latest": latest, "has_more": has_more}


@router.post("/partner-metrics", status_code=201, response_model=SnapshotsCreated)
def record_partner_metrics(body: SnapshotsIn):
    """Append snapshots (one reading is a list of one). Each needs `partner_id`, `metric_key`, `source` and a `numeric_value` and/or `text_value`; `captured_at` defaults to now. All or nothing: a bad item writes none, and the error carries its `index`."""
    rows, fail = record_snapshots([s.model_dump(exclude_unset=True) for s in body.snapshots])
    if fail:
        extra = {"index": fail.get("index")}
        if fail["error"] == "not_found":
            return _fail("partner_not_found", partner_id=fail.get("partner_id"), **extra)
        return _fail(fail["error"], **extra)
    return {"snapshots": rows}
