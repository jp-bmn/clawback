"""Setup check: are the sponsor tools usable? Run it in the first 20 minutes. Owner: Jason.

    python -m app.setup_check [--stripe-refund-charge ch_xxx] [--amount-cents N]

Prints PASS / FAIL / SKIP per check with a one-line reason; exits 1 if any check FAILs
(SKIP is not a failure), so a blocked setup switches to its fallback early. Every check is
independent and exception-safe, leaves no data behind, and never prints secrets.
Env: MONGODB_URI_APP, MONGODB_DB, MONGODB_URI_JUDGE (optional), STRIPE_SECRET_KEY (optional).
"""
import argparse
import os
import re
import sys
import time
import uuid
from importlib import metadata

from pymongo.errors import OperationFailure

from app.db import JUDGE_READ_COLLECTIONS, get_client, get_db
from app.execute import KNOWN, _field

PASS, FAIL, SKIP = "PASS", "FAIL", "SKIP"
SCRATCH = "_setup_check"
MARK = "__setup_check__"
FLEX = "Flex clusters do not support change streams; use a free (M0) or dedicated cluster"
ENV_VARS = ["GEMINI_API_KEY", "LLM_API_KEY", "MONGODB_URI_APP", "MONGODB_URI_JUDGE", "STRIPE_SECRET_KEY",
            "ADMIN_TOKEN"]  # ADMIN_TOKEN unset leaves port 8000 unauthenticated: keep it private
# One float-amount document per validated collection; otherwise valid, so only the float can reject it.
FLOAT_DOCS = {
    "entitlements": {"_id": MARK, "charge_id": "ch_x", "case_id": "c", "amount_cents": 45.5,
                     "day": "2000-01-01", "status": "authorized"},
    "budget_days": {"_id": MARK, "reserved_cents": 45.5, "cap_cents": 100},
    "charges": {"_id": MARK, "customer_id": "cus_x", "amount_cents": 45.5, "refunded_cents": 0},
}


def _clean(text) -> str:
    """One line, no credentials (user:password@ in any URI is masked)."""
    return re.sub(r"(\w+://)[^/\s@]*@", r"\1***@", " ".join(str(text).split()))[:240]


def _err(e) -> str:
    return f"{type(e).__name__}: {_clean(e)}"


def mongo_reachable(client):
    hello = client.admin.command("hello")
    if hello.get("setName"):
        return PASS, f"replica set {hello['setName']} (transactions and change streams available)"
    if hello.get("msg") == "isdbgrid":
        return PASS, "sharded cluster (mongos)"
    return FAIL, "standalone server, not a replica set: transactions and change streams need one"


def transaction_commits(client, db):
    doc_id = f"{MARK}{uuid.uuid4().hex}"
    coll = db[SCRATCH]
    try:
        with client.start_session() as session:
            session.with_transaction(lambda s: coll.insert_one({"_id": doc_id}, session=s))
        committed = coll.find_one({"_id": doc_id}) is not None
    finally:
        coll.delete_one({"_id": doc_id})
    return (PASS, "transaction on _setup_check committed") if committed else (FAIL, "transaction returned but nothing was committed")


def change_stream_opens(db):
    try:
        with db.entitlements.watch(max_await_time_ms=500) as stream:
            stream.try_next()
    except Exception as e:
        return FAIL, f"{_err(e)}. {FLEX}"
    return PASS, "change stream on entitlements opened and polled"


def _unauthorized(exc):
    if exc.code == 13:
        return True
    details = exc.details or {}
    return (exc.code == 8000 and details.get("codeName") == "AtlasError"
            and details.get("errmsg", "").startswith("user is not allowed to do action ["))


def validators_present(client, db):
    problems, notes = [], []
    try:
        for name in FLOAT_DOCS:
            opts = next(iter(db.list_collections(filter={"name": name})), {}).get("options", {})
            if "$jsonSchema" not in opts.get("validator", {}):
                problems.append(f"{name} has no $jsonSchema validator (run python -m app.db)")
    except OperationFailure as e:
        if not _unauthorized(e):
            raise
        notes.append("validator options not readable by this user, checked by writes only")
    for name, doc in FLOAT_DOCS.items():
        with client.start_session() as session:
            session.start_transaction()
            try:
                db[name].insert_one(dict(doc), session=session)
                problems.append(f"{name} accepted a float amount (45.5)")
            except OperationFailure as e:
                if e.code != 121:
                    problems.append(f"{name} write failed for another reason: {_err(e)}")
            finally:
                if session.in_transaction:
                    session.abort_transaction()
    if problems:
        return FAIL, "; ".join(problems)
    return PASS, "entitlements, budget_days, charges reject a float amount (45.5)" + "".join(f" ({n})" for n in notes)


def app_cannot_edit_events(db):
    attempts = {"update": lambda: db.events.update_one({"_id": "__nonexistent__"}, {"$set": {"x": 1}}),
                "delete": lambda: db.events.delete_one({"_id": "__nonexistent__"})}
    for verb, attempt in attempts.items():
        try:
            attempt()
        except OperationFailure as e:
            if not _unauthorized(e):
                return FAIL, f"events {verb} failed with code {e.code}, expected an authorization denial: {_clean(e)}"
        else:
            return FAIL, "connected as a user that can edit events; use clawback_app"
    return PASS, "events update and delete are unauthorized (append-only)"


def judge_is_read_only(judge_client, db, wait_s=10.0):
    jdb = judge_client[db.name]

    def refused(fn):
        try:
            fn()
        except OperationFailure as exc:
            if not _unauthorized(exc):  # only Unauthorized proves the role refused access
                raise
            return True
        return False

    def problems():
        found = [f"cannot read {c}" for c in JUDGE_READ_COLLECTIONS if refused(lambda c=c: jdb[c].find_one())]
        probe_id = f"{MARK}{uuid.uuid4().hex}"
        with judge_client.start_session() as session:
            session.start_transaction()
            if not refused(lambda: jdb.cases.insert_one({"_id": probe_id}, session=session)):
                found.append("can insert into cases")
            # Closing the session aborts the probe, even when the judge can write.
        found += [f"can read {c}" for c in ("entitlements", "customers") if not refused(lambda c=c: jdb[c].find_one())]
        return found

    deadline = time.monotonic() + wait_s
    found = problems()
    while found and time.monotonic() < deadline:
        time.sleep(1)  # Atlas custom-role changes can take up to 30 s to apply
        found = problems()
    if found:
        return FAIL, "; ".join(found) + " (Atlas custom-role propagation can take up to 30 s; re-run)"
    return PASS, "judge reads cases/events/budget_days, cannot write, cannot read entitlements/customers"


def stripe_key_mode(key):
    if not key:
        return SKIP, "STRIPE_SECRET_KEY not set"
    if key.startswith(("sk_live_", "rk_live_")):
        return FAIL, "LIVE Stripe key; never use it, switch to an sk_test_ key"
    if not key.startswith(("sk_test_", "rk_test_")):
        return FAIL, "STRIPE_SECRET_KEY is not an sk_test_/rk_test_ key"
    try:
        from stripe import APIConnectionError  # noqa: F401
    except ImportError:
        from stripe.error import APIConnectionError  # noqa: F401
    return PASS, f"test-mode key; stripe-python {metadata.version('stripe')}"


def stripe_test_refund(stripe_client, key, charge, amount_cents):
    if not charge:
        return SKIP, "pass --stripe-refund-charge ch_... to create one real test refund"
    if not key:
        return FAIL, "STRIPE_SECRET_KEY not set"
    if not key.startswith(("sk_test_", "rk_test_")):
        return SKIP, "refusing to call Stripe: not a test-mode key"
    if isinstance(amount_cents, bool) or not isinstance(amount_cents, int) or amount_cents <= 0:
        return FAIL, "amount must be a positive integer number of cents"
    if stripe_client is None:
        from app.execute import _default_stripe
        stripe_client = _default_stripe()
    refund = stripe_client.Refund.create(charge=charge, amount=amount_cents, idempotency_key=f"setupcheck:{charge}")
    raw = _field(refund, "status")
    status = raw if raw in (*KNOWN, "canceled", "requires_action") else "unknown"
    result = PASS if status == "succeeded" else FAIL
    return result, f"refund {_field(refund, 'id')} status={status}" + ("" if status == raw else f" (Stripe said {raw!r})")


def env_presence(name, env):
    return (PASS, "set") if env.get(name) else (SKIP, "not set")


def run_checks(client=None, db=None, judge_client=None, stripe_client=None, env=None,
               refund_charge=None, amount_cents=100, judge_wait_s=10.0):
    """Run every check; returns [(name, status, detail)]. Injected objects replace the real ones."""
    env = os.environ if env is None else env
    rows, opened = [], []

    def run(name, fn, *args):
        try:
            status, detail = fn(*args)
        except Exception as e:
            status, detail = FAIL, _err(e)
        rows.append((name, status, detail))
        return status

    def connect():
        nonlocal client, db, reached
        if client is None:
            client = get_client("app")
            opened.append(client)
        db = db if db is not None else get_db(client)
        result = mongo_reachable(client)
        reached = True
        return result

    reached = False
    try:
        run("mongo_reachable", connect)
        if not reached:  # no connection: skip, instead of waiting for a server-selection timeout per check
            deps = ["transaction_commits", "change_stream_opens", "validators_present", "app_cannot_edit_events"]
            rows += [(n, SKIP, "no MongoDB connection") for n in deps]
        else:
            run("transaction_commits", transaction_commits, client, db)
            run("change_stream_opens", change_stream_opens, db)
            run("validators_present", validators_present, client, db)
            run("app_cannot_edit_events", app_cannot_edit_events, db)

        def judge():
            nonlocal judge_client
            if judge_client is None:
                if not env.get("MONGODB_URI_JUDGE"):
                    return SKIP, "MONGODB_URI_JUDGE not set"
                judge_client = get_client("judge")
                opened.append(judge_client)
            if not reached:
                return SKIP, "no MongoDB connection"
            return judge_is_read_only(judge_client, db, judge_wait_s)

        run("judge_is_read_only", judge)
        key = env.get("STRIPE_SECRET_KEY")
        run("stripe_key_mode", stripe_key_mode, key)
        run("stripe_test_refund", stripe_test_refund, stripe_client, key, refund_charge, amount_cents)
        for name in ENV_VARS:
            run(f"env_presence[{name}]", env_presence, name, env)
    finally:
        for c in opened:
            c.close()
    return rows


def format_table(rows) -> str:
    width = max(len(n) for n, _, _ in rows)
    return "\n".join(f"{n:<{width}}  {s}  {d}" for n, s, d in rows)


def main(argv=None) -> int:
    from dotenv import load_dotenv

    parser = argparse.ArgumentParser(prog="python -m app.setup_check", description=__doc__.split("\n")[0])
    parser.add_argument("--stripe-refund-charge", metavar="ch_xxx", help="create one real test-mode refund on this charge")
    parser.add_argument("--amount-cents", type=int, default=100, help="refund amount in integer cents (default 100)")
    args = parser.parse_args(argv)
    load_dotenv()
    rows = run_checks(refund_charge=args.stripe_refund_charge, amount_cents=args.amount_cents)
    print(format_table(rows))
    failed = [n for n, s, _ in rows if s == FAIL]
    print(f"\n{len(failed)} FAIL" + (f": {', '.join(failed)}" if failed else "") + f", {len(rows)} checks")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
