"""Content-Security-Policy applied by the app middleware."""

# Same-origin scripts and styles only. Vendored Pico, htmx, and Tom Select
# live at /static/vendor/; call-tap.js / app.js replace inline <script> so
# this does not need script-src 'unsafe-inline'. style-src still allows
# 'unsafe-inline' for the handful of style="" attributes in templates.
_BASE_DIRECTIVES = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "font-src 'self'; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "frame-ancestors 'none'; "
)
CONTENT_SECURITY_POLICY = _BASE_DIRECTIVES + "form-action 'self'"
