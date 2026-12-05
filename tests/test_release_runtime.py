"""Regression checks for service configuration, historical seeds and release queries."""
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app import reconcile
from app.execute import execute
from data.seed import load
from helpers import FakeStripe, budget, reserved_ent


def test_scoped_service_startup_from_dotenv(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    (tmp_path / ".env").write_text(
        "ADMIN_AUTH_REQUIRED=1\nADMIN_TOKEN=fixture-token\nCOGNEE_ENABLED=0\n"
        "GEMINI_MODEL=fixture-model\nMONGODB_URI_JUDGE=judge-fixture\n"
        "MONGODB_URI_APP=app-fixture\nSTRIPE_SECRET_KEY=fixture-key\n"
    )
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(repo)}
    for code in (
        """from uvicorn.importer import import_from_string
from fastapi.testclient import TestClient
api = import_from_string('app.main:app')
from app import intake, memory
assert TestClient(api).get('/health').json()['admin_auth']
assert intake.GEMINI_MODEL == 'fixture-model' and not memory.ENABLED
assert os.environ['MONGODB_URI_APP'] == 'app-fixture'
assert 'MONGODB_URI_JUDGE' not in os.environ""",
        """from uvicorn.importer import import_from_string
import_from_string('app.main:judge_app')
assert os.environ['MONGODB_URI_JUDGE'] == 'judge-fixture'
assert not {'ADMIN_TOKEN','STRIPE_SECRET_KEY','MONGODB_URI_APP'} & os.environ.keys()""",
        """from web.serve import create_app
create_app('admin')
assert os.environ['ADMIN_TOKEN'] == 'fixture-token'
assert 'STRIPE_SECRET_KEY' not in os.environ""",
        """from web.serve import create_app
create_app('judge')
assert not {'ADMIN_TOKEN','MONGODB_URI_JUDGE','STRIPE_SECRET_KEY'} & os.environ.keys()""",
    ):
        subprocess.run([sys.executable, "-c", "import os\n" + code], env=env, cwd=tmp_path, check=True)


def test_seed_cli_reads_database_name_from_file_and_prefers_environment(tmp_path):
    loader = Path(load.__file__).resolve()
    (tmp_path / ".env").write_text("MONGODB_DB=file_only_fixture\n")
    env = {"PATH": os.environ["PATH"]}
    for expected in ("file_only_fixture", "exported_fixture"):
        if expected == "exported_fixture":
            env["MONGODB_DB"] = expected
        result = subprocess.check_output([sys.executable, str(loader), "--dry-run"], cwd=tmp_path, env=env, text=True)
        assert repr(expected) in result


def test_reseed_preserves_payment_facts_and_budget(db):
    docs = load.build(load.read("merchant.json"), load.read("policy_v1.json"),
                      load.read("customers.json"), load.read("charges.json"), [], {})
    load.write(db, docs)
    charge_id = docs["charges"][0]["_id"]
    day = docs["budget_days"][0]["_id"]
    db.charges.update_one({"_id": charge_id}, {"$set": {"disputed": True, "paid_at": "2025-01-01"}})
    db.budget_days.update_one({"_id": day}, {"$set": {"cap_cents": 9000, "reserved_cents": 500}})
    load.write(db, docs)
    saved = db.charges.find_one({"_id": charge_id})
    assert saved["disputed"] is True and saved["paid_at"] == "2025-01-01"
    assert db.budget_days.find_one({"_id": day}) == {"_id": day, "cap_cents": 9000, "reserved_cents": 500}


def test_queue_sort_uses_index_and_limits_reader_work(db):
    db.cases.insert_many([{"created_at": i} for i in range(400)])
    stats = db.command("explain", {"find": "cases", "sort": {"created_at": -1}, "limit": 100},
                       verbosity="executionStats")["executionStats"]
    assert stats["nReturned"] == stats["totalDocsExamined"] == 100


def test_stranded_reads_current_and_legacy_reservations(db):
    current, legacy = reserved_ent(db, 1), reserved_ent(db, 2)
    old = datetime.now(timezone.utc) - timedelta(minutes=10)
    db.entitlements.update_one({"_id": current["_id"]}, {"$set": {"reserved_at": old}})
    db.entitlements.update_one({"_id": legacy["_id"]}, {"$unset": {"reserved_at": 1}})
    assert [ent["_id"] for ent in reconcile.stranded(db, 300)] == [current["_id"]]
    assert {ent["_id"] for ent in reconcile.stranded(db)} == {current["_id"], legacy["_id"]}


def test_pending_refresh_is_bounded_and_retrieves_by_id(db):
    stripe = FakeStripe(status="pending")
    for n in (1, 2):
        execute(db, reserved_ent(db, n), stripe)
    stripe.by_key["ch_1:full"]["status"] = "failed"
    assert reconcile.refresh_pending(db, stripe, limit=1) == 1
    assert reconcile.refresh_pending(db, stripe, limit=1) == 1
    assert reconcile.refresh_pending(db, stripe, limit=1) == 0
    assert len(stripe.retrieve_calls) == 2 and len(stripe.create_calls) == 2
    assert db.entitlements.find_one({"_id": "ch_1:full"})["status"] == "failed"
    assert budget(db) == 4500
