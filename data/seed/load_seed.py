#!/usr/bin/env python3
"""Load the Clawback seed data into MongoDB.

Reads the JSON files next to this script and upserts them using the
MONGODB_URI_APP connection string (the clawback_app user).

Collections written: merchants, policies, customers, charges, budget_days,
domain_fixtures, demo_threads.
Collections never touched: events, entitlements, cases.

This script does not create Stripe charges. Each charge carries a
`stripe_charge_id` placeholder; replace it in charges.json with the real
Stripe test charge ID (the charge's `_id`) before running against a database
that will call Stripe.

Usage:
    python data/seed/load_seed.py --dry-run               # validate only, no database
    python data/seed/load_seed.py --allow-placeholders    # local dev: _id = placeholder_<seed_key>
    python data/seed/load_seed.py                         # real run: refuses placeholder charge IDs

Environment:
    MONGODB_URI_APP   connection string for the clawback_app user (required unless --dry-run)
    MONGODB_DB        database name (default: clawback)
"""
import argparse
import json
import os
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

SEED_DIR = Path(__file__).resolve().parent
NY = ZoneInfo("America/New_York")
PLACEHOLDER = "REPLACE_WITH_STRIPE_TEST_CHARGE_ID"
CAP_CENTS = 100_000


def load(name):
    with open(SEED_DIR / name, encoding="utf-8") as f:
        return json.load(f)


def load_threads():
    return [json.load(open(p, encoding="utf-8")) for p in sorted((SEED_DIR / "threads").glob("*.json"))]


def ny_now():
    return datetime.now(NY)


def charge_id(c, allow_placeholders):
    cid = c["stripe_charge_id"]
    if cid == PLACEHOLDER or not cid:
        if not allow_placeholders:
            raise SystemExit(
                f"charge {c['seed_key']}: stripe_charge_id is still a placeholder. "
                "Set real Stripe test charge IDs in charges.json, or pass --allow-placeholders for local dev."
            )
        return f"placeholder_{c['seed_key']}"
    if not cid.startswith("ch_") and not cid.startswith("py_"):
        raise SystemExit(f"charge {c['seed_key']}: unexpected Stripe charge ID {cid!r}")
    return cid


def walk_cents(obj, path=""):
    """Yield every *_cents value in a nested structure."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k.endswith("_cents"):
                yield f"{path}.{k}", v
            else:
                yield from walk_cents(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            yield from walk_cents(v, f"{path}[{i}]")


def validate(merchant, policy, customers, charges, threads):
    errors = []
    for name, doc in [("merchant", merchant), ("policy", policy), ("customers", customers),
                      ("charges", charges), ("threads", threads)]:
        for path, v in walk_cents(doc, name):
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                errors.append(f"{path}: must be a non-negative integer, got {v!r}")
    cust_ids = {c["_id"] for c in customers}
    keys = [c["seed_key"] for c in charges]
    if len(keys) != len(set(keys)):
        errors.append("duplicate charge seed_key")
    orders = [c["order_id"] for c in charges]
    if len(orders) != len(set(orders)):
        errors.append("duplicate charge order_id")
    for c in charges:
        if c["customer_id"] not in cust_ids:
            errors.append(f"charge {c['seed_key']}: unknown customer {c['customer_id']}")
        if c["refunded_cents"] > c["amount_cents"]:
            errors.append(f"charge {c['seed_key']}: refunded_cents exceeds amount_cents")
    by_key = set(keys)
    thread_ids = [t["thread_id"] for t in threads]
    if len(thread_ids) != len(set(thread_ids)):
        errors.append("duplicate thread_id")
    for t in threads:
        exp = t["expected"]
        refs = [exp.get("charge_seed_key"), exp.get("suggested_charge_seed_key")]
        refs += exp.get("candidate_charge_seed_keys", [])
        refs += [exp.get("reviewer_resolution", {}).get("charge_seed_key")]
        for r in refs:
            if r is not None and r not in by_key:
                errors.append(f"thread {t['thread_id']}: unknown charge seed_key {r}")
    return errors


def build_docs(merchant, policy, customers, charges, threads, allow_placeholders):
    today = ny_now().date()
    out = {"merchants": [merchant], "policies": [], "customers": customers}

    policy_doc = dict(policy)
    policy_doc["_id"] = policy["version"]
    out["policies"].append(policy_doc)

    charge_docs = []
    for c in charges:
        paid_at = datetime.combine(today, datetime.min.time(), tzinfo=NY).replace(hour=12) \
            - timedelta(days=c["paid_days_ago"])
        charge_docs.append({
            "_id": charge_id(c, allow_placeholders),
            "seed_key": c["seed_key"],
            "order_id": c["order_id"],
            "customer_id": c["customer_id"],
            "requester_email": c["requester_email"],
            "amount_cents": c["amount_cents"],
            "refunded_cents": c["refunded_cents"],
            "disputed": c["disputed"],
            "paid_at": paid_at,
            "description": c["description"],
            "stripe_charge_id_is_placeholder": c["stripe_charge_id"] == PLACEHOLDER,
        })
    out["charges"] = charge_docs

    out["budget_days"] = [{"_id": today.isoformat(), "reserved_cents": 0, "cap_cents": CAP_CENTS}]

    out["domain_fixtures"] = [
        {"_id": t["fixtures"]["domain"], "registered_days_ago": t["fixtures"]["domain_registered_days_ago"]}
        for t in threads if "fixtures" in t
    ]
    out["demo_threads"] = [{"_id": t["thread_id"], **t} for t in threads]
    return out


def write(db, docs):
    for coll in ("merchants", "policies", "customers", "demo_threads", "domain_fixtures"):
        for d in docs[coll]:
            db[coll].replace_one({"_id": d["_id"]}, d, upsert=True)
    # Never reset money state on a re-run: only insert if missing.
    for coll in ("charges", "budget_days"):
        for d in docs[coll]:
            _id = d.pop("_id")
            db[coll].update_one({"_id": _id}, {"$setOnInsert": d}, upsert=True)
            d["_id"] = _id


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="validate and print a summary; do not connect")
    ap.add_argument("--allow-placeholders", action="store_true",
                    help="local dev: use placeholder_<seed_key> as charge _id when no Stripe ID is set")
    args = ap.parse_args()

    merchant, policy = load("merchant.json"), load("policy_v1.json")
    customers, charges, threads = load("customers.json"), load("charges.json"), load_threads()

    errors = validate(merchant, policy, customers, charges, threads)
    if errors:
        print("Seed validation failed:", *errors, sep="\n  ", file=sys.stderr)
        return 1

    docs = build_docs(merchant, policy, customers, charges, threads,
                      allow_placeholders=args.allow_placeholders or args.dry_run)
    summary = ", ".join(f"{k}={len(v)}" for k, v in docs.items())

    if args.dry_run:
        print(f"Dry run OK (no database contacted). {summary}")
        return 0

    uri = os.environ.get("MONGODB_URI_APP")
    if not uri:
        print("MONGODB_URI_APP is not set.", file=sys.stderr)
        return 1
    from pymongo import MongoClient

    db = MongoClient(uri, serverSelectionTimeoutMS=10_000)[os.environ.get("MONGODB_DB", "clawback")]
    write(db, docs)
    print(f"Seeded database {db.name!r}: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
