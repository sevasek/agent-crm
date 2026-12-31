"""How stages, money and dates read on the pages (#277, #278, #292)."""
import re
from datetime import datetime, timedelta, timezone
from html import unescape

import pytest

from app.database import get_db
from app.dates import format_day, format_when
from app.services import pipeline_stages
from app.services.activities import log_activity
from app.services.auth import set_user_currency
from app.services.campaigns import create_campaign
from app.services.catalog import create_service
from app.services.deals import create_deal, set_deal_stage
from app.services.lead_records import create_lead
from app.services.offers import create_offer, format_money, update_offer
from app.services.partners import create_partner

NOW = datetime(2026, 12, 27, 5, 9, 5, tzinfo=timezone.utc)


# --- money ----------------------------------------------------------------

@pytest.mark.parametrize("value, currency, shown", [
    (25000, "EUR", "€25,000"),
    (25000, "USD", "$25,000"),
    (1234567, "GBP", "£1,234,567"),
    (1234.5, "AUD", "$1,234.50"),
    (1234.999, "AUD", "$1,235"),
    (0, "USD", "$0"),
    (-1500, "USD", "-$1,500"),
    (-0.001, "USD", "$0"),
    (25000, "JPY", "¥25,000"),
    (1234.56, "JPY", "¥1,235"),
    (1200, "CHF", "CHF 1,200"),
    (1200, None, "$1,200"),
    (None, "USD", ""),
    ("", "USD", ""),
    ("abc", "USD", ""),
    (float("inf"), "USD", ""),
    (float("nan"), "USD", ""),
])
def test_format_money(value, currency, shown):
    assert format_money(value, currency) == shown


def test_offer_price_anchor_uses_the_offers_currency(db):
    offer, _ = create_offer("Retainer", price=1500, currency="EUR")
    assert offer["price_anchor"] == "€1,500"
    assert update_offer(offer["id"], price=2000)[0]["price_anchor"] == "€2,000"
    assert update_offer(offer["id"], price=2000, currency="JPY")[0]["price_anchor"] == "¥2,000"


# --- dates ----------------------------------------------------------------

def text_of(tag):
    return re.sub(r"<[^>]+>", "", str(tag))


def title_of(tag):
    return re.search(r'title="([^"]*)"', str(tag)).group(1)


@pytest.mark.parametrize("ago, shown", [
    (timedelta(seconds=-20), "just now"),
    (timedelta(seconds=20), "just now"),
    (timedelta(minutes=1), "1 minute ago"),
    (timedelta(minutes=59, seconds=59), "59 minutes ago"),
    (timedelta(hours=1), "1 hour ago"),
    (timedelta(hours=2, minutes=30), "2 hours ago"),
    (timedelta(hours=23, minutes=59), "23 hours ago"),
    (timedelta(hours=24), "26 Dec"),
    (timedelta(days=400), "22 Nov 2025"),
    (timedelta(hours=-3), "27 Dec"),
    (timedelta(days=-10), "6 Jan 2027"),
])
def test_format_when_recent_then_date(monkeypatch, ago, shown):
    monkeypatch.setenv("TZ", "UTC")
    stored = (NOW - ago).strftime("%Y-%m-%d %H:%M:%S")
    assert text_of(format_when(stored, now=NOW)) == shown


@pytest.mark.parametrize("stored", [
    "2026-12-27 05:09:05", "2026-12-27T05:09:05", "2026-12-27T05:09:05.123456",
    "2026-12-27T05:09:05Z", "2026-12-27T16:09:05+11:00",
])
def test_format_when_reads_every_stored_form_as_the_same_moment(monkeypatch, stored):
    monkeypatch.setenv("TZ", "Australia/Sydney")
    tag = format_when(stored, now=NOW + timedelta(hours=2, minutes=1))
    assert text_of(tag) == "2 hours ago"
    assert title_of(tag) == "27 Dec 2026, 16:09:05 AEDT"
    assert 'datetime="2026-12-27T05:09:05Z"' in tag


@pytest.mark.parametrize("stored, exact", [
    # Sydney leaves daylight saving at 16:00 UTC on 4 April 2026: 02:30 happens twice.
    ("2026-04-04 15:30:00", "5 Apr 2026, 02:30:00 AEDT"),
    ("2026-04-04 16:30:00", "5 Apr 2026, 02:30:00 AEST"),
    # and enters it at 16:00 UTC on 3 October 2026: 02:30 does not happen.
    ("2026-10-03 15:59:59", "4 Oct 2026, 01:59:59 AEST"),
    ("2026-10-03 16:00:00", "4 Oct 2026, 03:00:00 AEDT"),
])
def test_format_when_follows_daylight_saving(monkeypatch, stored, exact):
    monkeypatch.setenv("TZ", "Australia/Sydney")
    assert title_of(format_when(stored, now=NOW)) == exact
    assert text_of(format_when(stored, full=True, now=NOW)) == exact


def test_hours_ago_counts_real_hours_across_a_clock_change(monkeypatch):
    monkeypatch.setenv("TZ", "Australia/Sydney")
    now = datetime(2026, 4, 4, 17, 0, tzinfo=timezone.utc)
    assert text_of(format_when("2026-04-04 15:00:00", now=now)) == "2 hours ago"


def test_the_year_is_judged_in_the_install_timezone(monkeypatch):
    # Already 2027 in Sydney, still 2026 in UTC.
    now = datetime(2026, 12, 31, 20, 0, tzinfo=timezone.utc)
    monkeypatch.setenv("TZ", "Australia/Sydney")
    assert text_of(format_when("2026-12-30 01:00:00", now=now)) == "30 Dec 2026"
    monkeypatch.setenv("TZ", "UTC")
    assert text_of(format_when("2026-12-30 01:00:00", now=now)) == "30 Dec"


@pytest.mark.parametrize("zone", ["UTC", "Pacific/Kiritimati", "Pacific/Pago_Pago", "Australia/Sydney"])
@pytest.mark.parametrize("stored", ["2020-03-01", "2020-03-01T23:30:00", "2020/03/01"])
def test_date_only_values_never_shift(monkeypatch, zone, stored):
    monkeypatch.setenv("TZ", zone)
    tag = format_day(stored)
    assert text_of(tag) == "1 Mar 2020"
    assert 'datetime="2020-03-01"' in tag
    assert title_of(tag) == "Sunday 1 March 2020"
    assert text_of(format_when("2020-03-01")) == "1 Mar 2020"


def test_dates_blank_and_unreadable_values():
    for fmt in (format_day, format_when):
        assert fmt(None) == "" and fmt("") == ""
        assert fmt("<b>soon</b>") == "&lt;b&gt;soon&lt;/b&gt;"


# --- pages ----------------------------------------------------------------

@pytest.fixture()
def crm(logged_in_client, monkeypatch):
    """One deal, follow-on, lead and campaign, with Qualified renamed to Discovery."""
    monkeypatch.setenv("TZ", "Australia/Sydney")
    slug = "spring"
    campaign, error = create_campaign("Spring", slug=slug, target_won_value=90000, start_date="2020-03-01")
    assert not error
    service = create_service("Audit", "audit")
    other = create_service("Rebuild", "rebuild")
    company = create_partner("Acme", is_company=True)
    person = create_partner("Sam", parent_id=company, phone="0491 570 006")
    tags = [f"campaign:{slug}"]
    deal = create_deal(person, service, value_estimate=25000, stage="new", tags=tags,
                       next_action="Ring", next_action_date="2020-03-01")
    set_deal_stage(deal, "qualified")
    child = create_deal(person, other, value_estimate=1234.5, stage="qualified", parent_deal_id=deal)
    lead = create_lead(company_name="Bluegum", contact_name="Lee", email="lee@example.com", source="web")[0]["id"]
    with get_db() as db:
        db.execute("UPDATE deals SET partner_id = ?, stage = 'qualified' WHERE id = ?", (person, lead))
        db.execute("UPDATE activities SET occurred_at = '2020-06-30 20:00:00' WHERE deal_id = ?", (deal,))
        db.commit()
    log_activity(None, "research", "Found them", deal_id=lead)
    pipeline_stages.update_stage("qualified", label="Discovery <1>")
    return {
        "get": lambda url: logged_in_client.get(url).text, "client": logged_in_client,
        "deal": deal, "child": child, "lead": lead, "person": person, "company": company,
        "campaign": campaign["id"],
    }


PAGES = {
    "deals": "/crm/deals", "pipeline": "/crm/pipeline", "deal": "/crm/deals/{deal}", "deal form": "/crm/deals/{deal}/edit",
    "child deal": "/crm/deals/{child}/edit", "new deal": "/crm/deals/new?partner_id={person}",
    "person": "/contacts/partners/{person}", "company": "/contacts/partners/{company}",
    "campaign": "/crm/campaigns/{campaign}", "call": "/actions/deals/{deal}/call",
    "calls": "/actions/calls", "lead": "/crm/leads/{lead}", "automations": "/definitions/automations/new",
}


def visible(html):
    """Text a person sees, including hover titles, without other attributes."""
    main = html[html.index("<main"):]
    titles = " ".join(re.findall(r'title="([^"]*)"', main))
    return unescape(re.sub(r"<[^>]+>", " ", main) + " " + titles)


@pytest.mark.parametrize("page", PAGES)
def test_renamed_stage_shows_its_new_label(crm, page):
    text = visible(crm["get"](PAGES[page].format(**crm)))
    assert "Discovery <1>" in text
    # "Qualified pool" is a role; the key itself is lower case.
    assert not re.search(r"\bqualified\b", text)


def test_stage_history_is_relabelled_on_screen_only(crm):
    page = visible(crm["get"](f"/contacts/partners/{crm['person']}"))
    assert "Stage changed: New -> Discovery <1>" in page
    with get_db() as db:
        bodies = [r["body"] for r in db.execute("SELECT body FROM activities")]
    assert "Stage changed: new -> qualified" in bodies


def test_a_note_that_looks_like_stage_history_is_left_alone(crm):
    log_activity(crm["person"], "note", "Stage changed: new -> qualified")
    assert "Stage changed: new -> qualified" in visible(crm["get"](f"/contacts/partners/{crm['person']}"))


def test_empty_call_list_names_the_renamed_stage(logged_in_client):
    pipeline_stages.update_stage("qualified", label="Discovery")
    text = visible(logged_in_client.get("/actions/calls").text)
    assert "No Discovery deals with a phone number" in text


def test_stage_key_stays_in_the_definitions_key_column(crm):
    assert "<code>qualified</code>" in crm["get"]("/definitions/stages")


@pytest.mark.parametrize("page", [
    "/crm/deals", "/crm/pipeline", "/contacts/partners/{person}", "/crm/campaigns/{campaign}",
    "/actions/calls", "/actions/deals/{deal}/call",
])
def test_amounts_use_the_chosen_currency(crm, page):
    set_user_currency(1, "EUR")
    text = visible(crm["get"](page.format(**crm)))
    assert "€25,000" in text and "$" not in text


@pytest.mark.parametrize("page", [
    "/crm/deals/new", "/crm/deals/{deal}", "/crm/deals/{deal}/edit", "/crm/leads/{lead}", "/definitions/offers/new",
    "/crm/campaigns/new",
])
def test_forms_name_the_chosen_currency(crm, page):
    set_user_currency(1, "JPY")
    html = crm["get"](page.format(**crm))
    html = html[html.index("<main"):]
    assert "JPY" in html and "$" not in html and "USD" not in html


def test_campaign_value_figures_are_money(crm):
    text = visible(crm["get"](f"/crm/campaigns/{crm['campaign']}"))
    assert re.search(r"Won value\s+\(\s*\$90,000\s*\)", text)


def test_new_offers_take_the_chosen_currency(crm):
    set_user_currency(1, "GBP")
    csrf = crm["get"]("/definitions/offers").split('name="csrf_token" value="')[1].split('"')[0]
    crm["client"].post("/definitions/offers/new", data={"csrf_token": csrf, "name": "Day rate", "price": "1500"})
    crm["client"].post(f"/actions/deals/{crm['deal']}/offer/new", data={"csrf_token": csrf, "name": "Mid-call"})
    with get_db() as db:
        rows = {r["name"]: (r["currency"], r["price_anchor"]) for r in db.execute("SELECT * FROM offers")}
    assert rows["Day rate"] == ("GBP", "£1,500")
    assert rows["Mid-call"] == ("GBP", None)


def test_pages_show_local_time_and_unshifted_dates(crm):
    html = crm["get"](f"/actions/deals/{crm['deal']}/call")
    # 20:00 UTC on 30 June is 1 July in Sydney.
    assert '<time datetime="2020-06-30T20:00:00Z" title="1 Jul 2020, 06:00:00 AEST">1 Jul 2020</time>' in html
    assert '<time datetime="2020-03-01" title="Sunday 1 March 2020">1 Mar 2020</time>' in html


def test_reading_captured_on_a_date_keeps_that_date(crm, monkeypatch):
    from app.services.partner_metrics import record_snapshot
    monkeypatch.setenv("TZ", "America/New_York")
    record_snapshot(crm["company"], "google-rating", source="maps", numeric_value=4.8, captured_at="2020-08-01")
    assert ">1 Aug 2020</time>" in crm["get"](f"/contacts/partners/{crm['company']}")


def test_stage_labels_take_one_query_however_many_deals(crm, monkeypatch):
    calls = []
    real = pipeline_stages.list_stages
    monkeypatch.setattr(pipeline_stages, "list_stages", lambda: calls.append(1) or real())

    def count():
        calls.clear()
        crm["get"]("/crm/deals")
        return len(calls)

    before = count()
    for i in range(5):
        create_deal(create_partner(f"P{i}"), 1, stage="qualified")
    calls_with_more = count()
    assert calls_with_more == before


def test_offer_with_no_currency_is_usd_on_screen_and_when_saved(crm):
    """Offers older than the currency column hold NULL; their prices were USD."""
    offer, _ = create_offer("Old", price=350)
    with get_db() as db:
        db.execute("UPDATE offers SET currency = NULL WHERE id = ?", (offer["id"],))
        db.commit()
    set_user_currency(1, "EUR")
    assert ">$350<" in crm["get"]("/definitions/offers")
    html = crm["get"](f"/definitions/offers/{offer['id']}/edit")
    box = re.search(r'name="currency" value="([^"]*)"', html)
    assert box.group(1) == "USD"
    csrf = html.split('name="csrf_token" value="')[1].split('"')[0]
    crm["client"].post(f"/definitions/offers/{offer['id']}/edit", data={
        "csrf_token": csrf, "name": "Old", "price": "400", "currency": box.group(1),
    })
    with get_db() as db:
        row = db.execute("SELECT price, currency FROM offers WHERE id = ?", (offer["id"],)).fetchone()
    assert (row["price"], row["currency"]) == (400, "USD")


@pytest.mark.parametrize("page", ["deals", "deal", "person", "company", "campaign", "calls"])
def test_stage_pills_keep_the_label_as_typed(crm, page):
    """.pill capitalises raw values such as "opportunity"; a label is shown as typed."""
    pipeline_stages.update_stage("qualified", label="Discovery call")
    html = crm["get"](PAGES[page].format(**crm))
    pills = re.findall(r'<span class="([^"]*)"[^>]*>Discovery call', html)
    assert pills and all("pill-stage" in classes.split() for classes in pills)
    css = crm["get"]("/static/style.css")
    assert re.search(r"\.pill-stage \{ text-transform: none; \}", css)
    assert css.index(".pill-stage {") > css.index(".pill {")


# --- hover text on the campaign pages (#311) --------------------------------

def test_campaign_hover_text_is_plain(logged_in_client, db):
    with get_db() as conn:
        user_id = conn.execute("SELECT id FROM users").fetchone()[0]
    set_user_currency(user_id, "EUR")
    service = create_service("Consulting", "consulting")
    create_deal(create_partner("Jane"), service, stage="won", value_estimate=22500.5, tags=["campaign:push"])
    windows = {
        "Push": ("2026-12-01", "2027-02-28"), "Ended": ("2026-01-01", "2026-02-01"),
        "Future": ("2999-01-01", "2999-03-01"), "Open": ("2026-12-01", None), "Bare": (None, None),
    }
    titles = set()
    for name, (start, deadline) in windows.items():
        campaign, error = create_campaign(
            name=name, start_date=start, deadline=deadline, target_won_value=90000,
            target_leads=4, target_contacts=3, target_conversations=3, target_advanced=0, target_won=3,
        )
        assert not error
        for period in ("week", "month", "year"):
            if name == "Future" and period == "week":
                continue  # a thousand years of weeks
            page = logged_in_client.get(f"/crm/campaigns/{campaign['id']}?period={period}")
            assert page.status_code == 200
            titles |= set(re.findall(r'<span[^>]* title="([^"]*)"', page.text))
    listing = logged_in_client.get("/crm/campaigns").text
    titles |= set(re.findall(r'<span[^>]* title="([^"]*)"', listing))
    titles = {unescape(t) for t in titles}

    assert "Actual €22,500.50. Target €90,000." in titles
    assert any(t.startswith("Starts 1 Dec 2026. Deadline 28 Feb 2027. Today is ") for t in titles)
    assert any(re.search(r"Primary target: Leads\. Complete 25%\. Time elapsed [\d.]+%\.", t) for t in titles)
    assert "Won 1. Lost 0." in titles
    for title in titles:
        assert not re.search(r"[_=*/()—]|\d{4}-\d\d|\d\.\d{3}|None|zero-length", title), title


def test_every_campaign_figure_has_hover_words(logged_in_client, db):
    """A new input in the calculator must get a label here, or its hover text would miss it."""
    from app.routers.admin import _HOVER_LABELS
    from app.services.campaign_metrics import compute_campaign_metrics

    keys = set()

    def walk(node):
        if isinstance(node, dict):
            for name in ("inputs", "status_inputs"):
                keys.update(node.get(name) or ())
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    targets = dict.fromkeys(("leads", "contacts", "conversations", "advanced", "won", "won_value"), 5)
    walk(compute_campaign_metrics(
        {"start_date": "2026-12-01", "deadline": "2026-12-31", "targets": targets},
        [], [], "2026-12-27", "UTC", period="month"))
    assert keys - {"unclamped_days"} == set(_HOVER_LABELS)
