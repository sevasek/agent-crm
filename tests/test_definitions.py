"""Definitions: plain rows, one form per record, and forms that keep what was
typed when they are refused or have expired (#290, #301, #309)."""
import re
from html import unescape
from html.parser import HTMLParser

import pytest

from app.database import get_db, init_db
from app.services import icp, pipeline_stages
from app.services.auth import generate_csrf_token
from app.services.catalog import create_service
from app.services.deal_fields import define_field
from app.services.deal_tags import define_tag, list_tag_definitions
from app.services.deals import create_deal, get_deal, mark_lost, set_deal_stage, update_deal_fields
from app.services.lead_records import create_lead
from app.services.lost_reasons import create_lost_reason, get_lost_reason_by_name, update_lost_reason
from app.services.offers import create_offer, get_offer, list_offers
from app.services.partners import create_partner, list_partners
from app.services.stage_automations import create_automation, list_automations
from app.services.workspace import org_label
from tests.test_forms_keep_input import _parse, _rejected


def _csrf(client):
    return generate_csrf_token(client.cookies.get("session"))


def _post(client, url, **data):
    return client.post(url, data={"csrf_token": _csrf(client), **data}, follow_redirects=False)


class _Inputs(HTMLParser):
    """Everything in <main> a person could type into."""
    def __init__(self, html):
        super().__init__()
        self.found = []
        self.feed(html[html.index("<main"):])

    def handle_starttag(self, tag, attrs):
        if tag in ("input", "select", "textarea") and dict(attrs).get("type") != "hidden":
            self.found.append(dict(attrs).get("name"))


@pytest.fixture()
def saved(db):
    """One of each definition: {kind: its edit page}."""
    service = create_service("Consulting", "consulting")
    offer = create_offer(
        "Discovery Session with the whole leadership team", service_id=service, price=350,
        pitch="A paid discovery session to map where the time is leaking every single week",
        description="Two hours, then a written summary", proof_point="Saved a client 10 hours a week")[0]
    rule = icp.create_criterion("industry", "fuzzy_match", "retail", label="Retail")[0]
    reason = create_lost_reason("Too far away")[0]
    define_tag("vip", description="Call first", color="yellow", set_color=True)
    automation = create_automation("Kickoff", "won", service_id=service, offer_id=offer["id"], actions=[
        {"type": "delegated_task", "title": "Send kickoff", "owner": "agent", "brief": "Say hello", "due_in_days": 0},
        {"type": "spawn_child_deals", "service_ids": [service]}])[0]
    define_field(label="Room", type="choice", choices=["Red", "Blue"], service_ids=[service], required=True)
    return {
        "services": f"/definitions/services/{service}/edit",
        "stages": "/definitions/stages/proposal/edit",
        "offers": f"/definitions/offers/{offer['id']}/edit",
        "icp": f"/definitions/icp/{rule['id']}/edit",
        "lost-reasons": f"/definitions/lost-reasons/{reason['id']}/edit",
        "tags": "/definitions/tags/vip/edit",
        "automations": f"/definitions/automations/{automation['id']}/edit",
        "deal-fields": "/definitions/deal-fields/room/edit",
    }


def test_lists_are_plain_rows_that_link_to_a_form_for_one_record(logged_in_client, saved):
    for kind, edit in saved.items():
        html = logged_in_client.get(f"/definitions/{kind}").text
        assert _Inputs(html).found == [], kind
        assert f'href="{edit}"' in html and f'href="/definitions/{kind}/new"' in html, kind
        for page in (edit, f"/definitions/{kind}/new"):
            page_html = logged_in_client.get(page).text
            assert page_html.count(f'action="{page}"') == 1 and _Inputs(page_html).found, page


def test_offer_list_shows_the_full_text(logged_in_client, saved):
    html = logged_in_client.get("/definitions/offers").text
    for text in ("Discovery Session with the whole leadership team", "Two hours, then a written summary",
                 "A paid discovery session to map where the time is leaking every single week",
                 "Saved a client 10 hours a week", "$350", "Consulting"):
        assert text in html


@pytest.mark.parametrize("kind", ["services", "stages", "offers", "icp", "lost-reasons", "tags", "automations", "deal-fields"])
def test_saving_an_edit_form_as_it_opened_changes_nothing(logged_in_client, saved, kind):
    tables = ("services", "pipeline_stages", "offers", "icp_criteria", "lost_reasons", "tags",
              "stage_automations", "stage_automation_actions", "deal_fields")

    def rows():
        with get_db() as db:
            return {t: [{k: v for k, v in dict(r).items() if k not in ("id", "updated_at", "created_at")}
                        for r in db.execute(f"SELECT * FROM {t}")] for t in tables}

    before = rows()
    form = _parse(logged_in_client.get(saved[kind]).text, saved[kind])
    resp = _post(logged_in_client, saved[kind], **form.values)
    assert (resp.status_code, resp.headers["location"]) == (303, f"/definitions/{kind}")
    assert rows() == before


@pytest.mark.parametrize("kind", ["stages", "offers", "icp", "lost-reasons", "tags", "automations", "deal-fields"])
def test_a_record_that_is_gone_says_so(logged_in_client, db, kind):
    for key in ("999", "9" * 30):
        page = f"/definitions/{kind}/{key}/edit"
        for resp in (logged_in_client.get(page), logged_in_client.post(page, data={"csrf_token": _csrf(logged_in_client)})):
            assert resp.status_code == 200 and "no longer exists" in resp.text, page


OFFER = {"name": "Typed", "service_id": "", "price": "12.50", "currency": "EUR", "description": "a\nb",
         "pitch": 'say "hi"', "proof_point": "proof", "price_anchor": "anchor", "is_default": "on"}
RULE = {"label": "Typed", "field": "source", "operator": "fuzzy_match", "value": "web",
        "metric_key": "", "period_days": "", "weight": "3"}
AUTOMATION = {"name": "Typed", "stage_key": "proposal", "service_id": "", "offer_id": "", "task_title": "Do it",
              "task_owner": "agent", "task_brief": "line one\nline two", "task_due_in_days": "3"}
FIELD = {"label": "Typed", "choices": "One\nTwo", "position": "4", "show_on_card": "on"}


@pytest.mark.parametrize("kind,data,field,message", [
    ("stages", {"label": " ", "triggers_nurture": "on"}, "label", "Label is required"),
    ("offers", {**OFFER, "name": " "}, "name", "Name is required"),
    ("offers", {**OFFER, "price": "lots"}, "price", "Price must be"),
    ("offers", {**OFFER, "price": "nan"}, "price", "Price must be"),
    ("icp", {**RULE, "operator": "gt", "value": "many"}, "value", "match what this operator needs"),
    ("icp", {**RULE, "weight": "heavy"}, "weight", "whole number"),
    ("icp", {**RULE, "metric_key": "google-rating"}, ("metric_key", "period_days"), "Metric and Period"),
    ("lost-reasons", {"name": "Not a fit", "is_disqualification": "on"}, "name", "already exists"),
    ("automations", {**AUTOMATION, "task_owner": "!!!"}, "task_owner", "Task owner"),
    ("automations", {**AUTOMATION, "task_title": ""}, "task_title", "Add a task title"),
    ("automations", {**AUTOMATION, "name": "Taken"}, "name", "already exists"),
    ("automations", {**AUTOMATION, "offer_id": "999"}, "offer_id", "does not exist"),
    ("deal-fields", {**FIELD, "choices": ""}, "choices", "at least one choice"),
    ("deal-fields", {**FIELD, "position": "first"}, "position", "whole number"),
    ("deal-fields", {**FIELD, "is_title": "on"}, "is_title", "Only a text field"),
])
def test_rejected_forms_keep_what_was_typed(logged_in_client, saved, kind, data, field, message):
    """On the new form and the edit form. The unticked Active box stays unticked."""
    create_automation("Taken", "won", actions=[{"type": "delegated_task", "title": "x", "owner": "agent"}])
    before = [list_offers(), icp.list_criteria(), list_automations(), pipeline_stages.list_stages()]
    extra = {"stages": {"key": "typed"}, "deal-fields": {"type": "choice"}}.get(kind, {})
    for url, sent in ((f"/definitions/{kind}/new", {**data, **extra}), (saved[kind], data)):
        html = _rejected(logged_in_client, url, sent, field)
        assert message in unescape(html)
        assert not {"active", "enabled"} & set(_parse(html, url).values)
    assert [list_offers(), icp.list_criteria(), list_automations(), pipeline_stages.list_stages()] == before


@pytest.mark.parametrize("kind,data,field", [
    ("stages", {"key": "won", "label": "Typed", "is_won": "on"}, "key"),
    ("offers", {**OFFER, "name": "discovery session with the whole leadership team"}, "name"),
    ("services", {"name": "Typed", "slug": "consulting", "description": "typed", "nurture_list_slug": ""}, "slug"),
    ("tags", {"tag": "vip", "description": "typed", "color": "violet"}, "tag"),
    ("tags", {"tag": "Not A Tag!", "description": "typed", "color": "violet"}, "tag"),
    ("deal-fields", {**FIELD, "label": "Room", "type": "choice"}, "label"),
])
def test_a_new_record_with_a_taken_or_bad_name_is_refused(logged_in_client, saved, kind, data, field):
    _rejected(logged_in_client, f"/definitions/{kind}/new", data, field)
    assert next(t for t in list_tag_definitions() if t["tag"] == "vip")["description"] == "Call first"


def test_ticked_services_survive_a_rejection(logged_in_client, saved):
    one, two = create_service("One", "one"), create_service("Two", "two")
    ticked = [str(one), str(two)]
    _rejected(logged_in_client, saved["automations"], {**AUTOMATION, "name": " ", "child_service_ids": ticked}, "name")
    _rejected(logged_in_client, saved["deal-fields"], {**FIELD, "label": " ", "service_ids": ticked}, "label")


def test_a_rejected_tag_rename_keeps_the_new_name(logged_in_client, saved):
    html = _rejected(logged_in_client, "/definitions/tags/vip/rename", {"new_tag": "Not A Tag!"}, "new_tag")
    assert "Not a valid tag" in html


def test_deleting_something_in_use_is_refused_on_its_page(logged_in_client, saved):
    offer_id = int(saved["offers"].split("/")[3])
    create_deal(create_partner("Jane"), 1, stage="proposal", offer_id=offer_id)
    for kind, message in (("offers", "deals are currently using"), ("stages", "deals are currently in")):
        resp = _post(logged_in_client, saved[kind].replace("/edit", "/delete"))
        assert resp.status_code == 400 and message in resp.text
        assert f'action="{saved[kind]}"' in resp.text
    assert get_offer(offer_id) and pipeline_stages.get_stage("proposal")


# ---- Stage order

def _keys():
    return [s["key"] for s in pipeline_stages.list_stages()]


def test_drag_order_is_saved_or_refused_whole(logged_in_client, db):
    order = list(reversed(_keys()))
    resp = logged_in_client.post("/definitions/stages/order", data={
        "csrf_token": _csrf(logged_in_client), "order": ",".join(order)}, headers={"HX-Request": "true"})
    assert resp.headers["hx-redirect"] == "/definitions/stages" and _keys() == order
    for stale in (order[1:], order + ["gone"], order[:-1] + order[:1], []):
        resp = logged_in_client.post("/definitions/stages/order", data={
            "csrf_token": _csrf(logged_in_client), "order": ",".join(stale)}, headers={"HX-Request": "true"})
        assert resp.status_code == 409 and "order was not saved" in resp.headers["hx-trigger"]
        assert _keys() == order


# ---- Mark lost, change lost reason, workspace

def test_lost_forms_keep_the_note(logged_in_client, db):
    service = create_service("Consulting", "consulting")
    deal = create_deal(create_partner("Jane"), service)
    lost = create_deal(create_partner("Bo"), service)
    lead, lost_lead = (create_lead(company_name=name)[0]["id"] for name in ("Open Co", "Lost Co"))
    mark_lost(lost, lost_reason="Not now")
    mark_lost(lost_lead, lost_reason="Not now")
    for url in (f"/crm/deals/{deal}/lost", f"/crm/leads/{lead}/lost"):
        _rejected(logged_in_client, url, {"lost_reason": "", "note": "typed <note>\nline two"}, "lost_reason")
    for url in (f"/crm/deals/{lost}/lost", f"/crm/leads/{lost_lead}/lost"):
        html = _rejected(logged_in_client, url, {"lost_reason": "Not now", "note": "typed"}, "lost_reason")
        assert "Change lost reason" in html
        # Firefox refills a reloaded form, so an old reason would pass for the saved one.
        assert '<select id="lost_reason" autocomplete="off"' in html
    assert get_deal(deal)["active"] == get_deal(lead)["active"] == 1


def test_workspace_label_keeps_the_plural(logged_in_client, db):
    _rejected(logged_in_client, "/settings/workspace", {"org_label_singular": " ", "org_label_plural": "Clans"},
              "org_label_singular")
    assert org_label()["plural"] == "Companies"


# ---- A form left open until its token expired

HERE = {"Origin": "http://testserver"}


def _again(client, html, url):
    """What the "Send again" button posts."""
    assert "nothing was saved" in html
    return client.post(url, data={**_parse(html, url).values, "csrf_token": re.search(
        rf'action="{re.escape(url)}">\s*<input type="hidden" name="csrf_token" value="([^"]+)"', html).group(1)},
        follow_redirects=False)


def test_an_expired_form_comes_back_ready_to_send_again(logged_in_client, saved):
    sent = {**AUTOMATION, "name": "Typed <b>", "child_service_ids": ["1", "1"], "enabled": "on", "csrf_token": "old"}
    resp = logged_in_client.post(saved["automations"], data=sent, headers={
        "referer": f"http://testserver{saved['automations']}"})
    assert resp.status_code == 403 and len(list_automations()) == 1
    assert list_automations()[0]["name"] == "Kickoff"
    assert "line one\nline two" in resp.text and "Typed &lt;b&gt;" in resp.text
    assert f'href="{saved["automations"]}">Discard' in resp.text
    assert _parse(resp.text, saved["automations"]).values["child_service_ids"] == ["1", "1"]
    sent["child_service_ids"] = "1"
    resp = logged_in_client.post(saved["automations"], data=sent, headers=HERE)
    assert _again(logged_in_client, resp.text, saved["automations"]).status_code == 303
    assert list_automations()[0]["actions"][0]["title"] == "Do it"


def test_expired_deal_page_forms_get_the_same_page(logged_in_client, db):
    deal = create_deal(create_partner("Jane"), create_service("Consulting", "consulting"))
    page = f"/crm/deals/{deal}"
    for url, data in (
        (page, {"next_action": "Ring back", "value_estimate": "12.50"}),
        (f"{page}/activities", {"type": "note", "body": "A long note"}),
        (f"{page}/lost", {"lost_reason": "Not now", "note": "typed note"}),
    ):
        resp = logged_in_client.post(url, data={"csrf_token": "old", **data}, headers=HERE)
        assert resp.status_code == 403 and get_deal(deal)["next_action"] != data.get("next_action")
        assert _again(logged_in_client, resp.text, url).status_code == 303
    saved_deal = get_deal(deal)
    assert (saved_deal["next_action"], saved_deal["value_estimate"], saved_deal["active"]) == ("Ring back", 12.5, 0)
    with get_db() as conn:
        assert "A long note" in [r["body"] for r in conn.execute("SELECT body FROM activities")]


def test_an_expired_deal_form_still_writes_only_what_was_changed(logged_in_client, db):
    deal = create_deal(create_partner("Jane"), create_service("Consulting", "consulting"))
    url = f"/crm/deals/{deal}"
    form = _parse(logged_in_client.get(url).text, url).values
    update_deal_fields(deal, next_action="Agent's step")
    resp = logged_in_client.post(url, headers=HERE, data={
        **form, "csrf_token": "old", "value_estimate": "12.50"})
    listed = re.search(r'<dl class="expired-values">(.*?)</dl>', resp.text, re.S).group(1)
    assert "12.50" in listed and "<dt>Was</dt>" not in listed
    assert _again(logged_in_client, resp.text, url).status_code == 303
    assert (get_deal(deal)["next_action"], get_deal(deal)["value_estimate"]) == ("Agent's step", 12.5)


def test_the_expired_form_page_lists_everything_typed(logged_in_client, saved):
    """A custom field may be named like an id, and "on" may be typed text."""
    define_field(label="Student ID", type="text")
    resp = logged_in_client.post("/crm/deals/new", headers=HERE, data={
        "csrf_token": "old", "partner_id": "987", "cf_student_id": "S-123", "source": "on"})
    listed = re.search(r'<dl class="expired-values">(.*?)</dl>', resp.text, re.S).group(1)
    assert "<dt>Student id</dt><dd>S-123</dd>" in listed
    assert "<dt>Source</dt><dd>on</dd>" in listed
    assert "987" not in listed


def test_signing_in_again_does_not_lose_the_form(logged_in_client, db):
    """The token is a real one, from the session before."""
    resp = logged_in_client.post("/contacts/partners/new", headers=HERE, data={
        "csrf_token": generate_csrf_token("an older session"), "name": "Typed Name"})
    assert _again(logged_in_client, resp.text, "/contacts/partners/new").status_code == 303


@pytest.mark.parametrize("headers", [
    {}, {"Origin": "null"}, {"Referer": "null"}, {"Origin": ""},
    {"Origin": "https://evil.example"}, {"Referer": "https://evil.example/x"},
    {"Origin": "http://testserver.evil.example"}, {"Origin": "http://testserver:81"},
    {"Origin": "http://testserver@evil.example"},
    {"Origin": "null", "Referer": "http://testserver/contacts/partners/new"},
    {"Origin": "http://testserver", "Referer": "https://evil.example/x"},
])
def test_another_site_never_reaches_the_expired_form_page(logged_in_client, db, headers):
    """The page holds a working token beside the posted values, so a form that
    is not known to come from this site must not be put on it."""
    for token in ("old", generate_csrf_token(None), generate_csrf_token("the attacker's own session")):
        resp = logged_in_client.post("/contacts/partners/new", headers=headers, follow_redirects=False,
                                     data={"csrf_token": token, "name": "Planted"})
        assert "Planted" not in resp.text and "Send again" not in resp.text
        assert resp.status_code == (303 if not any(headers.values()) else 403)
    assert list_partners() == []


def test_the_expired_form_page_cannot_be_framed(logged_in_client, db):
    resp = logged_in_client.post("/contacts/partners/new", headers=HERE, data={"csrf_token": "old", "name": "Typed"})
    assert "Send again" in resp.text
    assert resp.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]


@pytest.mark.parametrize("field", [
    "current_password", "cf_api_key", "API_KEY", "webhook_url", "client_secret", "token"])
def test_a_secret_is_never_written_into_the_expired_form_page(logged_in_client, db, field):
    for url in ("/settings/password", "/contacts/partners/new"):
        resp = logged_in_client.post(url, headers=HERE, data={
            "csrf_token": "old", "name": "Typed", field: "s3cret-value", "new_password": "s3cret-value"}
            if url == "/settings/password" else {"csrf_token": "old", "name": "Typed", field: "s3cret-value"})
        assert "had expired" in resp.text and "Send again" not in resp.text
        assert "s3cret-value" not in resp.text
    assert list_partners() == []


# ---- #309

def test_the_internal_lost_reason_is_not_offered_until_turned_on(logged_in_client, db):
    name = "Lost stage (migrated)"
    deal = create_deal(create_partner("Jane"), create_service("Consulting", "consulting"))
    other = create_deal(create_partner("Bo"), 1)
    page = f"/crm/deals/{deal}/edit"
    assert name not in logged_in_client.get(page).text
    set_deal_stage(other, "lost")  # as /api/v1 does, without a reason
    assert get_deal(other)["lost_reason_id"] == get_lost_reason_by_name(name)["id"]

    update_lost_reason(get_lost_reason_by_name(name)["id"], active=True)
    init_db()  # a restart
    assert name in logged_in_client.get(page).text
