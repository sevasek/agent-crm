"""app.js in a real browser: failed requests, the Won/Lost dialog, Undo."""
import re
import shutil
from pathlib import Path

import pytest

from app.services.activities import list_activities_for_deal
from app.services.catalog import create_service
from app.services.deal_tags import apply_deal_tags, tags_for_deal
from app.services.deals import create_deal, get_deal, list_deals, mark_lost
from app.services.offers import create_offer
from app.services.partners import create_partner
from app.services.pipeline_stages import create_stage, list_stages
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
    # SortableJS ignores a press on a card that is still sliding into place.
    page.wait_for_function("id => !document.querySelector(`[data-deal-id='${id}']`).animated", arg=deal_id)
    card = page.locator(f'[data-deal-id="{deal_id}"]').bounding_box()
    target = page.locator(f"#pipeline-col-{stage}").bounding_box()
    page.mouse.move(card["x"] + 5, card["y"] + 5)
    page.mouse.down()
    page.mouse.move(card["x"] + 30, card["y"] + 20, steps=4)
    page.mouse.move(target["x"] + 60, target["y"] + 60, steps=12)
    # SortableJS checks what is under the pointer every 50 ms, if it has moved.
    # The drop point is the top of the column.
    landed = page.locator(f'#pipeline-col-{stage} .pipeline-card:first-child[data-deal-id="{deal_id}"]')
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
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("the change to Jane Doe may not have been saved")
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
    page.goto("/crm/deals")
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
        if fulfill:
            route.fulfill(**fulfill)
        else:
            route.continue_()
            route.request.response()  # the app has answered, so it has saved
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
    page.wait_for_timeout(700)  # a click straight after a redraw is ignored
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
    page.goto(f"/actions/deals/{deal}/call")
    gate = Gate(page)
    page.get_by_role("button", name="No answer").click()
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


def _calls(deal_id):
    return [a["body"] for a in list_activities_for_deal(deal_id) if a["type"] == "call"]


@pytest.mark.parametrize("where", ["list", "page"])
@pytest.mark.parametrize("outcome", ["No answer", "Warm", "Won", "Lost"])
def test_double_click_logs_one_call(page, deal, outcome, where):
    page.goto("/actions/calls" if where == "list" else f"/actions/deals/{deal}/call")
    gate = Gate(page)
    row = page.locator("tr", has_text="Jane Doe") if where == "list" else page
    row.get_by_role("button", name=outcome, exact=True).dblclick()
    gate.answer(0)
    dialog = page.get_by_role("dialog")
    if outcome in ("Won", "Lost"):
        if outcome == "Lost":
            dialog.get_by_label("Lost reason").select_option("Not a fit")
        dialog.get_by_role("button", name=f"Mark {outcome.lower()}").click()
        gate.answer(1)
    expect(page.locator(".message")).to_contain_text(f"Logged {outcome} for Jane Doe")
    page.wait_for_timeout(300)  # a second one would be sent now
    assert len(gate.routes) == (2 if outcome in ("Won", "Lost") else 1)
    expect(dialog).to_be_hidden()
    expect(page.locator(".message")).to_have_count(1)
    assert len(_calls(deal)) == 1


def test_question_stays_away_after_a_double_click_and_cancel(page, deal):
    page.goto(f"/actions/deals/{deal}/call")
    gate = Gate(page)
    page.get_by_role("button", name="Won", exact=True).dblclick()
    gate.answer(0)
    page.keyboard.press("Escape")
    page.wait_for_timeout(300)
    expect(page.get_by_role("dialog")).to_be_hidden()
    assert len(gate.routes) == 1 and not _calls(deal)


def test_moving_a_deal_away_and_back_is_not_a_repeat(page, deal):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    for stage in ("contacted", "proposal", "contacted"):
        _select(page, deal).select_option(stage)
    for index in range(3):
        gate.answer(index)
    expect(_column(page, "contacted")).to_have_count(1)
    assert get_deal(deal)["stage"] == "contacted"


@pytest.fixture()
def two_deals_page(page, deal):
    """A partner page, which reloads after a move, with two deals on it."""
    partner = get_deal(deal)["partner_id"]
    second = create_deal(partner, create_service("Audit", "audit"), stage="qualified")
    page.goto(f"/contacts/partners/{partner}")
    return page, deal, second


@pytest.mark.parametrize("failing", [0, 1])
def test_partner_page_keeps_an_error_when_the_other_move_works(two_deals_page, failing):
    page, *deals = two_deals_page
    gate = Gate(page)
    for deal_id in deals:
        _select(page, deal_id).select_option("contacted")
    for index in (0, 1):
        gate.answer(index, **({"status": 500} if index == failing else {}))
    page.wait_for_timeout(500)
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("may not have been saved")
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("other changes were saved")
    expect(_select(page, deals[failing])).to_have_value("qualified")
    expect(_select(page, deals[1 - failing])).to_have_value("contacted")
    # The next move, with nothing failing, reloads the page as usual.
    _select(page, deals[failing]).select_option("contacted")
    gate.answer(2)
    expect(page.get_by_role("alert").locator(".message")).to_have_count(0)
    expect(page.locator(".pill-stage", has_text="Contacted")).to_have_count(2)


def test_partner_page_shows_both_messages_after_two_moves(two_deals_page):
    page, first, second = two_deals_page
    gate = Gate(page)
    _select(page, first).select_option("contacted")
    _select(page, second).select_option("proposal")
    gate.answer(0)
    gate.answer(1)
    messages = page.locator("#messages").get_by_role("status").locator(".message")
    expect(messages).to_have_count(2)
    messages.filter(has_text="Consulting").get_by_role("button", name="Undo").click()
    expect(messages).to_contain_text("Undone")
    assert (get_deal(first)["stage"], get_deal(second)["stage"]) == ("qualified", "proposal")


def test_change_to_a_card_that_has_gone_is_reported_and_the_rest_are_sent(page, deal, other):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    asked = []
    page.on("dialog", lambda d: (asked.append(d.type), d.dismiss()))
    _select(page, deal).select_option("lost")
    _select(page, deal).select_option("contacted")
    _select(page, other).select_option("contacted")
    gate.answer(0)
    dialog = page.get_by_role("dialog")
    dialog.get_by_label("Lost reason").select_option("Not a fit")
    dialog.get_by_role("button", name="Mark lost").click()
    gate.answer(1)
    gate.answer(2)
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("Not saved: the change to Jane Doe.")
    expect(_column(page, "contacted")).to_have_count(1)
    assert get_deal(other)["stage"] == "contacted"
    assert asked == []


def test_note_for_a_call_that_has_left_the_list_is_shown(page, deal, other):
    page.goto("/actions/calls")
    gate = Gate(page)
    page.locator("tr", has_text="Jane Doe").get_by_role("button", name="No answer").click()
    row = page.locator("tr", has_text="Bo Li")
    row.get_by_label("Call note").fill("Ring after 5")
    row.get_by_role("button", name="Warm").click()
    mark_lost(other, lost_reason="Not a fit")
    gate.answer(0)
    expect(page.get_by_role("alert").locator(".message")).to_contain_text(
        re.compile("Not saved: the change to Bo Li.*Your note was: Ring after 5"))
    assert len(gate.routes) == 1


def test_a_move_that_the_browser_aborts_is_reported(page, deal, other):
    """The Stop button, for example. The server may have the move already."""
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, other).select_option("contacted")
    page.evaluate("window.stop()")
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("may not have been saved")
    expect(_select(page, deal)).to_have_value("qualified")
    gate.answer(1)  # the next one still goes out
    expect(_column(page, "contacted")).to_have_count(1)


def test_moves_not_sent_before_leaving_are_reported_after_back(base_url, page, deal, other):
    """With the browser's back/forward cache, Back shows this same page again.

    Playwright's default, the headless shell, has no such cache, so name the full Chromium."""
    chromium = page.context.browser.browser_type
    browser = chromium.launch(
        executable_path=chromium.executable_path if Path(chromium.executable_path).exists() else shutil.which("chromium"),
        ignore_default_args=["--disable-back-forward-cache"])
    context = browser.new_context(base_url=base_url, storage_state=page.context.storage_state())
    page = context.new_page()
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, other).select_option("contacted")
    page.on("dialog", lambda d: d.accept())
    page.goto("/crm/deals")
    page.evaluate("history.back()")  # go_back() waits for a load that never comes
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("Not saved: the change to Bo Li.")
    expect(_select(page, other)).to_have_value("qualified")
    gate.answer(0)  # sent before leaving, so the browser still delivers its answer
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Moved Jane Doe")
    assert len(gate.routes) == 1
    browser.close()


@pytest.mark.parametrize("where", ["partner page", "board"])
@pytest.mark.parametrize("failing", [0, 1])
def test_dropdown_shows_what_was_saved_when_one_of_two_quick_moves_fails(page, deal, failing, where):
    page.goto("/crm/pipeline" if where == "board" else f"/contacts/partners/{get_deal(deal)['partner_id']}")
    gate = Gate(page)
    _select(page, deal).select_option("contacted")
    _select(page, deal).select_option("proposal")
    for index in (0, 1):
        gate.answer(index, **({"status": 500} if index == failing else {}))
    saved = get_deal(deal)["stage"]
    assert saved == ("proposal" if failing == 0 else "contacted")
    expect(_select(page, deal)).to_have_value(saved)
    if failing == 1:  # choosing it again must send it again
        _select(page, deal).select_option("proposal")
        gate.answer(2)
        assert get_deal(deal)["stage"] == "proposal"


def test_partner_page_shows_a_confirmed_stage_when_the_next_move_fails(two_deals_page):
    page, deal, _second = two_deals_page
    gate = Gate(page)
    _select(page, deal).select_option("won")
    _select(page, deal).select_option("contacted")
    gate.answer(0)
    page.get_by_role("dialog").get_by_role("button", name="Mark won").click()
    gate.answer(1)
    gate.answer(2, status=500)
    assert get_deal(deal)["stage"] == "won"
    expect(_select(page, deal)).to_have_value("won")


def test_dragging_a_card_to_the_top_twice_sends_both(page, deal, other):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    for deal_id in (deal, other, deal):
        _drag(page, deal_id, "contacted")
    sent = [gate.answer(index) or gate.routes[index].request.post_data for index in range(3)]
    assert all("stage=contacted" in body and "position=0" in body for body in sent)
    assert [d["id"] for d in list_deals(stage="contacted", order="board")] == [deal, other]
    expect(_column(page, "contacted").first).to_have_attribute("data-deal-id", str(deal))


# ---- Definitions > Stages: drag to reorder

def _stage_rows(page):
    return page.locator("#stage-rows tr").evaluate_all("rows => rows.map(r => r.dataset.id)")


def test_dragging_a_stage_saves_the_order(page, deal):
    page.goto("/definitions/stages")
    before = _stage_rows(page)
    page.locator("tr[data-id=new] .drag-handle").drag_to(page.locator("tr[data-id=qualified]"))
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("Saved the stage order.")
    after = _stage_rows(page)
    assert after != before and sorted(after) == sorted(before) and after[0] != "new"
    assert [s["key"] for s in list_stages()] == after
    expect(page.get_by_label("Move New up")).to_be_enabled()


@pytest.mark.parametrize("failure", [*FAILURES, "stale"])
def test_a_failed_stage_drag_goes_back_and_says_so(page, deal, failure):
    page.goto("/definitions/stages")
    before = _stage_rows(page)
    if failure == "stale":
        create_stage("demo", "Demo")
    else:
        page.route(re.compile(r"/stages/order$"), FAILURES[failure])
    for _ in range(2):  # and it can be tried again
        page.locator("tr[data-id=new] .drag-handle").drag_to(page.locator("tr[data-id=qualified]"))
        alert = page.get_by_role("alert").locator(".message")
        expect(alert).to_contain_text(
            "the order was not saved" if failure == "stale" else "the change to the stage order may not have been saved")
        page.wait_for_function("want => [...document.querySelectorAll('#stage-rows tr')].map(r => r.dataset.id).join() === want",
                               arg=",".join(before))
        alert.get_by_label("Dismiss message").click()
        page.wait_for_timeout(200)
    assert [s["key"] for s in list_stages() if s["key"] != "demo"] == before


# ---- Used before the scripts have run

def _open_without_scripts(page, url, script):
    """Open `url` with `script` held back. Returns a function that lets it through."""
    held = []
    page.route(re.compile(re.escape(script)), held.append)
    page.goto(url, wait_until="commit")
    page.locator("main").wait_for()

    def release():
        while not held:
            page.wait_for_timeout(20)
        held.pop().continue_()
        page.wait_for_load_state("load")
    return release


@pytest.mark.parametrize("script", ["app.js", "htmx.min.js"])
@pytest.mark.parametrize("where", ["board", "partner", "deal"])
def test_a_stage_chosen_while_the_page_loads_is_saved(page, deal, where, script):
    url = {"board": "/crm/pipeline", "deal": f"/crm/deals/{deal}",
           "partner": f"/contacts/partners/{get_deal(deal)['partner_id']}"}[where]
    release = _open_without_scripts(page, url, script)
    menu = page.locator("#deal-stage") if where == "deal" else _select(page, deal)
    menu.select_option("proposal")
    release()
    expect(page.get_by_role("status").locator(".message")).to_contain_text("Moved Jane Doe")
    assert get_deal(deal)["stage"] == "proposal"
    moves = [a for a in list_activities_for_deal(deal) if a["body"].startswith("Stage changed")]
    assert len(moves) == 1


def test_won_chosen_while_the_page_loads_still_asks(page, deal):
    release = _open_without_scripts(page, "/crm/pipeline", "app.js")
    _select(page, deal).select_option("won")
    release()
    expect(page.get_by_role("dialog", name="Mark Jane Doe (Consulting) as won?")).to_be_visible()
    assert get_deal(deal)["stage"] == "qualified"


def test_a_filter_chosen_while_the_page_loads_is_applied(page, deal):
    release = _open_without_scripts(page, "/crm/deals", "app.js")
    page.locator(".list-filters select[name=stage]").select_option("proposal")
    release()
    expect(page.locator("#results")).to_contain_text("No deals match these filters")
    expect(page).to_have_url(re.compile("stage=proposal"))


@pytest.mark.parametrize("where", ["board", "partner", "deal", "call"])
def test_back_does_not_send_a_choice_that_the_browser_restored(page, deal, where):
    create_offer("Audit")
    url = {"board": "/crm/pipeline", "deal": f"/crm/deals/{deal}", "call": f"/actions/deals/{deal}/call",
           "partner": f"/contacts/partners/{get_deal(deal)['partner_id']}"}[where]
    scripts = re.compile(r"/(app|htmx\.min)\.js")
    page.route(scripts, lambda route: route.abort())
    page.goto(url)
    menu = page.locator("select[data-autosubmit]").first
    saved = menu.input_value()
    menu.select_option(index=1 if menu.evaluate("e => e.selectedIndex") != 1 else 2)
    page.goto("/today")
    page.unroute(scripts)
    sent = []
    page.on("request", lambda request: sent.append(request.url) if request.method == "POST" else None)
    page.go_back()
    page.wait_for_function("window.htmx")
    page.wait_for_timeout(300)
    assert sent == []
    expect(menu).to_have_value(saved)
