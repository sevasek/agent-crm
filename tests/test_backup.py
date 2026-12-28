"""Hermetic backup / restore tests — no Docker, no cloud credentials."""
import errno
import os
import shutil
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from app.backup import (
    BackupError,
    backup_now,
    default_backup_dir,
    online_backup,
    prune_backups,
    restore_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_db(path: Path, rows: int = 3) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE partners (id INTEGER PRIMARY KEY, name TEXT)")
    conn.executemany(
        "INSERT INTO partners (name) VALUES (?)",
        [(f"row-{i}",) for i in range(rows)],
    )
    conn.commit()
    conn.close()


def _count(path: Path, table: str = "partners") -> int:
    conn = sqlite3.connect(path)
    n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
    conn.close()
    return n


def test_online_backup_roundtrip_row_counts(tmp_path):
    src = tmp_path / "live.db"
    _make_db(src, rows=7)
    dest = tmp_path / "backups" / "snap.db"
    online_backup(str(src), str(dest))
    assert dest.is_file()
    assert dest.stat().st_mode & 0o777 == 0o600
    assert _count(dest) == 7

    restored = tmp_path / "scratch" / "crm.db"
    # leftover WAL would be the documented failure mode
    restored.parent.mkdir()
    restored.write_bytes(b"stale")
    (tmp_path / "scratch" / "crm.db-wal").write_text("wal")
    (tmp_path / "scratch" / "crm.db-shm").write_text("shm")
    restore_snapshot(str(dest), str(restored))
    assert _count(restored) == 7
    assert not (tmp_path / "scratch" / "crm.db-wal").exists()
    assert not (tmp_path / "scratch" / "crm.db-shm").exists()
    assert restored.stat().st_mode & 0o777 == 0o600
    asides = list((tmp_path / "scratch").glob("crm.db.pre-restore-*.db"))
    assert len(asides) == 1
    assert asides[0].read_bytes() == b"stale"


def test_online_backup_rejects_missing_source(tmp_path):
    with pytest.raises(BackupError, match="not found"):
        online_backup(str(tmp_path / "missing.db"), str(tmp_path / "out.db"))


def test_online_backup_integrity_check_ok(tmp_path):
    src = tmp_path / "live.db"
    _make_db(src, rows=1)
    dest = tmp_path / "ok.db"
    online_backup(str(src), str(dest))
    conn = sqlite3.connect(dest)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    conn.close()


def test_default_backup_dir_avoids_live_data_dir(tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    db = data / "crm.db"
    db.write_bytes(b"")
    assert default_backup_dir(str(db)) == str(tmp_path / "backups")


def test_backup_now_and_prune(tmp_path, monkeypatch):
    src = tmp_path / "data" / "crm.db"
    src.parent.mkdir()
    _make_db(src, rows=2)
    monkeypatch.delenv("BACKUP_DIR", raising=False)
    dest = backup_now(str(src), backup_dir=str(tmp_path / "backups"))
    assert Path(dest).is_file()
    # Force the file to look old and prune it
    old = Path(dest)
    os.utime(old, (0, 0))
    removed = prune_backups(str(tmp_path / "backups"), keep_days=14)
    assert old in map(Path, removed) or str(old) in removed
    assert not old.exists()


def test_backup_sh_local_python(tmp_path):
    src = tmp_path / "crm.db"
    _make_db(src, rows=5)
    backups = tmp_path / "backups"
    env = {
        **os.environ,
        "CRM_DB_PATH": str(src),
        "BACKUP_DIR": str(backups),
        "BACKUP_KEEP_DAYS": "14",
        "BACKUP_DEST": str(backups / "crm-test.db"),
    }
    env.pop("BACKUP_REMOTE_CMD", None)
    env.pop("BACKUP_RCLONE_DEST", None)
    env.pop("BACKUP_S3_URI", None)
    proc = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts" / "backup.sh")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    dest = backups / "crm-test.db"
    assert dest.is_file()
    assert dest.stat().st_mode & stat.S_IRWXU == stat.S_IRUSR | stat.S_IWUSR
    assert dest.stat().st_mode & (stat.S_IRWXG | stat.S_IRWXO) == 0
    assert _count(dest) == 5


def test_restore_sh_no_docker(tmp_path):
    src = tmp_path / "live.db"
    _make_db(src, rows=4)
    snap = tmp_path / "snap.db"
    online_backup(str(src), str(snap))
    dest = tmp_path / "restored.db"
    dest.write_bytes(b"old")
    (tmp_path / "restored.db-wal").write_text("wal")
    env = {**os.environ, "CRM_DB_PATH": str(dest)}
    proc = subprocess.run(
        [
            "bash",
            str(REPO_ROOT / "scripts" / "restore.sh"),
            "--yes",
            "--no-start",
            str(snap),
            str(dest),
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _count(dest) == 4
    assert not (tmp_path / "restored.db-wal").exists()


def _kill_with_a_row_in_the_wal(path: Path) -> None:
    """Commit a row and die without the checkpoint a clean close does."""
    subprocess.run([sys.executable, "-c", """
import os, sqlite3, sys
db = sqlite3.connect(sys.argv[1])
db.execute("PRAGMA journal_mode=WAL")
db.execute("INSERT INTO partners (name) VALUES ('recent')")
db.commit()
os._exit(0)
""", str(path)], check=True)
    assert Path(f"{path}-wal").stat().st_size


@pytest.mark.parametrize("how", ["function", "restore.sh", "restore.sh without python"])
def test_safety_copy_has_what_was_still_in_the_wal(tmp_path, how):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make_db(live, rows=2)
    online_backup(str(live), str(snap))
    _kill_with_a_row_in_the_wal(live)
    if how == "function":
        restore_snapshot(str(snap), str(live))
    else:
        env = dict(os.environ)
        if how.endswith("without python"):
            fake = tmp_path / "bin"
            fake.mkdir()
            (fake / "python3").write_text("#!/bin/sh\nexit 1\n")
            (fake / "python3").chmod(0o755)
            env["PATH"] = f"{fake}:{env['PATH']}"
        subprocess.run(["bash", str(REPO_ROOT / "scripts/restore.sh"), "--yes", "--no-start",
                        str(snap), str(live)], check=True, env=env)
    names = sorted(p.name for p in tmp_path.glob("live.db*")) + list(tmp_path.glob(".*"))
    if how.endswith("without python"):
        assert names.pop().endswith(".db-wal")  # no SQLite here to make it one file
    assert len(names) == 2, names
    assert _count(live) == 2
    [aside] = tmp_path.glob("live.db.pre-restore-*.db")
    assert aside.stat().st_mode & 0o777 == 0o600
    assert _count(aside) == 3


def test_restore_stops_when_the_safety_copy_fails(tmp_path, monkeypatch):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make_db(live, rows=2)
    online_backup(str(live), str(snap))
    _kill_with_a_row_in_the_wal(live)

    def disk_full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")
    copy2 = shutil.copy2
    monkeypatch.setattr("app.backup.shutil.copy2", disk_full)
    with pytest.raises(BackupError, match="No space left"):
        restore_snapshot(str(snap), str(live))
    # The same when only the snapshot does not fit.
    monkeypatch.setattr("app.backup.shutil.copy2",
                        lambda src, dst: disk_full() if dst.endswith(".restore-tmp") else copy2(src, dst))
    with pytest.raises(BackupError, match="No space left"):
        restore_snapshot(str(snap), str(live))
    assert _count(live) == 3


def test_restore_without_python_never_overwrites_a_safety_copy(tmp_path):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make_db(live, rows=2)
    _make_db(snap, rows=1)
    (tmp_path / "bin").mkdir()
    for name, body in {"python3": "exit 1", "date": "echo same-second"}.items():
        (tmp_path / "bin" / name).write_text(f"#!/bin/sh\n{body}\n")
        (tmp_path / "bin" / name).chmod(0o755)
    run = ["bash", str(REPO_ROOT / "scripts/restore.sh"), "--yes", "--no-start", str(snap), str(live)]
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"}
    assert [subprocess.run(run, env=env).returncode for _ in range(2)] == [0, 1]
    assert _count(tmp_path / "live.db.pre-restore-same-second.db") == 2


@pytest.mark.parametrize("live_exists", [True, False])
@pytest.mark.parametrize("python", [True, False])
def test_restore_as_root_leaves_the_database_to_its_owner(tmp_path, python, live_exists):
    """In a user namespace, where this test can be root and own files as someone else."""
    userns = ["unshare", "--map-auto", "--map-root-user"]
    if not shutil.which("unshare") or subprocess.run([*userns, "true"], capture_output=True).returncode:
        pytest.skip("no user namespaces with subordinate ids")
    data, snap = tmp_path / "data", tmp_path / "snap.db"
    data.mkdir()
    _make_db(snap, rows=2)
    if live_exists:
        _make_db(data / "live.db", rows=1)
    (tmp_path / "bin").mkdir()
    if not python:
        (tmp_path / "bin/python3").write_text("#!/bin/sh\nexit 1\n")
        (tmp_path / "bin/python3").chmod(0o755)
    script = """
trap 'chown -R 0:0 "$1"' EXIT  # or pytest could not delete it
chown -R 1000:1000 "$1"
bash "$2" --yes --no-start "$3" "$1/live.db" >&2 && stat -c %u:%g:%a "$1/live.db"
"""
    done = subprocess.run(
        [*userns, "bash", "-c", script, "-", str(data), str(REPO_ROOT / "scripts/restore.sh"), str(snap)],
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True, text=True)
    assert done.stdout.strip() == "1000:1000:600", done.stderr
    assert _count(data / "live.db") == 2


def test_restore_without_python_refuses_a_file_that_is_no_database(tmp_path):
    live, junk = tmp_path / "live.db", tmp_path / "junk.db"
    _make_db(live, rows=2)
    junk.write_text("not a database")
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/python3").write_text("#!/bin/sh\nexit 1\n")
    (tmp_path / "bin/python3").chmod(0o755)
    done = subprocess.run(
        ["bash", str(REPO_ROOT / "scripts/restore.sh"), "--yes", "--no-start", str(junk), str(live)],
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"})
    assert done.returncode == 1
    assert _count(live) == 2


@pytest.mark.parametrize("offset, junk", [
    (4096, b"\xff" * 4096),          # a page: "malformed"
    (44, b"\x00\x00\x00\x09"),      # the header: "unsupported file format"
])
def test_restore_replaces_a_corrupt_database_and_keeps_its_files(tmp_path, offset, junk):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make_db(live, rows=500)
    online_backup(str(live), str(snap))
    _kill_with_a_row_in_the_wal(live)
    wal = Path(f"{live}-wal").read_bytes()
    damaged = bytearray(live.read_bytes())
    damaged[offset:offset + len(junk)] = junk
    live.write_bytes(damaged)
    restore_snapshot(str(snap), str(live))
    assert _count(live) == 500
    aside, aside_wal = sorted(tmp_path.glob("live.db.pre-restore-*"))
    assert aside.read_bytes() == damaged and aside_wal.read_bytes() == wal


@pytest.mark.parametrize("main_file", ["empty", "missing"])
def test_restore_keeps_a_wal_whose_database_is_gone(tmp_path, main_file):
    live, snap = tmp_path / "live.db", tmp_path / "snap.db"
    _make_db(live, rows=2)
    online_backup(str(live), str(snap))
    _kill_with_a_row_in_the_wal(live)
    wal = Path(f"{live}-wal").read_bytes()
    live.write_bytes(b"") if main_file == "empty" else live.unlink()
    restore_snapshot(str(snap), str(live))
    assert _count(live) == 2
    [aside] = tmp_path.glob("live.db.pre-restore-*-wal")
    assert aside.read_bytes() == wal


def test_restore_refuses_non_sqlite(tmp_path):
    dest = tmp_path / "live.db"
    _make_db(dest, rows=2)
    junk = tmp_path / "not-sqlite.db"
    junk.write_bytes(b"this is not a database")
    with pytest.raises(BackupError, match="not a sqlite database"):
        restore_snapshot(str(junk), str(dest))
    assert _count(dest) == 2


def test_restore_refuses_corrupt_sqlite(tmp_path):
    dest = tmp_path / "live.db"
    _make_db(dest, rows=2)
    snap = tmp_path / "corrupt.db"
    _make_db(snap, rows=1)
    # Keep the sqlite magic, truncate the first page so integrity_check fails.
    snap.write_bytes(snap.read_bytes()[:64])
    with pytest.raises(BackupError, match="integrity_check"):
        restore_snapshot(str(snap), str(dest))
    assert _count(dest) == 2


def test_prune_includes_pre_migrate_prefix(tmp_path):
    backups = tmp_path / "backups"
    backups.mkdir()
    old = backups / "pre-migrate-v0-to-v1-old.db"
    old.write_bytes(b"x")
    os.utime(old, (0, 0))
    removed = prune_backups(str(backups), keep_days=14)
    assert str(old) in removed
    assert not old.exists()


def test_python_m_backup_cli(tmp_path):
    src = tmp_path / "live.db"
    _make_db(src, rows=3)
    dest = tmp_path / "cli.db"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "app.backup",
            "--source",
            str(src),
            "--dest",
            str(dest),
            "--keep-days",
            "14",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert _count(dest) == 3
