"""FastAPI routes. Owner: Jason (only Jason edits this file).

Two apps, two processes:
  app        port 8000, private: portal, admin, intake, review, feedback, reconcile. Uses the
             `clawback_app` database user. Never shared.
  judge_app  port 8080, the only shared port: redacted receipts, queue, budget. Uses the
             read-only `clawback_judge` database user, and has no write route.

Run:  uvicorn app.main:app --port 8000      uvicorn app.main:judge_app --port 8080
See docs/PRD.md, "API".
"""
from __future__ import annotations

import hmac
import logging
import os
import time
import uuid
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StrictInt

from app.settings import PRIVATE_API_SETTINGS, load_settings
from app.db import ensure_budget_day, get_client, get_db, merchant_day
from app.models import Claim
from app.receipts import STRIPE_EVENTS, build_receipt, judge_view, processor_state


class Deps:
    """Lazily connects, so importing this module never needs credentials."""

    def __init__(self, role: str, client=None, db=None, stripe_client=None, llm=None,
                 admin_token: str | None = None, admin_auth_required: bool | None = None):
        self.role, self._client, self._db = role, client, db
        self.stripe_client, self.llm = stripe_client, llm
        self.admin_token = (admin_token if admin_token is not None else os.environ.get("ADMIN_TOKEN", "")).strip()
        self.admin_auth_required = (admin_auth_required if admin_auth_required is not None
                                    else os.environ.get("ADMIN_AUTH_REQUIRED", "") == "1")

    @property
    def client(self):
        if self._client is None:
            self._client = get_client(self.role)
        return self._client

    @property
    def db(self):
        if self._db is None:
            self._db = get_db(self.client)
        return self._db


def _clean(doc: dict | None):
    if doc is None:
        return None
    return jsonable_encoder({k: v for k, v in doc.items() if k != "_id" or isinstance(v, str)})


def _with_billing_contact(db, case: dict) -> dict:
    """Admin only: cases don't store the billing contact (the judge database user can read
    `cases`), so look it up from `customers` for the receipt a reviewer needs."""
    cust_id = ((case.get("facts") or {}).get("customer") or {}).get("_id")
    cust = db.customers.find_one({"_id": cust_id}, {"billing_contact": 1}) if cust_id else None
    if not cust or not cust.get("billing_contact"):
        return case
    facts = {**case["facts"], "customer": {**case["facts"]["customer"], "billing_contact": cust["billing_contact"]}}
    return {**case, "facts": facts}


def _replay_entitlement_id(case):
    existing = (case.get("facts") or {}).get("existing_entitlement") or {}
    return (case.get("decision") or {}).get("entitlement_id") or existing.get("_id")


def _receipt(db, case: dict, admin: bool = False):
    events = list(db.events.find({"case_id": case["_id"]}, {"_id": 0}))
    decision = case.get("decision") or {}
    processor_events = None
    original_case_id = None
    if decision.get("outcome") == "replayed":
        existing = (case.get("facts") or {}).get("existing_entitlement") or {}
        original_case_id = existing.get("case_id")
        entitlement_id = _replay_entitlement_id(case)
        if entitlement_id:
            processor_events = list(db.events.find({
                "entitlement_id": entitlement_id,
                "type": {"$in": ["stripe_result", "stripe_unreachable"]},
            }).sort([("at", 1), ("_id", 1)]))
            if not original_case_id:
                # Older case snapshots may omit the entitlement's originating case.
                reservation = db.events.find_one(
                    {"entitlement_id": entitlement_id, "type": "reserved"}, {"case_id": 1})
                original_case_id = (reservation or {}).get("case_id")
    receipt = build_receipt(_with_billing_contact(db, case) if admin else case, events,
                            processor_events=processor_events)
    receipt.original_case_id = original_case_id
    return receipt


def _case_view(db, case: dict, redact: bool = False, admin: bool = False) -> dict:
    r = _receipt(db, case, admin=admin)
    return {"case": None if redact else _clean(case),
            "receipt": jsonable_encoder(judge_view(r) if redact else r.model_dump())}


def _stripe_statuses(db, cases: list[dict]) -> dict[str, str | None]:
    # A replay has no Stripe attempts of its own. Read its original operation in the same batch.
    replay_ids = {c["_id"]: _replay_entitlement_id(c) for c in cases
                  if (c.get("decision") or {}).get("outcome") == "replayed"}
    entitlements = {key for key in replay_ids.values() if key}
    query = {"type": {"$in": STRIPE_EVENTS},
             "$or": [{"case_id": {"$in": [c["_id"] for c in cases]}},
                     {"entitlement_id": {"$in": list(entitlements)}}]}
    by_case, by_entitlement = {}, {}
    for entry in db.events.find(query):
        by_case.setdefault(entry["case_id"], []).append(entry)
        by_entitlement.setdefault(entry.get("entitlement_id"), []).append(entry)
    statuses = {}
    for case in cases:
        events = by_case.get(case["_id"], [])
        if replay_ids.get(case["_id"]):
            events = by_entitlement.get(replay_ids[case["_id"]], events)
        statuses[case["_id"]] = processor_state(case, events)[0]
    return statuses


def _queue(db, limit):
    fields = {"request_id": 1, "thread_id": 1, "decision": 1, "created_at": 1,
              "review.action": 1, "facts.existing_entitlement": 1}
    cases = db.cases.find({}, fields).sort("created_at", -1).limit(max(1, min(limit, 500)))
    return _queue_rows(db, list(cases))


def _queue_rows(db, cases: list[dict]) -> list[dict]:
    """`outcome` is the rules' decision. `stripe_status` says what Stripe actually reported, so a
    refund that failed or is unverified is not shown as simply \"refunded\"."""
    statuses = _stripe_statuses(db, cases)
    rows = []
    for c in cases:
        d = c.get("decision") or {}
        status = statuses.get(c["_id"])
        rows.append({"case_id": c["_id"], "request_id": c.get("request_id"), "thread_id": c.get("thread_id"),
                     "outcome": d.get("outcome"), "reason": d.get("reason"), "amount_cents": d.get("amount_cents"),
                     "review_action": (c.get("review") or {}).get("action"),
                     "stripe_status": status, "created_at": jsonable_encoder(c.get("created_at"))})
    return rows


def _portal_view(db, case: dict) -> dict:
    """What a customer may see about their own request: the result, never the billing record."""
    r = _receipt(db, case)
    return {"case_id": r.case_id, "outcome": r.outcome, "reason": r.reason, "clause_id": r.clause_id,
            "amount_cents": r.amount_cents, "next_action": r.next_action,
            "stripe_status": r.stripe_status, "stripe_refund_id": r.stripe_refund_id,
            "execution_verified": r.execution_verified}


def _budget(db) -> dict:
    day = merchant_day()
    b = db.budget_days.find_one({"_id": day}) or {"reserved_cents": 0, "cap_cents": 100_000}
    return {"day": day, "reserved_cents": b["reserved_cents"], "cap_cents": b["cap_cents"],
            "remaining_cents": b["cap_cents"] - b["reserved_cents"]}


# ---------------------------------------------------------------- private app (8000)

class ThreadIn(BaseModel):
    thread_id: str
    raw_text: str


class PortalIn(BaseModel):
    customer_id: str
    order_id: str
    remedy: Literal["refund", "intro_guarantee", "credit"] = "refund"
    message: str = ""
    amount_cents: StrictInt | None = Field(default=None, ge=0)


class ReviewIn(BaseModel):
    action: Literal["approve", "deny"]
    reviewer: str
    reason: str
    order_id: str | None = None


class FeedbackIn(BaseModel):
    reviewer: str
    text: str


def create_app(deps: Deps | None = None) -> FastAPI:
    if deps is None:
        load_settings(*PRIVATE_API_SETTINGS)
        deps = Deps("app")
    from app import intake, pipeline

    api = FastAPI(title="Clawback (private API)")

    def require_admin(authorization: str | None = Header(None), x_admin_token: str | None = Header(None)):
        """Guards every private write/read route. With no ADMIN_TOKEN the routes stay open (local dev)
        unless ADMIN_AUTH_REQUIRED=1, in which case they fail closed."""
        if not deps.admin_token:
            if deps.admin_auth_required:
                raise HTTPException(503, "admin auth is required but ADMIN_TOKEN is not set")
            return
        supplied = x_admin_token or ""
        if authorization and authorization[:7].lower() == "bearer ":
            supplied = authorization[7:].strip()
        if not hmac.compare_digest(supplied.encode(), deps.admin_token.encode()):
            raise HTTPException(401, "admin token required", headers={"WWW-Authenticate": "Bearer"})

    admin = [Depends(require_admin)]
    if not deps.admin_token:
        logging.getLogger("clawback").warning(
            "ADMIN_TOKEN is not set: private routes are unauthenticated. Keep port 8000 private.")

    def load_case(case_id: str) -> dict:
        case = deps.db.cases.find_one({"_id": case_id})
        if not case:
            raise HTTPException(404, "case not found")
        return case

    @api.get("/health")
    def health():
        return {"ok": True, "admin_auth": bool(deps.admin_token)}

    @api.post("/threads", dependencies=admin)
    def post_thread(body: ThreadIn):
        t0 = time.perf_counter()
        res = intake.extract(body.thread_id, body.raw_text, deps.llm)
        proposal = {"remedy": res.claim.remedy, "extraction_ok": res.extraction_ok, "error": res.error}
        case = pipeline.process_claim(deps.client, deps.db, res.claim, proposal, deps.stripe_client, t0)
        out = _case_view(deps.db, case, admin=True)
        out["decision_ms"] = case["decision_ms"]
        return out

    @api.post("/portal/requests")
    def post_portal(body: PortalIn):
        """A logged-in customer's request. Creates a case only; never calls Stripe itself."""
        if not deps.db.customers.find_one({"_id": body.customer_id}, {"_id": 1}):
            raise HTTPException(404, "unknown customer")
        t0 = time.perf_counter()
        thread_id = f"portal-{uuid.uuid4().hex[:8]}"
        remedy, redirect, quote = body.remedy, False, ""
        amount = body.amount_cents
        if body.message.strip():
            # The session and form identify the account, order and remedy. Interpret
            # free text for payout changes and any stated amount; hold on an outage.
            result = intake.extract(thread_id, body.message, deps.llm)
            redirect = result.claim.new_destination_requested
            if amount is None:
                amount = result.claim.amount_cents
            elif result.claim.amount_cents is not None and result.claim.amount_cents != amount:
                remedy = "unclear"
            quote = result.redacted_text[:300]
            if not result.extraction_ok and not redirect:
                remedy = "unclear"
        claim = Claim(request_id=uuid.uuid4().hex, thread_id=thread_id,
                      channel="portal", customer_id=body.customer_id, order_ref=body.order_id,
                      remedy=remedy, amount_cents=amount, new_destination_requested=redirect, quote=quote)
        case = pipeline.process_claim(deps.client, deps.db, claim, None, deps.stripe_client, t0)
        return {"receipt": _portal_view(deps.db, case), "decision_ms": case["decision_ms"]}

    @api.get("/portal/customers")
    def portal_customers():
        return [{"customer_id": c["_id"], "name": c.get("name", c["_id"])} for c in deps.db.customers.find()]

    @api.get("/portal/customers/{customer_id}/orders")
    def portal_orders(customer_id: str):
        return [{"order_id": c.get("order_id", c["_id"]), "amount_cents": c["amount_cents"],
                 "paid_at": jsonable_encoder(c.get("paid_at"))}
                for c in deps.db.charges.find({"customer_id": customer_id})]

    @api.get("/portal/customers/{customer_id}/requests")
    def portal_requests(customer_id: str):
        """Customer-facing status only: no billing contact, no internal facts."""
        rows = deps.db.cases.find({"claim.customer_id": customer_id}).sort("created_at", -1)
        return [{"case_id": c["_id"], "order_id": c["claim"].get("order_ref"),
                 "outcome": (c.get("decision") or {}).get("outcome"),
                 "reason": (c.get("decision") or {}).get("reason")} for c in rows]

    @api.get("/admin/queue", dependencies=admin)
    def admin_queue(limit: int = 100):
        return _queue(deps.db, limit)

    @api.get("/admin/receipts/{case_id}", dependencies=admin)
    def admin_receipt(case_id: str):
        return _case_view(deps.db, load_case(case_id), admin=True)

    @api.get("/budget/today", dependencies=admin)
    def budget_today():
        ensure_budget_day(deps.db, merchant_day())
        return _budget(deps.db)

    @api.get("/admin/results", dependencies=admin)
    def admin_results():
        """Observed case counts, stored Stripe statuses and decision times (release gate)."""
        return pipeline.results(deps.db)

    @api.post("/cases/{case_id}/reconcile", dependencies=admin)
    def reconcile_case(case_id: str):
        load_case(case_id)
        try:
            case = pipeline.reconcile_case(deps.db, case_id, deps.stripe_client)
        except pipeline.ReviewError as e:
            raise HTTPException(409, str(e))
        return _case_view(deps.db, case, admin=True)

    @api.post("/cases/{case_id}/review", dependencies=admin)
    def review(case_id: str, body: ReviewIn):
        try:
            case = pipeline.review_case(deps.client, deps.db, case_id, body.action, body.reviewer,
                                        body.reason, body.order_id, deps.stripe_client)
        except KeyError:
            raise HTTPException(404, "case not found")
        except pipeline.ReviewError as e:
            raise HTTPException(409, str(e))
        return _case_view(deps.db, case, admin=True)

    @api.post("/cases/{case_id}/feedback", dependencies=admin)
    def feedback(case_id: str, body: FeedbackIn):
        try:
            case = pipeline.record_feedback(deps.db, case_id, body.reviewer, body.text)
        except KeyError:
            raise HTTPException(404, "case not found")
        return _case_view(deps.db, case, admin=True)

    return api


# ---------------------------------------------------------------- judge app (8080)

def create_judge_app(deps: Deps | None = None) -> FastAPI:
    """Read-only. GET routes only, and the database user cannot write even if one were added."""
    if deps is None:
        load_settings("MONGODB_URI_JUDGE", "MONGODB_DB")
        deps = Deps("judge")
    api = FastAPI(title="Clawback (judge view)")

    @api.get("/health")
    def health():
        return {"ok": True}

    @api.get("/queue")
    def queue(limit: int = 100):
        return _queue(deps.db, limit)

    @api.get("/receipts/{case_id}")
    def receipt(case_id: str):
        case = deps.db.cases.find_one({"_id": case_id})
        if not case:
            raise HTTPException(404, "case not found")
        return _case_view(deps.db, case, redact=True)["receipt"]

    @api.get("/budget/today")
    def budget_today():
        return _budget(deps.db)

    return api


def __getattr__(name):
    # Uvicorn imports one ASGI target. Initialize only that service's configuration.
    if name not in ("app", "judge_app"):
        raise AttributeError(name)
    application = create_app() if name == "app" else create_judge_app()
    globals()[name] = application
    return application
