"""Shared contract for Clawback. Owner: Jason (review any change with Joel).

Committed first: every other module imports from here. Source: docs/PRD.md, "Data model".
All money is integer cents.

Facts dict (produced by app/facts.py, consumed by app/rules.py and app/receipts.py):

    {
      "today": "2026-12-05",              # New York merchant date
      "verified_requester": bool,          # sender/portal customer is a verified requester
                                           #   for the account that owns the charge
      "requester_customer_id": str | None, # account the sender is verified for (any), else None
      "customer": {...} | None,            # owner of the charge (else the requester's account)
      "charge": {...} | None,              # resolved from order_ref or suggested_order_id
      "order_resolution": "direct" | "suggested" | "none" | "ambiguous",
      "days_since_payment": int | None,    # whole New York days, paid_at -> today
      "existing_entitlement": {...} | None,  # any entitlement on this charge (replay)
      "intro_entitlement": {...} | None,   # "{card_fingerprint}:intro_guarantee" if it exists
      "domain_evidence": DomainEvidence dict | None,   # only for unverified email senders
    }

Charges carry `order_id` (the customer-facing order number) next to `_id` (the Stripe test
charge ID). Customers may carry `card_fingerprint`. Whether the claim names an order is derived
by rules.py from the claim itself (a digit in order_ref, or a suggestion), not from facts.
Registration ages for the domain check come from the `domain_fixtures` collection.

Entitlement ids: "{charge_id}:full" for a normal refund, "{card_fingerprint}:intro_guarantee"
for an intro-guarantee refund. Either id is the Stripe idempotency key. `entitlements.charge_id`
has a unique index, so one charge can never hold two entitlements.
"""
from typing import Literal

from pydantic import BaseModel


def recorded_cents(value: object) -> int | None:
    """Read nonnegative integer cents from a stored value, including BSON Int64."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


class Claim(BaseModel):
    """What the customer SAID. Gemini output, untrusted."""

    request_id: str
    thread_id: str
    channel: Literal["portal", "email"] = "email"
    customer_id: str | None = None  # set from the portal session; None for email
    sender_email: str | None = None  # email channel only
    order_ref: str | None = None  # as written, e.g. "my last order"
    suggested_order_id: str | None = None  # Cognee's suggestion, still unverified
    suggestion_source: str | None = None  # e.g. "reviewer note on case 17"
    remedy: Literal["refund", "intro_guarantee", "credit", "unclear"]
    amount_cents: int | None = None
    new_destination_requested: bool = False
    quote: str = ""


class DomainEvidence(BaseModel):
    """Produced by facts.py, consumed by rules.py (check 3)."""

    sender_domain: str
    closest_known_domain: str | None = None
    edit_distance: int | None = None
    registered_days_ago: int | None = None  # None = lookup failed or found nothing
    lookup_ok: bool = False


class Decision(BaseModel):
    """What the RULES decided."""

    outcome: Literal[
        "refunded", "replayed", "held", "no_cash_entitlement", "credit_offer_pending"
    ]
    reason: str  # e.g. "redirect_blocked", "promo_already_used", "eligible"
    clause_id: str | None
    policy_version: str
    amount_cents: int
    entitlement_id: str | None
    next_action: str | None
    notes: list[str] = []  # extra findings that did not change the outcome, e.g. "promo_already_used"
