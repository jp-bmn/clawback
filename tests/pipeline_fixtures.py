"""Shared fixtures for the pipeline and API tests: seeded Mongo db, scripted fake Stripe.

Needs the local replica set (MONGODB_TEST_URI); skips if unreachable.
"""
import os
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import stripe
from pymongo import MongoClient

from app import facts as facts_mod
from app import pipeline
from app.db import ensure_budget_day, ensure_schema, merchant_day
from app.models import Claim

URI = os.getenv("MONGODB_TEST_URI", "mongodb://dev:devpass@127.0.0.1:27017/?authSource=admin&replicaSet=rs0")
NOW = datetime.now(timezone.utc)


class ScriptedStripe:
    """Stands in for the stripe module. `script` lists statuses (or "lose_reply") for new refunds."""


    def __init__(self):
        self.creates, self.retrieves, self.script, self.refunds = [], [], [], {}
        self.Refund = self

    def create(self, **kw):
        self.creates.append(kw)
        key = kw["idempotency_key"]
        if key in self.refunds:  # Stripe returns the original for a repeated key
            return self.refunds[key]
        step = self.script.pop(0) if self.script else "succeeded"
        if step == "lose_reply":
            self.refunds[key] = type("R", (), {"id": f"re_{len(self.refunds) + 1}", "status": "succeeded"})()
            raise stripe.APIConnectionError("reply lost")
        r = type("R", (), {"id": f"re_{len(self.refunds) + 1}", "status": step})()
        self.refunds[key] = r
        return r

    def retrieve(self, refund_id):
        self.retrieves.append(refund_id)
        return next(r for r in self.refunds.values() if r.id == refund_id)


def days_ago(n):
    return NOW - timedelta(days=n, hours=1)


@pytest.fixture()
def env(monkeypatch):
    monkeypatch.delenv("ADMIN_TOKEN", raising=False)
    monkeypatch.delenv("ADMIN_AUTH_REQUIRED", raising=False)
    client = MongoClient(URI, serverSelectionTimeoutMS=1500)
    try:
        client.admin.command("ping")
    except Exception:
        pytest.skip("local MongoDB replica set not reachable")
    db = client[f"cb_pipe_{uuid.uuid4().hex[:8]}"]
    ensure_schema(db)
    ensure_budget_day(db, merchant_day())
    db.customers.insert_many([
        {"_id": "cus_acme", "name": "Acme Supply", "tier": "standard", "card_fingerprint": "fp_acme",
         "verified_requesters": ["ap-billing@acme-supply.com", "ap+odd.alias@sub.acme-supply.com"],
         "billing_contact": "cfo@acme-supply.com", "known_domains": ["acme-supply.com"]},
        {"_id": "cus_gold", "name": "Gold Co", "tier": "gold", "card_fingerprint": "fp_gold",
         "verified_requesters": ["pay@goldco.com"], "billing_contact": "boss@goldco.com",
         "known_domains": ["goldco.com"]},
        {"_id": "cus_dupe", "name": "Second Account", "tier": "standard", "card_fingerprint": "fp_acme",
         "verified_requesters": ["me@dupe.com"], "billing_contact": "me@dupe.com", "known_domains": ["dupe.com"]},
    ])
    def charge(cid, cust, order, cents, age):
        return {"_id": cid, "customer_id": cust, "order_id": order, "amount_cents": cents,
                "refunded_cents": 0, "disputed": False, "paid_at": days_ago(age)}
    db.charges.insert_many([
        charge("ch_1", "cus_acme", "1042", 4500, 12), charge("ch_2", "cus_acme", "1043", 4500, 12),
        charge("ch_big", "cus_acme", "1044", 25000, 5), charge("ch_old", "cus_acme", "1045", 4500, 45),
        charge("ch_gold45", "cus_gold", "2001", 38000, 45), charge("ch_dupe", "cus_dupe", "3001", 4500, 3),
    ])
    fake = ScriptedStripe()
    monkeypatch.setattr(pipeline, "load_facts", lambda d, c: facts_mod.load_facts(d, c, domain_lookup=lambda dom: None))
    yield type("Env", (), {"client": client, "db": db, "stripe": fake})
    client.drop_database(db.name)


def claim(order, sender="ap-billing@acme-supply.com", **kw):
    base = dict(request_id=uuid.uuid4().hex, thread_id=f"t-{uuid.uuid4().hex[:6]}", sender_email=sender,
                order_ref=order, remedy="refund", amount_cents=None, quote="please refund")
    base.update(kw)
    return Claim(**base)


def run(env, c):
    return pipeline.process_claim(env.client, env.db, c, None, env.stripe)


def ent_count(env):
    return env.db.entitlements.count_documents({})


def reserved(env):
    return env.db.budget_days.find_one({"_id": merchant_day()})["reserved_cents"]
