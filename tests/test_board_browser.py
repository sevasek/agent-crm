"""The pipeline board in a real browser: layout, scrolling, keyboard, order."""
import re

import pytest

from app.services.catalog import create_service
from app.services.deal_fields import define_field, save_values
from app.services.deals import create_deal, get_deal, list_deals
from app.services.partners import create_partner
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_messages_browser import Gate, _drag

expect = playwright_sync.expect
IN_VIEW = """stage => { const list = document.querySelector(`#pipeline-col-${stage} .pipeline-card-list`);
  const box = list.getBoundingClientRect();
  return [...list.children].filter(c => { const r = c.getBoundingClientRect();
    return r.top >= box.top - 1 && r.bottom <= Math.min(box.bottom, innerHeight) + 1; }).map(c => +c.dataset.dealId); }"""


@pytest.fixture()
def board(logged_in_client):
    """{stage: [deal ids]}: 12 full cards in New and in Contacted."""
    service = create_service("Website care plan", "care")
    ids = {}
    for stage in ("new", "contacted"):
        ids[stage] = [create_deal(
            create_partner(f"Person {stage} {i}", parent_id=create_partner(f"Company {stage} {i}", is_company=True)),
            service, stage=stage, value_estimate=100, next_action="Book a discovery meeting",
            next_action_date="2026-01-05", tags=["referral", "sydney"]) for i in range(12)]
    return ids


def _list(page, stage):
    return page.locator(f"#pipeline-col-{stage} .pipeline-card-list")


def _order(page, stage):
    return page.eval_on_selector_all(f"#pipeline-col-{stage} .pipeline-card", "cards => cards.map(c => +c.dataset.dealId)")


def _menu(page, deal_id):
    return page.get_by_label(f"Stage for deal #{deal_id}", exact=True)


def test_five_cards_a_column_and_headers_that_stay(page, board):
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto("/crm/pipeline")
    assert len(page.evaluate(IN_VIEW, "new")) >= 5
    assert page.evaluate("document.documentElement.scrollHeight") <= 900
    _list(page, "new").evaluate("l => { l.scrollTop = l.scrollHeight; }")
    assert page.evaluate(IN_VIEW, "new")[-1] == board["new"][-1]
    expect(page.locator("#pipeline-col-new h2")).to_be_in_viewport()


def test_arrow_keys_open_the_menu_and_never_move_a_deal_by_themselves(page, board):
    deal = board["new"][0]
    page.goto("/crm/pipeline")
    gate = Gate(page)
    _menu(page, deal).focus()
    page.keyboard.press("ArrowDown")
    page.wait_for_timeout(200)
    assert not gate.routes
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    gate.answer(0)
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("to Contacted")
    assert get_deal(deal)["stage"] == "contacted"
    # The card went to the end of a long column: it still has the focus, in view.
    expect(_menu(page, deal)).to_be_focused()
    page.wait_for_timeout(200)  # the message has come in and made the board lower
    assert deal in page.evaluate(IN_VIEW, "contacted")


def test_drop_into_a_scrolled_column_lands_there_and_keeps_the_scroll(page, board):
    deal = board["new"][2]
    page.set_viewport_size({"width": 1900, "height": 900})
    page.goto("/crm/pipeline")
    _list(page, "contacted").evaluate("l => { l.scrollTop = 350; }")
    _list(page, "new").evaluate("l => { l.scrollTop = 40; }")
    target = page.locator(f'[data-deal-id="{board["contacted"][5]}"]').bounding_box()
    card = page.locator(f'[data-deal-id="{deal}"]').bounding_box()
    page.mouse.move(card["x"] + 5, card["y"] + 60)
    page.mouse.down()
    page.mouse.move(card["x"] + 30, card["y"] + 70, steps=4)
    page.mouse.move(target["x"] + 60, target["y"] + 30, steps=12)
    page.wait_for_timeout(400)
    dropped_at = _order(page, "contacted").index(deal)
    page.mouse.up()
    expect(page.locator("#messages").get_by_role("status")).to_contain_text("to Contacted")
    assert 4 <= dropped_at <= 6
    assert [d["id"] for d in list_deals(stage="contacted", order="board")].index(deal) == dropped_at
    assert _order(page, "contacted").index(deal) == dropped_at
    assert abs(_list(page, "contacted").evaluate("l => l.scrollTop") - 350) < 60
    assert abs(_list(page, "new").evaluate("l => l.scrollTop") - 40) < 5


def test_holding_a_card_at_the_edge_scrolls_a_long_column(page, board):
    page.set_viewport_size({"width": 1900, "height": 900})
    page.goto("/crm/pipeline")
    card = page.locator(f'[data-deal-id="{board["new"][0]}"]').bounding_box()
    box = _list(page, "contacted").bounding_box()
    page.mouse.move(card["x"] + 5, card["y"] + 5)
    page.mouse.down()
    page.mouse.move(card["x"] + 30, card["y"] + 20, steps=4)
    page.mouse.move(box["x"] + 60, box["y"] + box["height"] - 10, steps=12)
    for nudge in range(40):
        page.mouse.move(box["x"] + 60 + nudge % 2, box["y"] + box["height"] - 10)
        page.wait_for_timeout(30)
    assert _list(page, "contacted").evaluate("l => l.scrollTop") > 100
    page.mouse.up()


def test_touch_scrolls_the_column_then_the_page_and_holding_drags(page, base_url, board):  # noqa: F811
    context = page.context.browser.new_context(
        base_url=base_url, viewport={"width": 390, "height": 700}, has_touch=True, is_mobile=True)
    context.add_cookies(page.context.cookies())
    phone = context.new_page()
    phone.goto("/crm/pipeline")
    cdp = context.new_cdp_session(phone)
    cards = _list(phone, "new")
    cards.evaluate("l => l.scrollIntoView({block: 'center'})")
    start = phone.evaluate("scrollY")
    assert start > 0

    def swipe(x, y, distance, hold=0):
        def touch(kind, *points):
            cdp.send("Input.dispatchTouchEvent", {"type": kind, "touchPoints": [{"x": x, "y": p} for p in points]})
        touch("touchStart", y)
        phone.wait_for_timeout(hold)
        for step in range(1, 16):
            touch("touchMove", y + distance * step / 15)
            phone.wait_for_timeout(15)
        phone.wait_for_timeout(100)  # no flick: the list must not go on moving
        touch("touchEnd")
        phone.wait_for_timeout(500)

    swipe(120, 550, -300)
    assert cards.evaluate("l => l.scrollTop") > 100
    assert phone.evaluate("scrollY") == start
    cards.evaluate("l => { l.scrollTop = 0; }")
    swipe(120, 300, 300)
    assert phone.evaluate("scrollY") < start
    assert _order(phone, "new") == board["new"]  # no card was picked up

    cards.evaluate("l => l.scrollIntoView({block: 'center'})")
    card = phone.locator(f'[data-deal-id="{board["new"][1]}"]').bounding_box()
    swipe(card["x"] + card["width"] - 30, card["y"] + 50, 130, hold=400)
    expect(phone.locator("#messages").get_by_role("status")).to_contain_text("Reordered Person new 1")
    context.close()


@pytest.mark.parametrize("first, second", [(0, 1), (1, 0)])
def test_two_undone_drags_go_back_in_order(page, board, first, second):
    page.goto("/crm/pipeline")
    gate = Gate(page)
    for index in (first, second):
        _drag(page, board["new"][index], "proposal")
    gate.answer(0, status=500)
    gate.answer(1, status=500)
    assert _order(page, "new") == board["new"]
    assert _order(page, "proposal") == []


def test_counts_and_totals_after_a_move_an_undo_and_a_failed_save(page, board):
    page.goto("/crm/pipeline")

    def heads():
        return [" ".join(page.locator(f"#pipeline-col-{s}").inner_text().split()[:3]) for s in ("new", "contacted")]

    before = ["New (12) $1,200", "Contacted (12) $1,200"]
    assert heads() == before
    page.route(re.compile(r"/stage$"), lambda route: route.fulfill(status=500))
    _drag(page, board["new"][0], "contacted")
    expect(page.get_by_role("alert").locator(".message")).to_be_visible()
    assert heads() == before
    page.unroute(re.compile(r"/stage$"))
    page.reload()
    _drag(page, board["new"][0], "contacted")
    status = page.locator("#messages").get_by_role("status")
    expect(status).to_contain_text("to Contacted")
    assert heads() == ["New (11) $1,100", "Contacted (13) $1,300"]
    status.get_by_role("button", name="Undo").click()
    expect(status).to_contain_text("Undone")
    assert heads() == before


def test_filter_and_move_without_javascript(page, base_url, board):  # noqa: F811
    context = page.context.browser.new_context(base_url=base_url, java_script_enabled=False)
    context.add_cookies(page.context.cookies())
    plain = context.new_page()
    plain.goto("/crm/pipeline")
    plain.get_by_label("Search this board").fill("company new 3")
    plain.get_by_role("button", name="Filter").click()
    card = plain.locator(".pipeline-card")
    expect(card).to_have_count(1)
    menu = _menu(plain, board["new"][3])
    assert menu.bounding_box()["width"] > 80  # wide enough to show the choice
    menu.select_option("proposal")
    card.get_by_role("button", name="Move").click()
    assert get_deal(board["new"][3])["stage"] == "proposal"
    expect(plain.locator("#pipeline-col-proposal .pipeline-card")).to_have_count(1)
    assert "q=company+new+3" in plain.url
    context.close()


@pytest.mark.parametrize("width", [1440, 390])
def test_a_long_company_name_gives_way_to_the_partner_link(page, width):
    service = create_service("Audit", "audit")
    company = create_partner("Northern Beaches Family Dental Group Pty Ltd", is_company=True)
    long_name = "Bartholomew Featherstonehaugh-Cholmondeley the Third"
    short, long = (create_deal(create_partner(name, parent_id=company), service, stage="new")
                   for name in ("Jane Doe", long_name))
    page.set_viewport_size({"width": width, "height": 900})

    def line(deal_id):
        """Whether the link is cut, and how much of the line the company has."""
        return page.locator(f'[data-deal-id="{deal_id}"] .pipeline-card-line').first.evaluate("""l => {
            const a = l.querySelector("a"), box = l.getBoundingClientRect(), r = a.getBoundingClientRect();
            return {text: a.textContent, title: a.title, cut: a.scrollWidth > a.clientWidth,
                    inside: r.right <= box.right + 1,
                    company: l.querySelector("span").getBoundingClientRect().width / box.width}; }""")

    page.goto("/crm/pipeline")
    link = line(short)
    assert link["text"] == "View partner" and not link["cut"] and link["inside"]
    assert link["company"] > 0.3

    define_field(label="Child", type="text", is_title=True)
    for deal_id in (short, long):
        save_values(deal_id, {"child": "Zoe"})
    page.goto("/crm/pipeline")
    link = line(short)
    assert link["text"] == "Jane Doe" and not link["cut"] and link["inside"]
    # A long person's name is cut too, so both keep some room, and it can be read on hover.
    link = line(long)
    assert link["cut"] and link["inside"] and link["title"] == long_name
    assert link["company"] > 0.2
