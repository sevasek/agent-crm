"""Every page on a phone (390px): nothing scrolls sideways, and the main actions are in reach (#288)."""
import pytest

from app.database import get_db
from app.services.activities import log_activity
from app.services.api_keys import create_api_key
from app.services.campaigns import create_campaign
from app.services.catalog import create_service
from app.services.deal_fields import define_field, save_values
from app.services.deal_tags import define_tag
from app.services.deals import create_deal, mark_lost
from app.services.delegated_tasks import create_task
from app.services.icp import create_criterion
from app.services.lead_records import create_lead
from app.services.lost_reasons import create_lost_reason
from app.services.offers import create_offer
from app.services.partner_metrics import record_snapshot
from app.services.partners import create_partner
from app.services.pipeline_stages import create_stage
from app.services.stage_automations import create_automation
from tests.test_button_layout_browser import _static_get_paths, base_url, page, playwright_sync  # noqa: F401  (fixtures)

expect = playwright_sync.expect

EMAIL = "a" * 60 + "@" + "b" * 30 + ".example"
LONG = "Unbreakable" * 7  # nowhere to wrap
WORDS = "Bartholomew Featherstonehaugh-Cholmondeley and Associates of Upper Woolloomooloo"


def _made(result):
    """The record from a (record, error, ...) result."""
    assert result[1] is None, result
    return result[0]


def _make_records(EMAIL=EMAIL, LONG=LONG, WORDS=WORDS, x=40):
    """One or more of everything; by default with long names, emails, notes and money. Returns the pages of single records."""
    service = create_service(WORDS, "a-long-service-slug-that-goes-on-and-on", nurture_list_slug="nurture-list-" + "x" * x)
    offer = _made(create_offer(WORDS, pitch="We make it easy. " * 8, proof_point=LONG, price_anchor="from $123,456,789.00",
                               service_id=service, price=123456789, description="Details. " * 12))
    _made(create_offer(LONG))
    campaign = _made(create_campaign(
        WORDS, slug="spring-" + "s" * x, service_id=service, offer_id=offer["id"], angle=LONG, opener="Hello there. " * 20,
        channel="phone", status="active", start_date="2026-01-01", deadline="2026-12-31", target_leads=100000,
        target_contacts=100000, target_conversations=1000, target_advanced=100, target_won=10, target_won_value=987654321))
    tag = _made(define_tag("missing:" + "t" * x, description="Described. " * 10, color="blue", set_color=True))["tag"]
    field = _made(define_field(label="Favourite " + "f" * x, type="choice", choices=[WORDS, LONG], show_on_card=True))
    title = _made(define_field(label="Card title", type="text", is_title=True))
    stage = _made(create_stage("stage_" + "k" * x, "Label " + "l" * x))
    reason = _made(create_lost_reason("Reason " + "r" * x))
    _made(create_criterion("industry", "fuzzy_match", LONG))
    rule = _made(create_criterion("company_metric", "gte", "1000000", metric_key="metric-" + "m" * x, period_days=365))
    automation = _made(create_automation(WORDS, stage["key"], service_id=service, offer_id=offer["id"], actions=[
        {"type": "delegated_task", "title": LONG, "owner": "agent"}]))
    company = create_partner(LONG, is_company=True, email=EMAIL, phone="+61 2 5550 1000", address=LONG, industry=WORDS)
    person = create_partner(WORDS, parent_id=company, email=EMAIL, phone="+61 491 570 100", title=LONG)
    tags = [tag, "vip", campaign["tag"]]
    deals = [create_deal(
        partner, service, stage="qualified", offer_id=offer["id"], value_estimate=123456789.5, tags=tags,
        next_action=action, next_action_date="2026-01-05", pain_points=LONG, goals="Goals. " * 20, owner_key=LONG)
        for partner, action in ((person, "Send the proposal and call back"), (company, LONG))]
    lost = create_deal(person, service, value_estimate=5)
    save_values(deals[0], {title["key"]: LONG, field["key"]: WORDS})
    mark_lost(lost, lost_reason=reason["name"], note=LONG)
    lead = _made(create_lead(company_name=LONG, contact_name=WORDS, email=EMAIL, phone="+61 2 5550 1001", tags=tags,
                             next_action=LONG, next_action_date="2026-01-05", value_estimate=123456789, website=LONG))
    create_lead(email=EMAIL)
    for deal, partner in zip(deals, (person, company)):
        _made(create_task(deal, WORDS, brief=LONG, owner="agent-" + "o" * x, due_date="2026-01-05"))
        log_activity(partner, "research", LONG, deal_id=deal, source_url="https://example.com/" + "u" * 200)
    record_snapshot(company, "metric-" + "m" * x, "source-" + "s" * x, text_value=LONG, numeric_value="123456789.25")
    record_snapshot(company, "metric-" + "m" * x, "source-" + "s" * x, text_value=LONG, numeric_value="1")
    create_api_key(1, LONG)
    define = "/definitions/"
    return [
        f"/actions/deals/{deals[0]}/call", f"/actions/calls?campaign={campaign['slug']}&include_new=1",
        f"/contacts/partners/{person}", f"/contacts/partners/{company}", f"/contacts/partners/{person}/edit",
        f"/crm/campaigns/{campaign['id']}", f"/crm/campaigns/{campaign['id']}/edit",
        f"/crm/deals/{deals[0]}", f"/crm/deals/{lost}", f"/crm/deals/{deals[0]}/edit", f"/crm/leads/{lead['id']}",
        f"/contacts/partners?tag={tag}", "/crm/deals?lost=1", "/crm/deals?stage=won", "/search?q=Unbreakable", f"/search?q={LONG}",
        "/crm/leads?due=1&lost=1", "/no-such-page", "/crm/deals/999999",
        f"{define}automations/{automation['id']}/edit", f"{define}deal-fields/{field['key']}/edit",
        f"{define}icp/{rule['id']}/edit", f"{define}lost-reasons/{reason['id']}/edit",
        f"{define}offers/{offer['id']}/edit", f"{define}services/{service}/edit",
        f"{define}stages/{stage['key']}/edit", f"{define}tags/{tag}/edit",
    ]


@pytest.fixture()
def records(logged_in_client):
    return _make_records()


@pytest.fixture()
def ordinary_records(logged_in_client):
    return _make_records("jane.doe@harbourcafe.example", "Harbour Cafe", "Website review", 3)


# What is wrong with a page on a phone. Only the board and the campaign's
# period figures, which have no action in them, may scroll in their own box.
PROBLEMS_JS = """() => {
  const seen = e => { const r = e.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const name = e => `${e.tagName} ${e.className} ${(e.getAttribute('aria-label') || e.textContent || e.name || '').trim().slice(0, 30)}`;
  const all = selector => [...document.querySelectorAll(selector)].filter(seen);
  const wide = document.documentElement.scrollWidth - innerWidth;
  // A link inside a sentence may be lower than 24px, a box counts with its label.
  const target = e => (e.closest('label') || e).getBoundingClientRect();
  return [
    ...(wide > 0 ? [`page is ${wide}px too wide`] : []),
    ...all('main *').filter(e => e.scrollWidth > e.clientWidth + 1 && /auto|scroll/.test(getComputedStyle(e).overflowX)
        && !e.matches('input, .pipeline-board') && !e.querySelector(':scope > .table-num:not(.cards)'))
      .map(e => 'scrolls sideways: ' + name(e)),
    ...all('input:not([type=checkbox]), select, textarea').filter(e => parseFloat(getComputedStyle(e).fontSize)
        < Math.max(16, parseFloat(getComputedStyle(document.documentElement).fontSize)))
      .map(e => 'text too small (iOS zooms in below 16px): ' + name(e)),
    ...all('main :is(a, button, select, input, summary), nav :is(a, button, input)')
      .filter(e => target(e).height < 24 || target(e).width < 24)
      .map(e => 'small target: ' + name(e)),
  ];
}"""


def _text_size(page, pixels):
    """The browser's default text size, a setting for people who need larger text."""
    page.context.new_cdp_session(page).send("Page.setFontSizes", {"fontSizes": {"standard": pixels}})


@pytest.mark.parametrize("width, text, kind", [
    (390, 16, "records"), (320, 16, "ordinary_records"), (390, 20, "ordinary_records")])
def test_no_page_scrolls_sideways_on_a_phone(page, logged_in_client, request, width, text, kind):
    page.set_viewport_size({"width": width, "height": 844})
    _text_size(page, text)
    problems = []
    for path in [*_static_get_paths(logged_in_client.app), *request.getfixturevalue(kind)]:
        page.goto(path)
        page.evaluate("document.querySelectorAll('main details').forEach(d => d.open = true)")
        problems += [f"{path[:60]}: {problem}" for problem in page.evaluate(PROBLEMS_JS)]
    assert not problems, "\n".join(problems)


def test_definition_cards_fit_a_small_phone_with_larger_text(page, ordinary_records):
    page.set_viewport_size({"width": 320, "height": 844})
    _text_size(page, 20)
    for name in ("offers", "automations", "icp"):
        page.goto(f"/definitions/{name}")
        title, edit = (page.locator(f".cards td:{cell}-child").first.bounding_box() for cell in ("first", "last"))
        assert title["x"] + title["width"] <= edit["x"], name


@pytest.mark.parametrize("name, email", [("Pat", EMAIL), (LONG, EMAIL), (LONG, "pat@example.com")])
def test_the_partners_list_fits_with_long_values(page, logged_in_client, name, email):
    create_partner("Jo Smith", parent_id=create_partner(name, is_company=True, email=email), email="jo@example.com")
    for width in (1030, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/contacts/partners")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width


def test_a_card_names_its_values_and_is_still_a_table_row(page, records):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/definitions/offers")
    row = page.get_by_role("row").filter(has=page.get_by_role("link", name=f"Edit {LONG}"))
    expect(row.get_by_role("cell", name="Active yes")).to_be_visible()
    edit = row.get_by_role("link", name=f"Edit {LONG}").bounding_box()
    assert edit["height"] >= 44 and edit["width"] >= 44 and edit["x"] + edit["width"] <= 390
    page.goto("/contacts/partners")
    page.get_by_role("columnheader", name="Email").get_by_role("link").click()  # sorting still works
    expect(page.locator("th[aria-sort]")).to_contain_text("Email")
    # A name without a value is left out.
    company = page.get_by_role("row").filter(has=page.get_by_role("cell", name="Type Company"))
    assert company.locator("td[data-label=Company]").is_hidden()


def _hit(page, locator):
    """What a tap in the middle of the element reaches: itself?"""
    locator.scroll_into_view_if_needed()
    return locator.evaluate("""e => { const r = e.getBoundingClientRect();
        return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)); }""")


def test_a_call_can_be_made_and_logged_from_its_card(page, records):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto("/actions/calls")
    card = page.locator("#calls-table tr[data-record]").first
    phone = card.locator(".btn-tel")
    controls = [phone, card.get_by_role("link", name="Call view"), card.get_by_label("Call note"),
                *card.locator(".btn-outcome").all()]
    assert len(controls) == 8
    for control in controls:
        assert _hit(page, control)
        assert control.bounding_box()["height"] >= 44
    # The rest of the card opens the call view.
    card.locator(".score").click(force=True)  # the link lies over it
    page.wait_for_url("**/call")
    page.go_back()
    card.get_by_role("link", name="Call view").focus()
    page.keyboard.press("Enter")
    page.wait_for_url("**/call")
    page.go_back()
    card.get_by_label("Call note").fill("Rang out")
    card.get_by_role("button", name="No answer").click()
    expect(page.locator("#messages")).to_contain_text("No answer")
    assert page.url.endswith("/actions/calls")
    with get_db() as db:
        assert db.execute("SELECT 1 FROM activities WHERE type = 'call' AND body LIKE '%Rang out%'").fetchone()


def test_the_call_view_keeps_the_outcomes_in_reach(page, records):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(records[0])
    page.evaluate("document.querySelector('p.error').remove()")  # "insecure defaults", in tests only
    call = page.locator(".btn-tel-big")
    outcomes = page.locator(".btn-outcome")
    for place in ("top", "bottom"):
        for button in outcomes.all():
            expect(button).to_be_in_viewport(ratio=1)
            assert button.bounding_box()["height"] >= 44
        if place == "top":
            expect(call).to_be_in_viewport(ratio=1)
            assert _hit(page, call)
            # Focus does not go behind the bar.
            page.locator("summary", has_text="New offer").focus()
            bar = page.locator(".call-view-outcome-form").bounding_box()["y"]
            summary = page.locator("summary", has_text="New offer").bounding_box()
            assert summary["y"] + summary["height"] <= bar
        page.locator("#call_note").evaluate("e => e.closest('form').previousElementSibling.scrollIntoView()")
    page.set_viewport_size({"width": 1440, "height": 900})
    assert page.locator("#call_note").bounding_box()["height"] < 60


def test_typing_a_call_note_does_not_scroll_the_page(page, records):
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(records[0])
    page.locator("#call_note").focus()
    page.keyboard.type("Left a message", delay=20)
    page.locator(".btn-outcome").first.focus()
    page.wait_for_timeout(300)
    assert page.evaluate("scrollY") == 0


@pytest.mark.parametrize("width, height, text, sticky", [
    (375, 553, 16, True), (390, 664, 16, True), (390, 844, 16, True), (320, 640, 16, True), (430, 932, 20, True),
    # At the limits of the media query, and past them: too small, or too large a text.
    (320, 588, 16, True), (352, 552, 16, True), (360, 552, 16, True),
    (320, 568, 16, False), (304, 844, 16, False), (360, 544, 16, False),
    (390, 844, 20, False), (390, 844, 24, False), (412, 915, 24, False), (430, 932, 24, False)])
def test_the_outcome_bar_covers_neither_call_nor_what_has_the_focus(page, ordinary_records, width, height, text, sticky):
    page.set_viewport_size({"width": width, "height": height})
    _text_size(page, text)
    page.goto(ordinary_records[0])
    page.evaluate("document.querySelector('p.error').remove()")
    bar = page.locator(".call-view-outcome-form")
    assert page.evaluate("getComputedStyle(document.documentElement).fontSize") == f"{text * 0.92:g}px"
    call = page.locator(".btn-tel-big").bounding_box()
    assert call["y"] + call["height"] <= bar.bounding_box()["y"]
    in_view = bar.bounding_box()["y"] + bar.bounding_box()["height"] <= height + 1
    assert in_view == sticky
    page.locator(".call-view details").evaluate("d => { d.open = true; }")
    for control in page.locator(".call-view :is(a, button, input:not([type=hidden]), select, summary)").all():
        if control.evaluate("e => !!e.closest('.call-view-outcome-form')"):
            continue
        page.evaluate("scrollTo(0, 0)")
        control.focus()
        box, top = control.bounding_box(), bar.bounding_box()["y"]
        assert box["y"] + box["height"] <= top or box["y"] >= top + bar.bounding_box()["height"], control.inner_html()
