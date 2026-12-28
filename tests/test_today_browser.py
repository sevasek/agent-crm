"""The Today page in a real browser."""
import pytest

from app.services.deals import get_deal
from app.services.delegated_tasks import create_task
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_today import _day, _deal, service  # noqa: F401  (service is a fixture)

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
