"""/api/v1 deals: list, read, create, update, stage, owner, bulk update, lost/restore, delete."""

from typing import Annotated, Literal

from fastapi import Query
from fastapi.responses import JSONResponse
from pydantic import Field

from app.routers.api_common import (
    ApiModel, DbInt, DEFAULT_LIMIT, DeleteOut, IsoDate, LimitQ, OffsetQ, Out, api_router, delete_response,
    json_error, slice_page,
)
from app.serialize import (
    activity_brief, deal_brief, delegated_task_brief, icp_brief, offer_brief,
    partner_brief, service_brief,
)
from app.services import deal_fields as deal_fields_service
from app.services import icp as icp_service
from app.services import pipeline_stages
from app.services.activities import list_activities_for_deal
from app.services.auth import clean_owner_key
from app.services.catalog import get_service, get_service_by_slug
from app.services.deal_tags import apply_deal_tags, parse_tag_list
from app.services.deals import (
    UNSET, assign_deals_service, check_offer_for_deal, child_deal_summary, create_deal,
    get_deal, get_open_deal_for_partner_service, list_deals, mark_lost, restore_deal,
    service_change_message, set_deal_service, set_deal_stage, update_deal_fields,
    validate_parent_link,
)
from app.services.deletion import delete_deal
from app.services.delegated_tasks import list_tasks
from app.services.lost_reasons import resolve_lost_reason
from app.services.offers import get_offer
from app.services.partners import get_partner
from app.services.staleness import list_due_deals

router = api_router(tags=["deals"])


class DealBrief(Out):
    id: int
    partner_id: int | None = None
    stage: str | None = None
    active: bool | None = None
    card_title: str | None = None
    custom_fields: dict = {}


class DealOne(Out):
    deal: DealBrief


class DealCreated(DealOne):
    status: Literal["created", "duplicate_open_deal"]


class DealList(Out):
    deals: list[DealBrief]
    has_more: bool


class DealStaged(DealOne):
    child_deals: list[dict]


class DealLost(DealOne):
    nurture: dict | None = None


class BulkOut(Out):
    updated_ids: list[int]
    truncated: bool

MAX_BULK = 50

# mark_lost / restore_deal error code -> HTTP status. Anything else is 409.
_LOST_STATUS = {"not_found": 404, "invalid_lost_reason": 422}


# Field key -> value; a list for multi_choice. deal_fields.validate_values checks each against its definition.
# The length limit also makes pydantic reject text that is not valid Unicode, which could not be read back.
FieldText = Annotated[str, Field(max_length=5000)]
CustomFields = dict[str, FieldText | bool | DbInt | float | list[FieldText] | None]


class DealFields(ApiModel):
    source: str | None = Field(default=None, max_length=120)
    value_estimate: float | None = None
    pain_points: str | None = Field(default=None, max_length=2000)
    goals: str | None = Field(default=None, max_length=2000)
    next_action: str | None = Field(default=None, max_length=500)
    next_action_date: IsoDate | None = None
    offer_id: DbInt | None = None
    owner_key: str | None = Field(default=None, max_length=120)
    external_ref: str | None = Field(default=None, max_length=200)
    parent_deal_id: DbInt | None = None  # null clears it
    probability: int | None = Field(default=None, ge=0, le=100)
    priority: int | None = Field(default=None, ge=0, le=3)
    expected_close: IsoDate | None = None


class DealCreate(DealFields):
    """Pass service_id or service_slug (one of them). `custom_fields` maps field keys (`GET /deal-fields`)
    to values: dates are YYYY-MM-DD, multi_choice takes a list. Fields required for the service must be sent."""
    partner_id: DbInt
    service_id: DbInt | None = None
    service_slug: str | None = None
    stage: str | None = None
    tags: list[str] | None = None
    custom_fields: CustomFields | None = None


class DealUpdate(DealFields):
    """Only the fields you send change. `tags` replaces the set; `add_tags` / `remove_tags` merge.
    service_id / service_slug move the deal to another active service. Stage has its own endpoint.
    `custom_fields` changes only the keys sent; a null value clears that field."""
    service_id: DbInt | None = None
    service_slug: str | None = None
    tags: list[str] | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None
    custom_fields: CustomFields = None  # not nullable: clear each key with null


class StageBody(ApiModel):
    stage: str


class OwnerBody(ApiModel):
    owner_key: str


class LostBody(ApiModel):
    """A lost reason by id or by name."""
    lost_reason_id: DbInt | None = None
    lost_reason: str | None = None
    note: str = ""


class BulkUpdate(ApiModel):
    """Select with deal_ids, or service_slug (optionally with stage / owner_key). Opportunities only, up to 50."""
    deal_ids: list[DbInt] | None = None
    stage: str | None = None
    owner_key: str | None = None
    service_slug: str | None = None
    set_stage: str | None = None
    next_action: str | None = None
    next_action_date: str | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None
    lost_reason: str | None = None
    set_service_id: DbInt | None = None
    set_service_slug: str | None = None
    offer_id: DbInt | None = None


def _error(code, status=422, **extra):
    return json_error(code, status, **extra)


def _service_error(error, *, service=None, offer_id=None, deal_ids=None):
    public = "offer_service_mismatch" if error == "offer_not_for_service" else error
    return _error(
        public, 422,
        message=service_change_message(error, service=service, offer_id=offer_id, deal_ids=deal_ids),
        **({"deal_ids": deal_ids} if deal_ids else {}),
    )


def _tags(value):
    """(tags, error_response) for a tag list sent by the caller."""
    tags, message = parse_tag_list(value)
    return (None, _error("invalid_tag", message=message)) if message else (tags, None)


def _custom_field_error(error):
    return _error(error.partition(":")[0], message=deal_fields_service.error_message(error))


def _custom_field_filter(pairs):
    """(filters, error_response) from repeated `key:value` query values."""
    filters = {}
    for pair in pairs or []:
        key, _, value = pair.partition(":")
        key = key.strip()
        if key in filters:
            return None, _error("duplicate_filter", message=f"custom_field {key!r} was sent twice.")
        filters[key] = value
    _sql, _params, error = deal_fields_service.filter_sql(filters)
    return (None, _custom_field_error(error)) if error else (filters, None)


def _check_stage(stage):
    return None if pipeline_stages.get_stage(stage) else _error("invalid_stage", message=f"Unknown stage {stage!r}")


def _chosen_service(service_id, service_slug, *, must_be_active):
    """(service, error_response). Exactly one of id/slug; both missing is the caller's call."""
    if service_id is not None and service_slug is not None:
        return None, _error("invalid_service", message="Pass service_id or service_slug, not both.")
    if service_id is not None:
        service = get_service(service_id)
    else:
        service = get_service_by_slug(service_slug.strip().lower())
    if not service:
        return None, _error("invalid_service", message="No such service.")
    if must_be_active and not int(service.get("active") or 0):
        return None, _error("inactive_service", message=f"Service {service['slug']!r} is not active.")
    return service, None


def _fit_for_deal(deal, partner):
    criteria = icp_service.list_criteria(active_only=True)
    if not criteria:
        return None
    return icp_brief(icp_service.score_fit(icp_service.build_matchable_row(partner, deal), criteria))


def _deal_updates(body):
    """Fields the caller sent, cleaned for update_deal_fields."""
    updates = {}
    for field in DealFields.model_fields:
        if field not in body.model_fields_set:
            continue
        value = getattr(body, field)
        if field == "owner_key":
            value = clean_owner_key(value)
        updates[field] = value
    return updates


@router.get("/deals", response_model=DealList)
def list_deals_endpoint(
    stage: str | None = None,
    partner_id: DbInt | None = None,
    owner_key: str | None = None,
    service_slug: str | None = None,
    parent_deal_id: DbInt | None = None,
    due_only: bool = False,
    include_lost: bool = False,
    record_type: Annotated[str, Query(alias="type", pattern="^(opportunity|lead|all)$")] = "opportunity",
    tag: Annotated[list[str] | None, Query()] = None,
    custom_field: Annotated[list[str] | None, Query(description="`key:value`, for example `room:Rosa`. Repeat for more fields; all must match. A multi_choice field matches when the value is one of its selections.")] = None,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """List deal records. Defaults to open opportunities; `type=lead|all` and `include_lost` widen it."""
    if stage and (error := _check_stage(stage)):
        return error
    tags = None
    if tag:
        tags, error = _tags(tag)
        if error:
            return error
    custom_fields, error = _custom_field_filter(custom_field)
    if error:
        return error
    owner_key = clean_owner_key(owner_key)
    service_slug = (service_slug or "").strip().lower() or None
    if due_only:
        rows = list_due_deals(
            stage=stage, owner_key=owner_key, service_slug=service_slug, tags=tags,
            type=record_type, include_lost=include_lost, custom_fields=custom_fields,
        )
        if partner_id:
            rows = [d for d in rows if d["partner_id"] == partner_id]
        if parent_deal_id:
            rows = [d for d in rows if d.get("parent_deal_id") == parent_deal_id]
    else:
        rows = list_deals(
            stage=stage, partner_id=partner_id, owner_key=owner_key, service_slug=service_slug,
            parent_deal_id=parent_deal_id, tags=tags, type=record_type, include_lost=include_lost,
            custom_fields=custom_fields,
        )
    page, has_more = slice_page(rows, limit, offset)
    return {"deals": [deal_brief(d) for d in page], "has_more": has_more}


@router.get("/deals/{deal_id}", response_model=DealOne)
def read_deal(deal_id: DbInt, activity_limit: Annotated[int, Query(ge=0, le=100)] = 10):
    """The deal with its partner, service, offer, ICP fit, child deals, tasks and recent activity."""
    deal = get_deal(deal_id)
    if not deal:
        return _error("not_found", 404)
    partner = get_partner(deal["partner_id"])
    activities, activities_has_more = slice_page(
        list_activities_for_deal(deal_id), activity_limit, 0,
    )
    return {"deal": {
        **deal_brief(deal),
        "partner": partner_brief(partner),
        "service": service_brief(get_service(deal["service_id"])),
        "offer": offer_brief(get_offer(deal.get("offer_id"))),
        "icp": _fit_for_deal(deal, partner) if partner else None,
        "child_deals": [child_deal_summary(d) for d in list_deals(parent_deal_id=deal_id)],
        "delegated_tasks": [delegated_task_brief(t) for t in list_tasks(deal_id=deal_id)],
        "activities": [activity_brief(a) for a in activities],
        "activities_has_more": activities_has_more,
    }}


@router.post(
    "/deals", status_code=201, response_model=DealCreated,
    responses={200: {"model": DealCreated, "description": "The partner already has an open deal for that service: status `duplicate_open_deal`"}},
)
def create_deal_endpoint(body: DealCreate):
    """Create an opportunity. If the partner already has an open deal for that service, returns it with status `duplicate_open_deal` (200).

    When the install has a card title field (`is_title` in `GET /deal-fields`), an open deal with a different title is not a duplicate, so one partner can have several open deals for a service. Without a title in the request, any open deal for that service is a duplicate. Only open deals are checked: repeating the call after the deal is won creates a second deal."""
    partner = get_partner(body.partner_id)
    if not partner:
        return _error("partner_not_found", message="No partner with that id.")
    if body.service_id is None and body.service_slug is None:
        return _error("service_required", message="Pass service_id or service_slug.")
    service, error = _chosen_service(body.service_id, body.service_slug, must_be_active=False)
    if error:
        return error
    tags, error = _tags(body.tags)
    if error:
        return error
    custom_fields, error = deal_fields_service.validate_values(body.custom_fields, service["id"])
    if error:
        return _custom_field_error(error)
    title_field = deal_fields_service.title_field()
    existing = get_open_deal_for_partner_service(
        body.partner_id, service["id"], title=custom_fields.get(title_field["key"]) if title_field else None,
    )
    if existing:
        return JSONResponse({"deal": deal_brief(existing), "status": "duplicate_open_deal"})
    if body.stage and (error := _check_stage(body.stage)):
        return error
    parent_deal_id = None
    if body.parent_deal_id:
        parent_deal_id, code = validate_parent_link(None, body.parent_deal_id, body.partner_id)
        if code:
            return _error(code)
    if body.offer_id:
        offer = get_offer(body.offer_id)
        offer_error = check_offer_for_deal({"service_id": service["id"]}, body.offer_id)
        if offer_error or not offer or not int(offer.get("active") or 0):
            return _service_error(
                offer_error or "invalid_offer", service=service, offer_id=body.offer_id,
            )
    deal_id = create_deal(
        body.partner_id, service["id"],
        source=body.source or "",
        value_estimate=body.value_estimate,
        next_action=body.next_action or "",
        next_action_date=(body.next_action_date or "").strip(),
        pain_points=body.pain_points or "",
        goals=body.goals or "",
        created_note="Deal created (API)",
        stage=body.stage,
        offer_id=body.offer_id,
        owner_key=body.owner_key or "",
        external_ref=body.external_ref or "",
        parent_deal_id=parent_deal_id,
        tags=tags,
        probability=body.probability,
        priority=body.priority,
        expected_close=body.expected_close or "",
        custom_fields=custom_fields,
    )
    if not deal_id:
        return _error("invalid", message="Could not create that deal.")
    return {"deal": deal_brief(get_deal(deal_id)), "status": "created"}


@router.patch("/deals/{deal_id}", response_model=DealOne)
def update_deal_endpoint(deal_id: DbInt, body: DealUpdate):
    deal = get_deal(deal_id)
    if not deal:
        return _error("not_found", 404)
    sent = body.model_fields_set
    tag_ops = {}
    for field, op in (("tags", "replace"), ("add_tags", "add"), ("remove_tags", "remove")):
        if field in sent:
            parsed, error = _tags(getattr(body, field) or [])
            if error:
                return error
            tag_ops[op] = parsed
    service = None
    if body.service_id is not None or body.service_slug is not None:
        service, error = _chosen_service(body.service_id, body.service_slug, must_be_active=True)
        if error:
            return error
    updates = _deal_updates(body)
    changing_service = service is not None and int(service["id"]) != int(deal.get("service_id") or 0)
    offer_arg = UNSET
    if changing_service:
        # The service change owns offer_id for this call: omitted keeps the offer, null clears it.
        offer_arg = updates.pop("offer_id") if "offer_id" in sent else UNSET
    custom_fields = None
    if "custom_fields" in sent:
        custom_fields, error = deal_fields_service.validate_values(
            body.custom_fields, service["id"] if changing_service else deal.get("service_id"),
            existing=deal.get("custom_fields"), check_required=False,
        )
        if error:
            return _custom_field_error(error)
    if not updates and not tag_ops and not changing_service and custom_fields is None:
        if service is None:
            return _error("no_fields")
        return {"deal": deal_brief(deal)}
    if "parent_deal_id" in updates:
        cleaned, code = validate_parent_link(deal_id, updates["parent_deal_id"], deal["partner_id"])
        if code:
            return _error(code)
        updates["parent_deal_id"] = cleaned
    if not changing_service and updates.get("offer_id"):
        code = check_offer_for_deal(deal, updates["offer_id"])
        if code:
            current = get_service(deal["service_id"]) if deal.get("service_id") else None
            return _service_error(code, service=current, offer_id=updates["offer_id"])
    if changing_service:
        _updated, code = set_deal_service(deal_id, service["id"], offer_id=offer_arg)
        if code:
            return _service_error(
                code, service=service, offer_id=offer_arg if isinstance(offer_arg, int) else None,
            )
    if updates:
        update_deal_fields(deal_id, **updates)
    if custom_fields is not None:
        deal_fields_service.save_values(deal_id, custom_fields)
    if tag_ops and apply_deal_tags(deal_id, **tag_ops):
        return _error("invalid_tag", message="Could not update tags on that deal")
    return {"deal": deal_brief(get_deal(deal_id))}


@router.put("/deals/{deal_id}/stage", response_model=DealStaged)
def set_stage_endpoint(deal_id: DbInt, body: StageBody):
    """Move an opportunity to a pipeline stage."""
    deal = get_deal(deal_id)
    if not deal:
        return _error("not_found", 404)
    if deal.get("type") == "lead":
        return _error("not_an_opportunity", 409, message="Convert the lead first.")
    if not deal.get("active", 1):
        return _error("deal_lost", 409, message="Restore the deal before changing stage.")
    stage = body.stage.strip()
    if error := _check_stage(stage):
        return error
    if not set_deal_stage(deal_id, stage):
        return _error("stage_unchanged", message="Could not move the deal to that stage.")
    return {
        "deal": deal_brief(get_deal(deal_id)),
        "child_deals": [child_deal_summary(d) for d in list_deals(parent_deal_id=deal_id)],
    }


@router.put("/deals/{deal_id}/owner", response_model=DealOne)
def set_owner_endpoint(deal_id: DbInt, body: OwnerBody):
    deal = get_deal(deal_id)
    if not deal:
        return _error("not_found", 404)
    if not deal.get("active", 1):
        return _error("deal_lost", 409, message="This deal record is lost.")
    update_deal_fields(deal_id, owner_key=clean_owner_key(body.owner_key))
    return {"deal": deal_brief(get_deal(deal_id))}


@router.post("/deals/bulk-update", response_model=BulkOut)
def bulk_update_endpoint(body: BulkUpdate):
    """Change up to 50 open opportunities at once. One of deal_ids or service_slug is required so it cannot touch the whole pipeline."""
    deal_ids = body.deal_ids or []
    if len(deal_ids) > MAX_BULK:
        return _error("too_many_deals", message=f"At most {MAX_BULK} deal_ids.")
    for name in ("stage", "set_stage"):
        value = getattr(body, name)
        if value and (error := _check_stage(value)):
            return error
    set_service = None
    if body.set_service_id is not None or body.set_service_slug is not None:
        if not deal_ids:
            return _error("deal_ids_required", message="Pass deal_ids to change service.")
        set_service, error = _chosen_service(body.set_service_id, body.set_service_slug, must_be_active=True)
        if error:
            return error
    elif "offer_id" in body.model_fields_set:
        return _error("offer_requires_service", message="offer_id is only applied with set_service_id or set_service_slug.")
    service_slug = (body.service_slug or "").strip().lower() or None
    if not deal_ids and not service_slug:
        return _error("filter_required", message="Pass deal_ids or service_slug.")
    if body.lost_reason and not resolve_lost_reason(None, body.lost_reason):
        return _error("invalid_lost_reason", message=f"Unknown lost reason {body.lost_reason!r}")
    add_tags, error = _tags(body.add_tags)
    if error:
        return error
    remove_tags, error = _tags(body.remove_tags)
    if error:
        return error
    next_action_date = (body.next_action_date or "").strip()[:10] or None
    if (
        not body.set_stage and body.next_action is None and body.next_action_date is None
        and not add_tags and not remove_tags and not body.lost_reason and set_service is None
    ):
        return _error("no_fields")

    rows = list_deals(
        stage=body.stage, owner_key=clean_owner_key(body.owner_key), service_slug=service_slug,
        deal_ids=deal_ids or None, type="opportunity",
    )
    won = pipeline_stages.won_stage_keys()
    if body.stage not in won:
        rows = [deal for deal in rows if deal.get("stage") not in won]
    truncated = len(rows) > MAX_BULK
    rows = rows[:MAX_BULK]
    if set_service is not None:
        offer_arg = body.offer_id if "offer_id" in body.model_fields_set else UNSET
        _ids, code, blocked = assign_deals_service(rows, set_service["id"], offer_id=offer_arg)
        if code:
            return _service_error(
                code, service=set_service,
                offer_id=offer_arg if isinstance(offer_arg, int) else None, deal_ids=blocked,
            )
    updated = []
    for deal in rows:
        if body.set_stage:
            set_deal_stage(deal["id"], body.set_stage)
        fields = {}
        if body.next_action is not None:
            fields["next_action"] = body.next_action
        if next_action_date is not None:
            fields["next_action_date"] = next_action_date
        if fields:
            update_deal_fields(deal["id"], **fields)
        if add_tags or remove_tags:
            apply_deal_tags(deal["id"], add=add_tags, remove=remove_tags)
        if body.lost_reason:
            mark_lost(deal["id"], lost_reason=body.lost_reason)
        updated.append(deal["id"])
    return {"updated_ids": updated, "truncated": truncated}


@router.post("/deals/{deal_id}/lost", response_model=DealLost)
def mark_lost_endpoint(deal_id: DbInt, body: LostBody):
    """Archive a lead or opportunity with a lost reason. Runs nurture on the first archive."""
    deal, code = mark_lost(
        deal_id, lost_reason_id=body.lost_reason_id, lost_reason=body.lost_reason or None, note=body.note,
    )
    if code:
        return _error(code, _LOST_STATUS.get(code, 409))
    payload = {"deal": deal_brief(deal)}
    if deal.get("nurture") is not None:
        payload["nurture"] = deal["nurture"]
    return payload


@router.post("/deals/{deal_id}/restore", response_model=DealOne)
def restore_deal_endpoint(deal_id: DbInt):
    deal, code = restore_deal(deal_id)
    if code:
        return _error(code, _LOST_STATUS.get(code, 409))
    return {"deal": deal_brief(deal)}


@router.delete("/deals/{deal_id}", response_model=DeleteOut)
def delete_deal_endpoint(deal_id: DbInt, cascade: bool = False):
    """Permanently delete a deal record. 409 if it has child deals or linked records; `cascade=true` removes the deal's own records. Returns 200 with what was deleted and the ids of other records that had merge links (see docs/DATA_MODEL.md)."""
    result, code = delete_deal(deal_id, cascade=cascade)
    if code == "not_found":
        return _error("not_found", 404)
    if code:
        return _error(code, 409, blocking=result)
    return delete_response(deal_id, result)
