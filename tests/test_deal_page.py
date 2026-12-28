"""The page of one deal, the links to it, and values with cents (#280, #304)."""
import re
from html import unescape

import pytest

from app.database import get_db
from app.services.activities import list_activities_for_deal
from app.services.auth import generate_csrf_token
from app.services.catalog import create_service
from app.services.deal_fields import define_field, save_values
from app.services.deals import create_deal, get_deal, mark_lost, update_deal_fields
from app.services.lead_records import create_lead
from app.services.partners import create_partner, get_partner, update_partner
from app.services.pipeline_stages import delete_stage
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_forms_keep_input import _parse, _rejected

expect = playwright_sync.expect


@pytest.fixture()
def deal(logged_in_client):
    company = create_partner("Acme", is_company=True)
    person = create_partner("Jane Doe", parent_id=company)
    return create_deal(
        person, create_service("Consulting", "consulting"), stage="qualified",
        value_estimate=1234.5, next_action="Call back", next_action_date="2027-02-03",
        owner_key="alice", external_ref="ref-9", pain_points="Too slow",
    )


def _post(client, url, headers=None, **data):
    token = generate_csrf_token(client.cookies.get("session"))
    return client.post(url, data={"csrf_token": token, **data}, headers=headers, follow_redirects=False)


def _saved(client, url, action=None):
    """What a browser would post back from the form on `url`, untouched."""
    return _parse(client.get(url).text, action or url).values


# --- the page

def test_page_shows_the_deal(logged_in_client, deal):
    html = logged_in_client.get(f"/crm/deals/{deal}").text
    partner = get_deal(deal)["partner_id"]
    assert re.search(r"<h1>Jane Doe\b", html)
    assert f'<a href="/contacts/partners/{partner}">Jane Doe</a> at <a href="/contacts/partners/1">Acme</a>' in html
    for text in ("Consulting", "Too slow", "Call back", "Deal created"):
        assert text in html
    collapsed = html[html.index("<details>"):html.index("</details>")]
    assert "alice" in collapsed and "ref-9" in collapsed and "Parent deal" in collapsed


def test_custom_fields_and_card_title_show(logged_in_client, deal):
    define_field(label="Child", type="text", is_title=True)
    define_field(label="Room", type="choice", choices="Red\nBlue")
    define_field(label="Paid", type="yes_no")
    define_field(label="Start", type="date")
    save_values(deal, {"child": "Zoe", "room": "Blue", "paid": False, "start": "2020-03-01"})
    html = logged_in_client.get(f"/crm/deals/{deal}").text
    assert re.search(r"<h1>Zoe\b", html) and "<title>Zoe" in html
    for label, value in (("Room", "Blue"), ("Paid", "No")):
        assert f"<dt>{label}</dt><dd class=\"as-typed\">{value}</dd>" in html
    assert ">1 Mar 2020</time>" in html
    _post(logged_in_client, f"/crm/deals/{deal}", cf_child="Zoe Doe")
    assert get_deal(deal)["custom_fields"] == {
        "child": "Zoe Doe", "room": "Blue", "paid": False, "start": "2020-03-01"}


def test_a_lead_goes_to_the_lead_page_and_an_unknown_id_is_a_404_page(logged_in_client):
    lead, _ = create_lead(company_name="Acme")
    resp = logged_in_client.get(f"/crm/deals/{lead['id']}", follow_redirects=False)
    assert (resp.status_code, resp.headers["location"]) == (303, f"/crm/leads/{lead['id']}")
    for unknown in (999, 10**30):
        resp = logged_in_client.get(f"/crm/deals/{unknown}")
        assert resp.status_code == 404
        assert "Deal not found" in resp.text and 'aria-label="Main"' in resp.text


def test_page_needs_a_login(client, db):
    for resp in (client.get("/crm/deals/1", follow_redirects=False),
                 client.post("/crm/deals/1", data={"csrf_token": "x"}, follow_redirects=False)):
        assert "/auth/login" in resp.headers.get("location", "") or resp.status_code == 401


def test_a_deal_whose_partner_is_gone_still_opens(logged_in_client, deal):
    with get_db() as db:
        db.execute("UPDATE deals SET partner_id = 999 WHERE id = ?", (deal,))
        db.commit()
    assert "No partner" in logged_in_client.get(f"/crm/deals/{deal}").text


# --- editing in place

def test_fields_save_and_return_to_the_page(logged_in_client, deal):
    other = create_partner("Bluegum", is_company=True)
    resp = _post(logged_in_client, f"/crm/deals/{deal}", company_id=str(other), value_estimate="99.95",
                 next_action="Send quote", next_action_date="2027-03-04")
    assert (resp.status_code, resp.headers["location"]) == (303, f"/crm/deals/{deal}")
    saved = get_deal(deal)
    assert (saved["value_estimate"], saved["next_action"], saved["next_action_date"]) == (
        99.95, "Send quote", "2027-03-04")
    assert get_partner(saved["partner_id"])["parent_id"] == other
    # Everything the form does not hold is untouched.
    assert (saved["owner_key"], saved["external_ref"], saved["pain_points"]) == ("alice", "ref-9", "Too slow")
    _post(logged_in_client, f"/crm/deals/{deal}", company_id="", value_estimate="")
    assert get_partner(saved["partner_id"])["parent_id"] is None
    assert get_deal(deal)["value_estimate"] is None


@pytest.mark.parametrize("changes, field", [
    ({"value_estimate": "lots"}, "value_estimate"),
    ({"value_estimate": "inf"}, "value_estimate"),
    ({"next_action_date": "soon"}, "next_action_date"),
])
def test_rejected_edit_keeps_what_was_typed(logged_in_client, deal, changes, field):
    _rejected(logged_in_client, f"/crm/deals/{deal}", {
        "company_id": "1", "value_estimate": "50", "next_action": "New <idea>",
        "next_action_date": "2027-05-06", **changes,
    }, field)
    assert get_deal(deal)["next_action"] == "Call back"


@pytest.mark.parametrize("company", ["2", "999", "junk"])  # 2 is Jane herself
def test_company_must_be_a_company(logged_in_client, deal, company):
    resp = _post(logged_in_client, f"/crm/deals/{deal}", company_id=company, next_action="x")
    assert resp.status_code == 400 and "Pick a company" in resp.text
    assert get_partner(2)["parent_id"] == 1 and get_deal(deal)["next_action"] == "Call back"


def test_activity_is_logged_on_the_deal(logged_in_client, deal):
    url = f"/crm/deals/{deal}/activities"
    resp = _post(logged_in_client, url, type="call", body="Left a message")
    assert resp.headers["location"] == f"/crm/deals/{deal}"
    entry = list_activities_for_deal(deal)[0]
    assert (entry["type"], entry["body"], entry["partner_id"], entry["actor_name"]) == (
        "call", "Left a message", 2, "Test User")
    resp = _post(logged_in_client, url, type="email", body="  ")
    assert resp.status_code == 400 and "Write a note first" in resp.text
    assert _parse(resp.text, url).values["type"] == ["email"]
    assert len(list_activities_for_deal(deal)) == 2


# --- someone else changes the deal while the page is open

def _agent_edits(deal):
    """The next action, value and company change behind the open page's back."""
    update_deal_fields(deal, next_action="Agent's step", value_estimate=777.5, source="agent")
    update_partner(2, parent_id=create_partner("Bluegum", is_company=True))


@pytest.mark.parametrize("suffix", ["", "/edit"])
def test_saving_one_field_leaves_newer_values_alone(logged_in_client, deal, suffix):
    url = f"/crm/deals/{deal}{suffix}"
    data = _saved(logged_in_client, url)
    _agent_edits(deal)
    resp = _post(logged_in_client, url, **{**data, "next_action_date": "2027-09-09"})
    assert resp.status_code == 303
    saved = get_deal(deal)
    assert (saved["next_action"], saved["value_estimate"], saved["source"], saved["next_action_date"]) == (
        "Agent's step", 777.5, "agent", "2027-09-09")
    assert get_partner(get_partner(2)["parent_id"])["name"] == "Bluegum"


@pytest.mark.parametrize("suffix", ["", "/edit"])
def test_a_field_both_changed_is_refused_then_can_be_saved(logged_in_client, deal, suffix):
    url = f"/crm/deals/{deal}{suffix}"
    data = _saved(logged_in_client, url)
    _agent_edits(deal)
    # A second fault must not hide the first, nor drop it from the next save.
    resp = _post(logged_in_client, url, **{**data, "next_action": "My step", "value_estimate": "junk"})
    assert resp.status_code == 409
    text = unescape(resp.text)
    assert "changed after you opened it" in text and "Next action is now “Agent's step”" in text
    form = _parse(resp.text, url)
    assert form.invalid == {"next_action", "value_estimate"}
    assert (form.values["next_action"], form.values["value_estimate"]) == (["My step"], ["junk"])
    assert get_deal(deal)["next_action"] == "Agent's step"
    # Seen and saved again: now it is the user's choice.
    resp = _post(logged_in_client, url, **{**form.values, "value_estimate": "777.5"})
    assert resp.status_code == 303
    assert (get_deal(deal)["next_action"], get_deal(deal)["value_estimate"]) == ("My step", 777.5)
    assert get_partner(get_partner(2)["parent_id"])["name"] == "Bluegum"


def test_company_both_changed_is_refused(logged_in_client, deal):
    url = f"/crm/deals/{deal}"
    data = _saved(logged_in_client, url)
    _agent_edits(deal)
    resp = _post(logged_in_client, url, **{**data, "company_id": ""})
    assert resp.status_code == 409 and "Company is now “Bluegum”" in resp.text
    assert get_partner(get_partner(2)["parent_id"])["name"] == "Bluegum"


def test_the_same_change_twice_is_no_conflict(logged_in_client, deal):
    url = f"/crm/deals/{deal}"
    data = _saved(logged_in_client, url)
    _agent_edits(deal)
    assert _post(logged_in_client, url, **{**data, "next_action": "Agent's step"}).status_code == 303


def test_full_form_compares_custom_fields_and_long_text(logged_in_client, deal):
    for label, type_, choices in (("Days", "multi_choice", "Mon\nTue\nWed"), ("Paid", "yes_no", None),
                                  ("Age", "number", None), ("Notes", "long_text", None)):
        define_field(label=label, type=type_, choices=choices)
    save_values(deal, {"days": ["Tue", "Mon"], "paid": False, "age": 7, "notes": "One\nTwo"})
    url = f"/crm/deals/{deal}/edit"
    data = _saved(logged_in_client, url)
    data["cf_notes"] = ["One\r\nTwo"]  # as a browser posts it
    save_values(deal, {"days": ["Wed"], "paid": True, "age": 8, "notes": "Three"})
    resp = _post(logged_in_client, url, **{**data, "goals": "Mine"})
    assert resp.status_code == 303
    assert get_deal(deal)["custom_fields"] == {"days": ["Wed"], "paid": True, "age": 8, "notes": "Three"}
    save_values(deal, {"days": ["Tue"]})
    data = _saved(logged_in_client, url)
    save_values(deal, {"days": ["Tue", "Wed"]})
    resp = _post(logged_in_client, url, **{**data, "cf_days": ["", "Mon"]})
    assert resp.status_code == 409 and "Days is now “Tue, Wed”" in resp.text


@pytest.mark.parametrize("path", ["", "/edit"])
def test_a_reload_never_brings_back_old_input(logged_in_client, deal, path):
    """Firefox refills a reloaded form, but not the hidden `was`, so old values would pass as edits."""
    text = logged_in_client.get(f"/crm/deals/{deal}{path}").text
    form = next(f for f in re.findall(r"<form.*?</form>", text, re.S) if 'name="was"' in f)
    assert 'autocomplete="off"' in form.split(">", 1)[0]
    if not path:
        assert 'autocomplete="off"' in re.search(r'<select id="deal-stage"[^>]*>', text)[0]


@pytest.mark.parametrize("was", ["", "junk", "[1]", '{"next_action": {"a": 1}}', "[" * 100_000])
def test_a_broken_record_of_the_old_values_is_harmless(logged_in_client, deal, was):
    resp = _post(logged_in_client, f"/crm/deals/{deal}", was=was, next_action="Mine")
    assert resp.status_code in (303, 409)


# --- stage, Won and Lost

@pytest.mark.parametrize("stage, answer", [("won", {"confirm": "won"}), ("lost", {"lost_reason": "Not a fit"})])
def test_won_and_lost_ask_first_and_come_back(logged_in_client, deal, stage, answer):
    url = f"/crm/deals/{deal}/stage"
    asked = _post(logged_in_client, url, stage=stage, next="deal")
    assert asked.status_code == 409 and f"as {stage}?" in asked.text
    assert get_deal(deal)["stage"] == "qualified"
    fields = {k: v[0] for k, v in _parse(asked.text, url).values.items()}
    resp = _post(logged_in_client, url, **{**fields, **answer})
    assert (resp.status_code, resp.headers["location"]) == (303, f"/crm/deals/{deal}")
    assert get_deal(deal)["stage"] == stage


def test_lost_deal_offers_restore_instead_of_a_move(logged_in_client, deal):
    mark_lost(deal, lost_reason="Not a fit", note="Too big")
    html = logged_in_client.get(f"/crm/deals/{deal}").text
    assert "This deal is lost (Not a fit). Too big" in html
    assert f'action="/crm/deals/{deal}/stage"' not in html
    resp = _post(logged_in_client, f"/crm/deals/{deal}/restore")
    assert resp.headers["location"] == f"/crm/deals/{deal}"
    assert get_deal(deal)["active"] == 1


def test_lost_without_a_lost_stage_uses_the_form(logged_in_client, deal):
    delete_stage("lost")
    html = logged_in_client.get(f"/crm/deals/{deal}").text
    assert f'href="/crm/deals/{deal}/edit#lost_reason">Lost</a>' in html


# --- links, and going back

def test_board_and_list_open_the_deal_with_the_partner_second(logged_in_client, deal):
    for titled in (False, True):
        if titled:
            define_field(label="Child", type="text", is_title=True)
            save_values(deal, {"child": "Zoe"})
        for url in ("/crm/pipeline", "/crm/deals"):
            html = logged_in_client.get(url).text
            opens = re.search(rf'<a[^>]* href="/crm/deals/{deal}">([^<]*)</a>', html)
            partner = re.search(r'<a href="/contacts/partners/2"[^>]*>([^<]*)</a>', html)
            assert opens.group(1) == ("Zoe" if titled else "Jane Doe")
            assert partner.group(1) == ("Jane Doe" if titled else "View partner")
            assert opens.start() < partner.start()
    assert "<tr><th>Deal</th>" in html


@pytest.mark.parametrize("came_from, returns_to", [
    ("/crm/pipeline?tag=vip", "/crm/pipeline?tag=vip"),
    ("/crm/deals?due=1", "/crm/deals?due=1"),
    ("/contacts/partners/2", "/contacts/partners/2"),
    ("/crm/deals/{deal}", "/crm/deals/{deal}"),
    ("/crm/deals/{deal}/edit", "/crm/deals/{deal}"),
    ("/crm/deals/{deal}/lost", "/crm/deals/{deal}"),
    ("/auth/login?next=x", "/crm/deals/{deal}"),
    (None, "/crm/deals/{deal}"),
])
def test_full_form_returns_to_where_it_was_opened(logged_in_client, deal, came_from, returns_to):
    url = f"/crm/deals/{deal}/edit"
    headers = {"referer": "http://testserver" + came_from.format(deal=deal)} if came_from else {}
    html = logged_in_client.get(url, headers=headers).text
    data = _parse(html, url).values
    # A rejected save in between does not lose the address.
    rejected = _post(logged_in_client, url, **{**data, "tags": "bad tag!!"})
    data = _parse(rejected.text, url).values
    resp = _post(logged_in_client, url, **{**data, "tags": "vip"})
    assert resp.headers["location"] == returns_to.format(deal=deal)


@pytest.mark.parametrize("back", ["https://evil.example/", "//evil.example", "/%2F/evil.example", "/\\evil.example", ""])
def test_return_address_is_never_another_site(logged_in_client, deal, back):
    url = f"/crm/deals/{deal}/edit"
    resp = _post(logged_in_client, url, **{**_saved(logged_in_client, url), "back": back})
    assert resp.headers["location"] == f"/crm/deals/{deal}"
    rejected = _post(logged_in_client, url, tags="bad tag!!", service_id="1", back=back)
    assert "evil" not in rejected.text


# --- cents (#304)

@pytest.mark.parametrize("value, shown", [
    (1234.5, "1234.5"), (0.07, "0.07"), (1234.0, "1234"), (0, "0"), (1234.567, "1234.567"), (None, ""),
])
@pytest.mark.parametrize("url", ["/crm/deals/{}", "/crm/deals/{}/edit"])
def test_saving_without_changes_keeps_the_value(logged_in_client, deal, url, value, shown):
    with get_db() as db:
        db.execute("UPDATE deals SET value_estimate = ? WHERE id = ?", (value, deal))
        db.commit()
    url = url.format(deal)
    data = _saved(logged_in_client, url)
    assert data["value_estimate"] == [shown]
    assert _post(logged_in_client, url, **data).status_code == 303
    assert get_deal(deal)["value_estimate"] == value


@pytest.mark.parametrize("typed, stored", [("", 1234.5), ("99.95", 99.95)])
def test_converting_a_lead_keeps_cents(logged_in_client, typed, stored):
    create_service("Consulting", "consulting")
    lead, _ = create_lead(contact_name="Jane", email="j@example.com", service_slug="consulting", value_estimate=1234.5)
    url = f"/crm/leads/{lead['id']}/convert"
    data = _saved(logged_in_client, f"/crm/leads/{lead['id']}", url)
    assert _post(logged_in_client, url, **{**data, "value_estimate": typed}).status_code == 303
    assert get_deal(lead["id"])["value_estimate"] == stored


def test_new_deal_with_a_bad_value_is_refused(logged_in_client, deal):
    resp = _post(logged_in_client, "/crm/deals/new", partner_id="2", service_id="1", value_estimate="abc")
    assert resp.status_code == 400 and "The value must be a number" in resp.text


# --- in a browser

def test_moving_the_stage_keeps_what_is_typed(page, deal):  # noqa: F811
    page.goto(f"/crm/deals/{deal}")
    page.get_by_label("Next action", exact=True).fill("Half typed")
    page.get_by_label("Activity note").fill("Half a note")
    page.get_by_label("Stage", exact=True).select_option("contacted")
    status = page.locator("#messages").get_by_role("status")
    expect(status).to_contain_text("to Contacted")
    expect(page.locator("#deal-history")).to_contain_text("Qualified -> Contacted")
    expect(page.get_by_label("Next action", exact=True)).to_have_value("Half typed")

    page.get_by_role("button", name="Lost", exact=True).click()
    dialog = page.get_by_role("dialog")
    dialog.get_by_text("Cancel").click()
    assert get_deal(deal)["active"] == 1
    page.get_by_role("button", name="Lost", exact=True).click()
    dialog.get_by_label("Lost reason").select_option("Not a fit")
    dialog.get_by_role("button", name="Mark lost").click()
    expect(page.locator("#deal-head")).to_contain_text("This deal is lost (Not a fit)")
    expect(page.get_by_label("Activity note")).to_have_value("Half a note")
    assert get_deal(deal)["active"] == 0


def test_won_button_then_undo(page, deal):  # noqa: F811
    page.goto(f"/crm/deals/{deal}")
    page.get_by_role("button", name="Won", exact=True).click()
    page.get_by_role("dialog").get_by_role("button", name="Mark won").click()
    expect(page.get_by_label("Stage", exact=True)).to_have_value("won")
    expect(page.get_by_role("button", name="Won", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Undo").click()
    expect(page.get_by_label("Stage", exact=True)).to_have_value("qualified")
    assert page.url.endswith(f"/crm/deals/{deal}")


def test_a_half_typed_note_is_not_thrown_away(page, deal):  # noqa: F811
    questions = []
    page.on("dialog", lambda d: (questions.append(d.type), d.dismiss()))
    page.goto(f"/crm/deals/{deal}")
    page.get_by_label("Activity note").fill("Half a note")
    page.get_by_role("button", name="Save").click()
    page.wait_for_timeout(300)
    assert questions == ["beforeunload"]
    expect(page.get_by_label("Activity note")).to_have_value("Half a note")
    page.get_by_role("button", name="Add").click()
    expect(page.locator("#deal-history")).to_contain_text("Half a note")
    assert questions == ["beforeunload"]


def _questions(page):  # noqa: F811
    """The browser's leave-page questions, each answered with Stay."""
    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    return asked


def test_a_phone_link_does_not_ask(page, deal):  # noqa: F811
    update_partner(2, phone="0491 570 100")
    asked = _questions(page)
    page.goto("/contacts/partners/2")
    page.get_by_label("Activity note").fill("Half a note")
    page.locator('a[href^="tel:"]').click()
    page.wait_for_timeout(500)
    assert asked == []
    # Headless Chromium takes no mouse input after a tel: link, so click from the page.
    page.evaluate("setTimeout(() => document.querySelector('a[href=\"/crm/campaigns\"]').click())")
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]
    expect(page.get_by_label("Activity note")).to_have_value("Half a note")


def test_a_rejected_save_still_asks_before_leaving(page, deal):  # noqa: F811
    asked = _questions(page)
    page.goto(f"/crm/deals/{deal}")
    page.get_by_label("Next action", exact=True).fill("Mine")
    update_deal_fields(deal, next_action="Theirs")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#form-error")).to_contain_text("Theirs")
    assert asked == []
    page.get_by_role("link", name="Campaigns", exact=True).click(no_wait_after=True)
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]
    page.get_by_role("button", name="Save").click()  # its own save does not ask
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Saved")
    assert asked == ["beforeunload"] and get_deal(deal)["next_action"] == "Mine"


def test_partner_page_move_with_a_half_typed_note_says_it_was_saved(page, deal):  # noqa: F811
    asked = _questions(page)
    page.goto("/contacts/partners/2")
    page.get_by_label("Activity note").fill("Half a note")
    page.get_by_label(f"Stage for deal #{deal}").select_option("contacted")
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("changes were saved. Reload the page")
    assert asked == [] and get_deal(deal)["stage"] == "contacted"
    expect(page.get_by_label("Activity note")).to_have_value("Half a note")
    # Once the note is added, the page is fresh and offers Undo.
    page.get_by_role("button", name="Add", exact=True).click()
    expect(page.get_by_label(f"Stage for deal #{deal}")).to_have_value("contacted")
    assert asked == []


def test_page_works_without_javascript(page, base_url, deal):  # noqa: F811
    context = page.context.browser.new_context(base_url=base_url, java_script_enabled=False)
    context.add_cookies(page.context.cookies())
    plain = context.new_page()
    plain.goto("/crm/pipeline")
    plain.get_by_role("link", name="Jane Doe", exact=True).click()
    plain.get_by_label("Stage", exact=True).select_option("contacted")
    plain.get_by_role("button", name="Move").click()
    assert get_deal(deal)["stage"] == "contacted"
    plain.get_by_role("button", name="Lost", exact=True).click()
    plain.get_by_label("Lost reason").select_option("Not a fit")
    plain.get_by_role("button", name="Mark lost").click()
    assert plain.url.endswith(f"/crm/deals/{deal}")
    assert get_deal(deal)["active"] == 0
    context.close()


def test_card_link_opens_the_deal_and_the_card_still_drags(page, deal):  # noqa: F811
    from tests.test_messages_browser import _drag

    page.goto("/crm/pipeline")
    _drag(page, deal, "contacted")
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("to Contacted")
    assert get_deal(deal)["stage"] == "contacted"
    page.locator(f'[data-deal-id="{deal}"]').get_by_role("link", name="Jane Doe", exact=True).click()
    expect(page.get_by_role("heading", level=1)).to_contain_text("Jane Doe")
    assert page.url.endswith(f"/crm/deals/{deal}")
