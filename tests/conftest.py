import os
import re
import tempfile

os.environ.setdefault("SECRET_KEY", "test-secret-key")
# Docs disable at create_app() import time. A sourced prod .env or CI env
# with BASE_URL=https / SECURE_COOKIES=true / DISABLE_DOCS / API keys must
# not freeze /docs off for the whole session — same isolation as SECRET_KEY.
os.environ.pop("SECURE_COOKIES", None)
os.environ.pop("BASE_URL", None)
os.environ.pop("DISABLE_DOCS", None)
# Bootstrap admin must not leak from a sourced production .env into every test DB.
os.environ.pop("BOOTSTRAP_ADMIN_EMAIL", None)
os.environ.pop("BOOTSTRAP_ADMIN_PASSWORD", None)
os.environ.pop("BOOTSTRAP_ADMIN_PASSWORD_FILE", None)
os.environ.pop("BOOTSTRAP_ADMIN_NAME", None)
os.environ.pop("CRM_API_KEY", None)
os.environ.pop("CRM_STAGES_API_KEY", None)
os.environ.pop("TASK_WEBHOOK_URL", None)
os.environ.pop("TASK_WEBHOOK_TOKEN", None)
os.environ.pop("DELEGATED_TASK_OWNERS", None)
os.environ.pop("LEADS_IP_ALLOWLIST", None)
os.environ.pop("STAGES_IP_ALLOWLIST", None)

import pytest
from fastapi.testclient import TestClient

from app import database

# A full Chromium, such as the system's, puts a socket in the temp folder, and Linux caps
# a socket's path at 107 bytes. Playwright's own headless one doesn't, but one rule is simpler.
MAX_TEMP_PATH = 107 - len("/org.chromium.Chromium.XXXXXX/SingletonSocket")


@pytest.hookimpl(trylast=True)  # after -k, -m and --deselect
def pytest_collection_modifyitems(items):
    """Stop now, not with an error or a silent skip for every browser test."""
    folder = tempfile.gettempdir()
    length = len(os.fsencode(folder))
    if length > MAX_TEMP_PATH and any("page" in getattr(item, "fixturenames", ()) for item in items):
        items.clear()  # or ci.sh, which shows the last lines, shows test names and not this
        raise pytest.UsageError(
            f"TMPDIR is too long for a system Chromium to start: {length} bytes, at most {MAX_TEMP_PATH} "
            f"(scripts/ci.sh adds 20 to yours). Set a shorter one, such as TMPDIR=/tmp. Now: {folder}")


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """Point the app's SQLite connection at a fresh, isolated file per test."""
    monkeypatch.delenv("SECURE_COOKIES", raising=False)
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.delenv("DISABLE_DOCS", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_PASSWORD_FILE", raising=False)
    monkeypatch.delenv("BOOTSTRAP_ADMIN_NAME", raising=False)
    monkeypatch.delenv("CRM_API_KEY", raising=False)
    monkeypatch.delenv("CRM_STAGES_API_KEY", raising=False)
    monkeypatch.delenv("TASK_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("TASK_WEBHOOK_TOKEN", raising=False)
    monkeypatch.delenv("DELEGATED_TASK_OWNERS", raising=False)
    monkeypatch.delenv("LEADS_IP_ALLOWLIST", raising=False)
    monkeypatch.delenv("STAGES_IP_ALLOWLIST", raising=False)
    monkeypatch.setattr(database, "DB_PATH", str(tmp_path / "test.db"))
    database.init_db()
    return database


@pytest.fixture()
def client(db, monkeypatch):
    """FastAPI TestClient wired to the isolated per-test DB, with rate limits reset.

    Builds a fresh app so /docs follows this test's env, not a singleton
    created under a leftover BASE_URL / SECURE_COOKIES.
    """
    from app.services import auth as auth_service
    from app.services.client_ip import reset_trusted_proxies_cache
    auth_service.clear_rate_limits()
    reset_trusted_proxies_cache()
    from app.main import create_app
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture()
def logged_in_client(client):
    """A TestClient with an authenticated session cookie already set."""
    from app.services.auth import create_user
    from app.routers.auth import cookie_signer

    user_id = create_user("test@example.com", "Test User", "password123")
    token = cookie_signer.dumps({"user_id": user_id, "sv": 0})
    client.cookies.set("session", token)
    return client


def login_form_token(client) -> str:
    """Load /auth/login so the nonce cookie is stored, then return its CSRF token."""
    page = client.get("/auth/login")
    assert page.status_code == 200
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.text)
    assert match, "login form is missing csrf_token"
    return match.group(1)


def seed_key(plaintext: str, scope: str = "write"):
    """Insert a per-user API key with a known plaintext, so tests can send a fixed header."""
    from app.database import get_db
    from app.services import api_keys, auth
    with get_db() as conn:
        row = conn.execute("SELECT id FROM users ORDER BY id LIMIT 1").fetchone()
    user_id = row["id"] if row else auth.create_user("seed@example.com", "Seed", "password123")
    key, _ = api_keys.create_api_key(user_id, "seed", scope)
    with get_db() as conn:
        conn.execute(
            "UPDATE api_keys SET key_hash = ? WHERE id = ?",
            (api_keys._hash_key(plaintext), key["id"]),
        )
        conn.commit()
