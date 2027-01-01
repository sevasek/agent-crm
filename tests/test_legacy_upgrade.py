"""Upgrade an unversioned legacy-shaped database and check what survives."""
import sqlite3

from itsdangerous import BadSignature, URLSafeTimedSerializer

from app.database import SCHEMA_VERSION, get_install_id, get_user_version, init_db
from app.routers.auth import cookie_signer
from app.services.auth import SECRET_KEY
from tests.legacy_fixture import build_legacy_db


def _counts(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    tables = (
        "users", "partners", "services", "offers", "deals",
        "activities", "delegated_tasks", "pipeline_stages",
    )
    counts = {
        name: conn.execute(f"SELECT COUNT(*) AS n FROM {name}").fetchone()["n"]
        for name in tables
    }
    conn.close()
    return counts


def _upgrade(tmp_path, monkeypatch):
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    build_legacy_db(path)
    before = _counts(path)
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    old_session = URLSafeTimedSerializer(SECRET_KEY, salt="session").dumps(
        {"user_id": 1, "sv": 0}
    )
    init_db()
    return path, before, old_session


def test_legacy_upgrade_preserves_rows_and_creates_campaign_tags(tmp_path, monkeypatch):
    path, before, _old_session = _upgrade(tmp_path, monkeypatch)
    after = _counts(path)
    assert after == before

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION

    tags = {
        (row["deal_id"], row["tag"])
        for row in conn.execute("SELECT deal_id, tag FROM deal_tags ORDER BY deal_id")
    }
    assert tags == {
        (1, "campaign:example-2026-09"),
        (4, "campaign:winback-2026"),
    }
    refs = {
        row["id"]: row["external_ref"]
        for row in conn.execute("SELECT id, external_ref FROM deals ORDER BY id")
    }
    assert refs[1] == "campaign:example-2026-09"
    assert refs[4] == "Campaign:Winback-2026"
    campaigns = {
        row["slug"]: (row["name"], row["status"])
        for row in conn.execute("SELECT slug, name, status FROM campaigns")
    }
    assert campaigns["example-2026-09"] == ("Example 2026 09", "active")
    assert campaigns["winback-2026"] == ("Winback 2026", "active")
    assert refs[5] == "success-agent:example-client"

    children = {
        row["id"]: (row["parent_deal_id"], row["source"], row["stage"])
        for row in conn.execute(
            "SELECT id, parent_deal_id, source, stage FROM deals WHERE parent_deal_id IS NOT NULL"
        )
    }
    assert children[2] == (1, "legacy-spawn:1", "new")
    assert children[3] == (1, "legacy-spawn:1", "qualified")

    tasks = {
        row["id"]: (
            row["owner"],
            row["title"],
            row["status"],
            row["webhook_notified_at"],
            row["webhook_last_attempt_at"],
            row["webhook_last_error"],
        )
        for row in conn.execute(
            """SELECT id, owner, title, status, webhook_notified_at,
                      webhook_last_attempt_at, webhook_last_error
               FROM delegated_tasks"""
        )
    }
    assert tasks[1][0] == "agent"
    assert tasks[1][1] == "Send audit kickoff"
    assert tasks[1][3] == "2026-09-01T00:00:00"
    assert tasks[1][5] is None
    assert tasks[2][0] == "research-bot"
    assert tasks[2][5] == "HTTP 502"

    carol = conn.execute("SELECT owner_key FROM deals WHERE id = 4").fetchone()["owner_key"]
    assert carol == "sales-bot"

    open_deal = conn.execute(
        "SELECT type, active, lost_reason_id FROM deals WHERE id = 1"
    ).fetchone()
    assert open_deal["type"] == "opportunity"
    assert open_deal["active"] == 1
    assert open_deal["lost_reason_id"] is None

    lost = conn.execute(
        """SELECT type, active, stage, lost_reason_id, closed_at
           FROM deals WHERE id = 6"""
    ).fetchone()
    assert lost["type"] == "opportunity"
    assert lost["active"] == 0
    assert lost["stage"] == "lost"
    assert lost["closed_at"] == "2026-03-01T00:00:00"
    reason = conn.execute(
        "SELECT name FROM lost_reasons WHERE id = ?", (lost["lost_reason_id"],)
    ).fetchone()
    assert reason["name"] == "Lost stage (migrated)"

    offer = conn.execute("SELECT price, currency FROM offers WHERE id = 1").fetchone()
    assert offer["price"] == 700
    assert offer["currency"] == "USD"

    names = {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert "rate_limit_hits" not in names
    assert "app_install" in names
    assert not {n for n in names if "oauth" in n}
    assert "deal_tags" in names
    assert "stage_automations" in names
    assert "stage_automation_actions" in names
    assert "lost_reasons" in names
    assert conn.execute("SELECT COUNT(*) FROM stage_automations").fetchone()[0] == 0
    deal_cols = {row["name"] for row in conn.execute("PRAGMA table_info(deals)")}
    assert {"type", "active", "lost_reason_id", "company_name"} <= deal_cols
    assert conn.execute("SELECT COUNT(*) FROM lost_reasons").fetchone()[0] == 8
    user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
    assert "session_version" in user_cols
    conn.close()

    backups = list((tmp_path / "backups").glob("pre-migrate-v0-to-*.db"))
    assert backups, "expected an automatic pre-upgrade backup"

    install_id = get_install_id()
    assert len(install_id) == 64
    init_db()
    assert get_install_id() == install_id
    assert _counts(path) == before
    with sqlite3.connect(path) as conn:
        assert get_user_version(conn) == SCHEMA_VERSION


def test_legacy_upgrade_marks_lost_deal_after_default_stages_are_seeded(
    tmp_path, monkeypatch,
):
    """A v0 file with no pipeline_stages seeds them after migrate_008.

    The lost-stage deal must still be marked lost once the default Lost
    stage exists.
    """
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    build_legacy_db(path)
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE pipeline_stages")
    conn.commit()
    conn.close()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.setenv("SECRET_KEY", "test-secret-key")
    init_db()

    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    lost_stage = conn.execute(
        "SELECT is_lost FROM pipeline_stages WHERE key = 'lost'"
    ).fetchone()
    assert lost_stage["is_lost"] == 1
    lost = conn.execute(
        """SELECT type, active, stage, lost_reason_id, closed_at
           FROM deals WHERE id = 6"""
    ).fetchone()
    assert lost["type"] == "opportunity"
    assert lost["active"] == 0
    assert lost["stage"] == "lost"
    assert lost["closed_at"] == "2026-03-01T00:00:00"
    reason = conn.execute(
        "SELECT name FROM lost_reasons WHERE id = ?", (lost["lost_reason_id"],)
    ).fetchone()
    assert reason["name"] == "Lost stage (migrated)"
    open_deal = conn.execute(
        "SELECT active FROM deals WHERE id = 1"
    ).fetchone()
    assert open_deal["active"] == 1
    conn.close()


def test_pre_upgrade_browser_session_does_not_verify(tmp_path, monkeypatch):
    _path, _before, old_session = _upgrade(tmp_path, monkeypatch)

    # install_id is created on this upgrade and mixed into the session signer.
    # A cookie from before app_install existed does not verify.
    try:
        cookie_signer.loads(old_session, max_age=60 * 60 * 24 * 30)
        raise AssertionError("pre-upgrade session cookie should not verify")
    except BadSignature:
        pass

    fresh = cookie_signer.dumps({"user_id": 1, "sv": 0})
    assert cookie_signer.loads(fresh, max_age=60 * 60 * 24 * 30)["user_id"] == 1

