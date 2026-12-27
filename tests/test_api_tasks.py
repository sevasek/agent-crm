import pytest

from app.services import api_keys
from app.services.activities import list_activities_for_deal
from app.services.auth import create_user
from app.services.catalog import create_service
from app.services.deals import create_deal
from app.services.delegated_tasks import get_task
from app.services.partners import create_partner


class FakeResponse:
    def __init__(self, status_code=200):
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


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
def deal_id(db):
    return create_deal(create_partner("Acme Retail", is_company=True, phone="0400111222"),
                       create_service("Consulting", "consulting"))


@pytest.fixture()
def webhook(monkeypatch):
    calls = []

    def fake_post(url, json=None, headers=None, timeout=None, **kwargs):
        calls.append(json)
        return FakeResponse()

    monkeypatch.setenv("TASK_WEBHOOK_URL", "http://agent.test/tasks")
    monkeypatch.setattr("app.services.delegated_tasks.httpx.post", fake_post)
    return calls


def _create(client, rw, deal_id, **extra):
    return client.post("/api/v1/delegated-tasks", headers=rw,
                       json={"deal_id": deal_id, "title": "Send reminder", **extra})


# ---- auth ----

def test_scopes_gate_task_routes(client, keys, deal_id, monkeypatch):
    monkeypatch.setenv("CRM_API_KEY", "legacy")
    task_id = _create(client, keys["write"], deal_id).json()["task"]["id"]
    assert client.get("/api/v1/delegated-tasks").status_code == 401
    assert client.get("/api/v1/delegated-tasks", headers={"X-API-Key": "legacy"}).status_code == 401
    assert client.get("/api/v1/delegated-tasks", headers=keys["read"]).status_code == 200
    assert client.get(f"/api/v1/delegated-tasks/{task_id}", headers=keys["read"]).status_code == 200
    for method, url, body in (
        ("post", "/api/v1/delegated-tasks", {"deal_id": deal_id, "title": "X"}),
        ("patch", f"/api/v1/delegated-tasks/{task_id}", {"brief": "x"}),
        ("post", f"/api/v1/delegated-tasks/{task_id}/complete", None),
    ):
        kwargs = {"json": body} if body else {}
        denied = getattr(client, method)(url, headers=keys["read"], **kwargs)
        assert denied.status_code == 403 and denied.json() == {"error": "insufficient_scope"}
        assert getattr(client, method)(url, **kwargs).status_code == 401
    assert get_task(task_id)["status"] != "done"


# ---- create ----

def test_create_defaults_and_is_idempotent(client, rw, deal_id):
    first = _create(client, rw, deal_id, due_date="2026-09-16", created_by="sales-agent")
    assert first.status_code == 201
    body = first.json()
    assert body["status"] == "created"
    assert body["task"]["owner"] == "agent" and body["task"]["status"] == "delegated"
    assert body["task"]["due_date"] == "2026-09-16" and body["task"]["created_by"] == "sales-agent"
    assert body["partner"]["name"] == "Acme Retail"
    assert body["webhook"]["reason"] == "webhook_unconfigured"

    again = _create(client, rw, deal_id)
    assert again.status_code == 200
    assert again.json()["status"] == "existing" and again.json()["task"]["id"] == body["task"]["id"]


def test_create_for_another_owner_is_proposed(client, rw, deal_id):
    task = _create(client, rw, deal_id, owner="Sales Agent").json()["task"]
    assert task["owner"] == "sales-agent" and task["status"] == "proposed"


def test_create_fires_webhook_once(client, rw, deal_id, webhook):
    body = _create(client, rw, deal_id).json()
    assert body["webhook"]["notified"] is True
    assert [c["task_id"] for c in webhook] == [body["task"]["id"]]
    assert _create(client, rw, deal_id).json()["webhook"]["reason"] == "already_notified"
    assert len(webhook) == 1


def test_create_for_non_agent_owner_sends_no_webhook(client, rw, deal_id, webhook):
    _create(client, rw, deal_id, owner="alice")
    assert webhook == []


@pytest.mark.parametrize("extra,error", [
    ({"owner": "!!!"}, "invalid_owner"),
    ({"status": "bogus"}, "invalid_status"),
    ({"due_date": "next week"}, "invalid_due_date"),
    ({"title": "   "}, "title_required"),
])
def test_create_validation(client, rw, deal_id, extra, error):
    resp = _create(client, rw, deal_id, **extra)
    assert resp.status_code == 422 and resp.json()["error"] == error
    assert client.get("/api/v1/delegated-tasks", headers=rw).json()["tasks"] == []


def test_create_unknown_deal_and_unknown_field(client, rw):
    gone = client.post("/api/v1/delegated-tasks", headers=rw, json={"deal_id": 9999, "title": "X"})
    assert gone.status_code == 422 and gone.json()["error"] == "deal_not_found"
    extra = client.post("/api/v1/delegated-tasks", headers=rw,
                        json={"deal_id": 1, "title": "X", "owner_key": "a"})
    assert extra.status_code == 422 and extra.json()["error"] == "validation_error"
    assert client.post("/api/v1/delegated-tasks", headers=rw, json={"title": "X"}).status_code == 422


# ---- read / list ----

def test_list_filters_and_pages(client, rw, keys, deal_id):
    other_deal = create_deal(create_partner("Other"), create_service("Audit", "audit"))
    a = _create(client, rw, deal_id, title="A", due_date="2020-01-01").json()["task"]["id"]
    b = _create(client, rw, deal_id, title="B", owner="alice", due_date="2999-01-01").json()["task"]["id"]
    c = _create(client, rw, other_deal, title="C").json()["task"]["id"]

    def ids(query):
        resp = client.get(f"/api/v1/delegated-tasks{query}", headers=keys["read"])
        assert resp.status_code == 200
        return [t["id"] for t in resp.json()["tasks"]]

    assert ids("") == [a, b, c]  # due date first, undated last
    assert ids("?owner=agent&status=delegated") == [a, c]
    assert ids("?owner=alice") == [b]
    assert ids("?status=proposed") == [b]
    assert ids(f"?deal_id={deal_id}") == [a, b]
    assert ids("?due_only=true") == [a]
    page = client.get("/api/v1/delegated-tasks?limit=2", headers=keys["read"]).json()
    assert len(page["tasks"]) == 2 and page["has_more"] is True
    bad = client.get("/api/v1/delegated-tasks?status=bogus", headers=keys["read"])
    assert bad.status_code == 422 and bad.json()["error"] == "validation_error"
    assert ids("?status=PROPOSED") == [b]
    bad = client.get("/api/v1/delegated-tasks?owner=!!!", headers=keys["read"])
    assert bad.status_code == 422 and bad.json()["error"] == "invalid_owner"
    assert client.get("/api/v1/delegated-tasks?nope=1", headers=keys["read"]).status_code == 422


def test_read_includes_webhook_log_partner_and_deal(client, rw, keys, deal_id):
    task_id = _create(client, rw, deal_id).json()["task"]["id"]
    got = client.get(f"/api/v1/delegated-tasks/{task_id}", headers=keys["read"]).json()
    assert got["task"]["webhook"]["last_error"] == "webhook_unconfigured"
    assert got["partner"]["name"] == "Acme Retail"
    assert got["deal"]["id"] == deal_id
    missing = client.get("/api/v1/delegated-tasks/9999", headers=keys["read"])
    assert missing.status_code == 404 and missing.json()["error"] == "not_found"


# ---- update ----

def test_update_fields_and_clears(client, rw, deal_id):
    task_id = _create(client, rw, deal_id, brief="Do it", due_date="2026-09-16").json()["task"]["id"]
    url = f"/api/v1/delegated-tasks/{task_id}"
    resp = client.patch(url, headers=rw, json={"title": "New", "brief": None, "due_date": None, "owner": "Bob"})
    assert resp.status_code == 200
    task = resp.json()["task"]
    assert task["title"] == "New" and task["brief"] is None and task["due_date"] is None
    assert task["owner"] == "bob"


def test_update_to_delegated_fires_webhook_once(client, rw, deal_id, webhook):
    task_id = _create(client, rw, deal_id, status="proposed").json()["task"]["id"]
    assert webhook == []
    url = f"/api/v1/delegated-tasks/{task_id}"
    resp = client.patch(url, headers=rw, json={"status": "delegated"})
    assert resp.json()["webhook"]["notified"] is True and len(webhook) == 1
    client.patch(url, headers=rw, json={"brief": "again"})
    assert len(webhook) == 1


def test_update_errors(client, rw, deal_id):
    task_id = _create(client, rw, deal_id).json()["task"]["id"]
    url = f"/api/v1/delegated-tasks/{task_id}"
    assert client.patch("/api/v1/delegated-tasks/9999", headers=rw, json={"brief": "x"}).status_code == 404
    assert client.patch(url, headers=rw, json={}).json()["error"] == "no_fields"
    assert client.patch(url, headers=rw, json={"status": "bogus"}).json()["error"] == "invalid_status"
    assert client.patch(url, headers=rw, json={"owner": "!!!"}).json()["error"] == "invalid_owner"
    assert client.patch(url, headers=rw, json={"due_date": "soon"}).json()["error"] == "invalid_due_date"
    assert client.patch(url, headers=rw, json={"title": " "}).json()["error"] == "title_required"
    for field in ("title", "status", "owner"):
        resp = client.patch(url, headers=rw, json={field: None})
        assert resp.status_code == 422 and resp.json()["error"] == "validation_error", field
    assert get_task(task_id)["title"] == "Send reminder"


# ---- complete ----

def test_complete_writes_notes_and_timeline_once(client, rw, keys, deal_id):
    task_id = _create(client, rw, deal_id).json()["task"]["id"]
    url = f"/api/v1/delegated-tasks/{task_id}/complete"
    done = client.post(url, headers=rw, json={"result_notes": "Reminder emailed."})
    assert done.status_code == 200
    assert done.json()["task"]["status"] == "done" and done.json()["task"]["result_notes"] == "Reminder emailed."
    notes = [a for a in list_activities_for_deal(deal_id) if a["type"] == "note"]
    assert len(notes) == 1 and "Reminder emailed." in notes[0]["body"]

    assert client.post(url, headers=rw).status_code == 200  # no body, idempotent
    assert len([a for a in list_activities_for_deal(deal_id) if a["type"] == "note"]) == 1
    assert client.get("/api/v1/delegated-tasks?owner=agent&status=delegated", headers=keys["read"]).json()["tasks"] == []


def test_complete_missing_task_is_404(client, rw):
    assert client.post("/api/v1/delegated-tasks/9999/complete", headers=rw).status_code == 404


def test_json_true_is_not_a_deal_id(client, rw, deal_id):
    assert deal_id == 1  # true would otherwise be read as deal 1
    resp = client.post("/api/v1/delegated-tasks", headers=rw, json={"deal_id": True, "title": "X"})
    assert resp.status_code == 422 and resp.json()["error"] == "validation_error"
    assert client.get("/api/v1/delegated-tasks", headers=rw).json()["tasks"] == []


def test_due_date_message_names_accepted_form(client, rw, deal_id):
    resp = _create(client, rw, deal_id, due_date="soon")
    assert "such as" in resp.json()["message"]
    assert _create(client, rw, deal_id, title="Slash", due_date="2026/12/01").json()["task"]["due_date"] == "2026-12-01"
