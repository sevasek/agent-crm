"""The cheap "has anything changed" check behind live refresh."""
import re

import pytest

from app import database
from app.database import change_stamp, get_db
from app.services import staleness

PAGES = ["/crm/pipeline", "/actions/calls"]


def _version(html):
    return re.search(r'data-live="([^"]+)"', html).group(1)


def _write(text="x"):
    with get_db() as conn:
        conn.execute("UPDATE pipeline_stages SET label = label || ?", (text,))
        conn.commit()


def test_every_commit_changes_the_stamp_and_reads_do_not(db):
    for other_connection_open in (False, True):
        with get_db() as conn:
            if other_connection_open:  # then the change stays in the write-ahead log
                conn.execute("SELECT * FROM deals").fetchall()
            else:
                conn.close()
            for _ in range(50):
                before = change_stamp()
                _write()
                after = change_stamp()
                assert after != before
                with get_db() as reader:
                    reader.execute("SELECT * FROM pipeline_stages").fetchall()
                assert change_stamp() == after


def test_a_checkpoint_during_the_stamp_still_changes_it(db, monkeypatch):
    """A checkpoint between the database read and the WAL read must not hide the commit."""
    holder = get_db()
    conn = holder.__enter__()
    conn.execute("SELECT * FROM deals").fetchall()
    closed = False
    try:
        before = change_stamp()
        _write()  # stays in the WAL while holder is open
        real = database._nonempty_file_mark

        def mark_then_checkpoint(path):
            nonlocal closed
            mark = real(path)
            if path == database.get_db_path() and not closed:
                closed = True
                holder.__exit__(None, None, None)  # last close checkpoints and drops the WAL
            return mark

        monkeypatch.setattr(database, "_nonempty_file_mark", mark_then_checkpoint)
        assert change_stamp() != before
    finally:
        if not closed:
            holder.__exit__(None, None, None)


def test_an_unstable_stamp_does_not_return_the_pre_commit_stamp(db, monkeypatch):
    """If the files never settle, a checkpoint on the last read must not restore the old stamp."""
    holder = get_db()
    conn = holder.__enter__()
    conn.execute("SELECT * FROM deals").fetchall()
    closed = False
    try:
        before = change_stamp()
        _write()  # stays in the WAL while holder is open
        real_marks = database._stamp_marks
        real_mark = database._nonempty_file_mark
        calls = {"n": 0}

        def marks():
            nonlocal closed
            calls["n"] += 1
            if calls["n"] <= database._STAMP_CONFIRM_READS:
                pair = real_marks()
                _write()  # keep the WAL changing so no pair is confirmed
                return pair

            def mark_then_checkpoint(path):
                nonlocal closed
                mark = real_mark(path)
                if path == database.get_db_path() and not closed:
                    closed = True
                    holder.__exit__(None, None, None)
                return mark

            monkeypatch.setattr(database, "_nonempty_file_mark", mark_then_checkpoint)
            return real_marks()

        monkeypatch.setattr(database, "_stamp_marks", marks)
        assert change_stamp() != before
    finally:
        if not closed:
            holder.__exit__(None, None, None)


@pytest.mark.parametrize("url", PAGES)
def test_an_unchanged_page_is_an_empty_204(logged_in_client, url):
    version = _version(logged_in_client.get(url).text)
    ask = {"HX-Request": "true", "X-Live-Version": version}
    same = logged_in_client.get(url, headers=ask)
    assert (same.status_code, same.content) == (204, b"")
    assert "set-cookie" not in same.headers  # a check never extends the session
    _write()
    changed = logged_in_client.get(url, headers=ask)
    assert changed.status_code == 200
    assert _version(changed.text) != version
    assert "set-cookie" not in changed.headers


def test_a_new_day_is_a_change(logged_in_client, monkeypatch):
    version = _version(logged_in_client.get("/crm/pipeline").text)
    from datetime import timedelta
    from app.routers import admin
    tomorrow = staleness.operator_today() + timedelta(days=1)
    monkeypatch.setattr(admin, "operator_today", lambda: tomorrow)
    assert logged_in_client.get("/crm/pipeline", headers={"X-Live-Version": version}).status_code == 200


def test_a_signed_out_check_gets_no_answer_about_changes(logged_in_client):
    version = _version(logged_in_client.get("/crm/pipeline").text)
    logged_in_client.cookies.clear()
    answer = logged_in_client.get(
        "/crm/pipeline", headers={"HX-Request": "true", "X-Live-Version": version}, follow_redirects=False)
    assert answer.status_code == 303
    assert answer.headers["location"] == "/auth/login"
