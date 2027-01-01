import hashlib
import sqlite3
import os
import secrets
import time
from contextlib import contextmanager
from contextvars import ContextVar
import logging
from datetime import datetime, timedelta, timezone

IntegrityConflict = sqlite3.IntegrityError

# Bump SCHEMA_VERSION only when adding a numbered function to MIGRATIONS.
# Existing DBs with no user_version (PRAGMA returns 0) are treated as
# version 0 and migrated, not rejected.
#
# After a live database is at version N, editing _SCHEMA_V1 or
# _apply_additive_columns will NOT update it. For deployed DBs add
# migrate_00N and bump this constant. Never add columns to an already
# shipped version in place. Every new migration needs an upgrade test in
# UPGRADE_TESTS (tests/test_database.py), or CI fails.
SCHEMA_VERSION = 21


class SchemaVersionError(RuntimeError):
    """The on-disk schema is newer than this code; refuse to start."""

# sqlite3.connect default. Request handlers stay here so a locked write fails
# in ~5s instead of holding a worker thread. Seed CLI uses db_timeout(30).
_DEFAULT_BUSY_TIMEOUT = 5.0
_db_timeout = ContextVar("db_timeout", default=_DEFAULT_BUSY_TIMEOUT)


def is_lock_error(exc: BaseException) -> bool:
    """True for SQLite busy/locked; other DB-API drivers can extend this."""
    if isinstance(exc, sqlite3.OperationalError):
        msg = str(exc).lower()
        return "locked" in msg or "busy" in msg
    return False


DATABASE_URL = os.getenv("DATABASE_URL", "sqlite:///./data/crm.db")
DB_PATH = DATABASE_URL.replace("sqlite:///", "")

logger = logging.getLogger(__name__)


def get_db_path():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    return DB_PATH


@contextmanager
def db_timeout(seconds):
    """Use a longer busy timeout for nested get_db() calls (seed CLI)."""
    token = _db_timeout.set(seconds)
    try:
        yield
    finally:
        _db_timeout.reset(token)


@contextmanager
def get_db(timeout=None):
    seconds = timeout if timeout is not None else _db_timeout.get()
    conn = sqlite3.connect(get_db_path(), timeout=seconds)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL")
    except Exception:
        pass  # non-fatal; continue with default journaling
    try:
        yield conn
    finally:
        conn.close()


def _nonempty_file_mark(path):
    """Inode, size and content hash, or None if the file is missing or empty."""
    try:
        info = os.stat(path)
    except FileNotFoundError:
        return None
    if not info.st_size:
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
    except FileNotFoundError:
        return None
    return f"{info.st_ino}.{info.st_size}.{digest.hexdigest()}"


_STAMP_CONFIRM_READS = 20


def _stamp_marks():
    db_path = get_db_path()
    return (_nonempty_file_mark(db_path), _nonempty_file_mark(db_path + "-wal"))


def change_stamp() -> str:
    """Text that is different after any commit, by this process or another.

    It hashes the database file and its write-ahead log, and runs no query.
    `PRAGMA data_version` only compares reads on one connection, and get_db()
    opens a new one each time. Time and size are not enough: a commit can
    rewrite pages in place, so the file size stays the same, and some
    filesystems keep the same mtime for a few milliseconds. The two files are
    read twice, and read again if they changed. An unconfirmed pair is never
    returned: if the files keep changing through the retry budget, the stamp
    is a fresh value so live refresh looks again. An empty log is left out: a
    read creates and removes one. The text may also differ when nothing
    changed, so a caller must treat a difference as "look again".
    """
    marks = _stamp_marks()
    for _ in range(_STAMP_CONFIRM_READS):
        again = _stamp_marks()
        if again == marks:
            return "-".join(mark for mark in marks if mark)
        marks = again
    return "unstable." + secrets.token_hex(16)


def row_to_dict(row):
    """None stays None; sqlite3.Row or a mapping becomes a plain dict."""
    if row is None:
        return None
    return dict(row)


def get_user_version(conn) -> int:
    """PRAGMA user_version; 0 means a legacy DB that has never been versioned."""
    return int(conn.execute("PRAGMA user_version").fetchone()[0])


def _schema_too_new_message(current: int) -> str:
    return (
        f"Database schema version {current} is newer than this code "
        f"(supports up to {SCHEMA_VERSION}). Refusing to start so an older "
        f"container cannot mutate a newer schema. Deploy a matching image, "
        f"or restore the backup taken automatically before the upgrade."
    )


@contextmanager
def _migrate_lock(db_path: str):
    """Exclusive file lock so app and staleness-cron do not race on migrate.

    Compose is not used for start-order (a sibling change owns those files).
    BEGIN IMMEDIATE on the sqlite file is a second layer inside init_db().
    """
    import fcntl

    lock_path = f"{os.path.abspath(db_path)}.migrate.lock"
    os.makedirs(os.path.dirname(os.path.abspath(db_path)) or ".", exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _has_user_tables(conn) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchone()
    return row[0] > 0


def _backup_before_migrate(from_ver: int, to_ver: int) -> str:
    from app.backup import default_backup_dir, online_backup

    src = get_db_path()
    dest_dir = default_backup_dir(src)
    stamp = time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime())
    dest = os.path.join(dest_dir, f"pre-migrate-v{from_ver}-to-v{to_ver}-{stamp}.db")
    logger.info(
        "Backing up %s to %s before migrating v%s -> v%s",
        src,
        dest,
        from_ver,
        to_ver,
    )
    return online_backup(src, dest)


def _table_columns(db, table: str) -> set:
    return {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}


def _add_column_if_missing(db, table: str, name: str, ddl: str) -> bool:
    if name in _table_columns(db, table):
        return False
    db.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
    return True


def _split_sql(script: str):
    """Split DDL on ';' without the implicit COMMIT executescript() issues."""
    buf = []
    for line in script.splitlines():
        stripped = line.split("--", 1)[0]
        buf.append(stripped)
    text = "\n".join(buf)
    for part in text.split(";"):
        stmt = part.strip()
        if stmt:
            yield stmt


def _run_sql(db, script: str) -> None:
    for stmt in _split_sql(script):
        db.execute(stmt)


# Operator-defined stage automations. Empty on a new database. Same DDL is
# applied to an already-versioned file by migrate_007 (CREATE IF NOT EXISTS).
_STAGE_AUTOMATION_SQL = """
CREATE TABLE IF NOT EXISTS stage_automations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    enabled INTEGER NOT NULL DEFAULT 1,
    stage_key TEXT NOT NULL,
    service_id INTEGER,
    offer_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stage_automations_stage
    ON stage_automations(stage_key, enabled);
CREATE TABLE IF NOT EXISTS stage_automation_actions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    automation_id INTEGER NOT NULL,
    position INTEGER NOT NULL DEFAULT 0,
    action_type TEXT NOT NULL,
    config TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stage_automation_actions_automation
    ON stage_automation_actions(automation_id, position);
"""


# Base schema. Later changes are numbered migrations in this file.
_SCHEMA_V1 = """
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            email TEXT UNIQUE NOT NULL,
            name TEXT,
            password_hash TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS partners (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            is_company INTEGER NOT NULL DEFAULT 0,
            parent_id INTEGER REFERENCES partners(id),
            name TEXT NOT NULL,
            email TEXT,
            phone TEXT,
            website TEXT,
            title TEXT,
            address TEXT,
            social_url TEXT,
            preferred_channel TEXT,
            industry TEXT,
            team_size INTEGER,
            linkedin_url TEXT,
            x_url TEXT,
            instagram_url TEXT,
            facebook_url TEXT,
            youtube_url TEXT,
            owner_key TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS services (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            slug TEXT UNIQUE NOT NULL,
            description TEXT,
            nurture_list_slug TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE TABLE IF NOT EXISTS deals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            partner_id INTEGER NOT NULL REFERENCES partners(id),
            service_id INTEGER NOT NULL REFERENCES services(id),
            stage TEXT NOT NULL DEFAULT 'new',
            source TEXT,
            value_estimate REAL,
            pain_points TEXT,
            goals TEXT,
            next_action TEXT,
            next_action_date TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
            closed_at TEXT,
            offer_id INTEGER REFERENCES offers(id),
            owner_key TEXT,
            external_ref TEXT,
            parent_deal_id INTEGER REFERENCES deals(id)
        );

        CREATE TABLE IF NOT EXISTS api_keys (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL REFERENCES users(id),
            label TEXT NOT NULL,
            key_hash TEXT UNIQUE NOT NULL,
            key_prefix TEXT NOT NULL,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            last_used_at TEXT
        );

        CREATE TABLE IF NOT EXISTS activities (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            partner_id INTEGER NOT NULL REFERENCES partners(id),
            deal_id INTEGER REFERENCES deals(id),
            type TEXT NOT NULL,
            body TEXT,
            occurred_at TEXT DEFAULT CURRENT_TIMESTAMP,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        -- The pipeline's stages, in Kanban column order. `deals.stage` stores
        -- the `key` as free text (no FK — deleting a stage in use is refused
        -- at the service layer instead, so existing deals never dangle).
        -- Behavior that used to switch on a hardcoded stage name (call-queue
        -- eligibility, nurture enrollment, won/lost/closed_at) now switches on
        -- these role flags, so the workflow itself is configurable — including
        -- via the /api/v1/stages API for scripts/agents.
        CREATE TABLE IF NOT EXISTS pipeline_stages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            key TEXT UNIQUE NOT NULL,
            label TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            is_default INTEGER NOT NULL DEFAULT 0,
            is_qualified_pool INTEGER NOT NULL DEFAULT 0,
            triggers_nurture INTEGER NOT NULL DEFAULT 0,
            is_won INTEGER NOT NULL DEFAULT 0,
            is_lost INTEGER NOT NULL DEFAULT 0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        -- What you're pitching on a call: a one-line value prop, a proof
        -- point, and a price anchor. A deal references one via
        -- `deals.offer_id` (added below) so the call view can show the
        -- pitch to deliver, not just the lead's own pain points/goals.
        CREATE TABLE IF NOT EXISTS offers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            is_default INTEGER NOT NULL DEFAULT 0,
            pitch TEXT,
            proof_point TEXT,
            price_anchor TEXT,
            active INTEGER NOT NULL DEFAULT 1,
            service_id INTEGER REFERENCES services(id),
            price REAL,
            currency TEXT,
            description TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        -- Configurable ICP fit rules (see app.services.icp) — a deterministic,
        -- transparent weighted-rules score over partner/deal fields, same
        -- "formula, not a model" spirit as the call-priority score in
        -- app.services.call_queue. Order doesn't affect the score (it's a
        -- sum over every matching criterion), so there's no position column.
        CREATE TABLE IF NOT EXISTS icp_criteria (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            label TEXT,
            field TEXT NOT NULL,
            operator TEXT NOT NULL,
            value TEXT,
            weight INTEGER NOT NULL DEFAULT 1,
            active INTEGER NOT NULL DEFAULT 1,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );

        CREATE INDEX IF NOT EXISTS idx_partners_parent ON partners(parent_id);
        CREATE INDEX IF NOT EXISTS idx_deals_partner ON deals(partner_id);
        CREATE INDEX IF NOT EXISTS idx_deals_stage ON deals(stage);
        CREATE INDEX IF NOT EXISTS idx_activities_partner ON activities(partner_id);
        CREATE INDEX IF NOT EXISTS idx_activities_deal ON activities(deal_id);
        CREATE INDEX IF NOT EXISTS idx_pipeline_stages_position ON pipeline_stages(position);
        CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);

        -- Deal-scoped work handed from a sales agent to another agent or a human.
        -- Not a project manager: title + brief + owner + status, tied to a deal.
        CREATE TABLE IF NOT EXISTS delegated_tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            deal_id INTEGER NOT NULL REFERENCES deals(id),
            partner_id INTEGER NOT NULL REFERENCES partners(id),
            title TEXT NOT NULL,
            brief TEXT,
            owner TEXT NOT NULL DEFAULT 'agent',
            status TEXT NOT NULL DEFAULT 'delegated',
            due_date TEXT,
            created_by TEXT,
            result_notes TEXT,
            webhook_notified_at TEXT,
            webhook_last_attempt_at TEXT,
            webhook_last_error TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_delegated_tasks_deal ON delegated_tasks(deal_id);
        CREATE INDEX IF NOT EXISTS idx_delegated_tasks_owner_status ON delegated_tasks(owner, status);

        -- Labels on a lead or opportunity (campaigns and other slugs). Not a
        -- column: a record has many tags and a tag covers many records.
        -- Primary key is the pair so the same tag cannot be stored twice;
        -- idx_deal_tags_tag serves "every lead or opportunity with this tag".
        CREATE TABLE IF NOT EXISTS deal_tags (
            deal_id INTEGER NOT NULL REFERENCES deals(id),
            tag TEXT NOT NULL,
            PRIMARY KEY (deal_id, tag)
        );
        CREATE INDEX IF NOT EXISTS idx_deal_tags_tag ON deal_tags(tag);
""" + _STAGE_AUTOMATION_SQL


def _apply_additive_columns(db) -> None:
    """ADD COLUMN for anything an older table might be missing.

    CREATE TABLE IF NOT EXISTS does not add columns to an existing table, so
    indexes that follow (parent_id, owner_key, …) would fail on a v0 file
    that predates those columns. Additive only — no DROP / RENAME.
    """
    for col, ddl in (
        ("is_company", "is_company INTEGER NOT NULL DEFAULT 0"),
        ("parent_id", "parent_id INTEGER REFERENCES partners(id)"),
        ("email", "email TEXT"),
        ("phone", "phone TEXT"),
        ("website", "website TEXT"),
        ("title", "title TEXT"),
        ("address", "address TEXT"),
        ("social_url", "social_url TEXT"),
        ("preferred_channel", "preferred_channel TEXT"),
        ("industry", "industry TEXT"),
        ("team_size", "team_size INTEGER"),
        ("linkedin_url", "linkedin_url TEXT"),
        ("x_url", "x_url TEXT"),
        ("instagram_url", "instagram_url TEXT"),
        ("facebook_url", "facebook_url TEXT"),
        ("youtube_url", "youtube_url TEXT"),
        ("owner_key", "owner_key TEXT"),
        # CURRENT_TIMESTAMP is not a constant default; SQLite rejects it on ALTER.
        ("created_at", "created_at TEXT"),
        ("updated_at", "updated_at TEXT"),
    ):
        _add_column_if_missing(db, "partners", col, ddl)

    for col, ddl in (
        ("offer_id", "offer_id INTEGER REFERENCES offers(id)"),
        ("owner_key", "owner_key TEXT"),
        ("external_ref", "external_ref TEXT"),
        ("parent_deal_id", "parent_deal_id INTEGER REFERENCES deals(id)"),
    ):
        _add_column_if_missing(db, "deals", col, ddl)

    for col, ddl in (
        ("service_id", "service_id INTEGER REFERENCES services(id)"),
        ("price", "price REAL"),
        ("currency", "currency TEXT"),
        ("description", "description TEXT"),
    ):
        _add_column_if_missing(db, "offers", col, ddl)

    if _table_columns(db, "delegated_tasks"):
        _add_column_if_missing(
            db, "delegated_tasks", "webhook_last_attempt_at", "webhook_last_attempt_at TEXT"
        )
        _add_column_if_missing(
            db, "delegated_tasks", "webhook_last_error", "webhook_last_error TEXT"
        )


def migrate_001(db) -> None:
    """Bring a version-0 (unversioned) database up to the current schema.

    CREATE TABLE IF NOT EXISTS is a no-op on tables that already exist;
    guarded ALTER TABLE ADD COLUMN covers DBs that shipped before a column.
    Indexes run after ALTERs so a stripped legacy table cannot break startup.
    Additive only — no DROP / RENAME.
    """
    table_stmts = []
    index_stmts = []
    for stmt in _split_sql(_SCHEMA_V1):
        if stmt.upper().startswith("CREATE INDEX"):
            index_stmts.append(stmt)
        else:
            table_stmts.append(stmt)
    for stmt in table_stmts:
        db.execute(stmt)

    _apply_additive_columns(db)
    _backfill_partner_social_urls(db)

    for stmt in index_stmts:
        db.execute(stmt)
    db.execute("CREATE INDEX IF NOT EXISTS idx_deals_owner ON deals(owner_key)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_deals_parent ON deals(parent_deal_id)")


def migrate_002(db) -> None:
    """Add deal_tags and copy campaign: external_refs onto tags once.

    CREATE TABLE IF NOT EXISTS is a no-op when migrate_001 already created
    the table from _SCHEMA_V1 (v0 → current). On a live v1 database this
    is the add. Backfill does not commit; init_db() owns the transaction.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS deal_tags (
            deal_id INTEGER NOT NULL REFERENCES deals(id),
            tag TEXT NOT NULL,
            PRIMARY KEY (deal_id, tag)
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_deal_tags_tag ON deal_tags(tag)")
    from app.services.deal_tags import backfill_campaign_tags

    backfill_campaign_tags(db)


def migrate_003(db) -> None:
    """Drop leftover rate_limit_hits; the limiter is in-memory.

    Schema v1/v2 created this table for a sliding-window limiter that now
    lives in `app.services.auth._rate_limit_hits`. New databases never
    create it. DROP TABLE removes the index as well; DROP INDEX is here
    in case a stripped file still has the index name.
    """
    db.execute("DROP INDEX IF EXISTS idx_rate_limit_hits_bucket_hit")
    db.execute("DROP TABLE IF EXISTS rate_limit_hits")


def migrate_004(db) -> None:
    """Persist presented OAuth authorization-code jtis so codes are single-use.

    Codes remain signed blobs; this table only stores used ids until they
    expire (AUTH_CODE_MAX_AGE). CREATE TABLE IF NOT EXISTS is a no-op on
    a database that already has the table.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS mcp_oauth_used_codes (
            jti TEXT PRIMARY KEY,
            expires_at INTEGER NOT NULL
        )
        """
    )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_mcp_oauth_used_codes_expires "
        "ON mcp_oauth_used_codes (expires_at)"
    )


def migrate_005(db) -> None:
    """Add users.session_version so a password change or an explicit
    "log out everywhere" can invalidate every other outstanding session
    cookie (they carry the version they were issued with; get_current_user
    rejects a mismatch) without a server-side session store.
    """
    _add_column_if_missing(
        db, "users", "session_version", "session_version INTEGER NOT NULL DEFAULT 0"
    )


def migrate_007(db) -> None:
    """Stage automations: named rules that run when a deal enters a stage.

    New installs get the tables from _SCHEMA_V1 and this is a no-op.
    A database already at version 6 does not re-run _SCHEMA_V1, so the
    tables are created here. No rows are inserted; nothing runs until an
    operator adds an automation.
    """
    _run_sql(db, _STAGE_AUTOMATION_SQL)


def migrate_006(db) -> None:
    """Per-database install_id mixed into the session cookie signer.

    A copied SECRET_KEY used to make instance A's session valid on instance B
    for the same numeric user_id. install_id is unique per sqlite file, so
    mixing it into the signing key stops that replay.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS app_install (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            install_id TEXT NOT NULL
        )
        """
    )
    row = db.execute("SELECT install_id FROM app_install WHERE id = 1").fetchone()
    if not row:
        db.execute(
            "INSERT INTO app_install (id, install_id) VALUES (1, ?)",
            (secrets.token_hex(32),),
        )


# Test hook: migrate_008 calls this with the table name after DROP TABLE
# (step 5). Tests use it to force a rollback after the first drop.
_migrate_008_after_drop = None

LOST_REASON_SEEDS = (
    ("Not a fit", 0),
    ("No budget", 0),
    ("Not now", 1),
    ("No response", 0),
    ("Lost to competitor", 0),
    ("Duplicate", 0),
    ("Lost stage (migrated)", 0),
)

# Exact name. A live database may already have this row (sevasek's is id 8).
# migrate_012 inserts it only when missing, then sets the flag.
DISQUALIFIED_LOST_REASON = "Disqualified"

_FK_CHECK_TABLES = ("deals", "activities", "delegated_tasks", "deal_tags")

_DEALS_COPY_COLUMNS = (
    "id", "partner_id", "service_id", "stage", "source", "value_estimate",
    "pain_points", "goals", "next_action", "next_action_date",
    "created_at", "updated_at", "closed_at", "offer_id", "owner_key",
    "external_ref", "parent_deal_id",
)
_ACTIVITIES_COPY_COLUMNS = (
    "id", "partner_id", "deal_id", "type", "body", "occurred_at", "created_at",
)
_DELEGATED_TASKS_COPY_COLUMNS = (
    "id", "deal_id", "partner_id", "title", "brief", "owner", "status",
    "due_date", "created_by", "result_notes", "webhook_notified_at",
    "webhook_last_attempt_at", "webhook_last_error", "created_at", "updated_at",
)

_DEALS_NEW_DDL = """
CREATE TABLE deals_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    partner_id INTEGER REFERENCES partners(id),
    service_id INTEGER REFERENCES services(id),
    stage TEXT NOT NULL DEFAULT 'new',
    source TEXT,
    value_estimate REAL,
    pain_points TEXT,
    goals TEXT,
    next_action TEXT,
    next_action_date TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
    closed_at TEXT,
    offer_id INTEGER REFERENCES offers(id),
    owner_key TEXT,
    external_ref TEXT,
    parent_deal_id INTEGER REFERENCES deals_new(id),
    type TEXT NOT NULL DEFAULT 'opportunity',
    name TEXT,
    contact_name TEXT,
    company_name TEXT,
    email TEXT,
    phone TEXT,
    website TEXT,
    title TEXT,
    address TEXT,
    linkedin_url TEXT,
    x_url TEXT,
    instagram_url TEXT,
    facebook_url TEXT,
    youtube_url TEXT,
    industry TEXT,
    team_size INTEGER,
    preferred_channel TEXT,
    probability INTEGER,
    priority INTEGER NOT NULL DEFAULT 0,
    expected_close TEXT,
    date_conversion TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    lost_reason_id INTEGER REFERENCES lost_reasons(id),
    lost_note TEXT,
    merged_into_id INTEGER REFERENCES deals_new(id)
)
"""

_ACTIVITIES_NEW_DDL = """
CREATE TABLE activities_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    partner_id INTEGER REFERENCES partners(id),
    deal_id INTEGER REFERENCES deals(id),
    type TEXT NOT NULL,
    body TEXT,
    occurred_at TEXT DEFAULT CURRENT_TIMESTAMP,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    source_url TEXT
)
"""

_DELEGATED_TASKS_NEW_DDL = """
CREATE TABLE delegated_tasks_new (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    deal_id INTEGER NOT NULL REFERENCES deals(id),
    partner_id INTEGER REFERENCES partners(id),
    title TEXT NOT NULL,
    brief TEXT,
    owner TEXT NOT NULL DEFAULT 'agent',
    status TEXT NOT NULL DEFAULT 'delegated',
    due_date TEXT,
    created_by TEXT,
    result_notes TEXT,
    webhook_notified_at TEXT,
    webhook_last_attempt_at TEXT,
    webhook_last_error TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
)
"""

_LOST_REASONS_DDL = """
CREATE TABLE IF NOT EXISTS lost_reasons (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    triggers_nurture INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT,
    updated_at TEXT
)
"""

_DEALS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_deals_partner ON deals(partner_id)",
    "CREATE INDEX IF NOT EXISTS idx_deals_stage ON deals(stage)",
    "CREATE INDEX IF NOT EXISTS idx_deals_owner ON deals(owner_key)",
    "CREATE INDEX IF NOT EXISTS idx_deals_parent ON deals(parent_deal_id)",
    "CREATE INDEX IF NOT EXISTS idx_deals_type_active ON deals(type, active)",
    "CREATE INDEX IF NOT EXISTS idx_deals_email ON deals(email)",
    "CREATE INDEX IF NOT EXISTS idx_deals_phone ON deals(phone)",
    "CREATE INDEX IF NOT EXISTS idx_deals_website ON deals(website)",
    "CREATE INDEX IF NOT EXISTS idx_deals_lost_reason ON deals(lost_reason_id)",
    "CREATE INDEX IF NOT EXISTS idx_deals_merged_into ON deals(merged_into_id)",
)
_ACTIVITIES_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_activities_partner ON activities(partner_id)",
    "CREATE INDEX IF NOT EXISTS idx_activities_deal ON activities(deal_id)",
)
_DELEGATED_TASKS_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_delegated_tasks_deal ON delegated_tasks(deal_id)",
    "CREATE INDEX IF NOT EXISTS idx_delegated_tasks_owner_status ON delegated_tasks(owner, status)",
)


def _fk_violation_keys(db) -> set:
    """(table, rowid, parent) from PRAGMA foreign_key_check. Ignores fkid."""
    keys = set()
    for table in _FK_CHECK_TABLES:
        for row in db.execute(f"PRAGMA foreign_key_check({table})").fetchall():
            keys.add((row[0], row[1], row[2]))
    return keys


def _sqlite_sequence(db, table: str):
    try:
        row = db.execute(
            "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if row is None:
        return None
    return int(row[0])


def _restore_sequence(db, table: str, seq: int) -> None:
    existing = db.execute(
        "SELECT seq FROM sqlite_sequence WHERE name = ?", (table,)
    ).fetchone()
    if existing:
        db.execute(
            "UPDATE sqlite_sequence SET seq = ? WHERE name = ?",
            (seq, table),
        )
    else:
        db.execute(
            "INSERT INTO sqlite_sequence (name, seq) VALUES (?, ?)",
            (table, seq),
        )


def _rebuild_table(db, table: str, new_ddl: str, copy_columns, indexes) -> None:
    """Rebuild one table: copy rows, swap the name, recreate indexes, restore sqlite_sequence."""
    seq = _sqlite_sequence(db, table)
    new_name = f"{table}_new"
    db.execute(new_ddl)
    cols = ", ".join(copy_columns)
    db.execute(f"INSERT INTO {new_name} ({cols}) SELECT {cols} FROM {table}")
    old_count = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    new_count = db.execute(f"SELECT COUNT(*) FROM {new_name}").fetchone()[0]
    if old_count != new_count:
        raise RuntimeError(
            f"migrate_008 row count mismatch for {table}: {old_count} -> {new_count}"
        )
    db.execute(f"DROP TABLE {table}")
    hook = _migrate_008_after_drop
    if hook is not None:
        hook(table)
    db.execute(f"ALTER TABLE {new_name} RENAME TO {table}")
    for stmt in indexes:
        db.execute(stmt)
    if seq is not None:
        _restore_sequence(db, table, seq)


def _seed_lost_reasons(db) -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    for name, triggers_nurture in LOST_REASON_SEEDS:
        db.execute(
            """INSERT OR IGNORE INTO lost_reasons
                   (name, triggers_nurture, active, created_at, updated_at)
               VALUES (?, ?, 1, ?, ?)""",
            (name, triggers_nurture, now, now),
        )


def _backfill_lead_model(db) -> None:
    """Every existing deal is an opportunity; a lost-stage deal is marked lost."""
    row = db.execute(
        "SELECT id FROM lost_reasons WHERE name = ?",
        ("Lost stage (migrated)",),
    ).fetchone()
    if not row:
        raise RuntimeError("migrate_008: missing seed lost reason 'Lost stage (migrated)'")
    reason_id = row[0]
    lost_keys = [
        r[0] for r in db.execute(
            "SELECT key FROM pipeline_stages WHERE is_lost = 1"
        ).fetchall()
    ]
    if not lost_keys:
        return
    placeholders = ",".join("?" * len(lost_keys))
    db.execute(
        f"""UPDATE deals
            SET active = 0,
                lost_reason_id = ?,
                closed_at = CASE
                    WHEN closed_at IS NULL THEN updated_at
                    ELSE closed_at
                END
            WHERE stage IN ({placeholders})""",
        (reason_id, *lost_keys),
    )


def _backfill_open_lost_stage_deals(db) -> None:
    """Mark still-open deals whose stage is is_lost, once those stages exist.

    migrate_008 runs the same lost-stage backfill, but a version-0 file can
    reach that step with no pipeline_stages rows. Default stages are seeded
    after migrations, so this runs again afterwards. Only active = 1 rows
    are updated, so a deal that is already lost keeps its reason.
    """
    tables = {
        row[0]
        for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        )
    }
    if not {"deals", "lost_reasons", "pipeline_stages"} <= tables:
        return
    if "active" not in _table_columns(db, "deals"):
        return
    row = db.execute(
        "SELECT id FROM lost_reasons WHERE name = ?",
        ("Lost stage (migrated)",),
    ).fetchone()
    if not row:
        return
    reason_id = row[0]
    lost_keys = [
        r[0] for r in db.execute(
            "SELECT key FROM pipeline_stages WHERE is_lost = 1"
        ).fetchall()
    ]
    if not lost_keys:
        return
    placeholders = ",".join("?" * len(lost_keys))
    db.execute(
        f"""UPDATE deals
            SET active = 0,
                lost_reason_id = ?,
                closed_at = CASE
                    WHEN closed_at IS NULL THEN updated_at
                    ELSE closed_at
                END
            WHERE active = 1 AND stage IN ({placeholders})""",
        (reason_id, *lost_keys),
    )


def migrate_008(db) -> None:
    """Rebuild deals, activities, delegated_tasks for the lead/opportunity model.

    Relaxes NOT NULL on partner_id/service_id (and activities/delegated_tasks
    partner_id), adds lead columns, lost_reasons, and backfills existing
    deals as opportunities.
    """
    fk_on = db.execute("PRAGMA foreign_keys").fetchone()[0]
    if fk_on:
        raise RuntimeError(
            "migrate_008 requires PRAGMA foreign_keys = 0; a future change "
            "that turns on foreign keys must update this procedure"
        )
    before_violations = _fk_violation_keys(db)

    _rebuild_table(db, "deals", _DEALS_NEW_DDL, _DEALS_COPY_COLUMNS, _DEALS_INDEXES)
    _rebuild_table(
        db, "activities", _ACTIVITIES_NEW_DDL, _ACTIVITIES_COPY_COLUMNS, _ACTIVITIES_INDEXES,
    )
    _rebuild_table(
        db,
        "delegated_tasks",
        _DELEGATED_TASKS_NEW_DDL,
        _DELEGATED_TASKS_COPY_COLUMNS,
        _DELEGATED_TASKS_INDEXES,
    )

    db.execute(_LOST_REASONS_DDL)
    _seed_lost_reasons(db)
    _backfill_lead_model(db)

    after_violations = _fk_violation_keys(db)
    introduced = after_violations - before_violations
    if introduced:
        raise RuntimeError(
            "migrate_008 introduced foreign key violations: "
            + ", ".join(repr(item) for item in sorted(introduced))
        )
    if after_violations:
        logger.warning(
            "migrate_008: pre-existing foreign key violations remain "
            "(foreign keys were never enforced): %s",
            sorted(after_violations),
        )

    integrity = [row[0] for row in db.execute("PRAGMA integrity_check").fetchall()]
    if integrity != ["ok"]:
        raise RuntimeError(f"migrate_008 integrity_check failed: {integrity}")


def migrate_009(db) -> None:
    """Per-stage card order on the pipeline board (`deals.board_position`).

    Additive only — does not rebuild `deals`. Existing cards are numbered
    to match the previous board order (updated_at DESC within each stage).
    Runs after migrate_008 so the lead-model rebuild does not have to
    know about board_position.
    """
    _add_column_if_missing(
        db, "deals", "board_position", "board_position INTEGER NOT NULL DEFAULT 0"
    )
    stages = [
        row[0]
        for row in db.execute("SELECT DISTINCT stage FROM deals").fetchall()
    ]
    for stage in stages:
        rows = db.execute(
            "SELECT id FROM deals WHERE stage = ? ORDER BY updated_at DESC, id DESC",
            (stage,),
        ).fetchall()
        for pos, row in enumerate(rows):
            db.execute(
                "UPDATE deals SET board_position = ? WHERE id = ?",
                (pos, row[0]),
            )
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_deals_stage_board ON deals(stage, board_position)"
    )


def migrate_010(db) -> None:
    """Add partner_tags — labels on a partner (contacts app), independent of deal_tags."""
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_tags (
            partner_id INTEGER NOT NULL REFERENCES partners(id),
            tag TEXT NOT NULL,
            PRIMARY KEY (partner_id, tag)
        )
        """
    )
    db.execute("CREATE INDEX IF NOT EXISTS idx_partner_tags_tag ON partner_tags(tag)")


def migrate_011(db) -> None:
    """Add users.currency, the account's regional display currency.

    Defaults existing rows to 'USD' to match the offers table's
    CURRENCY_DEFAULT (app/services/offers.py).
    """
    _add_column_if_missing(
        db, "users", "currency", "currency TEXT NOT NULL DEFAULT 'USD'"
    )


def migrate_012(db) -> None:
    """Flag disqualifying lost reasons and seed Disqualified.

    Idempotent. A database that already has a lost reason named exactly
    "Disqualified" keeps that row (INSERT OR IGNORE by name); the flag is
    then set. Other reasons stay at 0. Deals are not rewritten.
    """
    _add_column_if_missing(
        db,
        "lost_reasons",
        "is_disqualification",
        "is_disqualification INTEGER NOT NULL DEFAULT 0",
    )
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    db.execute(
        """INSERT OR IGNORE INTO lost_reasons
               (name, triggers_nurture, active, is_disqualification, created_at, updated_at)
           VALUES (?, 0, 1, 1, ?, ?)""",
        (DISQUALIFIED_LOST_REASON, now, now),
    )
    db.execute(
        """UPDATE lost_reasons
           SET is_disqualification = 1, updated_at = ?
           WHERE name = ? AND is_disqualification = 0""",
        (now, DISQUALIFIED_LOST_REASON),
    )


# Campaign rows. A lead or an opportunity is in the campaign when it
# carries the tag `campaign:<slug>`, not a column on deals — see
# migrate_013. Same DDL comment as partner_tags: a fresh database reaches
# this table only by running the numbered migration.
_CAMPAIGNS_DDL = """
CREATE TABLE IF NOT EXISTS campaigns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    slug TEXT NOT NULL UNIQUE,
    audience TEXT,
    service_id INTEGER REFERENCES services(id),
    offer_id INTEGER REFERENCES offers(id),
    angle TEXT,
    opener TEXT,
    channel TEXT,
    status TEXT NOT NULL DEFAULT 'draft',
    start_date TEXT,
    deadline TEXT,
    target_leads INTEGER,
    target_contacts INTEGER,
    target_conversations INTEGER,
    target_advanced INTEGER,
    target_won INTEGER,
    target_won_value REAL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
)
"""


def migrate_013(db) -> None:
    """Add campaigns and one row per distinct `campaign:` tag.

    Does not write a campaign id onto a lead or an opportunity. A lead or
    an opportunity is in the campaign when it carries `campaign:<slug>`.
    INSERT OR IGNORE so a re-run is safe.
    Backfill does not commit; init_db() owns the transaction.
    """
    db.execute(_CAMPAIGNS_DDL)
    # Membership matches the lowercase tag exactly, so a hand-written
    # `Campaign:Slug` row would sit outside its campaign. Lowercase it; drop
    # it where the lead or opportunity already has the lowercase tag.
    db.execute(
        """UPDATE OR IGNORE deal_tags SET tag = lower(tag)
           WHERE tag LIKE 'campaign:%' AND tag != lower(tag)"""
    )
    db.execute("DELETE FROM deal_tags WHERE tag LIKE 'campaign:%' AND tag != lower(tag)")
    from app.services.campaigns import backfill_campaigns_from_tags

    backfill_campaigns_from_tags(db)


# version number -> migration applied when moving *to* that version
def one_time_password_expires_at() -> str:
    """UTC expiry for a password the user did not choose, as CURRENT_TIMESTAMP
    formats it. ONE_TIME_PASSWORD_TTL_HOURS (default 24) sets the window."""
    try:
        hours = float(os.getenv("ONE_TIME_PASSWORD_TTL_HOURS") or 24)
    except ValueError:
        hours = 24.0
    if hours <= 0:
        hours = 24.0
    expires = datetime.now(timezone.utc) + timedelta(hours=hours)
    return expires.strftime("%Y-%m-%d %H:%M:%S")


def migrate_014(db) -> None:
    """Add users.password_expires_at: set while the password is a one-time one
    (bootstrap env or a generated new-instance.sh password), NULL once the
    user has chosen their own.

    Before this, a one-time password never expired. A user still on
    session_version 0 has never changed their password (a change bumps it),
    so give them the same window from now: change it within
    ONE_TIME_PASSWORD_TTL_HOURS of the upgrade, or reset it with
    scripts/create_admin.py --reset.
    """
    if _add_column_if_missing(db, "users", "password_expires_at", "password_expires_at TEXT"):
        db.execute(
            "UPDATE users SET password_expires_at = ? WHERE session_version = 0",
            (one_time_password_expires_at(),),
        )


def migrate_015(db) -> None:
    """Add partner metric snapshots, and metric columns on icp_criteria.

    A snapshot is one timestamped observation of one metric on one partner
    (Google rating, review count, and later other intel). History is kept:
    this migration only creates an empty table. Existing partners are not
    rewritten.

    `icp_criteria.metric_key` and `period_days` are nullable. Profile and
    tag rules leave them null. A company-metric rule stores the slug and,
    when the comparison is a change over time, the number of days.

    Re-running is safe: CREATE TABLE IF NOT EXISTS, and ADD COLUMN only
    when the column is missing.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS partner_metric_snapshots (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            partner_id INTEGER NOT NULL REFERENCES partners(id),
            metric_key TEXT NOT NULL,
            numeric_value REAL,
            text_value TEXT,
            source TEXT NOT NULL,
            captured_at TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    db.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_partner_metric_snapshots_lookup
        ON partner_metric_snapshots(partner_id, metric_key, captured_at, id)
        """
    )
    _add_column_if_missing(db, "icp_criteria", "metric_key", "metric_key TEXT")
    _add_column_if_missing(db, "icp_criteria", "period_days", "period_days INTEGER")


def migrate_016(db) -> None:
    """Add `tags`, the definition of each lead or opportunity tag (description, pill colour).

    One row per distinct tag already in deal_tags. Tags that start with
    `missing:` get the palette's yellow slot, so their pills keep the look
    they had when the colour came from the prefix. `color` is otherwise
    NULL (the neutral pill). Re-running is safe: CREATE TABLE IF NOT
    EXISTS and INSERT OR IGNORE.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS tags (
            tag TEXT PRIMARY KEY,
            description TEXT NOT NULL DEFAULT '',
            color TEXT,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    db.execute(
        """INSERT OR IGNORE INTO tags (tag, color, created_at, updated_at)
           SELECT DISTINCT tag,
                  CASE WHEN tag LIKE 'missing:%' THEN 'yellow' END, ?, ?
           FROM deal_tags""",
        (now, now),
    )


def migrate_017(db) -> None:
    """Give each API key a scope: read < write < admin.

    Existing keys only ever reached lead ingest, so they become `write`.
    Stage configuration now needs an `admin` key.
    """
    _add_column_if_missing(
        db, "api_keys", "scope",
        "scope TEXT NOT NULL DEFAULT 'write' CHECK (scope IN ('read', 'write', 'admin'))",
    )


def migrate_018(db) -> None:
    """Drop the MCP OAuth tables; /mcp and the OAuth server are removed (#220)."""
    db.execute("DROP INDEX IF EXISTS idx_mcp_oauth_used_codes_expires")
    db.execute("DROP TABLE IF EXISTS mcp_oauth_used_codes")
    db.execute("DROP TABLE IF EXISTS mcp_oauth_clients")


def migrate_019(db) -> None:
    """Add custom deal fields and instance-wide workspace settings.

    * `deal_fields`: one row per field an install defines on deals (label,
      type, choices, which services it applies to, card display).
    * `deals.custom_fields`: the values, a JSON object keyed by field key.
      NULL means no values, so existing deals need no backfill.
    * `workspace_settings`: key/value settings that apply to every user
      (per-user settings such as currency stay on `users`).

    Re-running is safe: CREATE TABLE IF NOT EXISTS, and the column is only
    added when missing.
    """
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS deal_fields (
            key TEXT PRIMARY KEY,
            label TEXT NOT NULL,
            type TEXT NOT NULL,
            choices TEXT NOT NULL DEFAULT '[]',
            service_ids TEXT,
            required INTEGER NOT NULL DEFAULT 0,
            show_on_card INTEGER NOT NULL DEFAULT 0,
            is_title INTEGER NOT NULL DEFAULT 0,
            position INTEGER NOT NULL DEFAULT 0,
            archived INTEGER NOT NULL DEFAULT 0,
            created_at TEXT,
            updated_at TEXT
        )
        """
    )
    db.execute(
        "CREATE TABLE IF NOT EXISTS workspace_settings ("
        "key TEXT PRIMARY KEY, value TEXT NOT NULL)"
    )
    _add_column_if_missing(db, "deals", "custom_fields", "custom_fields TEXT")


def migrate_020(db) -> None:
    """Record who made each activity: a user, an API key ("agent") or the system.

    The name is a copy, and actor_id has no foreign key, so an entry still
    names a key after it is renamed or deleted. Existing rows stay NULL:
    nothing recorded their author.
    """
    for column in ("actor_type TEXT", "actor_id INTEGER", "actor_name TEXT", "set_off_by TEXT"):
        _add_column_if_missing(db, "activities", column.split()[0], column)
    db.execute("CREATE INDEX IF NOT EXISTS idx_activities_occurred ON activities(occurred_at, id)")


def migrate_021(db) -> None:
    """Stop offering "Lost stage (migrated)" as a lost reason (#309).

    Only the app itself uses it, when a deal is moved to a Lost stage without a
    reason, and it finds it by name, active or not. Once only: an operator who
    turns it back on keeps it.
    """
    db.execute("UPDATE lost_reasons SET active = 0 WHERE name = 'Lost stage (migrated)'")


MIGRATIONS = {
    1: migrate_001,
    2: migrate_002,
    3: migrate_003,
    4: migrate_004,
    5: migrate_005,
    6: migrate_006,
    7: migrate_007,
    8: migrate_008,
    9: migrate_009,
    10: migrate_010,
    11: migrate_011,
    12: migrate_012,
    13: migrate_013,
    14: migrate_014,
    15: migrate_015,
    16: migrate_016,
    17: migrate_017,
    18: migrate_018,
    19: migrate_019,
    20: migrate_020,
    21: migrate_021,
}


def get_install_id() -> str:
    """Stable per-database id used as extra session-signing material.

    Returns "uninitialized" if the table or file is missing (tests that dump a
    cookie without init_db, or a process that has not migrated yet). After
    init_db() the row always exists. Does not create a sqlite file.
    """
    if not os.path.exists(DB_PATH):
        return "uninitialized"
    try:
        with get_db() as db:
            row = db.execute(
                "SELECT install_id FROM app_install WHERE id = 1"
            ).fetchone()
            if row:
                return row["install_id"]
    except Exception:
        pass
    return "uninitialized"


def _seed_runtime_data() -> None:
    from app.services.offers import seed_starter_offers

    seed_starter_offers()

    # Seed the default pipeline once. Existing behavior (new -> contacted ->
    # qualified -> nurture -> proposal -> won/lost) becomes the starting
    # configuration rather than a hardcoded constant; every field below is
    # editable afterwards through /definitions/stages or /api/v1/stages.
    with get_db() as db:
        seeded = db.execute("SELECT COUNT(*) AS n FROM pipeline_stages").fetchone()["n"]
        if not seeded:
            db.executemany(
                """
                INSERT INTO pipeline_stages
                    (key, label, position, is_default, is_qualified_pool, triggers_nurture, is_won, is_lost)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    ("new", "New", 0, 1, 0, 0, 0, 0),
                    ("contacted", "Contacted", 1, 0, 0, 0, 0, 0),
                    ("qualified", "Qualified", 2, 0, 1, 0, 0, 0),
                    ("nurture", "Nurture", 3, 0, 0, 1, 0, 0),
                    ("proposal", "Proposal", 4, 0, 0, 0, 0, 0),
                    ("won", "Won", 5, 0, 0, 0, 1, 0),
                    ("lost", "Lost", 6, 0, 0, 0, 0, 1),
                ],
            )
            db.commit()
        # migrate_008 marks lost-stage deals, but default stages are seeded
        # here, after migrations. A version-0 file with no stages yet would
        # otherwise leave those deals open.
        _backfill_open_lost_stage_deals(db)
        db.commit()


def init_db():
    """Create or migrate the schema. Safe for app and staleness-cron together.

    * PRAGMA user_version is the source of truth (legacy files are version 0).
    * A DB newer than SCHEMA_VERSION refuses to start.
    * Numbered migrations run inside BEGIN IMMEDIATE.
    * An online backup is taken before migrating a database that already
      has application tables. Fresh empty files skip the backup.
    * A file lock plus the sqlite write lock serializes concurrent callers.
    """
    db_path = get_db_path()
    with _migrate_lock(db_path):
        with get_db() as db:
            current = get_user_version(db)
            if current > SCHEMA_VERSION:
                raise SchemaVersionError(_schema_too_new_message(current))
            needs_backup = current < SCHEMA_VERSION and _has_user_tables(db)
        if needs_backup:
            _backup_before_migrate(current, SCHEMA_VERSION)
        with get_db() as db:
            db.execute("BEGIN IMMEDIATE")
            try:
                current = get_user_version(db)
                if current > SCHEMA_VERSION:
                    db.execute("ROLLBACK")
                    raise SchemaVersionError(_schema_too_new_message(current))
                if current < SCHEMA_VERSION:
                    for ver in range(current + 1, SCHEMA_VERSION + 1):
                        migrate = MIGRATIONS.get(ver)
                        if migrate is None:
                            raise SchemaVersionError(
                                f"No migration defined for schema version {ver}"
                            )
                        logger.info("Applying schema migration %s", ver)
                        migrate(db)
                    db.execute(f"PRAGMA user_version = {int(SCHEMA_VERSION)}")
                db.commit()
            except SchemaVersionError:
                raise
            except Exception:
                try:
                    db.rollback()
                except sqlite3.Error:
                    pass
                raise
        _seed_runtime_data()


def _backfill_partner_social_urls(db):
    """Copy leftover partners.social_url into the matching platform column.

    Imported here (not at module load) so database.py does not import
    partners at import time — partners already imports get_db from here.
    """
    from app.services.partners import SOCIAL_FIELDS, apply_social_fields

    rows = db.execute(
        "SELECT id, social_url, linkedin_url, x_url, instagram_url, facebook_url, youtube_url FROM partners"
    ).fetchall()
    changed = False
    for row in rows:
        partner = dict(row)
        if not partner.get("social_url"):
            continue
        if any(partner.get(field) for field in SOCIAL_FIELDS):
            continue
        applied = apply_social_fields(partner, {"social_url": partner["social_url"]})
        db.execute(
            """UPDATE partners
               SET social_url = ?, linkedin_url = ?, x_url = ?, instagram_url = ?,
                   facebook_url = ?, youtube_url = ?
               WHERE id = ?""",
            (
                applied["social_url"],
                applied["linkedin_url"],
                applied["x_url"],
                applied["instagram_url"],
                applied["facebook_url"],
                applied["youtube_url"],
                partner["id"],
            ),
        )
        changed = True
    return changed
