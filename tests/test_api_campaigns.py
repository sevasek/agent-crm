import pytest

from app.services import api_keys
from app.services.activities import log_activity
from app.services.auth import create_user
from app.services.campaigns import create_campaign, get_campaign
from app.services.catalog import create_service
from app.services.deal_tags import tags_for_deal
from app.services.deals import create_deal, get_deal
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


def _make(name="Spring Outreach", **fields):
    campaign, error = create_campaign(name, **fields)
    assert error is None
    return campaign


# ---- auth ----

def test_scopes_gate_campaign_routes(client, keys, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    cid = _make()["id"]
    assert client.get("/api/v1/campaigns").status_code == 401
    assert client.get("/api/v1/campaigns", headers={"X-API-Key": "legacy"}).status_code == 401
    assert client.get("/api/v1/campaigns", headers=keys["read"]).status_code == 200
    assert client.get(f"/api/v1/campaigns/{cid}", headers=keys["read"]).status_code == 200
    for method, url, body in (
        ("post", "/api/v1/campaigns", {"name": "X"}),
        ("patch", f"/api/v1/campaigns/{cid}", {"audience": "x"}),
        ("post", f"/api/v1/campaigns/{cid}/archive", None),
        ("post", f"/api/v1/campaigns/{cid}/unarchive", None),
    ):
        kwargs = {"json": body} if body else {}
        denied = getattr(client, method)(url, headers=keys["read"], **kwargs)
        assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
        assert getattr(client, method)(url, **kwargs).status_code == 401
    assert client.post("/api/v1/campaigns", json={"name": "Y"}, headers=keys["write"]).status_code == 201


# ---- create / read / list ----

def test_create_read_and_list(client, rw, keys):
    service_id = create_service("Consulting", "consulting")
    resp = client.post("/api/v1/campaigns", headers=rw, json={
        "name": "Spring Outreach", "channel": "phone", "target_leads": 5,
        "service_slug": "Consulting", "start_date": "2026-03-01", "deadline": "2026-04-01",
    })
    assert resp.status_code == 201
    campaign = resp.json()["campaign"]
    assert campaign["slug"] == "spring-outreach"
    assert campaign["status"] == "draft"
    assert campaign["service_id"] == service_id
    assert campaign["target_leads"] == 5

    got = client.get(f"/api/v1/campaigns/{campaign['id']}", headers=keys["read"]).json()
    assert got["campaign"]["id"] == campaign["id"]
    assert got["deals"] == []
    assert got["metrics"]["periods"] is None

    listed = client.get("/api/v1/campaigns", headers=keys["read"]).json()
    row = listed["campaigns"][0]
    assert listed["has_more"] is False
    assert row["slug"] == "spring-outreach"
    assert set(row["win_loss"]) == {"won", "lost", "disqualified", "open", "label", "win_rate"}
    assert {"pct_complete", "pace", "tag"} <= set(row)


def test_get_includes_deals_and_period(client, db, keys):
    campaign = _make("Spring", slug="spring")
    sid = create_service("Consulting", "consulting")
    deal_id = create_deal(create_partner("Acme"), sid, tags=["campaign:spring"])
    got = client.get(f"/api/v1/campaigns/{campaign['id']}?period=week", headers=keys["read"]).json()
    assert [d["id"] for d in got["deals"]] == [deal_id]
    assert got["metrics"]["periods"] is not None


def test_get_rejects_unknown_period_and_missing_campaign(client, keys):
    cid = _make()["id"]
    bad = client.get(f"/api/v1/campaigns/{cid}?period=day", headers=keys["read"])
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    assert client.get(f"/api/v1/campaigns/{cid}?period=WEEK", headers=keys["read"]).status_code == 200
    missing = client.get("/api/v1/campaigns/9999", headers=keys["read"])
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"


def test_list_hides_archived_and_filters_status(client, keys):
    live = _make("Live", status="active")
    old = _make("Old", status="archived")

    def ids(query):
        resp = client.get(f"/api/v1/campaigns{query}", headers=keys["read"])
        return [c["id"] for c in resp.json()["campaigns"]]

    assert ids("") == [live["id"]]
    assert set(ids("?include_archived=true")) == {live["id"], old["id"]}
    assert ids("?status=archived") == [old["id"]]
    bad = client.get("/api/v1/campaigns?status=nope", headers=keys["read"])
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    assert ids("?status=ARCHIVED") == [old["id"]]
    assert client.get("/api/v1/campaigns?bogus=1", headers=keys["read"]).status_code == 422


def test_list_paginates(client, keys):
    for n in range(3):
        _make(f"C{n}")
    page = client.get("/api/v1/campaigns?limit=2", headers=keys["read"]).json()
    assert len(page["campaigns"]) == 2 and page["has_more"] is True
    rest = client.get("/api/v1/campaigns?limit=2&offset=2", headers=keys["read"]).json()
    assert len(rest["campaigns"]) == 1 and rest["has_more"] is False


# ---- create validation ----

@pytest.mark.parametrize("body,error", [
    ({"name": "  "}, "name_required"),
    ({"name": "X", "slug": "!!!"}, "invalid_slug"),
    ({"name": "X", "status": "bogus"}, "invalid_status"),
    ({"name": "X", "channel": "fax"}, "invalid_channel"),
    ({"name": "X", "start_date": "tomorrow"}, "invalid_date"),
    ({"name": "X", "start_date": "2026-05-01", "deadline": "2026-04-01"}, "deadline_before_start"),
    ({"name": "X", "target_leads": -1}, "invalid_target"),
    ({"name": "X", "service_slug": "nope"}, "invalid_service"),
    ({"name": "X", "offer_id": 999}, "invalid_offer"),
])
def test_create_validation(client, rw, body, error):
    resp = client.post("/api/v1/campaigns", headers=rw, json=body)
    assert resp.status_code == 422 and resp.json()["error"] == error


def test_create_rejects_unknown_field_and_missing_name(client, rw):
    for body in ({"name": "X", "tag": "campaign:x"}, {}):
        resp = client.post("/api/v1/campaigns", headers=rw, json=body)
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error"


def test_create_duplicate_slug_is_409(client, rw):
    _make("Spring")
    resp = client.post("/api/v1/campaigns", headers=rw, json={"name": "Other", "slug": "spring"})
    assert resp.status_code == 409 and resp.json()["error"] == "duplicate_slug"


# ---- update ----

def test_update_renames_slug_and_rewrites_deal_tags(client, db, rw):
    campaign = _make("Spring Outreach")
    deal_id = create_deal(create_partner("Acme"), create_service("Consulting", "consulting"),
                          tags=["campaign:spring-outreach", "clinic"])
    resp = client.patch(f"/api/v1/campaigns/{campaign['id']}", headers=rw,
                        json={"slug": "spring-2026", "audience": "Shops"})
    assert resp.status_code == 200
    assert resp.json()["campaign"]["slug"] == "spring-2026"
    assert resp.json()["campaign"]["audience"] == "Shops"
    tags = tags_for_deal(deal_id)
    assert "campaign:spring-2026" in tags and "clinic" in tags
    assert "campaign:spring-outreach" not in tags


def test_update_only_changes_sent_fields_and_null_clears(client, rw):
    campaign = _make("Spring", audience="Shops", angle="Warm", target_leads=5)
    resp = client.patch(f"/api/v1/campaigns/{campaign['id']}", headers=rw,
                        json={"audience": None, "status": "active"})
    body = resp.json()["campaign"]
    assert body["audience"] is None and body["status"] == "active"
    assert body["angle"] == "Warm" and body["target_leads"] == 5 and body["slug"] == "spring"


def test_update_service_slug_sets_and_clears_service(client, rw):
    sid = create_service("Consulting", "consulting")
    campaign = _make("Spring")
    url = f"/api/v1/campaigns/{campaign['id']}"
    assert client.patch(url, headers=rw, json={"service_slug": "consulting"}).json()["campaign"]["service_id"] == sid
    assert client.patch(url, headers=rw, json={"service_slug": None}).json()["campaign"]["service_id"] is None
    assert client.patch(url, headers=rw, json={"service_slug": "nope"}).json()["error"] == "invalid_service"


def test_update_errors(client, rw):
    campaign = _make("Spring")
    other = _make("Summer")
    url = f"/api/v1/campaigns/{campaign['id']}"
    assert client.patch("/api/v1/campaigns/9999", headers=rw, json={"audience": "x"}).status_code == 404
    assert client.patch(url, headers=rw, json={}).json()["error"] == "no_fields"
    dup = client.patch(url, headers=rw, json={"slug": other["slug"]})
    assert dup.status_code == 409 and dup.json()["error"] == "duplicate_slug"
    for field in ("name", "slug", "status"):
        resp = client.patch(url, headers=rw, json={field: None})
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error", field
    assert client.patch(url, headers=rw, json={"deadline": "nope"}).json()["error"] == "invalid_date"
    assert get_campaign(campaign["id"])["slug"] == "spring"


# ---- archive ----

def test_archive_unarchive_flow(client, db, rw, keys):
    campaign = _make("Spring", slug="spring", status="active")
    sid = create_service("Consulting", "consulting")
    untouched = create_deal(create_partner("Quiet"), sid, tags=["campaign:spring"])
    worked = create_deal(create_partner("Busy"), sid, tags=["campaign:spring"])
    log_activity(get_deal(worked)["partner_id"], "call", "Spoke to them", deal_id=worked)
    url = f"/api/v1/campaigns/{campaign['id']}"

    plain = client.post(f"{url}/archive", headers=rw)
    assert plain.status_code == 200
    assert plain.json()["campaign"]["status"] == "archived" and plain.json()["closed_deal_ids"] == []
    assert get_deal(untouched)["active"]
    assert client.get("/api/v1/campaigns", headers=keys["read"]).json()["campaigns"] == []

    closing = client.post(f"{url}/archive", headers=rw, json={"close_untouched": True})
    assert closing.json()["closed_deal_ids"] == [untouched]
    assert not get_deal(untouched)["active"] and get_deal(worked)["active"]

    back = client.post(f"{url}/unarchive", headers=rw)
    assert back.status_code == 200 and back.json()["campaign"]["status"] == "paused"
    assert not get_deal(untouched)["active"]


def test_archive_missing_campaign_is_404(client, rw):
    assert client.post("/api/v1/campaigns/9999/archive", headers=rw).status_code == 404
    assert client.post("/api/v1/campaigns/9999/unarchive", headers=rw).status_code == 404


def test_there_is_no_delete(client, rw):
    cid = _make()["id"]
    assert client.delete(f"/api/v1/campaigns/{cid}", headers=rw).status_code == 405


def test_filter_enums_match_the_service_and_openapi(client):
    from app.services.campaign_metrics_adapter import PERIODS
    from app.services.campaigns import STATUSES

    spec = client.get("/openapi.json").json()
    params = {p["name"]: p for p in spec["paths"]["/api/v1/campaigns"]["get"]["parameters"]}
    enum = next(o["enum"] for o in params["status"]["schema"]["anyOf"] if "enum" in o)
    assert tuple(enum) == STATUSES
    params = {p["name"]: p for p in spec["paths"]["/api/v1/campaigns/{campaign_id}"]["get"]["parameters"]}
    assert tuple(next(o["enum"] for o in params["period"]["schema"]["anyOf"] if "enum" in o)) == PERIODS


# ---- strict types (#239) ----

def test_json_true_is_not_a_number(client, rw):
    for field in ("service_id", "offer_id", "target_leads", "target_won_value"):
        resp = client.post("/api/v1/campaigns", headers=rw, json={"name": "X", field: True})
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error", field
    assert client.get("/api/v1/campaigns", headers=rw).json()["campaigns"] == []


def test_int_into_float_field_still_works(client, rw):
    resp = client.post("/api/v1/campaigns", headers=rw, json={"name": "X", "target_won_value": 1000})
    assert resp.status_code == 201 and resp.json()["campaign"]["target_won_value"] == 1000
