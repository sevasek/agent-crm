"""Dates and money are checked in the service layer, so the UI, REST and scripts all get it (#238, #253)."""
import pytest

from app.services import api_keys
from app.services.auth import create_user, generate_csrf_token
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal, update_deal_fields
from app.services.lead_records import convert_lead, create_lead, update_lead
from app.services.offers import create_offer
from app.services.partners import create_partner
from app.services.validation import InvalidInput


@pytest.fixture()
def rw(db):
    user_id = create_user("v@example.com", "V", "password123")
    return {"X-API-Key": api_keys.create_api_key(user_id, "admin", "admin")[1]}


@pytest.fixture()
def world(db):
    return create_partner("Acme", email="a@acme.example"), create_service("Consulting", "consulting")


def _lead(**kw):
    lead, err = create_lead(company_name="Riverstone", **kw)
    assert err is None
    return lead["id"]


@pytest.mark.parametrize("bad", ["notadate", "2026-13-01", "20260101", "x" * 100000])
def test_lead_services_reject_bad_dates(db, world, bad):
    assert create_lead(company_name="X", next_action_date=bad) == (None, "invalid_date")
    assert create_lead(company_name="X", expected_close=bad) == (None, "invalid_date")
    lead_id = _lead()
    assert update_lead(lead_id, next_action_date=bad) == (None, "invalid_date")
    assert update_lead(lead_id, expected_close=bad) == (None, "invalid_date")
    assert convert_lead(lead_id, service_slug="consulting", next_action_date=bad) == (None, "invalid_date")
    assert get_deal(lead_id)["type"] == "lead"


def test_deal_services_reject_bad_dates_and_empty_clears(db, world):
    partner_id, service_id = world
    with pytest.raises(InvalidInput):
        create_deal(partner_id, service_id, next_action_date="garbage")
    deal_id = create_deal(partner_id, service_id, next_action_date="2026-09-01", expected_close="2026-10-01")
    with pytest.raises(InvalidInput):
        update_deal_fields(deal_id, expected_close="notadate")
    assert get_deal(deal_id)["expected_close"] == "2026-10-01"
    update_deal_fields(deal_id, next_action_date="", expected_close=None)
    deal = get_deal(deal_id)
    assert deal["next_action_date"] is None and deal["expected_close"] is None


@pytest.mark.parametrize("bad", [1.7e308, 1e15 * 1.01, -1, float("inf"), "abc"])
def test_services_reject_bad_money(db, world, bad):
    partner_id, service_id = world
    assert create_lead(company_name="X", value_estimate=bad) == (None, "invalid_money")
    assert update_lead(_lead(), value_estimate=bad) == (None, "invalid_money")
    assert create_offer("Pack", price=bad) == (None, "invalid_price")
    with pytest.raises(InvalidInput):
        create_deal(partner_id, service_id, value_estimate=bad)


def test_money_at_the_cap_is_accepted(db, world):
    assert create_deal(*world, value_estimate=1e15)
    assert create_lead(company_name="X", value_estimate=0)[1] is None


def test_rest_rejects_huge_money(client, rw, world):
    partner_id, _ = world
    huge = 1.7e308
    base = {"partner_id": partner_id, "service_slug": "consulting"}
    resp = client.post("/api/v1/deals", json={**base, "value_estimate": huge}, headers=rw)
    assert resp.status_code == 422 and resp.json()["error"] == "invalid_money"
    lead_id = _lead()
    resp = client.patch(f"/api/v1/leads/{lead_id}", json={"value_estimate": huge}, headers=rw)
    assert resp.status_code == 422 and resp.json()["error"] == "invalid_money"
    offer = client.post("/api/v1/offers", json={"name": "Pack", "price": huge}, headers=rw)
    assert offer.status_code == 422 and offer.json()["error"] == "invalid_price"
    camp = client.post("/api/v1/campaigns", json={"name": "C", "target_won_value": huge}, headers=rw)
    assert camp.status_code == 422 and camp.json()["error"] == "invalid_target"
    ok = client.post("/api/v1/campaigns", json={"name": "C", "target_won_value": 1e15}, headers=rw)
    assert ok.status_code == 201


def test_ui_forms_show_a_date_or_money_error(logged_in_client, world):
    partner_id, service_id = world
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    resp = logged_in_client.post("/crm/leads/new", data={
        "csrf_token": token, "company_name": "Riverstone", "next_action_date": "notadate",
    })
    assert resp.status_code == 400 and "Dates must be YYYY-MM-DD" in resp.text
    resp = logged_in_client.post("/crm/deals/new", data={
        "csrf_token": token, "partner_id": partner_id, "service_id": service_id, "value_estimate": "1e308",
    })
    assert resp.status_code == 400 and "Amounts must be between 0" in resp.text


def test_ingest_keeps_datetime_dates_and_drops_garbage():
    from app.services.leads import sanitize_lead_payload
    cleaned = sanitize_lead_payload({
        "next_action_date": "2026-09-01T09:00:00", "expected_close": "2026/9/1", "value_estimate": 1.7e308,
    })
    assert cleaned["next_action_date"] == "2026-09-01" and cleaned["expected_close"] == "2026-09-01"
    assert cleaned["value_estimate"] is None
    assert sanitize_lead_payload({"next_action_date": "garbage"})["next_action_date"] == ""


def test_edit_deal_with_stored_out_of_range_value_still_saves_other_fields(logged_in_client, world):
    from app.database import get_db
    deal_id = create_deal(*world, value_estimate=5)
    with get_db() as db:  # stored before money was capped
        db.execute("UPDATE deals SET value_estimate = -3 WHERE id = ?", (deal_id,))
        db.commit()
    data = {"csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
            "source": "web", "value_estimate": "-3.0"}
    assert logged_in_client.post(f"/crm/deals/{deal_id}/edit", data=data, follow_redirects=False).status_code == 303
    deal = get_deal(deal_id)
    assert deal["source"] == "web" and deal["value_estimate"] == -3
    data["value_estimate"] = "-4"
    assert logged_in_client.post(f"/crm/deals/{deal_id}/edit", data=data).status_code == 400


def test_invalid_input_fallback_handler_is_a_422_on_api_paths():
    import asyncio
    from types import SimpleNamespace
    from app.routers.api_common import invalid_input_handler
    resp = asyncio.run(invalid_input_handler(SimpleNamespace(url=SimpleNamespace(path="/api/v1/x")), InvalidInput("invalid_money")))
    assert resp.status_code == 422 and b"invalid_money" in resp.body
