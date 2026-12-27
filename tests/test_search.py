"""The search in the top bar: what it finds, the results page, and the keys."""
import re
import time
from html import unescape

import pytest

from app.services import deal_fields
from app.services.campaigns import create_campaign, update_campaign
from app.services.catalog import create_service
from app.services.deals import create_deal, mark_lost
from app.services.lead_records import create_lead, list_leads, merge_leads
from app.services.partners import create_partner, list_partners
from app.services.phone import phone_matches
from app.services.search import MAX_QUERY, PER_KIND, search_all
from tests.test_button_layout_browser import CONTRAST_JS, base_url, page  # noqa: F401


def _found(query, **kwargs):
    return {g["kind"]: [r["id"] for r in g["rows"]] for g in search_all(query, **kwargs)["groups"]}


@pytest.fixture()
def records(db):
    company = create_partner("Acme Retail", is_company=True, phone="02 5550 1000", email="hello@acme.example")
    person = create_partner("Zoë Doe", parent_id=company, email="zoe@acme.example", phone="+61 491 570 156")
    deal = create_deal(person, create_service("Consulting", "consulting"))
    lead, _ = create_lead(company_name="Acme Joinery", contact_name="Sam Lee",
                          email="sam@joinery.example", phone="(0491) 570-157")
    campaign, _ = create_campaign("Acme spring push")
    return {"company": company, "person": person, "deal": deal,
            "lead": lead["id"], "campaign": campaign["id"]}


def test_finds_every_kind_by_name_company_email_and_phone(records):
    r = records
    assert _found("acme") == {"partners": [r["company"], r["person"]], "leads": [r["lead"]],
                              "deals": [r["deal"]], "campaigns": [r["campaign"]]}
    assert _found("sam lee") == _found("JOINERY.example") == {"leads": [r["lead"]]}
    person = {"partners": [r["person"]], "deals": [r["deal"]]}
    assert _found("zoe@acme") == person
    assert _found("ZOË") == person           # any case, beyond ASCII too
    assert _found("doe acme retail") == person  # words from different fields
    assert _found("0491570156") == person
    assert _found("0491 570 157") == {"leads": [r["lead"]]}


def test_finds_a_deal_by_its_card_title(records):
    deal_fields.define_field(label="Child", type="text", is_title=True)
    key = deal_fields.title_field()["key"]
    deal_fields.save_values(records["deal"], {key: "Marigold"})
    assert _found("marigold") == {"deals": [records["deal"]]}


@pytest.mark.parametrize("typed, stored, same", [
    ("0412 345 678", "+61 412 345 678", True),
    ("+61 412 345 678", "0412345678", True),
    ("+61 (0)412 345 678", "0412 345 678", True),
    ("(02) 9876-5432", "+61 2 9876 5432", True),
    ("345 678", "0412345678", True),
    ("0412 345 679", "+61 412 345 678", False),
    ("0412", "+61 500 041 200", True),
    ("02", "", False),
    ("+61 412 345 678", "+1 412 345 678", False),
])
def test_phone_matches(typed, stored, same):
    assert phone_matches(typed, stored) is same


def test_wildcards_are_plain_text(records):
    assert _found("%") == _found("_") == _found("ac%me") == {}
    assert list_partners("%") == list_leads(query="_") == []
    odd = create_partner("100% Fresh_Foods")
    assert _found("0% fresh_") == {"partners": [odd]}


def test_partner_and_lead_lists_find_what_the_bar_finds(records):
    assert [p["id"] for p in list_partners("0491570156")] == [records["person"]]
    assert [d["id"] for d in list_leads(query="0491 570 157")] == [records["lead"]]


def test_closed_records_come_last_and_are_labelled(logged_in_client, records):
    lost, _ = create_lead(company_name="Acme Lost", email="lost@x.example")
    mark_lost(lost["id"], lost_reason="No budget")
    merged, _ = create_lead(company_name="Acme Twice", email="twice@x.example")
    _, error = merge_leads(records["lead"], [merged["id"]])
    assert error is None
    update_campaign(records["campaign"], status="archived")
    assert _found("acme")["leads"] == [records["lead"], lost["id"], merged["id"]]
    html = logged_in_client.get("/search?q=acme").text
    for label in ("lost", f"merged into #{records['lead']}", "archived"):
        assert f">{label}</span>" in html


def test_results_page_links_each_record_and_works_as_a_plain_form(logged_in_client, records):
    bar = logged_in_client.get("/crm/pipeline").text
    assert re.search(r'<form[^>]*id="site-search"[^>]*method="get" action="/search"', bar)
    html = logged_in_client.get("/search?q=acme").text
    assert "5 results" in html and 'value="acme"' in html
    for href in (f"/contacts/partners/{records['person']}", f"/crm/leads/{records['lead']}",
                 f"/crm/deals/{records['deal']}/edit", f"/crm/campaigns/{records['campaign']}"):
        assert f'<a href="{href}">' in html
        assert logged_in_client.get(href, follow_redirects=False).status_code == 200
    assert "No results" in logged_in_client.get("/search?q=nobody").text
    for path in ("/search", "/search?q=+&kind=nope"):
        assert logged_in_client.get(path).status_code == 200


def test_query_is_escaped_and_capped(logged_in_client):
    html = logged_in_client.get("/search", params={"q": "<script>x" + "a" * 500}).text
    assert "<script>x" not in html
    assert len(search_all("a" * 500)["query"]) == MAX_QUERY


def test_each_kind_is_capped_with_a_link_to_the_rest(logged_in_client):
    for i in range(PER_KIND + 2):
        create_partner(f"R&D Smith {i}")
    html = logged_in_client.get("/search", params={"q": "r&d smith"}).text
    assert html.count('<li><a href="/contacts/partners/') == PER_KIND
    more = unescape(re.search(r'href="(/search\?[^"]+)">See all 7 partners', html)[1])
    html = logged_in_client.get(more).text
    assert html.count('<li><a href="/contacts/partners/') == PER_KIND + 2


def test_names_that_start_with_the_query_come_first(db):
    for name in ("Brianna", "Dan Mann", "Hannah", "Joanne", "Leanne", "Susanne"):
        create_partner(name)
    ann = create_partner("Tim Ann")
    anna = create_partner("Anna West")
    assert _found("ann")["partners"][0] == anna
    assert ann not in _found("ann")["partners"]


def test_search_needs_a_login(client):
    assert client.get("/search?q=a", follow_redirects=False).status_code == 303
    assert "site-search" not in client.get("/auth/login").text


# ---- In a browser ----

def _type(page, text):
    page.keyboard.type(text)
    page.wait_for_selector(".search-panel:not([hidden]) .search-count")


def test_keyboard_only(page, records):
    page.goto("/crm/pipeline")
    page.keyboard.press("/")
    _type(page, "acme")
    assert page.input_value("#site-search input") == "acme"  # the / was not typed
    assert page.text_content("#site-search [role=status]") == "5 results"
    focused = "document.activeElement.getAttribute('href') || document.activeElement.name"
    page.keyboard.press("ArrowDown")
    page.keyboard.press("ArrowDown")
    assert page.evaluate(focused) == f"/contacts/partners/{records['person']}"
    page.keyboard.press("Escape")
    assert page.evaluate(focused) == "q"
    assert page.is_hidden(".search-panel")
    assert page.input_value("#site-search input") == "acme"
    page.keyboard.press("ArrowDown")
    page.keyboard.press("Enter")
    page.wait_for_url(f"**/contacts/partners/{records['company']}")
    page.keyboard.press("Control+k")
    page.keyboard.type("acme")
    page.keyboard.press("Enter")
    page.wait_for_url("**/search?q=acme")


def test_slash_is_left_alone_in_a_field_and_ctrl_k_is_not(page):
    page.goto("/contacts/partners/new")
    page.focus("[name=website]")
    page.keyboard.type("a/b")
    assert page.input_value("[name=website]") == "a/b"
    page.keyboard.press("Control+Shift+k")
    page.keyboard.press("Control+/")
    assert page.evaluate("document.activeElement.name") == "website"
    page.keyboard.press("Control+k")
    assert page.evaluate("document.activeElement.name") == "q"


def test_a_slow_old_answer_does_not_replace_a_newer_one(page, records):
    def slow(route):
        if route.request.url.endswith("q=joinery"):
            time.sleep(0.6)
        route.continue_()

    page.route("**/search?*", slow)
    page.goto("/crm/pipeline")
    page.focus("#site-search input")
    page.keyboard.type("joinery")
    page.wait_for_timeout(350)  # past the debounce: the first request is out
    page.fill("#site-search input", "zoe@acme")
    page.wait_for_selector(".search-panel:not([hidden]) li")
    page.wait_for_timeout(800)
    text = page.text_content(".search-panel")
    assert "Zoë Doe" in text and "Joinery" not in text


def test_failure_and_ended_session_say_so_and_leaving_closes_it(page, records):
    page.goto("/crm/pipeline")
    page.focus("#site-search input")
    page.route("**/search?*", lambda route: route.fulfill(status=500, body="no"))
    _type(page, "acme")
    assert "did not answer" in page.text_content(".search-panel")
    page.unroute("**/search?*")
    page.context.clear_cookies()
    _type(page, " r")
    page.wait_for_timeout(500)
    assert "did not answer" in page.text_content(".search-panel")
    page.click("h1")
    assert page.is_hidden(".search-panel")


@pytest.mark.parametrize("scheme", ["light", "dark"])
@pytest.mark.parametrize("width", [390, 1440])
def test_the_open_panel_fits_and_is_readable(page, records, scheme, width):
    page.emulate_media(color_scheme=scheme, reduced_motion="reduce")
    page.set_viewport_size({"width": width, "height": 900})
    page.goto("/crm/pipeline")
    page.focus("#site-search input")
    _type(page, "acme")
    page.keyboard.press("ArrowDown")
    page.wait_for_timeout(300)
    box = page.locator(".search-panel").bounding_box()
    assert box["x"] >= 0 and box["x"] + box["width"] <= width
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    lefts = page.eval_on_selector_all(
        ".search-panel li a", "els => els.map(e => e.getBoundingClientRect().left)")
    assert len(set(lefts)) == 1  # one result per line
    for item in page.eval_on_selector_all(
            ".search-panel a, .search-panel .muted, .search-panel .pill, .search-panel h2", CONTRAST_JS):
        assert item["text"] >= 4.5, item
