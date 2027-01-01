from contextlib import asynccontextmanager
import logging
import os
import shutil
from urllib.parse import urlsplit

from fastapi import FastAPI, Request, Depends
from fastapi.exceptions import RequestValidationError
from fastapi.staticfiles import StaticFiles
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse, Response
from fastapi.templating import Jinja2Templates

from app.database import get_db, get_db_path, init_db
from starlette.exceptions import HTTPException as StarletteHTTPException
from app.routers.api_common import api_http_exception_handler, api_validation_handler
from app.routers import (
    admin, auth, api, api_activities, api_campaigns, api_config, api_deals, api_leads, api_metrics, api_schema,
    api_partners, api_tasks,
)
from app.routers.auth import DEFAULT_LANDING, get_current_user, session_cookie_name
from app.services.actor import request_actor
from app.routers.messages import deliver_message, load_message
from app.services.auth import generate_csrf_token, maybe_bootstrap_admin, should_use_secure_cookies
from app.services.client_ip import warn_if_non_ip_trusted_proxies
from app.services.security_headers import CONTENT_SECURITY_POLICY

_health_db_warned = False
_health_disk_warned = False

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

_INSECURE_SECRET_KEYS = {"dev-secret-change-in-prod"}

# BEGIN IMMEDIATE + rollback (the DB probe in /health) never dirties a page,
# so it stays healthy on a full disk right up until a real write fails.
# Check free space on the DB's filesystem directly instead of waiting for
# that write.
HEALTH_MIN_FREE_MB = int(os.getenv("HEALTH_MIN_FREE_MB", "200"))


def _low_disk_space() -> bool:
    try:
        free_bytes = shutil.disk_usage(os.path.dirname(get_db_path()) or ".").free
    except OSError:
        return False
    return free_bytes < HEALTH_MIN_FREE_MB * 1024 * 1024


def _production_intent() -> bool:
    """True when Secure cookies would be on, or BASE_URL is https.

    `should_use_secure_cookies()` is true whenever BASE_URL is https, even
    if SECURE_COOKIES=false. The extra BASE_URL check is redundant after
    that, and kept so production intent stays obvious.
    """
    return should_use_secure_cookies() or os.getenv("BASE_URL", "").startswith("https://")


def _explicit_disable_docs() -> bool | None:
    raw = os.getenv("DISABLE_DOCS")
    if raw is None or not raw.strip():
        return None
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _docs_disabled() -> bool:
    """Hide Swagger/ReDoc/OpenAPI unless this is clearly local-only.

    DISABLE_DOCS=true always hides; DISABLE_DOCS=false always shows.
    Unset: show only when Secure cookies are off and BASE_URL is unset or
    points at a loopback host (localhost, 127.0.0.1, ::1); hide otherwise,
    so a TLS-fronted instance with an http BASE_URL still hides them.
    """
    explicit = _explicit_disable_docs()
    if explicit is not None:
        return explicit
    if should_use_secure_cookies():
        return True
    base_url = os.getenv("BASE_URL", "").strip()
    if not base_url:
        return False
    return (urlsplit(base_url).hostname or "") not in {"localhost", "127.0.0.1", "::1"}


def _check_secret_key():
    # This app has no public-facing surface (no signup, no email links), but
    # the session cookie is still forgeable with a known SECRET_KEY, so the
    # same warn-in-dev / refuse-in-prod split applies. "Production
    # intent" is https BASE_URL or Secure cookies — not only SECURE_COOKIES=true,
    # so an https deploy that left the example default in .env still refuses.
    secret_key = os.getenv("SECRET_KEY", "dev-secret-change-in-prod")
    if secret_key not in _INSECURE_SECRET_KEYS:
        return
    if _production_intent():
        raise RuntimeError(
            "SECRET_KEY is still the insecure default, but this process looks like "
            "a real deployment (SECURE_COOKIES=true or https BASE_URL). Refusing to "
            "start: this would let anyone forge session/CSRF cookies. Set a real "
            "SECRET_KEY: python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    logger.warning(
        "SECRET_KEY is still the insecure default. Fine for local dev, but must be a "
        "random value before any real deployment."
    )


_CRM_SECTIONS = ("deals", "pipeline", "leads")
_ACTIONS_SECTIONS = ("calls",)
_DEFINITIONS_SECTIONS = (
    "services", "stages", "automations", "lost-reasons", "offers", "icp",
)


def compat_admin_redirect_target(rest_of_path: str, query: str = "") -> str:
    """Relative path for old /admin/* bookmarks. Never a protocol-relative URL.

    `GET /admin/{path}` is world-reachable (crm-web). Concatenating
    `/{rest_of_path}` would turn `/admin//evil.example` into
    `Location: //evil.example`. Only a single relative path is allowed;
    query string is forwarded so `/admin/deals?due=1` keeps the Due filter.
    Sections that now live under `/crm`, `/actions`, or `/definitions`
    (see app/routers/admin.py's crm_router/actions_router) get that
    prefix added back in.
    """
    if (
        not rest_of_path
        or rest_of_path.startswith("/")
        or rest_of_path.startswith("\\")
        or "://" in rest_of_path
        or "\\" in rest_of_path
        or "//" in rest_of_path
    ):
        return DEFAULT_LANDING
    first_segment = rest_of_path.split("/", 1)[0]
    if first_segment in _ACTIONS_SECTIONS:
        prefix = "/actions"
    elif first_segment in _CRM_SECTIONS:
        prefix = "/crm"
    elif first_segment in _DEFINITIONS_SECTIONS:
        prefix = "/definitions"
    else:
        prefix = ""
    target = f"{prefix}/{rest_of_path}"
    if query:
        target = f"{target}?{query}"
    return target


_STATE_CHANGING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

HSTS_HEADER = "max-age=31536000; includeSubDomains"


def _cross_site_cookie_request(request: Request) -> bool:
    """True for a cookie-authenticated, state-changing request whose
    Origin/Referer names a different host than the one it was sent to.

    Defense-in-depth alongside the session-bound CSRF token (a token minted
    outside the target session already fails validation on its own); this
    only rejects when the browser *did* send Origin or Referer and it
    disagrees with Host, so it never breaks a client that omits both.
    """
    if request.method not in _STATE_CHANGING_METHODS:
        return False
    if not request.cookies.get(session_cookie_name()):
        return False
    host = request.headers.get("host", "")
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if not value:
            continue
        if urlsplit(value).netloc != host:
            return True
    return False


def _wants_page(request: Request) -> bool:
    """True for a browser opening a page or sending a form, not the API, htmx or a script."""
    return (
        "text/html" in request.headers.get("accept", "")
        and "hx-request" not in request.headers
        and not request.url.path.startswith("/api")
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """A browser gets the not-found page, also for an address that only takes forms (405)."""
    if exc.status_code in (404, 405) and _wants_page(request):
        return admin.not_found_page(
            request, get_current_user(request), status_code=exc.status_code, headers=exc.headers)
    return await api_http_exception_handler(request, exc)


async def validation_handler(request: Request, exc: RequestValidationError):
    """An id in the address that is not a number is an unknown page too."""
    if _wants_page(request) and all(e["loc"][0] == "path" for e in exc.errors()):
        return admin.not_found_page(request, get_current_user(request))
    return await api_validation_handler(request, exc)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _check_secret_key()
    warn_if_non_ip_trusted_proxies()
    init_db()
    maybe_bootstrap_admin()
    yield


def create_app() -> FastAPI:
    disable_docs = _docs_disabled()
    application = FastAPI(
        title="agent-crm",
        lifespan=lifespan,
        docs_url=None if disable_docs else "/docs",
        redoc_url=None if disable_docs else "/redoc",
        openapi_url=None if disable_docs else "/openapi.json",
    )
    application.mount("/static", StaticFiles(directory="app/static"), name="static")

    application.include_router(auth.router)
    application.include_router(admin.router)
    application.include_router(admin.crm_router)
    application.include_router(admin.actions_router)
    application.include_router(api.router)
    application.include_router(api_partners.router)
    application.include_router(api_deals.router)
    application.include_router(api_leads.router)
    application.include_router(api_activities.router)
    application.include_router(api_activities.calls_router)
    application.include_router(api_config.router)
    application.include_router(api_campaigns.router)
    application.include_router(api_tasks.router)
    application.include_router(api_metrics.router)
    application.include_router(api_schema.router)
    application.add_exception_handler(RequestValidationError, validation_handler)
    application.add_exception_handler(admin.ExpiredForm, admin.expired_form_page)
    application.add_exception_handler(StarletteHTTPException, http_exception_handler)

    @application.middleware("http")
    async def track_actor(request: Request, call_next):
        with request_actor():
            return await call_next(request)

    @application.middleware("http")
    async def security_headers(request: Request, call_next):
        request.state.csrf_token = generate_csrf_token(
            request.cookies.get(session_cookie_name())
        )
        # base.html reads these per request, alongside csrf_token above, so the
        # setup banner needs no per-route template context.
        request.state.secret_key_is_default = (
            os.getenv("SECRET_KEY", "dev-secret-change-in-prod") == "dev-secret-change-in-prod"
        )
        request.state.cookies_insecure = not should_use_secure_cookies()
        load_message(request)
        if _cross_site_cookie_request(request):
            response = Response("Cross-origin request blocked", status_code=403)
        else:
            try:
                response = await call_next(request)
            except Exception:
                # Catch here so every 500 still gets the headers below. Re-raising
                # would skip this middleware and leave Starlette's bare 500.
                logger.exception("Unhandled error on %s", request.url.path)
                if request.url.path.startswith("/api"):
                    response = JSONResponse({"error": "server_error"}, status_code=500)
                else:
                    response = Response("Internal Server Error", status_code=500)
                    if _wants_page(request):
                        try:
                            response = admin.server_error_page(request)
                        except Exception:  # a fault in base.html, say: keep the plain answer
                            logger.exception("The server-error page failed too")
        deliver_message(request, response)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        # Not no-referrer: that makes browsers send "Origin: null" on form POSTs,
        # which _cross_site_cookie_request rejects.
        response.headers["Referrer-Policy"] = "same-origin"
        # Static assets are unversioned URLs (/static/style.css). With only
        # ETag/Last-Modified browsers cache them heuristically, so after a
        # deploy users kept the old CSS. no-cache = always revalidate; the ETag
        # makes that a cheap 304.
        if request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        elif (
            request.cookies.get(session_cookie_name())
            and response.headers.get("content-type", "").startswith("text/html")
        ):
            # Logged-in pages carry contact and deal data. no-store keeps a
            # shared browser or intermediary from retaining that HTML.
            response.headers["Cache-Control"] = "no-store"
        response.headers["Content-Security-Policy"] = CONTENT_SECURITY_POLICY
        if _production_intent():
            response.headers["Strict-Transport-Security"] = HSTS_HEADER
        return response

    @application.get("/", response_class=HTMLResponse)
    async def root(request: Request, user=Depends(get_current_user)):
        if user:
            return RedirectResponse(DEFAULT_LANDING)
        return RedirectResponse("/auth/login")

    @application.get("/health")
    async def health():
        # Cheap write-lock probe: proves the sqlite file is writable and not
        # stuck. A full or read-only volume is a total outage; do not report
        # healthy. Exempt from the rate limiter (this handler never calls it).
        global _health_db_warned
        try:
            with get_db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.rollback()
        except Exception as exc:
            if not _health_db_warned:
                logger.warning("health: database check failed: %s", exc)
                _health_db_warned = True
            return JSONResponse({"status": "unavailable"}, status_code=503)
        _health_db_warned = False

        global _health_disk_warned
        if _low_disk_space():
            if not _health_disk_warned:
                logger.warning("health: free disk space below HEALTH_MIN_FREE_MB=%s", HEALTH_MIN_FREE_MB)
                _health_disk_warned = True
            return JSONResponse({"status": "low_disk_space"}, status_code=503)
        _health_disk_warned = False
        return {"status": "ok"}

    @application.get("/apps", include_in_schema=False)
    async def apps_redirect():
        """The Apps page was replaced by the navigation bar."""
        return RedirectResponse(DEFAULT_LANDING, status_code=307)

    # Compat redirects: every page used to live under /admin/*. Old bookmarks
    # and links in docs (e.g. CRM_ADMIN_URL) should keep working after the
    # /admin prefix was dropped from every route.
    @application.get("/admin", include_in_schema=False)
    async def admin_root_redirect():
        return RedirectResponse(DEFAULT_LANDING, status_code=307)

    @application.get("/admin/{rest_of_path:path}", include_in_schema=False)
    async def admin_redirect(request: Request, rest_of_path: str):
        return RedirectResponse(
            compat_admin_redirect_target(rest_of_path, request.url.query),
            status_code=307,
        )

    return application


app = create_app()
templates = Jinja2Templates(directory="app/templates")
