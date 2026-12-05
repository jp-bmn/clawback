#!/usr/bin/env python3
"""Load the Clawback seed data into MongoDB.

Reads the JSON files next to this script and upserts them into the database named by
MONGODB_DB (default: clawback) using MONGODB_URI_APP (the clawback_app user).

Written: merchants, policies, customers, charges, domain_fixtures, demo_threads, budget_days.
Never written: events, entitlements, cases. Safe to run twice: documents are upserted, each
charge's paid_at is recomputed from days_ago (New York time), and refunded_cents and today's
reserved_cents are only set on first insert so a re-run never resets money state.

Charge _ids are PLACEHOLDER_<order_id> until Jason replaces them with real Stripe test
charge IDs. data/seed/expected.json holds answer keys for tests and demos; it is never loaded.

Usage:
    python data/seed/load.py --dry-run   # print what would be written; no database needed
    python data/seed/load.py
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SEED_DIR = Path(__file__).resolve().parent
NY = ZoneInfo(os.environ.get("MERCHANT_TZ", "America/New_York"))
CAP_CENTS = 100_000


def read(name):
    return json.loads((SEED_DIR / name).read_text(encoding="utf-8"))


def read_threads():
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((SEED_DIR / "threads").glob("*.json"))]


def walk_cents(obj, path=""):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.endswith("_cents"):
                yield f"{path}.{k}", v
            else:
                yield from walk_cents(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_cents(v, f"{path}[{i}]")


def validate(merchant, policy, customers, charges, threads, domain_fixtures):
    errors = []
    for name, doc in [("merchant", merchant), ("policy", policy), ("customers", customers), ("charges", charges)]:
        for path, v in walk_cents(doc, name):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                errors.append(f"{path}: must be a non-negative integer, got {v!r}")
    cust_ids = {c["_id"] for c in customers}
    for field in ("_id", "order_id"):
        vals = [c[field] for c in charges]
        if len(vals) != len(set(vals)):
            errors.append(f"duplicate charge {field}")
    for c in charges:
        if c["customer_id"] not in cust_ids:
            errors.append(f"charge {c['order_id']}: unknown customer {c['customer_id']}")
        if c["refunded_cents"] > c["amount_cents"]:
            errors.append(f"charge {c['order_id']}: refunded_cents exceeds amount_cents")
        if not isinstance(c["days_ago"], int) or c["days_ago"] < 0:
            errors.append(f"charge {c['order_id']}: days_ago must be a non-negative integer")
    ids = [t["thread_id"] for t in threads]
    if len(ids) != len(set(ids)):
        errors.append("duplicate thread_id")
    for t in threads:
        if set(t) != {"thread_id", "case", "raw_text"} or not t["raw_text"].startswith("From:"):
            errors.append(f"thread {t.get('thread_id')}: must be {{thread_id, case, raw_text}} starting with 'From:'")
    for dom, fx in domain_fixtures.items():
        if not isinstance(fx.get("registered_days_ago"), int):
            errors.append(f"domain_fixtures[{dom}].registered_days_ago must be an integer")
    return errors


def build(merchant, policy, customers, charges, threads, domain_fixtures):
    today = datetime.now(NY).date()
    charge_docs = []
    for c in charges:
        d = {k: v for k, v in c.items() if k not in ("days_ago", "paid_at")}
        d["days_ago"] = c["days_ago"]
        d["paid_at"] = (today - timedelta(days=c["days_ago"])).isoformat()
        charge_docs.append(d)
    return {
        "merchants": [merchant],
        "policies": [{"_id": policy["version"], **policy}],
        "customers": customers,
        "charges": charge_docs,
        "domain_fixtures": [{"_id": dom, **fx} for dom, fx in domain_fixtures.items()],
        "demo_threads": [{"_id": t["thread_id"], **t} for t in threads],
        "budget_days": [{"_id": today.isoformat(), "reserved_cents": 0, "cap_cents": CAP_CENTS}],
    }


class ChargeIdentityConflict(ValueError):
    pass


def check_charge_ids(db, expected_by_order):
    for charge in db.charges.find({"order_id": {"$in": list(expected_by_order)}}, {"order_id": 1}):
        order = charge["order_id"]
        if charge["_id"] != expected_by_order[order]:
            raise ChargeIdentityConflict(
                f"{order} already exists with a different charge ID. "
                "Use a fresh workshop database to preserve the existing ledger."
            )


def write(db, docs):
    check_charge_ids(db, {c["order_id"]: c["_id"] for c in docs["charges"]})
    for coll in ("merchants", "policies", "customers", "domain_fixtures", "demo_threads"):
        for d in docs[coll]:
            db[coll].replace_one({"_id": d["_id"]}, d, upsert=True)
    for d in docs["charges"]:
        fields = {k: v for k, v in d.items() if k not in ("_id", "refunded_cents")}
        db.charges.update_one({"_id": d["_id"]}, {"$set": fields, "$setOnInsert": {"refunded_cents": d["refunded_cents"]}}, upsert=True)
    for d in docs["budget_days"]:
        fields = {k: v for k, v in d.items() if k not in ("_id", "reserved_cents")}
        db.budget_days.update_one({"_id": d["_id"]}, {"$set": fields, "$setOnInsert": {"reserved_cents": d["reserved_cents"]}}, upsert=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="print what would be written; do not connect")
    args = ap.parse_args()

    merchant, policy = read("merchant.json"), read("policy_v1.json")
    customers, charges = read("customers.json"), read("charges.json")
    threads, domain_fixtures = read_threads(), read("domain_fixtures.json")

    errors = validate(merchant, policy, customers, charges, threads, domain_fixtures)
    if errors:
        print("Seed validation failed:", *errors, sep="\n  ", file=sys.stderr)
        return 1
    docs = build(merchant, policy, customers, charges, threads, domain_fixtures)
    db_name = os.environ.get("MONGODB_DB", "clawback")

    if args.dry_run:
        print(f"Dry run (no database contacted). Would write to database {db_name!r}:")
        for coll, items in docs.items():
            ids = ", ".join(str(d["_id"]) for d in items[:4]) + (", ..." if len(items) > 4 else "")
            print(f"  {coll}: {len(items)} document(s) [{ids}]")
        print("  never written: events, entitlements, cases")
        return 0

    uri = os.environ.get("MONGODB_URI_APP")
    if not uri:
        print("MONGODB_URI_APP is not set.", file=sys.stderr)
        return 1
    from pymongo import MongoClient

    db = MongoClient(uri, serverSelectionTimeoutMS=10_000)[db_name]
    try:
        write(db, docs)
    except ChargeIdentityConflict as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(f"Seeded database {db_name!r}: " + ", ".join(f"{k}={len(v)}" for k, v in docs.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
