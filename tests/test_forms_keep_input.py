"""A rejected form comes back with everything the user typed (#273), and a
next-action date is never cleared without saying so (#264, #265)."""
from html.parser import HTMLParser

import pytest

from app.database import get_db
from app.services.auth import generate_csrf_token
from app.services.catalog import create_service, get_service, update_service
from app.services.deal_fields import define_field, save_values
from app.services.deals import create_deal, get_deal, list_deals
from app.services.lead_records import create_lead, get_lead
from app.services.offers import create_offer
from app.services.partners import create_partner, get_partner


class _Form(HTMLParser):
    """The values a browser would submit from the form with this action, plus
    the ids/names of its inputs marked invalid."""

    def __init__(self, action):
        super().__init__()
        self.action, self.inside = action, False
        self.values, self.invalid, self.described = {}, set(), set()
        self.select = self.textarea = None

    def add(self, name, value):
        self.values.setdefault(name, []).append(value)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.inside = a.get("action") == self.action
        if not self.inside:
            return
        if a.get("aria-invalid") == "true":
            self.invalid.add(a["name"])
            self.described.add(a.get("aria-describedby"))
        if tag == "input" and a.get("name"):
            if a.get("type") != "checkbox" or "checked" in a:
                self.add(a["name"], a.get("value", "on" if a.get("type") == "checkbox" else ""))
        elif tag == "select":
            self.select = (a["name"], [])
        elif tag == "option" and self.select:
            self.select[1].append((a.get("value") or "", "selected" in a))
        elif tag == "textarea":
            self.textarea = [a["name"], ""]

    def handle_data(self, data):
        if self.textarea:
            self.textarea[1] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self.inside = False
        elif tag == "select" and self.select:
            name, options = self.select
            chosen = [value for value, selected in options if selected]
            self.add(name, chosen[-1] if chosen else options[0][0])
            self.select = None
        elif tag == "textarea" and self.textarea:
            self.add(*self.textarea)
            self.textarea = None


def _parse(html, action):
    form = _Form(action)
    form.feed(html)
    assert form.values, f"no form posting to {action}"
    form.values.pop("csrf_token", None)
    return form


def _rejected(client, url, data, field):
    """Post `data`, expect a 400 whose form still holds all of it, with the
    error tied to `field`. Returns the page."""
    token = generate_csrf_token(client.cookies.get("session"))
    resp = client.post(url, data={"csrf_token": token, **data}, follow_redirects=False)
    assert resp.status_code == 400, resp.text[:300]
    form = _parse(resp.text, url)
    for name, value in data.items():
        want = value if isinstance(value, list) else [value]
        got = form.values.get(name, [])
        if len(want) > 1:  # ticked boxes follow a hidden empty input
            got, want = [v for v in got if v], [v for v in want if v]
        assert got == want, name
    fields = {field} if isinstance(field, str) else set(field)
    assert form.invalid == fields
    assert all("form-error" in ids.split() for ids in form.described)
    assert 'id="form-error"' in resp.text
    return resp.text


@pytest.fixture()
def world(db):
    other = create_partner("Other Person", email="other@example.com")
    partner = create_partner("Jane Doe", email="jane@example.com")
    consulting = create_service("Consulting", "consulting")
    training = create_service("Training", "training")
    offer = create_offer("Starter", service_id=consulting)[0]["id"]
    training_offer = create_offer("Course", service_id=training)[0]["id"]
    for label, type_, choices in (
        ("Child", "text", None), ("Notes", "long_text", None), ("Age", "number", None),
        ("Birthday", "date", None), ("Paid", "yes_no", None),
        ("Room", "choice", "Red\nBlue"), ("Days", "multi_choice", "Mon\nTue\nWed"),
    ):
        _field, error = define_field(label=label, type=type_, choices=choices)
        assert error is None
    define_field(label="Level", type="text", service_ids=[training])
    return {
        "partner": partner, "consulting": consulting, "training": training,
        "offer": offer, "training_offer": training_offer,
        "parent": create_deal(partner, training),
        "other_parent": create_deal(other, consulting),
    }


def _typed(world, **changes):
    return {
        "service_id": str(world["consulting"]), "source": 'a "quoted" source',
        "value_estimate": "1234", "pain_points": "Long <pain>\nsecond line", "goals": "Big goals",
        "next_action": "Call back", "next_action_date": "2027-02-03",
        "owner_key": "alice", "external_ref": "ref-9",
        "parent_deal_id": str(world["parent"]), "tags": "vip, referral",
        "cf_child": "Sam", "cf_notes": "Likes blue\nand red", "cf_age": "7",
        "cf_birthday": "2020-05-06", "cf_paid": "no", "cf_room": "Blue",
        "cf_days": ["", "Mon", "Wed"],
        **changes,
    }


# (changed values, field the error is about, part of the message). "$x" is
# replaced by world["x"].
_SHARED_ERRORS = {
    "tag": ({"tags": "vip, bad tag!!"}, "tags", "tag"),
    "parent of another partner": ({"parent_deal_id": "$other_parent"}, "parent_deal_id", "Parent deal"),
    "custom number": ({"cf_age": "seven"}, "cf_age", "Age"),
    "custom date": ({"cf_birthday": "soon"}, "cf_birthday", "Birthday"),
    "custom choice": ({"cf_room": "Green"}, "cf_room", "Room"),
    "custom multi-choice": ({"cf_days": ["", "Mon", "Sun"]}, "cf_days", "Days"),
}


def _case(world, case):
    changes, field, message = case
    return {
        k: str(world[v[1:]]) if isinstance(v, str) and v.startswith("$") else v
        for k, v in changes.items()
    }, field, message


@pytest.mark.parametrize("case", [
    *_SHARED_ERRORS.values(),
    ({"partner_id": ""}, "partner_id", "Pick a partner."),
    ({"service_id": ""}, "service_id", "Pick a service."),
    ({"partner_id": "", "service_id": ""}, ("partner_id", "service_id"), "Pick a partner and a service."),
    ({"cf_level": "Advanced"}, "cf_level", "Level"),
], ids=[*_SHARED_ERRORS, "no partner", "no service", "neither", "custom field of another service"])
def test_new_deal_keeps_input_on_every_error(logged_in_client, world, case):
    changes, field, message = _case(world, case)
    before = len(list_deals())
    data = _typed(world, partner_id=str(world["partner"]), cf_level="")
    html = _rejected(logged_in_client, "/crm/deals/new", {**data, **changes}, field)
    assert message in html
    assert len(list_deals()) == before


def test_new_deal_keeps_input_when_a_required_custom_field_is_empty(logged_in_client, world):
    define_field("child", required=True)
    data = _typed(world, partner_id=str(world["partner"]), cf_child="")
    html = _rejected(logged_in_client, "/crm/deals/new", data, "cf_child")
    assert "Child is required." in html


@pytest.mark.parametrize("case", [
    *_SHARED_ERRORS.values(),
    ({"offer_id": "$training_offer"}, "offer_id", "different service"),
    ({"service_id": "$training"}, "offer_id", "different service"),
    ({"service_id": "$inactive", "offer_id": ""}, "service_id", "not active"),
], ids=[*_SHARED_ERRORS, "offer of another service", "new service keeps old offer", "inactive service"])
def test_edit_deal_keeps_input_on_every_error(logged_in_client, world, case):
    world["inactive"] = create_service("Retired", "retired")
    update_service(world["inactive"], active=0)
    deal_id = create_deal(
        world["partner"], world["consulting"], source="saved source", pain_points="saved pain",
        goals="saved goals", value_estimate=5, next_action="saved", next_action_date="2026-01-01",
        tags=["saved"],
    )
    save_values(deal_id, {"child": "Saved", "days": ["Tue"]})
    changes, field, message = _case(world, case)
    data = _typed(world, offer_id=str(world["offer"]))
    html = _rejected(logged_in_client, f"/crm/deals/{deal_id}/edit", {**data, **changes}, field)
    assert message in html
    assert get_deal(deal_id)["pain_points"] == "saved pain"


def test_edit_deal_keeps_cleared_fields_cleared(logged_in_client, world):
    """An emptied field must not come back with its saved value."""
    deal_id = create_deal(
        world["partner"], world["consulting"], source="saved", goals="saved", tags=["saved"],
        offer_id=world["offer"], parent_deal_id=world["parent"], next_action_date="2026-01-01",
    )
    save_values(deal_id, {"child": "Saved", "days": ["Tue"], "age": 3})
    data = _typed(
        world, source="", goals="", tags="", offer_id="", parent_deal_id="",
        next_action_date="", cf_child="", cf_days="", cf_age="x",
    )
    _rejected(logged_in_client, f"/crm/deals/{deal_id}/edit", data, "cf_age")


def test_edit_deal_keeps_input_when_the_parent_would_make_a_cycle(logged_in_client, world):
    deal_id = create_deal(world["partner"], world["consulting"])
    child = create_deal(world["partner"], world["training"], parent_deal_id=deal_id)
    data = _typed(world, offer_id="", parent_deal_id=str(child))
    html = _rejected(logged_in_client, f"/crm/deals/{deal_id}/edit", data, "parent_deal_id")
    assert "cycle" in html


@pytest.mark.parametrize("field,message", [
    ("parent_deal_id", "That parent deal does not exist."), ("offer_id", "No offer with id 99999."),
])
def test_deal_forms_keep_the_rest_when_a_pick_no_longer_exists(logged_in_client, world, field, message):
    """A select can't show a row that is gone: it goes back to none."""
    deal_id = create_deal(world["partner"], world["consulting"])
    for url in ("/crm/deals/new", f"/crm/deals/{deal_id}/edit"):
        if url.endswith("new") and field == "offer_id":
            continue  # no offer on the new form
        data = _typed(world, partner_id=str(world["partner"]), offer_id="")
        resp = logged_in_client.post(url, data={
            "csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
            **data, field: "99999",
        })
        form = _parse(resp.text, url)
        assert resp.status_code == 400 and message in resp.text
        assert form.invalid == {field} and form.values[field] == [""]
        assert form.values["goals"] == ["Big goals"] and form.values["cf_child"] == ["Sam"]


def test_edit_deal_blank_service_falls_back_to_the_saved_one(logged_in_client, world):
    """The select has no blank option, so a browser would pick the first service."""
    deal_id = create_deal(world["partner"], world["training"])
    url = f"/crm/deals/{deal_id}/edit"
    resp = logged_in_client.post(url, data={
        "csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
        "service_id": "", "goals": "typed",
    })
    form = _parse(resp.text, url)
    assert resp.status_code == 400 and form.invalid == {"service_id"}
    assert form.values["service_id"] == [str(world["training"])]
    assert form.values["goals"] == ["typed"]


# ---- Other forms with the same fault

def test_lead_edit_keeps_input(logged_in_client, world):
    lead = create_lead(company_name="Saved Co", goals="saved goals", source="saved")[0]
    data = {
        "company_name": "Typed Co", "contact_name": "", "name": "", "email": "new@example.com",
        "phone": "", "website": "", "title": "", "linkedin_url": "", "industry": "",
        "team_size": "12", "preferred_channel": "email", "service_slug": "training",
        "source": "", "pain_points": "typed pain", "goals": "typed goals", "next_action": "",
        "next_action_date": "2027-02-03", "owner_key": "", "tags": "bad tag!!",
    }
    url = f"/crm/leads/{lead['id']}/edit"
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    resp = logged_in_client.post(url, data={"csrf_token": token, **data})
    form = _parse(resp.text, url)
    assert resp.status_code == 400
    assert form.values == {k: [v] for k, v in data.items()}
    assert form.invalid == {"tags"}


def test_lead_convert_keeps_input(logged_in_client, world):
    lead = create_lead(company_name="Saved Co")[0]
    _rejected(logged_in_client, f"/crm/leads/{lead['id']}/convert", {
        "service_slug": "training", "stage": "qualified", "partner_action": "link",
        "partner_id": "", "value_estimate": "900", "next_action": "Send outline",
        "next_action_date": "2027-02-03", "note": "typed note",
    }, "partner_id")


@pytest.mark.parametrize("changes,field", [({"name": " "}, "name"), ({"tags": "bad tag!!"}, "tags")])
@pytest.mark.parametrize("editing", [False, True])
def test_partner_form_keeps_input(logged_in_client, db, changes, field, editing):
    company = create_partner("Acme", is_company=True)
    saved = create_partner("Saved", is_company=True, email="saved@example.com")
    data = {
        "name": "Typed", "parent_id": str(company), "email": "typed@example.com", "phone": "",
        "website": "typed.example", "title": "Director", "address": "1 Road",
        "preferred_channel": "phone", "industry": "Retail", "team_size": "4",
        "linkedin_url": "https://linkedin.com/in/typed", "x_url": "", "instagram_url": "",
        "facebook_url": "", "youtube_url": "", "owner_key": "alice", "tags": "vip", **changes,
    }
    url = f"/contacts/partners/{saved}/edit" if editing else "/contacts/partners/new"
    html = _rejected(logged_in_client, url, data, field)
    assert "is_company" not in _parse(html, url).values  # unticked stays unticked
    assert get_partner(saved)["name"] == "Saved"


@pytest.mark.parametrize("changes,field", [
    ({"slug": "Bad Slug"}, "slug"), ({"name": " "}, "name"),
    ({"nurture_list_slug": "Bad List"}, "nurture_list_slug"),
])
def test_new_service_keeps_input(logged_in_client, db, changes, field):
    data = {"name": "Typed", "slug": "typed", "description": "typed text", "nurture_list_slug": "list"}
    _rejected(logged_in_client, "/definitions/services/new", {**data, **changes}, field)


@pytest.mark.parametrize("changes,field", [
    ({"name": " "}, "name"), ({"nurture_list_slug": "Bad List"}, "nurture_list_slug"),
])
def test_edit_service_keeps_input(logged_in_client, db, changes, field):
    service_id = create_service("Saved", "saved", "saved text")
    url = f"/definitions/services/{service_id}/edit"
    data = {"name": "Typed", "description": "typed text", "nurture_list_slug": "list", **changes}
    html = _rejected(logged_in_client, url, data, field)
    assert "active" not in _parse(html, url).values  # unticked stays unticked
    assert get_service(service_id)["name"] == "Saved"


def test_partner_metric_form_keeps_input(logged_in_client, db):
    partner = create_partner("Acme")
    _rejected(logged_in_client, f"/contacts/partners/{partner}/metrics", {
        "metric_key": "google-rating", "numeric_value": "lots", "text_value": "typed",
        "source": "maps", "captured_at": "2026-08-01T15:04:00Z",
    }, "numeric_value")


# ---- Next-action dates

def test_quick_next_action_rejects_a_bad_date_and_keeps_the_saved_one(logged_in_client, world):
    deal_id = create_deal(
        world["partner"], world["consulting"], next_action="Saved", next_action_date="2026-09-01",
    )
    url = f"/crm/deals/{deal_id}/next-action"
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    resp = logged_in_client.post(url, data={
        "csrf_token": token, "next_action": "Typed", "next_action_date": "next week",
    })
    assert resp.status_code == 400
    assert resp.text.count("Dates must be YYYY-MM-DD") == 1
    form = _parse(resp.text, url)
    assert form.values["next_action"] == ["Typed"]
    assert form.invalid == {"next_action_date"} and form.described == {f"next-action-error next_action_date_{deal_id}-hint"}
    # The partner's other deal keeps its own values.
    assert _parse(resp.text, f"/crm/deals/{world['parent']}/next-action").values["next_action"] == [""]
    deal = get_deal(deal_id)
    assert (deal["next_action"], deal["next_action_date"]) == ("Saved", "2026-09-01")

    resp = logged_in_client.post(
        url, data={"csrf_token": token, "next_action": "Saved", "next_action_date": ""},
        follow_redirects=False,
    )
    assert resp.status_code == 303 and get_deal(deal_id)["next_action_date"] is None


@pytest.mark.parametrize("stored", ["2026/9/1", "2026-09-01T09:00:00"])
def test_saving_a_form_keeps_a_stored_non_iso_next_action_date(logged_in_client, world, stored):
    deal_id = create_deal(world["partner"], world["consulting"])
    lead_id = create_lead(company_name="Saved Co")[0]["id"]
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    for page, action, load in (
        (f"/crm/deals/{deal_id}/edit", f"/crm/deals/{deal_id}/edit", get_deal),
        (f"/contacts/partners/{world['partner']}", f"/crm/deals/{deal_id}/next-action", get_deal),
        (f"/crm/leads/{lead_id}", f"/crm/leads/{lead_id}/edit", get_lead),
    ):
        record = lead_id if load is get_lead else deal_id
        with get_db() as conn:
            conn.execute("UPDATE deals SET next_action_date = ? WHERE id = ?", (stored, record))
            conn.commit()
        values = _parse(logged_in_client.get(page).text, action).values
        assert values["next_action_date"] == ["2026-09-01"]
        resp = logged_in_client.post(
            action, data={"csrf_token": token, **values}, follow_redirects=False,
        )
        assert resp.status_code == 303
        assert load(record)["next_action_date"] == "2026-09-01"


_UNREADABLE = ["1/9/2026", "next week", "2026-9-1T09:00", " Tuesday the 1st of September "]


def _store_date(record_id, value):
    with get_db() as conn:
        conn.execute("UPDATE deals SET next_action_date = ? WHERE id = ?", (value, record_id))
        conn.commit()


def _edit_form_record(kind, world):
    """(form url, page url, id, load) for a deal or a lead."""
    if kind == "deal":
        record = create_deal(world["partner"], world["consulting"])
        return f"/crm/deals/{record}/edit", f"/crm/deals/{record}/edit", record, get_deal
    record = create_lead(company_name="Saved Co")[0]["id"]
    return f"/crm/leads/{record}/edit", f"/crm/leads/{record}", record, get_lead


@pytest.mark.parametrize("kind", ["deal", "lead"])
@pytest.mark.parametrize("stored", _UNREADABLE)
def test_an_unreadable_stored_date_is_shown_and_survives_another_edit(
    logged_in_client, world, kind, stored,
):
    url, page, record, load = _edit_form_record(kind, world)
    _store_date(record, stored)
    html = logged_in_client.get(page).text
    values = _parse(html, url).values
    assert values["next_action_date"] == [stored]
    # A date input would show it as empty.
    assert '<input type="text" id="next_action_date"' in html
    assert 'aria-describedby="next_action_date-hint"' in html and 'id="next_action_date-hint"' in html
    token = generate_csrf_token(logged_in_client.cookies.get("session"))
    post = lambda **changes: logged_in_client.post(  # noqa: E731
        url, follow_redirects=False, data={
            "csrf_token": token, **_parse(logged_in_client.get(page).text, url).values, **changes})
    assert post(goals="typed").status_code == 303
    assert (load(record)["goals"], load(record)["next_action_date"]) == ("typed", stored)

    resp = post(next_action_date="2 Sep", goals="not saved")
    assert resp.status_code == 400 and "Dates must be YYYY-MM-DD." in resp.text
    form = _parse(resp.text, url)
    assert form.invalid == {"next_action_date"} and form.values["next_action_date"] == ["2 Sep"]
    assert (load(record)["goals"], load(record)["next_action_date"]) == ("typed", stored)

    assert post(next_action_date="2026/9/2").status_code == 303
    assert load(record)["next_action_date"] == "2026-09-02"
    assert post(next_action_date="").status_code == 303
    assert not load(record)["next_action_date"]


@pytest.mark.parametrize("stored", _UNREADABLE)
def test_quick_form_shows_an_unreadable_stored_date_and_rejects_it(logged_in_client, world, stored):
    deal_id = create_deal(world["partner"], world["consulting"], next_action="Saved")
    _store_date(deal_id, stored)
    url = f"/crm/deals/{deal_id}/next-action"
    html = logged_in_client.get(f"/contacts/partners/{world['partner']}").text
    values = _parse(html, url).values
    assert values["next_action_date"] == [stored]
    assert f'<input type="text" id="next_action_date_{deal_id}"' in html
    assert f'<input type="date" id="next_action_date_{world["parent"]}"' in html
    assert html.count('<p class="muted" id="next_action_date_') == 1
    resp = logged_in_client.post(url, data={
        "csrf_token": generate_csrf_token(logged_in_client.cookies.get("session")),
        **values, "next_action": "Typed",
    })
    assert resp.status_code == 400 and "Dates must be YYYY-MM-DD" in resp.text
    assert _parse(resp.text, url).values == {"next_action": ["Typed"], "next_action_date": [stored]}
    assert (get_deal(deal_id)["next_action"], get_deal(deal_id)["next_action_date"]) == ("Saved", stored)


@pytest.mark.parametrize("url,data", [
    ("/crm/deals/new", {"partner_id": "$partner", "service_id": "$consulting"}),
    ("/crm/leads/new", {"company_name": "Typed Co"}),
])
def test_new_forms_reject_an_unreadable_date(logged_in_client, world, url, data):
    data, _field, _message = _case(world, (data, "", ""))
    _rejected(logged_in_client, url, {**data, "goals": "typed", "next_action_date": "1/9/2026"},
              "next_action_date")
