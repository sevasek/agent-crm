import json
import logging
import math

from fastapi import APIRouter, Request, Header
from fastapi.responses import JSONResponse, Response

from app.services.api_keys import find_api_key, mark_api_key_used, scope_allows
from app.services.auth import (
    check_env_api_key,
    check_rate_limit_retry,
    env_key_rate_limit_identity,
    get_rate_limit_key,
    user_key_rate_limit_identity,
)
from app.services.client_ip import get_client_ip, ip_allowlist_permits
from app.services.leads import DEPRECATION_TYPE_OMITTED, ingest_lead
from app.services import pipeline_stages

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["api"])

MAX_LEADS = 100
MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB


def _json_error(error: str, status_code: int, *, close: bool = False):
    # Connection: close on paths that have not drained request.stream(), so a
    # keep-alive / pooled proxy connection is not left with unread request bytes.
    headers = {"Connection": "close"} if close else None
    return JSONResponse({"error": error}, status_code=status_code, headers=headers)


def _key_identity(required_scope: str, legacy_env: str):
    """Return identity_fn(x_api_key) -> (rate-limit identity, scope_ok).

    A per-user key from Account Settings must carry `required_scope` (or a
    higher one). A known key with too low a scope is (its identity, False):
    the caller answers 403 and never falls through to the env secret.
    `last_used_at` is only touched when the key is accepted. `legacy_env` is
    the shared env secret this route accepted before scoped keys; it still
    works but is deprecated (#217) and is removed with MCP (#220).
    """
    def identity(x_api_key: str):
        row = find_api_key(x_api_key)
        if row:
            ident = user_key_rate_limit_identity(row["id"])
            if not scope_allows(row.get("scope") or "", required_scope):
                return ident, False
            mark_api_key_used(row["id"])
            return ident, True
        if check_env_api_key(x_api_key, legacy_env):
            _warn_legacy_key(legacy_env)
            return env_key_rate_limit_identity(legacy_env), True
        return None, False
    return identity


_warned_legacy_keys: set[str] = set()


def _warn_legacy_key(env_name: str) -> None:
    # Once per process, so a busy bot does not flood the log.
    if env_name not in _warned_legacy_keys:
        _warned_legacy_keys.add(env_name)
        logger.warning(
            "%s is deprecated: create a scoped key in Account Settings instead", env_name,
        )


_leads_api_identity = _key_identity("write", "CRM_API_KEY")
_stages_api_identity = _key_identity("admin", "CRM_STAGES_API_KEY")
# The stage GETs only look things up, so a `read` key is enough.
_stages_read_identity = _key_identity("read", "CRM_STAGES_API_KEY")


def _check_api_key(x_api_key: str) -> bool:
    return _leads_api_identity(x_api_key)[1]


# Separate lists. Unset = no IP restriction (other clients, local dev).
# A non-empty list that parses to nothing fails closed. /mcp is not listed:
# hosted connectors have no stable address.
LEADS_IP_ALLOWLIST_ENV = "LEADS_IP_ALLOWLIST"
STAGES_IP_ALLOWLIST_ENV = "STAGES_IP_ALLOWLIST"


def _allowlist_blocked(request: Request, env_name: str):
    if ip_allowlist_permits(get_client_ip(request), env_name):
        return None
    return _json_error("ip_not_allowlisted", 403, close=True)


def _api_rate_limited(request: Request, x_api_key: str, action: str, identity_fn):
    """Auth first. Failed auth counts toward the IP bucket; success uses key id."""
    identity, scope_ok = identity_fn(x_api_key)
    if identity is None:
        ip = get_client_ip(request)
        allowed, retry_after = check_rate_limit_retry(
            get_rate_limit_key(ip), action=action,
        )
        if not allowed:
            return JSONResponse(
                {"error": "rate_limited"},
                status_code=429,
                headers={"Retry-After": str(retry_after), "Connection": "close"},
            )
        return _json_error("invalid_api_key", 401, close=True)

    allowed, retry_after = check_rate_limit_retry(
        identity, action=action, authenticated=True,
    )
    if not allowed:
        return JSONResponse(
            {"error": "rate_limited"},
            status_code=429,
            headers={"Retry-After": str(retry_after), "Connection": "close"},
        )
    if not scope_ok:
        return _json_error("insufficient_scope", 403, close=True)
    return None


def _content_length_exceeds_cap(request: Request) -> bool:
    raw = request.headers.get("content-length")
    if raw is None:
        return False
    try:
        return int(raw) > MAX_BODY_BYTES
    except ValueError:
        return False


def _is_json_content_type(content_type: str) -> bool:
    media_type = content_type.split(";")[0].strip().lower()
    return media_type == "application/json"


def _body_is_present(request: Request) -> bool:
    raw = request.headers.get("content-length")
    if raw is not None:
        try:
            return int(raw) > 0
        except ValueError:
            return True
    transfer_encoding = request.headers.get("transfer-encoding", "")
    return bool(transfer_encoding.strip())


async def _read_body_capped(request: Request):
    """Read the request body. Returns None if it exceeds MAX_BODY_BYTES."""
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


@router.post("/leads")
async def create_leads(request: Request, x_api_key: str = Header(default="")):
    blocked = _allowlist_blocked(request, LEADS_IP_ALLOWLIST_ENV)
    if blocked:
        return blocked
    # Only the X-API-Key header authenticates. Query-string values (api_key,
    # apikey, x-api-key, …) are ignored and never compared. Failed auth is
    # what fills the unauthenticated IP bucket; a valid key uses its own.
    gated = _api_rate_limited(request, x_api_key, "leads_api", _leads_api_identity)
    if gated:
        return gated

    if _content_length_exceeds_cap(request):
        return _json_error("payload_too_large", 413, close=True)

    if _body_is_present(request) and not _is_json_content_type(
        request.headers.get("content-type") or ""
    ):
        return _json_error("unsupported_media_type", 415, close=True)

    raw = await _read_body_capped(request)
    if raw is None:
        return _json_error("payload_too_large", 413, close=True)

    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _json_error("invalid_json", 422)

    if not isinstance(body, dict):
        return _json_error("invalid_body_shape", 422)

    leads = body.get("leads")
    if not isinstance(leads, list) or not leads:
        return _json_error("empty_leads_list", 422)

    if len(leads) > MAX_LEADS:
        return _json_error("too_many_leads", 422)

    results = []
    type_omitted = False
    for lead in leads:
        if not isinstance(lead, dict):
            results.append({"email": "", "status": "invalid", "type_defaulted": True})
            type_omitted = True
            continue
        result = ingest_lead(lead)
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
# learns what it takes to close and upsell. Gated by an `admin`-scope key
# (or the deprecated CRM_STAGES_API_KEY): pipeline config (roles, reorder,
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
    gated = _api_rate_limited(request, x_api_key, action, _stages_api_identity)
    if gated:
        return None, gated

    if _content_length_exceeds_cap(request):
        return None, _json_error("payload_too_large", 413, close=True)

    if _body_is_present(request) and not _is_json_content_type(
        request.headers.get("content-type") or ""
    ):
        return None, _json_error("unsupported_media_type", 415, close=True)

    raw = await _read_body_capped(request)
    if raw is None:
        return None, _json_error("payload_too_large", 413, close=True)
    if not raw:
        return {}, None

    try:
        body = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None, _json_error("invalid_json", 422)

    if not isinstance(body, dict):
        return None, _json_error("invalid_body_shape", 422)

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
    return _api_rate_limited(request, x_api_key, action, identity_fn)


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
        return _json_error("not_found", 404)
    return {"stage": _serialize_stage(stage)}


@router.post("/stages")
async def create_stage_endpoint(request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    key = body.get("key")
    label = body.get("label")
    if not isinstance(key, str) or not isinstance(label, str):
        return _json_error("key_and_label_required", 422)

    position = None
    if "position" in body:
        position = _safe_int(body["position"])
        if position is None:
            return _json_error("invalid_position", 422)

    bool_kwargs, bad_field = _stage_bool_kwargs(body)
    if bad_field:
        return _json_error(f"invalid_{bad_field}", 422)

    stage, error_code = pipeline_stages.create_stage(key, label, position=position, **bool_kwargs)
    if error_code:
        return _json_error(error_code, 422)
    return JSONResponse({"stage": _serialize_stage(stage)}, status_code=201)


@router.patch("/stages/{key}")
async def update_stage_endpoint(key: str, request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    fields, bad_field = _stage_bool_kwargs(body)
    if bad_field:
        return _json_error(f"invalid_{bad_field}", 422)
    if "label" in body:
        if not isinstance(body["label"], str):
            return _json_error("invalid_label", 422)
        fields["label"] = body["label"]
    if "position" in body:
        position = _safe_int(body["position"])
        if position is None:
            return _json_error("invalid_position", 422)
        fields["position"] = position

    stage, error_code = pipeline_stages.update_stage(key, **fields)
    if error_code:
        return _json_error(error_code, 404 if error_code == "not_found" else 422)
    return {"stage": _serialize_stage(stage)}


@router.delete("/stages/{key}")
async def delete_stage_endpoint(key: str, request: Request, x_api_key: str = Header(default="")):
    error = _authenticate_get(request, x_api_key, identity_fn=_stages_api_identity)
    if error:
        return error
    ok, error_code = pipeline_stages.delete_stage(key)
    if not ok:
        return _json_error(error_code, 404 if error_code == "not_found" else 409)
    return Response(status_code=204)


@router.post("/stages/reorder")
async def reorder_stages_endpoint(request: Request, x_api_key: str = Header(default="")):
    body, error = await _authenticated_json_body(request, x_api_key, "stages_api")
    if error:
        return error

    order = body.get("order")
    if not isinstance(order, list) or not order or not all(isinstance(k, str) for k in order):
        return _json_error("invalid_order", 422)

    ok, error_code = pipeline_stages.reorder_stages(order)
    if not ok:
        return _json_error(error_code, 422)
    return {"stages": [_serialize_stage(s) for s in pipeline_stages.list_stages()]}
