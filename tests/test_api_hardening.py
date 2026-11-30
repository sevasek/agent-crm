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
    from app.services.campaigns import update_campaign
    from app.services.catalog import create_service
    from app.services.deals import create_deal
    from app.services.delegated_tasks import create_task
    from app.services.partners import create_partner

    ids = [client.post("/api/v1/campaigns", headers=adm, json={"name": n}).json()["campaign"]["id"]
           for n in ("One", "Two")]
    assert update_campaign(ids[1], status="paused")[1] is None
    unfiltered = client.get("/api/v1/campaigns", headers=adm).json()
    assert client.get("/api/v1/campaigns?status=", headers=adm).json() == unfiltered
    assert len(unfiltered["campaigns"]) == 2
    assert len(client.get("/api/v1/campaigns?status=paused", headers=adm).json()["campaigns"]) == 1
    detail = client.get(f"/api/v1/campaigns/{ids[0]}", headers=adm).json()
    assert client.get(f"/api/v1/campaigns/{ids[0]}?period=", headers=adm).json() == detail

    deal_id = create_deal(create_partner("Ada"), create_service("Audit", "audit"))
    for status in ("proposed", "delegated"):
        assert create_task(deal_id, f"Task {status}", status=status)[1] is None
    unfiltered = client.get("/api/v1/delegated-tasks", headers=adm).json()
    assert len(unfiltered["tasks"]) == 2
    assert client.get("/api/v1/delegated-tasks?status=", headers=adm).json() == unfiltered


def test_64_bit_bounds_are_exact(client, adm):
    top, low = 2**63 - 1, -(2**63)

    def bad(resp):
        return resp.status_code == 422 and resp.json()["error"] == "validation_error"

    def ok(resp):  # past validation: a not-found or other domain answer, never a 422 validation_error or 5xx
        return resp.status_code < 500 and resp.json().get("error") != "validation_error"

    for edge in (top, low):  # path
        assert client.get(f"/api/v1/partners/{edge}", headers=adm).status_code == 404
    assert bad(client.get(f"/api/v1/partners/{top + 1}", headers=adm))
    assert bad(client.get(f"/api/v1/partners/{low - 1}", headers=adm))
    for edge in (top, low):  # query
        assert ok(client.get(f"/api/v1/deals?partner_id={edge}", headers=adm))
    assert bad(client.get(f"/api/v1/deals?partner_id={top + 1}", headers=adm))
    assert bad(client.get(f"/api/v1/deals?partner_id={low - 1}", headers=adm))
    for edge in (top, low):  # body
        assert ok(client.post("/api/v1/offers", headers=adm, json={"name": "X", "service_id": edge}))
    assert bad(client.post("/api/v1/offers", headers=adm, json={"name": "X", "service_id": top + 1}))
    assert bad(client.post("/api/v1/offers", headers=adm, json={"name": "X", "service_id": low - 1}))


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


# ---- rows stored with a trailing space before #244 still match (no migration) ----

LONG_LOST = "A" * 79 + " " + "B" * 10  # cut at 80 leaves "A"*79 + " " in the old code


def _legacy_row(sql, *params):
    from app.database import get_db

    with get_db() as db:
        db.execute(sql, params)
        db.commit()


def test_legacy_trailing_space_offer_is_found_and_not_duplicated(db):
    name = "B" * 119 + " " + "C" * 10
    _legacy_row("INSERT INTO offers (name) VALUES (?)", "B" * 119 + " ")
    found = offers.find_offer(name)
    assert found and found["name"] == "B" * 119 + " "
    created, _ = offers.create_offer(name)
    assert created["id"] == found["id"] and len(offers.list_offers()) == 1


def test_legacy_trailing_space_lost_reason_is_found_deduped_and_usable(db):
    from app.services.catalog import create_service
    from app.services.deals import create_deal, get_deal, mark_lost
    from app.services.lost_reasons import create_lost_reason, get_lost_reason_by_name, list_lost_reasons

    _legacy_row("INSERT INTO lost_reasons (name, created_at, updated_at) VALUES (?, '', '')", "A" * 79 + " ")
    found = get_lost_reason_by_name(LONG_LOST)
    assert found and found["name"] == "A" * 79 + " "
    before = len(list_lost_reasons())
    assert create_lost_reason(LONG_LOST) == (None, "duplicate_name")
    assert len(list_lost_reasons()) == before
    from app.services.partners import create_partner

    deal_id = create_deal(create_partner("Ada"), create_service("Audit", "audit"))
    result = mark_lost(deal_id, lost_reason=LONG_LOST)
    assert not (isinstance(result, tuple) and result[-1]), result
    assert get_deal(deal_id)["lost_reason_id"] == found["id"]


def test_legacy_trailing_space_automation_is_found_and_name_taken(db):
    from app.services.pipeline_stages import create_stage
    from app.services.stage_automations import create_automation, get_automation_by_name

    create_stage("audit_paid", "Audit paid")
    _legacy_row(
        "INSERT INTO stage_automations (name, enabled, stage_key, created_at, updated_at) VALUES (?, 1, 'audit_paid', '', '')",
        "A" * 79 + " ",
    )
    assert get_automation_by_name(LONG_LOST)
    taken = create_automation(LONG_LOST, "audit_paid", actions=[
        {"type": "delegated_task", "owner": "agent", "title": "T", "brief": "B"}])
    assert taken == (None, "name_taken")
