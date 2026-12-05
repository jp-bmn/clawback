"""Shared contract for Clawback. Owner: Jason (review any change with Joel).

Committed first: every other module imports from here. Source: docs/PRD.md, "Data model".
All money is integer cents.
"""
from typing import Literal

from pydantic import BaseModel


class Claim(BaseModel):
    """What the customer SAID. Gemini output, untrusted."""

    request_id: str
    thread_id: str
    sender_email: str
    order_ref: str | None  # as written, e.g. "my last order"
    suggested_order_id: str | None = None  # Cognee's suggestion, still unverified
    suggestion_source: str | None = None  # e.g. "reviewer note on case 17"
    remedy: Literal["refund", "credit", "unclear"]
    amount_cents: int | None
    new_destination_requested: bool
    quote: str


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
    reason: str
    clause_id: str | None
    policy_version: str
    amount_cents: int
    entitlement_id: str | None
    next_action: str | None
