"""A lone surrogate in any /api/v1 text field is refused, not a 500."""
import json

import pytest

from app.services.api_keys import create_api_key
from app.services.auth import create_user

BAD = "\ud800"


@pytest.fixture()
def admin(db):
    user_id = create_user("api@example.com", "API User", "password123")
    key = create_api_key(user_id, "admin", scope="admin")[1]
    return {"X-API-Key": key, "Content-Type": "application/json"}


def _send(client, headers, path, body, method="POST"):
    # json.dumps writes the surrogate as the escape \ud800, as a caller would.
    return client.request(method, path, content=json.dumps(body), headers=headers)


@pytest.mark.parametrize("path, body", [
    ("/api/v1/deals", {"partner_id": 1, "stage": BAD}),
    ("/api/v1/deals", {"partner_id": 1, "tags": ["ok", BAD]}),
    ("/api/v1/deals", {"partner_id": 1, "custom_fields": {BAD: "x"}}),
    ("/api/v1/deals", {"partner_id": 1, BAD: "unknown field"}),
    ("/api/v1/partners", {"name": "Acme", "industry": BAD}),
    ("/api/v1/stages", {"key": BAD, "label": "Demo"}),
])
def test_invalid_unicode_is_a_422(client, admin, path, body):
    response = _send(client, admin, path, body)
    assert response.status_code == 422, response.text
    assert response.json()["error"] == "validation_error"


def test_ingest_marks_only_the_bad_lead_invalid(client, admin):
    response = _send(client, admin, "/api/v1/leads", {"leads": [
        {"company_name": f"Bad {BAD}", "email": f"{BAD}@example.com"},
        {"company_name": "Good Cafe"},
    ]})
    assert response.status_code == 200, response.text
    assert [r["status"] for r in response.json()["results"]] == ["invalid", "created"]
