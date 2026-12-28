import sqlite3
import threading

import pytest

from app.database import (
    MIGRATIONS,
    SCHEMA_VERSION,
    SchemaVersionError,
    db_timeout,
    get_db,
    get_user_version,
    init_db,
    migrate_001,
    migrate_002,
    migrate_003,
    migrate_004,
    migrate_005,
    migrate_006,
    migrate_007,
    migrate_008,
    migrate_009,
    migrate_010,
    migrate_011,
    migrate_012,
    migrate_013,
    migrate_014,
    migrate_015,
    migrate_016,
    migrate_017,
    migrate_018,
    migrate_019,
    migrate_020,
    migrate_021,
    row_to_dict,
)

from app.services.activities import log_activity
from app.services.partners import create_partner


def test_row_to_dict_none_row_or_mapping():
    assert row_to_dict(None) is None
    assert row_to_dict({"id": 1, "name": "a"}) == {"id": 1, "name": "a"}
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE t (id INTEGER, name TEXT)")
    conn.execute("INSERT INTO t VALUES (1, 'a')")
    row = conn.execute("SELECT * FROM t").fetchone()
    conn.close()
    assert row_to_dict(row) == {"id": 1, "name": "a"}
    assert isinstance(row_to_dict(row), dict)


def test_get_db_uses_sqlite_default_timeout(db, monkeypatch):
    captured = {}
    real = sqlite3.connect

    def fake(path, timeout=5.0, **kwargs):
        captured["timeout"] = timeout
        return real(path, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.database.sqlite3.connect", fake)
    with get_db() as conn:
        conn.execute("SELECT 1")
    assert captured["timeout"] == 5.0


def test_db_timeout_scopes_busy_wait_to_nested_get_db(db, monkeypatch):
    captured = []
    real = sqlite3.connect

    def fake(path, timeout=5.0, **kwargs):
        captured.append(timeout)
        return real(path, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.database.sqlite3.connect", fake)
    with get_db() as conn:
        conn.execute("SELECT 1")
    with db_timeout(30):
        with get_db() as conn:
            conn.execute("SELECT 1")
    with get_db() as conn:
        conn.execute("SELECT 1")
    assert captured == [5.0, 30, 5.0]


def test_get_db_explicit_timeout_overrides_context(db, monkeypatch):
    captured = {}
    real = sqlite3.connect

    def fake(path, timeout=5.0, **kwargs):
        captured["timeout"] = timeout
        return real(path, timeout=timeout, **kwargs)

    monkeypatch.setattr("app.database.sqlite3.connect", fake)
    with db_timeout(30):
        with get_db(timeout=5.0) as conn:
            conn.execute("SELECT 1")
    assert captured["timeout"] == 5.0


def test_init_db_sets_user_version(db):
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION


def test_schema_version_is_only_applied_via_numbered_migration():
    """Future columns must be a new migrate_00N + SCHEMA_VERSION bump."""
    assert SCHEMA_VERSION == 21
    assert set(MIGRATIONS) == {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21}
    assert MIGRATIONS[1] is migrate_001
    assert MIGRATIONS[2] is migrate_002
    assert MIGRATIONS[3] is migrate_003
    assert MIGRATIONS[4] is migrate_004
    assert MIGRATIONS[5] is migrate_005
    assert MIGRATIONS[6] is migrate_006
    assert MIGRATIONS[7] is migrate_007
    assert MIGRATIONS[8] is migrate_008
    assert MIGRATIONS[9] is migrate_009
    assert MIGRATIONS[10] is migrate_010
    assert MIGRATIONS[11] is migrate_011
    assert MIGRATIONS[12] is migrate_012
    assert MIGRATIONS[13] is migrate_013
    assert MIGRATIONS[14] is migrate_014
    assert MIGRATIONS[15] is migrate_015
    assert MIGRATIONS[16] is migrate_016
    assert MIGRATIONS[17] is migrate_017
    assert MIGRATIONS[18] is migrate_018
    assert MIGRATIONS[19] is migrate_019
    assert MIGRATIONS[20] is migrate_020
    assert MIGRATIONS[21] is migrate_021


def test_init_db_refuses_newer_schema(tmp_path, monkeypatch):
    path = tmp_path / "newer.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE users (id INTEGER PRIMARY KEY)")
    conn.execute("PRAGMA user_version = 999")
    conn.commit()
    conn.close()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    with pytest.raises(SchemaVersionError, match="newer than this code"):
        init_db()
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 999
    conn.close()


def test_init_db_migrates_legacy_version_0(tmp_path, monkeypatch):
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE partners (id INTEGER PRIMARY KEY, name TEXT NOT NULL, social_url TEXT)"
    )
    conn.execute(
        "INSERT INTO partners (name, social_url) VALUES (?, ?)",
        ("Legacy Co", "https://x.com/legacy"),
    )
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    init_db()
    with sqlite3.connect(path) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(partners)")}
        assert "linkedin_url" in cols
        assert "owner_key" in cols
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "deals" in tables
        assert "users" in tables
        assert "deal_tags" in tables
        assert "mcp_oauth_used_codes" not in tables
        assert "app_install" in tables
        assert not any(name.startswith("rate_limit_") for name in tables)
    pre = list((tmp_path / "backups").glob("pre-migrate-v0-to-*.db"))
    assert pre, "expected an online backup next to data/ before migrating"


def _rate_limit_sqlite_names(conn):
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'rate_limit_%'"
        )
    }


def test_fresh_db_has_no_rate_limit_tables(db):
    with get_db() as conn:
        assert _rate_limit_sqlite_names(conn) == set()


def test_init_db_migrates_v2_drops_rate_limit_hits(tmp_path, monkeypatch):
    """A live v2 file that still has rate_limit_hits must drop it at v3."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        migrate_001(db)
        migrate_002(db)
        db.execute(
            """
            CREATE TABLE rate_limit_hits (
                bucket TEXT NOT NULL,
                hit_at REAL NOT NULL
            )
            """
        )
        db.execute(
            "CREATE INDEX idx_rate_limit_hits_bucket_hit "
            "ON rate_limit_hits (bucket, hit_at)"
        )
        db.execute(
            "INSERT INTO rate_limit_hits (bucket, hit_at) VALUES (?, ?)",
            ("login:1.2.3.4", 1.0),
        )
        db.execute("PRAGMA user_version = 2")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        assert _rate_limit_sqlite_names(conn) == set()
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "deal_tags" in tables
    pre = list((tmp_path / "backups").glob("pre-migrate-v2-to-*.db"))
    assert pre, "expected an online backup before migrating a live v2 DB"


def test_init_db_migrates_v3_runs_through_to_current(tmp_path, monkeypatch):
    """A live v3 file migrates to the current version; the OAuth tables v4
    added are dropped again by v18."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        migrate_001(db)
        migrate_002(db)
        migrate_003(db)
        db.execute("PRAGMA user_version = 3")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "mcp_oauth_used_codes" not in tables
    pre = list((tmp_path / "backups").glob("pre-migrate-v3-to-*.db"))
    assert pre, "expected an online backup before migrating a live v3 DB"


def test_init_db_migrates_v4_adds_install_id(tmp_path, monkeypatch):
    """A live v4 file gets app_install by the time it reaches SCHEMA_VERSION."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        migrate_001(db)
        migrate_002(db)
        migrate_003(db)
        migrate_004(db)
        db.execute("PRAGMA user_version = 4")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert "app_install" in tables
        row = conn.execute("SELECT id, install_id FROM app_install WHERE id = 1").fetchone()
        assert row is not None
        assert row["id"] == 1
        assert len(row["install_id"]) == 64
    pre = list((tmp_path / "backups").glob("pre-migrate-v4-to-*.db"))
    assert pre, "expected an online backup before migrating a live v4 DB"


def test_init_db_migrates_v6_adds_empty_stage_automations(tmp_path, monkeypatch):
    """A database already at v6 gains the tables and no seeded rows."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        migrate_001(db)
        migrate_002(db)
        migrate_003(db)
        migrate_004(db)
        migrate_005(db)
        migrate_006(db)
        db.execute("DROP TABLE IF EXISTS stage_automation_actions")
        db.execute("DROP TABLE IF EXISTS stage_automations")
        db.execute("PRAGMA user_version = 6")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM stage_automations").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM stage_automation_actions").fetchone()[0] == 0
    pre = list((tmp_path / "backups").glob("pre-migrate-v6-to-*.db"))
    assert pre, "expected an online backup before migrating a live v6 DB"


def test_init_db_migrates_v8_adds_board_position(tmp_path, monkeypatch):
    """A database already at v8 (lead-model rebuild) gains board_position at v9."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        migrate_001(db)
        migrate_002(db)
        migrate_003(db)
        migrate_004(db)
        migrate_005(db)
        migrate_006(db)
        migrate_007(db)
        migrate_008(db)
        db.execute(
            "INSERT INTO partners (name) VALUES (?)",
            ("Legacy Co",),
        )
        db.execute(
            "INSERT INTO services (name, slug) VALUES (?, ?)",
            ("Consulting", "consulting"),
        )
        db.execute(
            """INSERT INTO deals (partner_id, service_id, stage, updated_at)
               VALUES (1, 1, 'new', '2026-10-01'), (1, 1, 'new', '2026-10-10')"""
        )
        db.execute("PRAGMA user_version = 8")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(deals)")}
        assert "board_position" in cols
        rows = conn.execute(
            "SELECT id, board_position FROM deals ORDER BY board_position, id"
        ).fetchall()
        assert [row["id"] for row in rows] == [2, 1]
        assert [row["board_position"] for row in rows] == [0, 1]
    pre = list((tmp_path / "backups").glob("pre-migrate-v8-to-*.db"))
    assert pre, "expected an online backup before migrating a live v8 DB"


def test_init_db_skips_backup_on_fresh_empty_db(tmp_path, monkeypatch):
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    init_db()
    backups = tmp_path / "backups"
    assert not backups.exists() or not list(backups.glob("pre-migrate-*.db"))


def test_init_db_idempotent_at_current_version(db):
    init_db()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        n = conn.execute("SELECT COUNT(*) AS n FROM pipeline_stages").fetchone()["n"]
        assert n == 7


def test_init_db_lock_serializes_concurrent_migrators(tmp_path, monkeypatch):
    path = tmp_path / "race.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE partners (id INTEGER PRIMARY KEY, name TEXT)")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    errors = []

    def worker():
        try:
            init_db()
        except Exception as exc:  # noqa: BLE001 — collect any race failure
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    conn = sqlite3.connect(path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.close()


def _build_v11(tmp_path, monkeypatch, *, disqualified):
    """A live-shaped v11 database with campaign-tagged deals."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011):
            step(db)
        if disqualified:
            # Added by hand on sevasek's live database, where it is id 8.
            db.execute(
                """INSERT INTO lost_reasons
                       (id, name, triggers_nurture, active, created_at, updated_at)
                   VALUES (8, 'Disqualified', 0, 1, '2026-09-01', '2026-09-01')"""
            )
        db.execute("INSERT INTO partners (name) VALUES ('Legacy Co')")
        db.execute(
            """INSERT INTO deals (partner_id, stage, updated_at)
               VALUES (1, 'new', '2026-10-01'), (1, 'new', '2026-10-02'),
                      (1, 'new', '2026-10-03'), (1, 'new', '2026-10-04')"""
        )
        db.executemany(
            "INSERT INTO deal_tags (deal_id, tag) VALUES (?, ?)",
            [
                (1, "campaign:spring-push"),
                (2, "Campaign:Spring-Push"),
                (3, "campaign:spring-push"),
                (3, "CAMPAIGN:SPRING-PUSH"),
                (4, "campaign:icp-hc-illawarra-2026-09"),
                (4, "clinic"),
            ],
        )
        db.execute("PRAGMA user_version = 11")
        db.commit()
        deals = [dict(r) for r in db.execute("SELECT * FROM deals ORDER BY id")]
        reasons = {r["name"]: r["id"] for r in db.execute("SELECT id, name FROM lost_reasons")}
    return deals, reasons


def _assert_v13(tmp_path, deals_before, reasons_before):
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        rows = conn.execute("SELECT id, name, is_disqualification FROM lost_reasons").fetchall()
        assert [r["is_disqualification"] for r in rows if r["name"] == "Disqualified"] == [1]
        assert all(r["is_disqualification"] == 0 for r in rows if r["name"] != "Disqualified")
        ids = {r["name"]: r["id"] for r in rows}
        assert all(ids[name] == reason_id for name, reason_id in reasons_before.items())
        slugs = [r["slug"] for r in conn.execute("SELECT slug FROM campaigns ORDER BY slug")]
        assert slugs == ["icp-hc-illawarra-2026-09", "spring-push"]
        tags = conn.execute("SELECT deal_id, tag FROM deal_tags ORDER BY deal_id, tag").fetchall()
        assert [(r["deal_id"], r["tag"]) for r in tags] == [
            (1, "campaign:spring-push"),
            (2, "campaign:spring-push"),
            (3, "campaign:spring-push"),
            (4, "campaign:icp-hc-illawarra-2026-09"),
            (4, "clinic"),
        ]
        # Later migrations may add columns; every value from before is kept.
        deals_after = conn.execute("SELECT * FROM deals ORDER BY id").fetchall()
        assert [{k: r[k] for k in old} for r, old in zip(deals_after, deals_before, strict=True)] == deals_before
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    pre = list((tmp_path / "backups").glob(f"pre-migrate-v11-to-v{SCHEMA_VERSION}-*.db"))
    assert pre, "expected an online backup before migrating a live v11 DB"


def test_init_db_migrates_v11_keeps_handmade_disqualified(tmp_path, monkeypatch):
    deals, reasons = _build_v11(tmp_path, monkeypatch, disqualified=True)
    init_db()
    _assert_v13(tmp_path, deals, reasons)
    assert reasons["Disqualified"] == 8


def test_init_db_migrates_v11_seeds_disqualified(tmp_path, monkeypatch):
    deals, reasons = _build_v11(tmp_path, monkeypatch, disqualified=False)
    assert "Disqualified" not in reasons
    init_db()
    _assert_v13(tmp_path, deals, reasons)


def test_migrate_012_and_013_again_are_no_ops(tmp_path, monkeypatch):
    _build_v11(tmp_path, monkeypatch, disqualified=True)
    init_db()

    def snapshot(conn):
        return [
            [tuple(r) for r in conn.execute(f"SELECT * FROM {table} ORDER BY 1, 2")]
            for table in ("lost_reasons", "campaigns", "deal_tags", "deals")
        ]

    with get_db() as conn:
        before = snapshot(conn)
        migrate_012(conn)
        migrate_013(conn)
        conn.commit()
        assert snapshot(conn) == before


def test_init_db_migrates_v13_expires_never_changed_passwords(tmp_path, monkeypatch):
    """A v13 user on session_version 0 never changed their password, which
    may be the one-time one. It gets the one-time window from the upgrade;
    a user who has changed theirs is left alone."""
    from datetime import datetime, timedelta, timezone

    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    monkeypatch.setenv("ONE_TIME_PASSWORD_TTL_HOURS", "24")
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013):
            step(db)
        db.execute(
            """INSERT INTO users (email, name, password_hash, session_version)
               VALUES ('otp@example.com', 'OTP', 'h1', 0),
                      ('own@example.com', 'Own', 'h2', 3)"""
        )
        db.execute("PRAGMA user_version = 13")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        rows = {r["email"]: dict(r) for r in conn.execute("SELECT * FROM users")}
    assert rows["own@example.com"]["password_expires_at"] is None
    expires = datetime.strptime(rows["otp@example.com"]["password_expires_at"], "%Y-%m-%d %H:%M:%S")
    assert timedelta(hours=23) < expires.replace(tzinfo=timezone.utc) - datetime.now(timezone.utc) <= timedelta(hours=24)
    assert rows["otp@example.com"]["password_hash"] == "h1"
    assert rows["own@example.com"]["password_hash"] == "h2"
    with get_db() as conn:
        migrate_014(conn)  # column exists: no second reset of the window
        conn.commit()
        again = conn.execute(
            "SELECT password_expires_at FROM users WHERE email = 'otp@example.com'"
        ).fetchone()[0]
    assert again == rows["otp@example.com"]["password_expires_at"]


def test_init_db_migrates_v14_adds_metric_snapshots(tmp_path, monkeypatch):
    """A live v14 file gains an empty snapshot table and two nullable ICP columns.

    Partners and existing fit rules are not rewritten. Running the migration
    again does not fail or add a second copy of the columns.
    """
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013, migrate_014):
            step(db)
        db.execute("INSERT INTO partners (name, is_company) VALUES ('Acme Dental', 1)")
        db.execute(
            """INSERT INTO icp_criteria (label, field, operator, value, weight, active)
               VALUES ('Big team', 'team_size', 'gt', '10', 5, 1)"""
        )
        db.execute(
            """INSERT INTO users (email, name, password_hash, session_version)
               VALUES ('own@example.com', 'Own', 'hash', 2)"""
        )
        db.execute("PRAGMA user_version = 14")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert "partner_metric_snapshots" in tables
        cols = {
            row["name"]
            for row in conn.execute("PRAGMA table_info(partner_metric_snapshots)").fetchall()
        }
        assert {
            "id", "partner_id", "metric_key", "numeric_value", "text_value",
            "source", "captured_at", "created_at",
        } <= cols
        assert conn.execute("SELECT COUNT(*) FROM partner_metric_snapshots").fetchone()[0] == 0
        indexes = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index' "
                "AND tbl_name = 'partner_metric_snapshots'"
            ).fetchall()
        }
        assert "idx_partner_metric_snapshots_lookup" in indexes
        icp_cols = {row["name"] for row in conn.execute("PRAGMA table_info(icp_criteria)").fetchall()}
        assert {"metric_key", "period_days"} <= icp_cols
        rule = dict(conn.execute("SELECT * FROM icp_criteria").fetchone())
        assert rule["field"] == "team_size"
        assert rule["operator"] == "gt"
        assert rule["value"] == "10"
        assert rule["weight"] == 5
        assert rule["metric_key"] is None
        assert rule["period_days"] is None
        assert conn.execute("SELECT name FROM partners").fetchone()["name"] == "Acme Dental"
        assert conn.execute("SELECT password_hash FROM users").fetchone()["password_hash"] == "hash"
        migrate_015(conn)
        conn.commit()
        again = dict(conn.execute("SELECT field, value, metric_key, period_days FROM icp_criteria").fetchone())
    assert again == {"field": "team_size", "value": "10", "metric_key": None, "period_days": None}


def test_init_db_migrates_v15_backfills_tag_definitions(tmp_path, monkeypatch):
    """A live v15 file gets one `tags` row per distinct deal tag.

    missing:* tags get the yellow slot (the colour PR #200 gave them by
    prefix); the rest have no colour. deal_tags is not rewritten, and
    running the migration again adds nothing.
    """
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013, migrate_014, migrate_015):
            step(db)
        db.execute("INSERT INTO partners (id, name) VALUES (1, 'Jane Doe')")
        db.execute("INSERT INTO services (id, name, slug) VALUES (1, 'Enrolment', 'enrolment')")
        for deal_id in (1, 2):
            db.execute(
                "INSERT INTO deals (id, partner_id, service_id, stage) VALUES (?, 1, 1, 'new')",
                (deal_id,),
            )
        db.executemany(
            "INSERT INTO deal_tags (deal_id, tag) VALUES (?, ?)",
            [(1, "missing:bond"), (2, "missing:bond"), (1, "priority:p1"), (2, "referral")],
        )
        db.execute("PRAGMA user_version = 15")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        rows = [tuple(r) for r in conn.execute(
            "SELECT tag, description, color FROM tags ORDER BY tag").fetchall()]
        assert rows == [
            ("missing:bond", "", "yellow"),
            ("priority:p1", "", None),
            ("referral", "", None),
        ]
        assert conn.execute("SELECT created_at FROM tags").fetchone()[0]
        assert conn.execute("SELECT COUNT(*) FROM deal_tags").fetchone()[0] == 4
        migrate_016(conn)
        conn.commit()
        assert conn.execute("SELECT COUNT(*) FROM tags").fetchone()[0] == 3


def test_init_db_migrates_v16_gives_existing_api_keys_write_scope(tmp_path, monkeypatch):
    """A live v16 file's keys keep lead-ingest access (`write`), and the
    column rejects an unknown scope."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013, migrate_014, migrate_015, migrate_016):
            step(db)
        db.execute(
            "INSERT INTO users (id, email, name, password_hash) VALUES (1, 'a@b.c', 'A', 'hash')"
        )
        db.execute(
            "INSERT INTO api_keys (user_id, label, key_hash, key_prefix)"
            " VALUES (1, 'bot', 'h', 'crm_abc')"
        )
        db.execute("PRAGMA user_version = 16")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        row = conn.execute("SELECT label, scope FROM api_keys").fetchone()
        assert tuple(row) == ("bot", "write")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO api_keys (user_id, label, key_hash, key_prefix, scope)"
                " VALUES (1, 'x', 'h2', 'crm_def', 'root')"
            )
        migrate_017(conn)  # re-running is a no-op


def test_init_db_migrates_v17_drops_oauth_tables(tmp_path, monkeypatch):
    """A live v17 file loses the MCP OAuth tables; other data is untouched."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013, migrate_014, migrate_015, migrate_016,
                     migrate_017):
            step(db)
        db.execute(
            "CREATE TABLE mcp_oauth_clients (client_id TEXT PRIMARY KEY, redirect_uris TEXT)"
        )
        db.execute("INSERT INTO mcp_oauth_clients VALUES ('c', '[]')")
        db.execute("INSERT INTO mcp_oauth_used_codes VALUES ('j', 1)")
        db.execute(
            "INSERT INTO users (id, email, name, password_hash) VALUES (1, 'a@b.c', 'A', 'hash')"
        )
        db.execute("PRAGMA user_version = 17")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master")}
        assert not {n for n in names if "oauth" in n}
        assert conn.execute("SELECT email FROM users").fetchone()[0] == "a@b.c"
        migrate_018(conn)  # re-running is a no-op


def test_init_db_migrates_v18_adds_deal_fields_and_workspace_settings(tmp_path, monkeypatch):
    """A live v18 file gets deal_fields, workspace_settings and
    deals.custom_fields. Existing deals keep their data with no values
    (NULL), and running the migration again changes nothing.
    """
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for step in (migrate_001, migrate_002, migrate_003, migrate_004,
                     migrate_005, migrate_006, migrate_007, migrate_008,
                     migrate_009, migrate_010, migrate_011, migrate_012,
                     migrate_013, migrate_014, migrate_015, migrate_016,
                     migrate_017, migrate_018):
            step(db)
        db.execute("INSERT INTO partners (id, name) VALUES (1, 'Jane Doe')")
        db.execute("INSERT INTO services (id, name, slug) VALUES (1, 'Enrolment', 'enrolment')")
        db.execute(
            "INSERT INTO deals (id, partner_id, service_id, stage, goals)"
            " VALUES (1, 1, 1, 'new', 'kept')"
        )
        db.execute("PRAGMA user_version = 18")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        row = conn.execute("SELECT goals, custom_fields FROM deals WHERE id = 1").fetchone()
        assert tuple(row) == ("kept", None)
        assert conn.execute("SELECT COUNT(*) FROM deal_fields").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM workspace_settings").fetchone()[0] == 0
        migrate_019(conn)
        conn.commit()
        assert conn.execute("SELECT goals FROM deals WHERE id = 1").fetchone()[0] == "kept"


def test_fresh_database_has_the_same_deal_field_tables_as_an_upgraded_one(tmp_path, monkeypatch):
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        assert "custom_fields" in {r[1] for r in conn.execute("PRAGMA table_info(deals)")}
        for table in ("deal_fields", "workspace_settings"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_init_db_migrates_v19_leaves_existing_activities_without_an_author(tmp_path, monkeypatch):
    """A live v19 file keeps its timeline. Nothing recorded who wrote those
    entries, so they get no author, even where the text looks like the app's
    own. Running the migration again does not touch an author recorded since."""
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for version in range(1, 20):
            MIGRATIONS[version](db)
        db.execute("INSERT INTO users (id, email, password_hash) VALUES (1, 'a@example.com', 'x')")
        db.execute("INSERT INTO api_keys (user_id, label, key_hash, key_prefix) VALUES (1, 'Bot', 'h', 'crm_')")
        db.execute("INSERT INTO partners (id, name) VALUES (1, 'Jane Doe')")
        db.execute("INSERT INTO activities (partner_id, type, body, occurred_at) VALUES"
                   " (1, 'note', 'typed', '2026-01-02 03:04:05'), (1, 'system', 'Deal created', '2026-01-02 03:04:06')")
        db.execute("PRAGMA user_version = 19")
        db.commit()
    init_db()
    authors = "SELECT body, occurred_at, actor_type, actor_id, actor_name, set_off_by FROM activities ORDER BY id"
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        assert [tuple(r) for r in conn.execute(authors)] == [
            ("typed", "2026-01-02 03:04:05", None, None, None, None),
            ("Deal created", "2026-01-02 03:04:06", None, None, None, None),
        ]
    log_activity(1, "note", "new")
    with get_db() as conn:
        migrate_020(conn)
        assert [r["actor_type"] for r in conn.execute(authors)] == [None, None, "system"]


def test_init_db_migrates_v20_stops_offering_the_internal_lost_reason(tmp_path, monkeypatch):
    path = tmp_path / "data" / "crm.db"
    path.parent.mkdir()
    monkeypatch.setattr("app.database.DB_PATH", str(path))
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    with get_db() as db:
        for version in range(1, 21):
            MIGRATIONS[version](db)
        db.execute("INSERT OR IGNORE INTO lost_reasons (name) VALUES ('Lost stage (migrated)')")
        internal = db.execute("SELECT id FROM lost_reasons WHERE name = 'Lost stage (migrated)'").fetchone()[0]
        db.execute("UPDATE lost_reasons SET active = 1")
        db.execute("INSERT INTO partners (id, name) VALUES (1, 'Jane Doe')")
        db.execute("INSERT INTO services (id, name, slug) VALUES (1, 'Consulting', 'consulting')")
        db.execute("INSERT INTO deals (id, partner_id, service_id, active, lost_reason_id) VALUES (1, 1, 1, 0, ?)",
                   (internal,))
        db.execute("PRAGMA user_version = 20")
        db.commit()
    init_db()
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        hidden = [r["name"] for r in conn.execute("SELECT name FROM lost_reasons WHERE active = 0")]
        assert hidden == ["Lost stage (migrated)"]
        assert conn.execute("SELECT lost_reason_id FROM deals").fetchone()[0] == internal


def test_fresh_database_records_authors(tmp_path, monkeypatch):
    monkeypatch.setattr("app.database.DB_PATH", str(tmp_path / "crm.db"))
    init_db()
    log_activity(create_partner("Jane Doe"), "note", "first")
    with get_db() as conn:
        assert get_user_version(conn) == SCHEMA_VERSION
        assert conn.execute("SELECT actor_type FROM activities").fetchone()[0] == "system"


# Schema version -> a test that upgrades a populated database into it.
UPGRADE_TESTS = {
    1: test_init_db_migrates_legacy_version_0,
    3: test_init_db_migrates_v2_drops_rate_limit_hits,
    4: test_init_db_migrates_v3_runs_through_to_current,
    5: test_init_db_migrates_v4_adds_install_id,
    7: test_init_db_migrates_v6_adds_empty_stage_automations,
    9: test_init_db_migrates_v8_adds_board_position,
    12: test_init_db_migrates_v11_keeps_handmade_disqualified,
    13: test_init_db_migrates_v11_seeds_disqualified,
    14: test_init_db_migrates_v13_expires_never_changed_passwords,
    15: test_init_db_migrates_v14_adds_metric_snapshots,
    16: test_init_db_migrates_v15_backfills_tag_definitions,
    17: test_init_db_migrates_v16_gives_existing_api_keys_write_scope,
    18: test_init_db_migrates_v17_drops_oauth_tables,
    19: test_init_db_migrates_v18_adds_deal_fields_and_workspace_settings,
    20: test_init_db_migrates_v19_leaves_existing_activities_without_an_author,
    21: test_init_db_migrates_v20_stops_offering_the_internal_lost_reason,
}
# Shipped before this guard with no upgrade test of their own. Never add to it.
GRANDFATHERED = frozenset({2, 6, 8, 10, 11})


def test_every_migration_has_an_upgrade_test():
    assert GRANDFATHERED == {2, 6, 8, 10, 11}, "GRANDFATHERED must not grow"
    missing = set(MIGRATIONS) - set(UPGRADE_TESTS) - GRANDFATHERED
    assert not missing, (
        f"migrate_{min(missing):03d} has no upgrade test. Add a test in "
        "tests/test_database.py that builds a populated database at the "
        "previous version, runs init_db(), and checks the data, then list "
        "it in UPGRADE_TESTS."
    )
