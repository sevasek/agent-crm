"""Page titles, the tab icon, the login form, and the not-found and
server-error pages (#292)."""
import re
import sqlite3
from html import unescape
from xml.etree import ElementTree

import pytest

from app.database import get_db
from app.services.campaigns import create_campaign
from app.services.catalog import create_service
from app.services.deals import create_deal
from app.services.lead_records import create_lead
from app.services.partners import create_partner
from tests.test_definitions import HERE, _post, saved  # noqa: F401  (fixture)

BROWSER = {"Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"}
NAV = 'aria-label="Main"'


def _title(html):
    return unescape(re.search(r"<title>(.*?)</title>", html, re.S).group(1))


@pytest.fixture()
def records(logged_in_client):
    partner = create_partner("Zoe </title><b>")
    deal = create_deal(partner, create_service("Consulting", "consulting"))
    lead, _ = create_lead(company_name="Acme & Sons")
    campaign, _ = create_campaign("Spring push")
    return {"partner": partner, "deal": deal, "lead": lead["id"], "campaign": campaign["id"]}


@pytest.mark.parametrize("url, title", [
    ("/contacts/partners/{partner}", "Zoe </title><b>"),
    ("/contacts/partners/{partner}/edit", "Edit partner: Zoe </title><b>"),
    ("/crm/deals/{deal}", "Zoe </title><b>"),
    ("/crm/deals/{deal}/edit", "Edit deal: Zoe </title><b>"),
    ("/actions/deals/{deal}/call", "Call Zoe </title><b>"),
    ("/crm/leads/{lead}", "Acme & Sons"),
    ("/crm/campaigns/{campaign}", "Spring push"),
    ("/crm/campaigns/{campaign}/edit", "Edit campaign: Spring push"),
    ("/crm/deals/new", "New deal"),
    ("/crm/leads/new", "New lead"),
    ("/crm/pipeline", "Pipeline"),
])
def test_title_names_the_record(logged_in_client, records, url, title):
    html = logged_in_client.get(url.format(**records)).text
    assert _title(html) == f"{title} — agent-crm"
    assert "</title><b>" not in html


def test_the_question_before_won_names_the_deal(logged_in_client, records):
    html = _post(logged_in_client, f"/crm/deals/{records['deal']}/stage", stage="won").text
    assert _title(html) == "Mark Zoe </title><b> (Consulting) as won — agent-crm"


def test_definition_titles_name_the_record(logged_in_client, saved):  # noqa: F811
    titles = {_title(logged_in_client.get(url).text) for url in saved.values()}
    assert len(titles) == len(saved)
    for title in titles:
        assert re.fullmatch(r"Edit [a-z ]+: \S.* — agent-crm", title), title


def test_the_tab_icon_is_served(client):
    href = re.search(r'<link rel="icon"[^>]*href="([^"]+)"', client.get("/auth/login").text).group(1)
    icon = client.get(href)
    assert icon.status_code == 200 and icon.headers["content-type"].startswith("image/svg+xml")
    ElementTree.fromstring(icon.text)  # a browser shows nothing for an SVG that is not valid XML


def test_login_form_works_with_a_password_manager(client):
    html = client.get("/auth/login").text
    email = re.search(r'<input[^>]*name="email"[^>]*>', html).group()
    assert 'autocomplete="username"' in email and "autofocus" in email
    assert 'autocomplete="current-password"' in re.search(r'<input[^>]*name="password"[^>]*>', html).group()


def test_expired_won_question_does_not_list_our_own_field(logged_in_client, records):
    resp = logged_in_client.post(f"/crm/deals/{records['deal']}/stage", headers=HERE, data={
        "csrf_token": "old", "stage": "won", "confirm": "won"})
    assert "<dt>Stage</dt>" in resp.text and "<dt>Confirm</dt>" not in resp.text
    assert 'name="confirm" value="won"' in resp.text  # still sent again


# ---- Not found

@pytest.mark.parametrize("url", ["/no-such-page", "/crm/nope", "/contacts/partners/abc"])
def test_unknown_address_is_a_page_with_the_navigation(logged_in_client, url):
    resp = logged_in_client.get(url, headers=BROWSER)
    assert resp.status_code == 404
    assert "<h1>Page not found</h1>" in resp.text and NAV in resp.text


def test_an_address_that_only_takes_forms_is_a_page_too(logged_in_client):
    resp = logged_in_client.get("/auth/logout", headers=BROWSER)
    assert resp.status_code == 405 and resp.headers["allow"] == "POST"
    assert "<h1>Page not found</h1>" in resp.text


@pytest.mark.parametrize("url, noun", [
    ("/contacts/partners/{id}", "Partner"), ("/contacts/partners/{id}/edit", "Partner"),
    ("/crm/deals/{id}", "Deal"), ("/crm/deals/{id}/edit", "Deal"), ("/actions/deals/{id}/call", "Deal"),
    ("/crm/leads/{id}", "Lead"), ("/crm/campaigns/{id}", "Campaign"), ("/crm/campaigns/{id}/edit", "Campaign"),
])
@pytest.mark.parametrize("record_id", [999, 10**30])
def test_a_record_that_is_not_there(logged_in_client, url, noun, record_id):
    resp = logged_in_client.get(url.format(id=record_id), follow_redirects=False)
    assert resp.status_code == 404
    assert f"<h1>{noun} not found</h1>" in resp.text and NAV in resp.text


def test_signed_out_every_unknown_address_looks_the_same(client):
    pages = [client.get(url, headers=BROWSER) for url in ("/no-such-page", "/crm/nope", "/settings/nope")]
    assert {p.status_code for p in pages} == {404}
    assert len({p.text for p in pages}) == 1
    assert "<nav" not in pages[0].text
    # A record's address still asks for a login, whether or not the record is there.
    resp = client.get("/crm/deals/999", headers=BROWSER, follow_redirects=False)
    assert resp.status_code == 303 and resp.headers["location"].startswith("/auth/login")
    resp = client.get("/contacts/partners/abc", headers=BROWSER, follow_redirects=False)
    assert resp.status_code == 303


@pytest.mark.parametrize("url, headers, answer", [
    ("/api/v1/nope", BROWSER, {"error": "not_found"}),
    ("/no-such-page", {**BROWSER, "HX-Request": "true"}, {"detail": "Not Found"}),
    ("/no-such-page", {}, {"detail": "Not Found"}),
])
def test_other_callers_keep_their_answer(logged_in_client, url, headers, answer):
    resp = logged_in_client.get(url, headers=headers)
    assert resp.status_code == 404 and resp.json() == answer


# ---- Server error

@pytest.fixture()
def broken(logged_in_client, monkeypatch):
    """The database fails as soon as the request has looked up who is signed in."""
    from app import database

    def fail(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    def list_campaigns(*args, **kwargs):
        monkeypatch.setattr(database.sqlite3, "connect", fail)
        with get_db():
            pass

    monkeypatch.setattr("app.services.campaigns.list_campaigns", list_campaigns)
    return logged_in_client


def test_server_error_page_has_the_navigation_and_needs_no_database(broken):
    resp = broken.get("/crm/campaigns", headers=BROWSER)
    assert resp.status_code == 500
    assert "<h1>Something went wrong</h1>" in resp.text and NAV in resp.text
    assert "disk I/O" not in resp.text
    assert resp.headers["x-frame-options"] == "DENY"


@pytest.mark.parametrize("headers", [{}, {**BROWSER, "HX-Request": "true"}])
def test_server_error_stays_plain_for_scripts_and_htmx(broken, headers):
    resp = broken.get("/crm/campaigns", headers=headers)
    assert (resp.status_code, resp.text) == (500, "Internal Server Error")


def test_a_broken_error_page_falls_back_to_the_plain_answer(broken, monkeypatch):
    from app.routers import admin

    def fail(request):
        raise RuntimeError("base.html is broken")

    monkeypatch.setattr(admin, "server_error_page", fail)
    resp = broken.get("/crm/campaigns", headers=BROWSER)
    assert (resp.status_code, resp.text) == (500, "Internal Server Error")
