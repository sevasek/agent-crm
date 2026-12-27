"""/api/v1 activities (list, log) and the call workflow (call queue, call outcome, due follow-ups)."""

from typing import Annotated, Literal

from fastapi import Query

from pydantic import Field

from app.routers.api_common import (
    ApiModel, DB_MAX, DbInt, DEFAULT_LIMIT, LimitQ, OffsetQ, Out, api_router, json_error, slice_page,
)
from app.serialize import activity_brief, deal_brief
from app.services import pipeline_stages
from app.services.activities import (
    VALID_TYPES, list_activities_for_deal, list_activities_for_partner, log_activity,
)
from app.services.auth import clean_owner_key
from app.services.call_queue import CALL_QUEUE_LIMIT, list_todays_calls
from app.services.campaigns import get_campaign, get_campaign_by_slug
from app.services.deals import CALL_OUTCOMES, get_deal, record_call_outcome
from app.services.partners import get_partner
from app.services.staleness import list_due_deals

router = api_router(tags=["activities"])
calls_router = api_router(tags=["calls"])

# `system` is reserved for the app.
ActivityType = Literal[tuple(sorted(VALID_TYPES - {"system"}))]
CallOutcome = Literal[tuple(key for key, _label, _target in CALL_OUTCOMES)]


_ACTIVITY_ERRORS = {
    "partner_not_found": "No partner with that id.",
    "deal_mismatch": "That deal does not belong to this partner.",
    "deal_partner_mismatch": "That deal has no partner (a lead); log it against the deal alone.",
}


class ActivityOne(Out):
    activity: dict


class ActivityList(Out):
    activities: list[dict]
    has_more: bool


class ActivityCreate(ApiModel):
    """Pass deal_id, partner_id, or both (the deal must belong to the partner)."""
    body: str
    type: ActivityType = "note"
    deal_id: int | None = Field(default=None, ge=1, le=DB_MAX)
    partner_id: int | None = Field(default=None, ge=1, le=DB_MAX)
    source_url: str | None = None  # http(s), max 2000 characters; anything else is dropped


class CallQueueOut(Out):
    calls: list[dict]
    campaign: str | None = None


class CallOutcomeBody(ApiModel):
    outcome: CallOutcome
    note: str = ""


class CallOutcomeOut(Out):
    deal: dict
    outcome: str


class FollowupsOut(Out):
    deals: list[dict]
    has_more: bool


@router.get("/activities", response_model=ActivityList)
def list_activities_endpoint(
    deal_id: Annotated[int | None, Query(ge=1, le=DB_MAX)] = None, partner_id: Annotated[int | None, Query(ge=1, le=DB_MAX)] = None,
    limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0,
):
    """Timeline for a deal or a partner, newest first. `deal_id` wins if both are sent."""
    if deal_id:
        if not get_deal(deal_id):
            return json_error("not_found", 404)
        rows = list_activities_for_deal(deal_id)
    elif partner_id:
        if not get_partner(partner_id):
            return json_error("not_found", 404)
        rows = list_activities_for_partner(partner_id)
    else:
        return json_error("id_required", 422, message="Pass partner_id or deal_id.")
    page, has_more = slice_page(rows, limit, offset)
    return {"activities": [activity_brief(a) for a in page], "has_more": has_more}


@router.post("/activities", status_code=201, response_model=ActivityOne)
def log_activity_endpoint(body: ActivityCreate):
    """Append a timeline entry. With only deal_id, the partner is taken from the deal."""
    text = body.body.strip()
    if not text:
        return json_error("body_required", 422, message="body is required.")
    partner_id = body.partner_id
    if body.deal_id is None and partner_id is None:
        return json_error("id_required", 422, message="Pass partner_id or deal_id.")
    if body.deal_id:
        deal = get_deal(body.deal_id)
        if not deal:
            return json_error("deal_not_found", 422, message="No deal with that id.")
        partner_id = partner_id or deal.get("partner_id")
    try:
        activity_id = log_activity(
            partner_id, body.type, text, deal_id=body.deal_id, source_url=(body.source_url or "").strip() or None,
        )
    except ValueError as exc:
        code = str(exc)
        return json_error(code, 422, message=_ACTIVITY_ERRORS.get(code, code))
    rows = list_activities_for_deal(body.deal_id) if body.deal_id else list_activities_for_partner(partner_id)
    match = next((a for a in rows if a["id"] == activity_id), None)
    return {"activity": activity_brief(match) or {"id": activity_id}}


@calls_router.get("/calls/queue", response_model=CallQueueOut)
def call_queue_endpoint(
    limit: LimitQ = CALL_QUEUE_LIMIT,
    stage: str | None = None,
    service_slug: str | None = None,
    source_prefix: str | None = None,
    include_new: bool = False,
    owner_key: str | None = None,
    campaign: str | None = None,
    campaign_id: DbInt | None = None,
):
    """Today's calls: opportunities with a dialable phone, ranked by call-priority score. The default pool is the
    qualified stages; `stage` replaces it and `include_new` adds the default stage. `campaign` (slug) or
    `campaign_id` keeps deals tagged `campaign:<slug>`. Leads are not included. A top-N list, so no offset."""
    stage = (stage or "").strip() or None
    if stage and not pipeline_stages.get_stage(stage):
        return json_error("invalid_stage", 422, message=f"Unknown stage {stage!r}")
    campaign_slug = None
    if campaign_id is not None or (campaign or "").strip():
        found = get_campaign(campaign_id) if campaign_id is not None else get_campaign_by_slug(campaign)
        if not found:
            return json_error("not_found", 404, message="No such campaign.")
        campaign_slug = found["slug"]
    rows = list_todays_calls(
        limit=limit, stage=stage, service_slug=(service_slug or "").strip().lower() or None,
        source_prefix=(source_prefix or "").strip() or None, include_new=include_new,
        owner_key=clean_owner_key(owner_key), campaign_slug=campaign_slug,
    )
    rows = [row for row in rows if row.get("type") != "lead" and row.get("active", 1)]
    return {
        "calls": [{
            "rank": row.get("rank"),
            "score": row.get("score"),
            "reasons": row.get("reasons"),
            "deal": deal_brief(row),
            "partner_name": row.get("partner_name"),
            "partner_phone": row.get("partner_phone"),
            "partner_email": row.get("partner_email"),
            "service_name": row.get("service_name"),
            "days_in_qualified": row.get("days_in_qualified"),
        } for row in rows],
        "campaign": campaign_slug,
    }


@calls_router.post("/deals/{deal_id}/call-outcome", response_model=CallOutcomeOut)
def call_outcome_endpoint(deal_id: DbInt, body: CallOutcomeBody):
    """Log a live-call result and move the deal per the configured outcomes. `no_answer` leaves the stage alone."""
    deal = get_deal(deal_id)
    if not deal:
        return json_error("not_found", 404)
    if deal.get("type") == "lead":
        return json_error("not_an_opportunity", 409, message="Call outcomes only apply to opportunities.")
    if not deal.get("active", 1):
        return json_error("deal_lost", 409, message="This deal record is lost.")
    if not record_call_outcome(deal_id, body.outcome, note=body.note):
        return json_error("outcome_failed", 409, message="Could not record that call outcome.")
    return {"deal": deal_brief(get_deal(deal_id)), "outcome": body.outcome}


@calls_router.get("/followups", response_model=FollowupsOut)
def due_followups_endpoint(
    stage: str | None = None,
    owner_key: str | None = None,
    service_slug: str | None = None,
    record_type: Annotated[str, Query(alias="type", pattern="^(opportunity|lead|all)$")] = "all",
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """Open leads and opportunities whose next_action_date is today or earlier, oldest first."""
    stage = (stage or "").strip() or None
    if stage and not pipeline_stages.get_stage(stage):
        return json_error("invalid_stage", 422, message=f"Unknown stage {stage!r}")
    rows = list_due_deals(
        stage=stage, owner_key=clean_owner_key(owner_key),
        service_slug=(service_slug or "").strip().lower() or None, type=record_type,
    )
    page, has_more = slice_page(rows, limit, offset)
    return {"deals": [deal_brief(d) for d in page], "has_more": has_more}
