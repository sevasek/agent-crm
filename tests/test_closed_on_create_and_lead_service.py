"""Deals created in a closed stage, and a lead whose service is inactive."""
import re

from app.services.catalog import create_service, update_service
from app.services.deals import create_deal, get_deal
from app.services.lead_records import create_lead
from app.services.partners import create_partner


def test_deal_created_in_a_lost_stage_is_lost(db):
    sid = create_service("Consulting", "consulting")
    deal = get_deal(create_deal(create_partner("Acme"), sid, stage="lost"))
    assert deal["active"] == 0
    assert deal["closed_at"] and deal["lost_reason_id"]


def test_deal_created_in_a_won_stage_has_a_close_date(db, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.deals.notify_deal_won", lambda *a, **k: sent.append(a))
    sid = create_service("Consulting", "consulting")
    won = get_deal(create_deal(create_partner("Acme"), sid, stage="won"))
    assert won["active"] == 1 and won["closed_at"]
    assert get_deal(create_deal(create_partner("Open"), sid))["closed_at"] is None
    assert not sent


def test_saving_a_lead_keeps_its_inactive_service(logged_in_client):
    sid = create_service("Retired", "retired")
    lead, error = create_lead(company_name="Lead Cafe", service_slug="retired")
    assert error is None
    update_service(sid, active=0)
    page = logged_in_client.get(f"/crm/leads/{lead['id']}").text
    assert re.search(r'<option value="retired" selected>', page)
    fields = {
        "csrf_token": re.search(r'name="csrf_token" value="([^"]+)"', page).group(1),
        "company_name": "Lead Cafe", "service_slug": "retired", "source": "walk-in",
    }
    response = logged_in_client.post(f"/crm/leads/{lead['id']}/edit", data=fields, follow_redirects=False)
    assert response.status_code == 303, response.text
    saved = get_deal(lead["id"])
    assert (saved["service_id"], saved["source"]) == (sid, "walk-in")
