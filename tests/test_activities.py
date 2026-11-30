from app.services.partners import create_partner
from app.services.activities import log_activity, list_activities_for_partner, list_activities_for_deal


def test_log_and_list_activity(db):
    pid = create_partner("Jane Doe")
    log_activity(pid, "call", "Left a voicemail")
    log_activity(pid, "note", "Phone off, no contact")

    activities = list_activities_for_partner(pid)
    assert len(activities) == 2
    assert activities[0]["body"] == "Phone off, no contact"  # most recent first


def test_invalid_type_falls_back_to_note(db):
    pid = create_partner("Jane Doe")
    log_activity(pid, "not-a-real-type", "something")
    assert list_activities_for_partner(pid)[0]["type"] == "note"


def test_deal_scoped_activity(db):
    pid = create_partner("Jane Doe")
    log_activity(pid, "note", "unrelated to any deal")
    log_activity(pid, "note", "about deal 1", deal_id=1)

    assert len(list_activities_for_deal(1)) == 1
    assert len(list_activities_for_partner(pid)) == 2


def test_web_add_activity_on_missing_partner_redirects(logged_in_client):
    from app.services.auth import generate_csrf_token
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    resp = logged_in_client.post(
        "/contacts/partners/999/activities", data={"csrf_token": token, "body": "hi"}, follow_redirects=False,
    )
    assert resp.status_code == 303 and resp.headers["location"] == "/contacts/partners"
    partner_id = create_partner("Jane")
    ok = logged_in_client.post(
        f"/contacts/partners/{partner_id}/activities", data={"csrf_token": token, "body": "hi"}, follow_redirects=False,
    )
    assert ok.status_code == 303 and len(list_activities_for_partner(partner_id)) == 1
