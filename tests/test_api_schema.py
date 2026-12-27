"""GET /api/v1/openapi.json: the schema the crm CLI reads, behind a key (#251)."""
import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.services import api_keys
from app.services.auth import create_user


@pytest.fixture()
def keys(db):
    user_id = create_user("schema@example.com", "Schema User", "password123")
    return {s: {"X-API-Key": api_keys.create_api_key(user_id, s, s)[1]} for s in api_keys.SCOPES}


def test_needs_a_key(client, keys):
    assert client.get("/api/v1/openapi.json").status_code == 401
    assert client.get("/api/v1/openapi.json", headers={"X-API-Key": "nope"}).status_code == 401
    assert client.get("/api/v1/openapi.json?x=1", headers=keys["read"]).status_code == 422


def test_read_key_gets_only_api_paths_and_what_they_reference(client, keys):
    resp = client.get("/api/v1/openapi.json", headers=keys["read"])
    assert resp.status_code == 200
    spec = resp.json()
    assert spec["paths"] and all(p.startswith("/api/v1/") for p in spec["paths"])
    assert "/api/v1/openapi.json" not in spec["paths"]
    assert "/mcp" not in spec["paths"] and "/oauth/token" not in spec["paths"]
    assert "securitySchemes" in spec["components"]
    # every $ref in the paths resolves inside the filtered document
    blob = resp.text
    for name in spec["components"]["schemas"]:
        assert f"#/components/schemas/{name}" in blob or name in ("ErrorOut",)
    refs = {part.split('"')[0] for part in blob.split("#/components/schemas/")[1:]}
    assert refs <= set(spec["components"]["schemas"])
    # no admin-UI form models leak in
    assert "Body_login_submit_auth_login_post" not in spec["components"]["schemas"]


def test_works_when_docs_are_disabled(db, keys, monkeypatch):
    monkeypatch.setenv("DISABLE_DOCS", "true")
    with TestClient(create_app()) as c:
        assert c.get("/openapi.json").status_code == 404
        assert c.get("/docs").status_code == 404
        resp = c.get("/api/v1/openapi.json", headers=keys["read"])
        assert resp.status_code == 200 and "/api/v1/deals" in resp.json()["paths"]
