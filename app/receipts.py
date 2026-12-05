"""Receipts: build what a reviewer reads from a case and its events. Owner: Joel.

Read-only. Never writes to Atlas or Stripe. A receipt never invents a Stripe result:
if no stripe_result event exists, the status is "unknown" and execution is unverified.

Expected case shape (agree with Jason; facts.py produces "facts"):
    case = {
      "_id", "request_id", "thread_id",
      "claim": Claim dict,
      "facts": {
        "verified_requester": bool,
        "customer": {"_id", "tier", "billing_contact", ...},
        "charge": {"_id", "amount_cents", "refunded_cents", "disputed", "paid_at"},
        "existing_entitlement": {...} | None,
        "domain_evidence": DomainEvidence dict | None,
      },
      "proposal": {...},      # Gemini's proposed remedy, recorded only
      "decision": Decision dict,
    }
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel

from app.models import recorded_cents

STRIPE_EVENTS = ("stripe_result", "stripe_unreachable")


class Receipt(BaseModel):
    case_id: str
    original_case_id: str | None = None
    request_id: str
    thread_id: str
    said: dict[str, Any]  # what the customer said (untrusted)
    suggested: dict[str, Any] | None  # Cognee's suggestion and source, if any
    confirmed: dict[str, Any]  # what the billing record confirms
    outcome: str
    reason: str
    clause_id: str | None
    policy_version: str
    amount_cents: int
    next_action: str | None
    budget: dict[str, int] | None
    stripe_status: str | None  # pending | succeeded | failed | unknown | None (no call)
    stripe_refund_id: str | None
    execution_verified: bool
    notes: list[str]
    timeline: list[dict[str, Any]]


def _confirmed(facts: dict) -> dict:
    charge = facts.get("charge") or {}
    customer = facts.get("customer") or {}
    amount = recorded_cents(charge.get("amount_cents"))
    refunded = recorded_cents(charge.get("refunded_cents"))
    remaining = None
    if amount is not None and refunded is not None and refunded <= amount:
        remaining = amount - refunded
    disputed = charge.get("disputed")
    out = {
        "verified_requester": facts.get("verified_requester"),
        "customer_id": customer.get("_id"),
        "tier": customer.get("tier"),
        "billing_contact": customer.get("billing_contact"),  # stripped in judge view
        "order_id": charge.get("order_id"),
        "charge_id": charge.get("_id"),
        "charge_amount_cents": amount,
        "refunded_cents": refunded,
        "remaining_cents": remaining,
        "paid_at": charge.get("paid_at"),
        "disputed": disputed if isinstance(disputed, bool) else None,
    }
    if facts.get("domain_evidence"):
        out["domain_evidence"] = facts["domain_evidence"]
    return out


def build_receipt(case: dict, events: list[dict], budget_day: dict | None = None,
                  *, processor_events: list[dict] | None = None) -> Receipt:
    claim = case.get("claim") or {}
    decision = case.get("decision") or {}
    events = sorted(events, key=lambda e: str(e.get("at", "")))

    stripe_events = [e for e in events if e.get("type") in STRIPE_EVENTS]
    if processor_events:
        stripe_events = processor_events
    status, refund_id, verified = None, None, False
    if stripe_events:
        last = stripe_events[-1]
        if last["type"] == "stripe_result":
            p = last.get("payload") or {}
            status, refund_id = p.get("status", "unknown"), p.get("refund_id")
            verified = status in ("pending", "succeeded", "failed")
        else:
            status = "unknown"
    elif decision.get("outcome") == "refunded":
        status = "unknown"  # decided to refund but no Stripe result recorded: never invent one

    if stripe_events and not refund_id:
        refund_id = next((e["payload"]["refund_id"] for e in reversed(stripe_events)
                          if (e.get("payload") or {}).get("refund_id")), None)

    if decision.get("outcome") == "replayed":
        ent = (case.get("facts") or {}).get("existing_entitlement") or {}
        status = status or ent.get("status")
        refund_id = refund_id or ent.get("stripe_refund_id")
        verified = status in ("pending", "succeeded", "failed")
    if status is not None and not verified:
        status = "unknown"
    if decision.get("outcome") == "replayed" and status is None:
        status = "unknown"

    # Money events snapshot their own budget update inside the transaction.
    for entry in reversed(events):
        snapshot = (entry.get("payload") or {}).get("budget")
        if snapshot and entry.get("type") in ("reserved", "budget_released"):
            budget_day = snapshot
            break
    else:
        budget_day = (case.get("facts") or {}).get("decision_budget") or budget_day
    budget = None
    if budget_day:
        reserved = int(budget_day.get("reserved_cents", 0))
        cap = int(budget_day.get("cap_cents", 100_000))
        budget = {"reserved_cents": reserved, "cap_cents": cap, "remaining_cents": cap - reserved}

    suggested = None
    if claim.get("suggested_order_id"):
        suggested = {"order_id": claim["suggested_order_id"], "source": claim.get("suggestion_source")}

    return Receipt(
        case_id=str(case.get("_id", "")),
        request_id=claim.get("request_id", case.get("request_id", "")),
        thread_id=claim.get("thread_id", case.get("thread_id", "")),
        said={
            "sender_email": claim.get("sender_email"),
            "order_ref": claim.get("order_ref"),
            "remedy": claim.get("remedy"),
            "amount_cents": claim.get("amount_cents"),
            "new_destination_requested": claim.get("new_destination_requested"),
            "quote": claim.get("quote"),
        },
        suggested=suggested,
        confirmed=_confirmed(case.get("facts") or {}),
        outcome=decision.get("outcome", "held"),
        reason=decision.get("reason", "no decision recorded"),
        clause_id=decision.get("clause_id"),
        policy_version=decision.get("policy_version", ""),
        amount_cents=int(decision.get("amount_cents", 0)),
        next_action=decision.get("next_action"),
        budget=budget,
        stripe_status=status,
        stripe_refund_id=refund_id,
        execution_verified=verified,
        notes=decision.get("notes") or [],
        timeline=[{"type": e.get("type"), "at": str(e.get("at", ""))} for e in events],
    )


def _mask_email(email: str | None) -> str | None:
    if not email or "@" not in email:
        return email
    local, domain = email.split("@", 1)
    return f"{local[:1]}***@{domain}"


def judge_view(r: Receipt) -> dict:
    """Redacted, read-only view for port 8080. Hides the billing contact and the sender's
    full address; keeps the domain so impersonation evidence still makes sense."""
    d = r.model_dump()
    d["confirmed"] = {k: v for k, v in d["confirmed"].items() if k != "billing_contact"}
    d["said"]["sender_email"] = _mask_email(d["said"].get("sender_email"))
    return d
