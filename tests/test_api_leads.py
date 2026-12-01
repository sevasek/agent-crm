import pytest

from app.services import api_keys
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal
from app.services.lead_records import create_lead
from app.services.lost_reasons import create_lost_reason
from app.services.partners import create_partner, list_partners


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
def svc(db):
    return create_service("Consulting", "consulting")


def _lead(**kw):
    kw.setdefault("company_name", "Riverstone Dental")
    kw.setdefault("website", "https://riverstonedental.example")
    lead, err = create_lead(**kw)
    assert err is None
    return lead["id"]


# ---- auth ----

def test_scopes_gate_lead_routes(client, keys, svc):
    lead_id = _lead()
    base = f"/api/v1/leads/{lead_id}"
    for url in ("/api/v1/leads", "/api/v1/leads/duplicates", base):
        assert client.get(url).status_code == 401
        assert client.get(url, headers={"X-API-Key": "crm_nope"}).status_code == 401
        assert client.get(url, headers=keys["read"]).status_code == 200, url
    writes = (
        ("patch", base, {"source": "x"}),
        ("post", f"{base}/convert", {"service_slug": "consulting"}),
        ("post", f"{base}/merge", {"source_ids": [999]}),
    )
    for method, url, body in writes:
        assert getattr(client, method)(url, json=body, headers=keys["read"]).status_code == 403, url
        assert getattr(client, method)(url, json=body).status_code == 401, url
    assert get_deal(lead_id)["type"] == "lead"


# ---- list / get ----

def test_list_leads_filters_and_paginates(client, rw, svc):
    a = _lead(company_name="Alpha", website="https://alpha.example", source="research:a", owner="alice")
    b = _lead(company_name="Beta", website="https://beta.example", source="other", tags=["hot"])

    def ids(query):
        return sorted(r["id"] for r in client.get(f"/api/v1/leads{query}", headers=rw).json()["leads"])

    assert ids("") == [a, b]
    assert ids("?query=alph") == [a]
    assert ids("?source_prefix=research") == [a]
    assert ids("?owner_key=alice") == [a]
    assert ids("?tag=hot") == [b]
    page = client.get("/api/v1/leads?limit=1", headers=rw).json()
    assert len(page["leads"]) == 1 and page["has_more"] is True
    rest = client.get("/api/v1/leads?limit=1&offset=1", headers=rw).json()
    assert len(rest["leads"]) == 1 and rest["has_more"] is False
    assert {page["leads"][0]["id"], rest["leads"][0]["id"]} == {a, b}


def test_list_leads_hides_lost_and_opportunities(client, rw, svc):
    create_lost_reason("Gone")
    lost = _lead(company_name="Lost", website="https://lost.example")
    kept = _lead()
    create_deal(create_partner("P"), svc)  # an opportunity, never listed
    assert client.post(f"/api/v1/deals/{lost}/lost", json={"lost_reason": "Gone"}, headers=rw).status_code == 200
    assert [r["id"] for r in client.get("/api/v1/leads", headers=rw).json()["leads"]] == [kept]
    ids = [r["id"] for r in client.get("/api/v1/leads?include_lost=true", headers=rw).json()["leads"]]
    assert sorted(ids) == sorted([kept, lost])


def test_list_leads_validation(client, rw):
    assert client.get("/api/v1/leads?sort=bogus", headers=rw).status_code == 422
    assert client.get("/api/v1/leads?bogus=1", headers=rw).status_code == 422


def test_get_lead_includes_extras_and_errors(client, rw, svc):
    lead_id = _lead()
    lead = client.get(f"/api/v1/leads/{lead_id}", headers=rw).json()["lead"]
    assert lead["type"] == "lead"
    assert {"conversion_readiness", "possible_duplicates", "fit"} <= set(lead)
    missing = client.get("/api/v1/leads/999", headers=rw)
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"
    opp = create_deal(create_partner("P"), svc)
    resp = client.get(f"/api/v1/leads/{opp}", headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "not_a_lead"


# ---- update ----

def test_update_lead_fill_empty_only_default(client, rw, svc):
    lead_id = _lead(source="first")
    resp = client.patch(f"/api/v1/leads/{lead_id}", json={"source": "second", "email": "a@b.example"}, headers=rw)
    assert resp.status_code == 200
    lead = resp.json()["lead"]
    assert lead["source"] == "first" and lead["email"] == "a@b.example"
    resp = client.patch(
        f"/api/v1/leads/{lead_id}", json={"source": "second", "fill_empty_only": False}, headers=rw,
    )
    assert resp.json()["lead"]["source"] == "second"


def test_update_lead_tags_owner_and_service(client, rw, svc):
    lead_id = _lead(tags=["a"])
    resp = client.patch(
        f"/api/v1/leads/{lead_id}",
        json={"add_tags": ["B"], "owner_key": "Alice", "service_slug": "consulting"}, headers=rw,
    )
    lead = resp.json()["lead"]
    assert sorted(lead["tags"]) == ["a", "b"] and lead["owner_key"] == "alice"
    resp = client.patch(f"/api/v1/leads/{lead_id}", json={"remove_tags": ["a"]}, headers=rw)
    assert resp.json()["lead"]["tags"] == ["b"]


def test_update_lead_errors(client, rw, svc):
    lead_id = _lead()

    def patch(record_id, body):
        return client.patch(f"/api/v1/leads/{record_id}", json=body, headers=rw)

    assert patch(999, {"source": "x"}).status_code == 404
    opp = create_deal(create_partner("P"), svc)
    assert patch(opp, {"source": "x"}).json()["error"] == "not_a_lead"
    assert patch(lead_id, {"service_slug": "nope"}).json()["error"] == "invalid_service"
    assert patch(lead_id, {"partner_id": 9999}).json()["error"] == "partner_not_found"
    assert patch(lead_id, {"nope": 1}).status_code == 422
    assert patch(lead_id, {"probability": 101}).status_code == 422
    assert patch(lead_id, {"add_tags": ["bad tag!!"]}).json()["error"] == "invalid_tag"


# ---- duplicates ----

def test_find_duplicates_by_lead_and_by_fields(client, rw, svc):
    a = _lead(email="x@dupe.example")
    _lead(company_name="Other", website="https://other.example", email="x@dupe.example")
    assert client.get(f"/api/v1/leads/duplicates?lead_id={a}", headers=rw).json()["matches"]
    assert client.get("/api/v1/leads/duplicates?email=x@dupe.example", headers=rw).json()["matches"]
    empty = client.get("/api/v1/leads/duplicates?email=nobody@nowhere.example", headers=rw)
    assert empty.json() == {"matches": []}
    assert client.get("/api/v1/leads/duplicates?lead_id=999", headers=rw).status_code == 404


# ---- convert ----

def test_convert_lead_creates_partner_and_opportunity(client, rw, svc):
    lead_id = _lead(contact_name="Dana Smith", email="dana@riverstone.example")
    before = len(list_partners())
    resp = client.post(f"/api/v1/leads/{lead_id}/convert", json={
        "service_slug": "consulting", "partner_action": "create", "value_estimate": 500, "note": "ok",
    }, headers=rw)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["opportunity"]["id"] == lead_id and body["opportunity"]["type"] == "opportunity"
    assert body["partner_created"] is True and body["partner"]["id"]
    assert len(list_partners()) > before
    assert get_deal(lead_id)["type"] == "opportunity"
    again = client.post(f"/api/v1/leads/{lead_id}/convert", json={"service_slug": "consulting"}, headers=rw)
    assert again.status_code == 409 and again.json()["error"] == "not_a_lead"


def test_convert_lead_errors(client, rw, svc):
    lead_id = _lead(contact_name="Dana", email="dana@x.example")
    url = f"/api/v1/leads/{lead_id}/convert"
    assert client.post("/api/v1/leads/999/convert", json={}, headers=rw).json() == {"error": "not_found"}
    assert client.post(url, json={}, headers=rw).json()["error"] == "missing_service"
    assert client.post(url, json={"service_slug": "nope"}, headers=rw).json()["error"] == "missing_service"
    assert client.post(url, json={"service_slug": "consulting", "partner_action": "x"}, headers=rw).status_code == 422
    link = client.post(url, json={"service_slug": "consulting", "partner_action": "link", "partner_id": 999}, headers=rw)
    assert link.status_code == 422 and link.json()["error"] == "partner_not_found"
    assert get_deal(lead_id)["type"] == "lead"


def test_convert_lead_duplicate_open_opportunity_is_409_with_deal_id(client, rw, svc):
    partner = create_partner("Dana", email="dana@x.example")
    existing = create_deal(partner, svc)
    lead_id = _lead(contact_name="Dana", email="dana@x.example")
    resp = client.post(f"/api/v1/leads/{lead_id}/convert", json={
        "service_slug": "consulting", "partner_action": "link", "partner_id": partner,
    }, headers=rw)
    assert resp.status_code == 409
    assert resp.json()["error"] == "duplicate_open_opportunity"
    assert resp.json()["blocking"] == {"deal_id": existing}


def test_convert_lead_ambiguous_partner_lists_candidates(client, rw, svc):
    create_partner("Pat", email="pat@dup.example")
    create_partner("Pat", phone="0400111000")
    lead_id = _lead(contact_name="Pat", email="pat@dup.example", phone="0400111000")
    resp = client.post(f"/api/v1/leads/{lead_id}/convert", json={"service_slug": "consulting"}, headers=rw)
    assert resp.status_code == 409 and resp.json()["error"] == "partner_ambiguous"
    assert len(resp.json()["blocking"]["candidates"]) == 2


# ---- merge ----

def test_merge_leads_marks_sources_lost(client, rw, svc):
    create_lost_reason("Merged")
    target = _lead()
    source = _lead(company_name="Dup", website="https://dup.example", email="d@dup.example")
    resp = client.post(f"/api/v1/leads/{target}/merge", json={"source_ids": [source]}, headers=rw)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["target"]["id"] == target and body["merged_ids"] == [source]
    assert get_deal(source)["active"] == 0
    assert get_deal(target)["email"] == "d@dup.example"


def test_merge_leads_errors(client, rw, svc):
    target = _lead()
    url = f"/api/v1/leads/{target}/merge"
    assert client.post(url, json={"source_ids": []}, headers=rw).status_code == 422
    assert client.post(url, json={"source_ids": [0]}, headers=rw).status_code == 422
    assert client.post(url, json={"source_ids": list(range(1, 12))}, headers=rw).status_code == 422
    assert client.post(url, json={"source_ids": [target]}, headers=rw).json()["error"] == "invalid_merge"
    assert client.post("/api/v1/leads/999/merge", json={"source_ids": [target]}, headers=rw).status_code == 404
    missing = client.post(url, json={"source_ids": [999]}, headers=rw)
    assert missing.status_code == 422 and missing.json()["error"] == "source_not_found"
    assert client.post(url, json={}, headers=rw).status_code == 422


# ---- review fixes ----

def test_list_leads_service_fit_due_and_sort_filters(client, rw, svc):
    other = create_service("Other", "other")
    a = _lead(company_name="Alpha", website="https://alpha.example", next_action_date="2020-01-01")
    b = _lead(company_name="Beta", website="https://beta.example", next_action_date="2999-01-01")
    client.patch(f"/api/v1/leads/{a}", json={"service_slug": "consulting"}, headers=rw)
    client.patch(f"/api/v1/leads/{b}", json={"service_slug": "other"}, headers=rw)

    def ids(query):
        return [r["id"] for r in client.get(f"/api/v1/leads{query}", headers=rw).json()["leads"]]

    assert ids("?service_slug=consulting") == [a]
    assert ids("?service_slug=nope") == []
    assert ids("?due_only=true") == [a]
    assert ids("?sort=next_action_date") == [a, b]
    assert ids("?sort=created") == [b, a]
    assert ids("?min_fit=1000") == []
    assert sorted(ids("?min_fit=0")) == [a, b]
    assert other


def test_update_lead_null_clears_with_fill_empty_only_false(client, rw, svc):
    lead_id = _lead(source="first", tags=["a"])
    kept = client.patch(f"/api/v1/leads/{lead_id}", json={"source": None}, headers=rw)
    assert kept.status_code == 200 and kept.json()["lead"]["source"] == "first"  # default never clears
    cleared = client.patch(f"/api/v1/leads/{lead_id}", json={"source": None, "fill_empty_only": False}, headers=rw)
    assert cleared.json()["lead"]["source"] is None
    assert client.patch(f"/api/v1/leads/{lead_id}", json={"tags": ["x", "y"]}, headers=rw).json()["lead"]["tags"] == ["x", "y"]
    assert client.patch(f"/api/v1/leads/{lead_id}", json={"tags": None}, headers=rw).json()["lead"]["tags"] == []


def test_lead_dates_and_lengths_are_validated(client, rw, svc):
    lead_id = _lead()
    url = f"/api/v1/leads/{lead_id}"
    for field in ("next_action_date", "expected_close"):
        for bad in ("notadate", "2026-13-01", "20260101", "2026-1-1"):
            resp = client.patch(url, json={field: bad}, headers=rw)
            assert resp.status_code == 422 and resp.json()["error"] == "invalid_date", (field, bad)
    ok = client.patch(url, json={"next_action_date": "2026-02-03", "expected_close": "2026-03-04"}, headers=rw)
    assert ok.status_code == 200 and ok.json()["lead"]["next_action_date"] == "2026-02-03"
    assert client.patch(url, json={"next_action": "x" * 501}, headers=rw).status_code == 422
    assert client.patch(url, json={"next_action_date": "x" * 100000}, headers=rw).json()["error"] == "invalid_date"
    bad = client.post(f"{url}/convert", json={"service_slug": "consulting", "next_action_date": "garbage"}, headers=rw)
    assert bad.json()["error"] == "invalid_date"


def test_convert_validates_input_and_applies_owner(client, rw, svc):
    lead_id = _lead(contact_name="Dana", email="dana@x.example")
    url = f"/api/v1/leads/{lead_id}/convert"
    base = {"service_slug": "consulting", "partner_action": "create"}
    assert client.post(url, json={**base, "stage": "bogus"}, headers=rw).json()["error"] == "invalid_stage"
    assert client.post(url, json={**base, "offer_id": 999}, headers=rw).json()["error"] == "invalid_offer"
    assert client.post(url, json={**base, "probability": 500}, headers=rw).status_code == 422
    assert client.post(url, json={**base, "priority": 4}, headers=rw).status_code == 422
    assert get_deal(lead_id)["type"] == "lead"
    resp = client.post(url, json={**base, "owner_key": "Alice", "priority": 2, "probability": 30}, headers=rw)
    opp = resp.json()["opportunity"]
    assert opp["owner_key"] == "alice" and opp["priority"] == 2 and opp["probability"] == 30


def test_iso_date_survives_strict_models():
    from pydantic import ValidationError
    from app.routers.api_common import ApiModel, IsoDate

    class Strict(ApiModel):
        model_config = {**ApiModel.model_config, "strict": True}
        when: IsoDate | None = None

    assert Strict(when="2026-01-02").when == "2026-01-02"
    assert Strict(when="").when == ""
    with pytest.raises(ValidationError):
        Strict(when="2026-02-30")
    with pytest.raises(ValidationError):
        Strict(when=20260102)


def test_merge_rejects_source_on_another_partner(client, rw, svc):
    a, b = create_partner("Alpha Co", is_company=True), create_partner("Beta Co", is_company=True)
    target = _lead(partner_id=a)
    other = _lead(company_name="Other", website="https://o.example", partner_id=b)
    resp = client.post(f"/api/v1/leads/{target}/merge", json={"source_ids": [other]}, headers=rw)
    assert resp.status_code == 409
    assert resp.json()["error"] == "partner_mismatch"
    assert resp.json()["blocking"] == {"source_ids": [other], "partner_id": a}
    assert get_deal(other)["active"] == 1
    assert get_deal(target)["partner_id"] == a and get_deal(target)["company_name"] == "Riverstone Dental"
    assert get_deal(target)["website"] == "https://riverstonedental.example"
    # target without a partner: two sources on different partners still clash
    bare = _lead(company_name="Bare", website="https://bare.example")
    on_a = _lead(company_name="OnA", website="https://a.example", partner_id=a)
    resp = client.post(f"/api/v1/leads/{bare}/merge", json={"source_ids": [on_a, other]}, headers=rw)
    assert resp.status_code == 409 and resp.json()["blocking"] == {"source_ids": [other, on_a], "partner_id": b}


def test_merge_lead_into_opportunity_of_another_partner_rejected(client, rw, svc):
    a, b = create_partner("Alpha Co", is_company=True), create_partner("Beta Co", is_company=True)
    opp = create_deal(a, svc)
    other = _lead(partner_id=b)
    resp = client.post(f"/api/v1/leads/{opp}/merge", json={"source_ids": [other]}, headers=rw)
    assert resp.status_code == 409 and resp.json()["blocking"] == {"source_ids": [other], "partner_id": a}


def test_merge_same_partner_or_no_partner_still_works(client, rw, svc):
    a = create_partner("Alpha Co", is_company=True)
    target = _lead(partner_id=a)
    same = _lead(company_name="Same", website="https://s.example", partner_id=a)
    none = _lead(company_name="None", website="https://n.example")
    resp = client.post(f"/api/v1/leads/{target}/merge", json={"source_ids": [same, none]}, headers=rw)
    assert resp.status_code == 200, resp.text
    unattached = _lead(company_name="Free", website="https://f.example")
    other = _lead(company_name="P", website="https://p.example", partner_id=a)
    resp = client.post(f"/api/v1/leads/{unattached}/merge", json={"source_ids": [other]}, headers=rw)
    assert resp.status_code == 200, resp.text
