"""MongoDB access, schema validators, indexes and database users. Owner: Jason.

Rules the database enforces itself (docs/PRD.md, "Rules Atlas enforces itself"):
  * `$jsonSchema` validators: every *_cents field is int/long >= 0, entitlement status is
    one of five values. A double such as 45.5 or 45.0 is rejected on write.
  * `clawback_app` may not update or delete `events`; `clawback_judge` may only read
    cases, events and budget_days.

Atlas note: `setup_users()` uses createRole/createUser, which works on self-managed
MongoDB (the local replica set). On Atlas, custom roles cannot be created from a driver:
create `clawback_app` and `clawback_judge` as custom roles in the Atlas UI (Database
Access > Custom Roles) with the privileges listed in APP_PRIVILEGES / JUDGE_PRIVILEGES
below, then create the two database users with those roles. Role changes can take ~30 s
to apply. `ensure_schema()` and `ensure_budget_day()` work unchanged on Atlas.

CLI: `python -m app.db` (needs MONGODB_URI_ADMIN, MONGODB_APP_PASSWORD, MONGODB_JUDGE_PASSWORD).
"""
import argparse
import os
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from dotenv import load_dotenv
from pymongo import ASCENDING, MongoClient
from pymongo.database import Database
from pymongo.errors import CollectionInvalid, DuplicateKeyError, OperationFailure

from app.policy import DEFAULT_POLICY
from app.settings import load_settings

_ROLE_ENV = {"app": "MONGODB_URI_APP", "judge": "MONGODB_URI_JUDGE"}
MERCHANT_TZ = ZoneInfo("America/New_York")
STATUSES = ["authorized", "pending", "succeeded", "failed", "unknown"]

# Includes the collections data/seed/load_seed.py writes (merchants, domain_fixtures, demo_threads)
# and `_setup_check`, the scratch collection app/setup_check.py writes (and deletes) in a transaction.
COLLECTIONS = ["policies", "merchants", "customers", "charges", "entitlements", "budget_days",
               "cases", "events", "domain_fixtures", "demo_threads", "_setup_check"]
# Everything the app may read and write. `events` is deliberately absent.
APP_RW_COLLECTIONS = [c for c in COLLECTIONS if c != "events"]
JUDGE_READ_COLLECTIONS = ["cases", "events", "budget_days"]


def get_client(role: str = "app") -> MongoClient:
    """Client for the app or judge database user. No fallback: missing env is an error."""
    if role not in _ROLE_ENV:
        raise ValueError(f"unknown role {role!r}; expected one of {sorted(_ROLE_ENV)}")
    load_settings(_ROLE_ENV[role], "MONGODB_DB")
    uri = os.environ.get(_ROLE_ENV[role])
    if not uri:
        raise RuntimeError(f"{_ROLE_ENV[role]} is not set")
    return MongoClient(uri, tz_aware=False)


def get_db(client: MongoClient) -> Database:
    return client[os.environ.get("MONGODB_DB", "clawback")]


def merchant_day(now: datetime | None = None) -> str:
    """Merchant date (America/New_York) as YYYY-MM-DD. Naive datetimes are taken as UTC."""
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(MERCHANT_TZ).strftime("%Y-%m-%d")


def _cents(*fields: str) -> dict:
    return {f: {"bsonType": ["int", "long"], "minimum": 0} for f in fields}


VALIDATORS = {
    "entitlements": {"$jsonSchema": {
        "bsonType": "object",
        "required": ["_id", "charge_id", "case_id", "amount_cents", "day", "status"],
        "properties": {**_cents("amount_cents"), "status": {"enum": STATUSES}},
    }},
    "budget_days": {"$jsonSchema": {
        "bsonType": "object",
        "required": ["_id", "reserved_cents", "cap_cents"],
        "properties": _cents("reserved_cents", "cap_cents"),
    }},
    "charges": {"$jsonSchema": {
        "bsonType": "object",
        "required": ["_id", "customer_id", "amount_cents", "refunded_cents"],
        "properties": _cents("amount_cents", "refunded_cents"),
    }},
}


def ensure_schema(db: Database) -> None:
    """Idempotent: collections, validators, indexes, policy v1."""
    opts = {"validationLevel": "strict", "validationAction": "error"}
    existing = set(db.list_collection_names())
    for name in COLLECTIONS:
        validator = VALIDATORS.get(name)
        if name not in existing:
            try:
                db.create_collection(name, **({"validator": validator, **opts} if validator else {}))
                continue
            except CollectionInvalid:  # lost a creation race
                pass
        if validator:
            db.command("collMod", name, validator=validator, **opts)

    db.charges.create_index([("order_id", ASCENDING)], unique=True,
                            partialFilterExpression={"order_id": {"$type": "string"}}, name="order_id_unique")
    db.entitlements.create_index([("charge_id", ASCENDING)], unique=True, name="charge_id_unique")
    db.cases.create_index([("created_at", -1)], name="queue_created_at")
    db.entitlements.create_index([("status", 1), ("reserved_at", 1)], name="reservation_age")
    db.entitlements.create_index([("status", 1), ("last_pending_check", 1)], name="pending_age")
    db.events.create_index([("case_id", ASCENDING)], name="events_case_id")
    db.events.create_index([("entitlement_id", ASCENDING)], name="events_entitlement_id")
    db.cases.create_index([("request_id", ASCENDING)], unique=True, sparse=True, name="request_id_unique")

    # Same shape as data/seed/load_seed.py: _id = version. Never overwrites an existing policy.
    policy = {k: v for k, v in DEFAULT_POLICY.items() if k != "_id"}
    db.policies.update_one({"_id": DEFAULT_POLICY["version"]}, {"$setOnInsert": policy}, upsert=True)


def default_cap_cents() -> int:
    return DEFAULT_POLICY["limits"]["per_day_cents"]


def ensure_budget_day(db: Database, day: str, cap_cents: int | None = None) -> None:
    """Create the day's budget document if missing (cap defaults to policy limits.per_day_cents).

    Safe under races.
    """
    cap_cents = default_cap_cents() if cap_cents is None else cap_cents
    if db.budget_days.find_one({"_id": day}, {"_id": 1}) is not None:
        return
    try:
        db.budget_days.insert_one({"_id": day, "reserved_cents": 0, "cap_cents": cap_cents})
    except DuplicateKeyError:
        pass


def _priv(db_name: str, collection: str, actions: list[str]) -> dict:
    return {"resource": {"db": db_name, "collection": collection}, "actions": actions}


def app_privileges(db_name: str) -> list[dict]:
    privs = [_priv(db_name, c, ["find", "insert", "update", "remove"]) for c in APP_RW_COLLECTIONS]
    privs.append(_priv(db_name, "events", ["find", "insert"]))  # append-only
    privs.append(_priv(db_name, "entitlements", ["changeStream"]))  # the reconciler's watch
    return privs


def judge_privileges(db_name: str) -> list[dict]:
    return [_priv(db_name, c, ["find"]) for c in JUDGE_READ_COLLECTIONS]


def _upsert_role(db: Database, role: str, privileges: list[dict]) -> None:
    try:
        db.command("createRole", role, privileges=privileges, roles=[])
    except OperationFailure as e:
        if e.code != 51002:  # RoleAlreadyExists
            raise
        db.command("updateRole", role, privileges=privileges, roles=[])


def _upsert_user(db: Database, user: str, password: str, role: str) -> None:
    roles = [{"role": role, "db": db.name}]
    try:
        db.command("createUser", user, pwd=password, roles=roles)
    except OperationFailure as e:
        if e.code != 51003:  # UserAlreadyExists
            raise
        db.command("updateUser", user, pwd=password, roles=roles)


def setup_users(admin_db_or_client, db_name: str, app_password: str, judge_password: str) -> None:
    """Create/update roles and users `clawback_app` and `clawback_judge` on `db_name`.

    Users and roles live in `db_name`, so connect with authSource=<db_name>. Needs an
    admin connection. Self-managed MongoDB only; see the module docstring for Atlas.
    """
    client = admin_db_or_client.client if isinstance(admin_db_or_client, Database) else admin_db_or_client
    db = client[db_name]
    _upsert_role(db, "clawback_app", app_privileges(db_name))
    _upsert_role(db, "clawback_judge", judge_privileges(db_name))
    _upsert_user(db, "clawback_app", app_password, "clawback_app")
    _upsert_user(db, "clawback_judge", judge_password, "clawback_judge")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--schema-only", action="store_true",
                        help="Initialize collections, validators, indexes, policy and budget; manage users separately.")
    args = parser.parse_args()
    load_dotenv()
    uri = os.environ.get("MONGODB_URI_ADMIN")
    if not uri:
        raise SystemExit("MONGODB_URI_ADMIN is not set (an admin connection string)")
    app_pw = os.environ.get("MONGODB_APP_PASSWORD")
    judge_pw = os.environ.get("MONGODB_JUDGE_PASSWORD")
    if not args.schema_only and not (app_pw and judge_pw):
        raise SystemExit("MONGODB_APP_PASSWORD and MONGODB_JUDGE_PASSWORD must be set")
    client = MongoClient(uri)
    db = get_db(client)
    ensure_schema(db)
    print(f"[{db.name}] collections, validators, indexes and policy v1 ensured")
    day = merchant_day()
    ensure_budget_day(db, day)
    print(f"[{db.name}] budget day {day} ensured")
    if args.schema_only:
        return
    setup_users(client, db.name, app_pw, judge_pw)
    print(f"[{db.name}] roles and users clawback_app, clawback_judge ensured "
          "(on Atlas create the custom roles in the UI; role changes can take ~30 s)")


if __name__ == "__main__":
    main()
