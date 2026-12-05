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

import time
import uuid
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel

from app import intake, pipeline
from app.db import ensure_budget_day, get_client, get_db, merchant_day
from app.models import Claim
from app.receipts import build_receipt, judge_view


class Deps:
    """Lazily connects, so importing this module never needs credentials."""

    def __init__(self, role: str, client=None, db=None, stripe_client=None, llm=None):
        self.role, self._client, self._db = role, client, db
        self.stripe_client, self.llm = stripe_client, llm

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


def _receipt(db, case: dict):
    events = list(db.events.find({"case_id": case["_id"]}, {"_id": 0}))
    budget = db.budget_days.find_one({"_id": merchant_day()})
    return build_receipt(case, events, budget)


def _case_view(db, case: dict, redact: bool = False) -> dict:
    r = _receipt(db, case)
    return {"case": None if redact else _clean(case),
            "receipt": jsonable_encoder(judge_view(r) if redact else r.model_dump())}


def _queue_row(c: dict) -> dict:
    d = c.get("decision") or {}
    return {"case_id": c["_id"], "request_id": c.get("request_id"), "thread_id": c.get("thread_id"),
            "outcome": d.get("outcome"), "reason": d.get("reason"), "amount_cents": d.get("amount_cents"),
            "created_at": jsonable_encoder(c.get("created_at"))}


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


class ReviewIn(BaseModel):
    action: Literal["approve", "deny"]
    reviewer: str
    reason: str
    order_id: str | None = None


class FeedbackIn(BaseModel):
    reviewer: str
    text: str


def create_app(deps: Deps | None = None) -> FastAPI:
    deps = deps or Deps("app")
    api = FastAPI(title="Clawback (private API)")

    def load_case(case_id: str) -> dict:
        case = deps.db.cases.find_one({"_id": case_id})
        if not case:
            raise HTTPException(404, "case not found")
        return case

    @api.get("/health")
    def health():
        return {"ok": True}

    @api.post("/threads")
    def post_thread(body: ThreadIn):
        t0 = time.perf_counter()
        res = intake.extract(body.thread_id, body.raw_text, deps.llm)
        proposal = {"remedy": res.claim.remedy, "extraction_ok": res.extraction_ok, "error": res.error}
        case = pipeline.process_claim(deps.client, deps.db, res.claim, proposal, deps.stripe_client)
        out = _case_view(deps.db, case)
        out["decision_ms"] = round((time.perf_counter() - t0) * 1000)
        return out

    @api.post("/portal/requests")
    def post_portal(body: PortalIn):
        """A logged-in customer's request. Creates a case only; never calls Stripe itself."""
        if not deps.db.customers.find_one({"_id": body.customer_id}, {"_id": 1}):
            raise HTTPException(404, "unknown customer")
        t0 = time.perf_counter()
        claim = Claim(request_id=uuid.uuid4().hex, thread_id=f"portal-{uuid.uuid4().hex[:8]}",
                      channel="portal", customer_id=body.customer_id, order_ref=body.order_id,
                      remedy=body.remedy, quote=body.message[:300])
        case = pipeline.process_claim(deps.client, deps.db, claim, None, deps.stripe_client)
        out = _case_view(deps.db, case)
        out["decision_ms"] = round((time.perf_counter() - t0) * 1000)
        return out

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

    @api.get("/admin/queue")
    def admin_queue(limit: int = 100):
        return [_queue_row(c) for c in deps.db.cases.find().sort("created_at", -1).limit(limit)]

    @api.get("/admin/receipts/{case_id}")
    def admin_receipt(case_id: str):
        return _case_view(deps.db, load_case(case_id))

    @api.get("/budget/today")
    def budget_today():
        ensure_budget_day(deps.db, merchant_day())
        return _budget(deps.db)

    @api.post("/cases/{case_id}/reconcile")
    def reconcile_case(case_id: str):
        load_case(case_id)
        try:
            case = pipeline.reconcile_case(deps.db, case_id, deps.stripe_client)
        except pipeline.ReviewError as e:
            raise HTTPException(409, str(e))
        return _case_view(deps.db, case)

    @api.post("/cases/{case_id}/review")
    def review(case_id: str, body: ReviewIn):
        try:
            case = pipeline.review_case(deps.client, deps.db, case_id, body.action, body.reviewer,
                                        body.reason, body.order_id, deps.stripe_client)
        except KeyError:
            raise HTTPException(404, "case not found")
        except pipeline.ReviewError as e:
            raise HTTPException(409, str(e))
        return _case_view(deps.db, case)

    @api.post("/cases/{case_id}/feedback")
    def feedback(case_id: str, body: FeedbackIn):
        try:
            case = pipeline.record_feedback(deps.db, case_id, body.reviewer, body.text)
        except KeyError:
            raise HTTPException(404, "case not found")
        return _case_view(deps.db, case)

    return api


# ---------------------------------------------------------------- judge app (8080)

def create_judge_app(deps: Deps | None = None) -> FastAPI:
    """Read-only. GET routes only, and the database user cannot write even if one were added."""
    deps = deps or Deps("judge")
    api = FastAPI(title="Clawback (judge view)")

    @api.get("/health")
    def health():
        return {"ok": True}

    @api.get("/queue")
    def queue(limit: int = 100):
        return [_queue_row(c) for c in deps.db.cases.find().sort("created_at", -1).limit(limit)]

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


app = create_app()
judge_app = create_judge_app()
