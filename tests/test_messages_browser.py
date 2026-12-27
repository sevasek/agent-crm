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
    # SortableJS ignores a press on a card that is still sliding from its last drop.
    page.wait_for_function("id => !document.querySelector(`[data-deal-id='${id}']`).animated", arg=deal_id)
    page.mouse.down()
    page.mouse.move(card["x"] + 30, card["y"] + 20, steps=4)
    page.mouse.move(target["x"] + 60, target["y"] + 60, steps=12)
    # SortableJS checks what is under the pointer every 50 ms, if it has moved.
    landed = page.locator(f'#pipeline-col-{stage} [data-deal-id="{deal_id}"]')
    for nudge in range(20):
        if landed.count():
            break
        page.mouse.move(target["x"] + 60 + nudge % 2, target["y"] + 60)
        page.wait_for_timeout(60)
    assert landed.count() == 1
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
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("Reload the page")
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
    status = page.locator("#messages").get_by_role("status")
    expect(status).to_contain_text("to Lost. Lost: Not a fit.")
    expect(_select(page, deal)).to_have_count(0)
    assert get_deal(deal)["active"] == 0

    status.get_by_role("button", name="Undo").click()
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("is back in Qualified")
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
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Logged Won for Jane Doe")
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
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Moved Jane Doe (Consulting) to Contacted.")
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
    expect(plain.locator("#messages").get_by_role("status")).to_contain_text("Lost: Not a fit.")
    assert plain.url.endswith("/crm/pipeline")
    plain.get_by_role("button", name="Undo").click()
    assert get_deal(deal)["stage"] == "qualified"
    context.close()


# ---- A second action before the first one is answered

class Gate:
    """Holds requests, so a test decides when each one is answered."""

    def __init__(self, page, pattern=r"/(stage|call-outcome|remove)$"):
        self.page, self.routes = page, []
        page.route(re.compile(pattern), self.routes.append)

    def answer(self, index, **fulfill):
        for _ in range(100):
            if len(self.routes) > index:
                break
            self.page.wait_for_timeout(30)
        assert len(self.routes) > index, f"request {index + 1} was never sent"
        route = self.routes[index]
        route.fulfill(**fulfill) if fulfill else route.continue_()
        self.page.wait_for_timeout(200)


@pytest.fixture()
def other(deal):
    return deal + 1


@pytest.mark.parametrize("move", ["select", "drag"])
def test_question_is_asked_after_an_earlier_move_redrew_the_card(page, deal, other, move):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    if move == "drag":
        _drag(page, deal, "lost")
        _drag(page, other, "lost")
    else:
        _select(page, deal).select_option("lost")
        _select(page, other).select_option("lost")
    dialog = page.get_by_role("dialog")
    gate.answer(0)
    for index, (name, deal_id) in enumerate((("Jane Doe", deal), ("Bo Li", other))):
        if index:
            gate.answer(2)
        expect(dialog.get_by_role("heading")).to_contain_text(name)
        dialog.get_by_label("Lost reason").select_option("Not a fit")
        dialog.get_by_role("button", name="Mark lost").click()
        gate.answer(index * 2 + 1)
        expect(page.locator("#messages").get_by_role("status")).to_contain_text(f"Moved {name}")
        assert get_deal(deal_id)["active"] == 0
    expect(page.locator(".pipeline-card")).to_have_count(0)


def test_failure_after_an_earlier_move_redrew_the_card_is_shown(page, deal, other):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _drag(page, other, "contacted")
    gate.answer(0)
    gate.answer(1, status=500, body="no")
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("may not have been saved")
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Moved Jane Doe")  # both are told
    expect(_column(page, "contacted")).to_have_count(1)
    expect(_select(page, other)).to_have_value("qualified")
    # The card still works, and the failed drop's position is not sent again.
    _select(page, other).select_option("contacted")
    gate.answer(2)
    assert "position=" not in gate.routes[2].request.post_data
    expect(_column(page, "contacted")).to_have_count(2)


def test_two_quick_moves_of_one_card_both_count(page, deal):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, deal).select_option("proposal")
    gate.answer(0)
    gate.answer(1)
    expect(_select(page, deal)).to_have_value("proposal")
    assert get_deal(deal)["stage"] == "proposal"


def test_call_outcome_and_its_note_survive_a_redrawn_list(page, deal, other):
    page.goto("/actions/calls")
    gate = Gate(page)
    page.locator("tr", has_text="Jane Doe").get_by_role("button", name="Warm").click()
    row = page.locator("tr", has_text="Bo Li")
    row.get_by_label("Call note").fill("Signed today")
    row.get_by_role("button", name="Won").click()
    gate.answer(0)
    gate.answer(1)
    dialog = page.get_by_role("dialog")
    expect(dialog.get_by_role("heading")).to_contain_text("Bo Li")
    page.keyboard.press("Escape")
    expect(row.get_by_label("Call note")).to_have_value("Signed today")
    row.get_by_role("button", name="Won").click()
    gate.answer(2)
    dialog.get_by_role("button", name="Mark won").click()
    gate.answer(3)
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Logged Won for Bo Li")
    expect(row).to_have_count(0)
    assert any("Signed today" in a["body"] for a in list_activities_for_deal(other))


def test_second_question_waits_and_cancelling_puts_each_card_back(page, deal, other):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _drag(page, deal, "lost")
    _drag(page, other, "won")
    dialog = page.get_by_role("dialog")
    # Whatever was sent is answered now, before the first question is.
    page.wait_for_timeout(300)
    sent = len(gate.routes)
    for index in range(sent):
        gate.answer(index)
    expect(dialog.get_by_role("heading")).to_contain_text("Jane Doe")
    page.keyboard.press("Escape")
    if sent == 1:
        gate.answer(1)
    expect(dialog.get_by_role("heading")).to_contain_text("Bo Li")
    page.keyboard.press("Escape")
    expect(_column(page, "qualified")).to_have_count(2)
    expect(_select(page, deal)).to_have_value("qualified")
    expect(_select(page, other)).to_have_value("qualified")


def test_tag_removal_after_a_redraw_takes_the_right_pill(page, deal):
    apply_deal_tags(deal, add=["red", "blue"])
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    page.get_by_label("Remove tag blue").click()
    gate.answer(0)
    gate.answer(1)
    expect(page.get_by_label("Remove tag blue")).to_have_count(0)
    expect(page.get_by_label("Remove tag red")).to_have_count(1)
    assert sorted(tags_for_deal(deal)) == ["red", "vip"]


def test_partner_page_sends_every_move_before_it_reloads(page, deal):
    partner = get_deal(deal)["partner_id"]
    second = create_deal(partner, create_service("Audit", "audit"), stage="qualified")
    page.goto(f"/contacts/partners/{partner}")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, second).select_option("lost")
    gate.answer(0)
    gate.answer(1)
    page.get_by_role("dialog").get_by_text("Cancel").click()
    expect(page.locator(f'.deal-card:has([aria-label="Stage for deal #{deal}"]) .pill').nth(1)).to_have_text(
        re.compile("contacted", re.I))
    expect(_select(page, second)).to_have_value("qualified")
    assert get_deal(deal)["stage"] == "contacted"


def test_unsent_moves_hold_the_page_open(page, deal, other):
    page.goto("/crm/pipeline")
    Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, other).select_option("contacted")
    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.accept()))
    page.goto("/crm/deals")
    assert asked == ["beforeunload"]


@pytest.mark.parametrize("control", ["Calls", "Settings", "Logout"])
def test_staying_after_a_menu_click_still_sends_the_unsent_moves(page, deal, other, control):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, other).select_option("contacted")
    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    page.get_by_role("navigation", name="Main").get_by_text(control, exact=True).click(no_wait_after=True)
    gate.answer(0)
    gate.answer(1)
    assert asked == ["beforeunload"]
    expect(_column(page, "contacted")).to_have_count(2)
    assert get_deal(deal)["stage"] == get_deal(other)["stage"] == "contacted"
    # Nothing is waiting any more, so the menu works without a question.
    page.get_by_role("navigation", name="Main").get_by_text(control, exact=True).click()
    page.wait_for_url(re.compile("login" if control == "Logout" else control.lower()))
    assert asked == ["beforeunload"]


def test_dismiss_stays_beside_the_text_on_a_phone(page, deal):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/crm/pipeline")
    _select(page, deal).select_option("contacted")
    text = page.locator(".message-text").bounding_box()
    dismiss = page.get_by_label("Dismiss message").bounding_box()
    assert dismiss["x"] >= text["x"] + text["width"]
    assert dismiss["y"] < text["y"] + 24
