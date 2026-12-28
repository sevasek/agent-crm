"""Leads, Deals and Partners: counts, paging, sorting, filters and empty messages."""
import re

import pytest

from app.database import get_db
from app.services import icp
from app.services.catalog import create_service
from app.services.deal_tags import apply_deal_tags
from app.services.deals import create_deal, mark_lost
from app.services.lead_records import create_lead, find_leads, lead_details, list_leads
from app.services.partner_tags import apply_partner_tags
from app.services.partners import create_partner, list_partners
from app.services.partner_metrics import record_snapshot
from tests.test_button_layout_browser import base_url, page, playwright_sync  # noqa: F401  (fixtures)
from tests.test_messages_browser import Gate

expect = playwright_sync.expect
LISTS = {"/crm/leads": "leads", "/crm/deals": "deals", "/contacts/partners": "partners"}


@pytest.fixture()
def many(logged_in_client):
    """60 leads, 60 deals and 60 partners, numbered in the order they were made."""
    sid = create_service("Consulting", "consulting")
    for i in range(60):
        pid = create_partner(f"Partner {i:02}", email=f"p{i:02}@example.com")
        create_deal(pid, sid, value_estimate=1000 + i, tags=["even" if i % 2 == 0 else "odd"])
        create_lead(company_name=f"Lead {i:02}", email=f"l{i:02}@example.com",
                    owner_key="alice" if i % 2 else "bob")
    return logged_in_client


def _rows(html):
    return re.findall(r"(?:Partner|Lead) \d\d(?=</a>)", html.split("<tbody>")[1])


def _count(html):
    return re.search(r'id="list-count"[^>]*>([^<]*)<', html).group(1)


def _link(html, pattern):
    return re.search(f'<a[^>]*{pattern}[^>]*>', html).group(0).split('href="')[1].split('"')[0].replace("&amp;", "&")


@pytest.mark.parametrize("path", LISTS)
def test_pages_show_every_row_once_with_a_total(many, path):
    first = many.get(path).text
    assert _count(first) == f"1–50 of 60 {LISTS[path]}"
    assert 'rel="prev"' not in first
    second = many.get(_link(first, 'rel="next"')).text
    assert _count(second) == f"51–60 of 60 {LISTS[path]}"
    assert 'rel="next"' not in second and 'rel="prev"' in second
    assert len(set(_rows(first) + _rows(second))) == 60 == len(_rows(first)) + len(_rows(second))


@pytest.mark.parametrize("path", LISTS)
@pytest.mark.parametrize("bad", ["0", "-3", "x", "999", "9" * 5000])
def test_a_page_that_does_not_exist_shows_the_nearest(many, path, bad):
    resp = many.get(path, params={"page": bad})
    assert resp.status_code == 200 and _rows(resp.text)


def test_page_and_sort_links_keep_the_filters(many):
    html = many.get("/crm/leads?q=lead&sort=name&dir=desc").text
    assert _link(html, 'rel="next"') == "/crm/leads?q=lead&sort=name&dir=desc&page=2"
    assert _link(html, 'id="sort-fit"') == "/crm/leads?q=lead&sort=fit"
    assert _link(html, 'id="sort-name"') == "/crm/leads?q=lead&sort=name"
    html = many.get("/crm/deals?tag=even&sort=value").text
    assert _link(html, 'id="sort-deal"') == "/crm/deals?tag=even&sort=deal"
    assert 'href="/crm/deals?tag=even&amp;due=1&amp;sort=value"' in html


@pytest.mark.parametrize("path,column", [
    ("/crm/leads", "name"), ("/crm/deals", "deal"), ("/contacts/partners", "name"), ("/contacts/partners", "email"),
])
def test_headers_sort_and_say_so(many, path, column):
    for direction, word in (("asc", "ascending"), ("desc", "descending")):
        html = many.get(f"{path}?sort={column}&dir={direction}").text
        rows = _rows(html)
        assert rows == sorted(rows, reverse=direction == "desc")
        assert rows[0].endswith("00" if direction == "asc" else "59")
        assert re.findall(r'aria-sort="(\w+)"', html) == [word]


def test_every_sort_works_both_ways(many):
    for path in LISTS:
        columns = re.findall(r'id="sort-(\w+)"', many.get(path).text)
        assert len(columns) >= 6
        for column in columns:
            for direction in ("asc", "desc"):
                html = many.get(f"{path}?sort={column}&dir={direction}").text
                assert len(_rows(html)) == 50, (path, column)
                assert f'aria-sort="{direction}ending"' in html


def test_rows_with_no_value_sort_last_both_ways(logged_in_client):
    create_partner("No Email")
    create_partner("Has Email", email="a@example.com")
    for direction in ("asc", "desc"):
        assert list_partners(sort="email", direction=direction)[-1]["name"] == "No Email"
    create_lead(company_name="Undated")
    create_lead(company_name="Dated", next_action_date="2026-01-01")
    for descending in (False, True):
        assert find_leads(sort="next_action_date", descending=descending)[-1]["company_name"] == "Undated"


# ---------- Deals ----------

def test_one_lost_filter_shows_every_lost_deal(logged_in_client):
    sid = create_service("Consulting", "consulting")
    for name, stage in (("Lost Early", "new"), ("Lost Late", "qualified")):
        mark_lost(create_deal(create_partner(name), sid, stage=stage), lost_reason="Not a fit")
    old = create_deal(create_partner("Made Lost"), sid, stage="lost")
    with get_db() as conn:  # older versions left such a deal open
        conn.execute("UPDATE deals SET active = 1, lost_reason_id = NULL, closed_at = NULL WHERE id = ?", (old,))
        conn.commit()
    create_deal(create_partner("Still Open"), sid)
    for url in ("/crm/deals?lost=1", "/crm/deals?stage=lost"):  # the second is an old link
        html = logged_in_client.get(url).text
        assert all(name in html for name in ("Lost Early", "Lost Late", "Made Lost"))
        assert "Still Open" not in html
        assert re.search(r'aria-current="true">Lost</a>', html)
    form = html.split("list-filters")[1].split("</form>")[0]
    assert form.count(">Lost<") == 1
    late = logged_in_client.get("/crm/deals?lost=1&stage=qualified").text
    assert "Lost Late" in late and "Lost Early" not in late


# ---------- Empty messages ----------

@pytest.mark.parametrize("path", LISTS)
def test_empty_list_says_none_yet_even_with_a_filter_on(logged_in_client, path):
    for query in ("", "?tag=vip", "?q=x"):
        html = logged_in_client.get(path + query).text
        assert f"No {LISTS[path]} yet." in html
        assert "Learn more" in html


def test_no_match_says_so_and_clears(many):
    for url, clear in (("/crm/leads?q=zzz&due=1&sort=fit", "/crm/leads?sort=fit"),
                       ("/crm/deals?tag=nope", "/crm/deals"), ("/crm/deals?tag=not+valid!", "/crm/deals"),
                       ("/contacts/partners?q=zzz", "/contacts/partners"),
                       ("/contacts/partners?tag=not+valid!", "/contacts/partners")):
        html = many.get(url).text
        assert "match these filters." in html and "yet." not in html
        assert f'<a href="{clear}">Clear filters</a>' in html
        assert "Learn more" not in html


def test_only_lost_records_is_not_none_yet(logged_in_client):
    lead, _ = create_lead(company_name="Gone")
    mark_lost(lead["id"], lost_reason="Not a fit")
    mark_lost(create_deal(create_partner("Bo"), create_service("C", "consulting")), lost_reason="Not a fit")
    for path in ("/crm/leads", "/crm/deals"):
        html = logged_in_client.get(path).text
        assert f"No open {LISTS[path]}." in html and f'href="{path}?lost=1">Show lost' in html


# ---------- Leads: details for the page only ----------

def test_list_details_match_one_lead_at_a_time(db):
    """The batch lookups give what get_lead works out for a single lead."""
    company = create_partner("Acme", is_company=True)
    apply_partner_tags(company, add=["dental"])
    record_snapshot(company, "google-rating", numeric_value=4.8, source="google-maps")
    person = create_partner("Pat", parent_id=company)
    for field, operator, value, extra in (
        ("company_tag", "has_tag", "dental", {}), ("deal_tag", "has_tag", "vip", {}),
        ("company_metric", "gte", "4", {"metric_key": "google-rating"}), ("industry", "fuzzy_match", "dentist", {}),
    ):
        assert icp.create_criterion(field, operator, value, weight=2, **extra)[1] is None
    for n, partner_id in enumerate((company, person, create_partner("Solo"), None)):
        lead, _ = create_lead(company_name=f"Lead {n}", tags=["vip"] if n % 2 else None, industry="Dentist")
        with get_db() as conn:
            conn.execute("UPDATE deals SET partner_id = ? WHERE id = ?", (partner_id, lead["id"]))
            conn.executemany("INSERT INTO activities (deal_id, type, body) VALUES (?, 'research', 'x')",
                             [(lead["id"],)] * n)
            conn.commit()
    leads = {lead["company_name"]: lead for lead in list_leads()}
    assert [leads[f"Lead {n}"]["fit_score"] for n in range(4)] == [6, 8, 2, 4]
    from app.services.lead_records import get_lead
    for lead in leads.values():
        one = get_lead(lead["id"])
        assert lead["fit_score"] == one["fit"]["score"]
        for key in ("tags", "research_note_count", "last_researched_at"):
            assert lead[key] == one[key]
        assert lead["conversion_readiness"]["missing"] == one["conversion_readiness"]["missing"]
    assert [d["company_name"] for d in find_leads(min_fit=5, sort="fit")] == ["Lead 1", "Lead 0"]


def test_number_of_queries_does_not_grow_with_the_leads(many, monkeypatch):
    from app.services import activities, deal_tags, lead_records, partners
    opened = []
    for module in (activities, deal_tags, lead_records, partners, icp):
        original = module.get_db
        monkeypatch.setattr(module, "get_db", lambda original=original: opened.append(1) or original())
    for sort in ("updated", "fit", "last_research"):
        opened.clear()
        assert len(lead_details(find_leads(sort=sort))) == 60
        assert len(opened) < 12


# ---------- In the browser ----------

def _hide_banner(page):
    page.evaluate("document.querySelectorAll('main > p.error').forEach(p => p.remove())")


@pytest.mark.parametrize("path", LISTS)
def test_first_row_is_high_and_headers_stay(page, many, path):
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(path)
    _hide_banner(page)  # "insecure defaults", in tests only
    assert page.locator("tbody tr").first.bounding_box()["y"] < 300
    page.evaluate("scrollTo(0, 1200)")
    assert page.locator("thead th").first.bounding_box()["y"] == 0
    # In a narrow window the table scrolls inside its own box, both ways. (On a phone it is cards.)
    page.set_viewport_size({"width": 720, "height": 844})
    page.goto(path)
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    box = page.locator(".list-table")
    box.evaluate("e => e.scrollTo(100, 600)")
    assert page.locator("thead th").first.bounding_box()["y"] == pytest.approx(box.bounding_box()["y"], abs=1)


def test_filters_apply_at_once_and_keep_focus(page, many):
    page.goto("/crm/leads")
    page.locator("summary").focus()
    page.keyboard.press("Enter")
    page.get_by_label("Owner").fill("alice")
    page.keyboard.press("Tab")
    expect(page.locator("#list-count")).to_have_text("30 leads")
    expect(page.get_by_label("Source starts with")).to_be_focused()
    expect(page.locator("summary")).to_contain_text("1 on")
    assert "owner=alice" in page.url
    due = page.get_by_label("Due only")
    due.focus()
    page.keyboard.press("Space")
    expect(page.locator("#list-count")).to_have_text("0 leads")
    expect(due).to_be_focused()
    expect(page.locator("#results")).to_contain_text("No leads match these filters.")
    # Back undoes one filter, and the page still works.
    page.go_back()
    expect(page.locator("#list-count")).to_have_text("30 leads")
    expect(page.locator("#filters-on")).to_have_text("1 on")
    expect(page.get_by_label("Due only")).not_to_be_checked()
    page.get_by_label("Search leads").fill("lead 07")
    page.keyboard.press("Enter")
    expect(page.locator("#list-count")).to_have_text("1 lead")
    expect(page.locator("#messages").get_by_role("alert")).to_be_empty()


def test_deal_filters_update_the_links_around_them(page, many):
    page.goto("/crm/deals")
    page.locator("select[name=tag]").select_option("even")
    expect(page.locator("#list-count")).to_have_text("30 deals")
    expect(page.locator("select[name=tag]")).to_have_value("even")
    page.get_by_role("link", name="Lost", exact=True).click()
    expect(page.locator("#list-count")).to_have_text("0 deals")
    assert "tag=even" in page.url and "lost=1" in page.url
    page.get_by_role("link", name="Board").click()
    assert "tag=even" in page.url and "lost=1" in page.url


def test_focus_in_replaced_results_is_not_dropped(page, many):
    page.goto("/crm/leads")
    page.locator("summary").click()
    page.route("**/crm/leads?*", lambda route: (page.wait_for_timeout(300), route.continue_()))
    page.get_by_label("Include lost").check()
    page.locator("tbody a").nth(3).focus()
    expect(page.locator("#list-clear a")).to_be_visible()
    expect(page.locator("#results")).to_be_focused()


@pytest.mark.parametrize("failure", ["error", "signed out"])
def test_failed_filter_loads_the_page_instead(page, many, failure):
    page.goto("/crm/leads")
    if failure == "error":
        page.route("**/crm/leads?*", lambda route: route.fulfill(status=500, body="broken"), times=1)
    else:
        page.context.clear_cookies()
    page.get_by_label("Search leads").fill("lead 07")
    with page.expect_navigation():
        page.keyboard.press("Enter")
    if failure == "error":
        expect(page.locator("#list-count")).to_have_text("1 lead")
    else:
        expect(page.locator("[name=password]")).to_be_visible()


def test_filters_work_without_javascript(page, many, base_url):
    context = page.context.browser.new_context(
        java_script_enabled=False, storage_state=page.context.storage_state(), base_url=base_url)
    plain = context.new_page()
    plain.goto("/crm/leads?sort=name")
    plain.locator("summary").click()
    plain.get_by_label("Owner").fill("alice")
    plain.get_by_role("button", name="Apply").click()
    expect(plain.locator("#list-count")).to_have_text("30 leads")
    assert "sort=name" in plain.url
    plain.goto("/crm/deals")
    plain.locator("select[name=tag]").select_option("odd")
    plain.get_by_role("button", name="Apply").click()
    expect(plain.locator("#list-count")).to_have_text("30 deals")


@pytest.mark.parametrize("path,name", [("/crm/deals", "Partner 59"), ("/crm/leads", "Tagged Co")])
def test_failed_tag_removal_names_the_record(page, many, path, name):
    lead, _ = create_lead(company_name="Tagged Co")
    apply_deal_tags(lead["id"], add=["odd"])
    page.route(re.compile(r"/remove$"), lambda route: route.fulfill(status=500, body=""))
    page.goto(path)
    page.locator("tr", has_text=name).get_by_label("Remove tag odd").click()
    expect(page.locator("#messages").get_by_role("alert")).to_contain_text(f"the change to {name} may not have been saved")


FILTERS = {
    "/crm/leads": (lambda page: page.get_by_label("Include lost").check(), "61 leads"),
    "/crm/deals": (lambda page: page.locator("select[name=stage]").select_option("new"), "60 deals"),
}


def _until_sent(gate):
    for _ in range(100):
        if gate.routes:
            return
        gate.page.wait_for_timeout(30)
    raise AssertionError("no request was sent")


@pytest.mark.parametrize("first", ["removal", "filter"])
@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("path", FILTERS)
def test_a_filter_waits_for_a_slow_tag_removal(page, many, path, fails, first):
    """The removal's answer needs its row, and the results must be read after it."""
    create_lead(company_name="Tagged Co", tags=["odd"])
    name = "Tagged Co" if path == "/crm/leads" else "Partner 59"
    choose, count = FILTERS[path]
    # Two answers the test holds back: the removal, and the filter sent before it.
    removals, filters = Gate(page), Gate(page, re.escape(path) + r"\?")
    page.goto(path)
    if path == "/crm/leads":
        page.locator("summary").click()
    remove = page.locator("tr", has_text=name).get_by_label("Remove tag odd")
    answer = {"status": 500, "body": ""} if fails else {}
    if first == "filter":
        choose(page)
        _until_sent(filters)
        stale = filters.routes[0].fetch()  # read before the removal, delivered after it
        remove.click()
        removals.answer(0, **answer)
        try:
            filters.routes[0].fulfill(response=stale)
        except playwright_sync.Error:
            pass  # cancelled
        later = 1
    else:
        remove.click()
        _until_sent(removals)
        choose(page)
        page.wait_for_timeout(200)
        later = len(filters.routes)
        for route in filters.routes:
            route.continue_()
        page.wait_for_timeout(200)
        removals.answer(0, **answer)
    page.wait_for_timeout(200)
    for route in filters.routes[later:]:
        route.continue_()
    messages = page.locator("#messages")
    if fails:
        expect(messages.get_by_role("alert")).to_contain_text(f"the change to {name} may not have been saved")
    else:
        expect(messages.get_by_role("status")).to_contain_text("Removed the tag odd from")
    expect(page.locator("#list-count")).to_contain_text(count)
    expect(page).to_have_url(re.compile("lost=1" if path == "/crm/leads" else "stage=new"))
    expect(remove).to_have_count(1 if fails else 0)


def test_a_value_of_zero_shows_and_sorts_as_a_value(logged_in_client):
    sid = create_service("Consulting", "consulting")
    for name, value in (("Partner 01", None), ("Partner 02", 0), ("Partner 03", 5)):
        create_deal(create_partner(name), sid, value_estimate=value)
    html = logged_in_client.get("/crm/deals?sort=value&dir=asc").text
    cells = [c.strip() for c in re.findall(r'<td [^>]*class="num">(.*?)</td>', html, re.S)]
    assert [bool(c) for c in cells] == [True, True, False]
    assert cells[0].endswith("0") and "5" in cells[1]


def test_a_long_email_does_not_widen_the_page(page, many):
    create_lead(company_name="Long Co", contact_name="Pat", email="a" * 60 + "@" + "b" * 60 + ".example")
    for width in (1030, 1130, 1440):
        page.set_viewport_size({"width": width, "height": 900})
        page.goto("/crm/leads")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
