"""/api/v1 configuration resources (app/routers/api_config.py): admin to change, read to list."""

import pytest

from app.services import api_keys, auth as auth_service, offers as offers_service
from app.services.auth import create_user
from app.services.catalog import create_service, get_service
from app.services.deal_tags import list_tag_definitions, tags_for_deal
from app.services.deals import create_deal
from app.services.partners import create_partner
from app.services.pipeline_stages import list_stages
from app.services import deal_tags, stage_automations


@pytest.fixture()
def keys(db):
    user_id = create_user("test@example.com", "Test User", "password123")
    return {
        scope: {"X-API-Key": api_keys.create_api_key(user_id, scope, scope)[1]}
        for scope in api_keys.SCOPES
    }


@pytest.fixture()
def adm(keys):
    return keys["admin"]


# ---- auth ----

def test_get_needs_read_and_changes_need_admin(client, keys, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    sid = create_service("Audit", "audit")
    for path in ("catalog", "services", "offers", "lost-reasons", "icp-criteria", "stage-automations", "tags",
                 "deal-fields"):
        auth_service.clear_rate_limits()  # the failed-auth IP bucket is small
        assert client.get(f"/api/v1/{path}").status_code == 401
        assert client.get(f"/api/v1/{path}", headers={"X-API-Key": "legacy"}).status_code == 401
        assert client.get(f"/api/v1/{path}", headers=keys["read"]).status_code == 200
    changes = (
        ("post", "/api/v1/services", {"name": "X"}),
        ("patch", f"/api/v1/services/{sid}", {"active": False}),
        ("post", "/api/v1/offers", {"name": "X"}),
        ("patch", "/api/v1/offers/1", {"name": "X"}),
        ("delete", "/api/v1/offers/1", None),
        ("post", "/api/v1/lost-reasons", {"name": "X"}),
        ("patch", "/api/v1/lost-reasons/1", {"name": "X"}),
        ("post", "/api/v1/icp-criteria", {"field": "email", "operator": "is_not_null"}),
        ("patch", "/api/v1/icp-criteria/1", {"weight": 1}),
        ("delete", "/api/v1/icp-criteria/1", None),
        ("post", "/api/v1/stage-automations", {"name": "X", "stage_key": "x", "actions": []}),
        ("patch", "/api/v1/stage-automations/1", {"enabled": False}),
        ("delete", "/api/v1/stage-automations/1", None),
        ("post", "/api/v1/tags", {"tag": "x"}),
        ("patch", "/api/v1/tags/x", {"description": "x"}),
        ("post", "/api/v1/tags/x/rename", {"new_tag": "y"}),
        ("delete", "/api/v1/tags/x", None),
        ("post", "/api/v1/deal-fields", {"label": "X", "type": "text"}),
        ("patch", "/api/v1/deal-fields/x", {"label": "X"}),
    )
    for method, url, body in changes:
        kwargs = {"json": body} if body is not None else {}
        for scope in ("read", "write"):
            denied = getattr(client, method)(url, headers=keys[scope], **kwargs)
            assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}, (method, url, scope)
    assert get_service(sid)["active"]


def test_unknown_fields_and_empty_updates_are_422(client, adm):
    assert client.post("/api/v1/services", json={"name": "X", "nmae": 1}, headers=adm).status_code == 422
    sid = create_service("Audit", "audit")
    resp = client.patch(f"/api/v1/services/{sid}", json={}, headers=adm)
    assert resp.status_code == 422 and resp.json() == {"error": "no_fields"}
    assert client.patch(f"/api/v1/services/{sid}", json={"name": None}, headers=adm).status_code == 422
    assert client.get("/api/v1/services?limit=0", headers=adm).status_code == 422


# ---- catalog and services ----

def test_catalog_lists_active_services_offers_stages_and_lost_reasons(client, adm):
    create_service("Audit", "audit")
    old = create_service("Old", "old")
    client.patch(f"/api/v1/services/{old}", json={"active": False}, headers=adm)
    client.post("/api/v1/lost-reasons", json={"name": "Zzz custom"}, headers=adm)
    body = client.get("/api/v1/catalog", headers=adm).json()
    assert [s["slug"] for s in body["services"]] == ["audit"]
    assert body["stages"] and body["stages"][0]["key"] in {s["key"] for s in list_stages()}
    assert "Zzz custom" in [r["name"] for r in body["lost_reasons"]]
    assert body["icp_fields"] and body["icp_operators"]
    inactive = client.get("/api/v1/services", headers=adm).json()
    assert {s["slug"] for s in inactive["services"]} == {"audit", "old"} and inactive["has_more"] is False
    assert len(client.get("/api/v1/services?active_only=true", headers=adm).json()["services"]) == 1


def test_create_service_is_idempotent_and_derives_slug(client, adm):
    first = client.post("/api/v1/services", json={"name": "AI Concierge", "description": "d"}, headers=adm)
    assert first.status_code == 201
    assert first.json()["status"] == "created" and first.json()["service"]["slug"] == "ai-concierge"
    again = client.post("/api/v1/services", json={"name": "Other name", "slug": "ai-concierge"}, headers=adm)
    assert again.status_code == 200 and again.json()["status"] == "existing"
    assert again.json()["service"]["id"] == first.json()["service"]["id"]


def test_create_service_validates(client, adm):
    for body in ({"name": "  "}, {"name": "X", "slug": "Bad Slug!"}, {"name": "X", "slug": "ok-slug", "nurture_list_slug": "Bad List"}):
        assert client.post("/api/v1/services", json=body, headers=adm).status_code == 422
    assert client.post("/api/v1/services", json={"name": "X", "slug": "ok-slug"}, headers=adm).status_code == 201


def test_update_service_changes_fields_and_can_deactivate(client, adm):
    sid = create_service("Audit", "audit")
    resp = client.patch(
        f"/api/v1/services/{sid}",
        json={"name": "Website audit", "description": "New", "nurture_list_slug": "audit-list", "active": False},
        headers=adm,
    )
    assert resp.status_code == 200 and "status" not in resp.json()
    service = resp.json()["service"]
    assert (service["name"], service["description"], service["nurture_list_slug"], service["active"]) == (
        "Website audit", "New", "audit-list", False)
    cleared = client.patch(f"/api/v1/services/{sid}", json={"description": None, "nurture_list_slug": None}, headers=adm)
    assert cleared.json()["service"]["description"] is None


def test_update_service_rejections(client, adm):
    first = create_service("Audit", "audit")
    create_service("Other", "other")
    assert client.patch("/api/v1/services/999", json={"name": "X"}, headers=adm).json() == {"error": "not_found"}
    conflict = client.patch(f"/api/v1/services/{first}", json={"slug": "other"}, headers=adm)
    assert conflict.status_code == 409 and conflict.json()["error"] == "slug_conflict"
    assert client.patch(f"/api/v1/services/{first}", json={"slug": "Bad!"}, headers=adm).json()["error"] == "invalid_slug"
    assert client.patch(f"/api/v1/services/{first}", json={"name": " "}, headers=adm).json()["error"] == "name_required"
    assert client.patch(f"/api/v1/services/{first}", json={"nurture_list_slug": "Bad List"}, headers=adm).status_code == 422


# ---- offers ----

def test_offer_create_list_update_delete(client, adm):
    sid = create_service("Audit", "audit")
    created = client.post("/api/v1/offers", json={
        "name": "Audit 700", "service_id": sid, "price": 700, "currency": "usd", "pitch": "Fast", "is_default": True,
    }, headers=adm)
    assert created.status_code == 201 and created.json()["status"] == "created"
    offer = created.json()["offer"]
    assert offer["price"] == 700 and offer["currency"] == "USD" and offer["is_default"] is True
    again = client.post("/api/v1/offers", json={"name": "audit 700", "service_id": sid}, headers=adm)
    assert again.status_code == 200 and again.json()["status"] == "existing" and again.json()["offer"]["id"] == offer["id"]

    second = client.post("/api/v1/offers", json={"name": "Second", "is_default": True}, headers=adm).json()["offer"]
    listed = client.get("/api/v1/offers", headers=adm).json()
    assert {o["name"]: o["is_default"] for o in listed["offers"]} == {"Audit 700": False, "Second": True}
    assert [o["name"] for o in client.get(f"/api/v1/offers?service_id={sid}", headers=adm).json()["offers"]] == ["Audit 700"]

    updated = client.patch(f"/api/v1/offers/{offer['id']}", json={"price": None, "service_id": None, "pitch": None, "active": False}, headers=adm)
    assert updated.status_code == 200
    assert updated.json()["offer"]["price"] is None and updated.json()["offer"]["service_id"] is None
    assert updated.json()["offer"]["active"] is False
    assert [o["name"] for o in client.get("/api/v1/offers?active_only=true", headers=adm).json()["offers"]] == ["Second"]

    deleted = client.delete(f"/api/v1/offers/{second['id']}", headers=adm)
    assert deleted.status_code == 200 and deleted.json()["deleted"] == {"id": second["id"]}
    assert client.delete(f"/api/v1/offers/{second['id']}", headers=adm).json() == {"error": "not_found"}


def test_offer_validation_and_refusals(client, adm):
    assert client.post("/api/v1/offers", json={"name": " "}, headers=adm).json()["error"] == "name_required"
    assert client.post("/api/v1/offers", json={"name": "X", "service_id": 99}, headers=adm).json()["error"] == "invalid_service"
    assert client.post("/api/v1/offers", json={"name": "X", "price": -1}, headers=adm).json()["error"] == "invalid_price"
    assert client.post("/api/v1/offers", json={"name": "X", "price": "NaN"}, headers=adm).status_code == 422
    offer = client.post("/api/v1/offers", json={"name": "X"}, headers=adm).json()["offer"]
    assert client.patch("/api/v1/offers/999", json={"name": "Y"}, headers=adm).status_code == 404
    assert client.patch(f"/api/v1/offers/{offer['id']}", json={"service_id": 99}, headers=adm).json()["error"] == "invalid_service"
    assert client.patch(f"/api/v1/offers/{offer['id']}", json={"name": " "}, headers=adm).json()["error"] == "name_required"
    assert client.patch(f"/api/v1/offers/{offer['id']}", json={"price": -5}, headers=adm).json()["error"] == "invalid_price"


def test_offer_in_use_cannot_be_deleted(client, adm):
    sid = create_service("Audit", "audit")
    offer = client.post("/api/v1/offers", json={"name": "Used", "service_id": sid}, headers=adm).json()["offer"]
    create_deal(create_partner("Acme"), sid, offer_id=offer["id"], attach_default_offer=False)
    resp = client.delete(f"/api/v1/offers/{offer['id']}", headers=adm)
    assert resp.status_code == 409 and resp.json()["error"] == "offer_in_use"
    assert offers_service.get_offer(offer["id"])


# ---- lost reasons ----

def test_lost_reasons_create_list_update(client, adm):
    created = client.post("/api/v1/lost-reasons", json={"name": "Zzz one", "triggers_nurture": True}, headers=adm)
    assert created.status_code == 201
    reason = created.json()["lost_reason"]
    assert reason["triggers_nurture"] is True and reason["active"] is True and reason["is_disqualification"] is False
    dup = client.post("/api/v1/lost-reasons", json={"name": "Zzz one"}, headers=adm)
    assert dup.status_code == 409 and dup.json()["error"] == "duplicate_name"
    assert client.post("/api/v1/lost-reasons", json={"name": " "}, headers=adm).json()["error"] == "name_required"
    other = client.post("/api/v1/lost-reasons", json={"name": "Zzz two"}, headers=adm).json()["lost_reason"]

    updated = client.patch(f"/api/v1/lost-reasons/{reason['id']}", json={"active": False, "is_disqualification": True}, headers=adm)
    assert updated.status_code == 200
    assert updated.json()["lost_reason"]["active"] is False and updated.json()["lost_reason"]["triggers_nurture"] is True
    assert client.patch(f"/api/v1/lost-reasons/{other['id']}", json={"name": "Zzz one"}, headers=adm).status_code == 409
    assert client.patch(f"/api/v1/lost-reasons/{other['id']}", json={"name": " "}, headers=adm).json()["error"] == "name_required"
    assert client.patch("/api/v1/lost-reasons/999", json={"name": "Z"}, headers=adm).status_code == 404
    assert client.patch(f"/api/v1/lost-reasons/{other['id']}", json={}, headers=adm).json()["error"] == "no_fields"
    assert client.patch(f"/api/v1/lost-reasons/{other['id']}", json={"active": None}, headers=adm).status_code == 422

    names = [r["name"] for r in client.get("/api/v1/lost-reasons", headers=adm).json()["lost_reasons"]]
    assert names[-2:] == ["Zzz one", "Zzz two"] and len(names) > 2
    active = client.get("/api/v1/lost-reasons?active_only=true", headers=adm).json()["lost_reasons"]
    assert "Zzz two" in [r["name"] for r in active] and "Zzz one" not in [r["name"] for r in active]


# ---- ICP criteria ----

def test_icp_criterion_lifecycle(client, adm):
    created = client.post("/api/v1/icp-criteria", json={"field": "email", "operator": "is_not_null", "weight": 3, "label": "Has email"}, headers=adm)
    assert created.status_code == 201
    crit = created.json()["criterion"]
    assert crit["weight"] == 3 and crit["label"] == "Has email" and crit["active"] is True
    listed = client.get("/api/v1/icp-criteria", headers=adm).json()
    assert [c["id"] for c in listed["criteria"]] == [crit["id"]]
    assert listed["fields"] and listed["operators"] and listed["metric_field"] == "company_metric"

    updated = client.patch(f"/api/v1/icp-criteria/{crit['id']}", json={"weight": 5, "active": False}, headers=adm)
    assert updated.status_code == 200 and updated.json()["criterion"]["weight"] == 5
    assert client.get("/api/v1/icp-criteria?active_only=true", headers=adm).json()["criteria"] == []

    deleted = client.delete(f"/api/v1/icp-criteria/{crit['id']}", headers=adm)
    assert deleted.status_code == 200 and deleted.json()["deleted"] == {"id": crit["id"]}
    assert client.delete(f"/api/v1/icp-criteria/{crit['id']}", headers=adm).status_code == 404


def test_icp_tag_rule_stores_normalized_slug_and_rejects_bad_ones(client, adm):
    ok = client.post("/api/v1/icp-criteria", json={"field": "company_tag", "operator": "has_tag", "value": " Google-Ads "}, headers=adm)
    assert ok.status_code == 201 and ok.json()["criterion"]["value"] == "google-ads"
    wrong_op = client.post("/api/v1/icp-criteria", json={"field": "company_tag", "operator": "eq", "value": "x"}, headers=adm)
    assert wrong_op.status_code == 422 and wrong_op.json()["error"] == "tag_operator"
    assert client.post("/api/v1/icp-criteria", json={"field": "deal_tag", "operator": "has_tag", "value": "Bad Tag!"}, headers=adm).json()["error"] == "invalid_value"


def test_icp_metric_rule_and_period(client, adm):
    body = {"field": "company_metric", "operator": "gte", "value": 4.5, "metric_key": "google-rating", "period_days": 30}
    created = client.post("/api/v1/icp-criteria", json=body, headers=adm)
    assert created.status_code == 201
    crit = created.json()["criterion"]
    assert crit["metric_key"] == "google-rating" and crit["period_days"] == 30
    cleared = client.patch(f"/api/v1/icp-criteria/{crit['id']}", json={"period_days": None}, headers=adm)
    assert cleared.status_code == 200 and cleared.json()["criterion"]["period_days"] is None
    assert client.post("/api/v1/icp-criteria", json={**body, "period_days": 0}, headers=adm).json()["error"] == "invalid_period"
    assert client.post("/api/v1/icp-criteria", json={**body, "operator": "has_tag"}, headers=adm).json()["error"] == "tag_operator"
    assert client.post("/api/v1/icp-criteria", json={**body, "metric_key": None}, headers=adm).json()["error"] == "invalid_metric_key"
    stray = client.post("/api/v1/icp-criteria", json={"field": "email", "operator": "is_not_null", "metric_key": "x"}, headers=adm)
    assert stray.json()["error"] == "metric_fields"


def test_icp_validation_and_unknown_ids(client, adm):
    assert client.post("/api/v1/icp-criteria", json={"field": "nope", "operator": "eq"}, headers=adm).json()["error"] == "invalid_field"
    assert client.post("/api/v1/icp-criteria", json={"field": "email", "operator": "nope"}, headers=adm).json()["error"] == "invalid_operator"
    assert client.post("/api/v1/icp-criteria", json={"field": "team_size", "operator": "gt", "value": "abc"}, headers=adm).json()["error"] == "invalid_value"
    assert client.post("/api/v1/icp-criteria", json={"field": "team_size", "operator": "gt", "value": 10}, headers=adm).status_code == 201
    assert client.post("/api/v1/icp-criteria", json={"field": "team_size", "operator": "gt", "weight": "x"}, headers=adm).status_code == 422
    crit = client.get("/api/v1/icp-criteria", headers=adm).json()["criteria"][0]
    revalidated = client.patch(f"/api/v1/icp-criteria/{crit['id']}", json={"operator": "boolean"}, headers=adm)
    assert revalidated.status_code == 422 and revalidated.json()["error"] == "invalid_value"
    assert client.patch("/api/v1/icp-criteria/999", json={"weight": 1}, headers=adm).status_code == 404
    assert client.patch(f"/api/v1/icp-criteria/{crit['id']}", json={}, headers=adm).json()["error"] == "no_fields"


# ---- stage automations ----

def _task_action(**extra):
    return {"type": "delegated_task", "owner": "alice", "title": "Call {partner_name}", **extra}


def test_stage_automation_lifecycle(client, adm):
    stage = list_stages()[0]["key"]
    sid = create_service("Audit", "audit")
    created = client.post("/api/v1/stage-automations", json={
        "name": "On stage", "stage_key": stage, "service_slug": "audit",
        "actions": [_task_action(due_in_days=2), {"type": "spawn_child_deals", "service_slugs": ["audit"]}],
    }, headers=adm)
    assert created.status_code == 201
    auto = created.json()["automation"]
    assert auto["enabled"] is True and auto["service_id"] == sid and len(auto["actions"]) == 2
    assert [a["id"] for a in client.get("/api/v1/stage-automations", headers=adm).json()["automations"]] == [auto["id"]]

    updated = client.patch(f"/api/v1/stage-automations/{auto['id']}", json={"enabled": False, "service_slug": None}, headers=adm)
    assert updated.status_code == 200
    assert updated.json()["automation"]["enabled"] is False and updated.json()["automation"]["service_id"] is None
    assert len(updated.json()["automation"]["actions"]) == 2
    replaced = client.patch(f"/api/v1/stage-automations/{auto['id']}", json={"actions": [_task_action(title="Only one")]}, headers=adm)
    assert [a["type"] for a in replaced.json()["automation"]["actions"]] == ["delegated_task"]

    deleted = client.delete(f"/api/v1/stage-automations/{auto['id']}", headers=adm)
    assert deleted.status_code == 200 and deleted.json()["deleted"] == {"id": auto["id"]}
    assert stage_automations.list_automations() == []
    assert client.delete(f"/api/v1/stage-automations/{auto['id']}", headers=adm).status_code == 404


def test_stage_automation_rejections(client, adm):
    stage = list_stages()[0]["key"]
    base = {"name": "A", "stage_key": stage, "actions": [_task_action()]}
    assert client.post("/api/v1/stage-automations", json={**base, "name": " "}, headers=adm).json()["error"] == "name_required"
    assert client.post("/api/v1/stage-automations", json={**base, "stage_key": "nope"}, headers=adm).json()["error"] == "invalid_stage"
    assert client.post("/api/v1/stage-automations", json={**base, "actions": []}, headers=adm).json()["error"] == "actions_required"
    assert client.post("/api/v1/stage-automations", json={**base, "service_id": 99}, headers=adm).json()["error"] == "service_not_found"
    assert client.post("/api/v1/stage-automations", json={**base, "service_slug": "nope"}, headers=adm).json()["error"] == "unknown_service"
    assert client.post("/api/v1/stage-automations", json={**base, "offer_id": 99}, headers=adm).json()["error"] == "offer_not_found"
    assert client.post("/api/v1/stage-automations", json={**base, "actions": [{"type": "bogus"}]}, headers=adm).status_code == 422
    assert client.post("/api/v1/stage-automations", json={**base, "actions": [{"type": "delegated_task", "owner": "alice"}]}, headers=adm).json()["error"] == "title_required"
    assert client.post("/api/v1/stage-automations", json={**base, "actions": [_task_action(due_in_days=4000)]}, headers=adm).json()["error"] == "invalid_due"
    assert client.post("/api/v1/stage-automations", json={**base, "actions": [_task_action(), _task_action()]}, headers=adm).json()["error"] == "duplicate_action"
    assert client.post("/api/v1/stage-automations", json={**base, "extra": 1}, headers=adm).status_code == 422
    first = client.post("/api/v1/stage-automations", json=base, headers=adm).json()["automation"]
    taken = client.post("/api/v1/stage-automations", json=base, headers=adm)
    assert taken.status_code == 409 and taken.json()["error"] == "name_taken"
    second = client.post("/api/v1/stage-automations", json={**base, "name": "B"}, headers=adm).json()["automation"]
    assert client.patch(f"/api/v1/stage-automations/{second['id']}", json={"name": "A"}, headers=adm).status_code == 409
    assert client.patch("/api/v1/stage-automations/999", json={"enabled": True}, headers=adm).status_code == 404
    assert client.patch(f"/api/v1/stage-automations/{first['id']}", json={}, headers=adm).json()["error"] == "no_fields"
    assert client.patch(f"/api/v1/stage-automations/{first['id']}", json={"enabled": None}, headers=adm).status_code == 422


# ---- tag definitions ----

def test_tag_define_list_update(client, adm):
    created = client.post("/api/v1/tags", json={"tag": " Clinic ", "description": "Clinics", "color": None}, headers=adm)
    assert created.status_code == 201 and created.json()["tag"]["tag"] == "clinic"
    assert created.json()["tag"]["description"] == "Clinics"
    again = client.post("/api/v1/tags", json={"tag": "clinic", "description": "ignored"}, headers=adm)
    assert again.status_code == 200 and again.json()["tag"]["description"] == "Clinics"

    listed = client.get("/api/v1/tags", headers=adm).json()
    assert [t["tag"] for t in listed["tags"]] == ["clinic"] and listed["colors"]
    color = listed["colors"][0]
    updated = client.patch("/api/v1/tags/clinic", json={"color": color, "description": "New"}, headers=adm)
    assert updated.status_code == 200 and updated.json()["tag"]["color"] == color and updated.json()["tag"]["description"] == "New"
    only_color = client.patch("/api/v1/tags/clinic", json={"color": None}, headers=adm)
    assert only_color.json()["tag"]["color"] is None and only_color.json()["tag"]["description"] == "New"

    assert client.patch("/api/v1/tags/clinic", json={"color": "chartreuse"}, headers=adm).json()["error"] == "invalid_color"
    assert client.patch("/api/v1/tags/missing", json={"description": "x"}, headers=adm).status_code == 404
    assert client.patch("/api/v1/tags/clinic", json={}, headers=adm).json()["error"] == "no_fields"
    assert client.post("/api/v1/tags", json={"tag": "Bad Tag!"}, headers=adm).json()["error"] == "invalid_tag"
    assert client.post("/api/v1/tags", json={"tag": "x", "color": "chartreuse"}, headers=adm).json()["error"] == "invalid_color"


def _tagged_deal(*tags):
    sid = create_service("Audit", "audit")
    return create_deal(create_partner("Acme"), sid, tags=list(tags))


def test_tag_rename_merge_and_delete(client, adm):
    deal_id = _tagged_deal("old", "other")
    renamed = client.post("/api/v1/tags/old/rename", json={"new_tag": "new"}, headers=adm)
    assert renamed.status_code == 200 and renamed.json()["tag"]["tag"] == "new" and renamed.json()["merged"] is False
    assert sorted(tags_for_deal(deal_id)) == ["new", "other"]

    clash = client.post("/api/v1/tags/new/rename", json={"new_tag": "other"}, headers=adm)
    assert clash.status_code == 409 and clash.json()["error"] == "exists"
    assert sorted(tags_for_deal(deal_id)) == ["new", "other"]
    merged = client.post("/api/v1/tags/new/rename", json={"new_tag": "other", "merge": True}, headers=adm)
    assert merged.status_code == 200 and merged.json()["merged"] is True
    assert tags_for_deal(deal_id) == ["other"]

    assert client.post("/api/v1/tags/ghost/rename", json={"new_tag": "x"}, headers=adm).status_code == 404
    assert client.post("/api/v1/tags/other/rename", json={"new_tag": "Bad Tag!"}, headers=adm).json()["error"] == "invalid_tag"

    deleted = client.delete("/api/v1/tags/other", headers=adm)
    assert deleted.status_code == 200 and deleted.json()["deleted"] == {"deals": 1} and deleted.json()["tag"] == "other"
    assert tags_for_deal(deal_id) == []
    assert "other" not in {t["tag"] for t in list_tag_definitions()}
    assert client.delete("/api/v1/tags/other", headers=adm).status_code == 404


def test_campaign_tags_cannot_be_renamed_or_deleted(client, adm):
    deal_id = _tagged_deal("campaign:spring-2026", "plain")
    for body in ({"new_tag": "other"}, {"new_tag": "other", "merge": True}):
        resp = client.post("/api/v1/tags/campaign:spring-2026/rename", json=body, headers=adm)
        assert resp.status_code == 409 and resp.json()["error"] == "campaign_tag"
    for variant in ("CAMPAIGN:spring-2026", "%20Campaign:Spring-2026%20"):
        assert client.post(f"/api/v1/tags/{variant}/rename", json={"new_tag": "x"}, headers=adm).status_code == 409
        assert client.delete(f"/api/v1/tags/{variant}", headers=adm).status_code == 409
    merge_in = client.post("/api/v1/tags/plain/rename", json={"new_tag": " CAMPAIGN:x ", "merge": True}, headers=adm)
    assert merge_in.status_code == 409
    to_campaign = client.post("/api/v1/tags/plain/rename", json={"new_tag": "campaign:x"}, headers=adm)
    assert to_campaign.status_code == 409 and to_campaign.json()["error"] == "campaign_tag"
    gone = client.delete("/api/v1/tags/campaign:spring-2026", headers=adm)
    assert gone.status_code == 409 and gone.json()["error"] == "campaign_tag"
    assert "campaign:spring-2026" in tags_for_deal(deal_id)
    assert client.patch("/api/v1/tags/campaign:spring-2026", json={"description": "Spring"}, headers=adm).status_code == 200


def test_openapi_lists_config_routes(client):
    paths = client.get("/openapi.json").json()["paths"]
    for path in ("/api/v1/catalog", "/api/v1/services", "/api/v1/offers", "/api/v1/lost-reasons",
                 "/api/v1/icp-criteria", "/api/v1/stage-automations", "/api/v1/tags", "/api/v1/tags/{tag}/rename"):
        assert path in paths
    assert "ServiceCreate" in client.get("/openapi.json").json()["components"]["schemas"]
    assert deal_tags  # imported for the service-level assertions above


def test_catalog_has_the_list_catalog_fields(client, adm, monkeypatch):
    monkeypatch.setenv("DELEGATED_TASK_OWNERS", "alice,bob")
    body = client.get("/api/v1/catalog", headers=adm).json()
    for key in ("call_outcomes", "activity_types", "delegated_task_statuses", "tag_fields", "icp_fields"):
        assert body[key], key
    assert "system" not in body["activity_types"] and "delegated_task_default_owner" in body
    assert body["delegated_task_owners"] == ["alice", "bob"]
    assert body["metric_field"] == "company_metric"
    schema = client.get("/openapi.json").json()["components"]["schemas"]["CatalogOut"]["properties"]
    assert "call_outcomes" in schema and "icp_operators" in schema


def test_offers_take_service_slug(client, adm):
    sid = create_service("Audit", "audit")
    other = create_service("Other", "other")
    made = client.post("/api/v1/offers", json={"name": "O", "service_slug": "AUDIT"}, headers=adm)
    assert made.status_code == 201 and made.json()["offer"]["service_id"] == sid
    both = client.post("/api/v1/offers", json={"name": "O", "service_slug": "audit", "service_id": sid}, headers=adm)
    assert both.status_code == 200
    bad = client.post("/api/v1/offers", json={"name": "P", "service_slug": "nope"}, headers=adm)
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_service"
    clash = client.post("/api/v1/offers", json={"name": "P", "service_slug": "audit", "service_id": other}, headers=adm)
    assert clash.status_code == 422
    oid = made.json()["offer"]["id"]
    moved = client.patch(f"/api/v1/offers/{oid}", json={"service_slug": "other"}, headers=adm)
    assert moved.json()["offer"]["service_id"] == other
    assert client.patch(f"/api/v1/offers/{oid}", json={"service_slug": "nope"}, headers=adm).status_code == 422


def test_offer_create_dedups_on_the_stored_name(client, adm):
    first = client.post("/api/v1/offers", json={"name": "Ctl"}, headers=adm)
    again = client.post("/api/v1/offers", json={"name": "Ctl\u0000"}, headers=adm)
    assert first.status_code == 201 and again.status_code == 200
    assert again.json()["status"] == "existing" and again.json()["offer"]["id"] == first.json()["offer"]["id"]


def test_action_fields_that_do_not_apply_are_422(client, adm):
    stage = list_stages()[0]["key"]
    sid = create_service("Audit", "audit")
    base = {"name": "A", "stage_key": stage}
    for action in (_task_action(service_ids=[sid]), {"type": "spawn_child_deals", "service_ids": [sid], "title": "x"}):
        resp = client.post("/api/v1/stage-automations", json={**base, "actions": [action]}, headers=adm)
        assert resp.status_code == 422 and resp.json()["error"] == "field_not_applicable"
    ok = client.post("/api/v1/stage-automations", json={**base, "actions": [_task_action()]}, headers=adm).json()["automation"]
    patched = client.patch(f"/api/v1/stage-automations/{ok['id']}", json={"actions": [_task_action(service_slugs=["audit"])]}, headers=adm)
    assert patched.status_code == 422 and patched.json()["error"] == "field_not_applicable"


def test_blank_service_slug_does_not_clear_the_offer_service(client, adm):
    sid = create_service("Audit", "audit")
    oid = client.post("/api/v1/offers", json={"name": "O", "service_id": sid}, headers=adm).json()["offer"]["id"]
    resp = client.patch(f"/api/v1/offers/{oid}", json={"service_slug": "   ", "price": 5}, headers=adm)
    assert resp.status_code == 200 and resp.json()["offer"]["service_id"] == sid
    only = client.patch(f"/api/v1/offers/{oid}", json={"service_slug": "  "}, headers=adm)
    assert only.status_code == 422 and only.json()["error"] == "no_fields"
    assert client.get("/api/v1/offers", headers=adm).json()["offers"][0]["service_id"] == sid


def test_null_inapplicable_action_field_is_accepted(client, adm):
    stage = list_stages()[0]["key"]
    action = _task_action(service_ids=None, service_slugs=None)
    resp = client.post("/api/v1/stage-automations", json={"name": "A", "stage_key": stage, "actions": [action]}, headers=adm)
    assert resp.status_code == 201


def test_response_bodies_declare_every_key(client, adm, monkeypatch):
    monkeypatch.setenv("DELEGATED_TASK_OWNERS", "alice")
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    for url, name in (("/api/v1/catalog", "CatalogOut"), ("/api/v1/icp-criteria", "IcpCriterionList")):
        assert set(client.get(url, headers=adm).json()) == set(schemas[name]["properties"]), url
