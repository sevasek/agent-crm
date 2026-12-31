import json
import logging
import math
from typing import Annotated

from fastapi import APIRouter, Request, Header, Security
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

from app.routers.api_common import (
    MAX_BODY_BYTES,  # noqa: F401  (tests import it from here)
    is_valid_unicode,
    api_rate_limited,
    body_is_present,
    content_length_exceeds_cap,
    is_json_content_type,
    json_error,
    read_body_capped,
    ERROR_RESPONSES,
    Out,
    _api_key_header,
    scoped_identity,
)
from app.services.client_ip import get_client_ip, ip_allowlist_permits
from app.services.leads import (
    ALLOWED_LEAD_KEYS, DEPRECATION_TYPE_OMITTED, ingest_lead, is_type_omitted,
)
from app.services import pipeline_stages

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["api"], dependencies=[Security(_api_key_header)])

MAX_LEADS = 100


_leads_api_identity = scoped_identity("write")
_stages_api_identity = scoped_identity("admin")
# The stage GETs only look things up, so a `read` key is enough.
_stages_read_identity = scoped_identity("read")


# Separate lists. Unset = no IP restriction (other clients, local dev).
# A non-empty list that parses to nothing fails closed.
LEADS_IP_ALLOWLIST_ENV = "LEADS_IP_ALLOWLIST"
STAGES_IP_ALLOWLIST_ENV = "STAGES_IP_ALLOWLIST"


def _allowlist_blocked(request: Request, env_name: str):
    if ip_allowlist_permits(get_client_ip(request), env_name):
        return None
    return json_error("ip_not_allowlisted", 403, close=True)


_SqliteInt = Annotated[int, Field(ge=-(2**63), le=2**63 - 1)]


class LeadIn(BaseModel):
    """One lead. Only these fields are kept (`ALLOWED_LEAD_KEYS`); others are dropped. Values are
    coerced, not rejected: a bad item comes back as `status: invalid` instead of failing the batch."""
    model_config = ConfigDict(extra="allow")
    name: str | None = Field(None, description="One of `name` or `company_name` is required")
    email: str | None = None
    company_name: str | None = Field(None, description="One of `name` or `company_name` is required")
    is_company: bool | None = None
    type: str | None = Field(None, description="`lead` (default) or `opportunity`; an opportunity needs a valid `service_slug`, else `invalid_service`")
    service_slug: str | None = None
    phone: str | None = None
    title: str | None = None
    website: str | None = None
    address: str | None = None
    social_url: str | None = None
    linkedin_url: str | None = None
    x_url: str | None = None
    instagram_url: str | None = None
    facebook_url: str | None = None
    youtube_url: str | None = None
    preferred_channel: str | None = None
    industry: str | None = None
    team_size: _SqliteInt | None = None
    source: str | None = None
    value_estimate: float | None = None
    pain_points: str | None = None
    goals: str | None = None
    next_action: str | None = None
    next_action_date: str | None = None
    owner_key: str | None = None
    offer_id: _SqliteInt | None = None
    external_ref: str | None = None
    tags: list[str] | None = Field(None, description="Merged onto the open deal; omit to leave tags alone")
    probability: _SqliteInt | None = None
    priority: _SqliteInt | None = None
    expected_close: str | None = None


class LeadsIn(BaseModel):
    """Request body: 1 to 100 leads. Documentation only: the handler parses the body itself."""
    leads: list[LeadIn] = Field(min_length=1, max_length=MAX_LEADS)


class LeadResult(Out):
    email: str
    status: str = Field(description="created, existing_partner_new_deal, duplicate_open_deal, duplicate_open_lead, duplicate_open_opportunity, invalid or invalid_service")
    type: str | None = Field(None, description="`lead` or `opportunity`; absent on invalid items")
    deal_id: int | None = None
    lead_id: int | None = Field(None, description="Same as `deal_id` when the record is a lead")
    partner_id: int | None = None
    also_matched: list[int] | None = Field(None, description="Other open deals that matched on strong keys")
    type_defaulted: bool | None = Field(None, description="Present when `type` was omitted")


class LeadsOut(BaseModel):
    results: list[LeadResult]


def _leads_in_schema() -> dict:
    # Inline LeadIn: FastAPI does not hoist a hand-written schema's $defs into components.
    schema = LeadsIn.model_json_schema()
    schema["properties"]["leads"]["items"] = schema.pop("$defs")["LeadIn"]
    return schema


@router.post(
    "/leads",
    response_model=LeadsOut,
    responses={403: ERROR_RESPONSES[403], 401: ERROR_RESPONSES[401], 413: ERROR_RESPONSES[413],
               415: ERROR_RESPONSES[415], 422: ERROR_RESPONSES[422], 429: ERROR_RESPONSES[429]},
    # The handler parses the body itself (its own error codes), so declare the schema here.
    openapi_extra={"requestBody": {"required": True, "content": {"application/json": {
        "schema": _leads_in_schema()}}}},
)
async def create_leads(request: Request, x_api_key: str = Header(default="")):
    blocked = _allowlist_blocked(request, LEADS_IP_ALLOWLIST_ENV)
    if blocked:
        return blocked
    # Only the X-API-Key header authenticates. Query-string values (api_key,
    # apikey, x-api-key, …) are ignored and never compared. Failed auth is
    # what fills the unauthenticated IP bucket; a valid key uses its own.
    gated = api_rate_limited(request, x_api_key, "leads_api", _leads_api_identity)
    if gated:
        return gated

    if content_length_exceeds_cap(request):
        return json_error("payload_too_large", 413, close=True)

    if body_is_present(request) and not is_json_content_type(
        request.headers.get("content-type") or ""
    ):
        return json_error("unsupported_media_type", 415, close=True)

    raw = await read_body_capped(request)
    if raw is None:
        return json_error("payload_too_large", 413, close=True)

    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return json_error("invalid_json", 422)

    if not isinstance(body, dict):
        return json_error("invalid_body_shape", 422)

    leads = body.get("leads")
    if not isinstance(leads, list) or not leads:
        return json_error("empty_leads_list", 422)

    if len(leads) > MAX_LEADS:
        return json_error("too_many_leads", 422)

    results = []
    type_omitted = False
    for lead in leads:
        if not isinstance(lead, dict):
            results.append({"email": "", "status": "invalid", "type_defaulted": True})
            type_omitted = True
            continue
        # Unknown keys are dropped, so only the ones that are kept need checking.
        if is_valid_unicode({k: v for k, v in lead.items() if k in ALLOWED_LEAD_KEYS}):
            result = ingest_lead(lead)
        else:
            result = {"email": "", "status": "invalid"}
            if is_type_omitted(lead):
                result["type_defaulted"] = True
        results.append(result)
        if result.get("type_defaulted"):
            type_omitted = True
    headers = {}
    if type_omitted:
        headers["Deprecation"] = DEPRECATION_TYPE_OMITTED
    return JSONResponse({"results": results}, headers=headers)


# ==================== Pipeline stages ====================
# The deal pipeline (new -> contacted -> qualified -> ... -> won/lost) is
# configurable, not hardcoded — see app.services.pipeline_stages. These
# endpoints let a script or agent read/reshape the workflow as the business
# learns what it takes to close and upsell. Gated by an `admin`-scope key: pipeline config (roles, reorder,
# delete) is a much bigger blast radius than "post a lead", so a `write`
# key that can ingest leads cannot reshape the pipeline.

_STAGE_BOOL_FIELDS = ("is_default", "is_qualified_pool", "triggers_nurture", "is_won", "is_lost")


def _serialize_stage(stage: dict) -> dict:
    out = dict(stage)
    for field in _STAGE_BOOL_FIELDS:
        out[field] = bool(out.get(field))
    if out.get("is_lost"):
        out["deprecated_fields"] = ["is_lost"]
    return out


def _stage_bool_kwargs(body: dict):
    """Returns (kwargs, None) or (None, bad_field_name). Only real booleans
    (or 0/1) are accepted — in Python `bool("false")` is True, so a JSON
    string would otherwise silently turn a flag on instead of off."""
    kwargs = {}
    for field in _STAGE_BOOL_FIELDS:
        if field not in body:
            continue
        value = body[field]
        if isinstance(value, bool):
            kwargs[field] = value
        elif value in (0, 1):
            kwargs[field] = bool(value)
        else:
            return None, field
    return kwargs, None


# SQLite INTEGER is signed 64-bit; Python's int is unbounded, so a value
# outside this range would raise OverflowError on bind rather than fail
# validation here. Same bounds as leads.py's _in_sqlite_int_range.
_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def _safe_int(value):
    """int for a real int or finite float within SQLite's signed 64-bit
    range; None for anything else (bool, NaN/Infinity, out of range,
    non-numeric) rather than letting int() or a later SQLite bind raise."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if _SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX else None
    if isinstance(value, float) and math.isfinite(value):
        converted = int(value)
        return converted if _SQLITE_INT_MIN <= converted <= _SQLITE_INT_MAX else None
    return None


async def _authenticated_json_body(request: Request, x_api_key: str, action: str):
    """Common preamble for the mutating stage endpoints: auth + rate limit,
    size cap, content-type, then a parsed JSON object. Returns (body, None) on
    success, or (None, error_response) to return immediately."""
    blocked = _allowlist_blocked(request, STAGES_IP_ALLOWLIST_ENV)
    if blocked:
        return None, blocked
    gated = api_rate_limited(request, x_api_key, action, _stages_api_identity)
    if gated:
        return None, gated

    if content_length_exceeds_cap(request):
        return None, json_error("payload_too_large", 413, close=True)

    if body_is_present(request) and not is_json_content_type(
        request.headers.get("content-type") or ""
    ):
        return None, json_error("unsupported_media_type", 415, close=True)

    raw = await read_body_capped(request)
    if raw is None:
        return None, json_error("payload_too_large", 413, close=True)
    if not raw:
        return {}, None

    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError, RecursionError):
        return None, json_error("invalid_json", 422)

    if not isinstance(body, dict):
        return None, json_error("invalid_body_shape", 422)

    if not is_valid_unicode(body):
        return None, json_error("validation_error", 422)

    return body, None


def _authenticate_get(
    request: Request, x_api_key: str, action: str = "stages_api",
    identity_fn=_stages_read_identity,
):
    """Allowlist, then auth + rate limit for endpoints with no body.

    Defaults to the `read` identity (the stage GETs); DELETE passes the admin one.
    """
    blocked = _allowlist_blocked(request, STAGES_IP_ALLOWLIST_ENV)
    if blocked:
        return blocked
    return api_rate_limited(request, x_api_key, action, identity_fn)


@router.get("/stages")
async def list_stages_endpoint(request: Request, x_api_key: str = Header(default="")):
    error = _authenticate_get(request, x_api_key)
    if error:
        return error
    return {"stages": [_serialize_stage(s) for s in pipeline_stages.list_stages()]}


@router.get("/stages/{key}")
async def get_stage_endpoint(key: str, request: Request, x_api_key: str = Header(default="")):
    error = _authenticate_get(request, x_api_key)
    if error:
        return error
    stage = pipeline_stages.get_stage(key)
    if not stage:
        return json_error("not_found", 404)
    return {"stage": _serialize_stage(stage)}


@router.post("/stages")
async def create_stage_endpoint(request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    key = body.get("key")
    label = body.get("label")
    if not isinstance(key, str) or not isinstance(label, str):
        return json_error("key_and_label_required", 422)

    position = None
    if "position" in body:
        position = _safe_int(body["position"])
        if position is None:
            return json_error("invalid_position", 422)

    bool_kwargs, bad_field = _stage_bool_kwargs(body)
    if bad_field:
        return json_error(f"invalid_{bad_field}", 422)

    stage, error_code = pipeline_stages.create_stage(key, label, position=position, **bool_kwargs)
    if error_code:
        return json_error(error_code, 422)
    return JSONResponse({"stage": _serialize_stage(stage)}, status_code=201)


@router.patch("/stages/{key}")
async def update_stage_endpoint(key: str, request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    fields, bad_field = _stage_bool_kwargs(body)
    if bad_field:
        return json_error(f"invalid_{bad_field}", 422)
    if "label" in body:
        if not isinstance(body["label"], str):
            return json_error("invalid_label", 422)
        fields["label"] = body["label"]
    if "position" in body:
        position = _safe_int(body["position"])
        if position is None:
            return json_error("invalid_position", 422)
        fields["position"] = position

    stage, error_code = pipeline_stages.update_stage(key, **fields)
    if error_code:
        return json_error(error_code, 404 if error_code == "not_found" else 422)
    return {"stage": _serialize_stage(stage)}


@router.delete("/stages/{key}")
async def delete_stage_endpoint(key: str, request: Request, x_api_key: str = Header(default="")):
    error = _authenticate_get(request, x_api_key, identity_fn=_stages_api_identity)
    if error:
        return error
    ok, error_code = pipeline_stages.delete_stage(key)
    if not ok:
        return json_error(error_code, 404 if error_code == "not_found" else 409)
    return Response(status_code=204)


@router.post("/stages/reorder")
async def reorder_stages_endpoint(request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    order = body.get("order")
    if not isinstance(order, list) or not order or not all(isinstance(k, str) for k in order):
        return json_error("invalid_order", 422)

    ok, error_code = pipeline_stages.reorder_stages(order)
    if not ok:
        return json_error(error_code, 422)
    return {"stages": [_serialize_stage(s) for s in pipeline_stages.list_stages()]}
