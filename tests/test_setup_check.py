"""setup_check: each check against the local replica set (real app/judge users) and fake Stripe."""
import pytest

from app.db import setup_users
from app.setup_check import FLEX, PASS, FAIL, SKIP, change_stream_opens, main, run_checks
from app.setup_check import judge_is_read_only, stripe_test_refund
from pymongo.errors import OperationFailure
from conftest import TEST_URI
from helpers import FakeStripe, user_client

APP_PW, JUDGE_PW = "app-pw-test", "judge-pw-test"
TEST_KEY = "sk_test_" + "x" * 24
ENV = {"GEMINI_API_KEY": "gemini-secret-value", "LLM_API_KEY": "llm-secret-value",
       "MONGODB_URI_APP": "set", "MONGODB_URI_JUDGE": "set", "STRIPE_SECRET_KEY": TEST_KEY,
       "ADMIN_TOKEN": "admin-secret-value"}


@pytest.fixture
def clients(db, mongo_admin):
    try:
        setup_users(mongo_admin, db.name, APP_PW, JUDGE_PW)
    except Exception as e:
        pytest.skip(f"cannot create users/roles here: {e}")
    app, judge = (user_client(db.name, u, p) for u, p in
                  (("clawback_app", APP_PW), ("clawback_judge", JUDGE_PW)))
    yield app, judge
    app.close()
    judge.close()


def by_name(rows):
    return {n: (s, d) for n, s, d in rows}


def counts(db):
    return {n: db[n].count_documents({}) for n in db.list_collection_names()}


def test_everything_passes_as_the_real_app_and_judge_users(db, clients):
    app, judge = clients
    before = counts(db)
    stripe = FakeStripe()
    rows = by_name(run_checks(app, app[db.name], judge, stripe, ENV, refund_charge="ch_1", amount_cents=250))
    assert {n: s for n, (s, _) in rows.items() if s != PASS} == {}, rows
    assert stripe.create_calls == [{"charge": "ch_1", "amount": 250, "key": "setupcheck:ch_1"}]
    assert rows["stripe_test_refund"][1] == "refund re_1 status=succeeded"
    assert counts(db) == before  # nothing left behind (scratch, float docs, judge insert probe)


def test_repeating_the_refund_check_returns_the_same_refund(db, clients):
    app, judge = clients
    stripe = FakeStripe(status="weird")
    out = [by_name(run_checks(app, app[db.name], None, stripe, ENV, refund_charge="ch_1"))["stripe_test_refund"]
           for _ in range(2)]
    assert out[0] == out[1] == (FAIL, "refund re_1 status=unknown (Stripe said 'weird')")
    assert {c["key"] for c in stripe.create_calls} == {"setupcheck:ch_1"} and len(stripe.by_key) == 1
    assert stripe.create_calls[0]["amount"] == 100


def test_admin_connection_fails_the_events_check_and_judge_with_write_access_fails(db, mongo_admin, clients):
    app, _ = clients
    db.cases.insert_one({"_id": "__setup_check__"})
    rows = by_name(run_checks(mongo_admin, db, app, FakeStripe(), {}, judge_wait_s=0))
    assert rows["app_cannot_edit_events"] == (FAIL, "connected as a user that can edit events; use clawback_app")
    assert rows["judge_is_read_only"][0] == FAIL and "can insert into cases" in rows["judge_is_read_only"][1]
    assert list(db.cases.find()) == [{"_id": "__setup_check__"}]
    assert rows["mongo_reachable"][0] == rows["transaction_commits"][0] == PASS
    assert rows["validators_present"][1].startswith("entitlements, budget_days, charges reject")


def test_missing_validator_fails(db, mongo_admin):
    db.command("collMod", "charges", validator={})
    status, detail = by_name(run_checks(mongo_admin, db, None, None, {}))["validators_present"]
    assert status == FAIL and "charges has no $jsonSchema validator" in detail and "charges accepted a float" in detail
    assert db.charges.count_documents({}) == 0


def test_change_stream_failure_mentions_the_flex_caveat():
    class Broken:
        class entitlements:
            @staticmethod
            def watch(**_):
                raise RuntimeError("The $changeStream stage is only supported on replica sets")

    status, detail = change_stream_opens(Broken)
    assert status == FAIL and FLEX in detail


def test_judge_and_stripe_are_skipped_without_config(db, mongo_admin):
    rows = by_name(run_checks(mongo_admin, db, None, None, {}))
    assert rows["judge_is_read_only"] == (SKIP, "MONGODB_URI_JUDGE not set")
    assert rows["stripe_key_mode"][0] == rows["stripe_test_refund"][0] == SKIP
    assert "--stripe-refund-charge ch_" in rows["stripe_test_refund"][1]
    assert all(rows[f"env_presence[{n}]"][0] == SKIP for n in ENV)


@pytest.mark.parametrize("key", ["sk_live_" + "x" * 24, "rk_live_" + "x" * 24])
def test_live_key_fails_and_stripe_is_never_called(db, mongo_admin, key):
    stripe = FakeStripe()
    rows = by_name(run_checks(mongo_admin, db, None, stripe, {"STRIPE_SECRET_KEY": key}, refund_charge="ch_1"))
    assert rows["stripe_key_mode"][0] == FAIL and rows["stripe_test_refund"][0] == SKIP
    assert stripe.create_calls == []


def test_refund_check_edge_cases(db, mongo_admin):
    stripe = FakeStripe()
    env = {"STRIPE_SECRET_KEY": TEST_KEY}
    bad = by_name(run_checks(mongo_admin, db, None, stripe, env, refund_charge="ch_1", amount_cents=0))
    assert bad["stripe_test_refund"][0] == FAIL and stripe.create_calls == []
    assert by_name(run_checks(mongo_admin, db, None, stripe, {}, refund_charge="ch_1"))["stripe_test_refund"][0] == FAIL

    def boom(**_):
        raise RuntimeError("card_error for ch_1")

    stripe.create = boom
    status, detail = by_name(run_checks(mongo_admin, db, None, stripe, env, refund_charge="ch_1"))["stripe_test_refund"]
    assert status == FAIL and "RuntimeError" in detail
    assert by_name(run_checks(mongo_admin, db, None, stripe, env))["stripe_key_mode"][0] == PASS  # other checks still ran


def test_unreachable_mongo_fails_without_raising_and_leaks_no_password(monkeypatch, capsys):
    uri = "mongodb://someone:s3cr3t-pw@127.0.0.1:1/?serverSelectionTimeoutMS=300"
    monkeypatch.setenv("MONGODB_URI_APP", uri)
    monkeypatch.setenv("STRIPE_SECRET_KEY", TEST_KEY)
    monkeypatch.delenv("MONGODB_URI_JUDGE", raising=False)
    assert main([]) == 1
    out = capsys.readouterr().out
    rows = {line.split()[0]: line.split()[1] for line in out.splitlines() if line.startswith(("mongo", "tran", "stripe_key"))}
    assert rows["mongo_reachable"] == FAIL and rows["transaction_commits"] == SKIP and rows["stripe_key_mode"] == PASS
    assert "s3cr3t-pw" not in out and uri not in out and TEST_KEY not in out


def test_unset_app_uri_is_a_fail_not_an_exception(monkeypatch):
    monkeypatch.delenv("MONGODB_URI_APP", raising=False)
    monkeypatch.setattr("dotenv.load_dotenv", lambda *a, **k: False)
    rows = by_name(run_checks(env={}))
    assert rows["mongo_reachable"] == (FAIL, "RuntimeError: MONGODB_URI_APP is not set")


def test_cli_end_to_end_prints_table_and_exits_zero(db, clients, monkeypatch, capsys):
    host = TEST_URI.split("@", 1)[1].split("/", 1)[0]
    rs = "&replicaSet=rs0" if "replicaSet=rs0" in TEST_URI else ""
    for var, user, pw in (("MONGODB_URI_APP", "clawback_app", APP_PW), ("MONGODB_URI_JUDGE", "clawback_judge", JUDGE_PW)):
        monkeypatch.setenv(var, f"mongodb://{user}:{pw}@{host}/?authSource={db.name}{rs}")
    monkeypatch.setenv("MONGODB_DB", db.name)
    monkeypatch.setenv("GEMINI_API_KEY", "gemini-secret-value")
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    assert main([]) == 0
    out = capsys.readouterr().out
    assert "mongo_reachable" in out and "FAIL" not in out.split("\n\n")[0]
    for secret in (APP_PW, JUDGE_PW, "gemini-secret-value"):
        assert secret not in out


@pytest.mark.parametrize("status", ["pending", "failed", "requires_action", "canceled"])
def test_incomplete_refund_fails_setup(status):
    result, detail = stripe_test_refund(FakeStripe(status=status), TEST_KEY, "ch_1", 100)
    assert result == FAIL
    assert status in detail


def test_judge_probe_propagates_non_authorization_errors(db, monkeypatch):
    def validation_failure(*args, **kwargs):
        raise OperationFailure("validation failed", code=121)

    monkeypatch.setattr(type(db.cases), "insert_one", validation_failure)
    with pytest.raises(OperationFailure, match="validation failed"):
        judge_is_read_only(db.client, db, wait_s=0)


def test_atlas_error_only_counts_as_denial_for_an_explicit_authorization_error():
    from pymongo.errors import OperationFailure
    from app.setup_check import _unauthorized

    denied = {"codeName": "AtlasError", "errmsg": "user is not allowed to do action [insert] on [clawback.cases]"}
    assert _unauthorized(OperationFailure("denied", 8000, denied))
    assert not _unauthorized(OperationFailure("atlas error", 8000, {"codeName": "AtlasError", "errmsg": "other error"}))
