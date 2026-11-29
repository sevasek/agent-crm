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


def test_chunked_body_is_capped_and_parsed(client, rw):
    headers = {**rw, "Content-Type": "application/json"}
    ok = client.post("/api/v1/partners", content=iter([b'{"name": ', b'"Chunky"}']), headers=headers)
    assert ok.status_code == 201 and ok.json()["partner"]["name"] == "Chunky"
    huge = client.post("/api/v1/partners", content=iter([b"x" * (1024 * 1024 + 1)]), headers=headers)
    assert huge.status_code == 413


def test_invalid_json_and_unknown_fields_are_422_in_api_shape(client, rw):
    bad = client.post("/api/v1/partners", content=b"{nope", headers={**rw, "Content-Type": "application/json"})
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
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
    unchanged = client.patch(url, json={"title": "CEO"}, headers=rw).json()
    assert unchanged["status"] == "unchanged"
    assert get_partner(pid)["title"] == "Director"

    filled = client.patch(url, json={"phone": "0400111222"}, headers=rw).json()
    assert filled["status"] == "updated"
    assert get_partner(pid)["phone"] == "0400111222" and get_partner(pid)["title"] == "Director"

    over = client.patch(url, json={"title": "CEO", "fill_empty_only": False}, headers=rw).json()
    assert over["partner"]["title"] == "CEO"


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
    assert client.delete(f"/api/v1/partners/{pid}", headers=rw).status_code == 204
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


def test_delete_company_with_people_is_refused_even_with_cascade(client, db, rw):
    company = create_partner("Acme", is_company=True)
    person = create_partner("Sam", parent_id=company)
    resp = client.delete(f"/api/v1/partners/{company}?cascade=true", headers=rw)
    assert resp.status_code == 409 and resp.json() == {"error": "has_people", "blocking": {"people": 1}}
    assert client.delete(f"/api/v1/partners/{person}", headers=rw).status_code == 204
    assert client.delete(f"/api/v1/partners/{company}", headers=rw).status_code == 204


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

    assert client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw).status_code == 204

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


def test_cascade_also_removes_deals_merged_into_the_partners_deals(client, db, rw):
    service_id = create_service("Consulting", "consulting")
    pid = create_partner("Jane")
    deal_id = create_deal(pid, service_id)
    other = create_partner("Duplicate")
    dup_id = create_deal(other, service_id)
    with db.get_db() as conn:
        conn.execute("UPDATE deals SET merged_into_id = ?, active = 0 WHERE id = ?", (deal_id, dup_id))
        conn.commit()
    assert client.delete(f"/api/v1/partners/{pid}?cascade=true", headers=rw).status_code == 204
    assert _count(db, "deals", "id = ?", (dup_id,)) == 0
    assert get_partner(other) is not None
