"""REST hardening: 64-bit integer bounds (#240), empty list filters and the task status enum (#242),
plus the shared text cleaning behind tag descriptions (#241) and long offer names (#244)."""

import pytest

from app.services import api_keys, offers
from app.services.auth import create_user, sanitize_text
from app.services.deal_tags import define_tag

HUGE = 99999999999999999999


@pytest.fixture()
def adm(db):
    user_id = create_user("test@example.com", "Test User", "password123")
    return {"X-API-Key": api_keys.create_api_key(user_id, "admin", "admin")[1]}


def _refs(schema, spec):
    """Every sub-schema reachable from `schema`, following $ref."""
    seen, todo = [], [schema]
    while todo:
        node = todo.pop()
        if isinstance(node, list):
            todo.extend(node)
        elif isinstance(node, dict):
            if "$ref" in node:
                name = node["$ref"].rsplit("/", 1)[-1]
                if name not in seen:
                    seen.append(name)
                    todo.append(spec["components"]["schemas"][name])
            else:
                seen.append(node)
                todo.extend(node.values())
    return [n for n in seen if isinstance(n, dict)]


def test_every_request_integer_is_bounded_to_sqlite_range(client):
    """A future unbounded `int` in a path, query or body fails here."""
    spec = client.get("/openapi.json").json()
    unbounded = []
    for path, methods in spec["paths"].items():
        if not path.startswith("/api/v1"):
            continue
        for method, op in methods.items():
            schemas = [p["schema"] for p in op.get("parameters", [])]
            body = op.get("requestBody", {}).get("content", {}).get("application/json", {})
            schemas += [body["schema"]] if body else []
            for node in _refs(schemas, spec):
                if node.get("type") == "integer" and not (
                    "maximum" in node and "minimum" in node
                ):
                    unbounded.append(f"{method.upper()} {path}: {node}")
    assert not unbounded, unbounded
    assert "integer" in str(spec)  # the walk is looking at real schemas


@pytest.mark.parametrize("method,path,body", [
    ("get", f"/api/v1/partners/{HUGE}", None),
    ("get", f"/api/v1/deals/{HUGE}", None),
    ("get", f"/api/v1/offers?service_id={HUGE}", None),
    ("get", f"/api/v1/deals?partner_id={HUGE}", None),
    ("get", f"/api/v1/campaigns?offset={HUGE}", None),
    ("patch", f"/api/v1/offers/{HUGE}", {"name": "X"}),
    ("delete", f"/api/v1/offers/{HUGE}", None),
    ("post", "/api/v1/offers", {"name": "X", "service_id": HUGE}),
    ("post", "/api/v1/icp-criteria", {"name": "X", "weight": HUGE}),
    ("post", "/api/v1/stage-automations", {"offer_id": HUGE}),
    ("post", "/api/v1/campaigns", {"name": "X", "target_leads": HUGE}),
    ("post", "/api/v1/activities", {"deal_id": HUGE, "body": "hi"}),
])
def test_oversized_integer_is_422_not_500(client, adm, method, path, body):
    resp = getattr(client, method)(path, headers=adm, **({"json": body} if body is not None else {}))
    assert resp.status_code == 422 and resp.json()["error"] == "validation_error", resp.text


def test_empty_status_and_period_filters_mean_no_filter(client, adm):
    assert client.get("/api/v1/campaigns?status=", headers=adm).status_code == 200
    assert client.get("/api/v1/delegated-tasks?status=", headers=adm).status_code == 200
    created = client.post("/api/v1/campaigns", headers=adm, json={"name": "C"}).json()["campaign"]
    assert client.get(f"/api/v1/campaigns/{created['id']}?period=", headers=adm).status_code == 200


def test_task_status_filter_enum_matches_the_service(client):
    from app.services.delegated_tasks import TASK_STATUSES

    spec = client.get("/openapi.json").json()
    params = {p["name"]: p for p in spec["paths"]["/api/v1/delegated-tasks"]["get"]["parameters"]}
    enum = next(o["enum"] for o in params["status"]["schema"]["anyOf"] if "enum" in o)
    assert tuple(enum) == TASK_STATUSES


def test_tag_description_is_capped_and_cleaned(db):
    tag, _ = define_tag("capped", description="  " + "x" * 500)
    assert tag["description"] == "x" * 300
    tag, _ = define_tag("capped", description="a\x07b\nc")
    assert tag["description"] == "ab c"


def test_sanitize_text_is_idempotent_at_the_cut():
    once = sanitize_text("A" * 119 + " " + "B" * 20, max_len=120)
    assert once == "A" * 119 and sanitize_text(once, max_len=120) == once


def test_long_offer_name_dedups_when_the_cut_lands_after_a_space(db):
    name = "A" * 119 + " " + "B" * 20
    first, _ = offers.create_offer(name)
    second, _ = offers.create_offer(name)
    assert first["id"] == second["id"]
    assert len(offers.list_offers()) == 1
