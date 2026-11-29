import pytest

from app.services import api_keys
from app.services.auth import create_user
from app.services.partner_metrics import list_snapshots
from app.services.partners import create_partner

URL = "/api/v1/partner-metrics"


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
def company(db):
    return create_partner("Acme Dental", is_company=True)


def _snap(partner_id, key="google-rating", value=4.2, **extra):
    return {"partner_id": partner_id, "metric_key": key, "numeric_value": value,
            "source": "google-maps", **extra}


def _record(client, rw, *snapshots):
    return client.post(URL, headers=rw, json={"snapshots": list(snapshots)})


def _list(client, keys, partner_id, query=""):
    return client.get(f"/api/v1/partners/{partner_id}/metrics{query}", headers=keys["read"])


# ---- auth ----

def test_scopes_gate_metric_routes(client, keys, company, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    url = f"/api/v1/partners/{company}/metrics"
    assert client.get(url).status_code == 401
    assert client.get(url, headers={"X-API-Key": "legacy"}).status_code == 401
    assert client.get(url, headers=keys["read"]).status_code == 200
    body = {"snapshots": [_snap(company)]}
    denied = client.post(URL, headers=keys["read"], json=body)
    assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
    assert client.post(URL, json=body).status_code == 401
    assert list_snapshots(company)[0] == []
    assert client.post(URL, headers=keys["write"], json=body).status_code == 201


# ---- record and list ----

def test_record_normalises_and_keeps_history(client, rw, keys, company):
    resp = _record(client, rw, _snap(company, "Google-Rating", 4.2, source="Google-Maps", captured_at="2026-01-01"))
    assert resp.status_code == 201
    row = resp.json()["snapshots"][0]
    assert row["metric_key"] == "google-rating" and row["source"] == "google-maps"
    assert row["numeric_value"] == 4.2 and row["captured_at"] == "2026-01-01T00:00:00"

    _record(client, rw, _snap(company, "google-rating", 4.8, captured_at="2026-06-01T10:00:00Z"))
    history = _list(client, keys, company, "?metric_key=google-rating").json()
    assert [r["numeric_value"] for r in history["snapshots"]] == [4.8, 4.2]
    assert [r["numeric_value"] for r in history["latest"]] == [4.8]
    assert history["has_more"] is False and history["partner_id"] == company


def test_text_only_snapshot_and_integer_values(client, rw, company):
    rows = _record(
        client, rw,
        {"partner_id": company, "metric_key": "ads-in-library", "source": "ad-library", "text_value": "3 live ads"},
        _snap(company, "google-review-count", 312),
    ).json()["snapshots"]
    assert rows[0]["numeric_value"] is None and rows[0]["text_value"] == "3 live ads"
    assert rows[1]["numeric_value"] == 312 and isinstance(rows[1]["numeric_value"], int)


def test_list_filters_and_latest_only(client, rw, keys, company):
    _record(
        client, rw,
        _snap(company, "google-rating", 4.2, captured_at="2026-01-01"),
        _snap(company, "google-rating", 4.8, captured_at="2026-08-01T09:00:00Z"),
        _snap(company, "google-review-count", 312, captured_at="2026-02-01"),
        _snap(company, "google-review-count", 340, captured_at="2026-08-01T12:00:00Z"),
    )
    newest = _list(client, keys, company, "?latest_only=true").json()
    assert len(newest["snapshots"]) == 2 and len(_list(client, keys, company).json()["snapshots"]) == 4
    assert {r["numeric_value"] for r in newest["snapshots"]} == {4.8, 340}
    day = _list(client, keys, company, "?captured_after=2026-08-01&captured_before=2026-08-01&latest_only=true").json()
    assert {r["metric_key"]: r["numeric_value"] for r in day["snapshots"]} == {
        "google-rating": 4.8, "google-review-count": 340,
    }
    only_old = _list(client, keys, company, "?captured_before=2026-03-01").json()
    assert [r["numeric_value"] for r in only_old["snapshots"]] == [312, 4.2]
    assert len(_list(client, keys, company).json()["snapshots"]) == 4

    page = _list(client, keys, company, "?limit=3").json()
    assert len(page["snapshots"]) == 3 and page["has_more"] is True
    assert len(page["latest"]) == 2  # latest is not paged
    rest = _list(client, keys, company, "?limit=3&offset=3").json()
    assert len(rest["snapshots"]) == 1 and rest["has_more"] is False


def test_list_errors(client, keys, company):
    assert _list(client, keys, 9999).status_code == 404
    bad = _list(client, keys, company, "?captured_after=yesterday")
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_captured_at"
    bad = _list(client, keys, company, "?metric_key=Not%20A%20Key")
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_metric_key"
    assert _list(client, keys, company, "?latest_only=maybe").status_code == 422
    assert _list(client, keys, company, "?nope=1").status_code == 422


def test_partner_metrics_are_per_partner(client, rw, keys, company):
    person = create_partner("Pat", parent_id=company)
    _record(client, rw, _snap(company))
    assert _list(client, keys, person).json()["snapshots"] == []
    assert len(_list(client, keys, company).json()["snapshots"]) == 1


# ---- batch semantics ----

def test_batch_covers_several_partners(client, rw, keys, company):
    other = create_partner("Other Co", is_company=True)
    resp = _record(client, rw, _snap(company), _snap(other, value=3.9))
    assert resp.status_code == 201 and len(resp.json()["snapshots"]) == 2
    assert _list(client, keys, other).json()["snapshots"][0]["numeric_value"] == 3.9


def test_batch_is_all_or_nothing(client, rw, company):
    resp = _record(client, rw, _snap(company, value=5), _snap(99999, value=1))
    assert resp.status_code == 422
    assert resp.json()["error"] == "partner_not_found" and resp.json()["index"] == 1
    assert resp.json()["partner_id"] == 99999
    assert list_snapshots(company)[0] == []

    resp = _record(client, rw, _snap(company, value=5), _snap(company, "Not A Key"))
    assert resp.json()["error"] == "invalid_metric_key" and resp.json()["index"] == 1
    assert list_snapshots(company)[0] == []


@pytest.mark.parametrize("snapshot,error", [
    ({"metric_key": "google-rating", "source": "google-maps"}, "invalid_value"),
    ({"metric_key": "google-rating", "source": "google-maps", "numeric_value": 1, "captured_at": "never"}, "invalid_captured_at"),
    ({"metric_key": "google-rating", "source": "Bad Source!", "numeric_value": 1}, "invalid_source"),
])
def test_record_validation(client, rw, company, snapshot, error):
    resp = _record(client, rw, {"partner_id": company, **snapshot})
    assert resp.status_code == 422 and resp.json()["error"] == error and resp.json()["index"] == 0


def test_batch_size_limits(client, rw, company):
    assert _record(client, rw).json()["error"] == "empty_snapshots"
    resp = _record(client, rw, *[_snap(company, value=n) for n in range(51)])
    assert resp.status_code == 422 and resp.json()["error"] == "too_many_snapshots"
    assert list_snapshots(company)[0] == []
    assert _record(client, rw, *[_snap(company, value=n) for n in range(50)]).status_code == 201


def test_body_shape_is_validated(client, rw, company):
    for body in ({}, {"snapshots": [{"partner_id": company}]}, {"snapshots": [{**_snap(company), "extra": 1}]},
                 {"snapshots": [_snap(company, value="abc")]}, {"snapshots": "x"}):
        resp = client.post(URL, headers=rw, json=body)
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error", body


def test_error_bodies_omit_null_extras(client, rw, company):
    empty = _record(client, rw).json()
    assert empty["error"] == "empty_snapshots" and "index" not in empty
    zero = client.post(URL, headers=rw, json={"snapshots": [_snap(0)]})
    assert zero.status_code == 422 and zero.json()["error"] == "validation_error"


def test_json_true_is_not_a_number(client, rw, company):
    assert company == 1  # true would otherwise be read as partner 1
    for snapshot in (_snap(True), _snap(company, value=True)):
        resp = client.post(URL, headers=rw, json={"snapshots": [snapshot]})
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error"
    assert list_snapshots(company)[0] == []
    assert _record(client, rw, _snap(company, value=5)).json()["snapshots"][0]["numeric_value"] == 5
