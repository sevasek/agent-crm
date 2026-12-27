"""Custom deal fields (Definitions -> Deal fields), the card title, title-aware
duplicate checks (several open deals per partner + service), and the
configurable organisation label."""
import html
import re

import pytest

from app.services import api_keys, deal_fields
from app.services.auth import create_user, generate_csrf_token
from app.services.catalog import create_service
from app.services.deals import create_deal, get_deal, get_open_deal_for_partner_service, list_deals
from app.services.client_import import import_client
from app.services.lead_records import convert_lead, create_lead, merge_leads
from app.services.leads import ingest_lead
from app.services.partners import create_partner
from app.services.workspace import org_label, set_org_label


@pytest.fixture()
def keys(db):
    user_id = create_user("api@example.com", "Api User", "password123")
    return {
        scope: {"X-API-Key": api_keys.create_api_key(user_id, scope, scope)[1]}
        for scope in api_keys.SCOPES
    }


def _csrf(client):
    return generate_csrf_token(client.cookies.get("session"))


def _family_setup():
    """Preschool + OSHC services, a title field and a few child fields."""
    preschool = create_service("Preschool", "preschool")
    oshc = create_service("OSHC", "oshc")
    deal_fields.define_field(label="First name", type="text", is_title=True)
    deal_fields.define_field(label="Date of birth", type="date", required=True)
    deal_fields.define_field(label="Room", type="choice", choices=["Neville", "Rosa"],
                             service_ids=[preschool], show_on_card=True)
    deal_fields.define_field(label="Days", type="multi_choice", choices=["Mon", "Tue", "Wed"])
    deal_fields.define_field(label="Sibling enrolled", type="yes_no")
    deal_fields.define_field(label="Fee", type="number")
    partner = create_partner("Hannah Whitfield", email="hannah@example.com")
    return partner, preschool, oshc


# ---------- definitions ----------

def test_define_field_makes_key_from_label_and_locks_type(db):
    field, error = deal_fields.define_field(label="Child's first name", type="text")
    assert error is None and field["key"] == "childs_first_name"
    _f, error = deal_fields.define_field("childs_first_name", type="number")
    assert error == "type_locked"
    _f, error = deal_fields.define_field(label="Room", type="choice")
    assert error == "choices_required"
    _f, error = deal_fields.define_field(label="Start", type="date", is_title=True)
    assert error == "title_must_be_text"
    _f, error = deal_fields.define_field(label="2027", type="text")
    assert error == "invalid_key"


def test_only_one_title_field(db):
    deal_fields.define_field(label="First name", type="text", is_title=True)
    deal_fields.define_field(label="Nickname", type="text", is_title=True)
    assert deal_fields.title_field()["key"] == "nickname"
    assert not deal_fields.get_field("first_name")["is_title"]


def test_archiving_a_field_hides_it_and_keeps_values(db):
    partner, preschool, _oshc = _family_setup()
    values, _ = deal_fields.validate_values(
        {"first_name": "Olivia", "date_of_birth": "2022-08-14"}, preschool)
    deal_id = create_deal(partner, preschool, custom_fields=values)
    deal_fields.define_field("first_name", archived=True)
    assert "first_name" not in {f["key"] for f in deal_fields.list_fields()}
    assert deal_fields.title_field() is None
    assert get_deal(deal_id)["custom_fields"]["first_name"] == "Olivia"


def test_an_archived_field_cannot_become_the_card_title_unless_restored(db):
    deal_fields.define_field(label="First name", type="text", is_title=True)
    deal_fields.define_field(label="Nickname", type="text")
    deal_fields.define_field("nickname", archived=True)
    assert deal_fields.define_field("nickname", is_title=True) == (None, "title_archived")
    assert deal_fields.define_field("nickname", is_title=True, archived=True) == (None, "title_archived")
    assert deal_fields.title_field()["key"] == "first_name"
    assert deal_fields.define_field("nickname", is_title=True, archived=False)[1] is None
    assert deal_fields.title_field()["key"] == "nickname"


def test_multi_choice_text_value_may_be_a_choice_with_a_comma(db):
    deal_fields.define_field(label="Contact", type="multi_choice", choices=["Smith, John", "Rosa"])
    for raw, stored in (("smith, john", ["Smith, John"]), ("Rosa", ["Rosa"])):
        assert deal_fields.validate_values({"contact": raw}, None) == ({"contact": stored}, None)


# ---------- values ----------

def test_validate_values_coerces_each_type(db):
    _partner, preschool, _oshc = _family_setup()
    values, error = deal_fields.validate_values({
        "first_name": "  Olivia ", "date_of_birth": "2022-08-14", "room": "rosa",
        "days": "mon, Wed, mon", "sibling_enrolled": "yes", "fee": "120.0",
    }, preschool)
    assert error is None
    assert values == {
        "first_name": "Olivia", "date_of_birth": "2022-08-14", "room": "Rosa",
        "days": ["Mon", "Wed"], "sibling_enrolled": True, "fee": 120,
    }


def test_validate_values_errors_name_the_field(db):
    _partner, preschool, oshc = _family_setup()
    dob = {"date_of_birth": "2022-08-14"}
    cases = [
        ({**dob, "room": "Kitchen"}, preschool, "invalid_choice:room"),
        ({**dob, "room": "Rosa"}, oshc, "field_not_for_service:room"),
        ({"date_of_birth": "14/08/2022"}, preschool, "invalid_value:date_of_birth"),
        ({**dob, "fee": "lots"}, preschool, "invalid_value:fee"),
        ({**dob, "nope": "x"}, preschool, "unknown_field:nope"),
        ({"first_name": "Olivia"}, preschool, "required:date_of_birth"),
    ]
    for values, service, expected in cases:
        assert deal_fields.validate_values(values, service) == (None, expected)


def test_update_cannot_clear_a_required_field(db):
    _partner, preschool, _oshc = _family_setup()
    existing = {"date_of_birth": "2022-08-14"}
    assert deal_fields.validate_values(
        {"date_of_birth": None}, preschool, existing=existing, check_required=False,
    ) == (None, "required:date_of_birth")
    merged, error = deal_fields.validate_values(
        {"fee": 10}, preschool, existing=existing, check_required=False)
    assert error is None and merged == {"date_of_birth": "2022-08-14", "fee": 10}


# ---------- siblings / duplicate check ----------

def test_without_a_title_field_one_open_deal_per_partner_service(db):
    service = create_service("Consulting", "consulting")
    partner = create_partner("Jane", email="jane@example.com")
    first = create_deal(partner, service)
    assert get_open_deal_for_partner_service(partner, service)["id"] == first


def test_lead_title_column_is_not_the_card_title(db):
    deal_fields.define_field(label="First name", type="text", is_title=True)
    service = create_service("Consulting", "consulting")
    partner = create_partner("Jane", email="jane@example.com")
    deal_id = create_deal(partner, service)
    deal = get_deal(deal_id)
    assert deal["card_title"] is None
    assert "title" in deal  # the existing contact-title column is untouched


def test_multi_choice_filter_matches_one_selection(db):
    partner, preschool, _oshc = _family_setup()
    values, _ = deal_fields.validate_values(
        {"first_name": "Olivia", "date_of_birth": "2022-08-14", "days": ["Mon", "Wed"]}, preschool)
    deal_id = create_deal(partner, preschool, custom_fields=values)
    assert [d["id"] for d in list_deals(custom_fields={"days": "wed"})] == [deal_id]
    assert list_deals(custom_fields={"days": "Tue"}) == []


def test_defining_an_existing_field_again_is_refused(db):
    deal_fields.define_field(label="Room", type="choice", choices=["Rosa"])
    assert deal_fields.define_field(label="Room", type="text") == (None, "duplicate_field")
    assert deal_fields.get_field("room")["type"] == "choice"


def test_out_of_range_numbers_are_errors_not_crashes(db):
    assert deal_fields.define_field(label="A", type="text", position="9" * 30)[1] == "invalid_position"
    assert deal_fields.define_field(label="A", type="text", service_ids=["9" * 30])[1] == "invalid_service"
    deal_fields.define_field(label="Fee", type="number")
    assert list_deals(custom_fields={"fee": "9" * 30}) == []


def test_unchanged_values_stay_valid_after_a_choice_is_removed_or_the_service_changes(db):
    _partner, preschool, oshc = _family_setup()
    existing = {"date_of_birth": "2022-08-14", "room": "Rosa", "days": ["Mon", "Tue"], "fee": 5}
    deal_fields.define_field("room", choices=["Neville"])
    deal_fields.define_field("days", choices=["Tue", "Wed"])
    same = {"room": "Rosa", "days": ["Mon", "Tue"], "fee": "5"}
    for service in (preschool, oshc):
        assert deal_fields.validate_values(
            same, service, existing=existing, check_required=False) == (existing, None)
    # A value the deal does not have is still checked.
    assert deal_fields.validate_values(
        {"room": "Attic"}, preschool, existing=existing, check_required=False)[1] == "invalid_choice:room"


def _title_setup():
    service = create_service("Preschool", "preschool")
    deal_fields.define_field(label="First name", type="text", is_title=True)
    return service


def _set_title(deal_id, title):
    deal_fields.save_values(deal_id, {"first_name": title})


def test_ingest_rerun_after_the_deal_is_titled_makes_no_second_deal(db):
    _title_setup()
    payload = {"type": "opportunity", "name": "Hannah Whitfield", "email": "h@example.com",
               "service_slug": "preschool"}
    first = ingest_lead(payload)
    _set_title(first["deal_id"], "Olivia")
    again = ingest_lead({**payload, "goals": "Start in May"})
    assert (again["status"], again["deal_id"]) == ("duplicate_open_deal", first["deal_id"])
    assert get_deal(first["deal_id"])["goals"] == "Start in May"
    assert len(list_deals()) == 1


def test_client_import_rerun_after_the_deal_is_titled_makes_no_second_deal(db):
    _title_setup()
    record = {"name": "Hannah Whitfield", "email": "h@example.com", "service_slug": "preschool"}
    first = import_client(record)
    assert first["deal"] == "created"
    _set_title(first["deal_id"], "Olivia")
    again = import_client(record)
    assert (again["deal"], again["deal_id"]) == ("duplicate_open_deal", first["deal_id"])
    assert len(list_deals()) == 1


@pytest.mark.parametrize("linked", [False, True])
def test_converting_an_untitled_lead_beside_a_titled_deal_is_a_conflict(db, linked):
    """`linked`: the lead already points at the partner, so it must not count as its own duplicate."""
    service = _title_setup()
    partner = create_partner("Hannah Whitfield", email="h@example.com")
    deal_id = create_deal(partner, service, custom_fields={"first_name": "Olivia"})
    lead, _ = create_lead(contact_name="Hannah Whitfield", email="h@example.com", service_slug="preschool",
                          partner_id=partner if linked else None)

    def convert():
        return convert_lead(lead["id"], partner_action="link", partner_id=partner)

    assert convert() == ({"deal_id": deal_id}, "duplicate_open_opportunity")
    _set_title(lead["id"], "olivia")
    assert convert()[1] == "duplicate_open_opportunity"
    _set_title(lead["id"], "Leo")
    result, error = convert()
    assert error is None and result["opportunity"]["card_title"] == "Leo"


def test_with_a_title_field_two_leads_do_not_block_each_other(db):
    """Only an opportunity is a conflict: converting the first lead makes one, which then blocks the second."""
    _title_setup()
    partner = create_partner("Hannah Whitfield", email="h@example.com")
    first, second = (create_lead(contact_name="Hannah Whitfield", partner_id=partner,
                                 service_slug="preschool")[0]["id"] for _ in range(2))
    assert convert_lead(first, partner_action="link", partner_id=partner)[1] is None
    assert convert_lead(second, partner_action="link", partner_id=partner) == (
        {"deal_id": first}, "duplicate_open_opportunity")


def test_api_create_without_a_title_finds_the_titled_deal(client, keys):
    service = _title_setup()
    partner = create_partner("Hannah Whitfield")
    deal_id = create_deal(partner, service, custom_fields={"first_name": "Olivia"})
    resp = client.post("/api/v1/deals", headers=keys["write"],
                       json={"partner_id": partner, "service_id": service})
    assert resp.status_code == 200
    assert resp.json()["status"] == "duplicate_open_deal" and resp.json()["deal"]["id"] == deal_id


def test_untitled_lookup_prefers_an_untitled_deal_then_the_oldest(db):
    service = _title_setup()
    partner = create_partner("Hannah Whitfield")
    olivia = create_deal(partner, service, custom_fields={"first_name": "Olivia"})
    create_deal(partner, service, custom_fields={"first_name": "Leo"})
    assert get_open_deal_for_partner_service(partner, service)["id"] == olivia
    assert get_open_deal_for_partner_service(partner, service, title="Ada") is None
    untitled = create_deal(partner, service)
    assert get_open_deal_for_partner_service(partner, service)["id"] == untitled


def test_title_match_ignores_case_beyond_ascii(db):
    service = _title_setup()
    partner = create_partner("Hannah Whitfield")
    deal_id = create_deal(partner, service, custom_fields={"first_name": "Élodie"})
    assert get_open_deal_for_partner_service(partner, service, title=" élodie ")["id"] == deal_id


def test_merge_leads_fills_missing_custom_fields_only(db):
    _family_setup()
    target, _ = create_lead(company_name="Whitfield", email="a@example.com")
    source, _ = create_lead(company_name="Whitfield", email="b@example.com")
    deal_fields.save_values(target["id"], {"first_name": "Olivia"})
    deal_fields.save_values(source["id"], {"first_name": "Liv", "fee": 120, "days": ["Mon"]})
    _result, error = merge_leads(target["id"], [source["id"]])
    assert error is None
    assert get_deal(target["id"])["custom_fields"] == {"first_name": "Olivia", "fee": 120, "days": ["Mon"]}


# ---------- REST ----------

def test_api_defines_updates_and_lists_fields(client, keys):
    adm = keys["admin"]
    resp = client.post("/api/v1/deal-fields", headers=adm, json={
        "label": "Site", "type": "choice", "choices": ["North", "South"], "show_on_card": True})
    assert resp.status_code == 201
    assert resp.json()["deal_field"] == {
        "key": "site", "label": "Site", "type": "choice", "choices": ["North", "South"],
        "service_ids": None, "required": False, "show_on_card": True, "is_title": False,
        "position": 0, "archived": False,
    }
    for body, status, code in (
        ({"label": "Site", "type": "text"}, 409, "duplicate_field"),
        ({"label": "Other", "key": "site", "type": "text"}, 409, "duplicate_field"),
        ({"label": "Room", "type": "choice"}, 422, "choices_required"),
        ({"label": "Start", "type": "date", "is_title": True}, 422, "title_must_be_text"),
        ({"label": "2027", "type": "text"}, 422, "invalid_key"),
        ({"label": " ", "type": "text"}, 422, "label_required"),
        ({"label": "X", "type": "text", "service_ids": [99]}, 422, "invalid_service"),
        ({"label": "X", "type": "colour"}, 422, "validation_error"),
    ):
        resp = client.post("/api/v1/deal-fields", headers=adm, json=body)
        assert (resp.status_code, resp.json()["error"]) == (status, code), body

    url = "/api/v1/deal-fields/site"
    resp = client.patch(url, headers=adm, json={"label": "Campus", "archived": True})
    field = resp.json()["deal_field"]
    assert field["label"] == "Campus" and field["archived"] and field["choices"] == ["North", "South"]
    assert client.patch(url, headers=adm, json={"type": "text"}).status_code == 422
    assert client.patch(url, headers=adm, json={}).json()["error"] == "no_fields"
    assert client.patch("/api/v1/deal-fields/nope", headers=adm, json={"label": "X"}).status_code == 404
    listed = client.get("/api/v1/deal-fields", headers=keys["read"]).json()
    assert [f["key"] for f in listed["deal_fields"]] == ["site"] and listed["has_more"] is False
    assert client.get("/api/v1/deal-fields?active_only=true", headers=keys["read"]).json()["deal_fields"] == []


def test_api_null_service_ids_opens_a_field_to_every_service(client, keys):
    preschool = create_service("Preschool", "preschool")
    url = "/api/v1/deal-fields"
    client.post(url, headers=keys["admin"], json={"label": "Room", "type": "text", "service_ids": [preschool]})
    kept = client.patch(f"{url}/room", headers=keys["admin"], json={"required": True}).json()["deal_field"]
    assert kept["service_ids"] == [preschool]
    opened = client.patch(f"{url}/room", headers=keys["admin"], json={"service_ids": None}).json()["deal_field"]
    assert opened["service_ids"] is None and opened["required"]


def test_api_catalog_and_partner_return_fields_and_org_label(client, keys):
    _family_setup()
    set_org_label("Family")
    label = {"singular": "Family", "plural": "Families"}
    deal_fields.define_field("fee", archived=True)
    catalog = client.get("/api/v1/catalog", headers=keys["read"]).json()
    assert catalog["organisation_label"] == label
    by_key = {f["key"]: f for f in catalog["deal_fields"]}
    assert by_key["room"]["choices"] == ["Neville", "Rosa"] and "fee" not in by_key
    family = create_partner("Whitfield family", is_company=True)
    partner = client.get(f"/api/v1/partners/{family}", headers=keys["read"]).json()["partner"]
    assert partner["organisation_label"] == label and partner["is_company"] is True


def test_api_siblings_get_separate_open_deals_for_one_service(client, keys):
    partner, _preschool, _oshc = _family_setup()

    def create(name):
        return client.post("/api/v1/deals", headers=keys["write"], json={
            "partner_id": partner, "service_slug": "preschool",
            "custom_fields": {"first_name": name, "date_of_birth": "2022-08-14"}})

    olivia, leo, again = create("Olivia"), create("Leo"), create(" olivia ")
    assert (olivia.status_code, leo.status_code, again.status_code) == (201, 201, 200)
    assert again.json()["status"] == "duplicate_open_deal"
    assert again.json()["deal"]["id"] == olivia.json()["deal"]["id"]
    assert leo.json()["deal"]["card_title"] == "Leo"
    assert {d["card_title"] for d in list_deals(partner_id=partner)} == {"Olivia", "Leo"}


def test_api_custom_field_errors_name_the_problem(client, keys):
    partner, _preschool, _oshc = _family_setup()
    dob = {"date_of_birth": "2022-08-14"}
    for service, values, code in (
        ("preschool", {"first_name": "Olivia"}, "required"),
        ("preschool", {**dob, "room": "Attic"}, "invalid_choice"),
        ("preschool", {**dob, "nope": "x"}, "unknown_field"),
        ("preschool", {**dob, "fee": True}, "invalid_value"),
        ("preschool", {**dob, "fee": {"a": 1}}, "validation_error"),
        ("oshc", {**dob, "room": "Rosa"}, "field_not_for_service"),
    ):
        resp = client.post("/api/v1/deals", headers=keys["write"], json={
            "partner_id": partner, "service_slug": service, "custom_fields": values})
        assert (resp.status_code, resp.json()["error"]) == (422, code), values
    # Text that is not valid Unicode would be stored, then fail every later read.
    resp = client.post(
        "/api/v1/deals", headers={**keys["write"], "Content-Type": "application/json"},
        content='{"partner_id": %d, "service_slug": "preschool", "custom_fields": {"first_name": "a\\ud800"}}' % partner)
    assert resp.status_code == 422
    assert list_deals(partner_id=partner) == []


def test_api_update_merges_custom_fields_and_null_clears_one(client, keys):
    partner, preschool, _oshc = _family_setup()
    deal_id = create_deal(partner, preschool, custom_fields={
        "first_name": "Olivia", "date_of_birth": "2022-08-14", "days": ["Mon"]})
    url = f"/api/v1/deals/{deal_id}"
    resp = client.patch(url, headers=keys["write"], json={"custom_fields": {"room": "neville", "days": None}})
    assert resp.status_code == 200
    expected = {"first_name": "Olivia", "date_of_birth": "2022-08-14", "room": "Neville"}
    assert resp.json()["deal"]["custom_fields"] == expected
    for values in ({"room": "Attic"}, {"date_of_birth": None}):
        assert client.patch(url, headers=keys["write"], json={"custom_fields": values}).status_code == 422
    assert client.patch(url, headers=keys["write"], json={"custom_fields": None}).status_code == 422
    assert client.get(url, headers=keys["read"]).json()["deal"]["custom_fields"] == expected


def test_api_filters_deals_by_custom_field(client, keys):
    partner, preschool, _oshc = _family_setup()
    first = create_deal(partner, preschool, next_action_date="2020-01-01", custom_fields={
        "first_name": "Olivia", "room": "Rosa", "days": ["Mon", "Wed"], "sibling_enrolled": True, "fee": 120})
    second = create_deal(partner, preschool, custom_fields={"first_name": "Leo", "room": "Rosa"})

    def found(query):
        resp = client.get(f"/api/v1/deals?{query}", headers=keys["read"])
        assert resp.status_code == 200, resp.text
        return {d["id"] for d in resp.json()["deals"]}

    assert found("custom_field=room:rosa") == {first, second}
    assert found("custom_field=room:Rosa&due_only=true") == {first}
    for one in ("days:Wed", "sibling_enrolled:yes", "fee:120", "first_name:Olivia"):
        assert found(f"custom_field=room:Rosa&custom_field={one}") == {first}, one
    assert found("custom_field=room:Neville") == set()
    for query, code in (("custom_field=nope:x", "unknown_field"), ("custom_field=room:Attic", "invalid_choice"),
                        ("custom_field=room", "invalid_value"),
                        ("custom_field=days:Mon&custom_field=days:Wed", "duplicate_filter")):
        resp = client.get(f"/api/v1/deals?{query}", headers=keys["read"])
        assert (resp.status_code, resp.json()["error"]) == (422, code), query


# ---------- admin pages ----------

def test_definitions_page_adds_edits_and_archives(logged_in_client, db):
    preschool = create_service("Preschool", "preschool")
    resp = logged_in_client.post("/definitions/deal-fields/save", data={
        "label": "Room", "type": "choice", "choices": "Neville\nRosa",
        "service_ids": str(preschool), "show_on_card": "1",
        "csrf_token": _csrf(logged_in_client),
    }, follow_redirects=False)
    assert resp.status_code == 303
    field = deal_fields.get_field("room")
    assert field["choices"] == ["Neville", "Rosa"] and field["service_ids"] == [preschool]
    resp = logged_in_client.post("/definitions/deal-fields/save", data={
        "key": "room", "label": "Room", "choices": "Neville\nRosa\nWattle",
        "csrf_token": _csrf(logged_in_client),
    }, follow_redirects=False)
    assert resp.status_code == 303
    field = deal_fields.get_field("room")
    assert field["choices"] == ["Neville", "Rosa", "Wattle"]
    assert field["service_ids"] is None and not field["show_on_card"]
    logged_in_client.post("/definitions/deal-fields/room/archive", data={
        "archived": "1", "csrf_token": _csrf(logged_in_client)})
    assert deal_fields.get_field("room")["archived"]
    page = logged_in_client.get("/definitions/deal-fields")
    assert page.status_code == 200 and "archived" in page.text


def test_editing_only_the_label_keeps_choices_with_commas(logged_in_client, db):
    choices = ["Smith, John", "Rosa"]
    deal_fields.define_field(label="Contact", type="choice", choices=choices)
    page = logged_in_client.get("/definitions/deal-fields?edit=contact").text
    posted = html.unescape(re.search(r'<textarea id="choices"[^>]*>(.*?)</textarea>', page, re.S).group(1))
    resp = logged_in_client.post("/definitions/deal-fields/save", data={
        "key": "contact", "label": "Main contact", "choices": posted.replace("\n", "\r\n"),
        "csrf_token": _csrf(logged_in_client)}, follow_redirects=False)
    assert resp.status_code == 303
    field = deal_fields.get_field("contact")
    assert (field["label"], field["choices"]) == ("Main contact", choices)


def test_definitions_page_needs_csrf_and_shows_errors(logged_in_client, db):
    resp = logged_in_client.post("/definitions/deal-fields/save", data={
        "label": "Room", "type": "choice", "csrf_token": "bad"}, follow_redirects=False)
    assert resp.status_code == 303 and deal_fields.get_field("room") is None
    resp = logged_in_client.post("/definitions/deal-fields/save", data={
        "label": "Room", "type": "choice", "choices": "", "csrf_token": _csrf(logged_in_client)})
    assert resp.status_code == 400 and "at least one choice" in resp.text


def test_deal_form_saves_fields_and_pipeline_shows_title(logged_in_client, db):
    partner, preschool, _oshc = _family_setup()
    resp = logged_in_client.post("/crm/deals/new", data={
        "partner_id": str(partner), "service_id": str(preschool),
        "cf_first_name": "Olivia", "cf_date_of_birth": "2022-08-14", "cf_room": "Rosa",
        "cf_days": ["", "Mon", "Tue"], "csrf_token": _csrf(logged_in_client),
    }, follow_redirects=False)
    assert resp.status_code == 303
    deal = list_deals(partner_id=partner)[0]
    assert deal["custom_fields"] == {
        "first_name": "Olivia", "date_of_birth": "2022-08-14", "room": "Rosa", "days": ["Mon", "Tue"]}
    board = logged_in_client.get("/crm/pipeline").text
    assert "Olivia" in board and "Room: Rosa" in board
    # Unticking every day clears the field; a bad choice is a 400.
    resp = logged_in_client.post(f"/crm/deals/{deal['id']}/edit", data={
        "cf_days": "", "cf_room": "Rosa", "csrf_token": _csrf(logged_in_client),
    }, follow_redirects=False)
    assert resp.status_code == 303
    assert "days" not in get_deal(deal["id"])["custom_fields"]
    resp = logged_in_client.post(f"/crm/deals/{deal['id']}/edit", data={
        "cf_room": "Attic", "csrf_token": _csrf(logged_in_client)})
    assert resp.status_code == 400 and "pick one of Neville, Rosa" in resp.text


def test_new_deal_form_requires_required_fields(logged_in_client, db):
    partner, preschool, _oshc = _family_setup()
    resp = logged_in_client.post("/crm/deals/new", data={
        "partner_id": str(partner), "service_id": str(preschool),
        "cf_first_name": "Olivia", "csrf_token": _csrf(logged_in_client)})
    assert resp.status_code == 400 and "Date of birth is required" in resp.text
    assert list_deals(partner_id=partner) == []


def test_edit_form_saves_a_deal_whose_required_field_was_never_filled(logged_in_client, db):
    partner, preschool, _oshc = _family_setup()
    deal_id = create_deal(partner, preschool)

    def save(**fields):
        return logged_in_client.post(f"/crm/deals/{deal_id}/edit", data={
            **fields, "csrf_token": _csrf(logged_in_client)}, follow_redirects=False).status_code

    assert save(cf_date_of_birth="", goals="Start in May") == 303
    assert get_deal(deal_id)["goals"] == "Start in May"
    assert save(cf_date_of_birth="2022-08-14") == 303
    assert save(cf_date_of_birth="") == 400
    assert get_deal(deal_id)["custom_fields"] == {"date_of_birth": "2022-08-14"}


# ---------- organisation label ----------

def test_org_label_defaults_and_derives_plural(db):
    assert org_label() == {"singular": "Company", "plural": "Companies"}
    assert set_org_label("Household")[0] == {"singular": "Household", "plural": "Households"}
    assert set_org_label("Family")[0]["plural"] == "Families"
    assert set_org_label("")[1] == "label_required"


def test_workspace_setting_changes_contact_wording(logged_in_client, db):
    resp = logged_in_client.post("/settings/workspace", data={
        "org_label_singular": "Family", "org_label_plural": "Companies",
        "csrf_token": _csrf(logged_in_client),
    }, follow_redirects=False)
    assert resp.status_code == 303
    # The plural was left as it was, so it follows the new label.
    assert org_label() == {"singular": "Family", "plural": "Families"}
    html = logged_in_client.get("/contacts/partners/new").text
    assert "Family, not a person" in html and "Family (if this is a person)" in html
    assert "people and families you've confirmed" in logged_in_client.get("/contacts/partners").text
    resp = logged_in_client.post("/settings/workspace", data={
        "org_label_singular": "Clan", "csrf_token": "bad"}, follow_redirects=False)
    assert resp.status_code == 303 and org_label()["singular"] == "Family"
