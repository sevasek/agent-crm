import pytest

from app.services import api_keys
from app.services.activities import list_activities_for_deal
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal, update_deal_fields
from app.services.lead_records import create_lead
from app.services.lost_reasons import create_lost_reason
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


@pytest.fixture()
def world(db):
    service_id = create_service("Consulting", "consulting")
    partner_id = create_partner("Jane", email="jane@example.com", phone="0400000000")
    return {"service_id": service_id, "partner_id": partner_id,
            "deal_id": create_deal(partner_id, service_id, stage="qualified")}


# ---- auth ----

def test_scopes_gate_activity_and_call_routes(client, keys, world):
    deal_id = world["deal_id"]
    reads = ("/api/v1/activities?deal_id=%d" % deal_id, "/api/v1/calls/queue", "/api/v1/followups")
    for url in reads:
        assert client.get(url).status_code == 401
        assert client.get(url, headers=keys["read"]).status_code == 200, url
    writes = (
        ("/api/v1/activities", {"body": "x", "deal_id": deal_id}),
        (f"/api/v1/deals/{deal_id}/call-outcome", {"outcome": "no_answer"}),
    )
    for url, body in writes:
        assert client.post(url, json=body, headers=keys["read"]).status_code == 403, url
        assert client.post(url, json=body).status_code == 401, url
    assert len(list_activities_for_deal(deal_id)) == 1  # only the creation note


# ---- activities ----

def test_log_activity_on_deal_takes_partner_from_deal(client, rw, world):
    resp = client.post("/api/v1/activities", json={
        "deal_id": world["deal_id"], "type": "call", "body": "  Spoke to Jane  ",
        "source_url": "https://example.com/x",
    }, headers=rw)
    assert resp.status_code == 201, resp.text
    activity = resp.json()["activity"]
    assert activity["type"] == "call" and activity["body"] == "Spoke to Jane"
    assert activity["partner_id"] == world["partner_id"] and activity["deal_id"] == world["deal_id"]
    assert activity["source_url"] == "https://example.com/x"


def test_log_activity_defaults_to_note_and_drops_bad_url(client, rw, world):
    resp = client.post("/api/v1/activities", json={
        "partner_id": world["partner_id"], "body": "hello", "source_url": "javascript:alert(1)",
    }, headers=rw)
    activity = resp.json()["activity"]
    assert resp.status_code == 201 and activity["type"] == "note" and activity["source_url"] is None
    assert activity["deal_id"] is None


def test_log_activity_on_lead_without_partner(client, rw, world):
    lead, _ = create_lead(company_name="Acme", website="https://acme.example")
    resp = client.post("/api/v1/activities", json={"deal_id": lead["id"], "body": "researched"}, headers=rw)
    assert resp.status_code == 201 and resp.json()["activity"]["partner_id"] is None


def test_log_activity_validation(client, rw, world):
    def post(body):
        return client.post("/api/v1/activities", json=body, headers=rw)

    assert post({"deal_id": world["deal_id"], "type": "system", "body": "x"}).status_code == 422
    assert post({"deal_id": world["deal_id"], "type": "bogus", "body": "x"}).status_code == 422
    assert post({"deal_id": world["deal_id"]}).status_code == 422
    assert post({"deal_id": world["deal_id"], "body": "   "}).json()["error"] == "body_required"
    assert post({"body": "x"}).json()["error"] == "id_required"
    assert post({"body": "x", "deal_id": 999}).json()["error"] == "deal_not_found"
    assert post({"body": "x", "partner_id": 999}).json()["error"] == "partner_not_found"
    other = create_partner("Other")
    mismatch = post({"body": "x", "deal_id": world["deal_id"], "partner_id": other})
    assert mismatch.status_code == 422 and mismatch.json()["error"] == "deal_mismatch"
    assert post({"body": "x", "deal_id": 0}).status_code == 422
    lead, _ = create_lead(company_name="Acme", website="https://acme.example")
    ghost = post({"body": "x", "deal_id": lead["id"], "partner_id": 99999})
    assert ghost.status_code == 422 and ghost.json()["error"] == "partner_not_found"
    real = post({"body": "x", "deal_id": lead["id"], "partner_id": other})
    assert real.status_code == 422 and real.json()["error"] == "deal_partner_mismatch"
    assert list_activities_for_deal(lead["id"]) == []
    assert post({"body": "x", "deal_id": world["deal_id"], "nope": 1}).status_code == 422


def test_list_activities_by_deal_and_partner(client, rw, world):
    for i in range(3):
        client.post("/api/v1/activities", json={"deal_id": world["deal_id"], "body": f"n{i}"}, headers=rw)
    by_deal = client.get(f"/api/v1/activities?deal_id={world['deal_id']}", headers=rw).json()
    assert len(by_deal["activities"]) == 4 and by_deal["has_more"] is False
    page = client.get(f"/api/v1/activities?partner_id={world['partner_id']}&limit=2", headers=rw).json()
    assert len(page["activities"]) == 2 and page["has_more"] is True
    assert page["activities"][0]["body"] == "n2"  # newest first


def test_list_activities_errors(client, rw, world):
    assert client.get("/api/v1/activities", headers=rw).json()["error"] == "id_required"
    assert client.get("/api/v1/activities?deal_id=999", headers=rw).status_code == 404
    assert client.get("/api/v1/activities?partner_id=999", headers=rw).status_code == 404
    assert client.get("/api/v1/activities?deal_id=0&partner_id=1", headers=rw).status_code == 422


# ---- call outcome ----

def test_call_outcome_logs_and_moves_stage(client, rw, world):
    deal_id = world["deal_id"]
    resp = client.post(f"/api/v1/deals/{deal_id}/call-outcome", json={"outcome": "no_answer", "note": "vm"}, headers=rw)
    assert resp.status_code == 200 and resp.json()["outcome"] == "no_answer"
    assert resp.json()["deal"]["stage"] == "qualified"
    bodies = [a["body"] for a in list_activities_for_deal(deal_id)]
    assert any("No answer" in b and "vm" in b for b in bodies)
    won = client.post(f"/api/v1/deals/{deal_id}/call-outcome", json={"outcome": "won"}, headers=rw)
    assert won.status_code == 200 and won.json()["deal"]["stage"] != "qualified"


def test_call_outcome_errors(client, rw, world):
    deal_id = world["deal_id"]
    url = f"/api/v1/deals/{deal_id}/call-outcome"
    assert client.post(url, json={"outcome": "bogus"}, headers=rw).status_code == 422
    assert client.post(url, json={}, headers=rw).status_code == 422
    assert client.post("/api/v1/deals/999/call-outcome", json={"outcome": "won"}, headers=rw).status_code == 404
    lead, _ = create_lead(company_name="Acme", website="https://acme.example")
    resp = client.post(f"/api/v1/deals/{lead['id']}/call-outcome", json={"outcome": "won"}, headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "not_an_opportunity"
    create_lost_reason("Gone")
    client.post(f"/api/v1/deals/{deal_id}/lost", json={"lost_reason": "Gone"}, headers=rw)
    resp = client.post(url, json={"outcome": "won"}, headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "deal_lost"


# ---- call queue ----

def test_call_queue_lists_qualified_with_phone_and_skips_leads(client, rw, world):
    no_phone = create_partner("NoPhone")
    create_deal(no_phone, world["service_id"], stage="qualified")
    create_lead(company_name="Acme", website="https://acme.example", phone="0411111111")
    calls = client.get("/api/v1/calls/queue", headers=rw).json()["calls"]
    assert [c["deal"]["id"] for c in calls] == [world["deal_id"]]
    call = calls[0]
    assert call["rank"] == 1 and call["partner_phone"] == "0400000000" and call["score"] is not None


def test_call_queue_filters(client, rw, world):
    new_id = create_deal(create_partner("Bob", phone="0422222222"), world["service_id"], source="cold:list")
    ids = lambda q: [c["deal"]["id"] for c in client.get(f"/api/v1/calls/queue{q}", headers=rw).json()["calls"]]
    assert ids("") == [world["deal_id"]]
    assert sorted(ids("?include_new=true")) == sorted([world["deal_id"], new_id])
    assert ids("?stage=new") == [new_id]
    assert ids("?stage=new&source_prefix=cold") == [new_id]
    assert ids("?stage=new&source_prefix=zzz") == []
    assert ids("?stage=new&service_slug=consulting") == [new_id]
    update_deal_fields(world["deal_id"], owner_key="alice")
    update_deal_fields(new_id, owner_key="bob")
    second = create_deal(create_partner("Cy", phone="0433333333"), world["service_id"], stage="qualified", owner_key="bob")
    assert ids("?owner_key=alice") == [world["deal_id"]]
    assert ids("?owner_key=bob") == [second]
    assert len(ids("?include_new=true&limit=1")) == 1


def test_call_queue_campaign(client, rw, world):
    from app.services.campaigns import create_campaign
    campaign, error = create_campaign("Winback")
    assert error is None
    deal_id = world["deal_id"]
    client.patch(f"/api/v1/deals/{deal_id}", json={"add_tags": [f"campaign:{campaign['slug']}"]}, headers=rw)
    other = create_deal(create_partner("Bob", phone="0422222222"), world["service_id"], stage="qualified")
    by_slug = client.get(f"/api/v1/calls/queue?campaign={campaign['slug']}", headers=rw).json()
    assert [c["deal"]["id"] for c in by_slug["calls"]] == [deal_id] and by_slug["campaign"] == campaign["slug"]
    by_id = client.get(f"/api/v1/calls/queue?campaign_id={campaign['id']}", headers=rw).json()
    assert [c["deal"]["id"] for c in by_id["calls"]] == [deal_id]
    assert other not in [c["deal"]["id"] for c in by_id["calls"]]
    assert client.get("/api/v1/calls/queue?campaign=nope", headers=rw).status_code == 404
    assert client.get("/api/v1/calls/queue?campaign_id=999", headers=rw).status_code == 404


def test_call_queue_validation(client, rw):
    assert client.get("/api/v1/calls/queue?stage=bogus", headers=rw).json()["error"] == "invalid_stage"
    assert client.get("/api/v1/calls/queue?limit=0", headers=rw).status_code == 422
    assert client.get("/api/v1/calls/queue?bogus=1", headers=rw).status_code == 422


# ---- due follow-ups ----

def test_due_followups_types_and_paging(client, rw, world):
    update_deal_fields(world["deal_id"], next_action_date="2020-01-01")
    lead, _ = create_lead(company_name="Acme", website="https://acme.example", next_action_date="2020-01-02")
    future = create_deal(create_partner("Bob"), world["service_id"], next_action_date="2999-01-01")

    def ids(query=""):
        return [d["id"] for d in client.get(f"/api/v1/followups{query}", headers=rw).json()["deals"]]

    assert ids() == [world["deal_id"], lead["id"]]  # oldest date first, both types
    assert ids("?type=lead") == [lead["id"]]
    assert ids("?type=opportunity") == [world["deal_id"]]
    assert future not in ids()
    page = client.get("/api/v1/followups?limit=1", headers=rw).json()
    assert len(page["deals"]) == 1 and page["has_more"] is True
    assert ids("?limit=1&offset=1") == [lead["id"]]
    assert ids("?stage=qualified") == [world["deal_id"]]
    assert get_deal(lead["id"])["type"] == "lead"


def test_due_followups_validation(client, rw):
    assert client.get("/api/v1/followups?type=nope", headers=rw).status_code == 422
    assert client.get("/api/v1/followups?stage=bogus", headers=rw).json()["error"] == "invalid_stage"
