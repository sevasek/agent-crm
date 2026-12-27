"""Compact partner/deal/activity dicts for API and tool results — skip noise, keep ids."""

import math

from app.services.deal_outcome import OUTCOME_DISQUALIFIED, deal_outcome
from app.services.partners import SOCIAL_FIELDS, listed_social_links, primary_social_url
from app.services.staleness import activity_display_body, annotate_deal


def json_safe(value):
    """sqlite Row / datetimes / bools → JSON-serializable. Never raises."""
    if value is None or isinstance(value, (str, int, float, bool)):
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value
    if isinstance(value, dict):
        return {str(k): json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(v) for v in value]
    try:
        return str(value)
    except Exception:
        return None


def paginate(items, limit):
    """(first `limit` items, whether more exist)."""
    items = list(items)
    return items[:limit], len(items) > limit


_PARTNER_FIELDS = (
    "id", "is_company", "parent_id", "name", "email", "phone", "website",
    "title", "address", "preferred_channel", "industry", "team_size",
    "owner_key",
    *SOCIAL_FIELDS, "created_at", "updated_at",
)

_DEAL_FIELDS = (
    "id", "partner_id", "service_id", "stage", "source", "value_estimate",
    "pain_points", "goals", "next_action", "next_action_date", "offer_id",
    "owner_key", "external_ref", "parent_deal_id",
    "type", "active", "lost_reason_id", "probability", "priority",
    "expected_close", "date_conversion",
    "name", "contact_name", "company_name", "email", "phone", "website",
    "title", "address", "linkedin_url",
    "created_at", "updated_at", "closed_at",
    "partner_name", "service_name", "service_slug",
    "tags",
)

_LEAD_CONTACT_FIELDS = (
    "name", "contact_name", "company_name", "email", "phone", "website",
    "title", "address", "linkedin_url", "x_url", "instagram_url",
    "facebook_url", "youtube_url", "industry", "team_size", "preferred_channel",
)


def _pick(row, fields):
    if not row:
        return None
    out = {}
    for field in fields:
        if field in row:
            out[field] = row[field]
    if "is_company" in out:
        out["is_company"] = bool(out["is_company"])
    return json_safe(out)


def partner_brief(partner):
    if not partner:
        return None
    out = _pick(partner, _PARTNER_FIELDS)
    if "tags" in partner:
        out["tags"] = list(partner.get("tags") or [])
    if "latest_metrics" in partner:
        out["latest_metrics"] = list(partner.get("latest_metrics") or [])
    out["social_url"] = primary_social_url(partner)
    out["social_links"] = [
        {"label": label, "url": url} for label, url in listed_social_links(partner)
    ]
    return out


def deal_brief(deal):
    if not deal:
        return None
    annotated = annotate_deal(deal)
    fields = _DEAL_FIELDS
    if annotated.get("type") == "lead":
        fields = _DEAL_FIELDS + _LEAD_CONTACT_FIELDS
    out = _pick(annotated, fields)
    out["tags"] = list(annotated.get("tags") or [])
    if "card_title" not in annotated:
        from app.services.deal_fields import attach_custom_fields
        annotated = attach_custom_fields([dict(annotated)])[0]
    out["custom_fields"] = dict(annotated.get("custom_fields") or {})
    out["card_title"] = annotated.get("card_title")
    out["due_status"] = annotated.get("due_status")
    out["days_overdue"] = annotated.get("days_overdue")
    out["active"] = bool(annotated.get("active", 1))
    reason_row = annotated.get("lost_reason") if isinstance(annotated.get("lost_reason"), dict) else None
    if reason_row:
        out["lost_reason"] = reason_row.get("name")
    elif annotated.get("lost_reason"):
        out["lost_reason"] = annotated["lost_reason"]
    elif annotated.get("lost_reason_name"):
        out["lost_reason"] = annotated["lost_reason_name"]
    elif annotated.get("lost_reason_id"):
        from app.services.lost_reasons import get_lost_reason
        reason_row = get_lost_reason(annotated["lost_reason_id"])
        if reason_row:
            out["lost_reason"] = reason_row.get("name")
    outcome_source = annotated
    if reason_row is not None:
        outcome_source = dict(annotated)
        outcome_source["lost_reason"] = reason_row
    if outcome_source.get("outcome") in ("open", "won", "lost", "disqualified"):
        outcome = outcome_source["outcome"]
    else:
        outcome = deal_outcome(outcome_source)
    out["outcome"] = outcome
    out["is_disqualified"] = outcome == OUTCOME_DISQUALIFIED
    if annotated.get("action_date"):
        out["action_date"] = annotated["action_date"].isoformat()
    return out


def activity_brief(activity):
    if not activity:
        return None
    return json_safe({
        "id": activity.get("id"),
        "partner_id": activity.get("partner_id"),
        "deal_id": activity.get("deal_id"),
        "type": activity.get("type"),
        "body": activity_display_body(activity.get("body") or ""),
        "source_url": activity.get("source_url"),
        "occurred_at": activity.get("occurred_at"),
        # None on entries from before the CRM recorded who did what.
        "actor": {
            "type": activity["actor_type"],
            "name": activity.get("actor_name"),
            "set_off_by": activity.get("set_off_by"),
        } if activity.get("actor_type") else None,
    })


def stage_brief(stage):
    if not stage:
        return None
    out = {
        "key": stage.get("key"),
        "label": stage.get("label"),
        "position": stage.get("position"),
        "is_default": bool(stage.get("is_default")),
        "is_qualified_pool": bool(stage.get("is_qualified_pool")),
        "triggers_nurture": bool(stage.get("triggers_nurture")),
        "is_won": bool(stage.get("is_won")),
        "is_lost": bool(stage.get("is_lost")),
    }
    if out["is_lost"]:
        out["deprecated_fields"] = ["is_lost"]
    return json_safe(out)


def service_brief(service):
    if not service:
        return None
    return json_safe({
        "id": service.get("id"),
        "name": service.get("name"),
        "slug": service.get("slug"),
        "description": service.get("description"),
        "nurture_list_slug": service.get("nurture_list_slug"),
        "active": bool(service.get("active")),
    })


def deal_field_brief(field):
    if not field:
        return None
    return json_safe({key: field[key] for key in (
        "key", "label", "type", "choices", "service_ids", "required",
        "show_on_card", "is_title", "position", "archived",
    )})


def offer_brief(offer):
    if not offer:
        return None
    return json_safe({
        "id": offer.get("id"),
        "name": offer.get("name"),
        "service_id": offer.get("service_id"),
        "price": offer.get("price"),
        "currency": offer.get("currency") or "USD",
        "description": offer.get("description"),
        "pitch": offer.get("pitch"),
        "proof_point": offer.get("proof_point"),
        "price_anchor": offer.get("price_anchor"),
        "is_default": bool(offer.get("is_default")),
        "active": bool(offer.get("active")),
    })


def icp_brief(fit):
    if not fit:
        return None
    from app.services.icp import criterion_display
    return json_safe({
        "score": fit.get("score"),
        "max": fit.get("max"),
        "matched": [criterion_display(c) for c in (fit.get("matched") or [])],
        "unmatched": [criterion_display(c) for c in (fit.get("unmatched") or [])],
    })


def delegated_task_brief(task):
    if not task:
        return None
    notified_at = task.get("webhook_notified_at") or None
    delivery = {
        "notified": bool(notified_at),
        "notified_at": notified_at,
        "last_attempt_at": task.get("webhook_last_attempt_at") or None,
        "last_error": task.get("webhook_last_error") or None,
    }
    live = task.get("webhook")
    if isinstance(live, dict) and live.get("reason"):
        delivery["reason"] = live.get("reason")
    return json_safe({
        "id": task.get("id"),
        "deal_id": task.get("deal_id"),
        "partner_id": task.get("partner_id"),
        "title": task.get("title"),
        "brief": task.get("brief"),
        "owner": task.get("owner"),
        "status": task.get("status"),
        "due_date": task.get("due_date"),
        "created_by": task.get("created_by"),
        "result_notes": task.get("result_notes"),
        "created_at": task.get("created_at"),
        "updated_at": task.get("updated_at"),
        "webhook": delivery,
    })
