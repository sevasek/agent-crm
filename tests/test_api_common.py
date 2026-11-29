"""The shared /api/v1 gate and conventions (app/routers/api_common.py)."""

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.routers.api_common import ApiRoute, api_router
from app.services import api_keys
from app.services import auth as auth_service
from app.services.auth import create_user


@pytest.fixture()
def keys(db):
    user_id = create_user("test@example.com", "Test User", "password123")
    return {
        scope: {"X-API-Key": api_keys.create_api_key(user_id, scope, scope)[1]}
        for scope in api_keys.SCOPES
    }


def test_config_router_needs_admin_for_writes_and_read_for_get(db, keys):
    from app.main import create_app

    router = api_router(config=True)

    @router.get("/zz-config")
    def read_it():
        return {"ok": True}

    @router.post("/zz-config")
    def change_it():
        return {"ok": True}

    app = create_app()
    app.include_router(router)
    with TestClient(app) as client:
        assert client.get("/api/v1/zz-config", headers=keys["read"]).status_code == 200
        for scope in ("read", "write"):
            denied = client.post("/api/v1/zz-config", headers=keys[scope])
            assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
        assert client.post("/api/v1/zz-config", headers=keys["admin"]).status_code == 200


def test_every_api_route_goes_through_the_gate(client):
    legacy = ("/api/v1/leads", "/api/v1/stages")
    ungated = [
        r.path for r in client.app.routes
        if isinstance(r, APIRoute) and r.path.startswith("/api/v1")
        and not isinstance(r, ApiRoute) and not r.path.startswith(legacy)
    ]
    assert ungated == [], f"use api_router() from app/routers/api_common.py: {ungated}"


def test_openapi_has_security_scheme_and_response_schemas(client):
    spec = client.get("/openapi.json").json()
    scheme = next(iter(spec["components"]["securitySchemes"].values()))
    assert scheme == {"type": "apiKey", "in": "header", "name": "X-API-Key", "description": "Per-user API key"}
    legacy = ("/api/v1/leads", "/api/v1/stages")
    checked = 0
    for path, ops in spec["paths"].items():
        if not path.startswith("/api/v1") or path.startswith(legacy):
            continue
        for method, op in ops.items():
            assert op["security"], (method, path)
            for code in ("401", "403", "422", "429"):
                assert op["responses"][code]["content"]["application/json"]["schema"], (method, path, code)
            for code in (c for c in op["responses"] if c.startswith("2") and c != "204"):
                assert op["responses"][code]["content"]["application/json"]["schema"], (method, path, code)
            checked += 1
    assert checked >= 17  # partners + deals
    assert "ErrorOut" in spec["components"]["schemas"]


def test_unknown_paths_and_methods_use_the_error_shape(client, keys):
    missing = client.get("/api/v1/nope", headers=keys["read"])
    assert missing.status_code == 404 and missing.json() == {"error": "not_found"}
    wrong = client.put("/api/v1/partners", headers=keys["write"], json={})
    assert wrong.status_code == 405 and wrong.json() == {"error": "method_not_allowed"}
    assert "Allow" in wrong.headers
    # Non-API paths keep the framework's shape.
    assert client.get("/no-such-page").json() == {"detail": "Not Found"}


def test_unknown_query_params_are_rejected(client, keys):
    resp = client.get("/api/v1/deals?stge=won", headers=keys["read"])
    assert resp.status_code == 422 and resp.json()["error"] == "validation_error"
    assert resp.json()["details"][0]["loc"] == ["query", "stge"]
    assert client.get("/api/v1/deals?stage=new", headers=keys["read"]).status_code == 200


def test_bad_json_and_nan_are_rejected_in_api_shape(client, keys):
    headers = {**keys["write"], "Content-Type": "application/json"}
    assert client.post("/api/v1/partners", content=b"{nope", headers=headers).json() == {"error": "invalid_json"}
    nan = client.post("/api/v1/partners", content=b'{"name": "x", "team_size": NaN}', headers=headers)
    assert nan.status_code == 422
    deals = client.post("/api/v1/deals", content=b'{"partner_id": 1, "service_id": 1, "value_estimate": Infinity}',
                        headers=headers)
    assert deals.status_code == 422


def test_body_without_content_length_is_411(client, keys):
    headers = {**keys["write"], "Content-Type": "application/json"}
    resp = client.post("/api/v1/partners", content=iter([b'{"name": ', b'"Chunky"}']), headers=headers)
    assert resp.status_code == 411 and resp.json() == {"error": "length_required"}


def test_rate_limit_applies_to_new_routes(client, keys, monkeypatch):
    monkeypatch.setitem(auth_service.RATE_LIMIT_MAX_AUTH_BY_ACTION, "rest_api", 3)
    for _ in range(3):
        assert client.get("/api/v1/partners", headers=keys["read"]).status_code == 200
    limited = client.get("/api/v1/partners", headers=keys["read"])
    assert limited.status_code == 429 and limited.json() == {"error": "rate_limited"}
    assert "Retry-After" in limited.headers


def test_insufficient_scope_403s_count_in_the_keys_own_bucket(client, keys):
    # stages_api allows 120 authenticated requests a minute per key.
    limit = auth_service.RATE_LIMIT_MAX_AUTH_BY_ACTION["stages_api"]
    for _ in range(limit):
        assert client.post("/api/v1/stages", json={}, headers=keys["read"]).status_code == 403
    assert client.post("/api/v1/stages", json={}, headers=keys["read"]).status_code == 429
