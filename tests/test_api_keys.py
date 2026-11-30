import json
import pytest

from app.services import api_keys
from app.services.auth import create_user
from app.services.catalog import create_service


def test_create_api_key_returns_plaintext_once_and_stores_only_hash(db):
    row, plaintext = api_keys.create_api_key(1, "importer bot")
    assert plaintext.startswith("crm_")
    assert row["label"] == "importer bot"
    assert row["key_prefix"] == plaintext[:12]
    assert row["key_hash"] != plaintext


def test_verify_api_key_finds_match_and_sets_last_used(db):
    _, plaintext = api_keys.create_api_key(1, "bot")
    assert api_keys.verify_api_key("wrong") is None
    row = api_keys.verify_api_key(plaintext)
    assert row is not None
    assert row["last_used_at"] is not None


def test_list_api_keys_scoped_to_user(db):
    api_keys.create_api_key(1, "user1 key")
    api_keys.create_api_key(2, "user2 key")
    assert [k["label"] for k in api_keys.list_api_keys(1)] == ["user1 key"]
    assert [k["label"] for k in api_keys.list_api_keys(2)] == ["user2 key"]


def test_delete_api_key_scoped_to_owner(db):
    row, _ = api_keys.create_api_key(1, "bot")
    assert api_keys.delete_api_key(2, row["id"]) is False
    assert api_keys.delete_api_key(1, row["id"]) is True
    assert api_keys.list_api_keys(1) == []


def test_blank_label_gets_placeholder(db):
    row, _ = api_keys.create_api_key(1, "   ")
    assert row["label"] == "Unlabeled key"


def test_leads_api_accepts_a_created_key(client, db, monkeypatch):
    monkeypatch.delenv("CRM_API_KEY", raising=False)
    create_service("Consulting", "consulting")
    user_id = create_user("test@example.com", "Test User", "password123")
    _, plaintext = api_keys.create_api_key(user_id, "bot")

    resp = client.post(
        "/api/v1/leads",
        json={"leads": [{"name": "X", "service_slug": "consulting"}]},
        headers={"X-API-Key": plaintext},
    )
    assert resp.status_code == 200


def test_settings_key_does_not_authorize_mcp(client, db, monkeypatch):
    monkeypatch.setenv("CRM_MCP_API_KEY", "mcp-only")
    user_id = create_user("test@example.com", "Test User", "password123")
    _, plaintext = api_keys.create_api_key(user_id, "bot")
    resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
        headers={"X-API-Key": plaintext, "Accept": "application/json"},
    )
    assert resp.status_code == 401


def test_settings_page_requires_login(client):
    resp = client.get("/settings", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/auth/login?next=%2Fsettings"


def test_create_and_revoke_api_key_via_settings_page(logged_in_client):
    page = logged_in_client.get("/settings")
    csrf = page.text.split('name="csrf_token" value="')[1].split('"')[0]

    created = logged_in_client.post(
        "/settings/api-keys/new", data={"label": "importer bot", "csrf_token": csrf},
    )
    assert created.status_code == 200
    assert "importer bot" in created.text
    assert "crm_" in created.text  # plaintext shown once

    key_id = api_keys.list_api_keys(1)[0]["id"]

    deleted = logged_in_client.post(
        f"/settings/api-keys/{key_id}/delete", data={"csrf_token": csrf},
        follow_redirects=False,
    )
    assert deleted.status_code == 303
    listing = logged_in_client.get("/settings")
    assert "importer bot" not in listing.text


def test_new_key_defaults_to_write_and_rejects_unknown_scope(db):
    row, _ = api_keys.create_api_key(1, "bot")
    assert row["scope"] == "write"
    with pytest.raises(ValueError):
        api_keys.create_api_key(1, "bot", "root")


LEAD = {"leads": [{"name": "X", "service_slug": "consulting"}]}


def _scoped_key(scope):
    create_service("Consulting", "consulting")
    user_id = create_user("test@example.com", "Test User", "password123")
    return api_keys.create_api_key(user_id, "bot", scope)


# (method, path, json body)
STAGE_CALLS = [
    ("post", "/api/v1/stages", {"key": "demo", "label": "Demo"}),
    ("patch", "/api/v1/stages/new", {"label": "New!"}),
    ("post", "/api/v1/stages/reorder", {"order": ["new"]}),
    ("delete", "/api/v1/stages/no-such-stage", None),
]


@pytest.mark.parametrize("scope, leads_status, stage_get_status, stage_change_ok", [
    ("read", 403, 200, False),
    ("write", 200, 200, False),
    ("admin", 200, 200, True),
])
def test_key_scope_gates_each_route(
    client, db, monkeypatch, scope, leads_status, stage_get_status, stage_change_ok,
):
    monkeypatch.delenv("CRM_API_KEY", raising=False)
    # Set: a too-low per-user key must be refused, not fall through to this.
    monkeypatch.setenv("CRM_STAGES_API_KEY", "legacy-stages")
    _, plaintext = _scoped_key(scope)
    headers = {"X-API-Key": plaintext}
    assert client.post("/api/v1/leads", json=LEAD, headers=headers).status_code == leads_status
    assert client.get("/api/v1/stages", headers=headers).status_code == stage_get_status
    assert client.get("/api/v1/stages/new", headers=headers).status_code == stage_get_status
    for method, path, body in STAGE_CALLS:
        resp = client.request(method.upper(), path, json=body, headers=headers)
        if stage_change_ok:
            assert resp.status_code not in (401, 403), (method, path)
        else:
            assert resp.status_code == 403, (method, path)
            assert resp.json() == {"error": "insufficient_scope"}


def test_unknown_key_is_401_not_403(client, db):
    resp = client.get("/api/v1/stages", headers={"X-API-Key": "crm_nope"})
    assert resp.status_code == 401
    assert resp.json() == {"error": "invalid_api_key"}


def test_too_low_scope_does_not_fill_the_ip_bucket(client, db):
    _, read_key = _scoped_key("read")
    for _ in range(35):
        assert client.post(
            "/api/v1/stages", json={"key": "d", "label": "D"}, headers={"X-API-Key": read_key},
        ).status_code == 403
    # Same IP, bad key: still 401, not 429 from the read key's refusals.
    assert client.get("/api/v1/stages", headers={"X-API-Key": "crm_nope"}).status_code == 401


def test_too_low_scope_leaves_last_used_untouched(client, db):
    _, plaintext = _scoped_key("read")
    assert client.post(
        "/api/v1/leads", json=LEAD, headers={"X-API-Key": plaintext},
    ).status_code == 403
    assert api_keys.find_api_key(plaintext)["last_used_at"] is None
    assert client.get("/api/v1/stages", headers={"X-API-Key": plaintext}).status_code == 200
    assert api_keys.find_api_key(plaintext)["last_used_at"] is not None


def test_unknown_scope_on_settings_form_shows_error(logged_in_client):
    page = logged_in_client.get("/settings")
    csrf = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    resp = logged_in_client.post(
        "/settings/api-keys/new", data={"label": "x", "scope": "root", "csrf_token": csrf},
    )
    assert resp.status_code == 400
    assert "Unknown scope" in resp.text
    assert api_keys.list_api_keys(1) == []


def test_removed_env_keys_do_not_authenticate(client, db, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy-leads")
    monkeypatch.setenv("CRM_STAGES_API_KEY", "legacy-stages")
    for value in ("legacy-leads", "legacy-stages"):
        headers = {"X-API-Key": value}
        assert client.post("/api/v1/leads", json=LEAD, headers=headers).status_code == 401
        assert client.get("/api/v1/stages", headers=headers).status_code == 401


def test_lead_ingest_has_request_and_response_models_in_openapi(client):
    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/api/v1/leads"]["post"]
    body = op["requestBody"]["content"]["application/json"]["schema"]
    assert body["properties"]["leads"]["maxItems"] == 100
    assert body["properties"]["leads"]["minItems"] == 1
    assert op["responses"]["200"]["content"]["application/json"]["schema"] == {
        "$ref": "#/components/schemas/LeadsOut"
    }
    assert "LeadResult" in spec["components"]["schemas"]
    item = body["properties"]["leads"]["items"]
    assert "required" not in item and "linkedin_url" in item["properties"]
    assert "$defs" not in json.dumps(body) and "$ref" not in json.dumps(body)
    assert op["security"] and "X-API-Key" in json.dumps(spec["components"]["securitySchemes"])


def test_settings_page_creates_key_with_chosen_scope(logged_in_client):
    page = logged_in_client.get("/settings")
    csrf = page.text.split('name="csrf_token" value="')[1].split('"')[0]
    logged_in_client.post(
        "/settings/api-keys/new",
        data={"label": "stage bot", "scope": "admin", "csrf_token": csrf},
    )
    logged_in_client.post(
        "/settings/api-keys/new",
        data={"label": "bad", "scope": "root", "csrf_token": csrf},
    )
    assert [(k["label"], k["scope"]) for k in api_keys.list_api_keys(1)] == [("stage bot", "admin")]


def test_non_ascii_api_key_is_401_not_500(client, db):
    resp = client.get("/api/v1/stages", headers={"X-API-Key": b"caf\xe9"})
    assert resp.status_code == 401
