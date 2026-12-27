"""The one message a page shows about the last action ("Saved Jane Doe.").

A route calls `flash(request, "...")` before it returns, and base.html shows
the message. The middleware in app/main.py delivers it, so a route does not
need to know which way it goes:

- page rendered by this same request: base.html reads `request.state.message`
- redirect: a signed, one-minute cookie, shown once by the next page
- htmx response: an `HX-Trigger` header that app.js turns into the same markup

The text often holds record names. Jinja escapes it, app.js sets it with
textContent, and the signature stops anyone else from choosing the text.
"""
import json

from itsdangerous import BadData

from app.routers.auth import _LazyCookieSigner
from app.services.auth import should_use_secure_cookies

COOKIE = "message"
MAX_AGE = 60
MAX_TEXT = 300  # keeps the cookie well under the browser's 4 KB limit
EXPIRED = "This page had expired, so nothing was saved. Please try again."
# An htmx page keeps its old token, so trying again without a reload can't work.
EXPIRED_IN_PAGE = "This page has expired, so nothing was saved. Reload the page and try again."
SIGNED_OUT = "You are signed out, so nothing was saved. Reload the page to sign in."

message_signer = _LazyCookieSigner("message")


def flash(request, text, level="success", undo=None):
    """Show `text` on the next thing the person sees. `level` is success or
    error; `undo` is the token the message's Undo button posts."""
    if len(text) > MAX_TEXT:
        text = text[:MAX_TEXT - 1] + "…"
    request.state.message = {"text": text, "level": level, "undo": undo}
    request.state.message_is_new = True


def load_message(request):
    """Before the route: pick up a message left by the previous redirect."""
    request.state.message = None
    request.state.message_is_new = False
    raw = request.cookies.get(COOKIE)
    if raw:
        try:
            request.state.message = message_signer.loads(raw, max_age=MAX_AGE)
        except BadData:
            pass


def deliver_message(request, response):
    """After the route: send a new message on, or drop one that was shown."""
    is_htmx = "hx-request" in request.headers
    redirects = 300 <= response.status_code < 400 or "hx-redirect" in response.headers
    if request.state.message_is_new and redirects:
        response.set_cookie(
            COOKIE, message_signer.dumps(request.state.message), max_age=MAX_AGE,
            httponly=True, samesite="lax", secure=should_use_secure_cookies(), path="/",
        )
    elif request.state.message_is_new and is_htmx:
        # json.dumps escapes everything outside ASCII, so any name is a valid header.
        response.headers["HX-Trigger"] = json.dumps({"crm:message": request.state.message})
    elif (
        COOKIE in request.cookies and not is_htmx and not redirects
        and response.headers.get("content-type", "").startswith("text/html")
    ):
        response.delete_cookie(COOKIE, path="/")
