"""app.js in a real browser: failed requests, the Won/Lost dialog, Undo."""
import re

import pytest

from app.services.activities import list_activities_for_deal
from app.services.catalog import create_service
from app.services.deal_tags import apply_deal_tags, tags_for_deal
from app.services.deals import create_deal, get_deal
from app.services.partners import create_partner
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)

expect = playwright_sync.expect


@pytest.fixture()
def deal(logged_in_client):
    pid = create_partner("Jane Doe", email="jane@example.com", phone="555-0100")
    sid = create_service("Consulting", "consulting")
    deal_id = create_deal(pid, sid, stage="qualified")
    apply_deal_tags(deal_id, add=["vip"])
    create_deal(create_partner("Bo Li", phone="555-0101"), sid, stage="qualified")
    return deal_id


def _select(page, deal_id):
    return page.get_by_label(f"Stage for deal #{deal_id}")


def _drag(page, deal_id, stage):
    """SortableJS runs with forceFallback, so plain mouse moves drive it."""
    page.set_viewport_size({"width": 1900, "height": 900})
    card = page.locator(f'[data-deal-id="{deal_id}"]').bounding_box()
    target = page.locator(f"#pipeline-col-{stage}").bounding_box()
    page.mouse.move(card["x"] + 5, card["y"] + 5)
    page.mouse.down()
    page.mouse.move(card["x"] + 30, card["y"] + 20, steps=4)
    page.mouse.move(target["x"] + 60, target["y"] + 60, steps=12)
    page.mouse.up()


def _column(page, stage):
    return page.locator(f"#pipeline-col-{stage} .pipeline-card")


FAILURES = {
    "500": lambda route: route.fulfill(status=500, body="Internal Server Error"),
    "network": lambda route: route.abort(),
}


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize("move", ["select", "drag"])
def test_failed_move_puts_the_card_back_and_says_why(page, deal, move, failure):
    page.goto("/crm/pipeline")
    page.route(re.compile(r"/stage$"), FAILURES[failure])
    if move == "select":
        _select(page, deal).select_option("contacted")
    else:
        _drag(page, deal, "contacted")
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("may not have been saved")
    expect(_select(page, deal)).to_have_value("qualified")
    expect(_column(page, "contacted")).to_have_count(0)
    # Back in its own place, above the other card.
    assert _column(page, "qualified").first.get_attribute("data-deal-id") == str(deal)


def test_expired_token_is_an_error_on_the_board(page, deal):
    page.goto("/crm/pipeline")
    page.evaluate("document.querySelectorAll('[name=csrf_token]').forEach(i => i.value = 'old')")
    _select(page, deal).select_option("contacted")
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("expired")
    expect(_select(page, deal)).to_have_value("qualified")


def test_failed_tag_removal_and_call_outcome_say_so(page, deal):
    page.route(re.compile(r"/(remove|call-outcome)$"), FAILURES["500"])
    page.goto("/crm/pipeline")
    page.get_by_label("Remove tag vip").click()
    expect(page.get_by_role("alert").locator(".message")).to_be_visible()
    expect(page.get_by_label("Remove tag vip")).to_be_visible()
    assert tags_for_deal(deal) == ["vip"]

    page.goto("/actions/calls")
    row = page.locator("tr", has_text="Jane Doe")
    row.get_by_label("Call note").fill("Keep me")
    row.get_by_role("button", name="Warm").click()
    expect(page.get_by_role("alert").locator(".message")).to_be_visible()
    expect(row.get_by_label("Call note")).to_have_value("Keep me")


def test_drag_to_lost_asks_then_moves_and_undo_puts_it_back(page, deal):
    page.goto("/crm/pipeline")
    _drag(page, deal, "lost")
    dialog = page.get_by_role("dialog", name="Mark Jane Doe (Consulting) as lost?")
    expect(dialog).to_be_visible()
    page.keyboard.press("Escape")
    expect(dialog).to_be_hidden()
    expect(_select(page, deal)).to_have_value("qualified")
    assert _column(page, "qualified").first.get_attribute("data-deal-id") == str(deal)
    assert get_deal(deal)["active"] == 1

    _drag(page, deal, "lost")
    dialog.get_by_role("button", name="Mark lost").click()  # no reason: the browser stops it
    expect(dialog).to_be_visible()
    dialog.get_by_label("Lost reason").select_option("Not a fit")
    dialog.get_by_role("button", name="Mark lost").click()
    status = page.get_by_role("status")
    expect(status).to_contain_text("to Lost. Lost: Not a fit.")
    expect(_select(page, deal)).to_have_count(0)
    assert get_deal(deal)["active"] == 0

    status.get_by_role("button", name="Undo").click()
    expect(page.get_by_role("status")).to_contain_text("is back in Qualified")
    expect(_select(page, deal)).to_have_value("qualified")


def test_won_from_the_call_list_waits_for_an_answer(page, deal):
    page.goto("/actions/calls")
    row = page.locator("tr", has_text="Jane Doe")
    row.get_by_label("Call note").fill("Signed")
    row.get_by_role("button", name="Won").click()
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_text("Cancel")).to_be_focused()
    dialog.get_by_text("Cancel").click()
    expect(dialog).to_be_hidden()
    assert get_deal(deal)["stage"] == "qualified"
    expect(row.get_by_label("Call note")).to_have_value("Signed")

    row.get_by_role("button", name="Won").click()
    dialog.get_by_role("button", name="Mark won").click()
    expect(page.get_by_role("status")).to_contain_text("Logged Won for Jane Doe")
    expect(page.locator("#calls-table")).to_have_count(1)
    expect(row).to_have_count(0)
    assert get_deal(deal)["stage"] == "won"
    assert any("Signed" in a["body"] for a in list_activities_for_deal(deal))


def test_partner_page_select_asks_and_then_shows_the_message(page, deal):
    page.goto(f"/contacts/partners/{get_deal(deal)['partner_id']}")
    _select(page, deal).select_option("lost")
    page.get_by_role("dialog").get_by_text("Cancel").click()
    expect(_select(page, deal)).to_have_value("qualified")
    _select(page, deal).select_option("contacted")
    expect(page.get_by_role("status")).to_contain_text("Moved Jane Doe (Consulting) to Contacted.")
    expect(_select(page, deal)).to_have_value("contacted")
    page.get_by_label("Dismiss message").click()
    expect(page.locator(".message")).to_have_count(0)


def test_everything_works_without_javascript(page, base_url, deal):  # noqa: F811
    context = page.context.browser.new_context(base_url=base_url, java_script_enabled=False)
    context.add_cookies(page.context.cookies())
    plain = context.new_page()
    plain.goto("/crm/pipeline")
    _select(plain, deal).select_option("lost")
    plain.locator(f'[data-deal-id="{deal}"]').get_by_role("button", name="Move", exact=True).click()
    expect(plain.get_by_role("heading", level=1)).to_have_text("Mark Jane Doe (Consulting) as lost?")
    plain.get_by_label("Lost reason").select_option("Not a fit")
    plain.get_by_role("button", name="Mark lost").click()
    expect(plain.get_by_role("status")).to_contain_text("Lost: Not a fit.")
    assert plain.url.endswith("/crm/pipeline")
    plain.get_by_role("button", name="Undo").click()
    assert get_deal(deal)["stage"] == "qualified"
    context.close()
