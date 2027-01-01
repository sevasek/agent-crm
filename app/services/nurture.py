"""Nurture hand-off via an optional outbound webhook.

The CRM does not run drip sequences. When a deal enters a stage flagged
``triggers_nurture``, this POSTs the partner to whatever tool you point
NURTURE_WEBHOOK_URL at (a mailing-list tool, an automation platform, an agent)
and logs the outcome. Unset URL = no-op (no timeline activity).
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

    Returns ``(SENT, message)`` on 2xx, ``(SKIPPED, message)`` when the URL
    is unset (callers must not write a timeline activity), or
    ``(FAILED, message)`` on missing/invalid list slug, missing email, or
    network / non-2xx errors.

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
