"""Lifecycle guards for nurture, opportunity writes, and closed records."""
import pytest

from app.database import get_db
from app.services import api_keys, pipeline_stages
from app.services.activities import list_activities_for_deal
from app.services.auth import create_user, generate_csrf_token
from app.services.catalog import create_service
from app.services.deals import (
    create_deal, get_deal, mark_lost, open_record_counts, record_call_outcome,
    restore_deal, service_change_message, set_deal_service, set_deal_stage,
    update_deal_fields, validate_parent_link,
)
from app.services.delegated_tasks import create_task, list_tasks
from app.services.lead_records import convert_lead, create_lead
from app.services.leads import ingest_lead
from app.services.lost_reasons import create_lost_reason, get_lost_reason_by_name, update_lost_reason
from app.services.nurture import FAILED, SKIPPED, enroll_partner_in_nurture
from app.services.offers import create_offer, update_offer
from app.services.partners import create_partner


@pytest.fixture()
def keys(db):
    user_id = create_user("test@example.com", "Test User", "password123")
    return {
        scope: {"X-API-Key": api_keys.create_api_key(user_id, scope, scope)[1]}
        for scope in api_keys.SCOPES
    }


@pytest.fixture()
def rw(keys):
    return keys["write"]


def _csrf(client):
    return generate_csrf_token(client.cookies.get("session"))


def _pair():
    return (
        create_partner("Jane Doe", email="jane@acme.example"),
        create_service("Consulting", "consulting", nurture_list_slug="automation-interest"),
    )


def _deal_count():
    with get_db() as conn:
        return conn.execute("SELECT COUNT(*) FROM deals").fetchone()[0]


def test_unset_nurture_url_skips_before_list_and_email_checks(monkeypatch):
    monkeypatch.delenv("NURTURE_WEBHOOK_URL", raising=False)
    status, message = enroll_partner_in_nurture(
        {"name": "Jane Doe", "email": None},
        {"name": "Consulting", "nurture_list_slug": None},
    )
    assert status == SKIPPED
    assert "not configured" in message


def test_configured_nurture_still_fails_without_a_list(monkeypatch):
    monkeypatch.setenv("NURTURE_WEBHOOK_URL", "http://hooks.test/nurture")
    status, message = enroll_partner_in_nurture(
        {"name": "Jane Doe", "email": None},
        {"name": "Consulting", "nurture_list_slug": None},
    )
    assert status == FAILED
    assert "no nurture list set" in message


def test_stage_nurture_uses_deal_email_when_partner_has_none(db, monkeypatch):
    monkeypatch.setenv("NURTURE_WEBHOOK_URL", "http://hooks.test/nurture")
    pid = create_partner("Jane Doe", email=None)
    sid = create_service("Consulting", "consulting", nurture_list_slug="automation-interest")
    deal_id = create_deal(pid, sid)
    with get_db() as conn:
        conn.execute(
            "UPDATE deals SET email = ? WHERE id = ?",
            ("deal@acme.example", deal_id),
        )
        conn.commit()
    captured = {}
    monkeypatch.setattr(
        "app.services.nurture.httpx.post",
        lambda url, json=None, headers=None, timeout=None, **kwargs: captured.update(json=json) or _Ok(),
    )
    assert set_deal_stage(deal_id, "nurture") is True
    assert captured["json"]["email"] == "deal@acme.example"
    bodies = [a["body"] or "" for a in list_activities_for_deal(deal_id)]
    assert any("Nurture enrollment succeeded" in body for body in bodies)


class _Ok:
    status_code = 200

    def raise_for_status(self):
        return None


def test_stage_call_and_service_refuse_leads_and_lost_deals(db):
    pid, sid = _pair()
    other = create_service("Training", "training")
    deal_id = create_deal(pid, sid)
    lead, error = create_lead(company_name="Lead Co", email="lead@acme.example", service_slug="consulting")
    assert error is None

    assert set_deal_stage(lead["id"], "qualified") is False
    assert get_deal(lead["id"])["stage"] != "qualified"
    assert record_call_outcome(lead["id"], "interested") is False
    _moved, service_error = set_deal_service(lead["id"], other)
    assert service_error == "not_an_opportunity"

    mark_lost(deal_id, lost_reason="Not a fit")
    assert set_deal_stage(deal_id, "qualified") is False
    assert get_deal(deal_id)["active"] == 0
    assert record_call_outcome(deal_id, "no_answer") is True
    assert get_deal(deal_id)["stage"] != "qualified"
    assert record_call_outcome(deal_id, "interested") is False
    _moved, service_error = set_deal_service(deal_id, other)
    assert service_error == "deal_lost"
    assert get_deal(deal_id)["service_id"] == sid

    won_id = create_deal(pid, create_service("Support", "support"))
    assert set_deal_stage(won_id, "won") is True
    moved, service_error = set_deal_service(won_id, other)
    assert service_error is None and moved["service_id"] == other


def test_create_deal_requires_partner_and_service(db):
    pid, sid = _pair()
    before = _deal_count()
    assert create_deal(None, sid) is None
    assert create_deal(pid, None) is None
    assert create_deal(999, sid) is None
    assert create_deal(pid, 999) is None
    assert _deal_count() == before
    deal_id = create_deal(pid, sid)
    assert deal_id
    assert get_deal(deal_id)["partner_id"] == pid


def test_create_deal_drops_offers_that_do_not_fit_the_service(db):
    pid, sid = _pair()
    other = create_service("Training", "training")
    other_offer, _ = create_offer("Training only", service_id=other, is_default=True)
    inactive, _ = create_offer("Retired")
    update_offer(inactive["id"], active=False)

    unscoped = create_deal(pid, sid)
    assert get_deal(unscoped)["offer_id"] is None

    mismatched = create_deal(pid, sid, offer_id=other_offer["id"], attach_default_offer=False)
    assert get_deal(mismatched)["offer_id"] is None

    retired = create_deal(
        create_partner("Pat", email="pat@acme.example"), sid,
        offer_id=inactive["id"], attach_default_offer=False,
    )
    assert get_deal(retired)["offer_id"] is None

    same, _ = create_offer("Consulting only", service_id=sid)
    kept = create_deal(
        create_partner("Sam", email="sam@acme.example"), sid, offer_id=same["id"],
    )
    assert get_deal(kept)["offer_id"] == same["id"]


def test_api_create_rejects_bad_inactive_and_mismatched_offers(client, rw, db):
    pid, sid = _pair()
    other = create_service("Training", "training")
    other_offer, _ = create_offer("Training only", service_id=other)
    inactive, _ = create_offer("Retired pack")
    update_offer(inactive["id"], active=False)

    missing = client.post(
        "/api/v1/deals",
        json={"partner_id": pid, "service_id": sid, "offer_id": 999},
        headers=rw,
    )
    assert missing.status_code == 422 and missing.json()["error"] == "invalid_offer"

    mismatch = client.post(
        "/api/v1/deals",
        json={"partner_id": pid, "service_id": sid, "offer_id": other_offer["id"]},
        headers=rw,
    )
    assert mismatch.status_code == 422 and mismatch.json()["error"] == "offer_service_mismatch"

    retired = client.post(
        "/api/v1/deals",
        json={"partner_id": pid, "service_id": sid, "offer_id": inactive["id"]},
        headers=rw,
    )
    assert retired.status_code == 422 and retired.json()["error"] == "invalid_offer"


def test_mark_lost_refuses_a_retired_reason(db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    reason, error = create_lost_reason("Went elsewhere")
    assert error is None
    update_lost_reason(reason["id"], active=False)

    _deal, lost_error = mark_lost(deal_id, lost_reason_id=reason["id"])
    assert lost_error == "invalid_lost_reason"
    assert get_deal(deal_id)["active"] == 1

    shim = get_lost_reason_by_name("Lost stage (migrated)")
    assert shim and not shim["active"]
    assert set_deal_stage(deal_id, "lost") is True
    assert get_deal(deal_id)["active"] == 0

    _kept, keep_error = mark_lost(deal_id, lost_reason="Went elsewhere")
    assert keep_error == "invalid_lost_reason"
    assert get_deal(deal_id)["lost_reason_id"] == shim["id"]


def test_keeping_the_reason_already_on_a_lost_record(db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    reason, _ = create_lost_reason("Budget freeze")
    mark_lost(deal_id, lost_reason_id=reason["id"])
    update_lost_reason(reason["id"], active=False)
    _deal, error = mark_lost(deal_id, lost_reason_id=reason["id"])
    assert error == "already_lost"


def test_admin_convert_refuses_a_bad_value_estimate(logged_in_client, db):
    create_service("Consulting", "consulting")
    lead, _ = create_lead(
        company_name="Riverstone Dental", email="pat@riverstone.example",
        service_slug="consulting", value_estimate=400,
    )
    resp = logged_in_client.post(f"/crm/leads/{lead['id']}/convert", data={
        "csrf_token": _csrf(logged_in_client),
        "partner_action": "create",
        "service_slug": "consulting",
        "value_estimate": "not a number",
    })
    assert resp.status_code == 400
    assert "The value must be a number" in resp.text
    assert get_deal(lead["id"])["type"] == "lead"
    assert get_deal(lead["id"])["value_estimate"] == 400


def test_open_counts_and_company_rollup_skip_won_deals(logged_in_client, db):
    company_id = create_partner("Acme Retail", is_company=True)
    person_id = create_partner("Jane Doe", parent_id=company_id)
    sid = create_service("Consulting", "consulting")
    offer, _ = create_offer("Audit package", service_id=sid)
    open_id = create_deal(person_id, sid, offer_id=offer["id"])
    won_id = create_deal(
        create_partner("Won Person", parent_id=company_id), sid, offer_id=offer["id"],
    )
    assert set_deal_stage(won_id, "won") is True
    create_lead(contact_name="Bob", email="bob@example.com", service_slug="consulting")

    assert open_record_counts("service_id")[sid] == {"opportunity": 1, "lead": 1}
    assert open_record_counts("offer_id")[offer["id"]]["opportunity"] == 1
    page = logged_in_client.get(f"/contacts/partners/{company_id}")
    assert f'href="/crm/deals/{open_id}"' in page.text
    assert f'href="/crm/deals/{won_id}"' not in page.text
    services = logged_in_client.get("/definitions/services")
    assert "1 open deal" in services.text


def test_parent_must_be_an_opportunity(db):
    pid, sid = _pair()
    lead, _ = create_lead(company_name="Lead Co", email="lead@parent.example", partner_id=pid)
    parent_id = create_deal(pid, sid)
    _cleaned, error = validate_parent_link(None, lead["id"], pid)
    assert error == "parent_not_opportunity"

    before = _deal_count()
    assert create_deal(pid, create_service("Support", "support"), parent_deal_id=lead["id"]) is None
    assert _deal_count() == before
    child_id = create_deal(pid, create_service("Training", "training"), parent_deal_id=parent_id)
    assert get_deal(child_id)["parent_deal_id"] == parent_id


def test_restore_sets_closed_at_when_the_deal_stays_won(db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    assert set_deal_stage(deal_id, "won") is True
    assert get_deal(deal_id)["closed_at"]
    mark_lost(deal_id, lost_reason="Not a fit")
    restored, error = restore_deal(deal_id)
    assert error is None
    assert restored["stage"] == "won"
    assert restored["active"] == 1
    assert restored["closed_at"]


def test_failed_lost_stage_shim_rolls_the_stage_back(db, monkeypatch):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    monkeypatch.setattr(
        "app.services.deals.mark_lost",
        lambda *a, **k: (None, "invalid_lost_reason"),
    )
    assert set_deal_stage(deal_id, "lost") is False
    deal = get_deal(deal_id)
    assert deal["stage"] == "new"
    assert deal["active"] == 1
    assert deal["closed_at"] is None
    bodies = [a["body"] or "" for a in list_activities_for_deal(deal_id)]
    assert not any("Stage changed" in body and "lost" in body for body in bodies)


def test_failed_lost_create_does_not_leave_an_active_lost_row(db, monkeypatch):
    pid, sid = _pair()
    monkeypatch.setattr(
        "app.services.deals.mark_lost",
        lambda *a, **k: (None, "invalid_lost_reason"),
    )
    before = _deal_count()
    assert create_deal(pid, sid, stage="lost") is None
    assert _deal_count() == before


def test_update_deal_fields_rejects_bad_offer_parent_and_scores(db):
    pid, sid = _pair()
    offer, _ = create_offer("Starter")
    deal_id = create_deal(pid, sid, offer_id=offer["id"])
    lead, _ = create_lead(company_name="Lead Co", email="lead@fields.example", partner_id=pid)
    update_deal_fields(deal_id, probability=40, priority=2)

    assert update_deal_fields(deal_id, offer_id=999) is False
    assert get_deal(deal_id)["offer_id"] == offer["id"]

    assert update_deal_fields(deal_id, parent_deal_id=lead["id"]) is False
    assert get_deal(deal_id)["parent_deal_id"] is None

    assert update_deal_fields(deal_id, probability=150) is False
    assert update_deal_fields(deal_id, probability="soon") is False
    assert get_deal(deal_id)["probability"] == 40

    assert update_deal_fields(deal_id, priority=9) is False
    assert update_deal_fields(deal_id, priority="high") is False
    assert get_deal(deal_id)["priority"] == 2

    assert update_deal_fields(deal_id, offer_id=None) is True
    assert get_deal(deal_id)["offer_id"] is None
    assert update_deal_fields(deal_id, probability="") is True
    assert get_deal(deal_id)["probability"] is None


def test_bulk_update_skips_won_deals_unless_the_stage_is_asked(client, rw, db):
    pid, sid = _pair()
    open_id = create_deal(pid, sid)
    won_id = create_deal(create_partner("Won Co", email="won@acme.example"), sid)
    assert set_deal_stage(won_id, "won") is True

    skipped = client.post(
        "/api/v1/deals/bulk-update",
        json={"deal_ids": [open_id, won_id], "next_action": "Call"},
        headers=rw,
    )
    assert skipped.status_code == 200
    assert skipped.json()["updated_ids"] == [open_id]
    assert get_deal(open_id)["next_action"] == "Call"
    assert get_deal(won_id)["next_action"] in (None, "")

    asked = client.post(
        "/api/v1/deals/bulk-update",
        json={"deal_ids": [won_id], "stage": "won", "next_action": "Send invoice"},
        headers=rw,
    )
    assert asked.status_code == 200
    assert asked.json()["updated_ids"] == [won_id]
    assert get_deal(won_id)["next_action"] == "Send invoice"
    assert "won" in pipeline_stages.won_stage_keys()


def test_new_task_is_refused_on_a_lost_deal(client, rw, db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    existing, error, _ = create_task(deal_id, "Keep this")
    assert error is None
    mark_lost(deal_id, lost_reason="Not a fit")

    task, lost_error, created = create_task(deal_id, "New work")
    assert lost_error == "deal_lost" and task is None and created is False
    assert [row["id"] for row in list_tasks(deal_id=deal_id)] == [existing["id"]]

    won_id = create_deal(create_partner("Won Client"), sid)
    set_deal_stage(won_id, "won")
    won_task, won_error, _ = create_task(won_id, "Post-sale kickoff")
    assert won_error is None and won_task

    resp = client.post(
        "/api/v1/delegated-tasks",
        json={"deal_id": deal_id, "title": "API work"},
        headers=rw,
    )
    assert resp.status_code == 409 and resp.json()["error"] == "deal_lost"


def test_ingest_fill_refuses_out_of_range_probability(db):
    create_service("Consulting", "consulting")
    first = ingest_lead({
        "type": "opportunity",
        "name": "Jane Doe",
        "email": "jane@fill.example",
        "service_slug": "consulting",
    })
    assert first["status"] == "created"
    deal_id = first["deal_id"]

    again = ingest_lead({
        "type": "opportunity",
        "name": "Jane Doe",
        "email": "jane@fill.example",
        "service_slug": "consulting",
        "probability": 150,
        "next_action": "Call Jane",
        "source": "referral",
    })
    assert again["status"] == "invalid"
    assert again["status"] != "duplicate_open_deal"
    deal = get_deal(deal_id)
    assert deal["probability"] is None
    assert deal["next_action"] in (None, "")
    assert deal["source"] in (None, "")

    lead, error = create_lead(
        company_name="Match Co", email="match@fill.example", service_slug="consulting",
    )
    assert error is None
    converted, convert_error = convert_lead(lead["id"], service_slug="consulting", partner_action="create")
    assert convert_error is None
    matched = ingest_lead({
        "type": "lead",
        "name": "Match Co",
        "email": "match@fill.example",
        "service_slug": "consulting",
        "probability": 150,
        "next_action": "Call Match",
    })
    assert matched["status"] == "invalid"
    opportunity = get_deal(converted["opportunity"]["id"])
    assert opportunity["next_action"] in (None, "")
    assert opportunity["probability"] is None


def test_retrying_an_open_task_after_loss_returns_that_task(client, rw, db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    existing, error, created = create_task(deal_id, "Keep this", owner="agent")
    assert error is None and created is True
    mark_lost(deal_id, lost_reason="Not a fit")

    again, again_error, created_again = create_task(deal_id, "Keep this", owner="agent")
    assert again_error is None and created_again is False
    assert again["id"] == existing["id"]

    resp = client.post(
        "/api/v1/delegated-tasks",
        json={"deal_id": deal_id, "title": "Keep this", "owner": "agent"},
        headers=rw,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "existing"
    assert resp.json()["task"]["id"] == existing["id"]

    fresh, fresh_error, _ = create_task(deal_id, "Different work", owner="agent")
    assert fresh_error == "deal_lost" and fresh is None


def test_service_change_message_explains_closed_records(client, rw, db):
    pid, sid = _pair()
    other = create_service("Training", "training")
    deal_id = create_deal(pid, sid)
    lead, error = create_lead(company_name="Lead Co", email="lead@msg.example", service_slug="consulting")
    assert error is None

    assert "Restore the deal" in service_change_message("deal_lost")
    assert "Convert the lead" in service_change_message("not_an_opportunity")
    assert service_change_message("deal_lost") != "deal_lost"
    assert service_change_message("not_an_opportunity") != "not_an_opportunity"

    mark_lost(deal_id, lost_reason="Not a fit")
    lost = client.patch(
        f"/api/v1/deals/{deal_id}",
        json={"service_id": other},
        headers=rw,
    )
    assert lost.status_code == 422
    assert lost.json()["error"] == "deal_lost"
    assert lost.json()["message"] != "deal_lost"
    assert "Restore the deal" in lost.json()["message"]

    lead_resp = client.patch(
        f"/api/v1/deals/{lead['id']}",
        json={"service_id": other},
        headers=rw,
    )
    assert lead_resp.status_code == 422
    assert lead_resp.json()["error"] == "not_an_opportunity"
    assert lead_resp.json()["message"] != "not_an_opportunity"
    assert "Convert the lead" in lead_resp.json()["message"]


def test_no_answer_on_a_lost_opportunity_logs_and_leaves_the_stage(client, rw, db):
    pid, sid = _pair()
    deal_id = create_deal(pid, sid)
    assert set_deal_stage(deal_id, "qualified") is True
    mark_lost(deal_id, lost_reason="Not a fit")
    stage = get_deal(deal_id)["stage"]

    assert record_call_outcome(deal_id, "no_answer", note="Ring after 5") is True
    lost = get_deal(deal_id)
    assert lost["active"] == 0
    assert lost["stage"] == stage
    bodies = [a["body"] or "" for a in list_activities_for_deal(deal_id)]
    assert any("No answer" in body and "Ring after 5" in body for body in bodies)

    assert record_call_outcome(deal_id, "interested") is False
    assert record_call_outcome(deal_id, "won") is False
    assert get_deal(deal_id)["stage"] == stage

    lead, error = create_lead(company_name="Lead Co", email="lead@call.example", service_slug="consulting")
    assert error is None
    assert record_call_outcome(lead["id"], "no_answer") is False

    api = client.post(
        f"/api/v1/deals/{deal_id}/call-outcome",
        json={"outcome": "no_answer"},
        headers=rw,
    )
    assert api.status_code == 409 and api.json()["error"] == "deal_lost"
