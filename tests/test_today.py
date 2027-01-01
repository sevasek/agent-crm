"""The Today page: where login lands, its four lists, and a follow-up done or moved from it."""
import html
import json
import re
from datetime import datetime, timedelta, timezone

import pytest

from app.database import get_db
from app.services import staleness
from app.services.activities import list_activities_for_deal, log_activity
from app.services.actor import AGENT, Actor, _acting_as
from app.services.auth import generate_csrf_token
from tests.conftest import login_form_token
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal, mark_lost, set_deal_stage, update_deal_fields
from app.services.delegated_tasks import complete_task, create_task
from app.services.lead_records import convert_lead, create_lead, merge_leads
from app.services.partners import create_partner

BOT = Actor(AGENT, 1, "Bot")


def _day(offset):
    return (staleness.operator_today() + timedelta(days=offset)).isoformat()


@pytest.fixture()
def service(db):
    return create_service("Consulting", "consulting")


def _deal(service, name="Jane Doe", offset=-2, action="Call back", **fields):
    partner = create_partner(name, phone=fields.pop("phone", ""))
    return create_deal(partner, service, next_action=action, next_action_date=_day(offset), **fields)


def _section(text, name):
    return html.unescape(re.search(rf'<section aria-labelledby="{name}">(.*?)</section>', text, re.S)[1])


def _post(client, deal_id, follow_up, was=None, **fields):
    if was is None:
        deal = get_deal(deal_id)
        was = [deal["next_action"] or "", deal["next_action_date"] or ""]
    return client.post("/today", data={
        "csrf_token": generate_csrf_token(client.cookies.get("session")),
        "deal_id": deal_id, "follow_up": follow_up, "was": json.dumps(was), **fields,
    }, follow_redirects=False)


# ==================== Landing ====================

@pytest.mark.parametrize("next_url, lands", [("", "/today"), ("/crm/deals?due=1", "/crm/deals?due=1")])
def test_login_lands_on_today_unless_next_says_otherwise(client, next_url, lands):
    from app.services.auth import create_user

    create_user("jo@example.com", "Jo", "password123")
    resp = client.post("/auth/login", data={
        "email": "jo@example.com", "password": "password123",
        "csrf_token": login_form_token(client), "next": next_url,
    }, follow_redirects=False)
    assert resp.headers["location"] == lands


def test_the_home_address_opens_today(logged_in_client):
    assert logged_in_client.get("/").url.path == "/today"


# ==================== The lists ====================

def test_empty_lists_say_so(logged_in_client):
    text = logged_in_client.get("/today").text
    for name, message in (("follow-ups", "Nothing is due."), ("calls", "No one to call."),
                          ("tasks", "No open tasks."), ("agents", "No agent has logged anything")):
        assert message in _section(text, name)


def test_follow_ups_are_the_due_deals_and_leads_oldest_first(logged_in_client, service):
    late = _deal(service, "Late Deal", -3)
    today = _deal(service, "Today Deal", 0)
    lead, _ = create_lead(company_name="Lead Co", email="a@example.com", next_action="Email", next_action_date=_day(-1))
    _deal(service, "Future Deal", 1)
    lost, won = _deal(service, "Lost Deal"), _deal(service, "Won Deal")
    mark_lost(lost, lost_reason="Not now")
    set_deal_stage(won, "won")
    slashes, bad = _deal(service, "Slash Deal", -4), _deal(service, "Bad Date")
    update_deal_fields(slashes, next_action_date=_day(-4).replace("-", "/"))
    update_deal_fields(bad, next_action_date="next week")

    section = _section(logged_in_client.get("/today").text, "follow-ups")
    assert re.findall(r'<a href="(/crm/\w+/\d+)">', section) == [
        f"/crm/deals/{slashes}", f"/crm/deals/{late}", f"/crm/leads/{lead['id']}", f"/crm/deals/{today}"]
    assert "4 due" in section
    assert "All deals due (3)" in section and "All leads due (1)" in section


def test_a_long_list_is_cut_and_says_how_many_there_are(logged_in_client, service):
    for n in range(12):
        deal = _deal(service, f"Partner {n}", stage="qualified", phone=f"0491 570 {100 + n}")
        create_task(deal, f"Task {n}")
        with _acting_as(BOT):
            log_activity(get_deal(deal)["partner_id"], "note", f"Looked {n}", deal_id=deal)
    text = logged_in_client.get("/today").text
    assert "12 due, first 10 shown" in _section(text, "follow-ups")
    assert "12, first 5 shown" in _section(text, "calls")
    assert "12 open, first 5 shown" in _section(text, "tasks")
    assert "12, first 5 shown" in _section(text, "agents")
    for name, link in (("calls", "/actions/calls"), ("tasks", "/today/tasks"), ("agents", "/activity?by=agent")):
        assert f'href="{link}"' in _section(text, name)


def test_only_open_tasks_are_listed_and_the_full_list_has_them_all(logged_in_client, service):
    deal = _deal(service)
    for n in range(7):
        create_task(deal, f"Open {n}", owner="sam" if n % 2 else None)
    done, *_ = create_task(deal, "Finished work")
    complete_task(done["id"])
    assert "Finished work" not in _section(logged_in_client.get("/today").text, "tasks")
    full = logged_in_client.get("/today/tasks").text
    assert "7 tasks" in full and "Finished work" not in full
    assert all(f"Open {n}" in full for n in range(7))
    assert f'<a href="/crm/deals/{deal}">Jane Doe</a>' in full


def test_agent_work_counts_from_the_start_of_yesterday_in_the_installed_time_zone(
        logged_in_client, service, monkeypatch):
    monkeypatch.setenv("TZ", "Pacific/Auckland")
    deal = _deal(service)
    partner = get_deal(deal)["partner_id"]
    midnight = datetime.combine(
        staleness.operator_today() - timedelta(days=1), datetime.min.time(), staleness.operator_zone(),
    ).astimezone(timezone.utc)
    with _acting_as(BOT):
        old, new = (log_activity(partner, "note", body, deal_id=deal) for body in ("Too old", "Recent enough"))
    log_activity(partner, "note", "Not an agent", deal_id=deal)
    with get_db() as db:
        for activity, moment in ((old, midnight - timedelta(seconds=1)), (new, midnight)):
            db.execute("UPDATE activities SET occurred_at = ? WHERE id = ?",
                       (moment.strftime("%Y-%m-%d %H:%M:%S"), activity))
        db.commit()
    section = _section(logged_in_client.get("/today").text, "agents")
    assert "Recent enough" in section and "Bot (agent)" in section
    assert "Too old" not in section and "Not an agent" not in section


def test_the_number_of_queries_does_not_grow_with_the_data(logged_in_client, service, monkeypatch):
    from app import database

    def fill(start, count):
        for n in range(start, start + count):
            deal = _deal(service, f"P{n}", stage="qualified", phone=f"0491 570 {100 + n}")
            create_lead(company_name=f"L{n}", email=f"l{n}@example.com", next_action_date=_day(-1))
            create_task(deal, "Do it")
            with _acting_as(BOT):
                log_activity(get_deal(deal)["partner_id"], "note", "x", deal_id=deal)

    statements = []
    connect = database.sqlite3.connect

    def traced(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connection.set_trace_callback(statements.append)
        return connection

    def queries():
        statements.clear()
        assert logged_in_client.get("/today").status_code == 200
        return len([s for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH"))])

    fill(0, 2)
    monkeypatch.setattr(database.sqlite3, "connect", traced)
    few = queries()
    fill(2, 20)
    assert 0 < queries() == few


# ==================== Done and Move ====================

def test_an_expired_form_names_the_record_and_can_be_sent_again(logged_in_client, service):
    deal = _deal(service)
    sent = {"csrf_token": "old", "deal_id": deal, "for": "Jane Doe", "follow_up": "done",
            "was": json.dumps(["Call back", _day(-2)])}
    resp = logged_in_client.post("/today", data=sent, headers={"origin": "http://testserver"})
    assert resp.status_code == 403 and "Jane Doe" in resp.text and "Send again" in resp.text
    assert get_deal(deal)["next_action"] == "Call back"
    form = {name: html.unescape(value) for name, value in re.findall(
        r'<input type="hidden" name="(\w+)" value="([^"]*)"', resp.text[resp.text.index("<main"):])}
    logged_in_client.post("/today", data=form)
    assert not get_deal(deal)["next_action"]


def test_done_clears_the_next_action_and_notes_it_on_the_timeline(logged_in_client, service):
    deal = _deal(service)
    resp = _post(logged_in_client, deal, "done")
    assert (resp.status_code, resp.headers["location"]) == (303, "/today")
    saved = get_deal(deal)
    assert not saved["next_action"] and not saved["next_action_date"]
    note = list_activities_for_deal(deal)[0]
    assert (note["type"], note["body"], note["actor_type"]) == (
        "note", f"Follow-up done: Call back (due {_day(-2)})", "user")
    text = logged_in_client.get("/today").text
    assert "Completed the follow-up for Jane Doe (Consulting)." in text
    assert "Nothing is due." in text


def test_a_lead_can_be_done_and_moved_too(logged_in_client):
    lead, _ = create_lead(company_name="Lead Co", email="a@example.com", next_action="Email", next_action_date=_day(-1))
    assert _post(logged_in_client, lead["id"], "move", next_action_date=_day(3)).status_code == 303
    assert (get_deal(lead["id"])["next_action"], get_deal(lead["id"])["next_action_date"]) == ("Email", _day(3))
    assert _post(logged_in_client, lead["id"], "done").status_code == 303
    assert not get_deal(lead["id"])["next_action_date"]
    assert "Follow-up done: Email" in list_activities_for_deal(lead["id"])[0]["body"]


def test_move_keeps_the_action_and_logs_nothing(logged_in_client, service):
    deal = _deal(service)
    before = len(list_activities_for_deal(deal))
    _post(logged_in_client, deal, "move", next_action_date=_day(5))
    assert (get_deal(deal)["next_action"], get_deal(deal)["next_action_date"]) == ("Call back", _day(5))
    assert len(list_activities_for_deal(deal)) == before
    assert "Nothing is due." in logged_in_client.get("/today").text


@pytest.mark.parametrize("follow_up", ["done", "move"])
@pytest.mark.parametrize("newer", [{"next_action": "Send contract"}, {"next_action_date": "2020-01-31"}])
def test_a_newer_next_action_is_never_overwritten(logged_in_client, service, follow_up, newer):
    deal = _deal(service)
    seen = ["Call back", _day(-2)]
    update_deal_fields(deal, **newer)
    before, logged = get_deal(deal), len(list_activities_for_deal(deal))
    resp = _post(logged_in_client, deal, follow_up, was=seen, next_action_date=_day(9))
    assert resp.status_code == 409
    text = html.unescape(resp.text)
    assert "was changed after you opened this page. Nothing was saved. It is now: " in text
    assert ("Send contract" if "next_action" in newer else "31 Jan 2020") in text
    if follow_up == "move":
        assert f'value="{_day(9)}"' in text  # what was typed is kept
    else:
        assert "aria-invalid" not in text  # no field was wrong
    assert get_deal(deal) == before
    assert len(list_activities_for_deal(deal)) == logged


def _lead(name, **fields):
    return create_lead(company_name=name, email=f"{name.split()[0].lower()}@example.com", **fields)[0]["id"]


@pytest.mark.parametrize("follow_up", ["done", "move"])
@pytest.mark.parametrize("close", ["lost", "won"])
def test_a_deal_closed_meanwhile_is_refused(logged_in_client, service, follow_up, close):
    deal = _deal(service)
    if close == "lost":
        mark_lost(deal, lost_reason="Not now")
    else:
        set_deal_stage(deal, "won")
    before, logged = get_deal(deal), len(list_activities_for_deal(deal))
    resp = _post(logged_in_client, deal, follow_up, was=["Call back", _day(-2)], next_action_date=_day(9))
    assert resp.status_code == 409
    assert "was closed after you opened this page. Nothing was saved." in resp.text
    assert get_deal(deal) == before and len(list_activities_for_deal(deal)) == logged


def test_a_repeated_move_of_a_deal_closed_since_is_refused(logged_in_client, service):
    deal = _deal(service)
    _post(logged_in_client, deal, "move", next_action_date=_day(9))
    mark_lost(deal, lost_reason="Not now")
    assert _post(logged_in_client, deal, "move", was=["Call back", _day(-2)],
                 next_action_date=_day(9)).status_code == 409


@pytest.mark.parametrize("follow_up", ["done", "move"])
def test_a_lead_merged_meanwhile_is_refused_with_a_link_to_the_other_one(logged_in_client, follow_up):
    source = _lead("Old Co", next_action="Email", next_action_date=_day(-1))
    target = _lead("New Co")
    assert merge_leads(target, [source])[1] is None
    resp = _post(logged_in_client, source, follow_up, was=["Email", _day(-1)], next_action_date=_day(9))
    assert resp.status_code == 409
    assert "Old Co was merged after you opened this page. Nothing was saved." in resp.text
    assert f'<a href="/crm/deals/{target}">Open New Co</a>' in resp.text
    for lead in (source, target):  # the merge copied the next action, and it is still due
        assert get_deal(lead)["next_action_date"] == _day(-1)
        assert not any("Follow-up done" in a["body"] for a in list_activities_for_deal(lead))


def test_after_two_merges_the_link_goes_to_the_record_still_open(logged_in_client):
    first = _lead("First Co", next_action="Email", next_action_date=_day(-1))
    second, third = _lead("Second Co"), _lead("Third Co")
    assert merge_leads(second, [first])[1] is None
    assert merge_leads(third, [second])[1] is None
    resp = _post(logged_in_client, first, "done", was=["Email", _day(-1)])
    assert resp.status_code == 409
    assert f'<a href="/crm/deals/{third}">Open Third Co</a>' in resp.text


def test_leads_merged_into_each_other_are_refused_and_do_not_hang(logged_in_client):
    first, second = _lead("First Co", next_action="Email", next_action_date=_day(-1)), _lead("Second Co")
    with get_db() as db:
        for lead, target in ((first, second), (second, first)):
            db.execute("UPDATE deals SET active = 0, merged_into_id = ? WHERE id = ?", (target, lead))
        db.commit()
    assert _post(logged_in_client, first, "done", was=["Email", _day(-1)]).status_code == 409


def test_done_on_a_lead_converted_meanwhile_is_for_the_deal_it_became(logged_in_client, service):
    lead = _lead("Lead Co", next_action="Email", next_action_date=_day(-1))
    result, error = convert_lead(lead, service_slug="consulting")
    assert error is None
    assert _post(logged_in_client, lead, "done", was=["Email", _day(-1)]).status_code == 303
    assert not get_deal(lead)["next_action"] and not get_deal(lead)["next_action_date"]
    note = next(a for a in list_activities_for_deal(lead) if "Follow-up done" in a["body"])
    assert note["partner_id"] == result["partner"]["id"]


def test_done_does_not_clear_a_next_action_set_by_a_conversion(logged_in_client, service):
    lead = _lead("Lead Co", next_action="Email", next_action_date=_day(-1))
    convert_lead(lead, service_slug="consulting", next_action="Send proposal", next_action_date=_day(2))
    assert _post(logged_in_client, lead, "done", was=["Email", _day(-1)]).status_code == 409
    assert get_deal(lead)["next_action"] == "Send proposal"


def test_the_picked_date_is_in_the_message_when_the_row_has_left_the_list(logged_in_client, service):
    deal = _deal(service)
    update_deal_fields(deal, next_action_date=_day(3))
    resp = _post(logged_in_client, deal, "move", was=["Call back", _day(-2)], next_action_date="2031-05-09")
    assert resp.status_code == 409 and "Nothing is due." in resp.text
    message = re.search(r'<p class="error"[^>]*id="form-error".*?</p>', resp.text, re.S)[0]
    assert "You picked <time" in message and "9 May 2031" in message


def test_a_double_click_is_not_a_clash_and_logs_once(logged_in_client, service):
    deal = _deal(service)
    seen = ["Call back", _day(-2)]
    assert [_post(logged_in_client, deal, "done", was=seen).status_code for _ in range(2)] == [303, 303]
    assert len([a for a in list_activities_for_deal(deal) if "Follow-up done" in a["body"]]) == 1


@pytest.mark.parametrize("typed, error", [("", "Pick a date."), ("next week", "Dates must be YYYY-MM-DD.")])
def test_a_bad_date_comes_back_with_the_error_on_its_row(logged_in_client, service, typed, error):
    deal = _deal(service)
    resp = _post(logged_in_client, deal, "move", next_action_date=typed)
    assert resp.status_code == 400
    assert f"Jane Doe (Consulting) was not moved. {error}" in resp.text
    assert f'value="{typed}" aria-invalid="true" aria-describedby="form-error"' in resp.text
    assert get_deal(deal)["next_action_date"] == _day(-2)


@pytest.mark.parametrize("was", ["", "{}", "[1, 2]", '["a"]', "nonsense"])
def test_a_form_that_does_not_say_what_was_shown_saves_nothing(logged_in_client, service, was):
    deal = _deal(service)
    resp = logged_in_client.post("/today", data={
        "csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
        "deal_id": deal, "follow_up": "done", "was": was})
    assert resp.status_code == 409
    assert get_deal(deal)["next_action"] == "Call back"


def test_a_deleted_record_and_a_forged_token_save_nothing(logged_in_client, service):
    deal = _deal(service)
    assert "That record no longer exists." in logged_in_client.get(
        _post(logged_in_client, 9999, "done", was=["", ""]).headers["location"]).text
    logged_in_client.post("/today", data={
        "csrf_token": "forged", "deal_id": deal, "follow_up": "done",
        "was": json.dumps(["Call back", _day(-2)])})
    assert get_deal(deal)["next_action"] == "Call back"
