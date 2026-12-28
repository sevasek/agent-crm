"""The board and the call list in a real browser when they are redrawn: after
an action on another row, and by the live refresh."""
import re
from datetime import datetime, timedelta

import pytest

from app.routers import admin
from app.routers import auth as auth_router
from app.services import auth
from app.services.deal_fields import define_field, save_values
from app.services.deal_tags import apply_deal_tags
from app.services.deals import create_deal, get_deal, mark_lost, move_deal
from app.services.partners import create_partner, update_partner
from app.services.pipeline_stages import create_stage
from tests.conftest import seed_key
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_messages_browser import Gate, _calls, _column, _drag, _select, deal, other  # noqa: F401

expect = playwright_sync.expect


def _row(page, name):
    return page.locator("#calls-table tr", has_text=name)


def _note(page, name):
    return _row(page, name).get_by_label("Call note")


def _status(page):
    return page.locator("#messages").get_by_role("status")


# ---- Another row's outcome redraws the call list (#317)

def test_a_typed_note_and_the_focus_survive_another_rows_outcome(page, deal, other):
    page.goto("/actions/calls")
    gate = Gate(page)
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    _note(page, "Bo Li").fill("Ring after 5")
    page.keyboard.press("ArrowLeft")
    gate.answer(0)
    expect(_status(page)).to_contain_text("Logged No answer")
    expect(_note(page, "Bo Li")).to_have_value("Ring after 5")
    expect(_note(page, "Bo Li")).to_be_focused()
    page.keyboard.type("0")
    expect(_note(page, "Bo Li")).to_have_value("Ring after 05")
    page.wait_for_timeout(700)  # a click straight after a redraw is ignored
    _row(page, "Bo Li").get_by_role("button", name="No answer").click()
    gate.answer(1)
    assert any("Ring after 05" in body for body in _calls(other))
    # That note is logged now, so it does not stay for the next call.
    expect(_note(page, "Bo Li")).to_have_value("")


def test_a_note_edited_after_the_click_or_a_failed_call_is_kept(page, deal, other):
    page.goto("/actions/calls")
    gate = Gate(page)
    jane = _row(page, "Jane Doe").get_by_role("button", name="No answer")
    _note(page, "Jane Doe").fill("First")
    jane.click()
    _note(page, "Jane Doe").fill("Second")
    gate.answer(0)
    expect(_note(page, "Jane Doe")).to_have_value("Second")
    page.wait_for_timeout(700)
    jane.click()
    gate.answer(1, status=500)
    page.wait_for_timeout(700)
    _row(page, "Bo Li").get_by_role("button", name="No answer").click()
    gate.answer(2)
    expect(_note(page, "Jane Doe")).to_have_value("Second")


def test_a_note_whose_deal_left_the_list_is_shown(page, deal, other):
    page.goto("/actions/calls")
    _note(page, "Bo Li").fill("Ring after 5")
    mark_lost(other, lost_reason="Not a fit")
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    expect(page.get_by_role("alert").locator(".message")).to_contain_text(
        re.compile("Bo Li.*no longer on this list.*Ring after 5"))


# ---- A slow double-click on a call outcome (#315)

@pytest.mark.parametrize("outcome", ["No answer", "Warm"])
@pytest.mark.parametrize("pause", [0, 300])  # before and after the message pushes the list down
@pytest.mark.parametrize("clicks", [1, 2])  # whether the browser calls it a double-click
def test_a_second_click_after_the_list_is_redrawn_logs_nothing(page, deal, other, outcome, pause, clicks):
    service = get_deal(deal)["service_id"]
    deals = [deal, other] + [
        create_deal(create_partner(f"Person {i}", phone=f"555-020{i}"), service, stage="qualified") for i in range(3)]
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto("/actions/calls")
    box = _row(page, "Person 0").get_by_role("button", name=outcome).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    with page.expect_response(re.compile("call-outcome")):
        page.mouse.down()
        page.mouse.up()
    page.wait_for_function("performance.getEntriesByType('resource').some(r => r.name.endsWith('call-outcome'))")
    page.wait_for_timeout(pause)
    page.mouse.down(click_count=clicks)
    page.mouse.up(click_count=clicks)
    page.wait_for_timeout(300)
    assert [len(_calls(d)) for d in deals] == [0, 0, 1, 0, 0]
    alert = page.get_by_role("alert").locator(".message")
    if clicks == 1:
        expect(alert).to_contain_text("list had just changed")
        page.wait_for_timeout(500)
        _row(page, "Person 1").get_by_role("button", name=outcome).click()
        expect(_status(page)).to_contain_text("for Person 1")


# ---- A card that was moved elsewhere (#326)

@pytest.mark.parametrize("move", ["select", "drag"])
def test_moving_a_card_that_was_moved_elsewhere_leaves_one_copy(page, deal, other, move):
    page.goto("/crm/pipeline")
    move_deal(deal, "contacted")
    if move == "select":
        _select(page, deal).select_option("proposal")
    else:
        _drag(page, deal, "proposal")
    expect(_status(page)).to_contain_text("to Proposal")
    expect(_select(page, deal)).to_have_count(1)
    expect(_column(page, "proposal")).to_have_count(1)
    expect(page.locator("#pipeline-col-qualified h2")).to_have_text("Qualified (1)")


# ---- Live refresh (#291)

BOARD, CALLS = "/crm/pipeline", "/actions/calls"


def _open(page, url):
    page.clock.install()  # a test moves the time on itself
    page.goto(url)


def _is_check(request):
    return "x-live-version" in request.headers


def _tick(page):
    """20 seconds later: the check and its answer. Returns the HTTP status."""
    with page.expect_response(lambda r: _is_check(r.request)) as answer:
        page.clock.run_for(20_000)
    answer.value.finished()
    page.wait_for_timeout(100)
    return answer.value.status


def _checks(page):
    """The checks sent from now on."""
    sent = []
    page.on("request", lambda r: sent.append(r) if _is_check(r) else None)
    return sent


def test_changes_through_the_api_show_on_an_open_board(page, client, deal, other):
    seed_key("live-key")
    _open(page, BOARD + "?q=555-0100")
    assert _tick(page) == 204  # nothing has changed
    answer = client.put(f"/api/v1/deals/{deal}/stage", json={"stage": "contacted"}, headers={"X-API-Key": "live-key"})
    assert answer.status_code == 200, answer.text
    assert _tick(page) == 200
    expect(_column(page, "contacted")).to_have_count(1)
    expect(_select(page, deal)).to_have_value("contacted")
    expect(page.locator(".pipeline-card")).to_have_count(1)  # the filter still holds
    apply_deal_tags(deal, add=["fresh"])
    update_partner(get_deal(deal)["partner_id"], name="Janet Doe")
    define_field(label="Room", type="text", show_on_card=True)
    save_values(deal, {"room": "Attic"})
    create_stage("demo", "Demo")
    assert _tick(page) == 200
    card = page.locator(f'[data-deal-id="{deal}"]')
    for text in ("fresh", "Janet Doe", "Room: Attic"):
        expect(card).to_contain_text(text)
    expect(page.locator("#pipeline-col-demo")).to_be_visible()
    expect(page.locator(".message")).to_have_count(0)
    # The redrawn card still works.
    _drag(page, deal, "proposal")
    expect(_status(page)).to_contain_text("to Proposal")
    assert get_deal(deal)["stage"] == "proposal"


def test_the_call_list_updates_and_keeps_notes_and_the_focus(page, deal, other):
    _open(page, CALLS)
    _note(page, "Bo Li").fill("Ring after 5")
    link = _row(page, "Bo Li").get_by_role("link", name="Call view")
    link.focus()
    service = get_deal(deal)["service_id"]
    create_deal(create_partner("Ann Ray", phone="555-0102"), service, stage="qualified", value_estimate=9000)
    assert _tick(page) == 200
    expect(_row(page, "Ann Ray")).to_have_count(1)
    expect(_note(page, "Bo Li")).to_have_value("Ring after 5")
    expect(link).to_be_focused()
    # Its deal leaves the list: the row stays while it holds a typed note.
    mark_lost(other, lost_reason="Not a fit")
    assert _tick(page) == 200
    expect(_note(page, "Bo Li")).to_have_value("Ring after 5")
    _note(page, "Bo Li").fill("")
    link.focus()
    assert _tick(page) == 200
    expect(_row(page, "Bo Li")).to_have_count(0)
    expect(page.locator("#calls-table")).to_be_focused()


def test_a_click_just_after_a_refresh_does_not_log_a_call(page, deal, other):
    _open(page, CALLS)
    mark_lost(deal, lost_reason="Not a fit")
    _tick(page)
    _row(page, "Bo Li").get_by_role("button", name="Warm").click()
    _row(page, "Bo Li").get_by_role("button", name="Warm").click()
    page.wait_for_timeout(200)
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("list had just changed")  # said once
    assert _calls(other) == []


WAITS = "This page has changed, but waits for you to finish"


@pytest.mark.parametrize("doing", ["dragging", "menu", "dialog", "typing", "saving", "hidden"])
def test_nothing_is_redrawn_while_busy(page, deal, other, doing):
    _open(page, CALLS if doing == "typing" else BOARD)
    page.set_viewport_size({"width": 1900, "height": 900})
    _count_redraws(page)
    checks = _checks(page)
    gate = Gate(page) if doing == "saving" else None
    if doing == "dragging":
        box = page.locator(f'[data-deal-id="{deal}"]').bounding_box()
        page.mouse.move(box["x"] + 5, box["y"] + 5)
        page.mouse.down()
        page.mouse.move(box["x"] + 60, box["y"] + 60, steps=5)
        expect(page.locator(".sortable-drag")).to_have_count(1)
    elif doing == "menu":
        _select(page, deal).focus()
        page.keyboard.press("ArrowDown")
    elif doing == "dialog":
        _select(page, deal).select_option("won")
        expect(page.get_by_role("dialog")).to_be_visible()
    elif doing == "typing":
        _note(page, "Jane Doe").focus()
    elif doing == "saving":
        _select(page, deal).select_option("contacted")
    else:
        page.evaluate("Object.defineProperty(document, 'hidden', {value: true, configurable: true})")
    move_deal(other, "nurture")
    if doing in ("dialog", "saving", "hidden"):  # nothing to gain from asking
        page.clock.run_for(40_000)  # a save gives up after 60
        page.wait_for_timeout(200)
        assert checks == []
    else:
        for said in (0, 0, 1):  # it never waits for more than a minute without saying so
            _tick(page)
            expect(page.get_by_text(WAITS)).to_have_count(said)
    assert page.evaluate("redraws") == 0
    if doing == "typing":
        expect(_note(page, "Jane Doe")).to_be_focused()
        page.evaluate("document.activeElement.blur()")
    elif doing == "dragging":
        expect(page.locator(".sortable-drag")).to_have_count(1)
        page.mouse.up()
        page.wait_for_timeout(300)
    elif doing in ("menu", "dialog"):
        page.keyboard.press("Escape")  # the menu keeps the focus, but is closed
        page.wait_for_timeout(200)
    elif doing == "saving":
        gate.answer(0)
    else:
        page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
    if doing not in ("hidden", "dialog"):  # these look at once
        _tick(page)
    if doing == "typing":
        expect(_row(page, "Bo Li")).to_have_count(0)
    else:
        expect(_column(page, "nurture")).to_have_count(1)
    expect(page.get_by_text(WAITS)).to_have_count(0)
    if doing == "menu":
        expect(_select(page, deal)).to_be_focused()


@pytest.mark.parametrize("doing", ["dragging", "saving"])
def test_an_answer_that_comes_during_an_action_is_not_used(page, deal, other, doing):
    _open(page, BOARD)
    page.set_viewport_size({"width": 1900, "height": 900})
    held = []

    def hold(route):
        held.append((route, route.fetch())) if _is_check(route.request) else route.fallback()

    page.route(re.compile("/crm/pipeline"), hold)
    move_deal(other, "nurture")
    page.clock.run_for(20_000)
    page.wait_for_timeout(300)
    assert len(held) == 1
    if doing == "dragging":
        box = page.locator(f'[data-deal-id="{deal}"]').bounding_box()
        page.mouse.move(box["x"] + 5, box["y"] + 5)
        page.mouse.down()
        page.mouse.move(box["x"] + 60, box["y"] + 60, steps=5)
        held[0][0].fulfill(response=held[0][1])
        page.wait_for_timeout(200)
        expect(page.locator(".sortable-drag")).to_have_count(1)
        page.mouse.up()
        expect(_column(page, "qualified")).to_have_count(2)
    else:  # it was asked before the move, so it would put the card back
        _select(page, deal).select_option("contacted")
        expect(_status(page)).to_contain_text("to Contacted")
        page.wait_for_timeout(200)
        expect(_column(page, "contacted")).to_have_count(1)
        expect(_column(page, "qualified")).to_have_count(1 if _column(page, "nurture").count() else 0)
    page.unroute(re.compile("/crm/pipeline"))
    _tick(page)
    expect(_column(page, "nurture")).to_have_count(1)


def test_a_refused_move_of_a_lost_deal_takes_the_card_away_at_once(page, deal):
    page.goto(BOARD)
    mark_lost(deal, lost_reason="Not a fit")
    _drag(page, deal, "contacted")
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("is lost")
    expect(_select(page, deal)).to_have_count(0)
    expect(page.locator(".message")).to_have_count(1)


def test_columns_keep_their_scroll_and_unchanged_ones_are_not_touched(page, deal, other):
    service = get_deal(deal)["service_id"]
    for i in range(15):
        create_deal(create_partner(f"Person {i}"), service, stage="qualified")
    _open(page, BOARD)
    move_deal(other, "contacted")
    _tick(page)
    page.evaluate("""() => { document.querySelector("#pipeline-col-qualified .pipeline-card-list").scrollTop = 200;
        document.querySelector("#pipeline-col-new").mine = true; }""")
    move_deal(other, "proposal")
    move_deal(deal, "proposal")
    _tick(page)
    expect(_column(page, "proposal")).to_have_count(2)
    assert page.evaluate("document.querySelector('#pipeline-col-qualified .pipeline-card-list').scrollTop") == 200
    assert page.evaluate("document.querySelector('#pipeline-col-new').mine")


def test_signed_out_says_so_once_and_catches_up_after_signing_in(page, deal, other):
    _open(page, CALLS)
    _note(page, "Jane Doe").fill("Half a note")
    page.evaluate("document.activeElement.blur()")
    user = page.context.cookies()
    page.context.clear_cookies()
    move_deal(other, "nurture")
    note = page.get_by_text("You are signed out")
    page.clock.run_for(20_000)
    expect(note).to_have_count(1)
    page.evaluate("""() => { window.said = 0; new MutationObserver(() => said++).observe(
        document.querySelector("#live-notice"), {childList: true, characterData: true, subtree: true}); }""")
    page.clock.run_for(20_000)
    page.wait_for_timeout(200)
    assert page.evaluate("said") == 0
    assert page.url.endswith(CALLS) and not page.context.cookies()
    expect(_note(page, "Jane Doe")).to_have_value("Half a note")
    page.context.add_cookies(user)
    assert _tick(page) == 200
    expect(note).to_have_count(0)
    expect(_row(page, "Bo Li")).to_have_count(0)
    expect(_note(page, "Jane Doe")).to_have_value("Half a note")


def test_a_server_that_is_down_is_mentioned_once_it_stays_down(page, deal, other):
    _open(page, BOARD)
    down = re.compile("/crm/pipeline")
    page.route(down, lambda route: route.abort())
    text = page.get_by_text("The server does not answer")
    for count in (0, 0, 1, 1):
        page.clock.run_for(20_000)
        page.wait_for_timeout(100)
        expect(text).to_have_count(count)
    expect(page.locator(".message")).to_have_count(0)
    page.unroute(down)
    move_deal(other, "contacted")
    _tick(page)
    expect(text).to_have_count(0)
    expect(_column(page, "contacted")).to_have_count(1)


@pytest.mark.parametrize("button, then", [(2, None), (0, "contextmenu"), (0, "pointermove")])
def test_a_release_the_page_never_hears_of_does_not_stop_the_refresh(page, deal, other, button, then):
    """A context menu takes it, or it happens outside the window."""
    _open(page, BOARD)
    page.evaluate("""([button, then]) => {
        const card = document.querySelector(".pipeline-column h2");
        card.dispatchEvent(new PointerEvent("pointerdown", {bubbles: true, button, pointerType: "mouse"}));
        if (then) card.dispatchEvent(new PointerEvent(then, {bubbles: true, buttons: 0}));
    }""", [button, then])
    move_deal(other, "contacted")
    assert _tick(page) == 200
    expect(_column(page, "contacted")).to_have_count(1)


def _count_redraws(page):
    page.evaluate("window.redraws = 0; document.addEventListener('crm:redrawn', () => redraws++)")


@pytest.mark.parametrize("url", [BOARD, CALLS])
def test_a_page_that_shows_no_difference_is_not_redrawn(page, deal, url):
    _open(page, url)
    _count_redraws(page)
    create_partner("Not on this page")
    assert _tick(page) == 200
    assert _tick(page) == 204
    assert page.evaluate("redraws") == 0


def test_an_outcome_is_not_redrawn_again_and_the_next_click_counts(page, deal, other):
    _open(page, CALLS)
    _count_redraws(page)
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    expect(_status(page)).to_contain_text("Logged No answer for Jane Doe")
    assert _tick(page) == 200  # its answer has the version from before it was saved
    _row(page, "Bo Li").get_by_role("button", name="No answer").click()
    expect(_status(page)).to_contain_text("Logged No answer for Bo Li")
    assert page.evaluate("redraws") == 0
    assert len(_calls(other)) == 1


def test_a_cancelled_question_does_not_redraw_the_list(page, deal, other):
    _open(page, CALLS)
    _count_redraws(page)
    _row(page, "Jane Doe").get_by_role("button", name="Won").click()
    expect(page.get_by_role("dialog")).to_be_visible()
    create_partner("Not on this page")
    with page.expect_response(lambda r: _is_check(r.request)):  # it looks at once
        page.keyboard.press("Escape")
    page.wait_for_timeout(100)
    _row(page, "Bo Li").get_by_role("button", name="No answer").click()
    expect(_status(page)).to_contain_text("Logged No answer for Bo Li")
    assert page.evaluate("redraws") == 0


def test_a_move_on_the_board_is_not_redrawn_again(page, deal, other):
    _open(page, BOARD)
    _count_redraws(page)
    _select(page, deal).select_option("contacted")
    expect(_status(page)).to_contain_text("to Contacted")
    assert _tick(page) == 200
    assert page.evaluate("redraws") == 0


SELECT = """what => { const list = document.querySelector("#calls-table");
    if (what === "all") return getSelection().selectAllChildren(document.body);
    const range = document.createRange();  // a triple-click: it ends at the start of the list
    range.setStart(list.previousElementSibling, 0);
    range.setEnd(list, 0);
    getSelection().removeAllRanges();
    getSelection().addRange(range); }"""


def test_selected_text_stays_selected_and_the_page_says_it_waits(page, deal, other):
    _open(page, CALLS)
    page.evaluate(SELECT, "all")
    mark_lost(other, lost_reason="Not a fit")
    for said in (0, 0, 1):
        _tick(page)
        expect(page.get_by_text(WAITS)).to_have_count(said)
    assert "Bo Li" in page.evaluate("getSelection().toString()")
    page.evaluate("getSelection().removeAllRanges()")
    _tick(page)
    expect(_row(page, "Bo Li")).to_have_count(0)
    expect(page.get_by_text(WAITS)).to_have_count(0)


def test_a_selection_that_only_touches_the_list_does_not_hold_it_back(page, deal, other):
    _open(page, CALLS)
    page.evaluate(SELECT, "edge")
    mark_lost(other, lost_reason="Not a fit")
    _tick(page)
    expect(_row(page, "Bo Li")).to_have_count(0)


@pytest.mark.parametrize("then", ["clear", "log"])
def test_a_note_that_holds_the_list_back_is_mentioned(page, deal, other, then):
    _open(page, CALLS)
    _note(page, "Bo Li").fill("Ring after 5")
    page.evaluate("document.activeElement.blur()")
    mark_lost(other, lost_reason="Not a fit")
    _tick(page)
    notice = page.get_by_text("Bo Li is no longer on this list. Log or clear the note to update it.")
    expect(notice).to_be_visible()
    _tick(page)
    expect(notice).to_have_count(1)
    if then == "clear":
        _note(page, "Bo Li").fill("")
        page.evaluate("document.activeElement.blur()")
        _tick(page)
    else:
        _row(page, "Bo Li").get_by_role("button", name="No answer").click()
        expect(_status(page)).to_contain_text("Logged No answer for Bo Li")
    expect(notice).to_have_count(0)
    expect(_row(page, "Bo Li")).to_have_count(0)


# ---- A page left open for longer than a form token lasts

TOKENS = """() => [...document.querySelectorAll("[name=csrf_token]"),
    ...document.getElementById("message-template").content.querySelectorAll("[name=csrf_token]")].map(i => i.value)
    .concat([...document.querySelectorAll("[data-csrf]")].map(a => a.dataset.csrf))"""


def _an_hour_later(monkeypatch):
    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.now(tz) + timedelta(hours=1)
    monkeypatch.setattr(admin, "datetime", Later)


@pytest.mark.parametrize("url", [BOARD, CALLS])
@pytest.mark.parametrize("database", ["quiet", "changed elsewhere"])
def test_a_page_open_for_longer_than_a_token_lasts_can_still_save(page, deal, monkeypatch, url, database):
    _open(page, url)
    _count_redraws(page)
    old = page.evaluate(TOKENS)
    monkeypatch.setattr(auth, "CSRF_MAX_AGE", 5)
    page.wait_for_timeout(6100)
    if database == "quiet":
        _an_hour_later(monkeypatch)
    else:
        create_partner("Not on this page")
    assert _tick(page) == 200
    assert page.evaluate("redraws") == 0
    assert len(old) > 3 and not set(old) & set(page.evaluate(TOKENS))
    if url == BOARD:
        _select(page, deal).select_option("contacted")
        expect(_status(page)).to_contain_text("to Contacted")
    else:
        _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
        expect(_status(page)).to_contain_text("Logged No answer")


def test_signing_in_again_while_the_tab_is_hidden_brings_new_tokens(page, base_url, deal):  # noqa: F811
    _open(page, BOARD)
    page.evaluate("Object.defineProperty(document, 'hidden', {value: true, configurable: true})")
    session = auth_router.cookie_signer.dumps({"user_id": 1, "sv": 0, "again": 1})
    page.context.add_cookies([{"name": "session", "value": session, "url": base_url}])
    with page.expect_response(lambda r: _is_check(r.request)) as answer:
        page.evaluate("delete document.hidden; document.dispatchEvent(new Event('visibilitychange'))")
    answer.value.finished()
    page.wait_for_timeout(100)
    _select(page, deal).select_option("contacted")
    expect(_status(page)).to_contain_text("to Contacted")


# ---- Nothing that appears may move the list under the pointer

@pytest.mark.parametrize("gap", [200, 500, 900])
def test_clicking_again_after_an_ignored_click_calls_the_same_deal(page, deal, other, gap):
    service = get_deal(deal)["service_id"]
    deals = [create_deal(create_partner(f"Person {i}", phone=f"555-020{i}"), service, stage="qualified",
                         value_estimate=9000) for i in range(5)]
    page.set_viewport_size({"width": 1440, "height": 900})
    _open(page, CALLS)
    mark_lost(deals[0], lost_reason="Not a fit")
    _tick(page)
    box = _row(page, "Person 3").get_by_role("button", name="No answer").bounding_box()
    spot = box["x"] + box["width"] / 2, box["y"] + box["height"] / 2
    page.mouse.click(*spot)
    expect(page.get_by_role("alert").locator(".message")).to_contain_text("list had just changed")
    for _ in range(5):
        page.wait_for_timeout(gap)
        page.mouse.click(*spot)
    page.wait_for_timeout(400)
    calls = {d: len(_calls(d)) for d in [deal, other, *deals]}
    assert calls.pop(deals[3]) >= 1
    assert not any(calls.values())


def test_messages_and_the_notice_do_not_move_the_list(page, deal, other):
    _open(page, CALLS)
    row = _row(page, "Bo Li")
    top = row.bounding_box()["y"]
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    expect(_status(page)).to_contain_text("Logged No answer")
    assert row.bounding_box()["y"] == top
    page.route(re.compile("call-outcome"), lambda route: route.fulfill(status=500))
    page.wait_for_timeout(700)
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    expect(page.get_by_role("alert").locator(".message")).to_be_visible()
    assert row.bounding_box()["y"] == top
    page.context.clear_cookies()
    page.clock.run_for(20_000)
    expect(page.get_by_text("You are signed out")).to_be_in_viewport()
    assert row.bounding_box()["y"] == top


# ---- The rest of the second review

def test_a_finger_down_while_an_answer_replaces_the_table_does_not_stop_the_refresh(page, deal, other):
    _open(page, CALLS)
    gate = Gate(page)
    _row(page, "Jane Doe").get_by_role("button", name="No answer").click()
    touch = """kind => { window.finger ??= document.querySelector("#calls-table tr:last-child td");
        const t = new Touch({identifier: 1, target: finger});
        finger.dispatchEvent(new TouchEvent(kind, {bubbles: true, touches: kind === "touchend" ? [] : [t]})); }"""
    page.evaluate(touch, "touchstart")
    gate.answer(0)
    assert not page.evaluate("finger.isConnected")
    mark_lost(other, lost_reason="Not a fit")
    _tick(page)
    expect(_row(page, "Bo Li")).to_have_count(1)  # the finger is still down
    page.evaluate(touch, "touchend")
    _tick(page)
    expect(_row(page, "Bo Li")).to_have_count(0)


def test_failures_before_signing_out_do_not_count_afterwards(page, deal):
    _open(page, BOARD)
    where = re.compile("/crm/pipeline")
    cookies = page.context.cookies()

    def fail():
        page.route(where, lambda route: route.abort())
        page.clock.run_for(20_000)
        page.wait_for_timeout(100)
        page.unroute(where)

    fail()
    fail()
    page.context.clear_cookies()
    page.clock.run_for(20_000)
    expect(page.get_by_text("You are signed out")).to_have_count(1)
    page.context.add_cookies(cookies)
    fail()
    expect(page.get_by_text("The server does not answer")).to_have_count(0)


@pytest.mark.parametrize("width, height", [(1440, 900), (390, 844)])
def test_messages_on_the_call_view_cover_and_move_no_outcome(page, deal, width, height):
    page.set_viewport_size({"width": width, "height": height})
    page.goto(f"/actions/deals/{deal}/call")
    buttons = page.locator(".btn-outcome")
    buttons.last.scroll_into_view_if_needed()
    page.route(re.compile("call-outcome"), lambda route: route.fulfill(status=500))
    before = [b.bounding_box() for b in buttons.all()]
    buttons.first.click()
    expect(page.get_by_role("alert").locator(".message")).to_be_in_viewport()
    assert [b.bounding_box() for b in buttons.all()] == before
    assert page.evaluate("""() => [...document.querySelectorAll(".btn-outcome")].every(b => {
        const r = b.getBoundingClientRect();
        return b.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); })""")


# ---- The third review

@pytest.mark.parametrize("where", ["list", "view"])
@pytest.mark.parametrize("width, height", [(1024, 768), (390, 844), (390, 664)])
def test_what_lies_over_an_outcome_takes_the_click(page, deal, other, where, width, height):
    service = get_deal(deal)["service_id"]
    deals = [deal, other] + [
        create_deal(create_partner(f"Person {i}", phone=f"555-020{i}"), service, stage="qualified") for i in range(6)]
    page.set_viewport_size({"width": width, "height": height})
    page.goto(CALLS if where == "list" else f"/actions/deals/{deal}/call")
    page.evaluate("""() => {
        document.getElementById("live-notice").textContent = "This page has changed, but waits for you to finish: "
            + "leave the note, the menu or the card you are on, or click elsewhere to clear selected text.";
        for (const level of ["success", "error"]) document.dispatchEvent(new CustomEvent("crm:message",
            {detail: {text: "Logged No answer for Jane Doe (Consulting).", level}})); }""")
    expect(page.locator("#messages .message")).to_have_count(2)
    # Every place from the top of the first message to the bottom of the notice, wherever the page is scrolled to.
    leaks, over = page.evaluate("""() => {
        const boxes = [...document.querySelectorAll("#messages .message, #live-notice")];
        let leaks = [], over = null;
        for (let y = 0; y <= document.documentElement.scrollHeight - innerHeight; y += 7) {
            scrollTo(0, y);
            const rects = boxes.map(b => b.getBoundingClientRect());
            const top = Math.min(...rects.map(r => r.top)), notice = rects[2];
            for (const button of document.querySelectorAll(".btn-outcome")) {
                const b = button.getBoundingClientRect();
                for (let x = Math.max(b.left, notice.left) + 2; x < Math.min(b.right, notice.right); x += 9)
                    for (let at = Math.max(b.top, top) + 1; at < Math.min(b.bottom, notice.bottom - 1); at += 2) {
                        if (button.contains(document.elementFromPoint(x, at))) leaks.push([y, x, at]);
                        if (at > notice.top + 5 && at < notice.bottom - 5) over = [y, x, at];
                    }
            }
        }
        return [leaks, over]; }""")
    assert not leaks
    if where == "list":
        page.evaluate("y => scrollTo(0, y)", over[0])
        page.mouse.click(over[1], over[2])
        page.wait_for_timeout(200)
        assert not any(_calls(d) for d in deals)


@pytest.mark.parametrize("width", [1024, 390])
def test_without_javascript_a_message_covers_nothing(page, base_url, deal, other, width):  # noqa: F811
    context = page.context.browser.new_context(
        base_url=base_url, java_script_enabled=False, storage_state=page.context.storage_state(),
        viewport={"width": width, "height": 800})
    plain = context.new_page()
    plain.goto(CALLS)
    _row(plain, "Jane Doe").get_by_role("button", name="No answer").click()
    message = plain.locator("#messages .message").bounding_box()
    below = plain.locator("p.error").bounding_box()  # "insecure defaults", in tests only
    assert message["y"] + message["height"] <= below["y"]
    context.close()


def test_the_cards_on_a_phone_survive_a_refresh(page, deal, other):
    page.set_viewport_size({"width": 390, "height": 844})
    _open(page, CALLS)
    _note(page, "Bo Li").fill("Ring after 5")
    _note(page, "Bo Li").blur()
    before = _row(page, "Bo Li").bounding_box()
    update_partner(get_deal(deal)["partner_id"], name="Jane Roe")
    assert _tick(page) == 200
    expect(_row(page, "Jane Roe")).to_have_css("display", "grid")
    assert _row(page, "Bo Li").bounding_box() == before
    expect(_note(page, "Bo Li")).to_have_value("Ring after 5")
