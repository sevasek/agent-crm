"""One bar on every page, the Settings menu, and the words on screen."""
import re
from html import unescape

import pytest

from app.routers.admin import help_url
from app.routers.auth import DEFAULT_LANDING
from app.services import icp
from app.services.activities import log_activity
from app.services.catalog import create_service
from app.services.deals import create_deal, mark_lost
from app.services.lead_records import convert_lead, create_lead
from app.services.partners import create_partner

MAIN = ["/today", "/actions/calls", "/crm/leads", "/crm/pipeline", "/contacts/partners",
        "/crm/campaigns", "/settings"]
SETTINGS = ["/settings", "/activity", *(f"/definitions/{p}" for p in (
    "services", "stages", "deal-fields", "automations", "tags", "lost-reasons", "offers", "icp"))]


def _nav(html, label):
    found = re.search(rf'<nav class="[^"]*" aria-label="{label}">(.*?)</nav>', unescape(html), re.S)
    return found and re.findall(r'<a[^>]*href="([^"]+)"(?: aria-current="(\w+)")?>', found[1])


@pytest.mark.parametrize("path, current", [
    *((p, (p, "page")) for p in MAIN),
    ("/today/tasks", ("/today", "true")),
    ("/crm/deals", ("/crm/pipeline", "true")),
    ("/crm/deals/new", ("/crm/pipeline", "true")),
    ("/crm/leads/new", ("/crm/leads", "true")),
    ("/contacts/partners/new", ("/contacts/partners", "true")),
    ("/definitions/deal-fields", ("/settings", "true")),
    ("/activity", ("/settings", "true")),
])
def test_the_same_bar_on_every_page_marks_where_you_are(logged_in_client, path, current):
    html = logged_in_client.get(path).text
    links = _nav(html, "Main")
    assert [href for href, _ in links] == MAIN
    assert [link for link in links if link[1]] == [current]
    assert 'action="/auth/logout"' in html


def test_settings_and_definitions_share_a_second_menu(logged_in_client):
    for path in SETTINGS:
        links = _nav(logged_in_client.get(path).text, "Settings")
        assert [href for href, _ in links] == [*SETTINGS, help_url()]
        assert [link for link in links if link[1]] == [(path, "page")]
    assert _nav(logged_in_client.get("/crm/deals").text, "Settings") is None


def test_logged_out_pages_have_no_bar(client):
    assert _nav(client.get("/auth/login").text, "Main") is None


def test_board_and_list_link_to_each_other_and_keep_the_filters(logged_in_client):
    query = "?lost=1&tag=missing%3Abond"
    board = _nav(logged_in_client.get("/crm/pipeline" + query).text, "Deal view")
    assert board == [("/crm/pipeline" + query, "page"), ("/crm/deals" + query, "")]
    assert _nav(logged_in_client.get("/crm/deals").text, "Deal view") == [
        ("/crm/pipeline", ""), ("/crm/deals", "page")]


def test_apps_page_redirects_to_the_landing_page(logged_in_client):
    resp = logged_in_client.get("/apps", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"] == DEFAULT_LANDING


def test_screens_say_deal_and_show_no_codes(logged_in_client):
    service = create_service("Consulting", "consulting")
    deal = create_deal(create_partner("Jane Doe", email="jane@acme.example"), service)
    lead, _ = create_lead(company_name="Acme", email="jane@acme.example", linkedin_url="https://linkedin.com/in/jane")
    icp.create_criterion("team_size", "is_not_null", "", weight=1)
    for path in ("/crm/pipeline", "/crm/deals", "/crm/deals?lost=1", "/crm/deals/new",
                 f"/crm/deals/{deal}", f"/crm/deals/{deal}/edit", "/crm/leads", f"/crm/leads/{lead['id']}",
                 "/actions/calls", "/definitions/lost-reasons", "/definitions/icp",
                 "/definitions/automations"):
        html = logged_in_client.get(path).text
        text = re.sub(r"<[^>]+>", " ", html).lower()
        assert "opportunit" not in text, path
        for code in ("convert_lead", "no_research_notes", "possible_duplicate", "is_not_null",
                     "has_tag", "team_size"):
            assert code not in text, (path, code)
    lead_page = logged_in_client.get(f"/crm/leads/{lead['id']}").text
    assert "no research notes" in lead_page
    assert "Partner #" in lead_page and "same email" in lead_page


def test_activity_notes_show_no_codes(logged_in_client, monkeypatch):
    """Notes the app writes itself: a conversion and a failed nurture hand-off."""
    monkeypatch.setenv("NURTURE_WEBHOOK_URL", "http://hooks.test/nurture")
    create_service("Consulting", "consulting")
    icp.create_criterion("deal_tag", "has_tag", "referral", weight=2)
    icp.create_criterion("team_size", "gte", "5", weight=1)
    lead, _ = create_lead(company_name="Acme", email="jane@acme.example", team_size=9, tags=["referral"])
    result, error = convert_lead(lead["id"], service_slug="consulting")
    assert error is None
    mark_lost(lead["id"], lost_reason="Not now")
    for path in (f"/crm/deals/{lead['id']}", f"/crm/deals/{lead['id']}/edit", f"/contacts/partners/{result['partner']['id']}"):
        text = re.sub(r"<[^>]+>", " ", logged_in_client.get(path).text)
        assert "Lead turned into a deal. Fit 3/3 matched: Lead or deal has tag referral, Team size." in text
        assert "has no nurture list set" in text
        for code in ("deal_tag", "team_size", "nurture_list_slug", "opportunit"):
            assert code not in text.lower(), (path, code)


def test_a_note_someone_typed_is_shown_as_typed(logged_in_client):
    partner = create_partner("Jane Doe")
    log_activity(partner, "note", "Converted lead to opportunity Acme Opportunity Fund")
    assert "Converted lead to opportunity Acme Opportunity Fund" in (
        logged_in_client.get(f"/contacts/partners/{partner}").text)
