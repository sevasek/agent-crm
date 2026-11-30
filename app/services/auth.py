from passlib.context import CryptContext
from itsdangerous import URLSafeTimedSerializer
from collections import defaultdict, deque
import hashlib
import logging
import math
import os
import re
import secrets as secrets_module
import threading
import time
from datetime import datetime, timezone

from app.database import get_db, one_time_password_expires_at

logger = logging.getLogger(__name__)

# PBKDF2-SHA256: a well-tested default.
pwd_context = CryptContext(schemes=["pbkdf2_sha256"], deprecated="auto")

SECRET_KEY = os.getenv("SECRET_KEY", "dev-secret-change-in-prod")
csrf_serializer = URLSafeTimedSerializer(SECRET_KEY, salt="csrf")


def hash_password(password: str) -> str:
    return pwd_context.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return pwd_context.verify(plain_password, hashed_password)


def get_user_by_email(email: str):
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        return dict(row) if row else None


def create_user(email: str, name: str, password: str, *, one_time: bool = False) -> int:
    """one_time: the password was generated or set by someone other than the
    user, so it expires (one_time_password_expires_at) and must be changed
    before the account can do anything else."""
    password_hash = hash_password(password)
    clean_name = sanitize_text(name, max_len=120) if name else None
    expires_at = one_time_password_expires_at() if one_time else None
    with get_db() as db:
        db.execute(
            "INSERT INTO users (email, name, password_hash, password_expires_at) "
            "VALUES (?, ?, ?, ?)",
            (email.strip().lower(), clean_name, password_hash, expires_at),
        )
        db.commit()
        return db.execute("SELECT last_insert_rowid()").fetchone()[0]


def reset_password(user_id: int, password: str, *, one_time: bool = True) -> None:
    """Operator reset (scripts/create_admin.py --reset). Logs out every
    session, and by default issues a one-time password like create_user."""
    expires_at = one_time_password_expires_at() if one_time else None
    with get_db() as db:
        db.execute(
            "UPDATE users SET password_hash = ?, password_expires_at = ?, "
            "session_version = session_version + 1 WHERE id = ?",
            (hash_password(password), expires_at, user_id),
        )
        db.commit()


def password_change_required(user) -> bool:
    """True while the user is still on a one-time password."""
    return bool(user and user.get("password_expires_at"))


def password_expired(user) -> bool:
    expires_at = user.get("password_expires_at") if user else None
    if not expires_at:
        return False
    try:
        expires = datetime.strptime(expires_at, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    except ValueError:
        return True  # unreadable: fail closed
    return datetime.now(timezone.utc) >= expires


def count_users() -> int:
    with get_db() as db:
        return db.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]


def bump_session_version(user_id: int) -> int:
    """Invalidate every outstanding session cookie for this user (each one
    carries the version it was issued with; get_current_user rejects a
    mismatch). Returns the new version."""
    with get_db() as db:
        db.execute(
            "UPDATE users SET session_version = session_version + 1 WHERE id = ?",
            (user_id,),
        )
        db.commit()
        return db.execute(
            "SELECT session_version FROM users WHERE id = ?", (user_id,)
        ).fetchone()["session_version"]


def set_user_currency(user_id: int, currency: str) -> None:
    with get_db() as db:
        db.execute(
            "UPDATE users SET currency = ? WHERE id = ?", (currency, user_id)
        )
        db.commit()


def change_password(user_id: int, current_password: str, new_password: str):
    """Verify current_password, set new_password, and bump session_version so
    every other outstanding session cookie is invalidated. Returns (ok, error)
    with a user-facing error message on failure."""
    with get_db() as db:
        row = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not row or not verify_password(current_password, row["password_hash"]):
        return False, "Current password is incorrect."
    if len(new_password) < 8:
        return False, "New password must be at least 8 characters."
    with get_db() as db:
        db.execute(
            "UPDATE users SET password_hash = ?, password_expires_at = NULL, "
            "session_version = session_version + 1 WHERE id = ?",
            (hash_password(new_password), user_id),
        )
        db.commit()
    return True, ""


def _read_bootstrap_admin_password() -> tuple[str, str]:
    """Return (password, source) for the first-admin bootstrap.

    Prefer BOOTSTRAP_ADMIN_PASSWORD_FILE (Docker/Podman secret) so the
    password is not copied into the process environment. Trailing newlines
    from the file are stripped (secret files usually end with one). If the
    file is set, readable and non-empty it wins over BOOTSTRAP_ADMIN_PASSWORD.
    An unreadable or empty file is a misconfiguration: we do not fall back
    to the env password.
    """
    path = (os.getenv("BOOTSTRAP_ADMIN_PASSWORD_FILE") or "").strip()
    env_password = os.getenv("BOOTSTRAP_ADMIN_PASSWORD") or ""
    if not path:
        return env_password, "env" if env_password else ""

    try:
        with open(path, encoding="utf-8") as fh:
            file_password = fh.read().rstrip("\r\n")
    except OSError as exc:
        logger.error(
            "bootstrap admin: could not read BOOTSTRAP_ADMIN_PASSWORD_FILE "
            "(%s): %s",
            path,
            exc,
        )
        return "", "file"

    if file_password:
        return file_password, "file"
    logger.error(
        "bootstrap admin: BOOTSTRAP_ADMIN_PASSWORD_FILE (%s) is empty",
        path,
    )
    return "", "file"


def maybe_bootstrap_admin() -> None:
    """Create the first admin from env when the users table is empty.

    Production sudoers cannot `compose exec`, and create_admin.py is
    interactive (getpass). Set BOOTSTRAP_ADMIN_EMAIL and a password via
    BOOTSTRAP_ADMIN_PASSWORD_FILE (preferred; Docker/Podman secret) or
    BOOTSTRAP_ADMIN_PASSWORD (optional BOOTSTRAP_ADMIN_NAME) once, start
    the app, and log in. The FILE form never lands in `docker inspect`.
    If the env password is used, delete it from .env and redeploy —
    Compose already interpolated it into the process environment.
    Empty/unset env is a no-op so local dev is unchanged. Misconfiguration
    logs and skips — never crashes startup.
    """
    email = (os.getenv("BOOTSTRAP_ADMIN_EMAIL") or "").strip()
    password, password_source = _read_bootstrap_admin_password()
    name = (os.getenv("BOOTSTRAP_ADMIN_NAME") or "").strip()

    email_set = bool(email)
    password_set = bool(password)
    file_configured = bool((os.getenv("BOOTSTRAP_ADMIN_PASSWORD_FILE") or "").strip())
    if not email_set and not password_set and not file_configured:
        return

    try:
        existing = count_users()
    except Exception:
        logger.exception("bootstrap admin: could not read users table; skipping")
        return

    if existing:
        if os.getenv("BOOTSTRAP_ADMIN_PASSWORD"):
            logger.warning(
                "BOOTSTRAP_ADMIN_PASSWORD is set but the users table is not empty. "
                "Not creating another user and not overwriting. Delete "
                "BOOTSTRAP_ADMIN_PASSWORD from .env and redeploy so the secret "
                "leaves the running container (docker inspect still shows it until then)."
            )
        elif file_configured:
            logger.warning(
                "BOOTSTRAP_ADMIN_PASSWORD_FILE is set but the users table is not empty. "
                "Not creating another user and not overwriting. Unmount the secret "
                "when you no longer need it."
            )
        return

    if not email_set or not password_set:
        logger.error(
            "bootstrap admin: BOOTSTRAP_ADMIN_EMAIL and a password "
            "(BOOTSTRAP_ADMIN_PASSWORD_FILE or BOOTSTRAP_ADMIN_PASSWORD) "
            "must both be set to create the first admin; skipping"
        )
        return

    if not is_valid_email(email):
        logger.error(
            "bootstrap admin: BOOTSTRAP_ADMIN_EMAIL is not a valid email; skipping"
        )
        return

    if len(password) < 8:
        logger.error(
            "bootstrap admin: BOOTSTRAP_ADMIN_PASSWORD must be at least 8 "
            "characters; skipping"
        )
        return

    try:
        if get_user_by_email(email.strip().lower()):
            logger.warning(
                "bootstrap admin: a user with that email already exists; skipping"
            )
            return
        user_id = create_user(email, name, password, one_time=True)
    except Exception:
        logger.exception("bootstrap admin: failed to create the first admin; skipping")
        return

    if password_source == "file":
        logger.info(
            "bootstrap admin: created user #%s (%s) from "
            "BOOTSTRAP_ADMIN_PASSWORD_FILE. It is a one-time password: log in "
            "and change it before %s UTC. Then unmount the secret so it is no "
            "longer readable by the process.",
            user_id,
            email.strip().lower(),
            get_user_by_email(email.strip().lower())["password_expires_at"],
        )
    else:
        logger.info(
            "bootstrap admin: created user #%s (%s). It is a one-time password: "
            "log in and change it before %s UTC. Then delete "
            "BOOTSTRAP_ADMIN_PASSWORD from .env and redeploy so the secret leaves "
            "the running container.",
            user_id,
            email.strip().lower(),
            get_user_by_email(email.strip().lower())["password_expires_at"],
        )


ONE_TIME_PASSWORD_EXPIRED = (
    "This one-time password has expired. Ask the operator to reset it "
    "(scripts/create_admin.py --reset)."
)


def check_login(email: str, password: str):
    """Return (user, None) on success, or (None, error) where error is
    ONE_TIME_PASSWORD_EXPIRED for a correct but expired one-time password and
    None for a wrong email or password."""
    user = get_user_by_email(email.strip().lower())
    if not user or not verify_password(password, user["password_hash"]):
        return None, None
    if password_expired(user):
        logger.warning(
            "login refused: one-time password for user #%s expired at %s UTC",
            user["id"], user["password_expires_at"],
        )
        return None, ONE_TIME_PASSWORD_EXPIRED
    return user, None


def authenticate_user(email: str, password: str):
    return check_login(email, password)[0]


# ==================== CSRF ====================
def _csrf_binding(session_token: str | None) -> str:
    """Hash of the session cookie a CSRF token is scoped to (empty-string
    sentinel when logged out), so a token minted in one session state can't
    be replayed once the session state differs (CVE-class: unscoped CSRF)."""
    return hashlib.sha256((session_token or "").encode()).hexdigest()


def generate_csrf_token(session_token: str | None = None) -> str:
    return csrf_serializer.dumps({
        "t": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        "s": _csrf_binding(session_token),
    })


def validate_csrf_token(token: str, session_token: str | None = None) -> bool:
    try:
        data = csrf_serializer.loads(token, max_age=3600 * 8)
    except Exception:
        return False
    if not isinstance(data, dict):
        return False
    return secrets_module.compare_digest(data.get("s", ""), _csrf_binding(session_token))


# ==================== Rate limiting (in-memory; one uvicorn worker) ====================
RATE_LIMIT_WINDOW = 60
# Unauthenticated / failed-auth caps, keyed on client IP (plus email for login).
# Successful MCP/API requests use RATE_LIMIT_MAX_AUTH_BY_ACTION instead, keyed
# on the key/token identity, so a flood of bad keys cannot lock out the agent.
RATE_LIMIT_MAX_BY_ACTION = {
    "login": 5,
    "leads_api": 30,
    "stages_api": 30,
    "rest_api": 30,
    # Bots are chatty (initialize + tools/list + several calls per turn).
    # 120/min is the unauthenticated key-guess cap per IP.
    "mcp_api": 120,
    "oauth_register": 10,
    "oauth_token": 20,
    "oauth_authorize": 10,
    "default": 5,
}
# Authenticated ceilings. Larger than the guess cap so a shared proxy IP
# does not throttle a busy agent. MCP/API/token keys are per key/token id;
# successful OAuth register is per IP (see oauth_register note below).
RATE_LIMIT_MAX_AUTH_BY_ACTION = {
    "leads_api": 120,
    "stages_api": 120,
    "rest_api": 600,
    "mcp_api": 600,
    # Successful register is keyed on IP: each 201 mints a unique client_id.
    # Successful token is keyed on oauth:{client_id}.
    # Guess caps stay in RATE_LIMIT_MAX_BY_ACTION (register 10, token 20).
    "oauth_register": 40,
    "oauth_token": 80,
}

_rate_limit_hits: dict[str, deque[float]] = defaultdict(deque)
_rate_limit_lock = threading.Lock()


def _rate_limit_cap(action: str, authenticated: bool) -> int:
    if authenticated:
        if action in RATE_LIMIT_MAX_AUTH_BY_ACTION:
            return RATE_LIMIT_MAX_AUTH_BY_ACTION[action]
        unauth = RATE_LIMIT_MAX_BY_ACTION.get(action, RATE_LIMIT_MAX_BY_ACTION["default"])
        return max(unauth * 4, unauth)
    return RATE_LIMIT_MAX_BY_ACTION.get(action, RATE_LIMIT_MAX_BY_ACTION["default"])


def _rate_limit_bucket(key: str, action: str, authenticated: bool) -> str:
    if authenticated:
        return f"{action}:auth:{key}"
    return f"{action}:{key}"


def _prune_rate_limit_bucket(bucket: str, now: float) -> deque:
    cutoff = now - RATE_LIMIT_WINDOW
    idle = [
        name
        for name, times in _rate_limit_hits.items()
        if name != bucket and (not times or times[-1] < cutoff)
    ]
    for name in idle:
        del _rate_limit_hits[name]
    hits = _rate_limit_hits[bucket]
    while hits and hits[0] < cutoff:
        hits.popleft()
    if not hits:
        del _rate_limit_hits[bucket]
    return hits


def check_rate_limit_retry(key: str, action: str = "default", *, authenticated: bool = False):
    """Return (allowed, retry_after_seconds). retry_after is 0 when allowed.

    Sliding-window remaining time is how long until the oldest hit ages out,
    at least 1s. Hits older than the window are dropped. In-memory: this app
    runs a single uvicorn worker, so a sqlite write per request is wasted
    (and a full/read-only disk would fail reads that only needed a limit check).

    Callers should count failed auth toward the unauthenticated IP bucket, and
    successful MCP/API requests toward the larger authenticated bucket
    (`authenticated=True`, key = key/token id).
    """
    bucket = _rate_limit_bucket(key, action, authenticated)
    now = time.time()
    limit = _rate_limit_cap(action, authenticated)
    with _rate_limit_lock:
        hits = _prune_rate_limit_bucket(bucket, now)
        if len(hits) >= limit:
            oldest = hits[0]
            remaining = max(1, math.ceil(RATE_LIMIT_WINDOW - (now - oldest)))
            return False, remaining
        hits.append(now)
        _rate_limit_hits[bucket] = hits
    return True, 0


def check_rate_limit(key: str, action: str = "default", *, authenticated: bool = False) -> bool:
    allowed, _retry_after = check_rate_limit_retry(key, action, authenticated=authenticated)
    return allowed


def clear_rate_limits() -> None:
    """Drop every stored hit. Tests call this between cases."""
    with _rate_limit_lock:
        _rate_limit_hits.clear()


def get_rate_limit_key(ip: str, email: str = "") -> str:
    return f"{ip}:{email}" if email else ip


def env_key_rate_limit_identity(env_var: str) -> str:
    """Stable bucket id for a shared env API key (does not include the secret)."""
    return f"env:{env_var}"


def user_key_rate_limit_identity(key_id: int) -> str:
    return f"userkey:{key_id}"


def oauth_rate_limit_identity(client_id: str) -> str:
    return f"oauth:{client_id or 'token'}"


def _digest_api_key(value: str) -> bytes:
    return hashlib.sha256((value or "").encode("utf-8")).digest()


def check_env_api_key(provided: str, env_var: str) -> bool:
    """Constant-time compare of a presented secret against an env var.

    Fails closed if the env var is unset/empty. Hash both sides so
    compare_digest always sees equal-length 32-byte digests (wrong-length
    or non-ASCII headers must be 401, not 500).
    """
    expected = os.getenv(env_var, "")
    if not expected:
        return False
    return secrets_module.compare_digest(
        _digest_api_key(provided),
        _digest_api_key(expected),
    )


# ==================== Validation / sanitization ====================
def is_valid_email(email: str) -> bool:
    if not email or len(email) > 254:
        return False
    pattern = r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$'
    if not re.match(pattern, email):
        return False
    if any(c.isspace() or ord(c) < 32 for c in email):
        return False
    return True


def is_valid_slug(slug: str) -> bool:
    if not slug or len(slug) < 2 or len(slug) > 50:
        return False
    return bool(re.match(r'^[a-z0-9-]+$', slug))


def clean_owner_key(value):
    """alice / bob / sales-agent. Empty or garbage → None, never raises."""
    if value is None:
        return None
    if not isinstance(value, str):
        value = str(value)
    text = re.sub(r"[^a-z0-9-]+", "-", value.strip().lower()).strip("-")[:40]
    return text or None


def sanitize_text(value: str, max_len: int = 2000, allow_newlines: bool = False) -> str:
    if not value:
        return ""
    cleaned = "".join(ch for ch in value if ch >= " " or ch in "\n\t")
    if not allow_newlines:
        cleaned = cleaned.replace("\n", " ").replace("\r", " ")
    return cleaned.strip()[:max_len].rstrip()


def should_use_secure_cookies() -> bool:
    env_flag = os.getenv("SECURE_COOKIES")
    if env_flag is not None:
        return env_flag.lower() in ("1", "true", "yes")
    base = os.getenv("BASE_URL", "http://localhost:8000")
    return base.startswith("https://")
