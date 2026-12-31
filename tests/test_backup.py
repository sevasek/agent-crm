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


@pytest.fixture(autouse=True)
def fake_docker(tmp_path_factory, monkeypatch):
    """No test here may reach the real docker: restore.sh runs `compose down`."""
    fake = tmp_path_factory.mktemp("fake-docker") / "docker"
    fake.write_text("#!/bin/sh\nexit 1\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake.parent}:{os.environ['PATH']}")
    for name in ("COMPOSE_PROJECT_NAME", "CRM_ENV_FILE", "BACKUP_DEST", "BACKUP_REMOTE_CMD",
                 "BACKUP_RCLONE_DEST", "BACKUP_S3_URI"):
        monkeypatch.delenv(name, raising=False)
    return fake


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


def test_a_backup_of_a_wal_database_is_one_file(tmp_path):
    src, dest = tmp_path / "live.db", tmp_path / "backups/crm-1.db"
    _make_db(src, rows=2)
    _kill_with_a_row_in_the_wal(src)
    online_backup(str(src), str(dest))
    assert [p.name for p in dest.parent.iterdir()] == ["crm-1.db"]
    assert _count(dest) == 3  # with the row that was only in the WAL


@pytest.mark.parametrize("damage", ["header", "page"])
def test_a_failed_backup_leaves_no_files(tmp_path, damage):
    src, dest = tmp_path / "live.db", tmp_path / "backups/crm-1.db"
    _make_db(src, rows=500)
    _kill_with_a_row_in_the_wal(src)
    data = bytearray(src.read_bytes())
    if damage == "header":
        data[44:48] = b"\x00\x00\x00\x09"
    else:
        data[4096:8192] = b"\xff" * 4096
    src.write_bytes(data)
    with pytest.raises((BackupError, sqlite3.Error)):
        online_backup(str(src), str(dest))
    assert list(dest.parent.iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_a_source_that_cannot_be_read_leaves_no_files(tmp_path):
    src, dest = tmp_path / "live.db", tmp_path / "backups/crm-1.db"
    _make_db(src)
    src.chmod(0)
    with pytest.raises(sqlite3.Error):
        online_backup(str(src), str(dest))
    assert list(dest.parent.iterdir()) == []
    dest.write_bytes(b"an earlier backup")
    with pytest.raises(BackupError, match="already exists"):
        online_backup(str(src), str(dest))
    assert dest.read_bytes() == b"an earlier backup"


def test_prune_removes_sidecars_without_their_backup(tmp_path):
    for name, old in {"crm-old.db": True, "crm-old.db-wal": False, "crm-old.db-shm": False,
                      "crm-new.db": False, "crm-new.db-wal": True,
                      "crm-gone.db-wal": False, "pre-migrate-gone.db-shm": False,
                      "other.db-wal": True}.items():
        (tmp_path / name).write_bytes(b"x")
        if old:
            os.utime(tmp_path / name, (0, 0))
    prune_backups(str(tmp_path), keep_days=14)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["crm-new.db", "crm-new.db-wal", "other.db-wal"]


@pytest.fixture
def container(tmp_path, fake_docker):
    """A fake docker whose one-off container runs its Python here, in tmp_path/app."""
    data = tmp_path / "app/data"
    data.mkdir(parents=True)
    _make_db(data / "crm.db", rows=6)
    fake_docker.write_text(f"""#!/bin/bash
echo "$*" >> "{tmp_path}/docker.log"
case " $* " in
  *" ps --status running "*) echo app ;;
  *" ps -q app "*) echo container-id ;;
  " inspect "*) echo "{data}" ;;
  *" exec "*) echo "$(id -u):$(id -g)" ;;
  *" run "*)
    while [[ $1 != python ]]; do shift; done
    shift
    [[ -z ${{FAIL_RUN:-}} ]] || {{ echo cut-off; exit "$FAIL_RUN"; }}
    [[ $* != *"--dest /app/backups/"* ]] || exit 0  # a directory this test can't see
    [[ -z ${{RIVAL:-}} ]] || echo "of another run" > "$RIVAL"
    cd "{tmp_path}/app" && PYTHONPATH="{REPO_ROOT}:${{PYTHONPATH:-}}" exec "{sys.executable}" "$@" ;;
esac
""")

    def run(backups, **env):
        return subprocess.run(
            ["bash", str(REPO_ROOT / "scripts/backup.sh")], capture_output=True, text=True,
            env={**os.environ, "CRM_DB_PATH": str(tmp_path / "unreadable/crm.db"),
                 "BACKUP_DIR": str(backups), "BACKUP_DEST": str(backups / "crm-test.db"), **env})
    return run


def test_backup_sh_through_docker(tmp_path, container):
    backups = tmp_path / "backups"
    backups.mkdir()
    (backups / "crm-old.db").write_bytes(b"x")
    os.utime(backups / "crm-old.db", (0, 0))
    done = container(backups, BACKUP_REMOTE_CMD=f"cp {{}} {tmp_path}/off-host.db")
    assert done.returncode == 0, done.stderr
    assert [p.name for p in backups.iterdir()] == ["crm-test.db"]
    assert (backups / "crm-test.db").stat().st_mode & 0o777 == 0o600
    assert _count(backups / "crm-test.db") == _count(tmp_path / "off-host.db") == 6
    # A second run must not replace it.
    before = (backups / "crm-test.db").read_bytes()
    assert container(backups).returncode != 0
    assert (backups / "crm-test.db").read_bytes() == before


@pytest.mark.skipif(os.geteuid() == 0, reason="root can read any file")
def test_backup_sh_through_docker_when_the_database_is_visible_but_unreadable(tmp_path, container):
    """The data directory is 0755 and crm.db is 0600, so Python on the host tries first."""
    seen = tmp_path / "seen.db"
    _make_db(seen)
    seen.chmod(0)
    done = container(tmp_path / "backups", CRM_DB_PATH=str(seen))
    assert done.returncode == 0, done.stderr
    assert _count(tmp_path / "backups/crm-test.db") == 6


def test_backup_sh_through_docker_removes_what_a_killed_run_left(tmp_path, container):
    data = tmp_path / "app/data"
    outside = tmp_path / "outside"
    for folder in (data / ".backup-old", data / ".backup-new", data / "other-old", outside):
        folder.mkdir()
        (folder / "copy.db").write_bytes(b"x")
    (data / ".backup-old/link").symlink_to(outside)
    (data / ".backup-link").symlink_to(outside)
    (data / ".backup-file").write_bytes(b"x")
    for old in (".backup-old", "other-old", ".backup-link", ".backup-file"):
        os.utime(data / old, (0, 0), follow_symlinks=False)
    os.utime(outside, (0, 0))
    done = container(tmp_path / "backups")
    assert done.returncode == 0, done.stderr
    assert sorted(p.name for p in data.iterdir()) == [
        ".backup-file", ".backup-link", ".backup-new", "crm.db", "other-old"]
    assert (outside / "copy.db").exists()


def test_backup_sh_through_docker_keeps_a_snapshot_another_run_wrote_meanwhile(tmp_path, container):
    dest = tmp_path / "backups/crm-test.db"
    done = container(dest.parent, RIVAL=str(dest))
    assert done.returncode != 0
    assert "Already exists" in done.stderr and "Wrote" not in done.stderr
    assert dest.read_text() == "of another run\n"
    assert list(dest.parent.iterdir()) == [dest]


def test_backup_sh_through_docker_when_another_run_removes_the_leftover_first(tmp_path, container):
    leftover = tmp_path / "app/data/.backup-old"
    leftover.mkdir()
    (tmp_path / "sitecustomize.py").write_text("""
import os
scandir = os.scandir
def listed_then_gone(path="."):
    entries = scandir(path)
    if path == "data":
        entries = list(entries)
        os.rmdir("data/.backup-old")
    return entries
os.scandir = listed_then_gone
""")
    done = container(tmp_path / "backups", PYTHONPATH=str(tmp_path))
    assert done.returncode == 0, done.stderr
    assert not leftover.exists()
    assert _count(tmp_path / "backups/crm-test.db") == 6


@pytest.mark.parametrize("code", ["0", "1"])
def test_backup_sh_through_docker_reports_a_failed_or_cut_off_copy(tmp_path, container, code):
    done = container(tmp_path / "backups", FAIL_RUN=code)
    assert done.returncode != 0 and "Wrote" not in done.stderr
    assert list((tmp_path / "backups").iterdir()) == []


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write to any directory")
def test_backup_sh_where_only_the_container_can_write(tmp_path, container):
    """As in production: ./backups is the container user's, mode 0700."""
    backups = tmp_path / "backups"
    backups.mkdir()
    # Not chmod: backup.sh makes a directory of its own 0700 again.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/chmod").write_text("#!/bin/sh\n")
    (tmp_path / "bin/chmod").chmod(0o755)
    path = f"{tmp_path / 'bin'}:{os.environ['PATH']}"
    backups.chmod(0)
    try:
        done = container(backups, PATH=path)
        assert done.returncode == 0, done.stderr
        assert f"-v {backups}:/app/backups" in (tmp_path / "docker.log").read_text()
        # The hook can't read the snapshot, so this must not look like success.
        done = container(backups, PATH=path, BACKUP_REMOTE_CMD="true")
        assert done.returncode == 1
        assert "NOT copied off-host" in done.stderr and "finished" not in done.stderr
        assert container(backups, PATH=path, FAIL_RUN="1").returncode != 0
    finally:
        backups.chmod(0o700)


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
    (tmp_path / "probe").touch()
    probe = 'chown 1000:1000 "$1" && chown 0:0 "$1"'
    if not shutil.which("unshare") or subprocess.run(
            [*userns, "sh", "-c", probe, "-", str(tmp_path / "probe")], capture_output=True).returncode:
        pytest.skip("no user namespaces with subordinate ids")
    data, snap = tmp_path / "data", tmp_path / "snap.db"
    data.mkdir()
    _make_db(snap, rows=2)
    if live_exists:
        _make_db(data / "live.db", rows=1)
        _kill_with_a_row_in_the_wal(data / "live.db")
    (tmp_path / "bin").mkdir()
    if not python:
        (tmp_path / "bin/python3").write_text("#!/bin/sh\nexit 1\n")
        (tmp_path / "bin/python3").chmod(0o755)
    script = """
trap 'chown -R 0:0 "$1"' EXIT  # or pytest could not delete it
chown 1000:1000 "$1"  # what is in it stays root's, as an earlier restore with sudo could leave it
bash "$2" --yes --no-start "$3" "$1/live.db" >&2 && stat -c %u:%g:%a "$1"/live.db*
"""
    done = subprocess.run(
        [*userns, "bash", "-c", script, "-", str(data), str(REPO_ROOT / "scripts/restore.sh"), str(snap)],
        env={**os.environ, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}"},
        capture_output=True, text=True)
    files = done.stdout.split()  # the database and its .pre-restore-* copy, which is two files without Python
    assert files == ["1000:1000:600"] * (1 if not live_exists else 2 if python else 3), done.stderr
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
