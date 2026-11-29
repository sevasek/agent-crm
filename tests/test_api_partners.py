import pytest

from app.services import api_keys
from app.services.activities import log_activity
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal
from app.services.partner_metrics import record_snapshot
from app.services.partner_tags import tags_for_partner
from app.services.partners import create_partner, get_partner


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


# ---- auth ----

def test_scopes_gate_partner_routes(client, keys, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    pid = create_partner("Jane")
    assert client.get("/api/v1/partners").status_code == 401
    assert client.get("/api/v1/partners", headers={"X-API-Key": "legacy"}).status_code == 401
    assert client.get("/api/v1/partners", headers=keys["read"]).status_code == 200
    assert client.get(f"/api/v1/partners/{pid}", headers=keys["read"]).status_code == 200
    for method, url, body in (
        ("post", "/api/v1/partners", {"name": "X"}),
        ("patch", f"/api/v1/partners/{pid}", {"title": "X"}),
        ("patch", f"/api/v1/partners/{pid}/tags", {"add_tags": ["a"]}),
        ("delete", f"/api/v1/partners/{pid}", None),
    ):
        kwargs = {"json": body} if body else {}
        denied = getattr(client, method)(url, headers=keys["read"], **kwargs)
        assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
        assert getattr(client, method)(url, headers={"X-API-Key": "legacy"}, **kwargs).status_code == 401
    assert client.post("/api/v1/partners", json={"name": "X"}, headers=keys["write"]).status_code == 201


def test_query_string_key_is_ignored(client, keys):
    key = keys["read"]["X-API-Key"]
    assert client.get(f"/api/v1/partners?api_key={key}").status_code == 401


def test_content_type_and_size_cap_apply_before_parsing(client, rw):
    resp = client.post("/api/v1/partners", content=b"name=x", headers={**rw, "Content-Type": "text/plain"})
    assert resp.status_code == 415 and resp.json() == {"error": "unsupported_media_type"}
    big = b'{"name": "' + b"a" * (1024 * 1024) + b'"}'
    resp = client.post("/api/v1/partners", content=big, headers={**rw, "Content-Type": "application/json"})
    assert resp.status_code == 413 and resp.json() == {"error": "payload_too_large"}


def test_invalid_json_and_unknown_fields_are_422_in_api_shape(client, rw):
    bad = client.post("/api/v1/partners", content=b"{nope", headers={**rw, "Content-Type": "application/json"})
    assert bad.status_code == 422 and bad.json() == {"error": "invalid_json"}
    unknown = client.post("/api/v1/partners", json={"name": "X", "nmae": "typo"}, headers=rw)
    assert unknown.status_code == 422 and unknown.json()["error"] == "validation_error"
    assert client.post("/api/v1/partners", json={}, headers=rw).status_code == 422
    assert client.get("/api/v1/partners?limit=0", headers=rw).status_code == 422


def test_openapi_documents_request_bodies(client):
    spec = client.get("/openapi.json").json()
    assert "PartnerCreate" in spec["components"]["schemas"]
    assert "post" in spec["paths"]["/api/v1/partners"]


# ---- search / get ----

def test_search_and_get_partner(client, rw):
    pid = create_partner("Jane Doe", email="jane@acme.example", phone="+61400000000")
    listed = client.get("/api/v1/partners?q=jane", headers=rw).json()
    assert [p["id"] for p in listed["partners"]] == [pid]
    assert listed["has_more"] is False
    got = client.get(f"/api/v1/partners/{pid}", headers=rw).json()["partner"]
    assert got["email"] == "jane@acme.example"
    assert got["deals"] == [] and got["is_customer"] is False


def test_search_pagination_has_more(client, rw):
    for i in range(3):
        create_partner(f"Person {i}")
    page = client.get("/api/v1/partners?limit=2", headers=rw).json()
    assert len(page["partners"]) == 2 and page["has_more"] is True
    rest = client.get("/api/v1/partners?limit=2&offset=2", headers=rw).json()
    assert len(rest["partners"]) == 1 and rest["has_more"] is False


def test_search_finds_nested_people_with_company(client, rw):
    company = create_partner("Acme Pty", is_company=True)
    pid = create_partner("Sam Smith", parent_id=company)
    found = client.get("/api/v1/partners?q=sam", headers=rw).json()["partners"][0]
    assert found["id"] == pid and found["company"]["id"] == company


def test_get_partner_includes_deals_metrics_and_recent_activity(client, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Jane", is_company=True)
    create_deal(pid, service_id)
    record_snapshot(pid, "score", "test", numeric_value=7)
    got = client.get(f"/api/v1/partners/{pid}?activity_limit=1", headers=rw).json()["partner"]
    assert len(got["deals"]) == 1
    assert got["latest_metrics"][0]["metric_key"] == "score"
    assert len(got["activities"]) == 1


def test_get_missing_partner_is_404(client, rw):
    resp = client.get("/api/v1/partners/999", headers=rw)
    assert resp.status_code == 404 and resp.json() == {"error": "not_found"}


# ---- create / update ----

def test_create_partner_and_existing_email(client, rw):
    created = client.post("/api/v1/partners", json={"name": "Jane", "email": "jane@example.com"}, headers=rw)
    assert created.status_code == 201
    assert created.json()["status"] == "created"
    again = client.post("/api/v1/partners", json={"name": "Other", "email": "jane@example.com"}, headers=rw)
    assert again.status_code == 200
    assert again.json()["status"] == "existing" and again.json()["partner"]["name"] == "Jane"


def test_create_partner_rejects_blank_name_and_bad_parent(client, rw):
    person = create_partner("Not a company")
    assert client.post("/api/v1/partners", json={"name": "  "}, headers=rw).json()["error"] == "name_required"
    for parent in (999, person):
        resp = client.post("/api/v1/partners", json={"name": "X", "parent_id": parent}, headers=rw)
        assert resp.status_code == 422 and resp.json()["error"] == "invalid_parent_id"


def test_update_partner_fill_empty_only_by_default(client, rw):
    pid = create_partner("Jane", email="jane@example.com", title="Director")
    url = f"/api/v1/partners/{pid}"
    unchanged = client.patch(url, json={"title": "CEO"}, headers=rw)
    assert unchanged.status_code == 200 and "status" not in unchanged.json()
    assert get_partner(pid)["title"] == "Director"

    assert client.patch(url, json={"phone": "0400111222"}, headers=rw).status_code == 200
    assert get_partner(pid)["phone"] == "0400111222" and get_partner(pid)["title"] == "Director"

    over = client.patch(url, json={"title": "CEO", "fill_empty_only": False}, headers=rw).json()
    assert over["partner"]["title"] == "CEO"


@pytest.mark.parametrize("body", [
    {"name": None, "fill_empty_only": False},
    {"is_company": None, "fill_empty_only": False},
    {"fill_empty_only": None, "title": "x"},
])
def test_update_partner_rejects_null_on_required_fields(client, rw, body):
    pid = create_partner("Jane")
    resp = client.patch(f"/api/v1/partners/{pid}", json=body, headers=rw)
    assert resp.status_code == 422 and resp.json()["error"] == "validation_error"
    assert get_partner(pid)["name"] == "Jane"


def test_update_partner_rejects_blank_name_and_null_clears_others(client, rw):
    pid = create_partner("Jane", title="Director")
    url = f"/api/v1/partners/{pid}"
    blank = client.patch(url, json={"name": "  ", "fill_empty_only": False}, headers=rw)
    assert blank.status_code == 422 and blank.json()["error"] == "name_required"
    assert client.patch(url, json={"title": None, "fill_empty_only": False}, headers=rw).status_code == 200
    assert get_partner(pid)["title"] is None


def test_update_partner_errors(client, rw):
    pid = create_partner("Jane", is_company=True)
    assert client.patch(f"/api/v1/partners/{pid}", json={}, headers=rw).json()["error"] == "no_fields"
    assert client.patch("/api/v1/partners/999", json={"title": "x"}, headers=rw).status_code == 404
    own = client.patch(f"/api/v1/partners/{pid}", json={"parent_id": pid}, headers=rw)
    assert own.status_code == 422


# ---- tags ----

def test_partner_tags_replace_add_remove_and_filter(client, rw):
    pid = create_partner("Jane")
    other = create_partner("Bob")
    url = f"/api/v1/partners/{pid}/tags"
    assert client.patch(url, json={"tags": ["Google-Ads", "vip"]}, headers=rw).json() == {"tags": ["google-ads", "vip"]}
    assert client.patch(url, json={"add_tags": ["new"], "remove_tags": ["vip"]}, headers=rw).json()["tags"] == ["google-ads", "new"]
    assert client.get(url, headers=rw).json()["tags"] == ["google-ads", "new"]
    assert tags_for_partner(other) == []
    found = client.get("/api/v1/partners?tag=google-ads&tag=new", headers=rw).json()["partners"]
    assert [p["id"] for p in found] == [pid]
    assert client.get("/api/v1/partners?tag=google-ads&tag=missing", headers=rw).json()["partners"] == []


def test_partner_tags_errors(client, rw):
    pid = create_partner("Jane")
    url = f"/api/v1/partners/{pid}/tags"
    assert client.patch(url, json={}, headers=rw).json()["error"] == "tags_required"
    assert client.patch(url, json={"tags": ["bad tag!"]}, headers=rw).json()["error"] == "invalid_tag"
    assert client.get("/api/v1/partners?tag=bad%20tag!", headers=rw).status_code == 422
    assert client.patch("/api/v1/partners/999/tags", json={"tags": ["a"]}, headers=rw).status_code == 404
    assert client.get("/api/v1/partners/999/tags", headers=rw).status_code == 404


# ---- delete ----

def _count(db, table, where="1=1", params=()):
    with db.get_db() as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", params).fetchone()[0]


def test_delete_bare_partner(client, db, rw):
    pid = create_partner("Junk")
    resp = client.delete(f"/api/v1/partners/{pid}", headers=rw)
    assert resp.status_code == 200
    assert resp.json() == {"deleted": {"id": pid}, "merge_sources_unlinked": [], "merge_targets": []}
    assert get_partner(pid) is None
    assert client.delete(f"/api/v1/partners/{pid}", headers=rw).status_code == 404


def test_delete_partner_with_linked_records_needs_cascade(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Jane", email="jane@example.com")
    create_deal(pid, service_id)
    resp = client.delete(f"/api/v1/partners/{pid}", headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "has_dependents"
    assert resp.json()["blocking"]["deals"] == 1
    assert get_partner(pid) is not None
    assert _count(db, "deals", "partner_id = ?", (pid,)) == 1
    assert _count(db, "activities", "partner_id = ?", (pid,)) >= 1


def test_delete_company_with_people_is_refused_even_with_cascade(client, db, rw):
    company = create_partner("Acme", is_company=True)
    person = create_partner("Sam", parent_id=company)
    resp = client.delete(f"/api/v1/partners/{company}?cascade=true", headers=rw)
    assert resp.status_code == 409 and resp.json() == {"error": "has_people", "blocking": {"people": 1}}
    assert get_partner(person) is not None and get_partner(company) is not None
    assert client.delete(f"/api/v1/partners/{person}", headers=rw).status_code == 200
    assert client.delete(f"/api/v1/partners/{company}", headers=rw).status_code == 200


def test_cascade_leaves_no_trace_of_the_partner(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    keep = create_partner("Keeper")
    keep_deal = create_deal(keep, service_id)
    pid = create_partner("Erase Me", email="erase@example.com")
    deal_id = create_deal(pid, service_id)
    child_id = create_deal(pid, service_id, parent_deal_id=deal_id)
    log_activity(pid, "note", "personal note", deal_id=deal_id)
    log_activity(pid, "note", "partner-level note")
    record_snapshot(pid, "score", "test", numeric_value=1)
    client.patch(f"/api/v1/partners/{pid}/tags", json={"tags": ["x"]}, headers=rw)
    client.patch(f"/api/v1/deals/{deal_id}", json={"tags": ["y"]}, headers=rw)
    with db.get_db() as conn:
        conn.execute(
            "INSERT INTO delegated_tasks (deal_id, partner_id, title) VALUES (?, ?, 't')", (deal_id, pid))
        conn.commit()

    assert client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw).status_code == 200

    assert _count(db, "partners", "id = ?", (pid,)) == 0
    assert _count(db, "deals", "id IN (?, ?)", (deal_id, child_id)) == 0
    for table in ("activities", "delegated_tasks"):
        assert _count(db, table, "partner_id = ? OR deal_id IN (?, ?)", (pid, deal_id, child_id)) == 0
    assert _count(db, "deal_tags", "deal_id IN (?, ?)", (deal_id, child_id)) == 0
    assert _count(db, "partner_tags", "partner_id = ?", (pid,)) == 0
    assert _count(db, "partner_metric_snapshots", "partner_id = ?", (pid,)) == 0
    # Other partners are untouched.
    assert get_partner(keep) is not None
    assert _count(db, "deals", "id = ?", (keep_deal,)) == 1


def _merge_into(db, source_id, target_id):
    with db.get_db() as conn:
        conn.execute("UPDATE deals SET merged_into_id = ?, active = 0 WHERE id = ?", (target_id, source_id))
        conn.commit()


def test_cascade_keeps_other_partners_merged_deals_and_reports_them(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Jane")
    deal_id = create_deal(pid, service_id)
    other = create_partner("Duplicate")
    dup_id = create_deal(other, service_id)
    _merge_into(db, dup_id, deal_id)
    refused = client.delete(f"/api/v1/partners/{pid}", headers=rw)
    assert refused.status_code == 409 and refused.json()["blocking"]["merge_sources_unlinked"] == 1

    resp = client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw)
    assert resp.status_code == 200
    assert resp.json()["merge_sources_unlinked"] == [dup_id] and resp.json()["merge_targets"] == []
    assert _count(db, "deals", "id = ?", (deal_id,)) == 0
    assert _count(db, "deals", "id = ? AND merged_into_id IS NULL", (dup_id,)) == 1
    assert get_partner(other) is not None


def test_cascade_reports_records_that_hold_copied_contact_fields(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Erase Me")
    source = create_deal(pid, service_id)
    other = create_partner("Other")
    target = create_deal(other, service_id)
    with db.get_db() as conn:  # what merge_leads does: the target's empty fields are filled from the source
        conn.execute("UPDATE deals SET email = 'erase@example.com', phone = '0400' WHERE id = ?", (target,))
        conn.commit()
    _merge_into(db, source, target)

    resp = client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw)
    assert resp.status_code == 200 and resp.json()["merge_targets"] == [target]
    assert _count(db, "deals", "id = ?", (source,)) == 0
    # The copy is still there for the operator to erase by id.
    assert _count(db, "deals", "id = ? AND email = 'erase@example.com'", (target,)) == 1


def test_cascade_removes_the_partners_own_merged_duplicates(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Jane")
    deal_id = create_deal(pid, service_id)
    dup_id = create_deal(pid, create_service("Training", "training"))
    _merge_into(db, dup_id, deal_id)
    assert client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw).status_code == 200
    assert _count(db, "deals", "id IN (?, ?)", (deal_id, dup_id)) == 0
