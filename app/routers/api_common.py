"""Shared pieces for every /api/v1 router (conventions: ARCHITECTURE.md, "REST conventions").

A new resource router is three lines of setup:

    router = api_router()              # or api_router(config=True) for configuration
    @router.get("/things")             # GET needs `read`; other methods need `write` (`admin` if config)
    def list_things(limit: LimitQ = DEFAULT_LIMIT, offset: OffsetQ = 0): ...

Auth, rate limit, body size cap and content-type check run before FastAPI
parses the body, so an unauthenticated caller never gets a body parsed.
"""

from typing import Annotated

from fastapi import APIRouter, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict

from app.serialize import paginate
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

LimitQ = Annotated[int, Query(ge=1, le=MAX_LIMIT)]
OffsetQ = Annotated[int, Query(ge=0)]


class ApiModel(BaseModel):
    """Base for request bodies. Unknown fields are a 422, so a typo is not silently dropped."""
    model_config = ConfigDict(extra="forbid")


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
        return ident, True
    return identity


async def _gate(request: Request, required_scope: str):
    """Auth + rate limit, then body cap and content type. Returns an error response or None."""
    blocked = api_rate_limited(
        request, request.headers.get("x-api-key", ""), RATE_LIMIT_ACTION,
        scoped_identity(required_scope),
    )
    if blocked:
        return blocked
    if content_length_exceeds_cap(request):
        return json_error("payload_too_large", 413, close=True)
    if body_is_present(request):
        if not is_json_content_type(request.headers.get("content-type") or ""):
            return json_error("unsupported_media_type", 415, close=True)
        if request.headers.get("content-length") is None:
            # Chunked upload: no declared size, so read it under the cap here.
            raw = await read_body_capped(request)
            if raw is None:
                return json_error("payload_too_large", 413, close=True)
            request._body = raw  # Starlette's own cache; the handler reads it from here.
    return None


class ApiRoute(APIRoute):
    """Runs the auth gate before the endpoint. GET/HEAD need `read`, the rest `write_scope`."""
    write_scope = "write"

    def get_route_handler(self):
        handler = super().get_route_handler()
        needed = "read" if self.methods <= {"GET", "HEAD"} else self.write_scope

        async def gated(request: Request):
            denied = await _gate(request, needed)
            return denied if denied else await handler(request)

        return gated


class AdminApiRoute(ApiRoute):
    write_scope = "admin"


def api_router(*, config: bool = False, **kwargs) -> APIRouter:
    """A /api/v1 router. `config=True` for configuration resources: writes need `admin`."""
    return APIRouter(
        prefix="/api/v1", route_class=AdminApiRoute if config else ApiRoute, **kwargs,
    )


def slice_page(rows, limit: int, offset: int):
    """(rows for this page, has_more) from a full list."""
    return paginate(list(rows)[offset:], limit)


async def api_validation_handler(request: Request, exc: RequestValidationError):
    """422 in the API error shape for /api/v1; other routes keep FastAPI's default."""
    if not request.url.path.startswith("/api/v1"):
        return await request_validation_exception_handler(request, exc)
    details = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
    return json_error("validation_error", 422, details=details)
