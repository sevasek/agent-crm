"""What the web app says after an action, and the question before Won and Lost."""
import html
import json
import re

import httpx
import pytest

from app.database import get_db
from app.routers.auth import cookie_signer
from app.routers.messages import message_signer
from app.services import pipeline_stages
from app.services.activities import list_activities_for_deal
from app.services.api_keys import create_api_key
from app.services.auth import create_user, generate_csrf_token
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal, list_deals, mark_lost, restore_deal, update_deal_fields
from app.services.lead_records import convert_lead, create_lead, get_lead
from app.services.lost_reasons import create_lost_reason, get_lost_reason, update_lost_reason
from app.services.partners import create_partner
from app.services.stage_automations import create_automation

HX = {"HX-Request": "true"}


def _deal(stage="qualified", name="Jane Doe"):
    slug = name.lower().replace(" ", "-")
    pid = create_partner(name, email=f"{slug}@example.com", phone="555-0100")
    return create_deal(pid, create_service("Consulting", f"consulting-{slug}"), stage=stage)


def _post(client, url, headers=None, csrf=None, **data):
    data["csrf_token"] = csrf or generate_csrf_token(client.cookies.get("session"))
    return client.post(url, data=data, headers=headers, follow_redirects=False)


def _hx_message(resp):
    return json.loads(resp.headers["HX-Trigger"])["crm:message"]


def _cookie_message(resp):
    return message_signer.loads(resp.cookies["message"])[-1]


def _reason_name(deal):
    return get_lost_reason(deal["lost_reason_id"])["name"]


@pytest.fixture()
def webhook(monkeypatch):
    """Deal-won webhook on; returns the list of calls made to it."""
    calls = []
    monkeypatch.setenv("DEAL_WON_WEBHOOK_URL", "http://hook.invalid/won")
    monkeypatch.setattr(httpx, "post", lambda *a, **k: calls.append(k["json"]) or httpx.Response(
        200, request=httpx.Request("POST", a[0])))
    return calls


# ---- Messages

def test_message_shows_once_after_a_redirect_and_is_escaped(logged_in_client, db):
    resp = _post(logged_in_client, "/contacts/partners/new", name="<b>Zed</b>")
    page = logged_in_client.get(resp.headers["location"]).text
    region = page.split('<div role="status">')[1].split('<div role="alert">')[0]
    assert "Created &lt;b&gt;Zed&lt;/b&gt;." in region
    assert "Created" not in logged_in_client.get(resp.headers["location"]).text


def test_a_message_that_the_server_did_not_sign_is_ignored(logged_in_client, db):
    other_purpose = cookie_signer.dumps([{"text": "Forged text", "level": "error", "undo": None}])
    for value in ("Forged text", other_purpose):
        logged_in_client.cookies.set("message", value)
        assert "Forged text" not in logged_in_client.get("/crm/deals?message=Forged+text").text


def test_htmx_message_header_carries_any_name(logged_in_client, db):
    deal_id = _deal(name="Zoë “Ω” Ng")
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="contacted", next="pipeline")
    assert _hx_message(resp)["text"] == "Moved Zoë “Ω” Ng (Consulting) to Contacted."
    assert "message" not in resp.cookies


def test_moves_sent_before_one_reload_keep_their_messages_within_the_cookie_limit(logged_in_client, db):
    names = ["".join(chr(0x4E00 + n * 100 + i) for i in range(78)) for n in range(8)]
    for name in names:
        resp = _post(logged_in_client, f"/crm/deals/{_deal(name=name)}/stage", HX, stage="contacted")
        assert "hx-redirect" in resp.headers
        assert len(resp.headers["set-cookie"]) < 4096
    page = logged_in_client.get("/crm/deals").text.split('<div id="messages">')[1].split('<div role="alert">')[0]
    assert names[-1] in page and names[-2] in page  # the oldest make room


def test_every_form_says_so_when_its_token_has_expired(logged_in_client, db):
    """Covers routes added later too. call-tel is a background beacon with no page."""
    fields = {"stage": "new", "tag": "x", "direction": "up", "currency": "USD"}
    checked = 0
    for path, ops in logged_in_client.app.openapi()["paths"].items():
        if "post" not in ops or path.startswith(("/api/", "/auth/login")) or path.endswith("call-tel"):
            continue
        url = re.sub(r"\{[^}]*\}", "1", path)
        logged_in_client.cookies.delete("message")
        password = {"new_password": "x"} if path == "/settings/password" else {}
        resp = _post(logged_in_client, url, csrf="expired", **fields, **password)
        if resp.status_code == 303:
            assert _cookie_message(resp)["level"] == "error", path
        else:
            assert resp.status_code in (400, 403), path
        assert "Send again" not in resp.text, path  # nothing says it came from this site
        if path != "/auth/logout" and not password:
            resp = _post(logged_in_client, url, {"Origin": "http://testserver"}, csrf="expired", **fields)
            assert resp.status_code == 403 and "Send again" in resp.text, path
        if path != "/auth/logout":
            hx = _post(logged_in_client, url, HX, csrf="expired", **fields)
            assert hx.status_code == 403 and "expired" in _hx_message(hx)["text"], path
        checked += 1
    assert checked > 40


def test_signed_out_htmx_request_is_refused_not_redirected(client, db):
    """htmx follows a redirect, so the login page used to count as success."""
    deal_id = _deal()
    resp = client.post(f"/crm/deals/{deal_id}/tags/remove", data={"tag": "x", "csrf_token": "x"},
                       headers=HX, follow_redirects=False)
    assert resp.status_code == 401
    assert "signed out" in _hx_message(resp)["text"]


def test_forms_work_straight_after_a_password_change(logged_in_client, db):
    """#212: the page used to come back with tokens for the old session."""
    page = _post(logged_in_client, "/settings/password",
                 current_password="password123", new_password="new-password-1")
    page = logged_in_client.get(page.headers["location"]).text
    assert "Password changed" in page
    token = re.search(r'action="/settings/regional">\s*<input[^>]*value="([^"]+)"', page).group(1)
    resp = _post(logged_in_client, "/settings/regional", csrf=token, currency="AUD")
    assert _cookie_message(resp)["text"] == "Saved the currency AUD."


def test_a_rejected_form_shows_its_error_in_the_form_only(logged_in_client, db):
    deal_id = _deal()
    lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com")
    for url, sent, kept, marked in (
        (f"/actions/deals/{deal_id}/offer/new", {"name": " ", "pitch": "Half the price"},
         'value="Half the price"', 'id="new_offer_name"'),
        (f"/contacts/partners/{get_deal(deal_id)['partner_id']}/activities", {"type": "call", "body": " "},
         '<option value="call" selected>', 'aria-label="Activity note"'),
        (f"/crm/leads/{lead['id']}/activities", {"type": "note", "body": "", "source_url": "https://example.com/a"},
         'value="https://example.com/a"', 'aria-label="Note body"'),
        (f"/crm/leads/{lead['id']}/convert", {"stage": "lost", "note": "Worth a try"},
         ">Worth a try</textarea>", 'id="convert_stage"'),
    ):
        resp = _post(logged_in_client, url, **sent)
        assert resp.status_code == 400, url
        assert kept in resp.text, url
        assert 'aria-invalid="true"' in resp.text.split(marked)[1].split(">")[0], url
        assert "message" not in resp.cookies, url
        assert '<div role="alert"></div>' in resp.text, url


# ---- Refused moves

def test_refused_moves_are_4xx_for_htmx_and_a_message_for_a_form(logged_in_client, db):
    lost = _deal()
    mark_lost(lost, lost_reason="Not a fit")
    lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com")
    for deal_id, stage, status in (
        (lost, "contacted", 409), (lead["id"], "contacted", 409),
        (9999, "contacted", 404), (_deal(name="Open One"), "no-such-stage", 400),
    ):
        url = f"/crm/deals/{deal_id}/stage"
        resp = _post(logged_in_client, url, HX, stage=stage, next="pipeline")
        assert resp.status_code == status
        assert _hx_message(resp)["level"] == "error"
        resp = _post(logged_in_client, url, stage=stage, next="pipeline")
        assert resp.status_code == 303
        assert _cookie_message(resp)["level"] == "error"


# ---- Won and Lost

LOST_WAYS = [
    ("/crm/deals/{}/stage", {"stage": "lost", "next": "pipeline", "position": "0"}),
    ("/crm/deals/{}/stage", {"stage": "lost"}),
    ("/actions/deals/{}/call-outcome", {"outcome": "not_interested"}),
    ("/actions/deals/{}/call-outcome", {"outcome": "not_interested", "next": "call_view"}),
]


@pytest.mark.parametrize("headers", [None, HX])
@pytest.mark.parametrize("url,data", LOST_WAYS)
def test_lost_needs_a_reason_and_stores_the_chosen_one(logged_in_client, db, url, data, headers):
    create_lost_reason("Moved <away>")
    deal_id = _deal()
    url = url.format(deal_id)
    before = list_activities_for_deal(deal_id)
    for bad in ({}, {"lost_reason": "Not a real reason"}):
        resp = _post(logged_in_client, url, headers, **data, **bad)
        assert resp.status_code == 409
        assert get_deal(deal_id)["active"] == 1
        assert get_deal(deal_id)["stage"] == "qualified"
        assert list_activities_for_deal(deal_id) == before
    assert ("X-Confirm-Move" in resp.headers) == bool(headers)
    assert ("<html" in resp.text) != bool(headers)

    # Answer with exactly what the question's own form would send.
    form = resp.text.split("<h", 1)[1] if headers else resp.text.split('id="confirm-move-title"')[1]
    sent = {html.unescape(k): html.unescape(v) for k, v in re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)"', form)}
    token = sent.pop("csrf_token")
    assert '<option value="Moved &lt;away&gt;">' in form
    resp = _post(logged_in_client, url, headers, csrf=token,
                 **{**sent, "lost_reason": "Moved <away>", "note": "Went elsewhere"})
    assert resp.status_code in (200, 303)
    deal = get_deal(deal_id)
    assert deal["active"] == 0
    assert _reason_name(deal) == "Moved <away>"
    assert deal["lost_note"] == "Went elsewhere"


def test_inactive_reason_is_not_accepted(logged_in_client, db):
    reason, _ = create_lost_reason("Retired")
    update_lost_reason(reason["id"], active=False)
    deal_id = _deal()
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="lost", lost_reason="Retired")
    assert resp.status_code == 409
    assert "Retired" not in resp.text
    assert get_deal(deal_id)["active"] == 1


@pytest.mark.parametrize("url,data", [
    ("/crm/deals/{}/stage", {"stage": "won", "next": "pipeline"}),
    ("/actions/deals/{}/call-outcome", {"outcome": "won"}),
])
def test_won_asks_before_the_webhook_or_automations_run(logged_in_client, db, webhook, url, data):
    create_automation("Onboard", "won", actions=[
        {"type": "delegated_task", "title": "Send contract", "owner": "agent"}])
    deal_id = _deal()
    for headers in (None, HX):
        resp = _post(logged_in_client, url.format(deal_id), headers, **data)
        assert resp.status_code == 409
        assert get_deal(deal_id)["stage"] == "qualified"
    assert webhook == []
    resp = _post(logged_in_client, url.format(deal_id), HX, confirm="won", **data)
    assert resp.status_code == 200
    assert get_deal(deal_id)["stage"] == "won"
    assert len(webhook) == 1
    assert _hx_message(resp)["undo"] is None


@pytest.mark.parametrize("outcome", ["no_answer", "interested", "meeting_scheduled"])
def test_other_outcomes_stay_one_tap_and_say_what_was_logged(logged_in_client, db, outcome):
    deal_id = _deal()
    resp = _post(logged_in_client, f"/actions/deals/{deal_id}/call-outcome", HX, outcome=outcome)
    assert resp.status_code == 200
    message = _hx_message(resp)
    assert "Jane Doe" in message["text"]
    assert bool(message["undo"]) == (outcome != "no_answer")


def test_call_outcome_cannot_move_a_lost_deal(logged_in_client, db, webhook):
    deal_id = _deal()
    mark_lost(deal_id, lost_reason="Not a fit")
    resp = _post(logged_in_client, f"/actions/deals/{deal_id}/call-outcome", HX, outcome="won", confirm="won")
    assert resp.status_code == 409
    assert get_deal(deal_id)["stage"] == "qualified"
    assert webhook == []


def test_a_lead_is_not_converted_straight_to_lost(logged_in_client, db):
    create_service("Consulting", "consulting")
    lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com", service_slug="consulting")
    page = logged_in_client.get(f"/crm/leads/{lead['id']}").text
    choices = page.split('id="convert_stage"')[1].split("</select>")[0]
    assert 'value="won"' in choices and 'value="lost"' not in choices
    resp = _post(logged_in_client, f"/crm/leads/{lead['id']}/convert", stage="lost")
    assert resp.status_code == 400
    assert get_lead(lead["id"])["type"] == "lead"


@pytest.mark.parametrize("via", ["web", "api"])
def test_a_lead_converted_straight_to_won_closes_like_any_won_deal(logged_in_client, db, webhook, via):
    create_service("Consulting", "consulting")
    _, error = create_automation("Onboard", "won", actions=[
        {"type": "delegated_task", "title": "Welcome", "owner": "agent"}])
    assert error is None
    lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com", service_slug="consulting")
    if via == "web":
        url = f"/crm/leads/{lead['id']}/convert"
        asked = _post(logged_in_client, url, stage="won", value_estimate="1200.50", note="Paid upfront")
        assert asked.status_code == 409 and "Mark Lead Cafe as won?" in asked.text
        assert get_lead(lead["id"])["type"] == "lead" and webhook == []
        # What the question's own form sends.
        form = dict(re.findall(r'<input type="hidden" name="(\w+)" value="([^"]*)">',
                               asked.text.split('id="confirm-move-title"')[1].split("</form>")[0]))
        assert form.pop("csrf_token") and form["confirm"] == "won"
        assert _post(logged_in_client, url, **form).status_code == 303
    else:
        key = create_api_key(create_user("bot@example.com", "Bot", "password123"), "bot", "write")[1]
        resp = logged_in_client.post(
            f"/api/v1/leads/{lead['id']}/convert", headers={"X-API-Key": key},
            json={"stage": "won", "value_estimate": 1200.5, "note": "Paid upfront"})
        assert resp.status_code == 200 and resp.json()["opportunity"]["stage"] == "won"
    deal = get_deal(lead["id"])
    assert (deal["type"], deal["stage"], deal["value_estimate"]) == ("opportunity", "won", 1200.5)
    assert deal["closed_at"]
    assert len(webhook) == 1
    with get_db() as conn:
        assert conn.execute("SELECT title FROM delegated_tasks").fetchone()["title"] == "Welcome"
    log = [a["body"] for a in list_activities_for_deal(lead["id"])]
    assert any("Paid upfront" in body for body in log)


def test_converting_a_lead_to_lost_by_api_marks_it_lost(db):
    create_service("Consulting", "consulting")
    lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com", service_slug="consulting")
    assert convert_lead(lead["id"], stage="lost")[1] is None
    deal = get_deal(lead["id"])
    assert deal["active"] == 0 and deal["lost_reason_id"] and deal["closed_at"]


# ---- Undo

def _state(deal_id):
    deal = get_deal(deal_id)
    return {k: deal[k] for k in (
        "stage", "closed_at", "active", "lost_reason_id", "lost_note", "board_position")}


def _undo(client, token, **kw):
    return _post(client, "/crm/deals/undo", token=token, **kw)


@pytest.mark.parametrize("url,data", [
    ("/crm/deals/{}/stage", {"stage": "contacted", "position": "0"}),
    ("/crm/deals/{}/stage", {"stage": "lost", "lost_reason": "Not a fit", "note": "No"}),
    ("/crm/deals/{}/stage", {"stage": "won", "confirm": "won"}),
    ("/actions/deals/{}/call-outcome", {"outcome": "interested", "note": "Call in May"}),
    ("/actions/deals/{}/call-outcome", {"outcome": "not_interested", "lost_reason": "Not a fit"}),
])
def test_undo_restores_everything_the_move_changed(logged_in_client, db, url, data):
    first, deal_id, last = _deal(name="First"), _deal(), _deal(name="Last")
    before, log = _state(deal_id), [a["id"] for a in list_activities_for_deal(deal_id)]
    resp = _post(logged_in_client, url.format(deal_id), HX, next="pipeline", **data)
    assert resp.status_code == 200
    assert _state(deal_id) != before

    resp = _undo(logged_in_client, _hx_message(resp)["undo"], headers={
        "Referer": "http://testserver/crm/pipeline?tag=a"})
    assert resp.headers["location"] == "/crm/pipeline?tag=a"
    assert _cookie_message(resp)["level"] == "success"
    assert _state(deal_id) == before
    assert [d["id"] for d in list_deals(stage="qualified", order="board")] == [first, deal_id, last]
    # The move's own entries are gone from the counts, but quoted in one line.
    new = [a for a in list_activities_for_deal(deal_id) if a["id"] not in log]
    assert len(new) == 1
    assert new[0]["type"] == "system" and new[0]["body"].startswith("Undone: ")
    assert data.get("note", "") in new[0]["body"]


def test_messages_and_undone_lines_use_the_stage_labels_of_today(logged_in_client, db):
    deal_id = _deal()
    pipeline_stages.update_stage("contacted", label="Spoke to them")
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="contacted", next="pipeline")
    assert _hx_message(resp)["text"].endswith("to Spoke to them.")
    resp = _undo(logged_in_client, _hx_message(resp)["undo"])
    assert "back in Qualified" in _cookie_message(resp)["text"]
    for url in (f"/contacts/partners/{get_deal(deal_id)['partner_id']}", f"/actions/deals/{deal_id}/call"):
        page = html.unescape(logged_in_client.get(url).text)
        assert "Undone: Stage changed: Qualified -> Spoke to them" in page
    # The stored line keeps the keys, like every other stage change.
    assert "Undone: Stage changed: qualified -> contacted" in [
        a["body"] for a in list_activities_for_deal(deal_id)]


def test_undo_refuses_once_the_deal_has_changed(logged_in_client, db):
    deal_id = _deal()
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="contacted", next="pipeline")
    token = _hx_message(resp)["undo"]
    update_deal_fields(deal_id, next_action="Ring back")
    resp = _undo(logged_in_client, token)
    assert _cookie_message(resp)["level"] == "error"
    assert get_deal(deal_id)["stage"] == "contacted"


def test_undo_keeps_a_note_an_agent_added_during_the_move(logged_in_client, db, monkeypatch):
    from app.services import actor, deals
    from app.services.activities import log_activity

    deal_id = _deal()
    partner_id = get_deal(deal_id)["partner_id"]
    change = deals._change_stage

    def change_while_an_agent_writes(*args, **kwargs):
        with actor.request_actor():
            actor.identify(actor.AGENT, 1, "Claude")
            log_activity(partner_id, "note", "Budget approved", deal_id=deal_id)
        return change(*args, **kwargs)

    monkeypatch.setattr(deals, "_change_stage", change_while_an_agent_writes)
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="contacted", next="pipeline")
    _undo(logged_in_client, _hx_message(resp)["undo"])

    bodies = [a["body"] for a in list_activities_for_deal(deal_id)]
    assert "Budget approved" in bodies
    assert not any(b.startswith("Undone") and "Budget" in b for b in bodies)
    assert not any(b.startswith("Stage changed") for b in bodies)


def test_undo_works_once_and_only_with_a_signed_token(logged_in_client, db):
    deal_id = _deal()
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", HX, stage="contacted", next="pipeline")
    token = _hx_message(resp)["undo"]
    assert _cookie_message(_undo(logged_in_client, token + "x"))["level"] == "error"
    assert get_deal(deal_id)["stage"] == "contacted"
    assert _cookie_message(_undo(logged_in_client, token))["level"] == "success"
    assert _cookie_message(_undo(logged_in_client, token))["level"] == "error"
    assert get_deal(deal_id)["stage"] == "qualified"


def test_no_undo_when_something_outside_the_deal_ran(logged_in_client, db, monkeypatch):
    create_automation("Prep", "proposal", actions=[
        {"type": "delegated_task", "title": "Write proposal", "owner": "agent"}])
    resp = _post(logged_in_client, f"/crm/deals/{_deal()}/stage", HX, stage="proposal", next="pipeline")
    assert _hx_message(resp)["undo"] is None

    # A webhook that failed may still have arrived, so that counts too.
    monkeypatch.setenv("NURTURE_WEBHOOK_URL", "http://hook.invalid/nurture")
    resp = _post(logged_in_client, f"/crm/deals/{_deal(name='Bo')}/stage", HX, stage="nurture", next="pipeline")
    assert _hx_message(resp)["undo"] is None


def test_back_from_a_form_error_page_goes_somewhere_that_opens(logged_in_client, db):
    """A form error is rendered at the POST's own URL, which has no GET page."""
    deal_id = _deal()
    partner = get_deal(deal_id)["partner_id"]
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage",
                 {"Referer": f"http://testserver/contacts/partners/{partner}/metrics"}, stage="contacted")
    assert resp.headers["location"] == f"/contacts/partners/{partner}"


def test_api_still_moves_to_lost_and_won_without_a_question(client, db):
    from tests.conftest import seed_key

    seed_key("k-write")
    assert pipeline_stages.get_stage("lost")["is_lost"]
    for name, stage in (("Lo", "lost"), ("Wo", "won")):
        deal_id = _deal(name=name)
        resp = client.put(f"/api/v1/deals/{deal_id}/stage", json={"stage": stage},
                          headers={"X-API-Key": "k-write"})
        assert resp.status_code == 200
    deal_id = _deal(name="Cal")
    resp = client.post(f"/api/v1/deals/{deal_id}/call-outcome", json={"outcome": "not_interested"},
                       headers={"X-API-Key": "k-write"})
    assert resp.status_code == 200
    assert _reason_name(get_deal(deal_id)) == "Not a fit"
    with get_db() as conn:
        assert conn.execute("SELECT COUNT(*) FROM deals WHERE active = 0").fetchone()[0] == 2


# ---- A refused move without JavaScript keeps the note (#341)

NOTE = 'Rang <b>twice</b> & "left a message"'


def _refusal(kind, monkeypatch):
    """(deal id, extra form data, status) for each way a call outcome is refused."""
    if kind == "lead":
        create_service("Consulting", "consulting")
        lead, _ = create_lead(company_name="Lead Cafe", email="lead@example.com", service_slug="consulting")
        return lead["id"], {"outcome": "interested"}, 409
    if kind == "missing":
        return 999, {"outcome": "interested"}, 404
    deal_id = _deal()
    if kind == "lost":
        mark_lost(deal_id, lost_reason="Not a fit")
        return deal_id, {"outcome": "interested"}, 409
    if kind == "unknown outcome":
        return deal_id, {"outcome": "sideways"}, 400
    # The reason is switched off between the check and the move.
    monkeypatch.setattr("app.routers.admin._answered", lambda *args: True)
    return deal_id, {"outcome": "not_interested", "lost_reason": "Gone"}, 400


@pytest.mark.parametrize("kind", ["lost", "lead", "missing", "unknown outcome", "reason gone"])
@pytest.mark.parametrize("source,back", [
    ({"next": "call_view"}, "/actions/deals/{}/call"),
    ({}, "/actions/calls"),
    ({"campaign": "spring", "include_new": "1"}, "/actions/calls?campaign=spring&include_new=1"),
])
def test_refused_call_outcome_keeps_the_note(logged_in_client, db, monkeypatch, kind, source, back):
    deal_id, data, status = _refusal(kind, monkeypatch)
    url = f"/actions/deals/{deal_id}/call-outcome"
    resp = _post(logged_in_client, url, note=NOTE, **data, **source)
    assert resp.status_code == status
    assert "Nothing was changed." in resp.text
    assert "<b>twice" not in resp.text
    assert f"<dd>{html.escape(NOTE).replace('&quot;', '&#34;')}</dd>" in resp.text
    assert f'href="{html.escape(back.format(deal_id))}"' in resp.text
    assert "message" not in resp.cookies  # said on the page, so not again on the next one

    # Without a note there is nothing to keep, and htmx keeps the page it is on.
    assert _post(logged_in_client, url, **data, **source).status_code == 303
    hx = _post(logged_in_client, url, HX, note=NOTE, **data, **source)
    assert hx.status_code == status and "<" not in hx.text


def test_refused_note_can_be_sent_again_once_the_deal_is_restored(logged_in_client, db):
    deal_id = _deal()
    mark_lost(deal_id, lost_reason="Not a fit")
    url = f"/actions/deals/{deal_id}/call-outcome"
    page = _post(logged_in_client, url, outcome="interested", note=NOTE, next="call_view").text
    sent = {html.unescape(k): html.unescape(v) for k, v in re.findall(
        r'<input type="hidden" name="([^"]+)" value="([^"]*)"', page.split("<h1>")[1])}
    restore_deal(deal_id)
    resp = _post(logged_in_client, url, csrf=sent.pop("csrf_token"), **sent)
    assert resp.headers["location"] == f"/actions/deals/{deal_id}/call"
    assert any(NOTE in a["body"] for a in list_activities_for_deal(deal_id))


def test_expired_call_outcome_keeps_the_note(logged_in_client, db):
    deal_id = _deal()
    for source in ({"next": "call_view"}, {}):
        resp = _post(logged_in_client, f"/actions/deals/{deal_id}/call-outcome",
                     {"Origin": "http://testserver"}, csrf="expired",
                     outcome="interested", note="Call in May", **source)
        assert resp.status_code == 403
        assert "<dd>Call in May</dd>" in resp.text


def test_refused_stage_move_keeps_the_note(logged_in_client, db):
    deal_id = _deal()
    mark_lost(deal_id, lost_reason="Not a fit")
    resp = _post(logged_in_client, f"/crm/deals/{deal_id}/stage", stage="lost",
                 lost_reason="Not a fit", note="Went elsewhere", next="deal")
    assert resp.status_code == 409
    assert "<dd>Went elsewhere</dd>" in resp.text
