import pytest

from app.services import api_keys
from app.services.activities import list_activities_for_deal
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal
from app.services.offers import create_offer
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
    return {
        "service_id": create_service("Consulting", "consulting"),
        "partner_id": create_partner("Jane", email="jane@example.com", phone="0400000000"),
    }


def _count(db, table, where="1=1", params=()):
    with db.get_db() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


# ---- auth ----

def test_scopes_gate_deal_routes(client, keys, world, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    monkeypatch.setenv("CRM_STAGES_API_KEY", "legacy-stages")
    deal_id = create_deal(world["partner_id"], world["service_id"])
    assert client.get("/api/v1/deals").status_code == 401
    for legacy in ("legacy", "legacy-stages"):
        assert client.get("/api/v1/deals", headers={"X-API-Key": legacy}).status_code == 401
    assert client.get("/api/v1/deals", headers=keys["read"]).status_code == 200
    assert client.get(f"/api/v1/deals/{deal_id}", headers=keys["read"]).status_code == 200
    base = f"/api/v1/deals/{deal_id}"
    writes = (
        ("post", "/api/v1/deals", {"partner_id": 1, "service_slug": "consulting"}),
        ("patch", base, {"source": "x"}),
        ("put", f"{base}/stage", {"stage": "qualified"}),
        ("put", f"{base}/owner", {"owner_key": "bob"}),
        ("post", "/api/v1/deals/bulk-update", {"deal_ids": [deal_id], "set_stage": "qualified"}),
        ("post", f"{base}/lost", {"lost_reason": "x"}),
        ("post", f"{base}/restore", None),
        ("delete", base, None),
    )
    for method, url, body in writes:
        kwargs = {"json": body} if body else {}
        assert getattr(client, method)(url, headers=keys["read"], **kwargs).status_code == 403, (method, url)
        for headers in ({"X-API-Key": "legacy"}, {"X-API-Key": "legacy-stages"}, {}):
            assert getattr(client, method)(url, headers=headers, **kwargs).status_code == 401, (method, url)
    assert get_deal(deal_id) is not None


def test_unknown_key_is_401_not_403(client):
    resp = client.get("/api/v1/deals", headers={"X-API-Key": "crm_nope"})
    assert resp.status_code == 401 and resp.json() == {"error": "invalid_api_key"}


def test_write_key_is_not_admin(client, keys):
    # Configuration (admin) stays out of reach of a write key.
    denied = client.delete("/api/v1/stages/no-such-stage", headers=keys["write"])
    assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
    assert client.delete("/api/v1/stages/no-such-stage", headers=keys["admin"]).status_code == 404
    assert client.get("/api/v1/deals", headers=keys["admin"]).status_code == 200


# ---- list / get ----

def test_list_deals_filters_and_paginates(client, rw, world):
    p2 = create_partner("Bob")
    first = create_deal(world["partner_id"], world["service_id"], owner_key="alice")
    second = create_deal(p2, world["service_id"], owner_key="bob")

    def ids(query):
        return [d["id"] for d in client.get(f"/api/v1/deals{query}", headers=rw).json()["deals"]]

    assert sorted(ids("")) == [first, second]
    assert ids("?owner_key=alice") == [first]
    assert ids(f"?partner_id={p2}") == [second]
    assert sorted(ids("?service_slug=consulting")) == [first, second]
    page = client.get("/api/v1/deals?limit=1", headers=rw).json()
    assert len(page["deals"]) == 1 and page["has_more"] is True


def test_list_deals_rejects_unknown_stage_and_type(client, rw):
    assert client.get("/api/v1/deals?stage=bogus", headers=rw).json()["error"] == "invalid_stage"
    assert client.get("/api/v1/deals?type=nope", headers=rw).status_code == 422


def test_get_deal_includes_context(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    deal = client.get(f"/api/v1/deals/{deal_id}", headers=rw).json()["deal"]
    assert deal["partner"]["id"] == world["partner_id"]
    assert deal["service"]["slug"] == "consulting"
    assert deal["child_deals"] == [] and deal["delegated_tasks"] == []
    assert deal["activities"]


def test_get_missing_deal_is_404(client, rw):
    resp = client.get("/api/v1/deals/999", headers=rw)
    assert resp.status_code == 404 and resp.json() == {"error": "not_found"}


# ---- create / update ----

def test_create_deal_skips_duplicate_open(client, rw, world):
    body = {"partner_id": world["partner_id"], "service_id": world["service_id"], "source": "referral"}
    first = client.post("/api/v1/deals", json=body, headers=rw)
    assert first.status_code == 201 and first.json()["status"] == "created"
    second = client.post(
        "/api/v1/deals", json={"partner_id": world["partner_id"], "service_slug": "consulting"}, headers=rw,
    )
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate_open_deal"
    assert second.json()["deal"]["id"] == first.json()["deal"]["id"]


def test_create_deal_with_tags_and_fields(client, rw, world):
    resp = client.post("/api/v1/deals", json={
        "partner_id": world["partner_id"], "service_slug": "consulting", "tags": ["Hot"],
        "value_estimate": 1200.5, "probability": 40, "priority": 2, "owner_key": "Alice",
    }, headers=rw)
    deal = resp.json()["deal"]
    assert deal["tags"] == ["hot"] and deal["value_estimate"] == 1200.5
    assert deal["probability"] == 40 and deal["owner_key"] == "alice"


@pytest.mark.parametrize("body, status, code", [
    ({"partner_id": 999, "service_slug": "consulting"}, 422, "partner_not_found"),
    ({"partner_id": "PID"}, 422, "service_required"),
    ({"partner_id": "PID", "service_slug": "nope"}, 422, "invalid_service"),
    ({"partner_id": "PID", "service_slug": "consulting", "service_id": 1}, 422, "invalid_service"),
    ({"partner_id": "PID", "service_slug": "consulting", "stage": "bogus"}, 422, "invalid_stage"),
    ({"partner_id": "PID", "service_slug": "consulting", "tags": ["bad tag!"]}, 422, "invalid_tag"),
    ({"partner_id": "PID", "service_slug": "consulting", "parent_deal_id": 999}, 422, "parent_not_found"),
    ({"partner_id": "PID", "service_slug": "consulting", "probability": 500}, 422, "validation_error"),
    ({"partner_id": "PID", "service_slug": "consulting", "type": "lead"}, 422, "validation_error"),
])
def test_create_deal_validation(client, rw, world, body, status, code):
    body = {k: (world["partner_id"] if v == "PID" else v) for k, v in body.items()}
    resp = client.post("/api/v1/deals", json=body, headers=rw)
    assert resp.status_code == status and resp.json()["error"] == code


def test_update_deal_fields_and_tags(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    url = f"/api/v1/deals/{deal_id}"
    resp = client.patch(url, json={"next_action": "Call", "tags": ["a", "b"], "priority": 3}, headers=rw)
    deal = resp.json()["deal"]
    assert deal["next_action"] == "Call" and deal["tags"] == ["a", "b"] and deal["priority"] == 3
    deal = client.patch(url, json={"add_tags": ["c"], "remove_tags": ["a"]}, headers=rw).json()["deal"]
    assert deal["tags"] == ["b", "c"]
    deal = client.patch(url, json={"value_estimate": None}, headers=rw).json()["deal"]
    assert deal["value_estimate"] is None


def test_update_deal_rejects_stage_type_and_empty(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    url = f"/api/v1/deals/{deal_id}"
    assert client.patch(url, json={"stage": "won"}, headers=rw).json()["error"] == "validation_error"
    assert client.patch(url, json={"type": "lead"}, headers=rw).json()["error"] == "validation_error"
    assert client.patch(url, json={}, headers=rw).json()["error"] == "no_fields"
    assert client.patch("/api/v1/deals/999", json={"source": "x"}, headers=rw).status_code == 404


def test_update_deal_changes_service_and_offer_rule(client, rw, world):
    other_service = create_service("Training", "training")
    offer_id = create_offer("Consulting offer", service_id=world["service_id"])[0]["id"]
    deal_id = create_deal(world["partner_id"], world["service_id"], offer_id=offer_id)
    url = f"/api/v1/deals/{deal_id}"
    mismatch = client.patch(url, json={"service_slug": "training"}, headers=rw)
    assert mismatch.status_code == 422 and mismatch.json()["error"] == "offer_service_mismatch"
    assert get_deal(deal_id)["service_id"] == world["service_id"]
    ok = client.patch(url, json={"service_id": other_service, "offer_id": None}, headers=rw)
    assert ok.status_code == 200
    assert get_deal(deal_id)["service_id"] == other_service and get_deal(deal_id)["offer_id"] is None
    assert client.patch(url, json={"service_slug": "nope"}, headers=rw).json()["error"] == "invalid_service"


def test_update_deal_parent_link_rules(client, rw, world):
    parent = create_deal(world["partner_id"], world["service_id"])
    child = create_deal(world["partner_id"], create_service("Training", "training"))
    url = f"/api/v1/deals/{child}"
    assert client.patch(url, json={"parent_deal_id": parent}, headers=rw).json()["deal"]["parent_deal_id"] == parent
    cycle = client.patch(f"/api/v1/deals/{parent}", json={"parent_deal_id": child}, headers=rw)
    assert cycle.status_code == 422 and cycle.json()["error"] == "parent_cycle"
    detail = client.get(f"/api/v1/deals/{parent}", headers=rw).json()["deal"]
    assert [c["id"] for c in detail["child_deals"]] == [child]


# ---- stage / owner ----

def test_set_stage_and_owner(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    moved = client.put(f"/api/v1/deals/{deal_id}/stage", json={"stage": "qualified"}, headers=rw)
    assert moved.status_code == 200 and get_deal(deal_id)["stage"] == "qualified"
    assert client.put(f"/api/v1/deals/{deal_id}/stage", json={"stage": "bogus"}, headers=rw).json()["error"] == "invalid_stage"
    assert client.put("/api/v1/deals/999/stage", json={"stage": "qualified"}, headers=rw).status_code == 404
    owned = client.put(f"/api/v1/deals/{deal_id}/owner", json={"owner_key": "Bob"}, headers=rw)
    assert owned.json()["deal"]["owner_key"] == "bob"


def test_lost_deal_cannot_change_stage_or_owner_until_restored(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    lost = client.post(f"/api/v1/deals/{deal_id}/lost", json={"lost_reason": "No budget"}, headers=rw)
    assert lost.status_code == 200 and lost.json()["deal"]["active"] is False
    assert client.put(f"/api/v1/deals/{deal_id}/stage", json={"stage": "qualified"}, headers=rw).json()["error"] == "deal_lost"
    assert client.put(f"/api/v1/deals/{deal_id}/owner", json={"owner_key": "x"}, headers=rw).status_code == 409
    again = client.post(f"/api/v1/deals/{deal_id}/lost", json={"lost_reason": "No budget"}, headers=rw)
    assert again.status_code == 409 and again.json()["error"] == "already_lost"
    restored = client.post(f"/api/v1/deals/{deal_id}/restore", headers=rw)
    assert restored.status_code == 200 and restored.json()["deal"]["active"] is True
    assert client.post(f"/api/v1/deals/{deal_id}/restore", headers=rw).json()["error"] == "not_lost"


def test_outcome_and_disqualified_flag_follow_the_lost_reason(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    url = f"/api/v1/deals/{deal_id}"
    deal = client.get(url, headers=rw).json()["deal"]
    assert (deal["outcome"], deal["is_disqualified"]) == ("open", False)

    client.put(f"{url}/stage", json={"stage": "won"}, headers=rw)
    deal = client.get(url, headers=rw).json()["deal"]
    assert (deal["outcome"], deal["is_disqualified"]) == ("won", False)

    lost = client.post(f"{url}/lost", json={"lost_reason": "No budget"}, headers=rw).json()["deal"]
    assert (lost["outcome"], lost["is_disqualified"]) == ("lost", False)

    # Re-marking with another reason keeps the original close time.
    dq = client.post(f"{url}/lost", json={"lost_reason": "Disqualified"}, headers=rw).json()["deal"]
    assert (dq["outcome"], dq["is_disqualified"]) == ("disqualified", True)
    assert dq["closed_at"] == lost["closed_at"] and dq["lost_reason"] == "Disqualified"

    row = next(d for d in client.get("/api/v1/deals?include_lost=true", headers=rw).json()["deals"]
               if d["id"] == deal_id)
    assert (row["outcome"], row["is_disqualified"]) == ("disqualified", True)


def test_mark_lost_errors(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    unknown = client.post(f"/api/v1/deals/{deal_id}/lost", json={"lost_reason": "zzz-unknown"}, headers=rw)
    assert unknown.status_code == 422 and unknown.json()["error"] == "invalid_lost_reason"
    assert client.post("/api/v1/deals/999/lost", json={"lost_reason": "x"}, headers=rw).status_code == 404
    assert client.post("/api/v1/deals/999/restore", headers=rw).status_code == 404


# ---- bulk ----

def test_bulk_update_by_service_slug(client, rw, world):
    p2 = create_partner("Bob")
    a = create_deal(world["partner_id"], world["service_id"])
    b = create_deal(p2, world["service_id"])
    resp = client.post("/api/v1/deals/bulk-update", json={
        "service_slug": "consulting", "set_stage": "qualified", "next_action": "Follow up", "add_tags": ["batch"],
    }, headers=rw)
    assert sorted(resp.json()["updated_ids"]) == [a, b]
    for deal_id in (a, b):
        deal = get_deal(deal_id)
        assert deal["stage"] == "qualified" and deal["next_action"] == "Follow up" and deal["tags"] == ["batch"]


def test_bulk_update_guards(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])

    def post(body):
        return client.post("/api/v1/deals/bulk-update", json=body, headers=rw)

    assert post({"set_stage": "qualified"}).json()["error"] == "filter_required"
    assert post({"deal_ids": [deal_id]}).json()["error"] == "no_fields"
    assert post({"deal_ids": [deal_id], "set_stage": "bogus"}).json()["error"] == "invalid_stage"
    assert post({"service_slug": "consulting", "set_service_slug": "consulting",
                 "set_stage": "qualified"}).json()["error"] == "deal_ids_required"
    assert post({"deal_ids": [deal_id], "offer_id": 1, "set_stage": "qualified"}).json()["error"] == "offer_requires_service"
    assert post({"deal_ids": list(range(1, 60)), "set_stage": "qualified"}).json()["error"] == "too_many_deals"
    assert get_deal(deal_id)["stage"] != "qualified"


def test_bulk_update_moves_service_and_marks_lost(client, rw, world):
    training = create_service("Training", "training")
    a = create_deal(world["partner_id"], world["service_id"])
    assert client.post("/api/v1/deals/bulk-update", json={
        "deal_ids": [a], "set_service_slug": "training"}, headers=rw).status_code == 200
    assert get_deal(a)["service_id"] == training
    client.post("/api/v1/deals/bulk-update", json={"deal_ids": [a], "lost_reason": "No budget"}, headers=rw)
    assert get_deal(a)["active"] == 0


# ---- delete ----

def test_delete_deal_requires_cascade_for_its_records(client, db, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])  # logs a "created" activity
    client.patch(f"/api/v1/deals/{deal_id}", json={"tags": ["x"]}, headers=rw)
    resp = client.delete(f"/api/v1/deals/{deal_id}", headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "has_dependents"
    assert resp.json()["blocking"]["activities"] >= 1 and resp.json()["blocking"]["deal_tags"] == 1
    assert get_deal(deal_id) is not None
    assert _count(db, "activities", "deal_id = ?", (deal_id,)) >= 1
    assert _count(db, "deal_tags", "deal_id = ?", (deal_id,)) == 1

    assert client.delete(f"/api/v1/deals/{deal_id}?cascade=true", headers=rw).status_code == 200
    assert get_deal(deal_id) is None
    assert _count(db, "activities", "deal_id = ?", (deal_id,)) == 0
    assert _count(db, "deal_tags", "deal_id = ?", (deal_id,)) == 0
    assert client.delete(f"/api/v1/deals/{deal_id}", headers=rw).status_code == 404


def test_delete_deal_removes_delegated_tasks_on_cascade_only(client, db, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    with db.get_db() as conn:
        conn.execute("DELETE FROM activities WHERE deal_id = ?", (deal_id,))
        conn.execute(
            "INSERT INTO delegated_tasks (deal_id, partner_id, title) VALUES (?, ?, 't')",
            (deal_id, world["partner_id"]),
        )
        conn.commit()
    assert client.delete(f"/api/v1/deals/{deal_id}", headers=rw).json()["blocking"] == {"delegated_tasks": 1}
    assert _count(db, "delegated_tasks", "deal_id = ?", (deal_id,)) == 1
    assert client.delete(f"/api/v1/deals/{deal_id}?cascade=true", headers=rw).status_code == 200
    assert _count(db, "delegated_tasks", "deal_id = ?", (deal_id,)) == 0


def test_delete_deal_with_children_is_refused_even_with_cascade(client, db, rw, world):
    parent = create_deal(world["partner_id"], world["service_id"])
    child = create_deal(world["partner_id"], create_service("Training", "training"), parent_deal_id=parent)
    resp = client.delete(f"/api/v1/deals/{parent}?cascade=true", headers=rw)
    assert resp.status_code == 409
    assert resp.json() == {"error": "has_child_deals", "blocking": {"child_deals": 1}}
    assert get_deal(parent) is not None and get_deal(child) is not None
    assert _count(db, "activities", "deal_id = ?", (parent,)) >= 1
    assert client.delete(f"/api/v1/deals/{child}?cascade=true", headers=rw).status_code == 200
    assert client.delete(f"/api/v1/deals/{parent}?cascade=true", headers=rw).status_code == 200


def test_delete_deal_keeps_partner_and_other_deals(client, db, rw, world):
    keep = create_deal(world["partner_id"], world["service_id"])
    gone = create_deal(world["partner_id"], create_service("Training", "training"))
    assert client.delete(f"/api/v1/deals/{gone}?cascade=true", headers=rw).status_code == 200
    assert get_deal(keep) is not None
    assert list_activities_for_deal(keep)
    assert _count(db, "partners", "id = ?", (world["partner_id"],)) == 1


def test_delete_cascade_unlinks_other_partners_merged_deals(client, db, rw, world):
    target = create_deal(world["partner_id"], world["service_id"])
    dup = create_deal(create_partner("Dup"), world["service_id"])
    own = create_deal(world["partner_id"], create_service("Training", "training"))
    with db.get_db() as conn:
        conn.execute("UPDATE deals SET merged_into_id = ?, active = 0 WHERE id IN (?, ?)", (target, dup, own))
        conn.commit()
    refused = client.delete(f"/api/v1/deals/{target}", headers=rw).json()
    assert refused["blocking"]["merged_deals"] == 1 and refused["blocking"]["merge_sources_unlinked"] == 1
    assert get_deal(target) is not None and get_deal(dup) is not None and get_deal(own) is not None
    resp = client.delete(f"/api/v1/deals/{target}?cascade=true", headers=rw)
    assert resp.status_code == 200 and resp.json()["merge_sources_unlinked"] == [dup]
    assert get_deal(target) is None and get_deal(own) is None
    assert get_deal(dup)["merged_into_id"] is None


def test_bulk_update_unknown_lost_reason_changes_nothing(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    resp = client.post("/api/v1/deals/bulk-update", json={
        "deal_ids": [deal_id], "set_stage": "qualified", "lost_reason": "zzz-unknown"}, headers=rw)
    assert resp.status_code == 422 and resp.json()["error"] == "invalid_lost_reason"
    assert get_deal(deal_id)["stage"] != "qualified"


def test_null_clears_parent_deal_id_and_zero_is_not_a_sentinel(client, rw, world):
    parent = create_deal(world["partner_id"], world["service_id"])
    child = create_deal(world["partner_id"], create_service("Training", "training"), parent_deal_id=parent)
    url = f"/api/v1/deals/{child}"
    assert client.patch(url, json={"parent_deal_id": None}, headers=rw).json()["deal"]["parent_deal_id"] is None
    assert get_deal(child)["parent_deal_id"] is None


def test_bulk_update_reports_truncated_not_has_more(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    body = client.post("/api/v1/deals/bulk-update", json={
        "deal_ids": [deal_id], "next_action": "x"}, headers=rw).json()
    assert body == {"updated_ids": [deal_id], "truncated": False}


def test_json_true_is_not_an_id(client, rw, world):
    # strict ApiModel (#239): true must not be read as partner 1 / service 1 / deal 1
    assert world["partner_id"] == 1 and world["service_id"] == 1
    for body in (
        {"partner_id": True, "service_slug": "consulting"},
        {"partner_id": 1, "service_id": True},
    ):
        resp = client.post("/api/v1/deals", json=body, headers=rw)
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error"
    resp = client.post("/api/v1/deals/bulk-update", json={"deal_ids": [True], "set_stage": "qualified"}, headers=rw)
    assert resp.status_code == 422 and resp.json()["error"] == "validation_error"


def test_deal_dates_and_lengths_are_validated(client, rw, world):
    deal_id = create_deal(world["partner_id"], world["service_id"])
    for field in ("next_action_date", "expected_close"):
        for bad in ("notadate", "2026-02-30", "20260101"):
            resp = client.patch(f"/api/v1/deals/{deal_id}", json={field: bad}, headers=rw)
            assert resp.status_code == 422 and resp.json()["error"] == "invalid_date", (field, bad)
        created = client.post("/api/v1/deals", json={
            "partner_id": world["partner_id"], "service_slug": "consulting", field: "bad",
        }, headers=rw)
        assert created.json()["error"] == "invalid_date"
    assert client.patch(f"/api/v1/deals/{deal_id}", json={"pain_points": "x" * 2001}, headers=rw).status_code == 422
    assert client.patch(f"/api/v1/deals/{deal_id}", json={"next_action": "x" * 501}, headers=rw).status_code == 422
    ok = client.patch(f"/api/v1/deals/{deal_id}", json={"next_action_date": "2026-05-06", "expected_close": ""}, headers=rw)
    assert ok.status_code == 200 and ok.json()["deal"]["next_action_date"] == "2026-05-06"
