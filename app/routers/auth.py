import hashlib
import os
import secrets
from urllib.parse import unquote, urlencode, urlsplit

from fastapi import APIRouter, Request, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import URLSafeTimedSerializer

from app.database import get_db, get_install_id
from app.services.actor import USER, identify
from app.services.auth import (
    check_login, generate_csrf_token, validate_csrf_token,
    check_rate_limit, get_rate_limit_key, password_change_required,
    should_use_secure_cookies,
)
from app.services.client_ip import get_client_ip

router = APIRouter(prefix="/auth", tags=["auth"])
templates = Jinja2Templates(directory="app/templates")

SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-in-prod")
# Cookie max_age is browser-side. loads(max_age=...) is the cryptographic
# expiry: a stolen token is rejected after this many seconds even if the
# browser still sends it. Untimed cookies from before this change fail loads.
SESSION_MAX_AGE = 60 * 60 * 24 * 30
SESSION_COOKIE_NAME = "session"
DEFAULT_LANDING = "/today"
HOST_SESSION_COOKIE_NAME = "__Host-session"
LOGIN_CSRF_COOKIE_NAME = "login_csrf"
HOST_LOGIN_CSRF_COOKIE_NAME = "__Host-login-csrf"


def _session_signing_secret() -> str:
    """SECRET_KEY mixed with this database's install_id.

    Two instances that share a copied SECRET_KEY still cannot verify each
    other's session cookies, because each sqlite file has its own install_id.
    """
    secret = os.getenv("SECRET_KEY", "dev-secret-change-in-prod")
    install_id = get_install_id()
    return hashlib.sha256(f"{secret}\0{install_id}".encode()).hexdigest()


class _LazyCookieSigner:
    """dumps/loads like URLSafeTimedSerializer, rebuilt when DB or key changes.

    Tests (and per-test DB_PATH) must not keep a signer cached from another
    database. Reading install_id on each use keeps dumps/loads working for
    callers that imported `cookie_signer` at module load.
    """

    def __init__(self, salt):
        self._salt = salt
        self._signer = None
        self._material = None

    def _get(self):
        material = _session_signing_secret()
        if self._signer is None or self._material != material:
            self._material = material
            self._signer = URLSafeTimedSerializer(material, salt=self._salt)
        return self._signer

    def dumps(self, *args, **kwargs):
        return self._get().dumps(*args, **kwargs)

    def loads(self, *args, **kwargs):
        return self._get().loads(*args, **kwargs)


cookie_signer = _LazyCookieSigner("session")


def session_cookie_name() -> str:
    """`__Host-session` when Secure cookies are on, else `session`.

    The `__Host-` prefix requires Secure, Path=/, and no Domain — browsers
    reject anything else, so a proxy cannot silently widen the cookie to a
    parent domain. Local http cannot set a `__Host-` cookie, so TestClient
    and `uvicorn` on localhost keep the unprefixed name.
    """
    return HOST_SESSION_COOKIE_NAME if should_use_secure_cookies() else SESSION_COOKIE_NAME


def get_session_cookie(request: Request) -> str | None:
    return request.cookies.get(session_cookie_name())


def login_csrf_cookie_name() -> str:
    """Nonce cookie that a login CSRF token is bound to.

    Named like the session cookie: `__Host-login-csrf` when Secure cookies
    are on, else `login_csrf`.
    """
    return (
        HOST_LOGIN_CSRF_COOKIE_NAME if should_use_secure_cookies()
        else LOGIN_CSRF_COOKIE_NAME
    )


def get_login_csrf_nonce(request: Request) -> str | None:
    value = request.cookies.get(login_csrf_cookie_name())
    if not value or not isinstance(value, str):
        return None
    value = value.strip()
    return value or None


def set_login_csrf_cookie(response, nonce: str) -> None:
    secure = should_use_secure_cookies()
    response.set_cookie(
        login_csrf_cookie_name(), nonce,
        httponly=True, samesite="lax",
        secure=secure,
        path="/",
    )


def origin_or_referer_mismatch(request: Request) -> bool:
    """True when Origin or Referer names a different host than Host.

    Same rule as the cookie-authenticated origin guard: omit-both is allowed
    so a client that sends neither header is not locked out.
    """
    host = request.headers.get("host", "")
    for header in ("origin", "referer"):
        value = request.headers.get(header)
        if not value:
            continue
        if urlsplit(value).netloc != host:
            return True
    return False


def clear_session_cookie(response) -> None:
    response.delete_cookie(
        session_cookie_name(),
        path="/",
        httponly=True,
        samesite="lax",
        secure=should_use_secure_cookies(),
    )


def get_current_user(request: Request):
    token = get_session_cookie(request)
    if not token:
        return None
    try:
        data = cookie_signer.loads(token, max_age=SESSION_MAX_AGE)
        user_id = data.get("user_id")
        if user_id:
            with get_db() as db:
                row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
                # A stolen cookie is normally valid for the full SESSION_MAX_AGE with
                # no remediation short of rotating SECRET_KEY for everyone. Comparing
                # the cookie's "sv" against the live column lets a password change or
                # "log out everywhere" revoke it immediately instead.
                if row and data.get("sv") == row["session_version"]:
                    identify(USER, row["id"], row["name"] or row["email"])
                    # Kept for the server-error page, which must not read the database.
                    request.state.user = dict(row)
                    return request.state.user
    except Exception:
        pass
    return None


PASSWORD_CHANGE_URL = "/settings#password"
PASSWORD_CHANGE_ROUTES = {("GET", "/settings"), ("POST", "/settings/password")}


def require_login(request: Request):
    from app.routers.messages import SIGNED_OUT, flash

    is_htmx = "hx-request" in request.headers
    user = get_current_user(request)
    if not user:
        if is_htmx and request.method != "GET":
            # htmx would follow a redirect and take the login page for success.
            flash(request, SIGNED_OUT, "error")
            raise HTTPException(status_code=401, detail=SIGNED_OUT)
        location = "/auth/login"
        # Only a plain GET is safe to return to: replaying a POST after login
        # is wrong, and an htmx GET is a fragment, not a page to land on.
        if request.method == "GET" and not is_htmx:
            query = request.url.query
            next_url = safe_return_to(f"{request.url.path}?{query}" if query else request.url.path)
            if next_url:
                location = f"/auth/login?{urlencode({'next': next_url})}"
        raise HTTPException(status_code=303, headers={"Location": location})
    if password_change_required(user) and (request.method, request.url.path) not in PASSWORD_CHANGE_ROUTES:
        # A one-time password only gets as far as choosing a real one.
        if is_htmx and request.method != "GET":
            flash(request, "Choose your own password in Settings first. Nothing was saved.", "error")
            raise HTTPException(status_code=403, detail="Password change required.")
        raise HTTPException(status_code=303, headers={"Location": PASSWORD_CHANGE_URL})
    return user


def set_session_cookie(response: RedirectResponse, user_id: int, session_version: int = 0):
    token = cookie_signer.dumps({"user_id": user_id, "sv": session_version})
    secure = should_use_secure_cookies()
    response.set_cookie(
        session_cookie_name(), token,
        httponly=True, samesite="lax",
        secure=secure,
        max_age=SESSION_MAX_AGE,
        path="/",
    )


def safe_return_to(value: str | None) -> str | None:
    """Return value if it is a same-origin relative path, else None.

    Only the path is checked for encoded slashes/backslashes: the query of a
    legitimate return-to may carry an encoded URL in its query, such as
    https%3A%2F%2F...
    """
    if not value or not value.startswith("/") or len(value) > 4096:
        return None
    if "\\" in value or any(ord(c) < 33 or ord(c) == 127 for c in value):
        return None
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return None
    path = parts.path
    for _ in range(3):  # %252F%252F -> %2F%2F -> //
        path = unquote(path)
    if path.startswith("//") or "\\" in path or any(ord(c) < 33 or ord(c) == 127 for c in path):
        return None
    return value


def _login_nonce(request: Request) -> str:
    existing = get_login_csrf_nonce(request)
    if existing:
        return existing
    return secrets.token_urlsafe(32)


def _login_page(request: Request, *, error: str | None = None, next: str = "", status_code: int = 200):
    nonce = _login_nonce(request)
    context = {
        "request": request,
        "csrf_token": generate_csrf_token(nonce),
        "next": next,
    }
    if error:
        context["error"] = error
    response = templates.TemplateResponse(
        request, "auth/login.html", context, status_code=status_code,
    )
    set_login_csrf_cookie(response, nonce)
    return response


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return _login_page(
        request,
        next=safe_return_to(request.query_params.get("next")) or "",
    )


@router.post("/login")
async def login_submit(
    request: Request,
    email: str = Form(""),
    password: str = Form(""),
    csrf_token: str = Form(...),
    next: str = Form(""),
):
    next = safe_return_to(next) or ""
    if origin_or_referer_mismatch(request):
        return HTMLResponse("Cross-origin request blocked", status_code=403)
    nonce = get_login_csrf_nonce(request)
    if not nonce or not validate_csrf_token(csrf_token, nonce):
        return _login_page(
            request, error="Invalid form submission. Please try again.",
            next=next, status_code=400,
        )

    user, login_error = check_login(email, password)
    if login_error:
        return _login_page(request, error=login_error, next=next, status_code=403)
    if user:
        landing = PASSWORD_CHANGE_URL if password_change_required(user) else next or DEFAULT_LANDING
        response = RedirectResponse(landing, status_code=303)
        clear_session_cookie(response)
        set_session_cookie(response, user["id"], user["session_version"])
        return response

    # Count only failed passwords. A correct password after failures still
    # succeeds; the sixth failure in a minute is 429.
    ip = get_client_ip(request)
    if not check_rate_limit(get_rate_limit_key(ip, email), action="login"):
        return _login_page(
            request,
            error="Too many attempts. Please wait a minute and try again.",
            next=next, status_code=429,
        )

    return _login_page(
        request, error="Invalid email or password", next=next, status_code=400,
    )


@router.post("/logout")
async def logout(request: Request, csrf_token: str = Form("")):
    # POST, not GET: a GET route is fetchable via a plain <img>/<a> and was a
    # state-changing GET (forced-logout CSRF). Origin/Referer middleware does
    # not reject requests that omit both headers, so this also requires the
    # session-bound CSRF token from the nav form.
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        from app.routers.messages import flash
        flash(request, "This page had expired, so you are still signed in. Please try again.", "error")
        return RedirectResponse(DEFAULT_LANDING, status_code=303)
    response = RedirectResponse("/auth/login", status_code=303)
    clear_session_cookie(response)
    return response
