"""Shared pieces for every /api/v1 router (conventions: ARCHITECTURE.md, "REST conventions").

A new resource router is three lines of setup:

    router = api_router()              # or api_router(config=True) for configuration
    @router.get("/things")             # GET needs `read`; other methods need `write` (`admin` if config)
    def list_things(limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0): ...

Auth, rate limit, body size cap and content-type check run before FastAPI
parses the body, so an unauthenticated caller never gets a body parsed.
"""

import re
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Query, Request, Security
from fastapi.security import APIKeyHeader
from fastapi.exception_handlers import http_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import JSONResponse, Response
from fastapi.routing import APIRoute
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.serialize import paginate
from app.services.actor import AGENT, identify
from app.services.api_keys import find_api_key, mark_api_key_used, scope_allows
from app.services.auth import (
    check_rate_limit_retry,
    get_rate_limit_key,
    user_key_rate_limit_identity,
)
from app.services.client_ip import get_client_ip

MAX_BODY_BYTES = 1 * 1024 * 1024  # 1 MiB
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
RATE_LIMIT_ACTION = "rest_api"

# SQLite integers are signed 64-bit; a bigger value would be an OverflowError (500) at the bind.
# Every integer a caller can send is bounded: DbInt, or `ge=...` plus `le=DB_MAX`.
DB_MAX = 2**63 - 1
DbInt = Annotated[int, Field(ge=-(2**63), le=DB_MAX)]

LimitQ = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
OffsetQ = Annotated[int, Query(ge=0, le=DB_MAX)]


def _iso_date(value: str) -> str:
    """YYYY-MM-DD, or "" (which clears the field). Anything else is a 422 `invalid_date`."""
    if value != "":
        try:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                raise ValueError
            date.fromisoformat(value)
        except ValueError:
            raise ValueError("invalid_date") from None
    return value


# A date sent as text. Use `IsoDate | None` for a nullable field.
IsoDate = Annotated[str, AfterValidator(_iso_date)]


def is_valid_unicode(value) -> bool:
    """False if any text in a parsed JSON value holds a lone surrogate, which
    can be neither stored nor sent back."""
    # A stack, not recursion: JSON can nest deeper than Python can recurse.
    pending = [value]
    while pending:
        item = pending.pop()
        if isinstance(item, str):
            try:
                item.encode("utf-8")
            except UnicodeEncodeError:
                return False
        elif isinstance(item, dict):
            pending.extend(item.keys())
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return True


class ApiModel(BaseModel):
    """Base for request bodies. Unknown fields are a 422, so a typo is not silently dropped.
    NaN and Infinity are rejected. An explicit `null` clears a nullable field; a field
    declared without `| None` rejects it."""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    @field_validator("*", mode="before")
    @classmethod
    def _valid_unicode(cls, value):
        if not is_valid_unicode(value):
            raise ValueError("invalid_unicode")
        return value


class ErrorOut(BaseModel):
    """Every error body. `blocking` is on 409s, `details` on `validation_error`."""
    error: str
    message: str | None = None
    details: list[dict] | None = None
    blocking: dict | None = None


class Out(BaseModel):
    """Base for response models: the named fields are documented, the rest pass through."""
    model_config = ConfigDict(extra="allow")


class DeleteOut(Out):
    """200 body of every delete. `deleted` has `id` except for a tag (no numeric id); the lists are empty when there is nothing to report."""
    deleted: dict[str, int]
    merge_sources_unlinked: list[int] = []
    merge_targets: list[int] = []


def delete_response(record_id: int, result: dict):
    """The 200 body of a delete: what was removed, plus merge links to other records."""
    result["deleted"] = {"id": record_id, **result["deleted"]}
    return JSONResponse(result)


_ERRORS = {
    401: "invalid_api_key: missing or unknown X-API-Key",
    403: "insufficient_scope: the key's scope is too low",
    404: "not_found",
    409: "The request conflicts with the record's state; see `blocking`",
    411: "length_required: send a Content-Length header with a body",
    413: "payload_too_large",
    415: "unsupported_media_type: send application/json",
    422: "validation_error (with `details`), invalid_json, or a named rule such as invalid_stage",
    429: "rate_limited (see Retry-After)",
}
ERROR_RESPONSES = {code: {"model": ErrorOut, "description": text} for code, text in _ERRORS.items()}
_api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False, description="Per-user API key")


def json_error(error: str, status_code: int, *, close: bool = False, **extra):
    # Connection: close on paths that have not drained request.stream(), so a
    # keep-alive / pooled proxy connection is not left with unread request bytes.
    headers = {"Connection": "close"} if close else None
    return JSONResponse({"error": error, **extra}, status_code=status_code, headers=headers)


def api_rate_limited(request: Request, x_api_key: str, action: str, identity_fn):
    """Auth first. An unknown key is a 401 counted against the IP bucket. A known key uses its
    own bucket, and one with too low a scope is then a 403."""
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
        return json_error("invalid_api_key", 401, close=True)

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
        return json_error("insufficient_scope", 403, close=True)
    return None


def content_length_exceeds_cap(request: Request) -> bool:
    raw = request.headers.get("content-length")
    if raw is None:
        return False
    try:
        return int(raw) > MAX_BODY_BYTES
    except ValueError:
        return False


def is_json_content_type(content_type: str) -> bool:
    media_type = content_type.split(";")[0].strip().lower()
    return media_type == "application/json"


def body_is_present(request: Request) -> bool:
    raw = request.headers.get("content-length")
    if raw is not None:
        try:
            return int(raw) > 0
        except ValueError:
            return True
    transfer_encoding = request.headers.get("transfer-encoding", "")
    return bool(transfer_encoding.strip())


async def read_body_capped(request: Request):
    """Read the request body. Returns None if it exceeds MAX_BODY_BYTES."""
    chunks = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > MAX_BODY_BYTES:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def scoped_identity(required_scope: str):
    """identity_fn(x_api_key) -> (rate-limit identity, scope_ok) for api_rate_limited.

    A per-user key with `required_scope` or higher. Deprecated env keys
    (CRM_API_KEY, CRM_STAGES_API_KEY) are not accepted here.
    """
    def identity(x_api_key: str):
        row = find_api_key(x_api_key)
        if not row:
            return None, False
        ident = user_key_rate_limit_identity(row["id"])
        if not scope_allows(row.get("scope") or "", required_scope):
            return ident, False
        mark_api_key_used(row["id"])
        identify(AGENT, row["id"], row["label"])
        return ident, True
    return identity


async def _gate(request: Request, required_scope: str, query_params: set):
    """Auth + rate limit, then body cap and content type. Returns an error response or None."""
    blocked = api_rate_limited(
        request, request.headers.get("x-api-key", ""), RATE_LIMIT_ACTION,
        scoped_identity(required_scope),
    )
    if blocked:
        return blocked
    if content_length_exceeds_cap(request):
        return json_error("payload_too_large", 413, close=True)
    unknown = sorted(set(request.query_params) - query_params)
    if unknown:
        details = [{"loc": ["query", name], "msg": "unknown query parameter"} for name in unknown]
        return json_error("validation_error", 422, details=details)
    if body_is_present(request):
        if not is_json_content_type(request.headers.get("content-type") or ""):
            return json_error("unsupported_media_type", 415, close=True)
        if request.headers.get("content-length") is None:
            return json_error("length_required", 411, close=True)
    return None


def declared_query_params(dependant) -> set:
    """Every query parameter name the endpoint accepts: its own, those of its `Depends(...)`
    sub-dependencies, and the fields (and aliases) of a `Annotated[Model, Query()]` model."""
    names = set()
    for param in dependant.query_params:
        model = param.field_info.annotation
        if isinstance(model, type) and issubclass(model, BaseModel):
            for field, info in model.model_fields.items():
                names.add(field)
                names.update(a for a in (info.alias, info.validation_alias) if isinstance(a, str))
        else:
            names.add(param.alias)
    for sub in dependant.dependencies:
        names |= declared_query_params(sub)
    return names


def _is_api_path(path: str) -> bool:
    return path == "/api/v1" or path.startswith("/api/v1/")


class ApiRoute(APIRoute):
    """Runs the auth gate before the endpoint. GET/HEAD need `read`, the rest `write_scope`."""
    write_scope = "write"

    def get_route_handler(self):
        handler = super().get_route_handler()
        needed = "read" if self.methods <= {"GET", "HEAD"} else self.write_scope
        declared = declared_query_params(self.dependant)

        async def gated(request: Request):
            denied = await _gate(request, needed, declared)
            return denied if denied else await handler(request)

        return gated


class AdminApiRoute(ApiRoute):
    write_scope = "admin"


def api_router(*, config: bool = False, **kwargs) -> APIRouter:
    """A /api/v1 router. `config=True` for configuration resources: writes need `admin`."""
    return APIRouter(
        prefix="/api/v1",
        route_class=AdminApiRoute if config else ApiRoute,
        dependencies=[Security(_api_key_header)],  # documents the scheme; _gate does the check
        responses=ERROR_RESPONSES,
        **kwargs,
    )


def slice_page(rows, limit: int, offset: int):
    """(rows for this page, has_more) from a full list."""
    # ponytail: callers load the whole list, then slice. Fine while a table fits in
    # memory; push LIMIT/OFFSET (with an id tiebreak in ORDER BY) into the service when it doesn't.
    return paginate(list(rows)[offset:], limit)


async def api_validation_handler(request: Request, exc: RequestValidationError):
    """422 in the API error shape for /api/v1; other routes keep FastAPI's default."""
    if not _is_api_path(request.url.path):
        return await request_validation_exception_handler(request, exc)
    errors = exc.errors()
    if any(e["type"] == "json_invalid" for e in errors):
        return json_error("invalid_json", 422)
    # An unknown field's name is the caller's text, so it may not be encodable.
    details = [{"loc": [p.encode("utf-8", "replace").decode() if isinstance(p, str) else p for p in e["loc"]],
                "msg": e["msg"]} for e in errors]
    if any(e["type"] == "value_error" and e["msg"].endswith("invalid_date") for e in errors):
        return json_error("invalid_date", 422, details=details)
    return json_error("validation_error", 422, details=details)


async def api_http_exception_handler(request: Request, exc: StarletteHTTPException):
    """Unknown paths and wrong methods under /api/v1 use the API error shape."""
    code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code)
    if not _is_api_path(request.url.path) or not code:
        return await http_exception_handler(request, exc)
    return JSONResponse({"error": code}, status_code=exc.status_code, headers=exc.headers)
