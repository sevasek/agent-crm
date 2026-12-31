"""SQLite online backup / restore helpers.

Use sqlite3.Connection.backup() rather than `cp` on a live WAL database.
Safe under writers; the image has no sqlite3 CLI, so this is the supported
path both on the host and inside the app container.

Backup files are created mode 0600 (and their directory 0700) so contact
PII is not world-readable.
"""
from __future__ import annotations

import argparse
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from contextlib import closing
from pathlib import Path


class BackupError(Exception):
    """Backup or restore failed (missing file, integrity_check, etc.)."""


def resolve_db_path(explicit: str | None = None) -> str:
    if explicit:
        return explicit
    env = os.getenv("CRM_DB_PATH")
    if env:
        return env
    url = os.getenv("DATABASE_URL", "sqlite:///./data/crm.db")
    if url.startswith("sqlite:///"):
        return url[len("sqlite:///"):]
    return url


def default_backup_dir(db_path: str) -> str:
    """Prefer ./backups next to the data dir, not inside the live DB dir.

    Writing snapshots into ./data keeps them in the Docker build context and
    next to the live file. BACKUP_DIR overrides.
    """
    env = os.getenv("BACKUP_DIR")
    if env:
        return env
    parent = Path(db_path).resolve().parent
    if parent.name == "data":
        return str(parent.parent / "backups")
    return str(parent / "backups")


def _secure_dir(path: str) -> None:
    os.makedirs(path, exist_ok=True)
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass


def online_backup(source_path: str, dest_path: str, *, timeout: float = 30.0) -> str:
    """Copy source_path to dest_path via the online backup API.

    Creates dest exclusively with mode 0600 and verifies PRAGMA integrity_check.
    Returns the absolute destination path.
    """
    source_path = os.path.abspath(source_path)
    dest_path = os.path.abspath(dest_path)
    if not os.path.isfile(source_path):
        raise BackupError(f"source database not found: {source_path}")
    if os.path.abspath(source_path) == dest_path:
        raise BackupError("source and destination are the same path")

    dest_dir = os.path.dirname(dest_path) or "."
    _secure_dir(dest_dir)

    sidecars = [dest_path + suffix for suffix in ("-wal", "-shm")]
    created = [dest_path, *(path for path in sidecars if not os.path.exists(path))]
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    try:
        fd = os.open(dest_path, flags, 0o600)
        os.close(fd)
    except FileExistsError as exc:
        raise BackupError(f"destination already exists: {dest_path}") from exc

    try:
        with closing(sqlite3.connect(source_path, timeout=timeout)) as src, \
                closing(sqlite3.connect(dest_path, timeout=timeout)) as dest:
            with dest:
                src.backup(dest)
            # The copy is marked as a WAL database like its source, and even a
            # read-only open of one leaves -wal and -shm files next to it.
            dest.execute("PRAGMA journal_mode=DELETE")

        try:
            os.chmod(dest_path, 0o600)
        except OSError:
            pass

        with closing(sqlite3.connect(f"file:{dest_path}?mode=ro", uri=True)) as check:
            try:
                result = check.execute("PRAGMA integrity_check").fetchone()[0]
            except sqlite3.Error as exc:
                result = exc
        if result != "ok":
            raise BackupError(f"integrity_check failed: {result}")
    except BaseException:
        _remove(*created)
        raise
    return dest_path


def backup_now(
    source_path: str | None = None,
    backup_dir: str | None = None,
    prefix: str = "crm",
) -> str:
    source = resolve_db_path(source_path)
    dest_dir = backup_dir or default_backup_dir(source)
    stamp = time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime())
    dest = os.path.join(dest_dir, f"{prefix}-{stamp}.db")
    return online_backup(source, dest)


def prune_backups(
    backup_dir: str,
    keep_days: int = 14,
    prefixes: tuple[str, ...] = ("crm-", "pre-migrate-"),
) -> list[str]:
    """Delete backup files older than keep_days. Returns removed paths.

    Also deletes -wal and -shm files whose backup is gone; older versions left them.
    """
    if keep_days < 0:
        return []
    if not os.path.isdir(backup_dir):
        return []
    cutoff = time.time() - (keep_days * 86400)
    removed: list[str] = []
    for name in sorted(os.listdir(backup_dir)):  # x.db comes before x.db-shm and x.db-wal
        db = name.removesuffix("-wal").removesuffix("-shm")
        if not db.endswith(".db"):
            continue
        if not any(name.startswith(p) for p in prefixes):
            continue
        path = os.path.join(backup_dir, name)
        try:
            if name != db:
                expired = not os.path.exists(os.path.join(backup_dir, db))
            else:
                expired = os.path.isfile(path) and os.path.getmtime(path) < cutoff
            if expired:
                os.remove(path)
                removed.append(path)
        except OSError:
            continue
    return removed


def assert_sqlite_snapshot(path: str) -> None:
    """Refuse a non-sqlite or corrupt file before it can replace a live DB."""
    if not os.path.isfile(path):
        raise BackupError(f"snapshot not found: {path}")
    with open(path, "rb") as fh:
        header = fh.read(16)
    if header != b"SQLite format 3\x00":
        raise BackupError(f"snapshot is not a sqlite database: {path}")
    check = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        result = check.execute("PRAGMA integrity_check").fetchone()[0]
    except sqlite3.Error as exc:
        raise BackupError(f"snapshot integrity_check failed: {exc}") from exc
    finally:
        check.close()
    if result != "ok":
        raise BackupError(f"snapshot integrity_check failed: {result}")


def _copy_aside(db_path: str) -> str:
    """Safety copy of the database a restore is about to replace.

    The files are copied as they are, and SQLite never opens that copy or the
    original: opening can change or drop a WAL. If the copy fails, this raises.
    Then a scratch copy is made into one file, WAL included, which replaces the
    copied files. A damaged database can't be, so there the copied files stay.
    """
    stamp = time.strftime("%Y-%m-%dT%H%M%SZ", time.gmtime())
    aside = f"{db_path}.pre-restore-{stamp}.db"
    if os.path.exists(aside) or os.path.exists(aside + "-wal"):
        raise BackupError(f"destination already exists: {aside}")
    try:
        for suffix in ("", "-wal"):
            if os.path.exists(db_path + suffix):
                shutil.copy2(db_path + suffix, aside + suffix)
                os.chmod(aside + suffix, 0o600)
    except OSError as exc:
        _remove(aside, aside + "-wal")
        raise BackupError(f"could not copy the current database aside: {exc}") from exc
    if not os.path.exists(aside) or not os.path.getsize(aside):
        return aside
    try:
        with tempfile.TemporaryDirectory(prefix=".restore-", dir=os.path.dirname(aside)) as scratch:
            copy = os.path.join(scratch, "copy.db")
            for suffix in ("", "-wal"):
                if os.path.exists(aside + suffix):
                    shutil.copy2(aside + suffix, copy + suffix)
            os.replace(online_backup(copy, os.path.join(scratch, "whole.db")), aside)
        _remove(aside + "-wal")
    except (BackupError, sqlite3.Error, OSError) as exc:
        print(f"the current database could not be read ({exc}); its files are kept as they are: {aside}*",
              file=sys.stderr)
    return aside


def _remove(*paths: str) -> None:
    for path in paths:
        try:
            os.remove(path)
        except OSError:
            pass


def _give_to_owner_of(directory: str, *paths: str) -> None:
    """Run with sudo, new files would be root's, and the app could not open them."""
    owner = os.stat(directory)
    for path in paths:
        try:
            os.chown(path, owner.st_uid, owner.st_gid, follow_symlinks=False)
        except OSError:
            pass  # not root, or no such file


def restore_snapshot(snapshot_path: str, dest_path: str) -> str:
    """Replace dest_path with snapshot_path and drop WAL/SHM sidecars.

    Callers must stop writers (compose down) first. A leftover WAL next to
    dest would replay against the restored file and corrupt it.

    The snapshot is checked (sqlite header + PRAGMA integrity_check) before
    dest is touched. If dest already exists it is copied aside as
    dest.pre-restore-<stamp>.db, with what is still in its WAL, so a bad
    restore is not the only copy. If that copy fails, nothing is restored.
    """
    snapshot_path = os.path.abspath(snapshot_path)
    dest_path = os.path.abspath(dest_path)
    assert_sqlite_snapshot(snapshot_path)

    dest_dir = os.path.dirname(dest_path) or "."
    os.makedirs(dest_dir, exist_ok=True)
    if os.path.exists(dest_path) or os.path.exists(dest_path + "-wal"):
        aside = _copy_aside(dest_path)
        _give_to_owner_of(dest_dir, aside, aside + "-wal")

    tmp = dest_path + ".restore-tmp"
    try:
        shutil.copy2(snapshot_path, tmp)
        os.chmod(tmp, 0o600)
        _give_to_owner_of(dest_dir, tmp)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(dest_path + suffix):
                os.remove(dest_path + suffix)
        os.replace(tmp, dest_path)
        os.chmod(dest_path, 0o600)
    except OSError as exc:
        raise BackupError(f"could not put the snapshot in place: {exc}") from exc
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    for suffix in ("-wal", "-shm"):
        sidecar = dest_path + suffix
        if os.path.exists(sidecar):
            os.remove(sidecar)
    return dest_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite online backup / restore")
    parser.add_argument("--source", help="Live database path")
    parser.add_argument("--dest", help="Exact backup destination path")
    parser.add_argument("--dest-dir", help="Directory for timestamped backups")
    parser.add_argument("--prefix", default="crm")
    parser.add_argument("--keep-days", type=int, default=int(os.getenv("BACKUP_KEEP_DAYS", "14")))
    parser.add_argument("--restore", help="Snapshot path to restore")
    parser.add_argument("--restore-dest", help="Live DB path to restore into")
    args = parser.parse_args(argv)

    if args.restore:
        dest = args.restore_dest or resolve_db_path(args.source)
        print(restore_snapshot(args.restore, dest))
        return 0

    source = resolve_db_path(args.source)
    if args.dest:
        print(online_backup(source, args.dest))
    else:
        print(backup_now(source, args.dest_dir, prefix=args.prefix))

    dest_dir = args.dest_dir or (os.path.dirname(args.dest) if args.dest else default_backup_dir(source))
    for path in prune_backups(dest_dir, keep_days=args.keep_days):
        print(f"pruned {path}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except BackupError as exc:
        print(f"backup error: {exc}", file=sys.stderr)
        raise SystemExit(1)
