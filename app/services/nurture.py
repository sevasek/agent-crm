"""Nurture hand-off via an optional outbound webhook.

The CRM does not run drip sequences. When an opportunity enters a stage
flagged ``triggers_nurture``, this POSTs the partner to whatever tool you
point NURTURE_WEBHOOK_URL at (a mailing-list tool, an automation platform,
an agent) and logs the outcome. Stage entry passes the deal, so a partner
with no email can use the deal email. The lead-contact fallback, when
``partner_id`` is null, is the mark-lost path, which passes the deal row.
When NURTURE_WEBHOOK_URL is unset, the hand-off is skipped with no timeline
activity, including when the service has no list slug or the partner has
no email. The list slug and email are checked only when the URL is set.
"""
import logging
import os

import httpx

from app.services.auth import is_valid_slug

logger = logging.getLogger(__name__)

# Returned as the first tuple element from enroll_partner_in_nurture.
SENT = "sent"
SKIPPED = "skipped"
FAILED = "failed"


def is_configured() -> bool:
    return bool((os.getenv("NURTURE_WEBHOOK_URL") or "").strip())


def enroll_partner_in_nurture(partner: dict, service: dict, deal_id: int = None,
                              deal: dict = None, lost_reason: str = None) -> tuple[str, str]:
    """POST the partner (or lead contact) to NURTURE_WEBHOOK_URL.

    Returns ``(SENT, message)`` on 2xx, or ``(SKIPPED, message)`` when the
    URL is unset (callers must not write a timeline activity). The unset
    URL skips before the list and email checks, including when the service
    has no list slug or the partner has no email. When the URL is set,
    missing or invalid list slug, or a missing email, returns
    ``(FAILED, message)`` and callers log that failure. Network / non-2xx
    errors also return ``(FAILED, message)``.

    Never raises: this is a network boundary, so an outage must not block
    a stage change.
    """
    url = (os.getenv("NURTURE_WEBHOOK_URL") or "").strip()
    if not url:
        msg = "NURTURE_WEBHOOK_URL not configured — nurture hand-off skipped"
        logger.debug(msg)
        return SKIPPED, msg

    list_slug = (service or {}).get("nurture_list_slug")
    deal = deal or {}
    if not partner:
        partner = {
            "id": None,
            "name": (
                deal.get("contact_name") or deal.get("name")
                or deal.get("company_name") or ""
            ),
            "email": deal.get("email"),
        }
    email = (partner or {}).get("email") or deal.get("email")
    if partner and not partner.get("email") and email:
        partner = dict(partner)
        partner["email"] = email
        if not partner.get("name"):
            partner["name"] = (
                deal.get("contact_name") or deal.get("name")
                or deal.get("company_name") or ""
            )

    if not list_slug:
        return FAILED, f"service '{(service or {}).get('name', '?')}' has no nurture list set"
    if not is_valid_slug(list_slug):
        return FAILED, f"service '{(service or {}).get('name', '?')}' has an invalid nurture list"
    if not email:
        return FAILED, f"partner '{(partner or {}).get('name', '?')}' has no email on file"

    headers = {"Content-Type": "application/json"}
    token = (os.getenv("NURTURE_WEBHOOK_TOKEN") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = {
        "email": email,
        "name": partner.get("name", ""),
        "list_slug": list_slug,
        "partner_id": partner.get("id"),
        "deal_id": deal_id,
    }
    if deal.get("type") or lost_reason:
        body["type"] = deal.get("type")
        body["lost_reason"] = lost_reason
    try:
        response = httpx.post(url, json=body, headers=headers, timeout=10.0, follow_redirects=False)
        response.raise_for_status()
        return SENT, f"sent to nurture webhook for '{list_slug}'"
    except Exception as exc:
        msg = f"nurture webhook failed for '{list_slug}': {exc}"
        logger.warning(msg)
        return FAILED, msg
