"""The question before typed changes are lost, on forms with ticks and lists (#328)."""
import re

import pytest

from app.services.deal_fields import define_field
from app.services.stage_automations import list_automations
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_deal_page import _questions
from tests.test_definitions import saved  # noqa: F401  (fixture)

expect = playwright_sync.expect


@pytest.mark.parametrize("change", [
    lambda page: page.get_by_label("Brief").fill("Say hello twice"),
    lambda page: page.locator("main input[type=checkbox]").first.click(),
    lambda page: page.get_by_label("When a deal enters").select_option(index=0),
], ids=["text", "tick", "list"])
def test_another_button_asks_after_a_change_and_save_does_not(page, saved, change):  # noqa: F811
    asked = _questions(page)
    page.goto(saved["automations"])
    change(page)
    page.get_by_role("button", name="Disable").click()
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]
    assert list_automations()[0]["enabled"]
    page.get_by_role("button", name="Save").click()
    page.wait_for_url(re.compile("/definitions/automations$"))
    assert asked == ["beforeunload"]


def test_a_change_put_back_does_not_ask(page, saved):  # noqa: F811
    asked = _questions(page)
    page.goto(saved["automations"])
    tick = page.locator("main input[type=checkbox]").first
    tick.click()
    tick.click()
    page.get_by_role("link", name="Cancel").click()
    page.wait_for_url(re.compile("/definitions/automations$"))
    assert asked == []


def test_untouched_forms_do_not_ask(page, saved):  # noqa: F811
    define_field(label="Days", type="multi_choice", choices=["Mon", "Tue"])
    asked = _questions(page)
    for url in (*saved.values(), "/definitions/services/new", "/definitions/automations/new",
                "/definitions/offers/new", "/definitions/icp/new", "/definitions/deal-fields/new"):
        page.goto(url)
        page.get_by_role("link", name="Cancel").click()
        page.wait_for_url(re.compile(r"/definitions/[a-z-]+$"))
        assert asked == [], url


def test_a_refused_save_asks_but_a_refused_rename_does_not(page, saved):  # noqa: F811
    asked = _questions(page)
    page.goto(saved["tags"])
    page.get_by_label("New name").fill("!!!")
    page.get_by_role("button", name="Rename").click()
    expect(page.locator("#form-error")).to_be_visible()
    page.get_by_role("link", name="Cancel").click()
    page.wait_for_url(re.compile("/definitions/tags$"))
    assert asked == []

    page.goto(saved["services"])
    page.get_by_label("Name").fill(" ")
    page.get_by_role("button", name="Save").click()
    expect(page.locator("#form-error")).to_be_visible()
    page.get_by_role("link", name="Cancel").click(no_wait_after=True)
    page.wait_for_timeout(300)
    assert asked == ["beforeunload"]


def test_a_list_of_several_counts_as_changed_only_when_it_differs(page):  # noqa: F811
    """No form has one yet. The script must not call it edited, or miss an edit."""
    page.goto("/contacts/partners")
    page.evaluate("""document.querySelector('main').insertAdjacentHTML('beforeend',
        '<form data-warn-unsaved><select multiple id="days"><option selected>Mon<option selected>Tue<option>Wed</select></form>')""")
    assert page.evaluate("unsavedText()") is False
    page.locator("#days").select_option(["Mon", "Wed"])
    assert page.evaluate("unsavedText()") is True
