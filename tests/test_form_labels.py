"""Every visible form control has a label: <label for>, a wrapping <label>, or
aria-label in tables where the column heading does the visual work."""
import re
from html.parser import HTMLParser

from app.services import icp, offers
from app.services.campaigns import create_campaign
from app.services.catalog import create_service
from app.services.deal_fields import define_field
from app.services.deals import create_deal, mark_lost
from app.services.lead_records import create_lead
from app.services.partners import create_partner
from app.services.stage_automations import create_automation

from app.services.deal_tags import define_tag

DEFINITIONS = [f"/definitions/{page}" for page in (
    "services", "stages", "deal-fields", "automations", "tags", "lost-reasons", "offers", "icp")]


class _Controls(HTMLParser):
    def __init__(self):
        super().__init__()
        self.open_labels = 0
        self.label_for, self.controls = set(), []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "label":
            self.open_labels += 1
            self.label_for.add(attrs.get("for"))
        elif tag in ("input", "select", "textarea") and attrs.get("type") != "hidden":
            named = bool(self.open_labels or (attrs.get("aria-label") or "").strip())
            self.controls.append((named, attrs.get("id"), attrs.get("name")))

    def handle_endtag(self, tag):
        if tag == "label":
            self.open_labels -= 1

    def unlabelled(self):
        return [name for named, id_, name in self.controls
                if not named and (id_ is None or id_ not in self.label_for)]


def test_every_form_control_has_a_label(logged_in_client):
    company = create_partner("Acme", is_company=True)
    person = create_partner("Jane Doe", parent_id=company, phone="0400 111 222")
    service = create_service("Consulting", "consulting")
    offers.create_offer("Discovery", service_id=service)
    define_field(label="Room", type="text")
    define_field(label="Days", type="multi_choice", choices=["Mon", "Tue"])
    icp.create_criterion("industry", "is_not_null", "", weight=1)
    create_automation("Follow up", "won", actions=[
        {"type": "delegated_task", "title": "Call", "owner": "agent"}])
    define_tag("vip")
    campaign, _ = create_campaign("Spring")
    deal, lost_deal = create_deal(person, service), create_deal(company, service)
    mark_lost(lost_deal, lost_reason="Not now")
    lead, _ = create_lead(company_name="Bluegum")

    spec = logged_in_client.app.openapi()["paths"]
    pages = [p for p, ops in spec.items()
             if "get" in ops and "{" not in p and not p.startswith(("/api/", "/health"))]
    pages += [
        "/auth/login",
        f"/contacts/partners/{person}", f"/contacts/partners/{person}/edit",
        f"/crm/deals/{deal}", f"/crm/deals/{lost_deal}",
        f"/crm/deals/{deal}/edit", f"/crm/deals/{lost_deal}/edit",
        f"/crm/leads/{lead['id']}", f"/actions/deals/{deal}/call",
        f"/crm/campaigns/{campaign['id']}", f"/crm/campaigns/{campaign['id']}/edit",
        *(re.search(rf'href="({page}/[^"]+/edit)"', logged_in_client.get(page).text).group(1)
          for page in DEFINITIONS), "/crm/pipeline?lost=1",
    ]
    checked, problems = 0, {}
    for path in pages:
        resp = logged_in_client.get(path)
        assert resp.status_code == 200, path
        page = _Controls()
        page.feed(resp.text)
        checked += len(page.controls)
        if page.unlabelled():
            problems[path] = page.unlabelled()
    assert not problems
    assert checked > 100  # not passing on empty pages


def test_call_page_fields_have_visible_labels(logged_in_client):
    service = create_service("Consulting", "consulting")
    offers.create_offer("Discovery", service_id=service)
    deal = create_deal(create_partner("Jane Doe", phone="0400 111 222"), service)
    html = logged_in_client.get(f"/actions/deals/{deal}/call").text
    for field in ("offer_id", "call_note", "new_offer_name", "new_offer_pitch",
                  "new_offer_proof_point", "new_offer_price_anchor"):
        assert f'<label for="{field}">' in html, field
        assert f'id="{field}"' in html, field
