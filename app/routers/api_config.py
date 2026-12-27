"""/api/v1 configuration resources: services, offers, lost reasons, ICP criteria,
stage automations, tag definitions, custom deal fields and the catalog. GET needs `read`, changes need `admin`."""

from typing import Annotated, Literal

from fastapi.responses import JSONResponse
from pydantic import Field

from app.routers.api_common import (
    ApiModel, DbInt, DEFAULT_LIMIT, DeleteOut, LimitQ, OffsetQ, Out, api_router, delete_response,
    json_error, slice_page,
)
from app.serialize import deal_field_brief, offer_brief, service_brief, stage_brief
from app.services import icp as icp_service
from app.services import deal_fields as deal_fields_service
from app.services import offers as offers_service
from app.services import pipeline_stages, stage_automations
from app.services.auth import is_valid_slug
from app.services.deals import CALL_OUTCOMES
from app.services.delegated_tasks import TASK_STATUSES, configured_task_owners, default_owner
from app.services.activities import VALID_TYPES
from app.services.catalog import (
    get_or_create_service, get_service, get_service_by_slug, list_services, slug_from_name, update_catalog_service,
)
from app.services.deal_tags import (
    TAG_HELP, define_tag, delete_tag, list_tag_definitions, normalize_tag, rename_tag, tag_colors,
)
from app.services.lost_reasons import (
    create_lost_reason, get_lost_reason, list_lost_reasons, update_lost_reason,
)
from app.services.workspace import org_label

router = api_router(config=True, tags=["config"])


def _not_found():
    return json_error("not_found", 404)


# ---- catalog ----

class CatalogOut(Out):
    services: list[dict]
    stages: list[dict]
    offers: list[dict]
    lost_reasons: list[dict]
    icp_fields: list[dict]
    icp_operators: list[dict]
    tag_fields: list[str]
    metric_field: str
    call_outcomes: list[dict]
    activity_types: list[str]
    deal_fields: list[dict]
    organisation_label: dict[str, str]  # {"singular", "plural"}: what a company-type partner is called here
    delegated_task_default_owner: str | None = None
    delegated_task_statuses: list[str]
    delegated_task_owners: list[str] | None = None  # only when DELEGATED_TASK_OWNERS is set


@router.get("/catalog", response_model=CatalogOut)
def read_catalog():
    """Active services and offers, pipeline stages, lost reasons and the ICP field and operator lists, in one call."""
    payload = {
        "services": [service_brief(s) for s in list_services(active_only=True)],
        "stages": [stage_brief(s) for s in pipeline_stages.list_stages()],
        "offers": [offer_brief(o) for o in offers_service.list_offers(active_only=True)],
        "lost_reasons": [_lost_reason(r) for r in list_lost_reasons()],
        "icp_fields": [{"key": k, "label": v} for k, v in icp_service.MATCHABLE_FIELDS.items()],
        "icp_operators": [{"key": k, "label": v} for k, v in icp_service.OPERATORS.items()],
        "tag_fields": sorted(icp_service.TAG_FIELDS),
        "metric_field": icp_service.METRIC_FIELD,
        "call_outcomes": [{"key": key, "label": label} for key, label, _target in CALL_OUTCOMES],
        "activity_types": sorted(VALID_TYPES - {"system"}),
        "deal_fields": [deal_field_brief(f) for f in deal_fields_service.list_fields()],
        "organisation_label": org_label(),
        "delegated_task_default_owner": default_owner(),
        "delegated_task_statuses": list(TASK_STATUSES),
    }
    owners = configured_task_owners()
    if owners:
        payload["delegated_task_owners"] = owners
    return payload


# ---- services ----

class ServiceOut(Out):
    id: int
    name: str | None = None
    slug: str | None = None


class ServiceOne(Out):
    service: ServiceOut


class ServiceCreated(ServiceOne):
    status: Literal["created", "existing"]


class ServiceList(Out):
    services: list[ServiceOut]
    has_more: bool


class ServiceCreate(ApiModel):
    name: str
    slug: str | None = None  # derived from the name when omitted
    description: str | None = None
    nurture_list_slug: str | None = None


class ServiceUpdate(ApiModel):
    name: str = None  # not nullable
    slug: str = None
    description: str | None = None
    nurture_list_slug: str | None = None
    active: bool = None


def _bad_nurture_slug(value):
    if value and not is_valid_slug(value.strip().lower()):
        return json_error("invalid_nurture_list_slug", 422)
    return None


@router.get("/services", response_model=ServiceList)
def list_services_endpoint(active_only: bool = False, limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    rows, has_more = slice_page(list_services(active_only=active_only), limit, offset)
    return {"services": [service_brief(s) for s in rows], "has_more": has_more}


@router.post(
    "/services", status_code=201, response_model=ServiceCreated,
    responses={200: {"model": ServiceCreated, "description": "The slug exists: that service, status `existing`"}},
)
def create_service_endpoint(body: ServiceCreate):
    """Create a service. An existing slug returns that service with status `existing` (200)."""
    name = body.name.strip()
    if not name:
        return json_error("name_required", 422)
    slug = (body.slug or "").strip().lower() or slug_from_name(name) or ""
    if not is_valid_slug(slug):
        return json_error("invalid_slug", 422, message="slug must be 2-50 lowercase letters, digits and hyphens")
    problem = _bad_nurture_slug(body.nurture_list_slug)
    if problem:
        return problem
    service, created = get_or_create_service(
        name, slug, description=body.description or "", nurture_list_slug=body.nurture_list_slug or "",
    )
    payload = {"service": service_brief(service), "status": "created" if created else "existing"}
    return payload if created else JSONResponse(payload)


@router.patch("/services/{service_id}", response_model=ServiceOne)
def update_service_endpoint(service_id: DbInt, body: ServiceUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    problem = _bad_nurture_slug(fields.get("nurture_list_slug"))
    if problem:
        return problem
    for key in ("description", "nurture_list_slug"):
        if key in fields and fields[key] is None:
            fields[key] = ""
    service, error = update_catalog_service(service_id, **fields)
    if error == "not_found":
        return _not_found()
    if error == "slug_conflict":
        return json_error(error, 409)
    if error:
        return json_error(error, 422)
    return {"service": service_brief(service)}


# ---- offers ----

class OfferOut(Out):
    id: int
    name: str | None = None


class OfferOne(Out):
    offer: OfferOut


class OfferCreated(OfferOne):
    status: Literal["created", "existing"]


class OfferList(Out):
    offers: list[OfferOut]
    has_more: bool


class OfferCreate(ApiModel):
    """Scope to a service with `service_id` or `service_slug` (both must agree)."""
    name: str
    service_id: DbInt | None = None
    service_slug: str | None = None
    price: float | None = None
    currency: str | None = None
    description: str | None = None
    pitch: str | None = None
    proof_point: str | None = None
    price_anchor: str | None = None
    is_default: bool = False
    active: bool = True


class OfferUpdate(ApiModel):
    """Only the fields you send change. `null` clears service_id, price and the text fields."""
    name: str = None
    service_id: DbInt | None = None
    service_slug: str | None = None
    price: float | None = None
    currency: str = None
    description: str | None = None
    pitch: str | None = None
    proof_point: str | None = None
    price_anchor: str | None = None
    is_default: bool = None
    active: bool = None


def _offer_service(service_id, slug):
    """(service_id or None, error response or None) from an id and/or a slug."""
    by_slug = None
    if slug and slug.strip():
        by_slug = get_service_by_slug(slug.strip().lower())
        if not by_slug:
            return None, json_error("invalid_service", 422, message=f"No service with slug {slug.strip()!r}")
    if service_id and not get_service(service_id):
        return None, json_error("invalid_service", 422)
    if by_slug and service_id and by_slug["id"] != service_id:
        return None, json_error("scope_conflict", 422, message="service_id and service_slug refer to different services")
    return (by_slug["id"] if by_slug else service_id) or None, None


def _offer_problem(error):
    if error == "not_found":
        return _not_found()
    return json_error(error, 422)


@router.get("/offers", response_model=OfferList)
def list_offers_endpoint(
    active_only: bool = False, service_id: DbInt | None = None,
    limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0,
):
    rows, has_more = slice_page(
        offers_service.list_offers(active_only=active_only, service_id=service_id), limit, offset,
    )
    return {"offers": [offer_brief(o) for o in rows], "has_more": has_more}


@router.post(
    "/offers", status_code=201, response_model=OfferCreated,
    responses={200: {"model": OfferCreated, "description": "Same name and service: that offer, status `existing`"}},
)
def create_offer_endpoint(body: OfferCreate):
    """Create an offer. The same name under the same service returns the existing offer (200)."""
    name = body.name.strip()
    if not name:
        return json_error("name_required", 422)
    if body.price is not None and body.price < 0:
        return json_error("invalid_price", 422)
    service_id, problem = _offer_service(body.service_id, body.service_slug)
    if problem:
        return problem
    already = offers_service.find_offer(name, service_id=service_id)
    offer, error = offers_service.create_offer(
        name, pitch=body.pitch or "", proof_point=body.proof_point or "",
        price_anchor=body.price_anchor or "", is_default=body.is_default, active=body.active,
        service_id=service_id, price=body.price,
        currency=(body.currency or "").strip().upper() or "USD", description=body.description or "",
    )
    if error:
        return _offer_problem(error)
    payload = {"offer": offer_brief(offer), "status": "existing" if already else "created"}
    return JSONResponse(payload) if already else payload


@router.patch("/offers/{offer_id}", response_model=OfferOne)
def update_offer_endpoint(offer_id: DbInt, body: OfferUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    if (fields.get("price") or 0) < 0:
        return json_error("invalid_price", 422)
    slug = (fields.pop("service_slug", None) or "").strip()  # blank means not sent
    if slug:
        fields["service_id"], problem = _offer_service(fields.get("service_id"), slug)
        if problem:
            return problem
    if not fields:
        return json_error("no_fields", 422)
    offer, error = offers_service.update_offer(offer_id, **fields)
    if error:
        return _offer_problem(error)
    return {"offer": offer_brief(offer)}


@router.delete("/offers/{offer_id}", response_model=DeleteOut)
def delete_offer_endpoint(offer_id: DbInt):
    """Delete an offer. 409 `offer_in_use` while deals reference it."""
    _ok, error = offers_service.delete_offer(offer_id)
    if error == "not_found":
        return _not_found()
    if error:
        return json_error(error, 409)
    return delete_response(offer_id, {"deleted": {}})


# ---- lost reasons ----

class LostReasonOut(Out):
    id: int
    name: str


class LostReasonOne(Out):
    lost_reason: LostReasonOut


class LostReasonList(Out):
    lost_reasons: list[LostReasonOut]
    has_more: bool


class LostReasonCreate(ApiModel):
    name: str
    triggers_nurture: bool = False
    active: bool = True
    is_disqualification: bool = False


class LostReasonUpdate(ApiModel):
    name: str = None
    triggers_nurture: bool = None
    active: bool = None
    is_disqualification: bool = None


def _lost_reason(row):
    return {
        "id": row["id"], "name": row["name"],
        "triggers_nurture": bool(row.get("triggers_nurture")),
        "active": bool(row.get("active")),
        "is_disqualification": bool(row.get("is_disqualification")),
    }


def _lost_reason_error(error):
    if error == "not_found":
        return _not_found()
    return json_error(error, 409 if error == "duplicate_name" else 422)


@router.get("/lost-reasons", response_model=LostReasonList)
def list_lost_reasons_endpoint(active_only: bool = False, limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    rows, has_more = slice_page(list_lost_reasons(active_only=active_only), limit, offset)
    return {"lost_reasons": [_lost_reason(r) for r in rows], "has_more": has_more}


@router.post("/lost-reasons", status_code=201, response_model=LostReasonOne)
def create_lost_reason_endpoint(body: LostReasonCreate):
    row, error = create_lost_reason(
        body.name, triggers_nurture=body.triggers_nurture, active=body.active,
        is_disqualification=body.is_disqualification,
    )
    if error:
        return _lost_reason_error(error)
    return {"lost_reason": _lost_reason(row)}


@router.patch("/lost-reasons/{reason_id}", response_model=LostReasonOne)
def update_lost_reason_endpoint(reason_id: DbInt, body: LostReasonUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    if not get_lost_reason(reason_id):
        return _not_found()
    row, error = update_lost_reason(reason_id, **fields)
    if error:
        return _lost_reason_error(error)
    return {"lost_reason": _lost_reason(row)}


# ---- ICP criteria ----

class IcpCriterionOut(Out):
    id: int
    field: str
    operator: str


class IcpCriterionOne(Out):
    criterion: IcpCriterionOut


class IcpCriterionList(Out):
    criteria: list[IcpCriterionOut]
    has_more: bool
    fields: list[dict]
    operators: list[dict]
    tag_fields: list[str]
    metric_field: str


class IcpCriterionCreate(ApiModel):
    """`value` is a tag slug, a number, true/false or text, as the operator needs. `metric_key` and
    `period_days` apply to a `company_metric` rule only."""
    field: str
    operator: str
    value: str | DbInt | float | bool | None = None
    weight: DbInt = 1
    label: str | None = None
    active: bool = True
    metric_key: str | None = None
    period_days: DbInt | None = None


class IcpCriterionUpdate(ApiModel):
    """Only the fields you send change. A null `period_days` clears the window."""
    field: str = None
    operator: str = None
    value: str | DbInt | float | bool | None = None
    weight: DbInt = None
    label: str | None = None
    active: bool = None
    metric_key: str | None = None
    period_days: DbInt | None = None


def _icp(row):
    return {
        "id": row["id"], "label": row.get("label"), "field": row["field"],
        "operator": row["operator"], "value": row.get("value"), "weight": row["weight"],
        "active": bool(row.get("active")), "metric_key": row.get("metric_key"),
        "period_days": row.get("period_days"),
    }


def _icp_error(error):
    status = 404 if error == "not_found" else 422
    return json_error(error, status, message=icp_service.ERROR_MESSAGES.get(error))


def _icp_value(value):
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


@router.get("/icp-criteria", response_model=IcpCriterionList)
def list_icp_criteria_endpoint(active_only: bool = False, limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    """Fit rules, plus the allowed `fields` and `operators`."""
    rows, has_more = slice_page(icp_service.list_criteria(active_only=active_only), limit, offset)
    return {
        "criteria": [_icp(r) for r in rows], "has_more": has_more,
        "fields": [{"key": k, "label": v} for k, v in icp_service.MATCHABLE_FIELDS.items()],
        "operators": [{"key": k, "label": v} for k, v in icp_service.OPERATORS.items()],
        "tag_fields": sorted(icp_service.TAG_FIELDS),
        "metric_field": icp_service.METRIC_FIELD,
    }


@router.post("/icp-criteria", status_code=201, response_model=IcpCriterionOne)
def create_icp_criterion_endpoint(body: IcpCriterionCreate):
    row, error = icp_service.create_criterion(
        body.field.strip(), body.operator.strip(), _icp_value(body.value),
        weight=body.weight, label=body.label or "", active=body.active,
        metric_key=body.metric_key or "",
        period_days="" if body.period_days is None else body.period_days,
    )
    if error:
        return _icp_error(error)
    return {"criterion": _icp(row)}


@router.patch("/icp-criteria/{criterion_id}", response_model=IcpCriterionOne)
def update_icp_criterion_endpoint(criterion_id: DbInt, body: IcpCriterionUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    for key in ("field", "operator"):
        if key in fields:
            fields[key] = fields[key].strip()
    if "value" in fields:
        fields["value"] = _icp_value(fields["value"])
    for key in ("label", "metric_key", "period_days"):
        if key in fields and fields[key] is None:
            fields[key] = ""
    row, error = icp_service.update_criterion(criterion_id, **fields)
    if error:
        return _icp_error(error)
    return {"criterion": _icp(row)}


@router.delete("/icp-criteria/{criterion_id}", response_model=DeleteOut)
def delete_icp_criterion_endpoint(criterion_id: DbInt):
    _ok, error = icp_service.delete_criterion(criterion_id)
    if error:
        return _icp_error(error)
    return delete_response(criterion_id, {"deleted": {}})


# ---- stage automations ----

class AutomationOut(Out):
    id: int
    name: str
    stage_key: str


class AutomationOne(Out):
    automation: AutomationOut


class AutomationList(Out):
    automations: list[AutomationOut]
    has_more: bool


class AutomationAction(ApiModel):
    """`delegated_task` needs `title` and `owner`; `spawn_child_deals` needs `service_slugs` and/or `service_ids`."""
    type: Literal["delegated_task", "spawn_child_deals"]
    owner: str | None = None
    title: str | None = None
    brief: str | None = None
    due_in_days: DbInt | None = None
    service_slugs: list[str] | None = None
    service_ids: list[DbInt] | None = None


class AutomationCreate(ApiModel):
    name: str
    stage_key: str
    service_id: DbInt | None = None
    service_slug: str | None = None
    offer_id: DbInt | None = None
    enabled: bool = True
    actions: list[AutomationAction]


class AutomationUpdate(ApiModel):
    """Only the fields you send change. `actions` replaces the whole list. null clears service_id, service_slug and offer_id."""
    name: str = None
    stage_key: str = None
    service_id: DbInt | None = None
    service_slug: str | None = None
    offer_id: DbInt | None = None
    enabled: bool = None
    actions: list[AutomationAction] = None


_AUTOMATION_MESSAGES = {
    "name_taken": "An automation with that name already exists",
    "invalid_stage": "stage_key is not a pipeline stage",
    "service_not_found": "service_id does not match a service",
    "offer_not_found": "offer_id does not match an offer",
    "scope_conflict": "service_id and service_slug refer to different services",
    "actions_required": "actions must include a delegated_task and/or spawn_child_deals",
    "duplicate_action": "at most one delegated_task and one spawn_child_deals action",
    "title_required": "delegated_task requires title",
    "invalid_owner": "delegated_task owner must be a slug of letters, digits, and hyphens",
    "invalid_due": "due_in_days must be a whole number from 0 to 3650",
}


def _automation_error(error):
    if error == "not_found":
        return _not_found()
    if error.startswith("unknown_service:"):
        slug = error.split(":", 1)[1]
        return json_error("unknown_service", 422, message=f"No service with slug {slug!r}")
    return json_error(error, 409 if error == "name_taken" else 422, message=_AUTOMATION_MESSAGES.get(error))


_ACTION_FIELDS = {
    "delegated_task": {"type", "owner", "title", "brief", "due_in_days"},
    "spawn_child_deals": {"type", "service_slugs", "service_ids"},
}


def _actions(body_actions):
    """(action dicts, error response). A field the action's type does not use is a 422."""
    out = []
    for action in body_actions:
        sent = action.model_dump(exclude_unset=True)
        extra = sorted(k for k, v in sent.items() if v is not None and k not in _ACTION_FIELDS[action.type])
        if extra:
            return None, json_error(
                "field_not_applicable", 422,
                message=f"{', '.join(extra)} does not apply to a {action.type} action",
            )
        out.append({k: v for k, v in sent.items() if k in _ACTION_FIELDS[action.type]})
    return out, None


@router.get("/stage-automations", response_model=AutomationList)
def list_stage_automations_endpoint(limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    rows, has_more = slice_page(stage_automations.list_automations(), limit, offset)
    return {"automations": rows, "has_more": has_more}


@router.post("/stage-automations", status_code=201, response_model=AutomationOne)
def create_stage_automation_endpoint(body: AutomationCreate):
    actions, problem = _actions(body.actions)
    if problem:
        return problem
    automation, error = stage_automations.create_automation(
        body.name, body.stage_key, service_id=body.service_id, service_slug=body.service_slug,
        offer_id=body.offer_id, enabled=body.enabled, actions=actions,
    )
    if error:
        return _automation_error(error)
    return {"automation": automation}


@router.patch("/stage-automations/{automation_id}", response_model=AutomationOne)
def update_stage_automation_endpoint(automation_id: DbInt, body: AutomationUpdate):
    fields = body.model_dump(exclude_unset=True, exclude={"actions"})
    if "actions" in body.model_fields_set:
        fields["actions"], problem = _actions(body.actions)
        if problem:
            return problem
    if not fields:
        return json_error("no_fields", 422)
    automation, error = stage_automations.update_automation(automation_id, **fields)
    if error:
        return _automation_error(error)
    return {"automation": automation}


@router.delete("/stage-automations/{automation_id}", response_model=DeleteOut)
def delete_stage_automation_endpoint(automation_id: DbInt):
    _ok, error = stage_automations.delete_automation(automation_id)
    if error:
        return _automation_error(error)
    return delete_response(automation_id, {"deleted": {}})


# ---- tag definitions ----

class TagOut(Out):
    tag: str


class TagOne(Out):
    tag: TagOut


class TagList(Out):
    tags: list[TagOut]
    has_more: bool
    colors: list[str]


class TagCreate(ApiModel):
    tag: str
    description: str | None = None
    color: str | None = None


class TagUpdate(ApiModel):
    """`color` is a palette name from `GET /tags`, or null for the neutral pill."""
    description: str = None
    color: str | None = None


class TagRename(ApiModel):
    new_tag: str
    merge: bool = False


def _tag_row(row):
    return {key: row[key] for key in ("tag", "description", "color", "count", "total")}


def _tag_error(error):
    message = TAG_HELP if error == "invalid_tag" else None
    if error == "campaign_tag":
        message = "campaign: tags are campaign membership; rename or remove the campaign instead"
    return json_error(error, 409 if error == "campaign_tag" else 422, message=message)


def _defined(tag):
    slug = normalize_tag(tag)
    return next((t for t in list_tag_definitions() if t["tag"] == slug), None)


@router.get("/tags", response_model=TagList)
def list_tags_endpoint(limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    """Tag definitions with the deals carrying each (`count` open, `total` including lost), and the palette `colors`."""
    rows, has_more = slice_page(list_tag_definitions(), limit, offset)
    return {"tags": [_tag_row(r) for r in rows], "has_more": has_more, "colors": list(tag_colors())}


@router.post(
    "/tags", status_code=201, response_model=TagOne,
    responses={200: {"model": TagOne, "description": "The tag already exists: its definition, unchanged"}},
)
def create_tag_endpoint(body: TagCreate):
    """Define a tag. An existing tag is returned as it is (200); use PATCH to change it."""
    if normalize_tag(body.tag) is None:
        return _tag_error("invalid_tag")
    existing = _defined(body.tag)
    if existing:
        return JSONResponse({"tag": _tag_row(existing)})
    row, error = define_tag(body.tag, description=body.description, color=body.color, set_color=True)
    if error:
        return _tag_error(error)
    return {"tag": _tag_row(row)}


@router.patch("/tags/{tag}", response_model=TagOne)
def update_tag_endpoint(tag: str, body: TagUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    if normalize_tag(tag) is None:
        return _tag_error("invalid_tag")
    if not _defined(tag):
        return _not_found()
    row, error = define_tag(tag, description=fields.get("description"), color=fields.get("color"),
                            set_color="color" in fields)
    if error:
        return _tag_error(error)
    return {"tag": _tag_row(row)}


@router.post("/tags/{tag}/rename", response_model=TagOne)
def rename_tag_endpoint(tag: str, body: TagRename):
    """Rename a tag on every deal. Onto an existing tag it is a merge: 409 `exists` unless `merge` is true. `campaign:` tags are refused (409 `campaign_tag`)."""
    merged, error = rename_tag(tag, body.new_tag, merge=body.merge)
    if error == "not_found":
        return _not_found()
    if error == "exists":
        return json_error(error, 409, message="that tag exists; send merge=true to merge into it")
    if error:
        return _tag_error(error)
    return {"tag": _tag_row(_defined(body.new_tag)), "merged": merged}


@router.delete("/tags/{tag}", response_model=DeleteOut)
def delete_tag_endpoint(tag: str):
    """Remove the tag from every deal and drop its definition. `campaign:` tags are refused (409 `campaign_tag`).
    A tag has no numeric id, so `deleted` holds `deals`, the number of deals it was removed from."""
    slug = normalize_tag(tag)
    if slug is None:
        return _tag_error("invalid_tag")
    if slug.startswith("campaign:"):
        return _tag_error("campaign_tag")
    if not _defined(slug):
        return _not_found()
    removed, error = delete_tag(slug)
    if error:
        return _tag_error(error)
    return {"deleted": {"deals": removed}, "tag": slug}


# ---- deal fields ----

# Same limit as the definitions page; it also makes pydantic reject text that is not valid Unicode.
DealFieldText = Annotated[str, Field(max_length=deal_fields_service.LABEL_MAX_LEN)]


class DealFieldOut(Out):
    key: str
    label: str
    type: str


class DealFieldOne(Out):
    deal_field: DealFieldOut


class DealFieldList(Out):
    deal_fields: list[DealFieldOut]
    has_more: bool


class DealFieldCreate(ApiModel):
    """`choices` is needed for the choice types. `service_ids` null or omitted means every service.
    `is_title` makes this text field the card title, replacing any other."""
    label: DealFieldText
    key: DealFieldText | None = None  # made from the label when omitted
    type: Literal["text", "long_text", "number", "date", "yes_no", "choice", "multi_choice"]
    choices: list[DealFieldText] | None = None
    service_ids: list[DbInt] | None = None
    required: bool = False
    show_on_card: bool = False
    is_title: bool = False
    position: DbInt | None = None


class DealFieldUpdate(ApiModel):
    """Only the fields you send change. The type is fixed. `choices` replaces the list; null `service_ids`
    means every service. `archived` hides the field and keeps its values."""
    label: DealFieldText = None
    choices: list[DealFieldText] = None
    service_ids: list[DbInt] | None = None
    required: bool = None
    show_on_card: bool = None
    is_title: bool = None
    position: DbInt = None
    archived: bool = None


_DEAL_FIELD_MESSAGES = {
    "duplicate_field": "A field with that key exists (it may be archived). Use PATCH to change it.",
    "invalid_key": "key must start with a letter and use lowercase letters, digits and underscores (max 40)",
    "choices_required": "choice and multi_choice fields need at least one choice",
    "too_many_choices": f"at most {deal_fields_service.MAX_CHOICES} choices",
    "invalid_service": "service_ids must be existing service ids",
    "title_must_be_text": "only a text field can be the card title",
    "title_archived": "an archived field cannot be the card title; send archived=false with it to restore the field",
}


def _deal_field_error(error):
    return json_error(error, 409 if error == "duplicate_field" else 422, message=_DEAL_FIELD_MESSAGES.get(error))


@router.get("/deal-fields", response_model=DealFieldList)
def list_deal_fields_endpoint(active_only: bool = False, limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0):
    """Custom deal field definitions. Set values with `custom_fields` on a deal."""
    rows, has_more = slice_page(deal_fields_service.list_fields(include_archived=not active_only), limit, offset)
    return {"deal_fields": [deal_field_brief(f) for f in rows], "has_more": has_more}


@router.post("/deal-fields", status_code=201, response_model=DealFieldOne)
def create_deal_field_endpoint(body: DealFieldCreate):
    """Define a custom deal field. An existing key is a 409 `duplicate_field`."""
    fields = body.model_dump()
    key = (fields.pop("key") or "").strip().lower() or None
    if key and deal_fields_service.get_field(key):
        return _deal_field_error("duplicate_field")
    field, error = deal_fields_service.define_field(key, **fields)
    if error:
        return _deal_field_error(error)
    return {"deal_field": deal_field_brief(field)}


@router.patch("/deal-fields/{key}", response_model=DealFieldOne)
def update_deal_field_endpoint(key: str, body: DealFieldUpdate):
    fields = body.model_dump(exclude_unset=True)
    if not fields:
        return json_error("no_fields", 422)
    if not deal_fields_service.get_field(key):
        return _not_found()
    field, error = deal_fields_service.define_field(key, set_service_ids="service_ids" in fields, **fields)
    if error:
        return _deal_field_error(error)
    return {"deal_field": deal_field_brief(field)}
