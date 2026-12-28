"""Who did what: the user, an API key ("agent") or the system, on every activity."""
import asyncio
import re
import threading
from html import unescape
from pathlib import Path

import httpx
import pytest

from app.database import get_db
from app.services import activities, actor, stage_automations
from app.services.activities import (
    list_activities_for_deal, list_activities_for_partner, list_recent_activities, log_activity,
)
from app.services.api_keys import create_api_key, delete_api_key
from app.services.auth import create_user, generate_csrf_token
from app.services.catalog import create_service
from app.services.deals import create_deal
from app.services.lead_records import create_lead
from app.services.partners import create_partner
from app.services.staleness import run_staleness_gate


@pytest.fixture()
def web(logged_in_client):
    """POST a form as the signed-in user."""
    def post(path, **data):
        token = generate_csrf_token(logged_in_client.cookies.get("session"))
        resp = logged_in_client.post(path, data={"csrf_token": token, **data}, follow_redirects=False)
        assert resp.status_code in (200, 303), resp.text
        return resp
    post.client = logged_in_client
    return post


def _user_id():
    with get_db() as db:
        return db.execute("SELECT id FROM users WHERE email = 'test@example.com'").fetchone()[0]


@pytest.fixture()
def agent(web):
    """Call /api/v1 with a key labelled "Claude". Its cookies are the user's: the key must win."""
    key, plaintext = create_api_key(_user_id(), "Claude", "admin")

    def call(method, path, **body):
        resp = web.client.request(method, "/api/v1" + path, json=body, headers={"X-API-Key": plaintext})
        assert resp.status_code < 300, resp.text
        return resp.json()
    call.key = key
    return call


@pytest.fixture()
def deal(db):
    return create_deal(create_partner("Jane Doe"), create_service("Consulting", "consulting"))


def _authors(deal_id):
    """[(text, type, name, set off by)], oldest first."""
    return [(a["body"], a["actor_type"], a["actor_name"], a["set_off_by"])
            for a in reversed(list_activities_for_deal(deal_id))]


def _page(client, path):
    html = client.get(path).text
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", html.split("<main")[1])))


def test_only_one_place_inserts_activities():
    """A second INSERT would write entries with no author."""
    found = []
    for folder in ("app", "scripts"):
        for path in Path(folder).rglob("*.py"):
            found += [str(path)] * len(re.findall(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+activities\b", path.read_text(), re.I))
    assert found == ["app/services/activities.py"]


def test_web_app_records_the_user(web, deal):
    before = len(_authors(deal))
    partner_id = list_activities_for_deal(deal)[0]["partner_id"]
    web(f"/crm/deals/{deal}/stage", stage="contacted")
    web(f"/actions/deals/{deal}/call-outcome", outcome="won", note="yes", confirm="won")
    web(f"/contacts/partners/{partner_id}/activities", type="note", body="hello")
    new = list_activities_for_partner(partner_id)[:-before]
    assert len(new) == 4  # stage, call, stage, note
    assert {(a["actor_type"], a["actor_id"], a["actor_name"], a["set_off_by"]) for a in new} == {
        ("user", _user_id(), "Test User", None)}


def test_api_records_the_key_on_direct_and_indirect_entries(agent, deal):
    before = len(_authors(deal))
    create_service("Training", "training")
    agent("POST", "/activities", deal_id=deal, body="Left a voicemail", type="call")
    agent("PATCH", f"/deals/{deal}", service_slug="training")
    agent("PUT", f"/deals/{deal}/stage", stage="contacted")
    agent("POST", f"/deals/{deal}/lost", lost_reason="Not a fit")
    agent("POST", f"/deals/{deal}/restore")
    new = _authors(deal)[before:]
    assert [row[0].split(":")[0] for row in new] == [
        "Left a voicemail", "Service changed", "Stage changed", "Marked lost", "Restored from lost"]
    assert {row[1:] for row in new} == {("agent", "Claude", None)}


def test_lead_ingest_convert_and_merge_record_the_key(agent):
    create_service("Consulting", "consulting")
    result = agent("POST", "/leads", leads=[
        {"company_name": "Acme", "email": "a@acme.example", "actor": "system", "actor_name": "Mallory"},
        {"company_name": "Other", "email": "b@other.example"}])["results"]
    target, source = (r["deal_id"] for r in result)
    agent("POST", f"/leads/{target}/merge", source_ids=[source])
    agent("POST", f"/leads/{target}/convert", service_slug="consulting")
    rows = _authors(target) + _authors(source)
    assert any("Merged leads" in r[0] for r in rows) and any("turned into a deal" in r[0] for r in rows)
    assert {row[1:] for row in rows} == {("agent", "Claude", None)}


def test_automation_is_the_system_and_names_who_set_it_off(web, agent, deal):
    child = create_service("Training", "training")
    _automation, error = stage_automations.create_automation(
        "Kickoff", "won", actions=[
            {"type": "delegated_task", "title": "Kick off", "owner": "agent"},
            {"type": "spawn_child_deals", "service_ids": [child]}])
    assert not error, error
    agent("PUT", f"/deals/{deal}/stage", stage="won")
    stage, task = _authors(deal)[-2:]
    assert stage[1:] == ("agent", "Claude", None)
    assert task[0].startswith("Delegated task created") and task[1:] == ("system", None, "Claude")
    opened = list_recent_activities(limit=1)[0]
    assert opened["deal_id"] != deal and opened["actor_type"] == "system" and opened["set_off_by"] == "Claude"
    # The request goes on as the key once the automation is done.
    agent("POST", "/activities", deal_id=deal, body="after")
    assert _authors(deal)[-1] == ("after", "agent", "Claude", None)
    web(f"/crm/deals/{deal}/stage", stage="contacted")
    with get_db() as conn:
        conn.execute("UPDATE delegated_tasks SET status = 'done'")
        conn.commit()
    web(f"/crm/deals/{deal}/stage", stage="won", confirm="won")
    assert _authors(deal)[-1][1:] == ("system", None, "Test User")
    assert "System, set off by Test User" in _page(web.client, f"/crm/deals/{deal}/edit")


def test_webhook_result_is_the_system(agent, deal, monkeypatch):
    monkeypatch.setattr("app.services.deals.notify_deal_won", lambda *a, **k: ("sent", "ok"))
    monkeypatch.setattr("app.services.nurture.enroll_partner_in_nurture", lambda *a, **k: ("failed", "no"))
    agent("PUT", f"/deals/{deal}/stage", stage="won")
    assert _authors(deal)[-1][0].startswith("Deal-won webhook")
    assert _authors(deal)[-1][1:] == ("system", None, "Claude")
    agent("POST", f"/deals/{deal}/lost", lost_reason="Not now")
    marked, nurture = _authors(deal)[-2:]
    assert marked[1:] == ("agent", "Claude", None)
    assert nurture[0].startswith("Nurture") and nurture[1:] == ("system", None, "Claude")


def test_cron_and_scripts_are_the_system(db, deal):
    with get_db() as conn:
        conn.execute("UPDATE deals SET next_action_date = '2020-01-01'")
        conn.commit()
    assert run_staleness_gate()["logged_ids"] == [deal]
    assert {row[1:] for row in _authors(deal)} == {("system", None, None)}


def test_a_client_cannot_set_the_actor(agent, web, deal):
    _key, plaintext = create_api_key(_user_id(), "Claude", "write")
    for field in ("actor", "actor_type", "actor_name", "actor_id", "set_off_by"):
        resp = web.client.post("/api/v1/activities", json={"deal_id": deal, "body": "x", field: "system"},
                               headers={"X-API-Key": plaintext})
        assert resp.status_code == 422
    made = web.client.post("/api/v1/activities", json={"deal_id": deal, "body": "x"},
                           headers={"X-API-Key": plaintext, "X-Actor": "system"}).json()
    assert made["activity"]["actor"] == {"type": "agent", "name": "Claude", "set_off_by": None}


def test_api_returns_the_actor_and_null_when_unknown(agent, deal):
    with get_db() as conn:
        conn.execute("UPDATE activities SET actor_type = NULL")
        conn.commit()
    agent("POST", "/activities", deal_id=deal, body="x")
    new, old = agent("GET", f"/activities?deal_id={deal}")["activities"]
    assert new["actor"]["type"] == "agent" and old["actor"] is None
    assert agent("GET", f"/deals/{deal}")["deal"]["activities"][0]["actor"] == new["actor"]


def test_name_survives_renaming_and_deleting_the_key(agent, web, deal):
    agent("POST", "/activities", deal_id=deal, body="by key")
    with get_db() as conn:
        conn.execute("UPDATE api_keys SET label = 'Renamed'")
        conn.commit()
    assert delete_api_key(_user_id(), agent.key["id"])
    assert "Claude (agent)" in _page(web.client, f"/crm/deals/{deal}/edit")


# ---- concurrent requests ----

def _concurrently(calls, app):
    """Run every (method, path, kwargs) on one event loop, as uvicorn does."""
    async def main():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await asyncio.gather(*(client.request(m, p, **kw) for m, p, kw in calls))
    return asyncio.run(main())


def test_requests_in_flight_together_keep_their_own_actor(web, deal, monkeypatch):
    """Two keys write in worker threads, each held until the other is about to write too."""
    barrier = threading.Barrier(2, timeout=10)

    def held(*args, **kwargs):
        barrier.wait()
        return log_activity(*args, **kwargs)

    monkeypatch.setattr("app.routers.api_activities.log_activity", held)
    keys = {name: create_api_key(_user_id(), name, "write")[1] for name in ("One", "Two")}
    responses = _concurrently([
        ("POST", "/api/v1/activities",
         {"json": {"deal_id": deal, "body": name}, "headers": {"X-API-Key": key}})
        for name, key in keys.items()], web.client.app)
    assert [r.status_code for r in responses] == [201, 201]
    assert {(r[0], r[2]) for r in _authors(deal)[-2:]} == {("One", "One"), ("Two", "Two")}


def test_a_request_does_not_inherit_the_actor_it_was_started_under(web, deal):
    """A server may start a request inside the context of the one before it."""
    session = web.client.cookies.get("session")
    partner_id = list_activities_for_deal(deal)[0]["partner_id"]
    with actor.request_actor():
        actor.identify("agent", 99, "Previous request")
        response, = _concurrently([
            ("POST", f"/contacts/partners/{partner_id}/activities",
             {"data": {"csrf_token": generate_csrf_token(session), "body": "mine"},
              "headers": {"Cookie": f"session={session}"}})], web.client.app)
        assert response.status_code == 303
        assert actor.current_actor().name == "Previous request"
    latest = list_recent_activities(limit=1)[0]
    assert (latest["body"], latest["actor_type"], latest["actor_name"]) == ("mine", "user", "Test User")


def test_an_unidentified_request_records_no_author(db, deal, caplog):
    with actor.request_actor():
        log_activity(None, "note", "who?", deal_id=create_lead(company_name="Acme")[0]["id"])
    row = list_recent_activities(limit=1)[0]
    assert row["actor_type"] is None and "no user or API key" in caplog.text


# ---- screens ----

def test_every_timeline_shows_who(web, agent):
    service = create_service("Consulting", "consulting")
    company = create_partner("Acme", is_company=True)
    person = create_partner("Jane Doe", parent_id=company, phone="0491 570 006")
    deal_id = create_deal(person, service, stage="qualified")
    lead, _error = create_lead(company_name="Bolt")
    agent("POST", "/activities", deal_id=deal_id, body="agent note")
    agent("POST", "/activities", deal_id=lead["id"], body="agent note")
    web(f"/contacts/partners/{person}/activities", body="my note")
    for path in (f"/crm/deals/{deal_id}/edit", f"/crm/leads/{lead['id']}", f"/actions/deals/{deal_id}/call",
                 f"/contacts/partners/{person}", f"/contacts/partners/{company}", "/activity"):
        text = _page(web.client, path)
        assert re.search(r"agent note just now · Claude \(agent\)", text), path
    # The label of a stage move someone made must not say the system did it.
    web(f"/crm/deals/{deal_id}/stage", stage="contacted")
    assert "update Stage changed: Qualified -> Contacted just now · You" in _page(web.client, f"/crm/deals/{deal_id}/edit")
    assert re.search(r"my note just now · You\b", _page(web.client, f"/contacts/partners/{person}"))


def test_another_users_entry_shows_their_name(web, deal):
    other = create_user("sam@example.com", "", "password123")
    with actor.request_actor():
        actor.identify("user", other, "sam@example.com")
        activities.log_activity(None, "note", "from Sam", deal_id=create_lead(company_name="Acme")[0]["id"])
    assert "from Sam just now · sam@example.com" in _page(web.client, "/activity")
    assert "from Sam" not in _page(web.client, "/activity?by=you")


def test_names_are_escaped(web, db):
    evil = "<script>alert(1)</script>"
    lead, _error = create_lead(company_name=evil)
    for kind in ("agent", "user"):
        with actor.request_actor():
            actor.identify(kind, 999, evil)
            log_activity(None, "note", evil, deal_id=lead["id"])
            with actor.as_system():
                log_activity(None, "note", "auto", deal_id=lead["id"])
    for path in ("/activity", f"/crm/leads/{lead['id']}"):
        html = web.client.get(path).text
        assert evil not in html and "set off by &lt;script&gt;" in html


def test_activity_page_filters_and_links_each_entry(web, agent, deal):
    with get_db() as conn:
        conn.execute("UPDATE activities SET actor_type = NULL, body = 'before upgrade'")
        conn.commit()
    partner_id = list_activities_for_deal(deal)[0]["partner_id"]
    lead, _error = create_lead(company_name="Bolt")
    log_activity(None, "note", "by cron", deal_id=lead["id"])
    agent("POST", "/activities", deal_id=deal, body="by key")
    web(f"/contacts/partners/{partner_id}/activities", body="by me")
    notes = ("before upgrade", "by cron", "by key", "by me")
    for query, shown in {"": notes, "?by=agent": ["by key"], "?by=you": ["by me"],
                         "?by=system": ["by cron"], "?by=nonsense&page=x": notes}.items():
        text = _page(web.client, "/activity" + query)
        assert [n for n in notes if n in text] == list(shown), query
    html = web.client.get("/activity").text
    assert f'<a href="/crm/deals/{deal}/edit">Jane Doe · Consulting</a>' in html
    assert f'<a href="/crm/leads/{lead["id"]}">Bolt</a>' in html
    assert f'<a href="/contacts/partners/{partner_id}">Jane Doe</a>' in html


def test_activity_page_is_paged(web, db):
    lead, _error = create_lead(company_name="Bolt")
    with get_db() as conn:
        conn.execute("DELETE FROM activities")
        conn.commit()
    for number in range(51):
        log_activity(None, "note", f"entry-{number:02}", deal_id=lead["id"])
    first, second = web.client.get("/activity?by=system").text, web.client.get("/activity?by=system&page=2").text
    assert 'rel="next" href="/activity?by=system&amp;page=2"' in first and 'rel="prev"' not in first
    assert 'rel="prev" href="/activity?by=system&amp;page=1"' in second and 'rel="next"' not in second
    assert len(re.findall(r"entry-\d\d", first)) == 50 and re.findall(r"entry-\d\d", second) == ["entry-00"]
    for page in ("-5", "0", "99999999999999999999", "1e400"):
        assert web.client.get(f"/activity?page={page}").status_code == 200


def test_activity_page_needs_a_login(client):
    resp = client.get("/activity", follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/auth/login")


def test_recent_activity_since(db, deal):
    with get_db() as conn:
        conn.execute("UPDATE activities SET occurred_at = '2026-01-01 00:00:00'")
        conn.commit()
    log_activity(None, "note", "new", deal_id=create_lead(company_name="Acme")[0]["id"])
    assert "new" in [a["body"] for a in list_recent_activities(since="2026-01-02 00:00:00")]
    assert deal not in [a["deal_id"] for a in list_recent_activities(since="2026-01-02 00:00:00")]
