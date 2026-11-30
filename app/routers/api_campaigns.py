"""/api/v1 campaigns: list, read (with metrics), create, update, archive, unarchive.

Campaigns are records (`write`): the web pages only need a login, not admin.
Membership is the deal tag `campaign:<slug>`; this router never edits tags directly.
Only the service's slug rename does, so the rule that `campaign:` tags are not renamed
or deleted as plain tags stays intact.
"""

from typing import Annotated, Literal

from pydantic import BeforeValidator

from app.routers.api_common import (
    ApiModel, DbInt, DEFAULT_LIMIT, LimitQ, OffsetQ, Out, api_router, json_error, slice_page,
)
from app.services.campaign_metrics_adapter import metrics_for_campaign, summary_from_metrics
from app.services.campaigns import (
    ERROR_MESSAGES, archive_campaign, create_campaign, get_campaign,
    list_campaign_deals, list_campaigns, unarchive_campaign, update_campaign,
)
from app.services.catalog import get_service_by_slug

router = api_router(tags=["campaigns"])

_STATUS_CODE = {"not_found": 404, "duplicate_slug": 409}


def _lower(value):
    """Empty means no filter."""
    return (value.strip().lower() or None) if isinstance(value, str) else value

# Filters are case-insensitive like MCP, and listed in OpenAPI. Kept in step with the service by a test.
StatusQ = Annotated[
    Literal["draft", "active", "paused", "completed", "archived"] | None, BeforeValidator(_lower),
]
PeriodQ = Annotated[Literal["week", "month", "year"] | None, BeforeValidator(_lower)]


class CampaignBrief(Out):
    id: int
    name: str | None = None
    slug: str | None = None
    status: str | None = None


class CampaignListRow(CampaignBrief):
    win_loss: dict | None = None


class CampaignList(Out):
    campaigns: list[CampaignListRow]
    has_more: bool


class CampaignOne(Out):
    campaign: CampaignBrief


class CampaignDetail(CampaignOne):
    metrics: dict
    deals: list[dict]


class CampaignArchived(CampaignOne):
    closed_deal_ids: list[int]


class CampaignCreate(ApiModel):
    name: str
    slug: str | None = None
    audience: str | None = None
    angle: str | None = None
    opener: str | None = None
    channel: str | None = None
    status: str | None = None
    start_date: str | None = None
    deadline: str | None = None
    service_id: DbInt | None = None
    service_slug: str | None = None
    offer_id: DbInt | None = None
    target_leads: DbInt | None = None
    target_contacts: DbInt | None = None
    target_conversations: DbInt | None = None
    target_advanced: DbInt | None = None
    target_won: DbInt | None = None
    target_won_value: float | None = None


class CampaignUpdate(ApiModel):
    """Only the fields you send change; `null` clears an optional field. `slug` renames the
    campaign and rewrites the `campaign:` tag on every linked deal. `name`, `slug` and `status`
    cannot be null."""
    name: str = None  # not nullable: an explicit null is a 422
    slug: str = None
    status: str = None
    audience: str | None = None
    angle: str | None = None
    opener: str | None = None
    channel: str | None = None
    start_date: str | None = None
    deadline: str | None = None
    service_id: DbInt | None = None
    service_slug: str | None = None
    offer_id: DbInt | None = None
    target_leads: DbInt | None = None
    target_contacts: DbInt | None = None
    target_conversations: DbInt | None = None
    target_advanced: DbInt | None = None
    target_won: DbInt | None = None
    target_won_value: float | None = None


class ArchiveBody(ApiModel):
    close_untouched: bool = False


def _fail(code):
    return json_error(code, _STATUS_CODE.get(code, 422), message=ERROR_MESSAGES.get(code, code))


def _fields(body, *, creating):
    """Service fields from a body, with service_slug resolved to service_id. (fields, error code)."""
    sent = body.model_dump(exclude_unset=True)
    fields = {k: v for k, v in sent.items() if k != "service_slug"}
    if creating:
        fields.pop("name", None)
    if "service_slug" in sent:
        slug = (sent["service_slug"] or "").strip().lower()
        if slug:
            service = get_service_by_slug(slug)
            if not service:
                return None, "invalid_service"
            fields["service_id"] = service["id"]
        elif "service_id" not in sent:
            fields["service_id"] = None
    return fields, None


@router.get("/campaigns", response_model=CampaignList)
def list_campaigns_endpoint(
    status: StatusQ = None,
    include_archived: bool = False,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """Campaigns with win/loss, percent complete and pace. Archived ones are left out unless `status=archived` or `include_archived=true`."""
    rows, has_more = slice_page(
        list_campaigns(status=status, include_archived=include_archived), limit, offset,
    )
    out = []
    for campaign in rows:
        summary = summary_from_metrics(metrics_for_campaign(campaign))
        out.append({
            **{k: campaign[k] for k in (
                "id", "name", "slug", "tag", "status", "channel", "start_date", "deadline",
            )},
            "win_loss": {
                "won": summary["won"],
                "lost": summary["lost"],
                "disqualified": summary["disqualified"],
                "open": summary["open"],
                "label": summary["win_loss_label"],
                "win_rate": summary["win_rate"],
            },
            "pct_complete": summary["pct_complete"],
            "pace": summary["pace"],
        })
    return {"campaigns": out, "has_more": has_more}


@router.get("/campaigns/{campaign_id}", response_model=CampaignDetail)
def read_campaign(campaign_id: DbInt, period: PeriodQ = None):
    """One campaign with its results, targets, pacing and deals (the campaign page's numbers). `period` (week, month or year) adds the breakdown; without it `periods` is null."""
    campaign = get_campaign(campaign_id)
    if not campaign:
        return _fail("not_found")
    deals = [{
        "id": d["id"],
        "type": d.get("type"),
        "name": d.get("display_name"),
        "stage": d.get("stage"),
        "outcome": d.get("outcome"),
        "active": d.get("active"),
        "value_estimate": d.get("value_estimate"),
        "partner_id": d.get("partner_id"),
        "service_id": d.get("service_id"),
    } for d in list_campaign_deals(campaign["slug"])]
    return {
        "campaign": campaign,
        "metrics": metrics_for_campaign(campaign, period=period),
        "deals": deals,
    }


@router.post("/campaigns", status_code=201, response_model=CampaignOne)
def create_campaign_endpoint(body: CampaignCreate):
    """Create a campaign. `slug` defaults from the name. Deals already tagged `campaign:<slug>` are in it."""
    name = body.name.strip()
    if not name:
        return _fail("name_required")
    fields, error = _fields(body, creating=True)
    if error:
        return _fail(error)
    created, error = create_campaign(name, **fields)
    if error:
        return _fail(error)
    return {"campaign": created}


@router.patch("/campaigns/{campaign_id}", response_model=CampaignOne)
def update_campaign_endpoint(campaign_id: DbInt, body: CampaignUpdate):
    """Update a campaign. Send `slug` to rename it (rewrites the tag on every linked deal)."""
    if not get_campaign(campaign_id):
        return _fail("not_found")
    fields, error = _fields(body, creating=False)
    if error:
        return _fail(error)
    if not fields:
        return json_error("no_fields", 422)
    updated, error = update_campaign(campaign_id, **fields)
    if error:
        return _fail(error)
    return {"campaign": updated}


@router.post("/campaigns/{campaign_id}/archive", response_model=CampaignArchived)
def archive_campaign_endpoint(campaign_id: DbInt, body: ArchiveBody | None = None):
    """Archive a campaign (hidden from the list by default). `close_untouched=true` also marks its open records that only have system entries lost with the reason "Campaign cancelled"; records anyone worked on stay open."""
    updated, closed, error = archive_campaign(
        campaign_id, close_untouched=bool(body and body.close_untouched),
    )
    if error:
        return _fail(error)
    return {"campaign": updated, "closed_deal_ids": closed}


@router.post("/campaigns/{campaign_id}/unarchive", response_model=CampaignOne)
def unarchive_campaign_endpoint(campaign_id: DbInt):
    """Set an archived campaign back to `paused`. Records closed by the archive stay lost."""
    updated, error = unarchive_campaign(campaign_id)
    if error:
        return _fail(error)
    return {"campaign": updated}
