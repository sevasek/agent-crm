import hashlib
import json
import math
from datetime import datetime, time, timedelta, timezone

from urllib.parse import urlencode, urlsplit

from fastapi import APIRouter, HTTPException, Request, Form, Depends, Query
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from itsdangerous import BadData
from jinja2 import pass_context
from markupsafe import Markup
from starlette.datastructures import FormData
from starlette.routing import Match

from app.database import change_stamp
from app.dates import format_day, format_when, short_date
from app.routers.auth import (
    _LazyCookieSigner, get_session_cookie, require_login, safe_return_to, set_session_cookie,
)
from app.routers.listing import ListPage
from app.routers.messages import EXPIRED, EXPIRED_IN_PAGE, flash
from app.services.auth import (
    bump_session_version, change_password, clean_owner_key, generate_csrf_token, is_valid_slug,
    set_user_currency, validate_csrf_token,
)
from app.services.partners import (
    create_partner, get_partner, has_partners, update_partner, list_partners, list_companies, get_children,
    SOCIAL_PLATFORMS, listed_social_links, primary_social_url,
)
from app.services.partner_tags import (
    apply_partner_tags, attach_tags as attach_partner_tags, parse_tag_list as parse_partner_tag_list,
    coerce_tag_filter as coerce_partner_tag_filter, tags_for_partner,
)
from app.services.partner_metrics import (
    ERROR_MESSAGES as METRIC_ERROR_MESSAGES,
    latest_snapshots,
    recent_snapshots,
    record_snapshot,
)
from app.services.board import board_columns, full_position
from app.services.catalog import create_service, get_service, get_service_by_slug, update_service, list_services
from app.services import deal_fields as deal_fields_service
from app.services.workspace import ORG_LABEL_PRESETS, org_label, set_org_label
from app.services.deal_tags import (
    apply_deal_tags, define_tag, delete_tag, list_tag_definitions, list_tags, normalize_tag,
    parse_tag_list, rename_tag,
)
from app.services.deals import (
    DEAL_SORTS, create_deal, get_deal, has_records, list_deals, list_parent_candidates, mark_lost, sort_deals,
    check_offer_for_deal, restore_deal, set_deal_service, update_deal_fields,
    call_outcome_question, log_call_outcome, move_deal, stage_question, undo_move,
    validate_parent_link, CALL_OUTCOMES, STAGE_CHANGED_PREFIX, STAGE_CHANGED_SEP, UNDONE_PREFIX, UNDONE_SEP, UNSET, stage_changed_body, service_change_message, open_record_counts,
)
from app.services.lead_records import (
    LIST_SORTS, convert_lead, create_lead, find_leads, get_lead, lead_details, lead_label, update_lead,
)
from app.services.lost_reasons import (
    create_lost_reason, get_lost_reason, list_lost_reasons, update_lost_reason,
)
from app.services import pipeline_stages
from app.services.campaign_metrics import ZERO_LENGTH_WINDOW
from app.services.call_queue import (
    list_todays_calls, score_deal, get_qualified_at, CALL_QUEUE_LIMIT, SCORE_MAX,
)
from app.services.staleness import (
    activity_display_body, annotate_deals, change_follow_up, list_due_deals, next_follow_ups,
    operator_today, operator_zone, parse_action_date,
)
from app.services.activities import (
    count_recent_activities, log_activity, list_activities_for_deal, list_activities_for_partner,
    list_recent_activities,
)
from app.services.actor import AGENT, SYSTEM, USER
from app.services.phone import to_tel_href, has_callable_phone
from app.services import offers as offers_service
from app.services import icp as icp_service
from app.services import stage_automations
from app.services import api_keys as api_keys_service
from app.services.search import MAX_QUERY, search_all


class ExpiredForm(Exception):
    """A form arrived with a CSRF token that is no longer valid."""

    def __init__(self, form, user):
        self.form, self.user = form, user


# A field whose name holds one of these is never written into a page. "token"
# is the signed stamp on an Undo.
_SECRET_FIELD_WORDS = ("password", "secret", "token", "webhook", "api_key", "apikey")


def _sent_from_this_site(request: Request) -> bool:
    """True only when the browser says the form was on a page of this host.

    main.py refuses an Origin or Referer that names another host, but lets a
    request through that has neither. That is not proof enough here.
    """
    source = request.headers.get("origin") or request.headers.get("referer")
    return bool(source) and urlsplit(source).netloc == request.headers.get("host")


async def check_expired_form(request: Request, user=Depends(require_login)):
    """Answer a form whose CSRF token is no longer valid.

    What was typed comes back on a page that can send it again, but only if
    the form came from this site and holds no secret: that page carries a new
    token, so another site must never be able to fill it in. Any other form
    goes on to its route, which checks the token itself and saves nothing. An
    htmx request gets only the message, because its page still holds what was
    typed.
    """
    if request.method != "POST":
        return
    form = await request.form()
    token = form.get("csrf_token")
    if token is None or validate_csrf_token(str(token), get_session_cookie(request)):
        return
    if _is_htmx(request):
        flash(request, EXPIRED_IN_PAGE, "error")
        raise HTTPException(status_code=403, detail=EXPIRED_IN_PAGE)
    names = {name.lower() for name in form} - {"csrf_token"}
    has_secret = any(word in name for name in names for word in _SECRET_FIELD_WORDS)
    if names and not has_secret and _sent_from_this_site(request):
        raise ExpiredForm(form, user)
    flash(request, EXPIRED, "error")


async def expired_form_page(request: Request, exc: ExpiredForm):
    """check_expired_form decides which forms may come here."""
    return _send_again_page(
        request, exc.user, exc.form, "This page had expired, so nothing was saved.",
        back=_back(request, "/"), status_code=403,
    )


def _send_again_page(request, user, form, error, *, back, status_code):
    """A refused form again, with a new token. Nothing happens until the
    person sends it."""
    fields = [(name, str(value)) for name, value in form.multi_items() if name != "csrf_token"]
    ours = {"was", "back", "next", "confirm"}
    if form.get("next") == "pipeline":  # a card carries the board's filters
        ours |= {"q", "tag", "service", "owner", "due", "lost"}
    return templates.TemplateResponse(request, "admin/expired_form.html", {
        "request": request, "user": user, "fields": fields, "error": error,
        # What the person would recognise: not our own fields or ids, but every custom field.
        "typed": [
            (_words(name.removeprefix("cf_")), value)
            for name, value in fields
            if value.strip() and (name.startswith("cf_") or not (
                name in ours or name.endswith(("_id", "_ids"))))
        ],
        "back": back,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }, status_code=status_code)


def live_version(request: Request, _user=Depends(require_login)):
    """Live refresh: app.js asks for the page again with the version it shows,
    and gets a 204 while nothing in the database has changed. The version is
    read before the route reads its data, so no change can fall in between. The
    date is in it because "due today" changes at midnight. The session and the
    hour are in it so that a page left open gets new form tokens, which belong
    to one session and last CSRF_MAX_AGE, also when nothing else changes.
    """
    hour = datetime.now(timezone.utc).strftime("%Y-%m-%d %H")
    parts = (get_session_cookie(request), hour, operator_today(), change_stamp())
    version = hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()
    if request.method == "GET" and request.headers.get("x-live-version") == version:
        raise HTTPException(status_code=204)
    request.state.live_version = version


_EVERY_PAGE = [Depends(check_expired_form), Depends(live_version)]
router = APIRouter(prefix="", tags=["admin"], dependencies=_EVERY_PAGE)
# Deals/Pipeline/Leads live under /crm; Services/Stages/Automations/
# Lost-reasons/Offers/ICP live under /definitions (each route's own path
# literal already includes its prefix) — both share this same router
# object since it carries no prefix of its own. Contacts and Settings'
# account page stay unprefixed.
crm_router = APIRouter(prefix="", tags=["admin"], dependencies=_EVERY_PAGE)
# Calls (today's call queue + the per-deal call view/outcome/offer actions
# reached from it) live under /actions.
actions_router = APIRouter(prefix="", tags=["admin"], dependencies=_EVERY_PAGE)
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["tel_href"] = to_tel_href
templates.env.tests["dialable"] = has_callable_phone
templates.env.tests["http_url"] = lambda value: bool(
    isinstance(value, str)
    and (value.lower().startswith("http://") or value.lower().startswith("https://"))
)


def _date_input(value):
    """A stored or posted date as YYYY-MM-DD. Unreadable text is left as it is."""
    parsed = parse_action_date(value)
    return parsed.isoformat() if parsed else (value or "")


def _unreadable_date(value):
    return bool(str(value or "").strip()) and parse_action_date(value) is None


def _next_action_date_update(posted, saved=None):
    """({"next_action_date": ...}, error) for a deal or lead form.

    An unreadable date that was already stored and comes back unchanged is
    left out of the update, so it can't block or be lost in another edit.
    """
    if not _unreadable_date(posted):
        return {"next_action_date": _date_input((posted or "").strip()) or None}, None
    if "".join(posted.split()) == "".join(str(saved or "").split()):
        return {}, None
    return {}, "Dates must be YYYY-MM-DD."


@pass_context
def _invalid_attrs(context, field_id):
    """Ties the message in #form-error to the inputs named in `error_fields`."""
    if field_id not in (context.get("error_fields") or ()):
        return ""
    return Markup(' aria-invalid="true" aria-describedby="form-error"')


templates.env.filters["date_input"] = _date_input
templates.env.tests["unreadable_date"] = _unreadable_date
templates.env.globals["invalid_attrs"] = _invalid_attrs


def _form_values(fields, saved=None, posted=None):
    """{field: value} for a form: what was posted, else what is saved."""
    values = {}
    for field in fields:
        source = posted if posted is not None and field in posted else (saved or {})
        value = source.get(field)
        values[field] = "" if value is None else value
    return values


def _with_posted(rows, posted_id, load):
    """`rows`, plus the posted row if a select would otherwise drop it."""
    row_id = _safe_int(posted_id) if posted_id else None
    if row_id is None or any(row["id"] == row_id for row in rows):
        return rows
    row = load(row_id)
    return rows + [dict(row)] if row else rows


def _unwrap_figure(value):
    """A campaign metric dict displays its `value`. Other values pass through."""
    if isinstance(value, dict) and "formula" in value:
        return value.get("value")
    return value


def _format_metric(value):
    """A count or amount for a campaign table. Blank stays an em dash."""
    value = _unwrap_figure(value)
    if value is None or isinstance(value, bool):
        return "—"
    if isinstance(value, int):
        return str(value)
    try:
        number = float(value)
    except Exception:
        return "—"
    if not math.isfinite(number):
        return "—"
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    text = f"{number:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _format_pct(value):
    if value is None or isinstance(value, bool):
        return "—"
    try:
        number = float(value)
    except Exception:
        return "—"
    if not math.isfinite(number):
        return "—"
    return f"{round(number * 100)}%"


def _format_points(value):
    """A percent that is already on a 0–100 scale."""
    value = _unwrap_figure(value)
    if value is None or isinstance(value, bool):
        return "—"
    try:
        number = float(value)
    except Exception:
        return "—"
    if not math.isfinite(number):
        return "—"
    rounded = round(number, 1)
    if rounded == int(rounded):
        return f"{int(rounded)}%"
    return f"{rounded}%"


# The inputs of a campaign figure, as people read them. `unclamped_days` is left
# out: it only repeats the dates beside it.
_HOVER_LABELS = {
    "target": "Target", "actual": "Actual", "remaining": "Remaining",
    "deals": "All deals", "counted": "Counted", "touched": "Contacted",
    "won": "Won", "lost": "Lost", "disqualified": "Disqualified",
    "contact_events": "Contacts", "conversation_events": "Conversations",
    "advanced_events": "Advanced",
    "summed": "Deals with a value", "missing_value": "Deals without a value",
    "start_date": "Starts", "deadline": "Deadline", "today": "Today is",
    "days_total": "Days in the campaign", "window_days": "Days in the campaign",
    "days_elapsed": "Days elapsed", "days_remaining": "Days remaining",
    "days_per_week": "Days in a week", "days_per_month": "Days in a month",
    "days_per_year": "Days in a year",
    "overlap_days": "Campaign days in this period",
    "window_days_through_period_end": "Campaign days to the end of this period",
    "through_previous": "Earlier periods", "this_period": "This period",
    "percent_complete": "Complete", "percent_elapsed": "Time elapsed",
}
_HOVER_DATES = {"start_date", "deadline", "today"}
_HOVER_PERCENTS = {"percent_complete", "percent_elapsed"}
_HOVER_AMOUNTS = {"target", "actual", "remaining", "counted", "through_previous", "this_period"}


@pass_context
def _format_hover(context, node, is_money=False):
    """What a campaign figure was worked out from, in plain words, and why it is
    blank. `is_money` is for the won value target, whose inputs are amounts."""
    if not isinstance(node, dict):
        return ""
    parts = []
    for key, value in (node.get("inputs") or {}).items():
        if value is None or key not in _HOVER_LABELS:
            continue
        if key in _HOVER_DATES:
            text = short_date(parse_action_date(value))
        elif key in _HOVER_PERCENTS:
            text = _format_points(value)
        elif is_money and key in _HOVER_AMOUNTS:
            text = _money(context, value)
        else:
            text = _format_metric(value)
        parts.append(f"{_HOVER_LABELS[key]} {text}.")
    note = node.get("note")
    if note:
        if note == ZERO_LENGTH_WINDOW:
            note = "the deadline is before the start"
        parts.append(f"{note[0].upper()}{note[1:]}.")
    return " ".join(parts)


def _icp_label(criterion):
    label = icp_service.criterion_display(criterion) if isinstance(criterion, dict) else criterion or ""
    return icp_service.MATCHABLE_FIELDS.get(label, label)


# Codes whose plain words aren't just the code with spaces.
_CODE_WORDS = {
    "opportunity": "deal",
    "system": "update",  # an activity's type: the app's own wording, whoever did it
    "identity": "a name or contact detail",
    "linkedin_url": "LinkedIn URL",
}


def _words(code):
    """A stored code (`no_research_notes`) as words for the screen."""
    return _CODE_WORDS.get(code) or str(code or "").replace("_", " ")


templates.env.filters["metric"] = _format_metric
templates.env.filters["pct"] = _format_pct
templates.env.filters["points"] = _format_points
templates.env.filters["hover"] = _format_hover
templates.env.filters["icp_label"] = _icp_label
templates.env.filters["words"] = _words
templates.env.filters["day"] = format_day
templates.env.filters["when"] = format_when


@pass_context
def _money(context, value):
    """An amount in the signed-in user's currency (Settings > Currency)."""
    return offers_service.format_money(_unwrap_figure(value), context["user"]["currency"])


@pass_context
def _stage_label(context, key):
    """A stage's current label, one query per request. A deleted stage shows its key."""
    state = context["request"].state
    labels = getattr(state, "stage_labels", None)
    if labels is None:
        labels = state.stage_labels = {s["key"]: s["label"] for s in pipeline_stages.list_stages()}
    return labels.get(key, key)


@pass_context
def _activity_text(context, activity):
    """An activity's body for a timeline. The stored text keeps stage keys."""
    body = activity_display_body(activity.get("body") or "")
    if activity.get("type") != "system":
        return body

    def labelled(line):
        old, sep, new = line.removeprefix(STAGE_CHANGED_PREFIX).partition(STAGE_CHANGED_SEP)
        if not sep or not line.startswith(STAGE_CHANGED_PREFIX):
            return line
        return stage_changed_body(_stage_label(context, old), _stage_label(context, new))

    if body.startswith(UNDONE_PREFIX):  # quotes the lines of the move it undid
        quoted = body.removeprefix(UNDONE_PREFIX).split(UNDONE_SEP)
        return UNDONE_PREFIX + UNDONE_SEP.join(map(labelled, quoted))
    return labelled(body)


@pass_context
def _actor(context, activity):
    """Who made an activity, in a few words. A key is always marked "(agent)", whatever its label."""
    name = activity.get("actor_name")
    if activity["actor_type"] == AGENT:
        return f"{name} (agent)"
    if activity["actor_type"] == USER:
        return "You" if activity.get("actor_id") == context["user"]["id"] else name
    set_off_by = activity.get("set_off_by")
    return f"System, set off by {set_off_by}" if set_off_by else "System"


templates.env.filters["actor"] = _actor
templates.env.filters["money"] = _money
templates.env.filters["stage_label"] = _stage_label
templates.env.filters["activity_text"] = _activity_text

# Plain-language help for people with no CRM/technical background — one
# shared doc (docs/WELCOME.md), one section per object, linked by anchor.
# Not served by this app (see docs/ package.json: doc-build-time only), so
# this points at the upstream repo, same as docs/_includes/base.njk already
# does for its own GitHub link.
HELP_DOC_URL = "https://github.com/sevasek/agent-crm/blob/main/docs/WELCOME.md"


def help_url(anchor=None):
    return HELP_DOC_URL if not anchor else f"{HELP_DOC_URL}#{anchor}"


templates.env.globals["help_url"] = help_url

# SQLite INTEGER is signed 64-bit; Python's int is unbounded, so an
# out-of-range value would raise OverflowError on bind rather than fail
# validation here. Same bounds/shape as api.py's _safe_int for /api/v1/stages.
_SQLITE_INT_MIN = -(2**63)
_SQLITE_INT_MAX = 2**63 - 1


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


def _back(request, default):
    """The page a form was on, if it is one of ours that can be opened again."""
    ref = urlsplit(request.headers.get("referer", ""))
    # A form error is rendered by the POST itself, at a URL with no GET page.
    scope = {"type": "http", "method": "GET", "path": ref.path, "root_path": "", "headers": []}
    if not ref.path or not any(
        r.matches(scope)[0] == Match.FULL for r in request.app.router.routes
    ):
        return default
    return safe_return_to(ref.path + (f"?{ref.query}" if ref.query else "")) or default


def _go(request, location):
    """Send the browser to `location`, from a form or from an htmx request."""
    if _is_htmx(request):
        return HTMLResponse("", headers={"HX-Redirect": location})
    return RedirectResponse(location, status_code=303)


def not_found_page(request, user, noun="page", status_code=404, headers=None):
    """A 404 with the navigation. `noun` is page, or the kind of record that isn't there."""
    return templates.TemplateResponse(
        request, "not_found.html", {"request": request, "user": user, "noun": noun},
        status_code=status_code, headers=headers,
    )


def server_error_page(request):
    """A 500 with the navigation. It must not read the database, which may be what
    failed, so the user is the one the request had already looked up."""
    return templates.TemplateResponse(
        request, "server_error.html",
        {"request": request, "user": getattr(request.state, "user", None)}, status_code=500,
    )


def _short(name, fallback="record"):
    name = " ".join(str(name or fallback).split())
    return name if len(name) <= 80 else name[:79] + "…"


def _deal_name(deal):
    """What a message calls a deal or lead: "Jane Doe (Consulting)"."""
    partner = get_partner(deal["partner_id"]) if deal.get("partner_id") else None
    service = get_service(deal["service_id"]) if deal.get("service_id") else None
    name = _short(
        deal.get("card_title") or (partner or {}).get("name") or deal.get("company_name")
        or deal.get("contact_name") or deal.get("name"),
        fallback=f"#{deal['id']}",
    )
    if service and deal.get("type") != "lead":
        name += f" ({_short(service['name'])})"
    return name


def _render_partial(name, **context):
    return templates.env.get_template(name).render(context)


def _safe_int(value):
    """int from a form field's string (or a real int/float), within
    SQLite's signed 64-bit range; None for anything else — never raises."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if _SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX else None
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        value = int(value)
        return value if _SQLITE_INT_MIN <= value <= _SQLITE_INT_MAX else None
    return None


# ==================== Tag colours ====================
# The colours a deal tag can have (Definitions -> Tags). They are the user's
# own labels, separate from the interface palette in style.css.
_PALETTE_SLOTS = [
    {"name": "blue", "light": "#2a78d6", "dark": "#3987e5"},
    {"name": "orange", "light": "#eb6834", "dark": "#d95926"},
    {"name": "aqua", "light": "#1baf7a", "dark": "#199e70"},
    {"name": "yellow", "light": "#eda100", "dark": "#c98500"},
    {"name": "magenta", "light": "#e87ba4", "dark": "#d55181"},
    {"name": "violet", "light": "#9085e9", "dark": "#8275e3"},
]


def _srgb_channel(value):
    value /= 255
    return value / 12.92 if value <= 0.03928 else ((value + 0.055) / 1.055) ** 2.4


def _relative_luminance(hex_color):
    hex_color = hex_color.lstrip("#")
    r, g, b = (int(hex_color[i:i + 2], 16) for i in (0, 2, 4))
    return 0.2126 * _srgb_channel(r) + 0.7152 * _srgb_channel(g) + 0.0722 * _srgb_channel(b)


def _contrast_ratio(hex_a, hex_b):
    lum_a, lum_b = _relative_luminance(hex_a), _relative_luminance(hex_b)
    lighter, darker = max(lum_a, lum_b), min(lum_a, lum_b)
    return (lighter + 0.05) / (darker + 0.05)


def _best_text_color(bg_hex):
    """Black or white, whichever has the higher WCAG contrast on bg_hex."""
    return "#ffffff" if _contrast_ratio(bg_hex, "#ffffff") >= _contrast_ratio(bg_hex, "#000000") else "#000000"


# Deal tag pills: a tag's `color` is a slot name; text is whichever of
# black/white contrasts more with that slot, per mode (tests/test_tags.py
# checks every slot is >= 4.5:1).
TAG_PILL_COLORS = {
    slot["name"]: {
        "bg_light": slot["light"], "bg_dark": slot["dark"],
        "fg_light": _best_text_color(slot["light"]),
        "fg_dark": _best_text_color(slot["dark"]),
    }
    for slot in _PALETTE_SLOTS
}


def tag_defs(request):
    """{tag: definition} for pills and the Tags datalist, one query per request."""
    defs = getattr(request.state, "tag_defs", None)
    if defs is None:
        defs = request.state.tag_defs = {t["tag"]: t for t in list_tag_definitions()}
    return defs


templates.env.globals["tag_defs"] = tag_defs
templates.env.globals["tag_pill_colors"] = TAG_PILL_COLORS


def org_words(request):
    """The organisation label, one query per request:
    {"singular", "plural", "lower", "lower_plural"}."""
    words = getattr(request.state, "org_words", None)
    if words is None:
        label = org_label()
        words = request.state.org_words = {
            **label, "lower": label["singular"].lower(), "lower_plural": label["plural"].lower(),
        }
    return words


templates.env.globals["org_words"] = org_words


templates.env.globals["search_max"] = MAX_QUERY


# ==================== Today: the landing page ====================
_TODAY_FOLLOW_UPS = 10
_TODAY_ROWS = 5


def _record_name(deal):
    """What a list calls a deal or lead, from a row of `list_deals`."""
    if deal["type"] == "lead":
        return lead_label(deal)
    return deal.get("card_title") or deal["partner_name"] or f"Deal #{deal['id']}"


def _task_deal_names(tasks):
    ids = {t["deal_id"] for t in tasks}
    return {d["id"]: _record_name(d)
            for d in (list_deals(deal_ids=ids, type="all", include_lost=True) if ids else [])}


def _today_page(request, user, *, error=None, posted=None, status_code=200):
    """`posted` is a refused change of a follow-up: {"deal_id", "next_action_date" (None
    for Done), "merged_into": (id, name) of the record it was merged into, or None}."""
    from app.services.delegated_tasks import list_tasks

    today = operator_today()
    follow_ups, due = next_follow_ups(_TODAY_FOLLOW_UPS, today=today)
    for deal in follow_ups:
        deal["label"] = _record_name(deal)
        deal["was"] = json.dumps([deal["next_action"] or "", deal["next_action_date"] or ""])
    calls = list_todays_calls(limit=None)
    tasks = list_tasks(open_only=True)
    yesterday = datetime.combine(today - timedelta(days=1), time.min, operator_zone())
    since = yesterday.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    return templates.TemplateResponse(request, "admin/today.html", {
        "request": request, "user": user,
        "follow_ups": follow_ups, "deals_due": due["opportunity"], "leads_due": due["lead"],
        "calls": calls[:_TODAY_ROWS], "calls_total": len(calls),
        "tasks": tasks[:_TODAY_ROWS], "tasks_total": len(tasks),
        "deal_names": _task_deal_names(tasks[:_TODAY_ROWS]),
        "activities": list_recent_activities(by=AGENT, since=since, limit=_TODAY_ROWS),
        "activities_total": count_recent_activities(by=AGENT, since=since),
        "error": error, "posted": posted or {},
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }, status_code=status_code)


@router.get("/today", response_class=HTMLResponse)
async def today_page(request: Request, user=Depends(require_login)):
    return _today_page(request, user)


@router.post("/today")
async def follow_up_submit(
    request: Request, deal_id: str = Form(""), follow_up: str = Form(""), was: str = Form(""),
    next_action_date: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    """Complete a follow-up on the Today page, or move it to another date."""
    back = RedirectResponse("/today", status_code=303)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return back
    deal = get_deal(_safe_int(deal_id))
    if not deal:
        flash(request, "That record no longer exists. Nothing was saved.", "error")
        return back
    name = _deal_name(deal)

    def refuse(error, status_code, merged_into=None):
        return _today_page(request, user, error=error, status_code=status_code, posted={
            "deal_id": deal["id"], "merged_into": merged_into,
            "next_action_date": next_action_date if follow_up == "move" else None,
        })

    move_to = None
    if follow_up == "move":
        update, error = _next_action_date_update(next_action_date)
        move_to = update.get("next_action_date")
        if not move_to:
            return refuse(f"{name} was not moved. {error or 'Pick a date.'}", 400)
    elif follow_up != "done":
        return back
    try:
        action, day = json.loads(was)
    except (ValueError, TypeError, RecursionError):
        action = day = None
    if isinstance(action, str) and isinstance(day, str):
        error = change_follow_up(deal["id"], (action, day), move_to)
    else:
        error = "changed"
    now = get_deal(deal["id"])
    if not now:
        flash(request, f"{name} no longer exists. Nothing was saved.", "error")
        return back
    if error == "closed":
        target, step, seen = None, now, {now["id"]}
        # A merged record's target may be merged too, and two may point at each other.
        while step and step["merged_into_id"] and step["merged_into_id"] not in seen:
            seen.add(step["merged_into_id"])
            target = step = get_deal(step["merged_into_id"])
        return refuse(
            f"{name} was {'merged' if target else 'closed'} after you opened this page. Nothing was saved.",
            409, merged_into=(target["id"], _deal_name(target)) if target else None,
        )
    if error:
        current = ", ".join(filter(None, (
            now["next_action"], format_day(now["next_action_date"]).striptags(),
        )))
        return refuse(
            f"The next action of {name} was changed after you opened this page. Nothing was saved. "
            + (f"It is now: {current}." if current else "It has none now."), 409,
        )
    flash(request, f"Moved the follow-up for {name} to {format_day(move_to).striptags()}."
          if move_to else f"Completed the follow-up for {name}.")
    return back


@router.get("/today/tasks", response_class=HTMLResponse)
async def open_tasks_page(request: Request, page: str = "", user=Depends(require_login)):
    from app.services.delegated_tasks import list_tasks

    view = ListPage("/today/tasks", {"due": False}, [], default="due", page=_safe_int(page) or 1)
    tasks = view.show(list_tasks(open_only=True))
    return templates.TemplateResponse(request, "admin/open_tasks.html", {
        "request": request, "user": user, "view": view,
        "tasks": tasks, "deal_names": _task_deal_names(tasks),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


# ==================== Search ====================
@router.get("/search", response_class=HTMLResponse)
async def search_page(request: Request, q: str = "", kind: str = "", user=Depends(require_login)):
    """The results page. The bar's live results are its `.search-results`."""
    return templates.TemplateResponse(request, "admin/search.html", {
        "request": request, "user": user, "search": search_all(q, kind),
    })


@router.get("/contacts/partners", response_class=HTMLResponse)
async def dashboard(
    request: Request, q: str = "", tag: list[str] = Query(default=[]),
    sort: str = "", dir: str = "", page: str = "", user=Depends(require_login),
):
    wanted_tags, impossible = coerce_partner_tag_filter(tag)
    view = ListPage(
        "/contacts/partners", dict.fromkeys(("name", "type", "company", "email", "phone", "tags"), False),
        # An impossible tag stays in the links, so the page still says a filter is on.
        [("q", q.strip()), *(("tag", t) for t in (tag if impossible else wanted_tags))],
        default="name", sort=sort, direction=dir, page=_safe_int(page) or 1,
    )
    partners = view.show([] if impossible else list_partners(
        q, tags=wanted_tags, sort=view.sort, direction="desc" if view.descending else "asc",
    ))
    attach_partner_tags(partners)
    return templates.TemplateResponse(request, "admin/partners.html", {
        "request": request, "user": user, "partners": partners, "q": q, "view": view,
        "any_records": bool(partners) or has_partners(),
        "current_tags": wanted_tags,
    })


_PARTNER_FORM_FIELDS = (
    "name", "is_company", "parent_id", "email", "phone", "website", "title",
    "address", "preferred_channel", "industry", "team_size", "owner_key",
    *(field for field, _label, _hosts in SOCIAL_PLATFORMS),
)


def _partner_form_context(request, user, partner, csrf_token, error=None, form_tags=None,
                          posted=None, error_fields=()):
    return {
        "form": _form_values(_PARTNER_FORM_FIELDS, partner, posted),
        "error_fields": error_fields,
        "request": request, "user": user, "companies": list_companies(),
        "partner": partner, "csrf_token": csrf_token,
        "social_fields": [(field, label) for field, label, _hosts in SOCIAL_PLATFORMS],
        "error": error,
        "form_tags": form_tags,
    }


async def _partner_form_error(request, user, partner, error, field):
    posted = await request.form()
    return templates.TemplateResponse(
        request, "admin/partner_form.html",
        _partner_form_context(
            request, user, partner, generate_csrf_token(get_session_cookie(request)),
            error=error, form_tags=str(posted.get("tags") or ""),
            # An unticked checkbox is not posted at all.
            posted={"is_company": "", **posted}, error_fields=(field,),
        ),
        status_code=400,
    )


def _partner_fields_from_form(
    *, name, is_company, parent_id, email, phone, website, title, address,
    preferred_channel, industry, team_size,
    linkedin_url, x_url, instagram_url, facebook_url, youtube_url,
    owner_key="",
):
    """Drop person-only / company-only fields that do not apply to this partner."""
    company = bool(is_company)
    return {
        "name": name,
        "is_company": company,
        "parent_id": None if company else (int(parent_id) if parent_id else None),
        "email": email,
        "phone": phone,
        "website": website,
        "title": "" if company else title,
        "address": address,
        "preferred_channel": preferred_channel,
        "industry": industry,
        "team_size": team_size if company else "",
        "linkedin_url": linkedin_url,
        "x_url": x_url,
        "instagram_url": instagram_url,
        "facebook_url": facebook_url,
        "youtube_url": youtube_url,
        "owner_key": owner_key,
    }


# ==================== Partners (Contacts app) ====================
@router.get("/contacts/partners/new", response_class=HTMLResponse)
async def new_partner_page(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/partner_form.html", _partner_form_context(
        request, user, None, generate_csrf_token(get_session_cookie(request)),
    ))


@router.post("/contacts/partners/new")
async def new_partner_submit(
    request: Request,
    name: str = Form(""), is_company: str = Form(""), parent_id: str = Form(""),
    email: str = Form(""), phone: str = Form(""), website: str = Form(""), title: str = Form(""),
    address: str = Form(""), preferred_channel: str = Form(""),
    industry: str = Form(""), team_size: str = Form(""),
    linkedin_url: str = Form(""), x_url: str = Form(""), instagram_url: str = Form(""),
    facebook_url: str = Form(""), youtube_url: str = Form(""),
    owner_key: str = Form(""), tags: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/contacts/partners/new", status_code=303)
    if not (name or "").strip():
        return await _partner_form_error(request, user, None, "Name is required.", "name")
    parsed_tags, tag_error = parse_partner_tag_list(tags)
    if tag_error:
        return await _partner_form_error(request, user, None, tag_error, "tags")
    partner_id = create_partner(**_partner_fields_from_form(
        name=name, is_company=is_company, parent_id=parent_id, email=email,
        phone=phone, website=website, title=title, address=address,
        preferred_channel=preferred_channel, industry=industry, team_size=team_size,
        linkedin_url=linkedin_url, x_url=x_url, instagram_url=instagram_url,
        facebook_url=facebook_url, youtube_url=youtube_url, owner_key=owner_key,
    ))
    if parsed_tags:
        apply_partner_tags(partner_id, replace=parsed_tags)
    flash(request, f"Created {_short(name)}.")
    return RedirectResponse(f"/contacts/partners/{partner_id}", status_code=303)


_ROLLUP_ACTIVITY_LIMIT = 10


def _company_rollup(children):
    """Open deals and recent activity of the people at a company."""
    if not children:
        return {"people_deals": {}, "people_activities": []}
    names = {c["id"]: c["name"] for c in children}
    won = set(pipeline_stages.won_stage_keys())
    people_deals = {
        pid: [deal for deal in list_deals(partner_id=pid) if deal.get("stage") not in won]
        for pid in names
    }
    people_activities = []
    for pid, name in names.items():
        for item in list_activities_for_partner(pid):
            item["partner_name"] = name
            people_activities.append(item)
    people_activities.sort(key=lambda a: (a.get("occurred_at") or "", a["id"]), reverse=True)
    return {
        "people_deals": people_deals,
        "people_activities": people_activities[:_ROLLUP_ACTIVITY_LIMIT],
    }


_METRIC_FORM_ERRORS = {
    **METRIC_ERROR_MESSAGES,
    "invalid_captured_at": "Captured must be a date or a timestamp, such as 2026-08-01 or 2026-08-01T15:04:00Z.",
}


_METRIC_ERROR_FIELDS = {
    "invalid_metric_key": ("metric_key",), "invalid_source": ("source",),
    "invalid_value": ("numeric_value",), "invalid_captured_at": ("captured_at",),
}


def _partner_detail_context(request, user, partner, *, metric_error=None, metric_form=None,
                            next_action_form=None, note_form=None):
    from app.services.campaigns import campaign_links_for_tags
    from app.services.delegated_tasks import list_tasks

    partner_id = partner["id"]
    activities = list_activities_for_partner(partner_id)
    deals = annotate_deals(list_deals(partner_id=partner_id, include_lost=True))
    open_deals, closed_deals = [], []
    for d in deals:
        # A rejected next action is shown again even if its deal has closed since.
        is_open = d["outcome"] == "open" or d["id"] == (next_action_form or {}).get("deal_id")
        (open_deals if is_open else closed_deals).append(d)
    for d in open_deals:
        d["campaign_links"] = campaign_links_for_tags(d.get("tags"))
    children = get_children(partner_id) if partner["is_company"] else []
    company = get_partner(partner["parent_id"]) if partner["parent_id"] else None
    latest, _lookup_error = latest_snapshots(partner_id)
    company_latest = []
    if company and not partner["is_company"]:
        company_latest, _lookup_error = latest_snapshots(company["id"])
    return {
        "request": request, "user": user, "partner": partner,
        "partner_tags": tags_for_partner(partner_id),
        "children": children,
        "company": company,
        "open_deals": open_deals, "closed_deals": closed_deals,
        "leads": list_deals(partner_id=partner_id, type="lead"),
        "tasks": list_tasks(partner_id=partner_id),
        "deal_names": {d["id"]: d["service_name"] for d in deals},
        **_company_rollup(children),
        "activities": activities,
        "services": list_services(active_only=True),
        "stages": pipeline_stages.list_stages(),
        "social_links": listed_social_links(partner),
        "latest_metrics": latest or [],
        "metric_history": recent_snapshots(partner_id, limit=10),
        "company_latest_metrics": company_latest or [],
        "metric_error": _METRIC_FORM_ERRORS.get(metric_error, metric_error) if metric_error else None,
        "error_fields": _METRIC_ERROR_FIELDS.get(metric_error, ()),
        "metric_form": metric_form or {},
        "next_action_form": next_action_form or {},
        "note_form": note_form,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }


@router.get("/contacts/partners/{partner_id}", response_class=HTMLResponse)
async def partner_detail(request: Request, partner_id: int, user=Depends(require_login)):
    partner = get_partner(_safe_int(partner_id))
    if not partner:
        return not_found_page(request, user, "partner")
    return templates.TemplateResponse(
        request, "admin/partner_detail.html",
        _partner_detail_context(request, user, partner),
    )


@router.post("/contacts/partners/{partner_id}/metrics")
async def record_partner_metric_submit(
    request: Request, partner_id: int,
    metric_key: str = Form(""),
    numeric_value: str = Form(""),
    text_value: str = Form(""),
    source: str = Form(""),
    captured_at: str = Form(""),
    csrf_token: str = Form(...),
    user=Depends(require_login),
):
    partner = get_partner(partner_id)
    if not partner:
        return RedirectResponse("/contacts/partners", status_code=303)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/contacts/partners/{partner_id}", status_code=303)
    _row, error = record_snapshot(
        partner_id, metric_key, source,
        numeric_value=numeric_value,
        text_value=text_value,
        captured_at=captured_at,
    )
    if error:
        return templates.TemplateResponse(
            request, "admin/partner_detail.html",
            _partner_detail_context(
                request, user, partner, metric_error=error, metric_form=await request.form(),
            ),
            status_code=400,
        )
    flash(request, f"Recorded {_short(metric_key)} for {_short(partner['name'])}.")
    return RedirectResponse(f"/contacts/partners/{partner_id}#intel", status_code=303)


@router.get("/contacts/partners/{partner_id}/edit", response_class=HTMLResponse)
async def edit_partner_page(request: Request, partner_id: int, user=Depends(require_login)):
    partner = get_partner(_safe_int(partner_id))
    if not partner:
        return not_found_page(request, user, "partner")
    return templates.TemplateResponse(request, "admin/partner_form.html", _partner_form_context(
        request, user, partner, generate_csrf_token(get_session_cookie(request)),
        form_tags=", ".join(tags_for_partner(partner_id)),
    ))


@router.post("/contacts/partners/{partner_id}/edit")
async def edit_partner_submit(
    request: Request, partner_id: int,
    name: str = Form(""), is_company: str = Form(""), parent_id: str = Form(""),
    email: str = Form(""), phone: str = Form(""), website: str = Form(""), title: str = Form(""),
    address: str = Form(""), preferred_channel: str = Form(""),
    industry: str = Form(""), team_size: str = Form(""),
    linkedin_url: str = Form(""), x_url: str = Form(""), instagram_url: str = Form(""),
    facebook_url: str = Form(""), youtube_url: str = Form(""),
    owner_key: str = Form(""), tags: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/contacts/partners/{partner_id}/edit", status_code=303)
    if not get_partner(partner_id):
        flash(request, "That partner no longer exists, so nothing was saved.", "error")
        return RedirectResponse("/contacts/partners", status_code=303)
    if not (name or "").strip():
        return await _partner_form_error(
            request, user, get_partner(partner_id), "Name is required.", "name",
        )
    parsed_tags, tag_error = parse_partner_tag_list(tags)
    if tag_error:
        return await _partner_form_error(
            request, user, get_partner(partner_id), tag_error, "tags",
        )
    fields = _partner_fields_from_form(
        name=name, is_company=is_company, parent_id=parent_id, email=email,
        phone=phone, website=website, title=title, address=address,
        preferred_channel=preferred_channel, industry=industry, team_size=team_size,
        linkedin_url=linkedin_url, x_url=x_url, instagram_url=instagram_url,
        facebook_url=facebook_url, youtube_url=youtube_url, owner_key=owner_key,
    )
    fields["is_company"] = 1 if fields["is_company"] else 0
    update_partner(partner_id, **fields)
    apply_partner_tags(partner_id, replace=parsed_tags or [])
    flash(request, f"Saved {_short(name)}.")
    return RedirectResponse(f"/contacts/partners/{partner_id}", status_code=303)


@router.post("/contacts/partners/{partner_id}/activities")
async def add_activity(
    request: Request, partner_id: int,
    type: str = Form("note"), body: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    partner = get_partner(partner_id)
    if not partner:
        return RedirectResponse("/contacts/partners", status_code=303)
    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        if not body.strip():
            return templates.TemplateResponse(
                request, "admin/partner_detail.html",
                _partner_detail_context(request, user, partner, note_form=await request.form()),
                status_code=400,
            )
        else:
            try:
                log_activity(partner_id, type, body)
                flash(request, f"Added the {_short(type)} to {_short(partner['name'])}.")
            except ValueError:  # the partner went away between the check and the write
                flash(request, "That partner no longer exists, so nothing was added.", "error")
    return RedirectResponse(f"/contacts/partners/{partner_id}", status_code=303)


# ==================== Services (catalog) ====================
def _definition_usage(column):
    """Open deal/lead counts and campaigns per service or offer id."""
    from app.services.campaigns import list_campaigns

    campaigns = {}
    for c in list_campaigns():
        if c.get(column):
            campaigns.setdefault(c[column], []).append(c)
    return {"usage_counts": open_record_counts(column), "usage_campaigns": campaigns}


@crm_router.get("/definitions/services", response_class=HTMLResponse)
async def services_list(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/services.html", {
        "request": request, "user": user, "services": list_services(),
        **_definition_usage("service_id"),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


# Each kind of definition has a list of plain rows (admin/<kind>s.html) and one
# form page to add or edit a record (admin/<kind>_form.html).
def _definition_form(request, user, kind, url, form, *, item=None, key=None, error=None,
                     error_fields=(), **context):
    return templates.TemplateResponse(request, f"admin/{kind}_form.html", {
        "request": request, "user": user, "noun": _words(kind), "item": item, "form": form,
        "list_url": url, "item_url": f"{url}/{key}" if item else None,
        "error": error, "error_fields": error_fields,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        **context,
    }, status_code=400 if error else 200)


async def _posted(request, *checkboxes):
    """The submitted form. An unticked checkbox is not posted at all, so it is added as ""."""
    form = await request.form()
    return {**dict.fromkeys(checkboxes, ""), **{name: str(value) for name, value in form.items()}}


def _done(request, url, text, level="success"):
    flash(request, text, level)
    return RedirectResponse(url, status_code=303)


def _gone(request, url, noun):
    return _done(request, url, f"That {noun} no longer exists. Nothing was changed.", "error")


_LIST_SLUG_ERROR = "List slug must be lowercase letters, numbers, and hyphens."


def _service_form_page(request, user, service=None, posted=None, error=None, error_fields=()):
    return _definition_form(
        request, user, "service", "/definitions/services",
        _form_values(("name", "slug", "description", "nurture_list_slug", "active"), service, posted),
        item=service, key=service and service["id"], error=error, error_fields=error_fields,
    )


@crm_router.get("/definitions/services/new", response_class=HTMLResponse)
async def new_service_page(request: Request, user=Depends(require_login)):
    return _service_form_page(request, user)


@crm_router.post("/definitions/services/new")
async def new_service_submit(
    request: Request,
    name: str = Form(""), slug: str = Form(""), description: str = Form(""),
    nurture_list_slug: str = Form(""), csrf_token: str = Form(...), user=Depends(require_login),
):
    posted = await request.form()

    def invalid(error, field):
        return _service_form_page(
            request, user, posted=posted, error=error, error_fields=(field,),
        )

    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/definitions/services", status_code=303)
    if not is_valid_slug(slug):
        return invalid("Slug must be lowercase letters, numbers, and hyphens.", "slug")
    if get_service_by_slug(slug):
        return invalid("A service with that slug already exists.", "slug")
    if not (name or "").strip():
        return invalid("Name is required.", "name")
    if nurture_list_slug and not is_valid_slug(nurture_list_slug):
        return invalid(_LIST_SLUG_ERROR, "nurture_list_slug")
    create_service(name, slug, description, nurture_list_slug)
    flash(request, f"Created the service {_short(name)}.")
    return RedirectResponse("/definitions/services", status_code=303)


@crm_router.get("/definitions/services/{service_id}/edit", response_class=HTMLResponse)
async def edit_service_page(request: Request, service_id: int, user=Depends(require_login)):
    service = get_service(service_id)
    if not service:
        return RedirectResponse("/definitions/services", status_code=303)
    return _service_form_page(request, user, service)


@crm_router.post("/definitions/services/{service_id}/edit")
async def edit_service_submit(
    request: Request, service_id: int,
    name: str = Form(""), description: str = Form(""),
    nurture_list_slug: str = Form(""), active: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/definitions/services", status_code=303)
    if not get_service(service_id):
        flash(request, "That service no longer exists, so nothing was saved.", "error")
        return RedirectResponse("/definitions/services", status_code=303)
    # An unticked checkbox is not posted at all.
    posted = {"active": "", **await request.form()}

    def invalid(error, field):
        return _service_form_page(
            request, user, get_service(service_id), posted=posted, error=error,
            error_fields=(field,),
        )

    if not (name or "").strip():
        return invalid("Name is required.", "name")
    if nurture_list_slug and not is_valid_slug(nurture_list_slug):
        return invalid(_LIST_SLUG_ERROR, "nurture_list_slug")
    update_service(
        service_id, name=name, description=description,
        nurture_list_slug=nurture_list_slug, active=1 if active else 0,
    )
    flash(request, f"Saved the service {_short(name)}.")
    return RedirectResponse("/definitions/services", status_code=303)


# ==================== Today's calls ====================
def _calls_location(campaign_slug: str, include_new: bool) -> str:
    params = {}
    if campaign_slug:
        params["campaign"] = campaign_slug
    if include_new:
        params["include_new"] = "1"
    query = urlencode(params)
    return "/actions/calls" + (f"?{query}" if query else "")


def _calls_context(request, user, *, campaign="", include_new=False):
    from app.services.campaigns import get_campaign_by_slug

    row = None
    error = ""
    slug = (campaign or "").strip().lower()
    if slug:
        row = get_campaign_by_slug(slug)
        if not row:
            error = "No campaign with that slug."
            calls = []
            slug = ""
        else:
            slug = row["slug"]
            calls = list_todays_calls(campaign_slug=slug, include_new=include_new)
    else:
        calls = list_todays_calls()
    return {
        "request": request,
        "user": user,
        "calls": calls,
        "limit": CALL_QUEUE_LIMIT,
        "pool_labels": [s["label"] for s in pipeline_stages.list_stages() if s["is_qualified_pool"]],
        "score_max": SCORE_MAX,
        "outcomes": CALL_OUTCOMES,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        "campaign": row,
        "campaign_slug": slug,
        "include_new": include_new,
        "campaign_error": error,
    }


@actions_router.get("/actions/calls", response_class=HTMLResponse)
async def todays_calls(
    request: Request, campaign: str = "", include_new: str = "",
    user=Depends(require_login),
):
    return templates.TemplateResponse(request, "admin/calls.html", _calls_context(
        request, user,
        campaign=campaign,
        include_new=_truthy_query(include_new),
    ))


# ==================== Moving a deal: ask first, say what happened, undo ====================
# Any form or control that sets a stage works without extra markup: these
# answer 409 with the question, which app.js opens in a dialog and a plain
# form post shows as a page. Both post back to the same URL with the answer.
undo_signer = _LazyCookieSigner("undo-move")
UNDO_MAX_AGE = 60 * 60

_MOVE_ERRORS = {
    "not_found": (404, "That deal no longer exists."),
    "invalid_move": (400, "That is not a stage or outcome this CRM has."),
    "invalid_lost_reason": (400, "Pick a lost reason."),
    "not_an_opportunity": (409, "is a lead. Convert it to a deal before moving it."),
    "lost": (409, "is lost. Restore it before moving it."),
}


def _stage_name(key):
    return _short((pipeline_stages.get_stage(key) or {}).get("label") or key)


def _undo_token(undo):
    return undo_signer.dumps(undo) if undo else None


def _answered(question, lost_reason, confirm):
    if question == "won":
        return confirm == "won"
    return any(r["name"] == lost_reason for r in list_lost_reasons(active_only=True))


def _ask_first(request, user, deal, question, *, back, fields, lost_reason="", note=""):
    context = {
        "question": question, "deal_name": _deal_name(deal), "back": back,
        "action": request.url.path, "fields": fields, "note": note,
        "lost_reasons": list_lost_reasons(active_only=True),
        "error": "Pick a lost reason from the list." if lost_reason else "",
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }
    if _is_htmx(request):
        return HTMLResponse(
            _render_partial("admin/_confirm_move.html", **context),
            status_code=409, headers={"X-Confirm-Move": question},
        )
    return templates.TemplateResponse(
        request, "admin/confirm_move.html", {"request": request, "user": user, **context},
        status_code=409,
    )


async def _refuse_move(request, user, deal, error, back):
    """A move that did not happen: 4xx for htmx, a message on `back` for a form.
    A form with a note gets a page that holds it, ready to send again."""
    status, text = _MOVE_ERRORS[error]
    if error in ("lost", "not_an_opportunity"):
        text = f"{_deal_name(deal)} {text}"
    text += " Nothing was changed."
    form = await request.form()
    if not _is_htmx(request) and str(form.get("note") or "").strip():
        return _send_again_page(request, user, form, text, back=back, status_code=status)
    flash(request, text, "error")
    if _is_htmx(request):
        return Response(text, status_code=status)
    return RedirectResponse(back, status_code=303)


@crm_router.post("/crm/deals/undo")
async def undo_move_submit(
    request: Request, token: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = None
    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        try:
            deal, error = undo_move(undo_signer.loads(token, max_age=UNDO_MAX_AGE))
        except BadData:
            deal, error = None, "expired"
        if error:
            flash(request, {
                "not_found": "That deal no longer exists.",
                "expired": "It is too late to undo that move. Move the deal back by hand.",
            }.get(error, "That deal has changed since, so the move was not undone."), "error")
        else:
            flash(request, f"Undone. {_deal_name(deal)} is back in {_stage_name(deal['stage'])}.")
    return RedirectResponse(_back(
        request, f"/crm/deals/{deal['id']}" if deal else "/crm/pipeline",
    ), status_code=303)


@actions_router.post("/actions/deals/{deal_id}/call-outcome")
async def call_outcome_submit(
    request: Request, deal_id: int,
    outcome: str = Form(""), note: str = Form(""), next: str = Form("calls"),
    campaign: str = Form(""), include_new: str = Form(""),
    lost_reason: str = Form(""), confirm: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    include = _truthy_query(include_new)
    slug = (campaign or "").strip().lower()
    page = f"/actions/deals/{deal_id}/call" if next == "call_view" else _calls_location(slug, include)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(page, status_code=303)
    deal = get_deal(deal_id)
    if deal and deal.get("type") != "opportunity":
        return await _refuse_move(request, user, deal, "not_an_opportunity", page)
    if deal and not deal.get("active", 1) and outcome != "no_answer":
        return await _refuse_move(request, user, deal, "lost", page)
    question = call_outcome_question(deal, outcome)
    if question and not _answered(question, lost_reason, confirm):
        return _ask_first(
            request, user, deal, question, back=page, lost_reason=lost_reason, note=note,
            fields={"outcome": outcome, "next": next, "campaign": campaign, "include_new": include_new},
        )
    undo, error = log_call_outcome(deal_id, outcome, note, lost_reason=lost_reason)
    if error:
        return await _refuse_move(request, user, deal, error, page)
    label = dict((key, text) for key, text, _target in CALL_OUTCOMES)[outcome]
    updated = get_deal(deal_id)
    text = f"Logged {label} for {_deal_name(deal)}."
    if updated["stage"] != deal["stage"]:
        text += f" Moved to {_stage_name(updated['stage'])}."
    if deal["active"] and not updated["active"]:
        text += f" Lost: {_short(lost_reason)}."
    flash(request, text, undo=_undo_token(undo))
    if _is_htmx(request):
        if next == "call_view":
            ctx = _call_view_context(request, user, deal_id)
            if not ctx:
                response = HTMLResponse("")
                response.headers["HX-Redirect"] = _calls_location(slug, include)
                return response
            return HTMLResponse(_render_partial("admin/_call_view_body.html", **ctx))
        return HTMLResponse(_render_partial(
            "admin/_calls_table.html",
            **_calls_context(request, user, campaign=slug, include_new=include),
        ))
    return RedirectResponse(page, status_code=303)


def _call_view_context(request, user, deal_id, *, offer_error=None, offer_form=None):
    deal = get_deal(deal_id)
    if not deal:
        return None
    partner = get_partner(deal["partner_id"])
    service = get_service(deal["service_id"])
    if not partner or not service:
        return None

    activities = list_activities_for_deal(deal_id)[:5]

    score = None
    if deal["stage"] in pipeline_stages.qualified_pool_keys():
        scoring_row = dict(deal)
        scoring_row.update({
            "partner_email": partner.get("email"),
            "partner_title": partner.get("title"),
            "partner_website": partner.get("website"),
            "partner_social_url": primary_social_url(partner),
            "partner_preferred_channel": partner.get("preferred_channel"),
            "qualified_at": get_qualified_at(deal_id, deal["stage"]),
        })
        score = score_deal(scoring_row)

    icp_criteria = icp_service.list_criteria(active_only=True)
    fit = None
    if icp_criteria:
        fit_row = icp_service.build_matchable_row(partner, deal)
        fit = icp_service.score_fit(fit_row, icp_criteria)

    offer = offers_service.get_offer(deal.get("offer_id"))
    offer_options = offers_service.list_offers(active_only=True)

    return {
        "request": request, "user": user,
        "deal": deal, "partner": partner, "service": service,
        "activities": activities, "score": score, "score_max": SCORE_MAX,
        "fit": fit, "offer": offer, "offer_options": offer_options,
        "outcomes": CALL_OUTCOMES,
        "offer_error": offer_error, "offer_form": offer_form or {},
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }


@actions_router.get("/actions/deals/{deal_id}/call", response_class=HTMLResponse)
async def deal_call_view(request: Request, deal_id: int, user=Depends(require_login)):
    """The phone-in-hand view: just what a rep needs mid-call — the number,
    the talk track (pain points/goals/next action), recent history, and the
    outcome buttons. Everything else on the full partner page is noise here."""
    ctx = _call_view_context(request, user, _safe_int(deal_id))
    if not ctx:
        return not_found_page(request, user, "deal")
    return templates.TemplateResponse(request, "admin/call_view.html", ctx)


@actions_router.post("/actions/deals/{deal_id}/offer")
async def set_deal_offer(
    request: Request, deal_id: int,
    offer_id: str = Form(""), csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    if deal and validate_csrf_token(csrf_token, get_session_cookie(request)):
        if not offer_id.strip():
            # The select's "— none —" option: an explicit clear.
            update_deal_fields(deal_id, offer_id=None)
            flash(request, f"Removed the offer from {_deal_name(deal)}.")
        else:
            parsed = _safe_int(offer_id)
            offer = offers_service.get_offer(parsed) if parsed is not None else None
            if offer:
                update_deal_fields(deal_id, offer_id=parsed)
                flash(request, f"Set the offer for {_deal_name(deal)} to {_short(offer['name'])}.")
            else:
                flash(request, "That offer does not exist, so nothing was saved.", "error")
                # Unknown id: leave the existing offer as-is rather than
                # wiping it on garbage input.
    if deal:
        return RedirectResponse(f"/actions/deals/{deal_id}/call", status_code=303)
    return RedirectResponse("/actions/calls", status_code=303)


@actions_router.post("/actions/deals/{deal_id}/offer/new")
async def create_offer_for_deal(
    request: Request, deal_id: int,
    name: str = Form(""), pitch: str = Form(""), proof_point: str = Form(""),
    price_anchor: str = Form(""), csrf_token: str = Form(...), user=Depends(require_login),
):
    """"Create a new offer" from the call view itself — no detour through
    /offers when you think of a better pitch mid-prep."""
    deal = get_deal(deal_id)
    if not deal or not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/actions/deals/{deal_id}/call", status_code=303)
    offer, error = offers_service.create_offer(
        name, pitch=pitch, proof_point=proof_point, price_anchor=price_anchor,
        currency=user["currency"],
    )
    if error:
        context = _call_view_context(
            request, user, deal_id,
            offer_error=_OFFER_ERROR_MESSAGES.get(error, error), offer_form=await request.form(),
        )
        if not context:
            return RedirectResponse("/actions/calls", status_code=303)
        return templates.TemplateResponse(request, "admin/call_view.html", context, status_code=400)
    update_deal_fields(deal_id, offer_id=offer["id"])
    flash(request, f"Created the offer {_short(offer['name'])} for {_deal_name(deal)}.")
    return RedirectResponse(f"/actions/deals/{deal_id}/call", status_code=303)


@actions_router.post("/actions/deals/{deal_id}/call-tel")
async def deal_call_tel(
    request: Request, deal_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    """Fired via `navigator.sendBeacon` alongside a real `<a href="tel:">`
    tap — the actual dial goes through the browser's native, reliable
    tel: link handling; this just logs it. (An earlier version tried to log
    by redirecting the link itself to tel: via a 303, but a custom-scheme
    HTTP redirect isn't the same as a user-gesture link tap and mobile
    Safari in particular doesn't reliably treat it as one.) Best-effort: if
    the deal/CSRF/phone don't check out, the call still happens via the
    href regardless of this endpoint's outcome, so failures here are silent
    rather than surfaced anywhere the user would see them.
    """
    deal = get_deal(deal_id)
    if not deal or not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return Response(status_code=204)
    partner = get_partner(deal["partner_id"])
    phone = (partner or {}).get("phone") or ""
    if not has_callable_phone(phone):
        return Response(status_code=204)
    log_activity(deal["partner_id"], "call", "Called (tapped phone number)", deal_id=deal_id)
    return Response(status_code=204)


@router.post("/contacts/partners/{partner_id}/call-tel")
async def partner_call_tel(
    request: Request, partner_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    partner = get_partner(partner_id)
    phone = (partner or {}).get("phone") or ""
    if not partner or not validate_csrf_token(csrf_token, get_session_cookie(request)) or not has_callable_phone(phone):
        return Response(status_code=204)
    log_activity(partner_id, "call", "Called (tapped phone number)")
    return Response(status_code=204)


# ==================== Deals ====================
def _tag_query(raw: str):
    """A single tag from the deals/pipeline query string.

    Returns (slug or "", error). An empty query is no filter. An invalid
    slug matches nothing and is reported so the page does not show every deal.
    """
    text = (raw or "").strip()
    if not text:
        return "", ""
    slug = normalize_tag(text)
    if not slug:
        return "", "That tag is not a valid slug."
    return slug, ""


def _truthy_query(raw: str, *aliases):
    return (raw or "").strip().lower() in {"1", "true", "yes", *aliases}


def _deals_for_list(stage: str, due: bool, tag: str, lost_stages: set, *, lost_only: bool):
    tag_filter = [tag] if tag else None
    if due and not lost_only:
        return list_due_deals(stage=stage or None, tags=tag_filter)
    deals = annotate_deals(list_deals(stage=stage or None, tags=tag_filter, include_lost=lost_only))
    if lost_only:
        # Older versions left a deal created in a lost stage open. It is on this list too.
        deals = [d for d in deals if not d["active"] or d["stage"] in lost_stages]
    return deals


@crm_router.get("/crm/deals", response_class=HTMLResponse)
async def deals_list(
    request: Request, stage: str = "", due: str = "", tag: str = "",
    lost: str = "", sort: str = "", dir: str = "", page: str = "",
    user=Depends(require_login),
):
    stages = pipeline_stages.list_stages()
    lost_stages = {s["key"] for s in stages if s["is_lost"]}
    lost_filter = _truthy_query(lost, "lost")
    if stage in lost_stages:  # an old link: Lost is one filter, not also a stage
        stage, lost_filter = "", True
    due_filter = _truthy_query(due, "due") and not lost_filter  # a lost deal is never due
    current_tag, tag_error = _tag_query(tag)
    view = ListPage(
        "/crm/deals", DEAL_SORTS,
        [("due", due_filter and "1"), ("lost", lost_filter and "1"), ("stage", stage),
         ("tag", current_tag or tag.strip())],
        default="next_action" if due_filter else "updated",
        sort=sort, direction=dir, page=_safe_int(page) or 1,
    )
    deals = [] if tag_error else _deals_for_list(
        stage, due_filter, current_tag, lost_stages, lost_only=lost_filter,
    )
    deals = view.show(sort_deals(deals, view.sort, view.descending))
    return templates.TemplateResponse(request, "admin/deals.html", {
        "request": request, "user": user, "view": view,
        "deals": deals, "any_records": bool(deals) or has_records("opportunity"),
        "stages": [s for s in stages if not s["is_lost"]],
        "current_stage": stage, "current_due": due_filter,
        "current_lost": lost_filter,
        "current_tag": current_tag, "tag": current_tag or tag.strip(), "tag_error": tag_error,
        "tag_names": [t["tag"] for t in list_tags()],
    })


_PARENT_FORM_ERRORS = {
    "invalid_parent": "Pick a parent deal, or leave it unset.",
    "parent_not_found": "That parent deal does not exist.",
    "parent_partner_mismatch": "Parent deal must belong to the same partner.",
    "parent_cycle": "That parent would create a cycle.",
    "parent_not_opportunity": "Parent must be an opportunity, not a lead.",
}


def _parent_form_error(code):
    return _PARENT_FORM_ERRORS.get(code, "Invalid parent deal.")


def _group_parent_candidates(deals):
    """Optgroups labelled by partner so an unfiltered picker is usable without JS."""
    groups = {}
    for d in deals:
        pid = d["partner_id"]
        if pid not in groups:
            groups[pid] = {
                "partner_id": pid,
                "label": d.get("partner_name") or f"Partner #{pid}",
                "candidates": [],
            }
        groups[pid]["candidates"].append(d)
    return sorted(groups.values(), key=lambda g: (g["label"] or "").lower())


def _deal_parent_context(deal=None, partner_id=0, posted_parent_id=None):
    if deal:
        return {
            "parent_candidates": _with_posted(
                list_parent_candidates(deal["partner_id"], exclude_deal_id=deal["id"]),
                posted_parent_id, get_deal,
            ),
            "parent_candidate_groups": None,
            "child_deals": list_deals(parent_deal_id=deal["id"]),
        }
    if partner_id:
        return {
            "parent_candidates": list_parent_candidates(partner_id),
            "parent_candidate_groups": None,
            "child_deals": [],
        }
    candidates = _with_posted(list_deals(), posted_parent_id, get_deal)
    return {
        "parent_candidates": candidates,
        "parent_candidate_groups": _group_parent_candidates(candidates),
        "child_deals": [],
    }


def _form_custom_fields(form):
    """Deal form -> {key: raw value} for every active field posted.

    Inputs are named cf_<key>. Multi-choice checkboxes come with a hidden
    empty cf_<key> so unticking them all still clears the field.
    """
    values = {}
    for field in deal_fields_service.list_fields():
        name = f"cf_{field['key']}"
        if name not in form:
            continue
        if field["type"] == "multi_choice":
            values[field["key"]] = [v for v in form.getlist(name) if v]
        else:
            values[field["key"]] = str(form.get(name) or "")
    return values


def _deal_field_inputs(service_id=None, *, all_services=False):
    """Fields to show on a deal form, each with the names of its services."""
    names = {s["id"]: s["name"] for s in list_services()}
    fields = deal_fields_service.list_fields()
    if not all_services:
        fields = [f for f in fields if deal_fields_service.applies_to(f, service_id)]
    for field in fields:
        field["service_names"] = [names.get(i, f"#{i}") for i in (field["service_ids"] or [])]
    return fields


_DEAL_FORM_FIELDS = (
    "partner_id", "service_id", "offer_id", "source", "value_estimate", "pain_points",
    "goals", "next_action", "next_action_date", "owner_key", "external_ref",
    "parent_deal_id", "tags",
)


def _amount_input(value):
    """A stored amount for a number input: 1234.5 with its cents, 1234.0 as 1234."""
    return int(value) if isinstance(value, float) and value.is_integer() else value


def _parse_amount(text):
    """(amount or None, error) for a posted value."""
    if not text.strip():
        return None, None
    try:
        value = float(text)
    except ValueError:
        value = math.nan
    if not math.isfinite(value):
        return None, "The value must be a number, for example 1234.50."
    return value, None


def _deal_form_values(deal=None, posted=None):
    saved = dict(deal or {})
    saved["tags"] = ", ".join(saved.get("tags") or [])
    saved["value_estimate"] = _amount_input(saved.get("value_estimate"))
    return _form_values(_DEAL_FORM_FIELDS, saved, posted)


def _deal_custom_values(deal=None, posted=None):
    return {
        **((deal or {}).get("custom_fields") or {}),
        **(_form_custom_fields(posted) if posted is not None else {}),
    }


# ---- Saving a deal that someone else may have changed while the form was open ----
# The deal forms post what they showed at first (`was`, as JSON) next to what
# they hold now, so a save writes only what the person changed.

_NOT_SAVED = "Nothing was saved. What you typed is still here: save again to replace the newer value."
_CONFLICT = "This deal was changed after you opened it, in a field you also changed."
_FIELD_LABELS = {
    "company_id": "Company", "service_id": "Service", "offer_id": "Offer", "source": "Source",
    "value_estimate": "Estimated value", "pain_points": "Pain points", "goals": "Goals",
    "next_action": "Next action", "next_action_date": "Next action date", "owner_key": "Owner",
    "external_ref": "External ref", "parent_deal_id": "Parent deal", "tags": "Tags",
}


def _shown_values(form, deal):
    """{input name: value} as a deal form shows them, from its saved values."""
    shown = {name: str(value) for name, value in form.items()}
    shown["next_action_date"] = _date_input(form["next_action_date"])
    for field in deal_fields_service.list_fields():
        value = deal["custom_fields"].get(field["key"])
        if field["type"] == "multi_choice":
            value = value or []
        elif isinstance(value, bool):
            value = "yes" if value else "no"
        else:
            value = "" if value is None else str(value)
        shown[f"cf_{field['key']}"] = value
    return shown


def _same_input(a, b):
    if isinstance(a, list) or isinstance(b, list):
        a, b = (sorted(str(v) for v in x if v) if isinstance(x, list) else x for x in (a, b))
        return a == b
    # A browser posts line breaks as CRLF.
    return str(a).replace("\r\n", "\n").strip() == str(b).replace("\r\n", "\n").strip()


def _merge_changes(posted, now):
    """(form, conflicts): `posted` with every field the person left alone set to
    its value `now`, and the names of the fields that both they and someone else
    changed. A form without `was` is taken as it is."""
    try:
        was = json.loads(str(posted.get("was") or "{}"))
    except (ValueError, RecursionError):
        was = {}
    if not isinstance(was, dict):
        was = {}
    merged, conflicts = [], []
    for name in posted:
        typed = posted.getlist(name)
        if name in was and name in now:
            value = typed if isinstance(now[name], list) else typed[-1]
            if _same_input(value, was[name]):
                # The empty one is the hidden input that lets every box be unticked.
                typed = ["", *now[name]] if isinstance(now[name], list) else [now[name]]
            elif not _same_input(now[name], was[name]) and not _same_input(value, now[name]):
                conflicts.append(name)
        merged += [(name, value) for value in typed]
    return FormData(merged), conflicts


def _conflict_rows(request, names, now):
    """(label, current value) for each field in conflict."""
    lookups = {"company_id": get_partner, "service_id": get_service, "offer_id": offers_service.get_offer}
    fields = {f"cf_{f['key']}": f["label"] for f in deal_fields_service.list_fields()}
    rows = []
    for name in names:
        value = now[name]
        if name in lookups and value:
            value = (lookups[name](int(value)) or {"name": f"#{value}"})["name"]
        elif name == "parent_deal_id" and value:
            value = f"Deal #{value}"
        elif isinstance(value, list):
            value = ", ".join(value)
        label = org_words(request)["singular"] if name == "company_id" else (
            _FIELD_LABELS.get(name) or fields[name])
        rows.append((label, value or "blank"))
    return rows


def _custom_field_error(error):
    """(message, input id) for a `code:key` error from validate_values."""
    return deal_fields_service.error_message(error), f"cf_{error.partition(':')[2]}"


def _new_deal_form(request, user, partner_id=0, posted=None, error=None, error_fields=(),
                   status_code=200):
    """The new-deal page. `posted` is a rejected submission to show again."""
    form = _deal_form_values({"partner_id": partner_id or None}, posted)
    ctx = {
        "request": request, "user": user, "partners": list_partners(),
        "services": _with_posted(
            list_services(active_only=True), form["service_id"], get_service,
        ),
        "deal": None, "partner": None, "service": None,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        "form": form, "error": error, "error_fields": error_fields,
        "lost_reasons": list_lost_reasons(active_only=True),
        "deal_field_inputs": _deal_field_inputs(all_services=True),
        "custom_values": _deal_custom_values(posted=posted),
    }
    ctx.update(_deal_parent_context(
        # A resubmission may pair a parent with another partner: list them all.
        partner_id=0 if posted is not None else partner_id,
        posted_parent_id=form["parent_deal_id"],
    ))
    return templates.TemplateResponse(request, "admin/deal_form.html", ctx, status_code=status_code)


def _lost_reason_choices(record):
    """Active reasons, plus the record's current reason if it is inactive."""
    reasons = list_lost_reasons(active_only=True)
    current = (record or {}).get("lost_reason")
    if isinstance(current, dict) and not any(r["id"] == current["id"] for r in reasons):
        reasons = reasons + [current]
    return reasons


def _edit_service_choices(current_service, posted_service_id=None):
    """Active services, plus the deal's current service if it is inactive."""
    services = list_services(active_only=True)
    if current_service and not any(row["id"] == current_service["id"] for row in services):
        services = [current_service] + services
    return _with_posted(services, posted_service_id, get_service)


def _edit_offer_choices(deal, posted_offer_id=None):
    offers = [dict(row) for row in offers_service.list_offers(active_only=True)]
    seen = {row["id"] for row in offers}
    if deal and deal.get("offer_id") and deal["offer_id"] not in seen:
        current = offers_service.get_offer(deal["offer_id"])
        if current:
            offers.insert(0, dict(current))
    offers = _with_posted(offers, posted_offer_id, offers_service.get_offer)
    names = {row["id"]: row["name"] for row in list_services()}
    for offer in offers:
        bound = offer.get("service_id")
        offer["service_name"] = names.get(bound) if bound else None
    return offers


def _service_form_error(error, service=None, offer_id=None):
    if error in ("offer_service_mismatch", "offer_not_for_service"):
        return (
            "That offer belongs to a different service. "
            "Pick an offer for the new service, or choose none to clear it."
        )
    return service_change_message(error, service=service, offer_id=offer_id)


def _edit_form_now(deal, service):
    """What the full form shows for the deal as it is saved now."""
    form = _deal_form_values(deal)
    if not form["service_id"] and service:
        form["service_id"] = service["id"]  # the select has no blank option
    return _shown_values(form, deal)


def _edit_deal_form(request, user, deal, partner, service, posted=None, error=None,
                    error_fields=(), conflicts=(), status_code=200, lost_form=None):
    """The edit-deal page. `posted` is a rejected submission to show again."""
    if deal and deal.get("lost_reason_id") and not isinstance(deal.get("lost_reason"), dict):
        deal = dict(deal)
        deal["lost_reason"] = get_lost_reason(deal["lost_reason_id"])
    if deal:
        from app.services.deal_outcome import attach_outcomes
        deal = dict(deal)
        attach_outcomes([deal])
    from app.services.delegated_tasks import list_tasks

    activities, tasks = [], []
    if deal:
        activities = list_activities_for_deal(deal["id"])
        tasks = list_tasks(deal_id=deal["id"])
    company = get_partner(partner["parent_id"]) if partner and partner.get("parent_id") else None
    form = _deal_form_values(deal, posted)
    if not form["service_id"] and service:
        form["service_id"] = service["id"]  # the select has no blank option
    ctx = {
        "request": request, "user": user, "deal": deal,
        "partner": partner, "company": company, "service": service,
        "activities": activities, "tasks": tasks,
        "services": _edit_service_choices(service, form["service_id"]),
        "offers": _edit_offer_choices(deal, form["offer_id"]),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        "form": form, "error": error, "error_fields": error_fields,
        "lost_reasons": _lost_reason_choices(deal), "lost_form": lost_form,
        "campaign_links": _campaign_links(deal, form["tags"]),
        "back": _edit_form_back(request, deal["id"], posted),
        "was": json.dumps(_edit_form_now(deal, service)), "conflicts": conflicts,
        "deal_field_inputs": _deal_field_inputs(service["id"] if service else None),
        "custom_values": _deal_custom_values(deal, posted),
    }
    ctx.update(_deal_parent_context(deal, posted_parent_id=form["parent_deal_id"]))
    return templates.TemplateResponse(request, "admin/deal_form.html", ctx, status_code=status_code)


def _board_filters(*, q="", tag="", owner="", service="", due="", lost=""):
    """({filter: value}, tag error) from the board's address or a card's form,
    with only the filters that are set. An invalid tag stays, and matches nothing."""
    slug, tag_error = _tag_query(tag)
    is_lost = _truthy_query(lost, "lost")
    filters = {
        "lost": "1" if is_lost else "",
        "tag": slug or tag.strip(),
        "q": " ".join(q.split())[:MAX_QUERY],
        "service": service.strip().lower(),
        "owner": clean_owner_key(owner) or "",
        # A lost deal is never due.
        "due": "1" if _truthy_query(due, "due") and not is_lost else "",
    }
    return {name: value for name, value in filters.items() if value}, tag_error


def _pipeline_columns_fragment(request, user, keys, filters):
    columns, _choices = board_columns(filters)
    stages = [col["stage"] for col in columns]
    csrf_token = generate_csrf_token(get_session_cookie(request))
    return "".join(
        _render_partial(
            "admin/_pipeline_column.html",
            request=request, user=user, col=col, stages=stages,
            csrf_token=csrf_token, filters=filters, oob=True,
        )
        for col in columns if col["stage"]["key"] in keys
    )


@crm_router.get("/crm/deals/new", response_class=HTMLResponse)
async def new_deal_page(request: Request, partner_id: int = 0, user=Depends(require_login)):
    return _new_deal_form(request, user, partner_id=partner_id)


@crm_router.post("/crm/deals/new")
async def new_deal_submit(
    request: Request,
    partner_id: str = Form(""), service_id: str = Form(""), source: str = Form(""),
    value_estimate: str = Form(""), pain_points: str = Form(""), goals: str = Form(""),
    next_action: str = Form(""), next_action_date: str = Form(""),
    owner_key: str = Form(""), external_ref: str = Form(""),
    parent_deal_id: str = Form(""),
    tags: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/crm/deals/new", status_code=303)
    parsed_partner_id = _safe_int(partner_id) or 0
    parsed_service_id = _safe_int(service_id)
    raw_form = await request.form()

    def invalid(error, *fields):
        return _new_deal_form(
            request, user, partner_id=parsed_partner_id, posted=raw_form,
            error=error, error_fields=fields, status_code=400,
        )

    if not parsed_partner_id and not parsed_service_id:
        return invalid("Pick a partner and a service.", "partner_id", "service_id")
    if not parsed_partner_id:
        return invalid("Pick a partner.", "partner_id")
    if not parsed_service_id:
        return invalid("Pick a service.", "service_id")
    if not get_partner(parsed_partner_id):
        return invalid("Pick a partner.", "partner_id")
    if not get_service(parsed_service_id):
        return invalid("Pick a service.", "service_id")
    parsed_tags, tag_error = parse_tag_list(tags)
    if tag_error:
        return invalid(tag_error, "tags")
    cleaned_parent, parent_error = validate_parent_link(
        None, parent_deal_id, parsed_partner_id,
    )
    if parent_error:
        return invalid(_parent_form_error(parent_error), "parent_deal_id")
    custom_values, custom_error = deal_fields_service.validate_values(
        _form_custom_fields(raw_form), parsed_service_id,
    )
    if custom_error:
        return invalid(*_custom_field_error(custom_error))
    date_update, date_error = _next_action_date_update(next_action_date)
    if date_error:
        return invalid(date_error, "next_action_date")
    value, value_error = _parse_amount(value_estimate)
    if value_error:
        return invalid(value_error, "value_estimate")
    deal_id = create_deal(
        parsed_partner_id, parsed_service_id, source=source,
        value_estimate=value,
        pain_points=pain_points, goals=goals,
        next_action=next_action, **date_update,
        owner_key=owner_key, external_ref=external_ref,
        parent_deal_id=cleaned_parent,
        tags=parsed_tags or None,
        custom_fields=custom_values,
    )
    if not deal_id:
        return invalid("Could not create that deal.", "partner_id")
    flash(request, f"Created a deal for {_deal_name(get_deal(deal_id))}.")
    return RedirectResponse(f"/crm/deals/{deal_id}", status_code=303)


_DEAL_PAGE_FIELDS = ("company_id", "value_estimate", "next_action", "next_action_date")


def _deal_page_values(deal, partner, posted=None):
    return _form_values(_DEAL_PAGE_FIELDS, {
        **deal, "company_id": partner["parent_id"] if partner else None,
        "value_estimate": _amount_input(deal["value_estimate"]),
    }, posted)


def _deal_page(request, user, deal_id, *, posted=None, error=None, error_fields=(),
               conflicts=(), note_form=None, status_code=200):
    """The page of one deal. `posted` is a rejected edit to show again, and
    `note_form` a rejected activity."""
    from app.services.delegated_tasks import list_tasks

    deal = get_deal(_safe_int(deal_id))
    if not deal:
        return not_found_page(request, user, "deal")
    if deal["type"] == "lead":
        return RedirectResponse(f"/crm/leads/{deal_id}", status_code=303)
    deal = annotate_deals([deal])[0]
    partner = get_partner(deal["partner_id"])
    company_id = partner["parent_id"] if partner else None
    form = _deal_page_values(deal, partner, posted)
    title_field = deal_fields_service.title_field()
    if title_field and not deal_fields_service.applies_to(title_field, deal["service_id"]):
        title_field = None
    stages = pipeline_stages.list_stages()
    return templates.TemplateResponse(request, "admin/deal_page.html", {
        "request": request, "user": user, "deal": deal, "partner": partner,
        "company": get_partner(company_id) if company_id else None,
        "companies": _with_posted(list_companies(), form["company_id"], get_partner),
        "service": get_service(deal["service_id"]),
        "offer": offers_service.get_offer(deal["offer_id"]),
        "parent": get_deal(deal["parent_deal_id"]) if deal["parent_deal_id"] else None,
        "child_deals": list_deals(parent_deal_id=deal["id"]),
        "lost_reason": get_lost_reason(deal["lost_reason_id"]) if deal["lost_reason_id"] else None,
        "stages": stages,
        "won_stage": next((s["key"] for s in stages if s["is_won"]), None),
        "lost_stage": next((s["key"] for s in stages if s["is_lost"]), None),
        "form": form, "error": error, "error_fields": error_fields, "note_form": note_form,
        "was": json.dumps(_shown_values(_deal_page_values(deal, partner), deal)), "conflicts": conflicts,
        "title_field": title_field,
        "title_value": _deal_custom_values(deal, posted).get(title_field["key"]) if title_field else None,
        "custom_details": [
            {"label": f["label"], "type": f["type"],
             "value": deal_fields_service.display_value(f, deal["custom_fields"].get(f["key"]))}
            for f in deal_fields_service.list_fields()
            if f["key"] != (title_field or {}).get("key") and (
                f["key"] in deal["custom_fields"]
                or deal_fields_service.applies_to(f, deal["service_id"]))
        ],
        "campaign_links": _campaign_links(deal, None),
        "tasks": list_tasks(deal_id=deal["id"]),
        "activities": list_activities_for_deal(deal["id"]),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }, status_code=status_code)


# {deal_id:int}, so that POST-only addresses such as /crm/deals/undo are not
# taken for a page (see _back).
@crm_router.get("/crm/deals/{deal_id:int}", response_class=HTMLResponse)
async def deal_page(request: Request, deal_id: int, user=Depends(require_login)):
    return _deal_page(request, user, deal_id)


@crm_router.post("/crm/deals/{deal_id:int}")
async def save_deal_page(
    request: Request, deal_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    page = f"/crm/deals/{deal_id}"
    deal = get_deal(_safe_int(deal_id))
    if not deal or deal["type"] == "lead" or not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(page, status_code=303)
    partner = get_partner(deal["partner_id"])
    now = _shown_values(_deal_page_values(deal, partner), deal)
    raw_form, conflicts = _merge_changes(await request.form(), now)
    if conflicts:
        return _deal_page(
            request, user, deal_id, posted=raw_form, error=f"{_CONFLICT} {_NOT_SAVED}",
            error_fields=conflicts, conflicts=_conflict_rows(request, conflicts, now), status_code=409,
        )
    value_estimate, next_action, next_action_date, company_id = (
        str(raw_form.get(name) or "")
        for name in ("value_estimate", "next_action", "next_action_date", "company_id")
    )

    def invalid(error, field):
        return _deal_page(request, user, deal_id, posted=raw_form, error=f"{error} Nothing was saved.",
                          error_fields=(field,), status_code=400)

    custom_values, custom_error = deal_fields_service.validate_values(
        _form_custom_fields(raw_form), deal["service_id"],
        existing=deal["custom_fields"], check_required=False,
    )
    if custom_error:
        return invalid(*_custom_field_error(custom_error))
    value, value_error = _parse_amount(value_estimate)
    if value_error:
        return invalid(value_error, "value_estimate")
    date_update, date_error = _next_action_date_update(next_action_date, deal["next_action_date"])
    if date_error:
        return invalid(date_error, "next_action_date")
    # The company belongs to the contact.
    company = _safe_int(company_id)
    move_company = (
        "company_id" in raw_form and partner and not partner["is_company"]
        and company != partner["parent_id"]
    )
    if move_company and company_id.strip() and company not in {c["id"] for c in list_companies()}:
        return invalid("Pick a company from the list.", "company_id")

    if move_company:
        update_partner(partner["id"], parent_id=company)
    update_deal_fields(deal_id, value_estimate=value, next_action=next_action, **date_update)
    if custom_values != deal["custom_fields"]:
        deal_fields_service.save_values(deal_id, custom_values)
    flash(request, f"Saved {_deal_name(get_deal(deal_id))}.")
    return RedirectResponse(page, status_code=303)


@crm_router.post("/crm/deals/{deal_id}/activities")
async def add_deal_activity(
    request: Request, deal_id: int,
    type: str = Form("note"), body: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(_safe_int(deal_id))
    if deal and validate_csrf_token(csrf_token, get_session_cookie(request)):
        if not body.strip():
            return _deal_page(request, user, deal_id, note_form=await request.form(), status_code=400)
        log_activity(deal["partner_id"], type, body, deal_id=deal_id)
        flash(request, f"Added the {_short(type)} to {_deal_name(deal)}.")
    return RedirectResponse(f"/crm/deals/{deal_id}", status_code=303)


def _edit_form_back(request, deal_id, posted=None):
    """Where the full edit form returns to: the page it was opened from."""
    page = f"/crm/deals/{deal_id}"
    back = _back(request, page) if posted is None else safe_return_to(str(posted.get("back") or ""))
    # Not the form itself, nor the login page that may have come before it.
    if not back or urlsplit(back).path.startswith((f"{page}/", "/auth/")):
        return page
    return back


@crm_router.get("/crm/deals/{deal_id}/edit", response_class=HTMLResponse)
async def edit_deal_page(request: Request, deal_id: int, user=Depends(require_login)):
    deal = get_deal(_safe_int(deal_id))
    if not deal:
        return not_found_page(request, user, "deal")
    if deal.get("type") == "lead":
        return RedirectResponse(f"/crm/leads/{deal_id}", status_code=303)
    partner = get_partner(deal["partner_id"])
    service = get_service(deal["service_id"])
    if not partner or not service:
        return RedirectResponse("/crm/deals", status_code=303)
    return _edit_deal_form(request, user, deal, partner, service)


@crm_router.post("/crm/deals/{deal_id}/edit")
async def edit_deal_submit(
    request: Request, deal_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    if not deal:
        return RedirectResponse("/crm/deals", status_code=303)
    if deal.get("type") == "lead":
        return RedirectResponse(f"/crm/leads/{deal_id}", status_code=303)
    partner = get_partner(deal["partner_id"])
    service = get_service(deal["service_id"])
    if not partner or not service:
        return RedirectResponse("/crm/deals", status_code=303)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/deals/{deal_id}/edit", status_code=303)
    now = _edit_form_now(deal, service)
    raw_form, conflicts = _merge_changes(await request.form(), now)
    if conflicts:
        return _edit_deal_form(
            request, user, deal, partner, service, posted=raw_form, error=f"{_CONFLICT} {_NOT_SAVED}",
            error_fields=conflicts, conflicts=_conflict_rows(request, conflicts, now), status_code=409,
        )
    (source, value_estimate, pain_points, goals, next_action, next_action_date,
     owner_key, external_ref, parent_deal_id, tags) = (
        str(raw_form.get(name) or "") for name in (
            "source", "value_estimate", "pain_points", "goals", "next_action", "next_action_date",
            "owner_key", "external_ref", "parent_deal_id", "tags")
    )
    # None when the field is not on the form; "" is the select's "— none —".
    service_id, offer_id = raw_form.get("service_id"), raw_form.get("offer_id")

    def invalid(error, field):
        return _edit_deal_form(
            request, user, deal, partner, service, posted=raw_form,
            error=error, error_fields=(field,), status_code=400,
        )

    parsed_tags, tag_error = parse_tag_list(tags)
    if tag_error:
        return invalid(tag_error, "tags")
    cleaned_parent, parent_error = validate_parent_link(
        deal_id, parent_deal_id, deal["partner_id"],
    )
    if parent_error:
        return invalid(_parent_form_error(parent_error), "parent_deal_id")
    date_update, date_error = _next_action_date_update(next_action_date, deal.get("next_action_date"))
    if date_error:
        return invalid(date_error, "next_action_date")
    value, value_error = _parse_amount(value_estimate)
    if value_error:
        return invalid(value_error, "value_estimate")
    field_updates = {
        "source": source,
        "value_estimate": value,
        "pain_points": pain_points,
        "goals": goals,
        "next_action": next_action,
        **date_update,
        "owner_key": owner_key,
        "external_ref": external_ref,
        "parent_deal_id": cleaned_parent,
    }
    parsed_service_id = _safe_int(service_id) if service_id is not None else None
    if service_id is not None and (
        not str(service_id).strip() or parsed_service_id is None or parsed_service_id < 1
    ):
        return invalid("Pick a service.", "service_id")
    current_service_id = deal.get("service_id")
    changing_service = (
        parsed_service_id is not None
        and (current_service_id is None or int(current_service_id) != int(parsed_service_id))
    )
    custom_values, custom_error = deal_fields_service.validate_values(
        _form_custom_fields(raw_form), parsed_service_id if changing_service else current_service_id,
        existing=deal.get("custom_fields"), check_required=False,
    )
    if custom_error:
        return invalid(*_custom_field_error(custom_error))
    if changing_service:
        if offer_id is None:
            offer_arg = UNSET
        elif not str(offer_id).strip():
            offer_arg = None
        else:
            offer_arg = _safe_int(offer_id)
            if offer_arg is None or offer_arg < 1:
                return invalid("That offer does not exist.", "offer_id")
        _updated, service_error = set_deal_service(deal_id, parsed_service_id, offer_id=offer_arg)
        if service_error:
            target = get_service(parsed_service_id)
            return invalid(_service_form_error(
                service_error, service=target,
                offer_id=offer_arg if isinstance(offer_arg, int) else None,
            ), "offer_id" if "offer" in service_error else "service_id")
    elif offer_id is not None:
        if not str(offer_id).strip():
            field_updates["offer_id"] = None
        else:
            parsed_offer = _safe_int(offer_id)
            offer_error = (
                check_offer_for_deal(deal, parsed_offer)
                if parsed_offer is not None and parsed_offer >= 1 else "invalid_offer"
            )
            if offer_error:
                return invalid(
                    _service_form_error(offer_error, service=service, offer_id=parsed_offer),
                    "offer_id",
                )
            field_updates["offer_id"] = parsed_offer
    update_deal_fields(deal_id, **field_updates)
    if custom_values != (deal.get("custom_fields") or {}):
        deal_fields_service.save_values(deal_id, custom_values)
    apply_deal_tags(deal_id, replace=parsed_tags or [])
    flash(request, f"Saved {_deal_name(get_deal(deal_id))}.")
    return RedirectResponse(_edit_form_back(request, deal_id, raw_form), status_code=303)


_LOST_FORM_ERRORS = {
    "not_found": "That record was not found.",
    "already_lost": "That record is already lost.",
    "invalid_lost_reason": "Pick a lost reason.",
    "not_lost": "That record is not lost.",
    "merged": "A merged record cannot be restored.",
}


@crm_router.post("/crm/deals/{deal_id}/lost")
async def mark_deal_lost_submit(
    request: Request, deal_id: int,
    lost_reason: str = Form(""), note: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    if not deal:
        return RedirectResponse("/crm/deals", status_code=303)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/deals/{deal_id}/edit", status_code=303)
    _updated, error = mark_lost(deal_id, lost_reason=lost_reason, note=note)
    if error:
        partner = get_partner(deal["partner_id"]) if deal.get("partner_id") else None
        service = get_service(deal["service_id"]) if deal.get("service_id") else None
        return _edit_deal_form(
            request, user, deal, partner, service,
            error=_LOST_FORM_ERRORS.get(error, error), status_code=400,
            error_fields=("lost_reason",), lost_form=await request.form(),
        )
    flash(request, f"Marked {_deal_name(deal)} as lost: {_short(lost_reason)}.")
    return RedirectResponse(f"/crm/deals/{deal_id}", status_code=303)


@crm_router.post("/crm/deals/{deal_id}/restore")
async def restore_deal_submit(
    request: Request, deal_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    if not deal:
        return RedirectResponse("/crm/deals", status_code=303)
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/deals/{deal_id}/edit", status_code=303)
    _updated, error = restore_deal(deal_id)
    if error:
        partner = get_partner(deal["partner_id"]) if deal.get("partner_id") else None
        service = get_service(deal["service_id"]) if deal.get("service_id") else None
        return _edit_deal_form(
            request, user, deal, partner, service,
            error=_LOST_FORM_ERRORS.get(error, error), status_code=400,
        )
    flash(request, f"Restored {_deal_name(deal)}.")
    return RedirectResponse(f"/crm/deals/{deal_id}", status_code=303)


@crm_router.post("/crm/deals/{deal_id}/next-action")
async def save_deal_next_action(
    request: Request, deal_id: int,
    next_action: str = Form(""), next_action_date: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    if deal and validate_csrf_token(csrf_token, get_session_cookie(request)):
        partner = get_partner(deal["partner_id"]) if deal["partner_id"] else None
        # No `saved`: this form edits only the next action, so an unreadable
        # date is always an error here.
        date_update, date_error = _next_action_date_update(next_action_date)
        if date_error and partner:
            return templates.TemplateResponse(
                request, "admin/partner_detail.html",
                _partner_detail_context(request, user, partner, next_action_form={
                    "deal_id": deal_id, "next_action": next_action,
                    "next_action_date": next_action_date,
                    "error": f"{date_error} The next action was not saved.",
                }),
                status_code=400,
            )
        if date_error:
            flash(request, f"{date_error} The next action was not saved.", "error")
        else:
            update_deal_fields(deal_id, next_action=next_action, **date_update)
            flash(request, f"Saved the next action for {_deal_name(deal)}.")
    if deal:
        return RedirectResponse(f"/contacts/partners/{deal['partner_id']}", status_code=303)
    return RedirectResponse("/crm/deals", status_code=303)


@crm_router.post("/crm/deals/{deal_id}/stage")
async def change_deal_stage(
    request: Request, deal_id: int,
    stage: str = Form(...), next: str = Form("partner"),
    q: str = Form(""), tag: str = Form(""), owner: str = Form(""),
    service: str = Form(""), due: str = Form(""), lost: str = Form(""),
    position: str = Form(""),
    lost_reason: str = Form(""), note: str = Form(""), confirm: str = Form(""),
    back: str = Form(""), shown: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    deal = get_deal(deal_id)
    filters, _tag_error = _board_filters(q=q, tag=tag, owner=owner, service=service, due=due, lost=lost)
    if next == "deal":
        page = f"/crm/deals/{deal_id}"
    elif next == "pipeline":
        page = "/crm/pipeline" + (f"?{urlencode(filters, safe=':')}" if filters else "")
    else:
        page = safe_return_to(back) or _back(
            request, f"/contacts/partners/{deal['partner_id']}" if deal else "/crm/deals",
        )
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(page, status_code=303)
    parsed_position = _safe_int(position) if str(position).strip() != "" else None
    # Mirror the API guard: only active opportunities change stage over HTTP.
    # Leads must be converted first; lost records must be restored first.
    if not deal:
        return await _refuse_move(request, user, deal, "not_found", page)
    if deal.get("type") != "opportunity":
        return await _refuse_move(request, user, deal, "not_an_opportunity", page)
    if not deal.get("active", 1):
        return await _refuse_move(request, user, deal, "lost", page)
    question = stage_question(deal, stage)
    if question and not _answered(question, lost_reason, confirm):
        return _ask_first(
            request, user, deal, question, back=page, lost_reason=lost_reason, note=note,
            fields={"stage": stage, "next": next, **filters, "position": position, "back": page},
        )
    if next == "pipeline":
        parsed_position = full_position(deal_id, stage, parsed_position, filters)
    undo, error = move_deal(
        deal_id, stage, position=parsed_position, lost_reason=lost_reason, note=note,
    )
    if error:
        return await _refuse_move(request, user, deal, error, page)
    if stage == deal["stage"]:
        flash(request, f"{_deal_name(deal)} stays in {_stage_name(stage)}."
              if parsed_position is None else f"Reordered {_deal_name(deal)} in {_stage_name(stage)}.")
    else:
        reason = f" Lost: {_short(lost_reason)}." if question == "lost" else ""
        flash(request, f"Moved {_deal_name(deal)} to {_stage_name(stage)}.{reason}", undo=_undo_token(undo))
    if _is_htmx(request) and next == "pipeline":
        # `shown` is the column the card was in on that page, which is not the
        # deal's stage if someone else has moved it since.
        return HTMLResponse(_pipeline_columns_fragment(request, user, {deal["stage"], stage, shown}, filters))
    if _is_htmx(request) and next == "deal":
        # The page picks its header and history out of this, so what is typed
        # in its forms stays.
        return _deal_page(request, user, deal_id)
    return _go(request, page)


@crm_router.post("/crm/deals/{deal_id}/tags/remove")
async def remove_deal_tag(
    request: Request, deal_id: int,
    tag: str = Form(...), csrf_token: str = Form(...), user=Depends(require_login),
):
    """The x on a deal's tag pill. htmx deletes the pill on a 200."""
    back = _back(request, "/crm/deals")

    def refuse(text, status):
        flash(request, text, "error")
        return Response(text, status_code=status)

    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return Response("Invalid CSRF token.", status_code=403)
    slug = normalize_tag(tag)
    if not slug:
        return refuse("That tag is not a valid slug.", 400)
    if apply_deal_tags(deal_id, remove=[slug]) == "not_found":
        return refuse("That deal no longer exists.", 404)
    flash(request, f"Removed the tag {_short(slug)} from {_deal_name(get_deal(deal_id))}.")
    if _is_htmx(request):
        return Response(status_code=200)
    # No-JS fallback: back to the page the button was on.
    return RedirectResponse(back, status_code=303)


# ==================== Pipeline (Kanban board) ====================
@crm_router.get("/crm/pipeline", response_class=HTMLResponse)
async def pipeline_board(
    request: Request, q: str = "", tag: str = "", owner: str = "", service: str = "",
    due: str = "", lost: str = "", user=Depends(require_login),
):
    filters, tag_error = _board_filters(q=q, tag=tag, owner=owner, service=service, due=due, lost=lost)
    columns, choices = board_columns(filters)
    return templates.TemplateResponse(request, "admin/pipeline.html", {
        "request": request, "user": user,
        "columns": columns, "stages": [col["stage"] for col in columns],
        "filters": filters, "choices": choices,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        "current_tag": filters.get("tag"), "current_lost": filters.get("lost"),
        "current_due": filters.get("due"), "tag_error": tag_error,
        "tags_in_use": list_tags(),
    })


# ==================== Pipeline stage settings ====================
_STAGES = "/definitions/stages"
_STAGE_ERROR_MESSAGES = {
    "invalid_key": "Key must be 2–50 lowercase letters, numbers, hyphens, or underscores.",
    "label_required": "Label is required.",
    "duplicate_key": "A stage with that key already exists.",
    "stage_in_use": "Can't delete a stage that deals are currently in — move them first.",
    "last_stage": "Can't delete the only remaining stage.",
    "won_lost_conflict": "A stage can't be both Won and Lost.",
    "invalid_stage_role": "The Lost stage role is deprecated. Mark a deal record lost instead of adding a Lost stage.",
}
_STAGE_ERROR_FIELDS = {
    "invalid_key": ("key",), "duplicate_key": ("key",), "label_required": ("label",),
    "won_lost_conflict": ("is_won", "is_lost"), "invalid_stage_role": ("is_lost",),
}


def _stage_form(request, user, stage=None, posted=None, error=None):
    return _definition_form(
        request, user, "stage", _STAGES,
        _form_values(("key", "label", *pipeline_stages.ROLE_FLAGS), stage, posted),
        item=stage, key=stage and stage["key"],
        error=_STAGE_ERROR_MESSAGES.get(error, error), error_fields=_STAGE_ERROR_FIELDS.get(error, ()),
    )


@crm_router.get("/definitions/stages", response_class=HTMLResponse)
async def stages_settings(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/stages.html", {
        "request": request, "user": user,
        "stages": pipeline_stages.list_stages(),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/stages/new", response_class=HTMLResponse)
async def new_stage_page(request: Request, user=Depends(require_login)):
    return _stage_form(request, user)


@crm_router.post("/definitions/stages/new")
async def create_stage_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_STAGES, status_code=303)
    posted = await _posted(request, *pipeline_stages.ROLE_FLAGS)
    stage, error = pipeline_stages.create_stage(
        posted.get("key"), posted.get("label"),
        **{flag: bool(posted[flag]) for flag in pipeline_stages.ROLE_FLAGS},
    )
    if error:
        return _stage_form(request, user, posted=posted, error=error)
    return _done(request, _STAGES, f"Created the stage {_short(stage['label'])}.")


@crm_router.get("/definitions/stages/{key}/edit", response_class=HTMLResponse)
async def edit_stage_page(request: Request, key: str, user=Depends(require_login)):
    stage = pipeline_stages.get_stage(key)
    return _stage_form(request, user, stage) if stage else _gone(request, _STAGES, "stage")


@crm_router.post("/definitions/stages/{key}/edit")
async def edit_stage_submit(
    request: Request, key: str, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_STAGES, status_code=303)
    stage = pipeline_stages.get_stage(key)
    if not stage:
        return _gone(request, _STAGES, "stage")
    posted = await _posted(request, *pipeline_stages.ROLE_FLAGS)
    saved, error = pipeline_stages.update_stage(
        key, label=posted.get("label", ""),
        **{flag: bool(posted[flag]) for flag in pipeline_stages.ROLE_FLAGS},
    )
    if error:
        return _stage_form(request, user, stage, posted, error)
    return _done(request, _STAGES, f"Saved the stage {_short(saved['label'])}.")


@crm_router.post("/definitions/stages/order")
async def order_stages_submit(
    request: Request, order: str = Form(""), csrf_token: str = Form(...), user=Depends(require_login),
):
    """The whole order, after a row was dragged (app.js). The arrows post to /move."""
    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        ordered, _error = pipeline_stages.reorder_stages(order.split(","))
        if ordered:
            flash(request, "Saved the stage order.")
        else:
            flash(request, "The stages changed after this page was opened, so the order was not saved. "
                           "Reload the page and try again.", "error")
            if _is_htmx(request):
                return Response(status_code=409)
    return _go(request, _STAGES)


@crm_router.post("/definitions/stages/{key}/move")
async def move_stage_submit(
    request: Request, key: str,
    direction: str = Form(...), csrf_token: str = Form(...), user=Depends(require_login),
):
    if validate_csrf_token(csrf_token, get_session_cookie(request)) and direction in ("up", "down"):
        moved, _error = pipeline_stages.move_stage(key, direction)
        if moved:
            flash(request, f"Moved the stage {_stage_name(key)} {direction}.")
        else:
            flash(request, "That stage could not be moved.", "error")
    return RedirectResponse(_STAGES, status_code=303)


@crm_router.post("/definitions/stages/{key}/delete")
async def delete_stage_submit(
    request: Request, key: str,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_STAGES, status_code=303)
    stage = pipeline_stages.get_stage(key)
    if not stage:
        return _gone(request, _STAGES, "stage")
    _, error = pipeline_stages.delete_stage(key)
    if error:
        return _stage_form(request, user, stage, error=error)
    return _done(request, _STAGES, f"Deleted the stage {_short(stage['label'])}.")


# ==================== Offers ====================
_OFFERS = "/definitions/offers"
_OFFER_ERROR_MESSAGES = {
    "name_required": "Name is required.",
    "duplicate_offer": "An offer with that name already exists. Edit that one, or use another name.",
    "offer_in_use": "Can't delete an offer that deals are currently using — reassign them first.",
    "invalid_service": "Unknown service.",
    "invalid_price": "Price must be a number, 0 or more.",
}
_OFFER_ERROR_FIELDS = {
    "name_required": ("name",), "duplicate_offer": ("name",),
    "invalid_service": ("service_id",), "invalid_price": ("price",),
}


def _offer_fields(posted):
    """(create_offer / update_offer arguments, error) from the posted form."""
    price = None
    if posted.get("price", "").strip():
        try:
            price = float(posted["price"])
        except ValueError:
            price = -1
        if not 0 <= price < math.inf:
            return None, "invalid_price"
    return {
        **{name: posted.get(name, "") for name in ("name", "pitch", "proof_point", "price_anchor", "description")},
        "is_default": bool(posted["is_default"]), "active": bool(posted["active"]),
        "service_id": _safe_int(posted.get("service_id")), "price": price,
    }, None


def _offer_form(request, user, offer=None, posted=None, error=None):
    new = {"active": True, "currency": user["currency"]}
    return _definition_form(
        request, user, "offer", _OFFERS,
        _form_values(("name", "service_id", "price", "currency", "description", "pitch",
                      "proof_point", "price_anchor", "is_default", "active"), offer or new, posted),
        item=offer, key=offer and offer["id"], services=list_services(),
        error=_OFFER_ERROR_MESSAGES.get(error, error), error_fields=_OFFER_ERROR_FIELDS.get(error, ()),
    )


@crm_router.get("/definitions/offers", response_class=HTMLResponse)
async def offers_settings(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/offers.html", {
        "request": request, "user": user,
        "offers": offers_service.list_offers(),
        "service_names": {s["id"]: s["name"] for s in list_services()},
        "format_money": offers_service.format_money,
        **_definition_usage("offer_id"),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/offers/new", response_class=HTMLResponse)
async def new_offer_page(request: Request, user=Depends(require_login)):
    return _offer_form(request, user)


@crm_router.post("/definitions/offers/new")
async def create_offer_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_OFFERS, status_code=303)
    posted = await _posted(request, "is_default", "active")
    fields, error = _offer_fields(posted)
    # create_offer would hand back the existing one, without what was typed.
    if not error and offers_service.find_offer(fields["name"], fields["service_id"]):
        error = "duplicate_offer"
    if not error:
        offer, error = offers_service.create_offer(
            **fields, currency=posted.get("currency") or user["currency"],
        )
    if error:
        return _offer_form(request, user, posted=posted, error=error)
    return _done(request, _OFFERS, f"Created the offer {_short(offer['name'])}.")


@crm_router.get("/definitions/offers/{offer_id}/edit", response_class=HTMLResponse)
async def edit_offer_page(request: Request, offer_id: int, user=Depends(require_login)):
    offer = offers_service.get_offer(_safe_int(offer_id))
    return _offer_form(request, user, offer) if offer else _gone(request, _OFFERS, "offer")


@crm_router.post("/definitions/offers/{offer_id}/edit")
async def edit_offer_submit(
    request: Request, offer_id: int, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_OFFERS, status_code=303)
    offer = offers_service.get_offer(_safe_int(offer_id))
    if not offer:
        return _gone(request, _OFFERS, "offer")
    posted = await _posted(request, "is_default", "active")
    fields, error = _offer_fields(posted)
    if not error:
        saved, error = offers_service.update_offer(
            offer_id, **fields, currency=posted.get("currency") or offer["currency"],
        )
    if error:
        return _offer_form(request, user, offer, posted, error)
    return _done(request, _OFFERS, f"Saved the offer {_short(saved['name'])}.")


@crm_router.post("/definitions/offers/{offer_id}/delete")
async def delete_offer_submit(
    request: Request, offer_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_OFFERS, status_code=303)
    offer = offers_service.get_offer(_safe_int(offer_id))
    if not offer:
        return _gone(request, _OFFERS, "offer")
    _, error = offers_service.delete_offer(offer_id)
    if error:
        return _offer_form(request, user, offer, error=error)
    return _done(request, _OFFERS, f"Deleted the offer {_short(offer['name'])}.")


# ==================== ICP fit criteria ====================
_ICP = "/definitions/icp"
# The API's messages name its codes; the form names what is on the form.
_ICP_ERROR_MESSAGES = {
    **icp_service.ERROR_MESSAGES,
    "tag_operator": (
        "Company has tag and Lead or deal has tag need the operator "
        "“has this tag”, and no other field can use it."
    ),
    "metric_operator": "Company metric needs one of the number operators.",
    "metric_fields": "Metric and Period apply only to a Company metric rule.",
}
_ICP_ERROR_FIELDS = {
    "invalid_field": ("field",), "invalid_operator": ("operator",), "invalid_value": ("value",),
    "tag_operator": ("field", "operator"), "metric_operator": ("operator",),
    "metric_fields": ("metric_key", "period_days"), "invalid_metric_key": ("metric_key",),
    "invalid_period": ("period_days",), "invalid_weight": ("weight",),
}
_ICP_TEXT_FIELDS = ("label", "field", "operator", "value", "metric_key", "period_days")


def _icp_fields(posted):
    """(create_criterion / update_criterion arguments, error) from the posted form."""
    weight = _safe_int(posted.get("weight", "1"))
    if weight is None:
        return None, "invalid_weight"
    fields = {name: posted.get(name, "") for name in _ICP_TEXT_FIELDS}
    return {**fields, "weight": weight, "active": bool(posted["active"])}, None


def _icp_form(request, user, criterion=None, posted=None, error=None):
    return _definition_form(
        request, user, "fit_rule", _ICP,
        _form_values((*_ICP_TEXT_FIELDS, "weight", "active"), criterion or {"weight": 1, "active": True}, posted),
        item=criterion, key=criterion and criterion["id"],
        fields=icp_service.MATCHABLE_FIELDS, operators=icp_service.OPERATORS,
        error=_ICP_ERROR_MESSAGES.get(error, error), error_fields=_ICP_ERROR_FIELDS.get(error, ()),
    )


@crm_router.get("/definitions/icp", response_class=HTMLResponse)
async def icp_settings(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/icp.html", {
        "request": request, "user": user,
        "criteria": icp_service.list_criteria(),
        "fields": icp_service.MATCHABLE_FIELDS,
        "operators": icp_service.OPERATORS,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/icp/new", response_class=HTMLResponse)
async def new_icp_criterion_page(request: Request, user=Depends(require_login)):
    return _icp_form(request, user)


@crm_router.post("/definitions/icp/new")
async def create_icp_criterion_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_ICP, status_code=303)
    posted = await _posted(request, "active")
    fields, error = _icp_fields(posted)
    if not error:
        criterion, error = icp_service.create_criterion(**fields)
    if error:
        return _icp_form(request, user, posted=posted, error=error)
    return _done(request, _ICP, f"Added the fit rule {_short(icp_service.criterion_display(criterion))}.")


@crm_router.get("/definitions/icp/{criterion_id}/edit", response_class=HTMLResponse)
async def edit_icp_criterion_page(request: Request, criterion_id: int, user=Depends(require_login)):
    criterion = icp_service.get_criterion(_safe_int(criterion_id))
    return _icp_form(request, user, criterion) if criterion else _gone(request, _ICP, "fit rule")


@crm_router.post("/definitions/icp/{criterion_id}/edit")
async def edit_icp_criterion_submit(
    request: Request, criterion_id: int, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_ICP, status_code=303)
    criterion = icp_service.get_criterion(_safe_int(criterion_id))
    if not criterion:
        return _gone(request, _ICP, "fit rule")
    posted = await _posted(request, "active")
    fields, error = _icp_fields(posted)
    if not error:
        saved, error = icp_service.update_criterion(criterion_id, **fields)
    if error:
        return _icp_form(request, user, criterion, posted, error)
    return _done(request, _ICP, f"Saved the fit rule {_short(icp_service.criterion_display(saved))}.")


@crm_router.post("/definitions/icp/{criterion_id}/delete")
async def delete_icp_criterion_submit(
    request: Request, criterion_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_ICP, status_code=303)
    criterion = icp_service.get_criterion(_safe_int(criterion_id))
    if not criterion:
        return _gone(request, _ICP, "fit rule")
    icp_service.delete_criterion(criterion_id)
    return _done(request, _ICP, f"Deleted the fit rule {_short(icp_service.criterion_display(criterion))}.")


# ==================== Recent activity ====================
_ACTIVITY_PAGE = 50


@router.get("/activity", response_class=HTMLResponse)
async def recent_activity(request: Request, by: str = "", page: str = "", user=Depends(require_login)):
    by = by if by in (AGENT, SYSTEM, "you") else ""
    page = min(max(_safe_int(page) or 1, 1), 10**9)
    rows = list_recent_activities(
        by=by, user_id=user["id"], limit=_ACTIVITY_PAGE + 1, offset=(page - 1) * _ACTIVITY_PAGE,
    )
    return templates.TemplateResponse(request, "admin/activity.html", {
        "request": request, "user": user, "by": by, "page": page,
        "activities": rows[:_ACTIVITY_PAGE], "has_more": len(rows) > _ACTIVITY_PAGE,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


# ==================== Account settings / API keys ====================
def _settings_page(request, user, status_code=200, workspace_form=None, **context):
    label = org_label()
    saved = {"org_label_singular": label["singular"], "org_label_plural": label["plural"]}
    return templates.TemplateResponse(request, "admin/settings.html", {
        "request": request, "user": user,
        "api_keys": api_keys_service.list_api_keys(user["id"]),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
        "currency_choices": offers_service.CURRENCY_CHOICES,
        "org_label_presets": ORG_LABEL_PRESETS,
        "workspace": _form_values(saved, saved, workspace_form),
        **context,
    }, status_code=status_code)


@router.get("/settings", response_class=HTMLResponse)
async def account_settings(request: Request, user=Depends(require_login)):
    return _settings_page(request, user)


@router.post("/settings/workspace")
async def workspace_settings_submit(
    request: Request,
    org_label_singular: str = Form(""), org_label_plural: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    """Instance-wide settings. If the label changed but the plural was left
    as it was, the plural follows the new label (a preset's, or derived)."""
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/settings", status_code=303)
    current = org_label()
    singular = org_label_singular.strip()
    plural = org_label_plural.strip()
    if singular != current["singular"] and plural == current["plural"]:
        plural = dict(ORG_LABEL_PRESETS).get(singular.capitalize(), "")
    label, error = set_org_label(singular, plural)
    if error:
        return _settings_page(
            request, user, status_code=400, workspace_form=await request.form(),
            workspace_error="Enter a label, such as Company or Family.",
            error_fields=("org_label_singular",),
        )
    flash(request, f"Saved. A contact that groups people is now called {_short(label['singular'])}.")
    return RedirectResponse("/settings#workspace", status_code=303)


@router.post("/settings/api-keys/new")
async def create_api_key_submit(
    request: Request,
    label: str = Form(""), scope: str = Form("write"),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/settings", status_code=303)
    if scope not in api_keys_service.SCOPES:
        return _settings_page(
            request, user, status_code=400, api_key_error="Unknown scope. Choose read, write or admin.",
        )
    _, new_key = api_keys_service.create_api_key(user["id"], label, scope)
    flash(request, f"Created the API key {_short(label, 'without a label')}. Copy it now: it is shown once.")
    # Rendered directly (not redirected) so the plaintext key can be shown
    # once — it's never recoverable after this response, since only its hash
    # is stored.
    return _settings_page(request, user, new_key=new_key)


@router.post("/settings/api-keys/{key_id}/delete")
async def delete_api_key_submit(
    request: Request, key_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        label = next((k["label"] for k in api_keys_service.list_api_keys(user["id"]) if k["id"] == key_id), "")
        if api_keys_service.delete_api_key(user["id"], key_id):
            flash(request, f"Deleted the API key {_short(label, 'without a label')}.")
        else:
            flash(request, "That API key no longer exists.", "error")
    return RedirectResponse("/settings", status_code=303)


@router.post("/settings/password")
async def change_password_submit(
    request: Request,
    current_password: str = Form(""), new_password: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/settings", status_code=303)
    ok, error = change_password(user["id"], current_password, new_password)
    if not ok:
        return _settings_page(request, user, status_code=400, password_error=error)
    # Redirect, so the next page's forms get CSRF tokens for the new session (#212).
    response = RedirectResponse("/settings", status_code=303)
    flash(request, "Password changed. Other devices' sessions are now logged out.")
    # Every other outstanding session cookie is now invalid (session_version
    # bumped); reissue this one so the browser that just changed it stays in.
    set_session_cookie(response, user["id"], user["session_version"] + 1)
    return response


@router.post("/settings/logout-everywhere")
async def logout_everywhere_submit(
    request: Request,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/settings", status_code=303)
    new_version = bump_session_version(user["id"])
    response = RedirectResponse("/settings", status_code=303)
    flash(request, "Logged out every other device.")
    set_session_cookie(response, user["id"], new_version)
    return response


@router.post("/settings/regional")
async def regional_settings_submit(
    request: Request,
    currency: str = Form(...), csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/settings", status_code=303)
    if currency in dict(offers_service.CURRENCY_CHOICES):
        set_user_currency(user["id"], currency)
        flash(request, f"Saved the currency {currency}.")
    else:
        flash(request, "That currency is not on the list, so nothing was saved.", "error")
    return RedirectResponse("/settings", status_code=303)


_AUTOMATIONS = "/definitions/automations"
_AUTOMATION_ERROR_MESSAGES = {
    "name_required": "Name is required.",
    "name_taken": "An automation with that name already exists.",
    "invalid_stage": "Pick a stage that exists.",
    "service_not_found": "That service does not exist.",
    "offer_not_found": "That offer does not exist.",
    "scope_conflict": "The service id and slug do not match.",
    "actions_required": "Add a task title, at least one child service, or both.",
    "duplicate_action": "Only one task and one set of child deals are allowed.",
    "invalid_action": "That action is not supported.",
    "title_required": "A task needs a title.",
    "invalid_owner": "Task owner must be letters, digits, and hyphens.",
    "invalid_due": "Due in days must be a whole number from 0 to 3650, or left blank.",
}
_AUTOMATION_ERROR_FIELDS = {
    "name_required": ("name",), "name_taken": ("name",), "invalid_stage": ("stage_key",),
    "service_not_found": ("service_id",), "offer_not_found": ("offer_id",),
    "actions_required": ("task_title",), "invalid_owner": ("task_owner",),
    "invalid_due": ("task_due_in_days",),
}


def _automation_form(request, user, automation=None, posted=None, error=None):
    saved, children = {"enabled": True, **(automation or {})}, []
    for action in saved.get("actions", ()):
        if action["type"] == stage_automations.ACTION_CHILDREN:
            children = action["service_ids"]
        else:
            saved.update({f"task_{name}": value for name, value in action.items()})
    if posted is not None:
        children = [_safe_int(value) for value in posted.getlist("child_service_ids")]
        posted = {"enabled": "", **posted}  # an unticked checkbox is not posted
    return _definition_form(
        request, user, "automation", _AUTOMATIONS,
        _form_values(("name", "stage_key", "service_id", "offer_id", "enabled", "task_title",
                      "task_owner", "task_brief", "task_due_in_days"), saved, posted),
        item=automation, key=automation and automation["id"], child_service_ids=children,
        stages=pipeline_stages.list_stages(), services=list_services(), offers=offers_service.list_offers(),
        error=error and _AUTOMATION_ERROR_MESSAGES.get(error, "Could not save that automation."),
        error_fields=_AUTOMATION_ERROR_FIELDS.get(error, ()),
    )


def _actions_from_form(form):
    actions = []
    title = form.get("task_title") or ""
    if str(title).strip():
        due = str(form.get("task_due_in_days") or "").strip()
        actions.append({
            "type": "delegated_task",
            "owner": form.get("task_owner") or "",
            "title": title,
            "brief": form.get("task_brief") or "",
            "due_in_days": due or None,
        })
    child_ids = []
    for raw in form.getlist("child_service_ids"):
        text = str(raw).strip()
        if text:
            child_ids.append(text)
    if child_ids:
        actions.append({"type": "spawn_child_deals", "service_ids": child_ids})
    return actions


def _scope_id(form, field):
    text = str(form.get(field) or "").strip()
    return None if text == "" else text


def _automation_fields(form):
    """create_automation / update_automation arguments from the posted form."""
    return {
        "name": form.get("name") or "", "stage_key": form.get("stage_key") or "",
        "service_id": _scope_id(form, "service_id"), "offer_id": _scope_id(form, "offer_id"),
        "enabled": form.get("enabled") is not None, "actions": _actions_from_form(form),
    }


@crm_router.get("/definitions/automations", response_class=HTMLResponse)
async def automations_settings(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/automations.html", {
        "request": request, "user": user,
        "automations": stage_automations.list_automations(),
        "service_names": {s["id"]: s["name"] for s in list_services()},
        "offer_names": {o["id"]: o["name"] for o in offers_service.list_offers()},
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/automations/new", response_class=HTMLResponse)
async def new_automation_page(request: Request, user=Depends(require_login)):
    return _automation_form(request, user)


@crm_router.post("/definitions/automations/new")
async def create_automation_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_AUTOMATIONS, status_code=303)
    form = await request.form()
    automation, error = stage_automations.create_automation(**_automation_fields(form))
    if error:
        return _automation_form(request, user, posted=form, error=error)
    return _done(request, _AUTOMATIONS, f"Created the automation {_short(automation['name'])}.")


@crm_router.get("/definitions/automations/{automation_id}/edit", response_class=HTMLResponse)
async def edit_automation_page(request: Request, automation_id: int, user=Depends(require_login)):
    automation = stage_automations.get_automation(_safe_int(automation_id))
    if not automation:
        return _gone(request, _AUTOMATIONS, "automation")
    return _automation_form(request, user, automation)


@crm_router.post("/definitions/automations/{automation_id}/edit")
async def edit_automation_submit(
    request: Request, automation_id: int, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_AUTOMATIONS, status_code=303)
    automation = stage_automations.get_automation(_safe_int(automation_id))
    if not automation:
        return _gone(request, _AUTOMATIONS, "automation")
    form = await request.form()
    saved, error = stage_automations.update_automation(automation_id, **_automation_fields(form))
    if error:
        return _automation_form(request, user, automation, form, error)
    return _done(request, _AUTOMATIONS, f"Saved the automation {_short(saved['name'])}.")


@crm_router.post("/definitions/automations/{automation_id}/enabled")
async def toggle_automation_submit(
    request: Request, automation_id: int,
    enabled: str = Form(""), csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_AUTOMATIONS, status_code=303)
    automation = stage_automations.get_automation(_safe_int(automation_id))
    if not automation:
        return _gone(request, _AUTOMATIONS, "automation")
    turn_on = enabled.strip() in {"1", "true", "on", "yes"}
    _saved, error = stage_automations.update_automation(automation_id, enabled=turn_on)
    if error:
        return _automation_form(request, user, automation, error=error)
    return _done(
        request, _AUTOMATIONS,
        f"{'Enabled' if turn_on else 'Disabled'} the automation {_short(automation['name'])}.",
    )


@crm_router.post("/definitions/automations/{automation_id}/delete")
async def delete_automation_submit(
    request: Request, automation_id: int, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_AUTOMATIONS, status_code=303)
    automation = stage_automations.get_automation(_safe_int(automation_id))
    if not automation:
        return _gone(request, _AUTOMATIONS, "automation")
    stage_automations.delete_automation(automation_id)
    return _done(request, _AUTOMATIONS, f"Deleted the automation {_short(automation['name'])}.")


# ==================== Leads ====================
_EMPTY_LEAD_FORM = {
    "company_name": "", "contact_name": "", "name": "", "email": "",
    "phone": "", "website": "", "title": "", "linkedin_url": "",
    "industry": "", "team_size": "", "preferred_channel": "",
    "service_slug": "", "source": "", "pain_points": "", "goals": "",
    "next_action": "", "next_action_date": "", "owner_key": "",
}

_LEAD_CREATE_ERRORS = {
    "invalid": "A lead needs a company, contact, email, phone, website, or LinkedIn URL.",
    "invalid_service": "That service does not exist.",
    "partner_not_found": "That partner does not exist.",
}

_LEAD_UPDATE_ERRORS = {
    "not_found": "That lead was not found.",
    "not_a_lead": "That record is not a lead.",
    "lead_lost": "Restore this lead before editing it.",
    "invalid": "A lead needs a company, contact, email, phone, website, or LinkedIn URL.",
    "invalid_service": "That service does not exist.",
    "partner_not_found": "That partner does not exist.",
}

_CONVERT_ERRORS = {
    "not_a_lead": "This is not a lead.",
    "lead_lost": "Restore this lead before converting it.",
    "missing_service": "Pick a service.",
    "partner_not_found": "That partner does not exist.",
    "partner_ambiguous": "More than one partner matches — pick one and use Link.",
    "duplicate_open_opportunity": "This partner already has an open deal for this service.",
}

_LOST_REASON_ERRORS = {
    "name_required": "Name is required.",
    "duplicate_name": "A lost reason with that name already exists.",
}


def _lead_fields_from_form(
    company_name="", contact_name="", name="", email="", phone="", website="",
    title="", linkedin_url="", industry="", team_size="", preferred_channel="",
    service_slug="", source="", pain_points="", goals="", next_action="",
    next_action_date="", owner_key="",
):
    return {
        "company_name": company_name, "contact_name": contact_name, "name": name,
        "email": email, "phone": phone, "website": website, "title": title,
        "linkedin_url": linkedin_url, "industry": industry,
        "team_size": team_size, "preferred_channel": preferred_channel,
        "service_slug": service_slug, "source": source,
        "pain_points": pain_points, "goals": goals,
        "next_action": next_action,
        "next_action_date": next_action_date,
        "owner_key": owner_key,
    }


def _lead_service_slug(lead):
    if not lead or not lead.get("service_id"):
        return ""
    service = get_service(lead["service_id"])
    return (service or {}).get("slug") or ""


_LEAD_ERROR_FIELDS = {"invalid": ("company_name",), "invalid_service": ("service_slug",)}
_CONVERT_ERROR_FIELDS = {
    "missing_service": ("convert_service_slug",),
    "partner_not_found": ("partner_id",),
    "partner_ambiguous": ("partner_id",),
}


def _lead_form_page(request, user, lead=None, form=None, form_tags=None, error=None,
                    convert_candidates=None, status_code=200, error_fields=(),
                    convert_form=None, note_form=None, lost_form=None):
    service_slug = _lead_service_slug(lead)
    # An inactive service stays in the picker, or saving the lead would clear it.
    current_service = get_service(lead["service_id"]) if lead and lead.get("service_id") else None
    return templates.TemplateResponse(request, "admin/lead_form.html", {
        "request": request, "user": user, "lead": lead,
        "form": _form_values(
            _EMPTY_LEAD_FORM, {**(lead or {}), "service_slug": service_slug}, form,
        ),
        "convert_form": convert_form or {"service_slug": service_slug},
        "note_form": note_form,
        "form_tags": form_tags,
        "error": error, "error_fields": error_fields,
        "convert_candidates": convert_candidates or [],
        "services": _edit_service_choices(current_service),
        "stages": pipeline_stages.list_stages(),
        "partners": list_partners(),
        "lost_reasons": _lost_reason_choices(lead), "lost_form": lost_form,
        "campaign_links": _campaign_links(lead, form_tags),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }, status_code=status_code)


def _campaign_links(record, form_tags):
    """Campaigns named by this record's tags. Invalid form text keeps the saved tags."""
    from app.services.campaigns import campaign_links_for_tags

    if form_tags is not None:
        parsed, error = parse_tag_list(form_tags)
        tags = parsed if error is None and parsed is not None else ((record or {}).get("tags") or [])
    else:
        tags = (record or {}).get("tags") or []
    return campaign_links_for_tags(tags)


@crm_router.get("/crm/leads", response_class=HTMLResponse)
async def leads_list(
    request: Request, q: str = "", owner: str = "", source_prefix: str = "",
    tag: str = "", due: str = "", lost: str = "", sort: str = "", dir: str = "",
    page: str = "", user=Depends(require_login),
):
    current_tag, tag_error = _tag_query(tag)
    due_filter, lost_filter = _truthy_query(due, "due"), _truthy_query(lost, "lost")
    q, owner, source_prefix = q.strip(), owner.strip(), source_prefix.strip()
    view = ListPage(
        "/crm/leads", LIST_SORTS,
        [("q", q), ("owner", owner), ("source_prefix", source_prefix),
         ("tag", current_tag or tag.strip()), ("due", due_filter and "1"), ("lost", lost_filter and "1")],
        default="updated", sort=sort, direction=dir, page=_safe_int(page) or 1,
    )
    leads = view.show([] if tag_error else find_leads(
        query=q, owner=owner, source_prefix=source_prefix,
        tags=[current_tag] if current_tag else None,
        due_only=due_filter, include_lost=lost_filter,
        sort=view.sort, descending=view.descending,
    ))
    return templates.TemplateResponse(request, "admin/leads.html", {
        "request": request, "user": user, "leads": lead_details(leads), "view": view,
        "any_records": bool(leads) or has_records("lead"),
        "q": q, "owner": owner, "source_prefix": source_prefix,
        "tag": current_tag or tag.strip(), "tag_error": tag_error,
        "current_due": due_filter, "current_lost": lost_filter,
    })


@crm_router.get("/crm/leads/new", response_class=HTMLResponse)
async def new_lead_page(request: Request, user=Depends(require_login)):
    return _lead_form_page(request, user)


@crm_router.post("/crm/leads/new")
async def new_lead_submit(
    request: Request,
    company_name: str = Form(""), contact_name: str = Form(""), name: str = Form(""),
    email: str = Form(""), phone: str = Form(""), website: str = Form(""),
    title: str = Form(""), linkedin_url: str = Form(""), industry: str = Form(""),
    team_size: str = Form(""), preferred_channel: str = Form(""),
    service_slug: str = Form(""), source: str = Form(""),
    pain_points: str = Form(""), goals: str = Form(""),
    next_action: str = Form(""), next_action_date: str = Form(""),
    owner_key: str = Form(""), tags: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/crm/leads/new", status_code=303)
    fields = _lead_fields_from_form(
        company_name=company_name, contact_name=contact_name, name=name,
        email=email, phone=phone, website=website, title=title,
        linkedin_url=linkedin_url, industry=industry, team_size=team_size,
        preferred_channel=preferred_channel, service_slug=service_slug,
        source=source, pain_points=pain_points, goals=goals,
        next_action=next_action, next_action_date=next_action_date,
        owner_key=owner_key,
    )
    parsed_tags, tag_error = parse_tag_list(tags)
    if tag_error:
        return _lead_form_page(
            request, user, form=fields, form_tags=tags, error=tag_error,
            error_fields=("tags",), status_code=400,
        )
    date_update, date_error = _next_action_date_update(next_action_date)
    if date_error:
        return _lead_form_page(
            request, user, form=fields, form_tags=tags, error=date_error,
            error_fields=("next_action_date",), status_code=400,
        )
    lead, error = create_lead(**{**fields, **date_update}, tags=parsed_tags or None)
    if error:
        return _lead_form_page(
            request, user, form=fields, form_tags=tags,
            error=_LEAD_CREATE_ERRORS.get(error, error),
            error_fields=_LEAD_ERROR_FIELDS.get(error, ()), status_code=400,
        )
    flash(request, f"Created the lead {_deal_name(lead)}.")
    return RedirectResponse(f"/crm/leads/{lead['id']}", status_code=303)


@crm_router.get("/crm/leads/{lead_id}", response_class=HTMLResponse)
async def lead_detail(request: Request, lead_id: int, user=Depends(require_login)):
    lead_id = _safe_int(lead_id)
    lead = get_lead(lead_id)
    if not lead:
        record = get_deal(lead_id)
        if record and record.get("type") == "opportunity":
            return RedirectResponse(f"/crm/deals/{lead_id}", status_code=303)
        return not_found_page(request, user, "lead")
    return _lead_form_page(request, user, lead=lead)


@crm_router.post("/crm/leads/{lead_id}/edit")
async def edit_lead_submit(
    request: Request, lead_id: int,
    company_name: str = Form(""), contact_name: str = Form(""), name: str = Form(""),
    email: str = Form(""), phone: str = Form(""), website: str = Form(""),
    title: str = Form(""), linkedin_url: str = Form(""), industry: str = Form(""),
    team_size: str = Form(""), preferred_channel: str = Form(""),
    service_slug: str = Form(""), source: str = Form(""),
    pain_points: str = Form(""), goals: str = Form(""),
    next_action: str = Form(""), next_action_date: str = Form(""),
    owner_key: str = Form(""), tags: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)
    lead = get_lead(lead_id)
    if not lead:
        return RedirectResponse("/crm/leads", status_code=303)
    fields = _lead_fields_from_form(
        company_name=company_name, contact_name=contact_name, name=name,
        email=email, phone=phone, website=website, title=title,
        linkedin_url=linkedin_url, industry=industry, team_size=team_size,
        preferred_channel=preferred_channel, service_slug=service_slug,
        source=source, pain_points=pain_points, goals=goals,
        next_action=next_action, next_action_date=next_action_date,
        owner_key=owner_key,
    )
    parsed_tags, tag_error = parse_tag_list(tags)
    if tag_error:
        return _lead_form_page(
            request, user, lead=lead, form=fields, form_tags=tags,
            error=tag_error, error_fields=("tags",), status_code=400,
        )
    date_update, date_error = _next_action_date_update(next_action_date, lead.get("next_action_date"))
    if date_error:
        return _lead_form_page(
            request, user, lead=lead, form=fields, form_tags=tags,
            error=date_error, error_fields=("next_action_date",), status_code=400,
        )
    updates = {k: v for k, v in fields.items() if k != "next_action_date"}
    _updated, error = update_lead(
        lead_id, fill_empty_only=False, tags=parsed_tags or [], **updates, **date_update,
    )
    if error:
        return _lead_form_page(
            request, user, lead=get_lead(lead_id) or lead, form=fields, form_tags=tags,
            error=_LEAD_UPDATE_ERRORS.get(error, error),
            error_fields=_LEAD_ERROR_FIELDS.get(error, ()), status_code=400,
        )
    flash(request, f"Saved the lead {_deal_name(get_deal(lead_id))}.")
    return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)


@crm_router.post("/crm/leads/{lead_id}/convert")
async def convert_lead_submit(
    request: Request, lead_id: int,
    service_slug: str = Form(""), stage: str = Form(""),
    partner_action: str = Form("auto"), partner_id: str = Form(""),
    value_estimate: str = Form(""), next_action: str = Form(""),
    next_action_date: str = Form(""), note: str = Form(""), confirm: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)
    lead = get_lead(lead_id)
    if not lead:
        return RedirectResponse("/crm/leads", status_code=303)
    if (pipeline_stages.get_stage(stage) or {}).get("is_lost"):
        return _lead_form_page(
            request, user, lead=lead, status_code=400,
            error="A lead can't be converted to lost. Use Mark lost, which asks for the reason.",
            error_fields=("convert_stage",), convert_form=await request.form(),
        )
    if (pipeline_stages.get_stage(stage) or {}).get("is_won") and not _answered("won", "", confirm):
        return _ask_first(
            request, user, lead, "won", back=f"/crm/leads/{lead_id}", note=note,
            fields={
                "service_slug": service_slug, "stage": stage, "partner_action": partner_action,
                "partner_id": partner_id, "value_estimate": value_estimate,
                "next_action": next_action, "next_action_date": next_action_date,
            },
        )
    value, value_error = _parse_amount(value_estimate)
    if value_error:
        return _lead_form_page(
            request, user, lead=lead, status_code=400,
            error=value_error, error_fields=("convert_value",),
            convert_form=await request.form(),
        )
    result, error = convert_lead(
        lead_id,
        partner_action=partner_action or "auto",
        partner_id=_safe_int(partner_id),
        service_slug=service_slug,
        stage=stage or None,
        value_estimate=value,
        next_action=next_action or None,
        next_action_date=(next_action_date or "").strip()[:10] or None,
        note=note,
    )
    if error == "partner_ambiguous":
        candidates = (result or {}).get("candidates") or []
        return _lead_form_page(
            request, user, lead=lead,
            error=_CONVERT_ERRORS["partner_ambiguous"],
            error_fields=_CONVERT_ERROR_FIELDS["partner_ambiguous"],
            convert_form=await request.form(),
            convert_candidates=candidates, status_code=400,
        )
    if error:
        extra = ""
        if error == "duplicate_open_opportunity" and isinstance(result, dict) and result.get("deal_id"):
            extra = f" (#{result['deal_id']})."
        return _lead_form_page(
            request, user, lead=lead,
            error=_CONVERT_ERRORS.get(error, error) + extra,
            error_fields=_CONVERT_ERROR_FIELDS.get(error, ()),
            convert_form=await request.form(),
            status_code=400,
        )
    opportunity = result["opportunity"]
    flash(request, f"Converted the lead to a deal: {_deal_name(opportunity)}.")
    return RedirectResponse(f"/crm/deals/{opportunity['id']}", status_code=303)


@crm_router.post("/crm/leads/{lead_id}/lost")
async def mark_lead_lost_submit(
    request: Request, lead_id: int,
    lost_reason: str = Form(""), note: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)
    lead = get_lead(lead_id)
    if not lead:
        return RedirectResponse("/crm/leads", status_code=303)
    _updated, error = mark_lost(lead_id, lost_reason=lost_reason, note=note)
    if error:
        return _lead_form_page(
            request, user, lead=lead,
            error=_LOST_FORM_ERRORS.get(error, error), status_code=400,
            error_fields=("lost_reason",), lost_form=await request.form(),
        )
    flash(request, f"Marked the lead {_deal_name(lead)} as lost: {_short(lost_reason)}.")
    return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)


@crm_router.post("/crm/leads/{lead_id}/restore")
async def restore_lead_submit(
    request: Request, lead_id: int,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)
    lead = get_lead(lead_id, include_extras=False)
    if not lead:
        return RedirectResponse("/crm/leads", status_code=303)
    _updated, error = restore_deal(lead_id)
    if error:
        return _lead_form_page(
            request, user, lead=get_lead(lead_id) or lead,
            error=_LOST_FORM_ERRORS.get(error, error), status_code=400,
        )
    flash(request, f"Restored the lead {_deal_name(lead)}.")
    return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)


@crm_router.post("/crm/leads/{lead_id}/activities")
async def add_lead_activity(
    request: Request, lead_id: int,
    type: str = Form("research"), body: str = Form(""),
    source_url: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    lead = get_lead(lead_id, include_extras=False)
    if lead and validate_csrf_token(csrf_token, get_session_cookie(request)):
        if body.strip():
            log_activity(lead.get("partner_id"), type, body, deal_id=lead_id, source_url=source_url)
            flash(request, f"Added the note to {_deal_name(lead)}.")
        else:
            return _lead_form_page(
                request, user, lead=get_lead(lead_id), note_form=await request.form(), status_code=400,
            )
    return RedirectResponse(f"/crm/leads/{lead_id}", status_code=303)


# ==================== Lost reasons ====================
_LOST_REASONS = "/definitions/lost-reasons"
_LOST_REASON_FLAGS = ("triggers_nurture", "is_disqualification", "active")


def _lost_reason_form(request, user, reason=None, posted=None, error=None):
    return _definition_form(
        request, user, "lost_reason", _LOST_REASONS,
        _form_values(("name", *_LOST_REASON_FLAGS), reason or {"active": True}, posted),
        item=reason, key=reason and reason["id"],
        error=_LOST_REASON_ERRORS.get(error, error), error_fields=("name",) if error else (),
    )


@crm_router.get("/definitions/lost-reasons", response_class=HTMLResponse)
async def lost_reasons_list(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/lost_reasons.html", {
        "request": request, "user": user, "reasons": list_lost_reasons(),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/lost-reasons/new", response_class=HTMLResponse)
async def new_lost_reason_page(request: Request, user=Depends(require_login)):
    return _lost_reason_form(request, user)


@crm_router.post("/definitions/lost-reasons/new")
async def new_lost_reason_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_LOST_REASONS, status_code=303)
    posted = await _posted(request, *_LOST_REASON_FLAGS)
    reason, error = create_lost_reason(
        posted.get("name", ""), **{flag: bool(posted[flag]) for flag in _LOST_REASON_FLAGS},
    )
    if error:
        return _lost_reason_form(request, user, posted=posted, error=error)
    return _done(request, _LOST_REASONS, f"Created the lost reason {_short(reason['name'])}.")


@crm_router.get("/definitions/lost-reasons/{reason_id}/edit", response_class=HTMLResponse)
async def edit_lost_reason_page(request: Request, reason_id: int, user=Depends(require_login)):
    reason = get_lost_reason(_safe_int(reason_id))
    return _lost_reason_form(request, user, reason) if reason else _gone(request, _LOST_REASONS, "lost reason")


@crm_router.post("/definitions/lost-reasons/{reason_id}/edit")
async def edit_lost_reason_submit(
    request: Request, reason_id: int, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_LOST_REASONS, status_code=303)
    reason = get_lost_reason(_safe_int(reason_id))
    if not reason:
        return _gone(request, _LOST_REASONS, "lost reason")
    posted = await _posted(request, *_LOST_REASON_FLAGS)
    saved, error = update_lost_reason(
        reason_id, name=posted.get("name", ""),
        **{flag: bool(posted[flag]) for flag in _LOST_REASON_FLAGS},
    )
    if error:
        return _lost_reason_form(request, user, reason, posted, error)
    return _done(request, _LOST_REASONS, f"Saved the lost reason {_short(saved['name'])}.")


# ==================== Tags ====================
_TAGS = "/definitions/tags"
_TAG_ERRORS = {
    "invalid_tag": "Not a valid tag. Use lowercase letters, digits, hyphens and colons.",
    "invalid_color": "Pick a colour from the list.",
    "exists": "That tag is already defined. Edit it from the list instead.",
    "campaign_tag": "campaign: tags are campaign membership. Rename or remove the campaign on the Campaigns page instead.",
}


def _get_tag(tag):
    slug = normalize_tag(tag)
    return next((t for t in list_tag_definitions() if t["tag"] == slug), None)


def _tag_form(request, user, tag=None, posted=None, error=None, error_fields=(), merge=None):
    return _definition_form(
        request, user, "tag", _TAGS,
        _form_values(("tag", "description", "color", "new_tag"), tag, posted),
        item=tag, key=tag and tag["tag"], colors=list(TAG_PILL_COLORS), merge=merge,
        error=_TAG_ERRORS.get(error, error), error_fields=error_fields,
    )


@crm_router.get("/definitions/tags", response_class=HTMLResponse)
async def tags_list(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/tags.html", {
        "request": request, "user": user, "tags": list_tag_definitions(),
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/tags/new", response_class=HTMLResponse)
async def new_tag_page(request: Request, user=Depends(require_login)):
    return _tag_form(request, user)


@crm_router.post("/definitions/tags/new")
async def create_tag_submit(
    request: Request,
    tag: str = Form(""), description: str = Form(""), color: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_TAGS, status_code=303)
    created, error = None, "exists"  # define_tag would overwrite its description
    if not _get_tag(tag):
        created, error = define_tag(tag, description=description, color=color, set_color=True)
    if error:
        return _tag_form(
            request, user, posted=await request.form(), error=error,
            error_fields=("color",) if error == "invalid_color" else ("tag",),
        )
    return _done(request, _TAGS, f"Created the tag {_short(created['tag'])}.")


@crm_router.get("/definitions/tags/{tag}/edit", response_class=HTMLResponse)
async def edit_tag_page(request: Request, tag: str, user=Depends(require_login)):
    definition = _get_tag(tag)
    return _tag_form(request, user, definition) if definition else _gone(request, _TAGS, "tag")


@crm_router.post("/definitions/tags/{tag}/edit")
async def edit_tag_submit(
    request: Request, tag: str,
    description: str = Form(""), color: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_TAGS, status_code=303)
    definition = _get_tag(tag)
    if not definition:
        return _gone(request, _TAGS, "tag")
    _saved, error = define_tag(tag, description=description, color=color, set_color=True)
    if error:
        return _tag_form(
            request, user, definition, await request.form(), error, error_fields=("color",),
        )
    return _done(request, _TAGS, f"Saved the tag {_short(definition['tag'])}.")


@crm_router.post("/definitions/tags/{tag}/rename")
async def rename_tag_submit(
    request: Request, tag: str,
    new_tag: str = Form(""), merge: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    """Rename a tag on every deal. Renaming onto an existing tag is a merge
    and asks first (the page comes back with a confirm panel)."""
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_TAGS, status_code=303)
    definition = _get_tag(tag)
    if not definition:
        return _gone(request, _TAGS, "tag")
    _merged, error = rename_tag(tag, new_tag, merge=bool(merge))
    if error == "exists":
        return _tag_form(request, user, definition, await request.form(), merge=_get_tag(new_tag))
    if error:
        return _tag_form(
            request, user, definition, await request.form(), error, error_fields=("new_tag",),
        )
    return _done(request, _TAGS, f"Renamed the tag {_short(definition['tag'])} to {_short(normalize_tag(new_tag))}.")


@crm_router.post("/definitions/tags/{tag}/delete")
async def delete_tag_submit(
    request: Request, tag: str,
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_TAGS, status_code=303)
    definition = _get_tag(tag)
    if not definition:
        return _gone(request, _TAGS, "tag")
    _removed, error = delete_tag(tag)
    if error:
        return _tag_form(request, user, definition, error=error)
    return _done(request, _TAGS, f"Deleted the tag {_short(definition['tag'])}.")


# ==================== Deal fields ====================
_DEAL_FIELDS = "/definitions/deal-fields"
_DEAL_FIELD_FORM_ERRORS = {
    "label_required": "Give the field a label.",
    "invalid_key": "The label needs to start with a letter.",
    "duplicate_field": "There is already a field with that name. Edit it, or restore it if it is archived.",
    "invalid_type": "Pick a field type.",
    "choices_required": "Choice fields need at least one choice.",
    "invalid_choices": "Enter one choice per line.",
    "too_many_choices": f"At most {deal_fields_service.MAX_CHOICES} choices.",
    "invalid_service": "Pick services that exist, or none for all services.",
    "title_must_be_text": "Only a text field can be the card title.",
    "title_archived": "An archived field can't be the card title. Restore it first.",
    "invalid_position": "Order must be a whole number.",
}
_DEAL_FIELD_ERROR_FIELDS = {
    "label_required": ("label",), "invalid_key": ("label",), "duplicate_field": ("label",),
    "invalid_type": ("type",), "choices_required": ("choices",), "invalid_choices": ("choices",),
    "too_many_choices": ("choices",), "invalid_service": ("service_ids",),
    "title_must_be_text": ("is_title",), "title_archived": ("is_title",), "invalid_position": ("position",),
}
_DEAL_FIELD_FLAGS = ("required", "show_on_card", "is_title")


def _deal_field_form(request, user, field=None, posted=None, error=None):
    saved = {**field, "choices": "\n".join(field["choices"])} if field else {}
    service_ids = saved.get("service_ids") or []
    if posted is not None:
        service_ids = [_safe_int(value) for value in posted.getlist("service_ids")]
        posted = {**dict.fromkeys(_DEAL_FIELD_FLAGS, ""), **posted}  # unticked checkboxes are not posted
    return _definition_form(
        request, user, "deal_field", _DEAL_FIELDS,
        _form_values(("label", "type", "choices", "position", *_DEAL_FIELD_FLAGS), saved, posted),
        item=field, key=field and field["key"],
        types=deal_fields_service.FIELD_TYPES, choice_types=deal_fields_service.CHOICE_TYPES,
        services=list_services(), service_ids=service_ids,
        error=_DEAL_FIELD_FORM_ERRORS.get(error, error), error_fields=_DEAL_FIELD_ERROR_FIELDS.get(error, ()),
    )


def _define_field_from_form(form, key=None, **fields):
    """Create a field (no key) or update one from the posted form."""
    return deal_fields_service.define_field(
        key, label=str(form.get("label") or ""),
        service_ids=[v for v in form.getlist("service_ids") if v], set_service_ids=True,
        position=str(form.get("position") or "").strip() or None,
        **{flag: flag in form for flag in _DEAL_FIELD_FLAGS}, **fields,
    )


@crm_router.get("/definitions/deal-fields", response_class=HTMLResponse)
async def deal_fields_list(request: Request, user=Depends(require_login)):
    return templates.TemplateResponse(request, "admin/deal_fields.html", {
        "request": request, "user": user,
        "fields": deal_fields_service.list_fields(include_archived=True),
        "service_names": {s["id"]: s["name"] for s in list_services()},
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.get("/definitions/deal-fields/new", response_class=HTMLResponse)
async def new_deal_field_page(request: Request, user=Depends(require_login)):
    return _deal_field_form(request, user)


@crm_router.post("/definitions/deal-fields/new")
async def create_deal_field_submit(
    request: Request, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_DEAL_FIELDS, status_code=303)
    form = await request.form()
    field_type = str(form.get("type") or "").strip() or None
    is_choice = field_type in deal_fields_service.CHOICE_TYPES
    field, error = _define_field_from_form(
        form, type=field_type, choices=str(form.get("choices") or "") if is_choice else None,
    )
    if error:
        return _deal_field_form(request, user, posted=form, error=error)
    return _done(request, _DEAL_FIELDS, f"Created the field {_short(field['label'])}.")


@crm_router.get("/definitions/deal-fields/{key}/edit", response_class=HTMLResponse)
async def edit_deal_field_page(request: Request, key: str, user=Depends(require_login)):
    field = deal_fields_service.get_field(key)
    return _deal_field_form(request, user, field) if field else _gone(request, _DEAL_FIELDS, "field")


@crm_router.post("/definitions/deal-fields/{key}/edit")
async def edit_deal_field_submit(
    request: Request, key: str, csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_DEAL_FIELDS, status_code=303)
    field = deal_fields_service.get_field(key)
    if not field:
        return _gone(request, _DEAL_FIELDS, "field")
    form = await request.form()
    is_choice = field["type"] in deal_fields_service.CHOICE_TYPES
    saved, error = _define_field_from_form(
        form, key, choices=str(form.get("choices") or "") if is_choice else None,
    )
    if error:
        return _deal_field_form(request, user, field, form, error)
    return _done(request, _DEAL_FIELDS, f"Saved the field {_short(saved['label'])}.")


@crm_router.post("/definitions/deal-fields/{key}/archive")
async def archive_deal_field_submit(
    request: Request, key: str, archived: str = Form("1"),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(_DEAL_FIELDS, status_code=303)
    field = deal_fields_service.get_field(key)
    if not field:
        return _gone(request, _DEAL_FIELDS, "field")
    deal_fields_service.define_field(key, archived=archived == "1")
    return _done(
        request, _DEAL_FIELDS,
        f"{'Archived' if archived == '1' else 'Restored'} the field {_short(field['label'])}.",
    )


# ==================== Campaigns ====================
# Membership is the deal tag campaign:<slug>, not a column on deals.
# Pages and the API both read metrics_for_campaign so the numbers match.

PACE_LABELS = {"ahead": "Ahead", "on_track": "On track", "behind": "Behind"}
CHANNEL_CHOICES = (("phone", "Phone"), ("email", "Email"), ("text", "Text"))
_EMPTY_CAMPAIGN_FORM = {
    "name": "", "slug": "", "audience": "", "service_id": "", "offer_id": "",
    "angle": "", "opener": "", "channel": "", "status": "draft",
    "start_date": "", "deadline": "",
    "target_leads": "", "target_contacts": "", "target_conversations": "",
    "target_advanced": "", "target_won": "", "target_won_value": "",
}


def _campaign_form_values(source=None):
    form = dict(_EMPTY_CAMPAIGN_FORM)
    if not source:
        return form
    for key in form:
        if key not in source:
            continue
        value = source.get(key)
        form[key] = "" if value is None else value
    return form


def _campaign_choices(campaign=None):
    services = list_services(active_only=True)
    if campaign and campaign.get("service_id") and not any(
        service["id"] == campaign["service_id"] for service in services
    ):
        current = get_service(campaign["service_id"])
        if current:
            services = [current] + services
    offers = offers_service.list_offers()
    by_id = {service["id"]: service for service in list_services()}
    labelled = []
    for offer in offers:
        service = by_id.get(offer.get("service_id"))
        label = offer["name"] + (f" ({service['name']})" if service else "")
        labelled.append({**offer, "label": label})
    if campaign and campaign.get("offer_id") and not any(
        offer["id"] == campaign["offer_id"] for offer in labelled
    ):
        current = offers_service.get_offer(campaign["offer_id"])
        if current:
            labelled.insert(0, {**current, "label": current["name"]})
    return services, labelled


def _campaign_form_page(request, user, campaign=None, form=None, error=None, status_code=200):
    from app.services.campaigns import STATUSES

    services, offers = _campaign_choices(campaign)
    return templates.TemplateResponse(request, "admin/campaign_form.html", {
        "request": request,
        "user": user,
        "campaign": campaign,
        "form": form or _campaign_form_values(campaign),
        "error": error,
        "services": services,
        "offers": offers,
        "statuses": STATUSES,
        "channels": CHANNEL_CHOICES,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    }, status_code=status_code)


def _campaign_fields_from_form(
    name, slug, audience, service_id, offer_id, angle, opener, channel, status,
    start_date, deadline, target_leads, target_contacts, target_conversations,
    target_advanced, target_won, target_won_value,
):
    return {
        "name": name,
        "slug": slug,
        "audience": audience,
        "service_id": service_id,
        "offer_id": offer_id,
        "angle": angle,
        "opener": opener,
        "channel": channel,
        "status": status,
        "start_date": start_date,
        "deadline": deadline,
        "target_leads": target_leads,
        "target_contacts": target_contacts,
        "target_conversations": target_conversations,
        "target_advanced": target_advanced,
        "target_won": target_won,
        "target_won_value": target_won_value,
    }


def _campaign_period(raw: str) -> str:
    text = (raw or "").strip().lower()
    if text in ("week", "month", "year"):
        return text
    return "month"


@crm_router.get("/crm/campaigns", response_class=HTMLResponse)
async def campaigns_list(request: Request, archived: str = "", user=Depends(require_login)):
    from app.services.campaign_metrics_adapter import metrics_for_campaign, summary_from_metrics
    from app.services.campaigns import TARGET_LABELS, list_campaigns

    show_archived = _truthy_query(archived, "archived")
    campaigns = list_campaigns(status="archived") if show_archived else list_campaigns()
    rows = []
    for campaign in campaigns:
        metrics = metrics_for_campaign(campaign)
        rows.append({
            "campaign": campaign,
            "metrics": metrics,
            "summary": summary_from_metrics(metrics),
        })
    return templates.TemplateResponse(request, "admin/campaigns.html", {
        "request": request,
        "user": user,
        "rows": rows,
        "pace_labels": PACE_LABELS,
        "target_labels": dict(TARGET_LABELS),
        "show_archived": show_archived,
        "archived_count": 0 if show_archived else len(list_campaigns(status="archived")),
    })


@crm_router.get("/crm/campaigns/new", response_class=HTMLResponse)
async def new_campaign_page(request: Request, user=Depends(require_login)):
    return _campaign_form_page(request, user)


@crm_router.post("/crm/campaigns/new")
async def new_campaign_submit(
    request: Request,
    name: str = Form(""), slug: str = Form(""), audience: str = Form(""),
    service_id: str = Form(""), offer_id: str = Form(""),
    angle: str = Form(""), opener: str = Form(""), channel: str = Form(""),
    status: str = Form("draft"), start_date: str = Form(""), deadline: str = Form(""),
    target_leads: str = Form(""), target_contacts: str = Form(""),
    target_conversations: str = Form(""), target_advanced: str = Form(""),
    target_won: str = Form(""), target_won_value: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    from app.services.campaigns import ERROR_MESSAGES, create_campaign

    fields = _campaign_fields_from_form(
        name, slug, audience, service_id, offer_id, angle, opener, channel, status,
        start_date, deadline, target_leads, target_contacts, target_conversations,
        target_advanced, target_won, target_won_value,
    )
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse("/crm/campaigns/new", status_code=303)
    created, error = create_campaign(**fields)
    if error:
        return _campaign_form_page(
            request, user, form=fields,
            error=ERROR_MESSAGES.get(error, error), status_code=400,
        )
    flash(request, f"Created the campaign {_short(created['name'])}.")
    return RedirectResponse(f"/crm/campaigns/{created['id']}", status_code=303)


@crm_router.get("/crm/campaigns/{campaign_id}", response_class=HTMLResponse)
async def campaign_detail(
    request: Request, campaign_id: int, period: str = "",
    user=Depends(require_login),
):
    from app.services.campaign_metrics_adapter import metrics_for_campaign
    from app.services.campaigns import (
        TARGET_LABELS, UNARCHIVED_STATUS, get_campaign, list_campaign_deals, untouched_open_deals,
    )

    campaign = get_campaign(_safe_int(campaign_id))
    if not campaign:
        return not_found_page(request, user, "campaign")
    grain = _campaign_period(period)
    archived = campaign["status"] == "archived"
    return templates.TemplateResponse(request, "admin/campaign_detail.html", {
        "request": request,
        "user": user,
        "campaign": campaign,
        "metrics": metrics_for_campaign(campaign, period=grain),
        "deals": list_campaign_deals(campaign["slug"]),
        "period": grain,
        "target_labels": TARGET_LABELS,
        "pace_labels": PACE_LABELS,
        "untouched_count": 0 if archived else len(untouched_open_deals(campaign["slug"])),
        "unarchived_status": UNARCHIVED_STATUS,
        "csrf_token": generate_csrf_token(get_session_cookie(request)),
    })


@crm_router.post("/crm/campaigns/{campaign_id}/archive")
async def archive_campaign_submit(
    request: Request, campaign_id: int,
    close_untouched: str = Form(""), csrf_token: str = Form(...),
    user=Depends(require_login),
):
    from app.services.campaigns import archive_campaign

    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        campaign, closed, error = archive_campaign(campaign_id, close_untouched=bool(close_untouched))
        if error:
            flash(request, "The campaign was not archived.", "error")
        else:
            flash(request, f"Archived the campaign {_short(campaign['name'])}."
                  + (f" Marked {len(closed)} untouched as lost." if closed else ""))
    return RedirectResponse(f"/crm/campaigns/{campaign_id}", status_code=303)


@crm_router.post("/crm/campaigns/{campaign_id}/unarchive")
async def unarchive_campaign_submit(
    request: Request, campaign_id: int, csrf_token: str = Form(...),
    user=Depends(require_login),
):
    from app.services.campaigns import unarchive_campaign

    if validate_csrf_token(csrf_token, get_session_cookie(request)):
        campaign, error = unarchive_campaign(campaign_id)
        if error:
            flash(request, "The campaign was not brought back.", "error")
        else:
            flash(request, f"Brought back the campaign {_short(campaign['name'])}.")
    return RedirectResponse(f"/crm/campaigns/{campaign_id}", status_code=303)


@crm_router.get("/crm/campaigns/{campaign_id}/edit", response_class=HTMLResponse)
async def edit_campaign_page(request: Request, campaign_id: int, user=Depends(require_login)):
    from app.services.campaigns import get_campaign

    campaign = get_campaign(_safe_int(campaign_id))
    if not campaign:
        return not_found_page(request, user, "campaign")
    return _campaign_form_page(request, user, campaign=campaign)


@crm_router.post("/crm/campaigns/{campaign_id}/edit")
async def edit_campaign_submit(
    request: Request, campaign_id: int,
    name: str = Form(""), slug: str = Form(""), audience: str = Form(""),
    service_id: str = Form(""), offer_id: str = Form(""),
    angle: str = Form(""), opener: str = Form(""), channel: str = Form(""),
    status: str = Form("draft"), start_date: str = Form(""), deadline: str = Form(""),
    target_leads: str = Form(""), target_contacts: str = Form(""),
    target_conversations: str = Form(""), target_advanced: str = Form(""),
    target_won: str = Form(""), target_won_value: str = Form(""),
    csrf_token: str = Form(...), user=Depends(require_login),
):
    from app.services.campaigns import ERROR_MESSAGES, get_campaign, update_campaign

    campaign = get_campaign(campaign_id)
    if not campaign:
        return RedirectResponse("/crm/campaigns", status_code=303)
    fields = _campaign_fields_from_form(
        name, slug, audience, service_id, offer_id, angle, opener, channel, status,
        start_date, deadline, target_leads, target_contacts, target_conversations,
        target_advanced, target_won, target_won_value,
    )
    if not validate_csrf_token(csrf_token, get_session_cookie(request)):
        return RedirectResponse(f"/crm/campaigns/{campaign_id}/edit", status_code=303)
    updated, error = update_campaign(campaign_id, **fields)
    if error:
        return _campaign_form_page(
            request, user, campaign=campaign, form=fields,
            error=ERROR_MESSAGES.get(error, error), status_code=400,
        )
    flash(request, f"Saved the campaign {_short(updated['name'])}.")
    return RedirectResponse(f"/crm/campaigns/{updated['id']}", status_code=303)

