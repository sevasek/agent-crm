"""The pipeline board: what a card shows, column totals, filters, and where a move lands."""
import re
from datetime import timedelta
from html import unescape

import pytest

from app import database
from app.services.auth import generate_csrf_token
from app.services.catalog import create_service
from app.services.deal_tags import apply_deal_tags
from app.services.deals import create_deal, get_deal, list_deals, mark_lost, update_deal_fields
from app.services.partners import create_partner
from app.services.staleness import operator_today


def _board(client, query=""):
    resp = client.get("/crm/pipeline" + query)
    assert resp.status_code == 200
    return resp.text


def _column(html, stage):
    part = html.split(f'id="pipeline-col-{stage}"')[1].split('id="pipeline-col-')[0]
    return " ".join(unescape(re.sub(r"<select.*?</select>|<[^>]+>", " ", part, flags=re.S)).split())


def _ids(html):
    return [int(i) for i in re.findall(r'data-deal-id="(\d+)"', html)]


def _move(client, deal_id, **data):
    return client.post(f"/crm/deals/{deal_id}/stage", data={
        "next": "pipeline", "csrf_token": generate_csrf_token(client.cookies.get("session")), **data,
    }, headers={"HX-Request": "true"}, follow_redirects=False)


@pytest.fixture()
def deals(logged_in_client):
    """Three deals in New: Jane (Acme, overdue), Bo (due next week) and Zoë, with no value."""
    consulting, audit = create_service("Consulting", "consulting"), create_service("Audit", "audit")
    acme = create_partner("Acme Dental", is_company=True)
    today = operator_today()
    jane = create_deal(
        create_partner("Jane Doe", parent_id=acme, email="jane@example.com", phone="0491 570 006"),
        consulting, stage="new", value_estimate=1000.5, owner_key="alice", tags=["vip"],
        next_action="Send the proposal", next_action_date=(today - timedelta(days=3)).isoformat())
    bo = create_deal(create_partner("Bo Li"), audit, stage="new", value_estimate=0, owner_key="bob",
                     next_action="Call back", next_action_date=(today + timedelta(days=7)).isoformat())
    zoe = create_deal(create_partner("Zoë Reed"), audit, stage="new")
    return jane, bo, zoe


def test_card_shows_company_value_and_next_action(logged_in_client, deals):
    html = _board(logged_in_client)
    text = _column(html, "new")
    # Firefox refills a reloaded form, so an old stage would pass for the saved one.
    assert 'class="stage-form" autocomplete="off"' in html
    for shown in ("Acme Dental", "$1,000.50", "overdue 3d", "Send the proposal", "vip"):
        assert shown in text
    due = operator_today() - timedelta(days=3)
    assert f'<time datetime="{due.isoformat()}"' in html
    assert "pill-opportunity" not in html and "Remove tag" not in html


def test_company_is_not_repeated_when_the_partner_is_the_company(logged_in_client):
    deal = create_deal(create_partner("Acme", is_company=True), create_service("Audit", "audit"), stage="new")
    card = _board(logged_in_client).split(f'data-deal-id="{deal}"')[1]
    assert card.count(">Acme<") == 1


def test_column_totals_say_what_has_no_value(logged_in_client, deals):
    html = _board(logged_in_client)
    # 0 is a value; none is not.
    assert "New (3) $1,000.50 · 1 without a value Jane Doe" in _column(html, "new")
    assert "Contacted (0) $0 No deals." in _column(html, "contacted")


def test_totals_follow_a_move_a_refused_move_and_the_filters(logged_in_client, deals):
    jane, bo, zoe = deals
    moved = _move(logged_in_client, jane, stage="contacted").text
    assert "New (2) $0 · 1 without a value" in _column(moved, "new")
    assert "Contacted (1) $1,000.50 Jane Doe" in _column(moved, "contacted")
    assert _move(logged_in_client, bo, stage="no-such-stage").status_code == 400
    assert "New (2) $0" in _column(_board(logged_in_client), "new")
    assert "New (1) $0 Bo Li" in _column(_board(logged_in_client, "?owner=bob"), "new")


@pytest.mark.parametrize("query, found", [
    ("q=acme+jane", [0]), ("q=0491570006", [0]), ("q=zoe", [2]), ("q=100%25", []),
    ("service=audit", [1, 2]), ("owner=alice", [0]), ("owner=Bob", [1]), ("due=1", [0]),
    ("tag=vip", [0]), ("tag=not+a+tag!", []), ("service=audit&owner=alice", []),
    ("service=gone", []), ("lost=1", []), ("q=+&tag=&service=&owner=&lost=", [0, 1, 2]),
])
def test_filters(logged_in_client, deals, query, found):
    assert _ids(_board(logged_in_client, "?" + query)) == [deals[i] for i in found]


def test_filter_form_shows_what_is_filtered(logged_in_client, deals):
    html = _board(logged_in_client, "?q=%22jane&owner=alice&service=gone&due=1")
    assert 'name="q" value="&#34;jane"' in html
    assert '<option value="alice" selected>' in html
    assert '<option value="gone" selected>' in html
    assert re.search(r'name="due" value="1" checked', html)
    # Due means nothing for a lost deal.
    mark_lost(deals[0], lost_reason="Not a fit")
    lost = _board(logged_in_client, "?lost=1&due=1")
    assert _ids(lost) == [deals[0]] and 'name="due"' not in lost


def test_a_move_keeps_the_filters(logged_in_client, deals):
    jane, bo, zoe = deals
    filters = {"service": "audit", "q": "e"}
    html = _move(logged_in_client, zoe, stage="contacted", **filters).text
    assert _ids(html) == [zoe]
    assert '<input type="hidden" name="service" value="audit">' in html
    asked = _move(logged_in_client, zoe, stage="won", **filters)
    assert asked.status_code == 409
    assert 'name="service" value="audit"' in asked.text and 'name="q" value="e"' in asked.text
    assert 'href="/crm/pipeline?q=e&amp;service=audit"' in asked.text


@pytest.mark.parametrize("position, order", [
    (0, ["moved", "a1", "b1", "a2", "b2"]),
    (1, ["a1", "b1", "moved", "a2", "b2"]),
    (2, ["a1", "b1", "a2", "moved", "b2"]),
])
def test_drop_on_a_filtered_board_lands_beside_the_card_it_was_dropped_by(logged_in_client, position, order):
    a, b = create_service("A", "aa"), create_service("B", "bb")
    ids = {name: create_deal(create_partner(name), service, stage="contacted")
           for name, service in (("a1", a), ("b1", b), ("a2", a), ("b2", b))}
    ids["moved"] = create_deal(create_partner("moved"), a, stage="new")
    _move(logged_in_client, ids["moved"], stage="contacted", position=str(position), service="aa")
    assert [d["id"] for d in list_deals(stage="contacted", order="board")] == [ids[n] for n in order]


def test_a_position_on_the_lost_board_is_not_an_error(logged_in_client, deals):
    """No control sends this: lost cards can't be moved. A hand-made request can."""
    jane, bo, zoe = deals
    mark_lost(bo, lost_reason="Not a fit")
    assert get_deal(bo)["stage"] == "new"
    assert _move(logged_in_client, jane, stage="new", position="0", lost="1").status_code == 200
    assert [d["id"] for d in list_deals(stage="new", order="board")] == [jane, zoe]


def test_children_are_counted_whatever_the_filter(logged_in_client, deals):
    jane, _bo, _zoe = deals
    child = create_deal(get_deal(jane)["partner_id"], create_service("Extra", "extra"), stage="new")
    update_deal_fields(child, parent_deal_id=jane)
    assert "1 child" in _column(_board(logged_in_client, "?owner=alice"), "new")
    mark_lost(child, lost_reason="Not a fit")
    assert "1 child" not in _board(logged_in_client)


def test_more_cards_take_no_more_queries(logged_in_client, deals, monkeypatch):
    statements = []
    real = database.sqlite3.connect

    def connect(*args, **kwargs):
        conn = real(*args, **kwargs)
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr(database.sqlite3, "connect", connect)

    def count(query=""):
        statements.clear()
        _board(logged_in_client, query)
        return len([s for s in statements if s.lstrip().upper().startswith("SELECT")])

    before = count(), count("?q=e")
    assert before[0] > 5
    service = create_service("More", "more")
    for i in range(8):
        deal = create_deal(create_partner(f"Person {i}"), service, stage="new", value_estimate=5, next_action="Call")
        apply_deal_tags(deal, add=["vip"])
    assert (count(), count("?q=e")) == before


def test_an_expired_move_does_not_list_the_filters_as_typed(logged_in_client, deals):
    filters = {"q": "jane", "service": "consulting", "owner": "alice", "tag": "vip", "due": "1"}
    resp = logged_in_client.post(f"/crm/deals/{deals[0]}/stage", headers={"Origin": "http://testserver"}, data={
        **filters, "next": "pipeline", "stage": "contacted", "csrf_token": "old"})
    assert re.findall(r"<dt>(.*?)</dt>", resp.text) == ["Stage"]
    for name, value in filters.items():
        assert f'name="{name}" value="{value}"' in resp.text
