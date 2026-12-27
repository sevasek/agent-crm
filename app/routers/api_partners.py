"""/api/v1 partners: search, read, create, update, tags, delete."""

from typing import Annotated, Literal

from fastapi import Query
from fastapi.responses import JSONResponse

from app.routers.api_common import (
    ApiModel, DbInt, DEFAULT_LIMIT, DeleteOut, LimitQ, OffsetQ, Out, api_router, delete_response,
    json_error, slice_page,
)
from app.serialize import activity_brief, deal_brief, partner_brief
from app.services import pipeline_stages
from app.services.activities import list_activities_for_partner
from app.services.deals import list_deals
from app.services.deletion import delete_partner
from app.services.partner_metrics import latest_snapshots
from app.services.partner_tags import (
    TAG_HELP, apply_partner_tags, attach_tags, parse_tag_list, tags_for_partner,
)
from app.services.workspace import org_label
from app.services.partners import (
    create_partner, get_children, get_partner, get_partner_by_email,
    list_partners, update_partner,
)

router = api_router(tags=["partners"])


class PartnerBrief(Out):
    id: int
    name: str | None = None
    is_company: bool | None = None


class PartnerOne(Out):
    partner: PartnerBrief


class PartnerCreated(PartnerOne):
    status: Literal["created", "existing"]


class PartnerList(Out):
    partners: list[PartnerBrief]
    has_more: bool


class TagsOut(Out):
    tags: list[str]


class PartnerCreate(ApiModel):
    name: str
    is_company: bool = False
    parent_id: DbInt | None = None
    email: str | None = None
    phone: str | None = None
    website: str | None = None
    title: str | None = None
    address: str | None = None
    preferred_channel: str | None = None
    industry: str | None = None
    team_size: DbInt | None = None
    social_url: str | None = None
    linkedin_url: str | None = None
    x_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    youtube_url: str | None = None
    owner_key: str | None = None


class PartnerUpdate(ApiModel):
    """Only the fields you send change. By default only empty fields are filled.
    `null` clears a field only with `fill_empty_only=false`; with the default it is a no-op on a
    non-empty field, like any other value. `name`, `is_company` and `fill_empty_only` cannot be null."""
    name: str = None  # not nullable: an explicit null is a 422
    is_company: bool = None
    parent_id: DbInt | None = None
    email: str | None = None
    phone: str | None = None
    website: str | None = None
    title: str | None = None
    address: str | None = None
    preferred_channel: str | None = None
    industry: str | None = None
    team_size: DbInt | None = None
    social_url: str | None = None
    linkedin_url: str | None = None
    x_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    youtube_url: str | None = None
    owner_key: str | None = None
    fill_empty_only: bool = True


class PartnerTagsUpdate(ApiModel):
    """`tags` replaces the set; `add_tags` / `remove_tags` merge."""
    tags: list[str] | None = None
    add_tags: list[str] | None = None
    remove_tags: list[str] | None = None


def _not_found():
    return json_error("not_found", 404)


def _parent_problem(parent_id, self_id=None):
    """An error response if parent_id is not an existing company, else None."""
    if parent_id is None:
        return None
    parent = get_partner(parent_id)
    if not parent or not parent["is_company"] or parent_id == self_id:
        return json_error("invalid_parent_id", 422)
    return None


def _with_metrics(partner):
    latest, error = latest_snapshots(partner["id"])
    partner["latest_metrics"] = [] if error else latest
    return partner


@router.get("/partners", response_model=PartnerList)
def search_partners(
    q: str = "",
    tag: Annotated[list[str] | None, Query()] = None,
    limit: LimitQ = DEFAULT_LIMIT,
    offset: OffsetQ = 0,
):
    """Search by name, email, phone, website or company name; only the first 100 characters of `q` count. Repeat `tag` to require every tag."""
    tags = None
    if tag:
        tags, error = parse_tag_list(tag)
        if error:
            return json_error("invalid_tag", 422, message=error)
    rows, has_more = slice_page(list_partners(search=q.strip(), tags=tags), limit, offset)
    companies = {}
    for partner in rows:
        parent_id = partner.get("parent_id")
        if parent_id and parent_id not in companies:
            companies[parent_id] = get_partner(parent_id)
    attach_tags(rows)
    out = []
    for partner in rows:
        brief = partner_brief(partner)
        company = companies.get(partner.get("parent_id"))
        if company:
            brief["company"] = partner_brief(company)
        out.append(brief)
    return {"partners": out, "has_more": has_more}


@router.get("/partners/{partner_id}", response_model=PartnerOne)
def read_partner(partner_id: DbInt, activity_limit: Annotated[int, Query(ge=0, le=100)] = 10):
    """The partner with its company, people, deals, leads and recent activity. `organisation_label` is what a company-type partner is called on this install (for example Family); use it when writing to people."""
    partner = get_partner(partner_id)
    if not partner:
        return _not_found()
    company = get_partner(partner["parent_id"]) if partner.get("parent_id") else None
    people = get_children(partner_id)
    attach_tags([partner, *people, *([company] if company else [])])
    _with_metrics(partner)
    if company:
        _with_metrics(company)
    won_keys = pipeline_stages.won_stage_keys()
    is_customer = any(
        d.get("stage") in won_keys
        for d in list_deals(partner_id=partner_id, type="opportunity", include_lost=True)
    )
    activities, activities_has_more = slice_page(
        list_activities_for_partner(partner_id), activity_limit, 0,
    )
    return {"partner": {
        **partner_brief(partner),
        "company": partner_brief(company),
        "people": [partner_brief(p) for p in people],
        "deals": [deal_brief(d) for d in list_deals(partner_id=partner_id)],
        "leads": [deal_brief(d) for d in list_deals(partner_id=partner_id, type="lead")],
        "is_customer": is_customer,
        "activities": [activity_brief(a) for a in activities],
        "activities_has_more": activities_has_more,
        "organisation_label": org_label(),
    }}


@router.post(
    "/partners", status_code=201, response_model=PartnerCreated,
    responses={200: {"model": PartnerCreated, "description": "An email match: the existing partner, status `existing`"}},
)
def create_partner_endpoint(body: PartnerCreate):
    """Create a partner. An email that already exists returns that partner with status `existing` (200)."""
    name = body.name.strip()
    if not name:
        return json_error("name_required", 422)
    email = (body.email or "").strip()
    existing = get_partner_by_email(email) if email else None
    if existing:
        return JSONResponse({"partner": partner_brief(existing), "status": "existing"})
    problem = _parent_problem(body.parent_id)
    if problem:
        return problem
    fields = body.model_dump(exclude={"name"}, exclude_none=True)
    partner_id = create_partner(name, **fields)
    return {"partner": partner_brief(get_partner(partner_id)), "status": "created"}


@router.patch("/partners/{partner_id}", response_model=PartnerOne)
def update_partner_endpoint(partner_id: DbInt, body: PartnerUpdate):
    """Update a partner. With `fill_empty_only` (default) only empty fields change and `is_company` is left alone; an unchanged result is still 200 with the record."""
    partner = get_partner(partner_id)
    if not partner:
        return _not_found()
    updates = body.model_dump(exclude_unset=True, exclude={"fill_empty_only"})
    if not updates:
        return json_error("no_fields", 422)
    if "name" in updates:
        updates["name"] = updates["name"].strip()
        if not updates["name"]:
            return json_error("name_required", 422)
    problem = _parent_problem(updates.get("parent_id"), partner_id)
    if problem:
        return problem
    if body.fill_empty_only:
        applied = {}
        for field, value in updates.items():
            if field == "is_company":
                continue
            if field == "parent_id":
                if not partner.get("parent_id") and value:
                    applied[field] = value
            elif partner.get(field) in (None, "") and value not in (None, ""):
                applied[field] = value
        updates = applied
        if not updates:
            return {"partner": partner_brief(partner)}
    update_partner(partner_id, **updates)
    return {"partner": partner_brief(get_partner(partner_id))}


@router.get("/partners/{partner_id}/tags", response_model=TagsOut)
def read_partner_tags(partner_id: DbInt):
    if not get_partner(partner_id):
        return _not_found()
    return {"tags": tags_for_partner(partner_id)}


@router.patch("/partners/{partner_id}/tags", response_model=TagsOut)
def update_partner_tags(partner_id: DbInt, body: PartnerTagsUpdate):
    if not get_partner(partner_id):
        return _not_found()
    ops = {}
    for sent, key in ((body.tags, "replace"), (body.add_tags, "add"), (body.remove_tags, "remove")):
        if sent is not None:
            parsed, error = parse_tag_list(sent)
            if error:
                return json_error("invalid_tag", 422, message=error)
            ops[key] = parsed
    if not ops:
        return json_error("tags_required", 422, message=TAG_HELP)
    error = apply_partner_tags(partner_id, **ops)
    if error == "not_found":
        return _not_found()
    if error:
        return json_error(error, 422)
    return {"tags": tags_for_partner(partner_id)}


@router.delete("/partners/{partner_id}", response_model=DeleteOut)
def delete_partner_endpoint(partner_id: DbInt, cascade: bool = False):
    """Permanently delete a partner. 409 if it still has people or linked records; `cascade=true` removes the partner's own records. Returns 200 with what was deleted and the ids of other records that had merge links (see docs/DATA_MODEL.md)."""
    result, error = delete_partner(partner_id, cascade=cascade)
    if error == "not_found":
        return _not_found()
    if error:
        return json_error(error, 409, blocking=result)
    return delete_response(partner_id, result)
