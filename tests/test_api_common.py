"""The shared /api/v1 gate and conventions (app/routers/api_common.py)."""

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.routers.api_common import ApiRoute, _is_api_path, api_router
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


def _answers_without_a_key(client):
    """(method, path) of /api/v1 operations that do not answer 401 to a request with no key.

    Walks /openapi.json rather than app.routes: FastAPI 0.163 keeps included routers lazy,
    so app.routes does not list their routes. Every operation, legacy or new, must refuse
    an unauthenticated call before it looks at the path, query or body.
    """
    found = []
    for path, ops in client.get("/openapi.json").json()["paths"].items():
        if not path.startswith("/api/v1"):
            continue
        for method in ops:
            auth_service.clear_rate_limits()  # the failed-auth IP bucket is small
            url = path
            for name in ("partner_id", "deal_id", "key", "lead_id", "id"):
                url = url.replace("{%s}" % name, "1")
            resp = client.request(method.upper(), url, json={})
            if resp.status_code != 401:
                found.append((method.upper(), path, resp.status_code))
    return found


def test_every_api_route_goes_through_the_gate(client):
    assert _answers_without_a_key(client) == []


def test_gate_check_catches_a_plain_router_next_to_a_legacy_path(client):
    from fastapi import APIRouter

    plain = APIRouter(prefix="/api/v1")

    @plain.get("/leads/{lead_id}/plain-router")
    def sneaky(lead_id: int):
        return {}

    client.app.include_router(plain)
    client.app.openapi_schema = None  # rebuild the schema with the new router
    assert ("GET", "/api/v1/leads/{lead_id}/plain-router", 200) in _answers_without_a_key(client)


def test_openapi_has_security_scheme_and_response_schemas(client):
    spec = client.get("/openapi.json").json()
    scheme = next(iter(spec["components"]["securitySchemes"].values()))
    assert scheme == {"type": "apiKey", "in": "header", "name": "X-API-Key", "description": "Per-user API key"}
    checked = 0
    for path, ops in spec["paths"].items():
        if not path.startswith("/api/v1") or path.startswith("/api/v1/stages"):
            continue
        for method, op in ops.items():
            if (method, path) == ("post", "/api/v1/leads"):  # legacy ingest, not on api_router
                continue
            assert op["security"], (method, path)
            for code in ("401", "403", "422", "429"):
                assert op["responses"][code]["content"]["application/json"]["schema"], (method, path, code)
            for code in (c for c in op["responses"] if c.startswith("2") and c != "204"):
                assert op["responses"][code]["content"]["application/json"]["schema"], (method, path, code)
            checked += 1
    assert checked >= 28  # partners + deals (17) + leads, activities, calls (11)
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


def test_failed_auth_does_not_lock_out_a_valid_key(client, keys):
    bad = {"X-API-Key": "crm_wrong"}
    for _ in range(auth_service.RATE_LIMIT_MAX_BY_ACTION["rest_api"]):
        assert client.get("/api/v1/partners", headers=bad).status_code == 401
    assert client.get("/api/v1/partners", headers=bad).status_code == 429
    assert client.get("/api/v1/partners", headers=keys["read"]).status_code == 200


def test_insufficient_scope_403s_count_in_the_keys_own_bucket(client, keys):
    # stages_api allows 120 authenticated requests a minute per key.
    limit = auth_service.RATE_LIMIT_MAX_AUTH_BY_ACTION["stages_api"]
    for _ in range(limit):
        assert client.post("/api/v1/stages", json={}, headers=keys["read"]).status_code == 403
    assert client.post("/api/v1/stages", json={}, headers=keys["read"]).status_code == 429


def test_unknown_query_check_sees_depends_and_query_models(db, keys):
    from typing import Annotated

    from fastapi import Depends, Query
    from pydantic import AliasChoices, BaseModel, ConfigDict, Field

    from app.main import create_app

    class Filters(BaseModel):
        colour: str = "red"
        size_cm: int = Field(default=1, alias="size")

    class Choices(BaseModel):
        n: int = Field(default=1, validation_alias=AliasChoices("num", "number"))

    class ByName(BaseModel):
        model_config = ConfigDict(populate_by_name=True)
        n: int = Field(default=1, alias="num")

    class NoAlias(BaseModel):
        model_config = ConfigDict(validate_by_alias=False, validate_by_name=True)
        n: int = Field(default=1, alias="num")

    def paging(page: int = 0):
        return page

    router = api_router()

    @router.get("/zz-depends")
    def with_depends(page: int = Depends(paging)):
        return {"page": page}

    @router.get("/zz-model")
    def with_model(f: Annotated[Filters, Query()]):
        return {"colour": f.colour}

    @router.get("/zz-plain-alias")
    def plain_alias(y: int = Query(1, alias="a", validation_alias="why")):
        return {"y": y}

    @router.get("/zz-plain-choices")
    def plain_choices(y: int = Query(1, validation_alias=AliasChoices("a", "b"))):
        return {"y": y}

    @router.get("/zz-no-alias")
    def no_alias(f: Annotated[NoAlias, Query()]):
        return {"n": f.n}

    @router.get("/zz-choices")
    def choices(f: Annotated[Choices, Query()]):
        return {"n": f.n}

    @router.get("/zz-by-name")
    def by_name(f: Annotated[ByName, Query()]):
        return {"n": f.n}

    app = create_app()
    app.include_router(router)
    with TestClient(app) as client:
        h = keys["read"]
        assert client.get("/api/v1/zz-depends?page=2", headers=h).json() == {"page": 2}
        assert client.get("/api/v1/zz-depends?pgae=2", headers=h).status_code == 422
        assert client.get("/api/v1/zz-model?colour=blue&size=3", headers=h).json() == {"colour": "blue"}
        assert client.get("/api/v1/zz-model?colur=blue", headers=h).status_code == 422
        # The gate accepts exactly the names FastAPI reads (#231).
        assert client.get("/api/v1/zz-model?size_cm=3", headers=h).status_code == 422
        assert client.get("/api/v1/zz-plain-alias?why=2", headers=h).json() == {"y": 2}
        assert client.get("/api/v1/zz-plain-alias?y=1", headers=h).status_code == 422
        for name in ("a", "b"):
            assert client.get(f"/api/v1/zz-plain-choices?{name}=2", headers=h).json() == {"y": 2}
        assert client.get("/api/v1/zz-plain-choices?y=2", headers=h).status_code == 422
        assert client.get("/api/v1/zz-no-alias?n=4", headers=h).json() == {"n": 4}
        assert client.get("/api/v1/zz-no-alias?num=4", headers=h).status_code == 422
        for name in ("num", "number"):
            assert client.get(f"/api/v1/zz-choices?{name}=4", headers=h).json() == {"n": 4}
        assert client.get("/api/v1/zz-choices?n=4", headers=h).status_code == 422
        for name in ("num", "n"):
            assert client.get(f"/api/v1/zz-by-name?{name}=4", headers=h).json() == {"n": 4}


def test_no_api_v1_route_is_hidden_or_mounted():
    """The unauthenticated sweep reads /openapi.json, so it cannot see these (#232)."""
    from starlette.routing import Mount

    from app.main import create_app

    def walk(routes, ctx=None):
        """(route, served path, in schema) through lazy include_router() wrappers (FastAPI 0.163)."""
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is None:
                path = getattr(route, "path", "")
                yield route, (ctx.path_for(route) if ctx else path), (
                    getattr(route, "include_in_schema", True) and (ctx.include_in_schema if ctx else True)
                )
            else:
                child = route.include_context
                yield from walk(inner.routes, ctx.combine(child) if ctx else child)

    seen, bad = 0, []
    for route, path, in_schema in walk(create_app().routes):
        if not _is_api_path(path) or path == "/api/v1/openapi.json":  # the schema itself, key-gated
            continue
        seen += 1
        if isinstance(route, Mount) or not in_schema:
            bad.append(path)
    assert seen > 0
    assert not bad, f"/api/v1 routes must be in the schema and never mounted: {bad}"


def test_similar_prefix_is_not_an_api_path(client):
    assert client.get("/api/v1x/nope").json() == {"detail": "Not Found"}


def test_nan_and_infinity_on_a_float_field_of_an_existing_record_are_422(client, keys):
    from app.services.catalog import create_service
    from app.services.deals import create_deal, get_deal
    from app.services.partners import create_partner

    deal_id = create_deal(create_partner("Jane"), create_service("Consulting", "consulting"))
    headers = {**keys["write"], "Content-Type": "application/json"}
    for literal in (b"NaN", b"Infinity", b"-Infinity"):
        resp = client.patch(
            f"/api/v1/deals/{deal_id}", content=b'{"value_estimate": ' + literal + b"}", headers=headers,
        )
        assert resp.status_code == 422, literal
    assert get_deal(deal_id)["value_estimate"] is None


@pytest.mark.parametrize("kind", ["deal", "partner"])
def test_delete_checks_run_under_the_write_lock(db, kind, monkeypatch):
    """A second connection cannot write while the checks run (BEGIN IMMEDIATE came first)."""
    import sqlite3

    from app.services import deletion
    from app.services.catalog import create_service
    from app.services.deals import create_deal
    from app.services.partners import create_partner

    partner_id = create_partner("Jane")
    deal_id = create_deal(partner_id, create_service("Consulting", "consulting"))
    seen = []
    real = deletion._outside_children

    def probe(conn, ids):
        other = sqlite3.connect(db.get_db_path(), timeout=0.05)
        try:
            other.execute("UPDATE partners SET updated_at = updated_at")
            other.commit()
            seen.append("wrote")
        except sqlite3.OperationalError:
            seen.append("locked")
        finally:
            other.close()
        return real(conn, ids)

    monkeypatch.setattr(deletion, "_outside_children", probe)
    if kind == "deal":
        deletion.delete_deal(deal_id, cascade=True)
    else:
        deletion.delete_partner(partner_id, cascade=True)
    assert seen == ["locked"]
