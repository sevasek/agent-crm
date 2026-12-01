"""/api/v1 leads: list, read, update, convert, merge, find duplicates.

Create is the legacy `POST /api/v1/leads` ingest (app/routers/api.py). Mark lost / restore
are the deal endpoints (`POST /deals/{id}/lost`, `/restore`), which already accept leads.
"""

from typing import Annotated, Literal

from fastapi import Query
from pydantic import Field

from app.routers.api_common import (
    ApiModel, DB_MAX, DbInt, DEFAULT_LIMIT, IsoDate, LimitQ, OffsetQ, Out, api_router, json_error, slice_page,
)
from app.serialize import deal_brief, json_safe, partner_brief
from app.services.auth import clean_owner_key
from app.services.deal_tags import parse_tag_list
from app.services import pipeline_stages
from app.services.deals import get_deal
from app.services.offers import get_offer
from app.services.lead_records import (
    convert_lead, find_duplicates, get_lead, list_leads, merge_leads, update_lead,
)

router = api_router(tags=["leads"])

# lead_records error code -> HTTP status. Anything else is 422.
_STATUS = {
    "not_found": 404, "not_a_lead": 409, "lead_lost": 409,
    "partner_ambiguous": 409, "duplicate_open_opportunity": 409,
    "partner_mismatch": 409,
}
_MESSAGES = {
    "invalid": "A lead needs an identity (email, phone, website, LinkedIn, company, or partner).",
    "invalid_service": "Unknown service_slug.",
    "partner_not_found": "No partner with that id.",
    "not_a_lead": "That record is not a lead.",
    "lead_lost": "That lead is lost.",
    "invalid_merge": "Invalid merge (opportunity as source, lost record, or same id).",
    "partner_mismatch": "A source lead belongs to a different partner than the target; see blocking.",
    "missing_service": "Conversion needs a service_slug or a service on the lead.",
    "partner_ambiguous": "More than one partner matches. Pass partner_id or partner_action=create.",
    "duplicate_open_opportunity": "That partner already has an open opportunity for this service.",
    "identity_required": "Conversion needs enough identity to create or link a partner.",
    "invalid_lost_reason": "Unknown lost reason.",
}


class LeadOne(Out):
    lead: dict


class LeadList(Out):
    leads: list[dict]
    has_more: bool


class DuplicatesOut(Out):
    matches: list[dict]


class ConvertOut(Out):
    opportunity: dict
    partner: dict | None = None
    partner_created: bool
    activity_id: int | None = None


class MergeOut(Out):
    target: dict
    merged_ids: list[int]


def _text(n):
    return Annotated[str | None, Field(max_length=n)]


class LeadFields(ApiModel):
    """Only the fields you send change; `null` clears one (with `fill_empty_only=false`).
    Text lengths match the service caps."""
    company_name: _text(200) = None
    contact_name: _text(200) = None
    name: _text(200) = None
    email: _text(254) = None
    phone: _text(50) = None
    website: _text(254) = None
    title: _text(120) = None
    address: _text(300) = None
    linkedin_url: _text(300) = None
    x_url: _text(300) = None
    instagram_url: _text(300) = None
    facebook_url: _text(300) = None
    youtube_url: _text(300) = None
    industry: _text(120) = None
    preferred_channel: _text(20) = None
    source: _text(120) = None
    pain_points: _text(2000) = None
    goals: _text(2000) = None
    next_action: _text(500) = None
    next_action_date: IsoDate | None = None
    external_ref: _text(200) = None
    expected_close: IsoDate | None = None
    service_slug: _text(120) = None
    owner_key: _text(120) = None
    team_size: int | None = Field(default=None, ge=0, le=DB_MAX)
    value_estimate: float | None = None
    probability: int | None = Field(default=None, ge=0, le=100)
    priority: int | None = Field(default=None, ge=0, le=3)
    partner_id: int | None = Field(default=None, ge=1, le=DB_MAX)  # null unlinks


class LeadUpdate(LeadFields):
    """Only the fields you send change. `fill_empty_only` (default true) never overwrites a non-empty field.
    `tags` replaces the set (`null` clears every tag); `add_tags` / `remove_tags` merge."""
    fill_empty_only: bool = True
    tags: list[str] | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None


class ConvertBody(ApiModel):
    """Turns the lead into an opportunity on the same id. Read the lead first (conversion_readiness, possible_duplicates)."""
    partner_action: Literal["auto", "link", "create"] = "auto"
    partner_id: int | None = Field(default=None, ge=1, le=DB_MAX)
    service_slug: str = ""
    stage: str | None = None
    value_estimate: float | None = None
    expected_close: IsoDate | None = None
    probability: int | None = Field(default=None, ge=0, le=100)
    priority: int | None = Field(default=None, ge=0, le=3)
    offer_id: int | None = Field(default=None, ge=1, le=DB_MAX)
    next_action: _text(500) = None
    next_action_date: IsoDate | None = None
    owner_key: _text(120) = None
    note: str = Field(default="", max_length=2000)


class MergeBody(ApiModel):
    source_ids: list[Annotated[int, Field(ge=1, le=DB_MAX)]] = Field(min_length=1, max_length=10)


def _fail(code, extra=None):
    blocking = extra if isinstance(extra, dict) else None
    return json_error(
        code, _STATUS.get(code, 422), message=_MESSAGES.get(code, code),
        **({"blocking": blocking} if blocking else {}),
    )


def _tags(value):
    tags, message = parse_tag_list(value)
    return (None, json_error("invalid_tag", 422, message=message)) if message else (tags, None)


@router.get("/leads", response_model=LeadList)
def list_leads_endpoint(
    query: str = "",
    owner_key: str | None = None,
    service_slug: str = "",
    source_prefix: str = "",
    min_fit: DbInt | None = None,
    due_only: bool = False,
    include_lost: bool = False,
    sort: Literal["fit", "created", "updated", "next_action_date", "last_research"] = "updated",
    tag: Annotated[list[str] | None, Query()] = None,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """Leads with fit score and conversion readiness. Hides lost leads unless `include_lost`."""
    tags = None
    if tag:
        tags, error = _tags(tag)
        if error:
            return error
    rows = list_leads(
        query=query, owner=clean_owner_key(owner_key) or "", service_slug=service_slug.strip().lower(),
        tags=tags, source_prefix=source_prefix, min_fit=min_fit, due_only=due_only,
        include_lost=include_lost, sort=sort, limit=offset + limit + 1,
    )
    page, has_more = slice_page(rows, limit, offset)
    return {"leads": json_safe(page), "has_more": has_more}


@router.get("/leads/duplicates", response_model=DuplicatesOut)
def find_duplicates_endpoint(
    lead_id: int | None = Query(default=None, ge=1, le=DB_MAX),
    company_name: str = "", contact_name: str = "", name: str = "", email: str = "",
    phone: str = "", website: str = "", linkedin_url: str = "",
):
    """Strong and weak matches against open leads, opportunities and partners. Pass `lead_id`, or the fields to probe with."""
    matches, code = find_duplicates(
        lead_id=lead_id, company_name=company_name, contact_name=contact_name, name=name,
        email=email, phone=phone, website=website, linkedin_url=linkedin_url,
    )
    if code:
        return _fail(code)
    return {"matches": json_safe(matches or [])}


@router.get("/leads/{lead_id}", response_model=LeadOne)
def read_lead(lead_id: DbInt):
    """The lead with research notes, fit, possible duplicates and conversion readiness."""
    lead = get_lead(lead_id)
    if not lead:
        return _fail("not_a_lead" if get_deal(lead_id) else "not_found")
    return {"lead": json_safe(lead)}


@router.patch("/leads/{lead_id}", response_model=LeadOne)
def update_lead_endpoint(lead_id: DbInt, body: LeadUpdate):
    sent = body.model_fields_set
    fields = {}
    for field in LeadFields.model_fields:
        if field in sent:
            value = getattr(body, field)
            if field == "owner_key":
                fields["owner"] = clean_owner_key(value)
            else:
                fields[field] = value
    ops = {}
    for field in ("tags", "add_tags", "remove_tags"):
        if field in sent:
            ops[field], error = _tags(getattr(body, field) or [])
            if error:
                return error
    lead, code = update_lead(lead_id, fill_empty_only=body.fill_empty_only, **ops, **fields)
    if code:
        return _fail(code)
    return {"lead": deal_brief(lead)}


@router.post("/leads/{lead_id}/convert", response_model=ConvertOut)
def convert_lead_endpoint(lead_id: DbInt, body: ConvertBody):
    """Convert to an opportunity. 409 `partner_ambiguous` lists `candidates`; `duplicate_open_opportunity` gives the `deal_id`."""
    if not get_deal(lead_id):
        return json_error("not_found", 404)
    stage = (body.stage or "").strip() or None
    if stage and not pipeline_stages.get_stage(stage):
        return json_error("invalid_stage", 422, message=f"Unknown stage {stage!r}")
    if body.offer_id and not get_offer(body.offer_id):
        return json_error("invalid_offer", 422, message="No offer with that id.")
    result, code = convert_lead(
        lead_id, partner_action=body.partner_action, partner_id=body.partner_id,
        service_slug=body.service_slug, stage=stage,
        value_estimate=body.value_estimate, expected_close=body.expected_close or None,
        probability=body.probability, priority=body.priority, offer_id=body.offer_id,
        next_action=body.next_action or None, next_action_date=body.next_action_date or None,
        owner=clean_owner_key(body.owner_key), note=body.note,
    )
    if code:
        return _fail(code, result)
    return {
        "opportunity": deal_brief(result.get("opportunity") or get_deal(lead_id)),
        "partner": partner_brief(result.get("partner")),
        "partner_created": bool(result.get("partner_created")),
        "activity_id": result.get("activity_id"),
    }


@router.post("/leads/{target_id}/merge", response_model=MergeOut)
def merge_leads_endpoint(target_id: DbInt, body: MergeBody):
    """Merge up to 10 source leads into this lead or opportunity. The sources become lost.

    All sources must have no partner or the target's partner (when the target has
    none, the oldest partnered source's). Anything else, including a person under
    the target's company, is 409 `partner_mismatch` with `blocking.source_ids`
    and the anchor `blocking.partner_id`; nothing is merged.
    """
    if not get_deal(target_id):
        return json_error("not_found", 404)
    result, code = merge_leads(target_id, body.source_ids)
    if code == "not_found":
        return json_error("source_not_found", 422, message="A source id is not a deal record.")
    if code:
        return _fail(code, result)
    return {
        "target": deal_brief(result.get("target") or get_deal(target_id)),
        "merged_ids": result.get("merged_ids") or body.source_ids,
    }
