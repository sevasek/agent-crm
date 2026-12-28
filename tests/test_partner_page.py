"""The partner page: contact details, open deals, activity, people, then Intel (#287)."""
import re

import pytest

from app.services.activities import log_activity
from app.services.auth import generate_csrf_token
from app.services.catalog import create_service
from app.services.deal_fields import define_field, save_values
from app.services.deals import create_deal, get_deal, mark_lost, move_deal
from app.services.partner_metrics import record_snapshot
from app.services.partners import create_partner
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)

expect = playwright_sync.expect


@pytest.fixture()
def company(db):
    return create_partner("Acme", is_company=True, email="hello@example.com", phone="02 5550 1000")


@pytest.fixture()
def person(company):
    return create_partner("Jane Doe", parent_id=company, email="jane@example.com",
                          phone="0491 570 100", title="Owner")


def _deals(partner, count, **fields):
    service = create_service("Consulting", "consulting")
    return [create_deal(partner, service, stage="qualified", next_action="Send the proposal",
                        next_action_date="2026-01-05", value_estimate=4500, tags=["vip", "sydney"], **fields)
            for _ in range(count)]


def _html(client, partner):
    return client.get(f"/contacts/partners/{partner}").text


def test_sections_come_in_working_order(logged_in_client, company, person):
    _deals(company, 1)
    html = _html(logged_in_client, company)
    parts = ['href="mailto:hello@example.com"', 'href="tel:', 'class="deal-card"', "Log activity</h2>",
             "Timeline</h2>", "People in this", "Intel</h2>", 'id="metric_key"']
    places = [html.index(part) for part in parts]
    assert places == sorted(places)
    assert 'href="mailto:jane@example.com"' in html


def test_a_phone_that_cannot_be_dialled_is_still_shown(logged_in_client, db):
    html = _html(logged_in_client, create_partner("Bo Li", phone="ask reception"))
    assert "<li>ask reception</li>" in html and 'href="tel:' not in html


def test_closed_deals_are_folded_away(logged_in_client, person):
    open_deal, won, lost = _deals(person, 3)
    _undo, error = move_deal(won, "won")
    assert error is None
    _deal, error = mark_lost(lost, lost_reason="Not a fit")
    assert error is None
    html = _html(logged_in_client, person)
    cards, closed = html.split("Closed deals (2)</summary>")
    assert cards.count('class="deal-card"') == 1 and f'href="/crm/deals/{open_deal}"' in cards
    closed = closed[:closed.index("</details>")]
    assert set(re.findall(r'href="/crm/deals/(\d+)"', closed)) == {str(won), str(lost)}
    assert ">won</span>" in closed and ">lost</span>" in closed


def test_only_open_deals_look_up_their_campaigns(logged_in_client, person, monkeypatch):
    from app.services import campaigns

    looked_up = []
    monkeypatch.setattr(campaigns, "campaign_links_for_tags", lambda tags: looked_up.append(tags) or [])
    for deal in _deals(person, 3)[1:]:
        mark_lost(deal, lost_reason="Not a fit")
    _html(logged_in_client, person)
    assert len(looked_up) == 1


def test_ladder_leaves_out_lost_deals_and_keeps_won_ones(logged_in_client, person):
    parent = _deals(person, 1)[0]
    children = {name: create_deal(person, create_service(name, name.lower()), parent_deal_id=parent)
                for name in ("Audit", "Training", "Support")}
    mark_lost(children["Audit"], lost_reason="Not a fit")
    _undo, error = move_deal(children["Training"], "won")
    assert error is None
    ladder = re.search(r"ladder:(.*?)</span>", _html(logged_in_client, person), re.S).group(1)
    assert sorted(ladder.replace(",", " ").split()) == ["Support", "Training"]


def test_no_open_deals(logged_in_client, person):
    assert "No deals yet." in _html(logged_in_client, person)
    mark_lost(_deals(person, 1)[0], lost_reason="Not a fit")
    html = _html(logged_in_client, person)
    assert "No open deals." in html and "Closed deals (1)" in html


def test_a_rejected_next_action_shows_on_a_deal_that_has_closed(logged_in_client, person):
    deal = _deals(person, 1)[0]
    mark_lost(deal, lost_reason="Not a fit")
    resp = logged_in_client.post(f"/crm/deals/{deal}/next-action", data={
        "next_action": "Typed", "next_action_date": "soon",
        "csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
    })
    assert resp.status_code == 400
    assert 'value="Typed"' in resp.text and "The next action was not saved." in resp.text


@pytest.mark.parametrize("deals", [0, 1, 6])
@pytest.mark.parametrize("who", ["person", "company"])
def test_deal_and_activity_box_need_no_scrolling(page, company, person, who, deals):  # noqa: F811
    partner = person if who == "person" else company
    _deals(partner, deals)
    for n in range(30):
        log_activity(partner, "note", f"Entry {n}")
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(f"/contacts/partners/{partner}")
    if deals:
        expect(page.locator(".deal-card").first).to_be_in_viewport(ratio=1)
    expect(page.get_by_label("Activity note")).to_be_in_viewport(ratio=1)
    expect(page.get_by_role("button", name="Add", exact=True)).to_be_in_viewport(ratio=1)
    # A long timeline stands beside Intel; it does not push it away from the deals.
    gap = page.evaluate("""() => document.querySelector('.partner-more').getBoundingClientRect().top
                                 - document.querySelector('.partner-deals').getBoundingClientRect().bottom""")
    assert gap < 40


@pytest.mark.parametrize("width", [390, 1023, 1024])
def test_page_does_not_scroll_sideways(page, company, person, width):  # noqa: F811
    # Names with nowhere to break, open and closed.
    define_field(label="Ref", type="text", is_title=True)
    for deal in _deals(company, 2):
        save_values(deal, {"ref": "x" * 70})
    mark_lost(deal, lost_reason="Not a fit")
    record_snapshot(company, "google-rating", "google-maps", numeric_value="4.8")
    page.set_viewport_size({"width": width, "height": 844})
    page.goto(f"/contacts/partners/{company}")
    page.get_by_text("Closed deals (1)").click()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")


@pytest.mark.parametrize("javascript", [True, False])
def test_intel_form_is_closed_and_a_rejected_one_opens_again(page, base_url, person, javascript):  # noqa: F811
    for n in range(30):
        log_activity(person, "note", f"Entry {n}")
    context = page.context.browser.new_context(
        base_url=base_url, java_script_enabled=javascript, viewport={"width": 390, "height": 844})
    context.add_cookies(page.context.cookies())
    tab = context.new_page()
    tab.goto(f"/contacts/partners/{person}")
    metric, number = tab.locator("#metric_key"), tab.locator("#numeric_value")
    expect(metric).to_be_hidden()
    tab.get_by_text("Record a reading by hand").click()
    metric.fill("google-rating")
    number.fill("lots")
    tab.locator("#source").fill("google-maps")
    tab.get_by_role("button", name="Record snapshot").click()
    expect(number).to_have_value("lots")
    expect(metric).to_have_value("google-rating")
    expect(number).to_be_in_viewport()  # far down the page, so the page goes there
    expect(number).to_be_focused()
    number.fill("4.8")
    tab.get_by_role("button", name="Record snapshot").click()
    expect(number).to_be_hidden()
    expect(tab.get_by_role("cell", name="4.8")).to_be_in_viewport()
    expect(tab.get_by_role("link", name="Intel (1)")).to_have_count(1)
    context.close()


@pytest.mark.parametrize("field", ["Next action date", "Activity note"])
def test_a_rejected_date_or_note_is_brought_into_view(page, person, field):  # noqa: F811
    deals = _deals(person, 6)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"/contacts/partners/{person}")
    if field == "Activity note":
        page.get_by_label(field).fill("   ")
        page.get_by_role("button", name="Add", exact=True).click()
        message = "Write a note first."
    else:
        form = page.locator(f'form[action="/crm/deals/{deals[0]}/next-action"]')
        # A date input can't hold a bad date; a browser without one sends text.
        form.locator("[type=date]").evaluate("input => { input.type = 'text'; input.value = 'soon'; }")
        form.get_by_role("button", name="Save").click()
        message = "The next action was not saved."
    expect(page.locator("main [aria-invalid=true]")).to_be_focused()
    expect(page.get_by_text(message)).to_be_in_viewport()


def test_a_browser_reload_never_brings_back_an_old_stage_or_next_action(logged_in_client, company):
    """Firefox refills a reloaded form, so an old value would pass for the saved one."""
    _deals(company, 1)
    html = _html(logged_in_client, company)
    for name in ("stage-form", "next-action-form"):
        assert 'autocomplete="off"' in re.search(rf'<form class="{name}"[^>]*>', html)[0]


@pytest.mark.parametrize("field", ["Next action", "Metric key"])
def test_moving_a_deal_keeps_text_typed_in_another_form(page, person, field):  # noqa: F811
    deal, = _deals(person, 1)
    page.goto(f"/contacts/partners/{person}")
    page.get_by_text("Record a reading by hand").click()
    box, stage = page.get_by_label(field, exact=True), page.get_by_label(f"Stage for deal #{deal}")

    def move(to):
        stage.select_option(to)
        expect(page.get_by_text("Your other changes were saved.")).to_be_visible()

    box.fill("half typed")
    move("contacted")
    expect(box).to_have_value("half typed")
    # Text that came back with an error is not saved either.
    if field == "Next action":
        page.locator(".next-action-form [type=date]").evaluate("input => { input.type = 'text'; input.value = 'soon'; }")
        page.locator(".next-action-form button").click()
        expect(page.get_by_text("The next action was not saved.")).to_be_visible()
    else:
        page.get_by_role("button", name="Record snapshot").click()
        expect(page.locator("#form-error")).to_be_visible()
    move("qualified")
    expect(box).to_have_value("half typed")
    assert get_deal(deal)["stage"] == "qualified"

    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    page.get_by_role("link", name="Edit deal").click()
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]
    expect(box).to_have_value("half typed")
