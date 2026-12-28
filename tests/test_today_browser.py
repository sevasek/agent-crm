"""The Today page in a real browser."""
import pytest

from app.services.activities import log_activity
from app.services.actor import _acting_as
from app.services.deals import get_deal, mark_lost, update_deal_fields
from app.services.delegated_tasks import create_task
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_today import BOT, _day, _deal, service  # noqa: F401  (service is a fixture)

expect = playwright_sync.expect


@pytest.mark.parametrize("javascript", [True, False])
def test_done_and_move_work_with_and_without_javascript(page, base_url, logged_in_client, service, javascript):  # noqa: F811
    first, second = _deal(service, "Ann Lee", -3), _deal(service, "Bo Li", -1)
    context = page.context.browser.new_context(
        base_url=base_url, java_script_enabled=javascript, storage_state=page.context.storage_state())
    tab = context.new_page()
    tab.goto("/today")
    tab.get_by_label("New date for Bo Li").fill(_day(4))
    tab.get_by_role("button", name="Move: Bo Li").click()
    expect(tab.locator("#messages")).to_contain_text("Moved the follow-up for Bo Li")
    tab.get_by_role("button", name="Done: Ann Lee").click()
    expect(tab.locator("#messages")).to_contain_text("Completed the follow-up for Ann Lee")
    expect(tab.get_by_text("Nothing is due.")).to_be_visible()
    context.close()
    assert get_deal(second)["next_action_date"] == _day(4) and not get_deal(first)["next_action_date"]


@pytest.mark.parametrize("width", [1440, 1024, 390])
def test_today_fits_and_the_bar_stays_tidy(page, logged_in_client, service, width):  # noqa: F811
    for n in range(12):
        deal = _deal(service, f"Partner{'x' * 60 if n == 0 else ''} {n}", stage="qualified",
                     phone="0491 570 100", action="Send " + "w" * 90 if n == 1 else "Call back")
        create_task(deal, "Prepare the quote")
    page.set_viewport_size({"width": width, "height": 900})
    page.goto("/today")
    assert page.evaluate("document.documentElement.scrollWidth - innerWidth") <= 0
    links = page.locator(".app-nav > a").evaluate_all("a => a.map(e => e.getBoundingClientRect().top)")
    assert len(set(links)) <= (2 if width == 390 else 1)
    assert page.locator(".app-nav [aria-current]").inner_text() == "Today"


def test_the_browser_asks_before_a_picked_date_is_lost(page, logged_in_client, service):  # noqa: F811
    first, second = _deal(service, "Ann Lee", -3), _deal(service, "Bo Li", -1)
    page.goto("/today")
    page.get_by_label("New date for Bo Li").fill(_day(4))
    asked = []
    page.on("dialog", lambda dialog: (asked.append(dialog.type), dialog.dismiss()))
    page.get_by_role("button", name="Done: Ann Lee").click()
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]
    assert get_deal(first)["next_action_date"] and page.get_by_label("New date for Bo Li").input_value() == _day(4)


@pytest.mark.parametrize("button", ["Done", "Move"])
@pytest.mark.parametrize("row", [0, 5, 9])
def test_a_refused_change_shows_why_where_the_person_is_looking(page, logged_in_client, service, row, button):  # noqa: F811
    deals = [_deal(service, f"Partner {n}", -20 + n) for n in range(10)]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/today")
    page.get_by_label(f"New date for Partner {row}").fill(_day(4))
    update_deal_fields(deals[row], next_action="Send contract")
    page.on("dialog", lambda dialog: dialog.accept())
    page.get_by_role("button", name=f"{button}: Partner {row}").click()
    error = page.locator("#form-error")
    expect(error).to_contain_text("It is now: Send contract")
    expect(error).to_be_in_viewport(ratio=1)
    expect(page.locator(".today-list li").nth(row)).to_contain_text("It is now: Send contract")


def test_a_refused_change_of_a_closed_deal_shows_why(page, logged_in_client, service):  # noqa: F811
    deals = [_deal(service, f"Partner {n}", -20 + n) for n in range(10)]
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/today")
    mark_lost(deals[9], lost_reason="Not now")
    page.get_by_role("button", name="Done: Partner 9").click()
    expect(page.locator("#form-error")).to_contain_text("was closed")
    expect(page.locator("#form-error")).to_be_in_viewport(ratio=1)


def test_long_agent_notes_are_cut(page, logged_in_client, service):  # noqa: F811
    deal = _deal(service, offset=5)
    with _acting_as(BOT):
        for _ in range(5):
            log_activity(get_deal(deal)["partner_id"], "research", "Long note. " * 350, deal_id=deal,
                         source_url="https://example.com/" + "a" * 1500)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/today")
    assert page.locator("section[aria-labelledby=agents]").bounding_box()["height"] < 900
    page.goto("/activity")
    assert page.locator(".activity").first.bounding_box()["height"] > 900
