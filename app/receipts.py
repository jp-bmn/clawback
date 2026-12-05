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
    review_action: str | None = None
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


def processor_state(case: dict, events: list[dict]) -> tuple[str | None, str | None]:
    """Project accepted observations. A definitive result also wins in legacy logs."""
    def order(entry):
        return entry.get("processor_revision", -1), str(entry.get("at", "")), str(entry.get("_id", ""))

    status = refund_id = None
    for entry in sorted((e for e in events if e.get("type") in STRIPE_EVENTS), key=order):
        payload = entry.get("payload") or {}
        if payload.get("accepted") is False:
            continue
        refund_id = payload.get("refund_id") or refund_id
        status = payload.get("status", "unknown") if entry["type"] == "stripe_result" else "unknown"
        if status in ("failed", "succeeded"):
            break
    outcome = (case.get("decision") or {}).get("outcome")
    if outcome == "replayed":
        existing = (case.get("facts") or {}).get("existing_entitlement") or {}
        status = status or existing.get("status")
        refund_id = refund_id or existing.get("stripe_refund_id")
    if status not in ("failed", "succeeded", "pending") and (status is not None or outcome in ("refunded", "replayed")):
        status = "unknown"
    return status, refund_id


def build_receipt(case: dict, events: list[dict], budget_day: dict | None = None,
                  *, processor_events: list[dict] | None = None) -> Receipt:
    claim = case.get("claim") or {}
    decision = case.get("decision") or {}
    events = sorted(events, key=lambda e: str(e.get("at", "")))

    status, refund_id = processor_state(case, processor_events or events)
    verified = status in ("pending", "succeeded", "failed")
    review_action = (case.get("review") or {}).get("action")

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
        next_action=("Reviewer denied the request. Review is closed." if review_action == "deny"
                     else decision.get("next_action")),
        review_action=review_action,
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
