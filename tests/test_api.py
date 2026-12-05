"""API tests (Jason): intake via POST /threads, the customer portal, admin reconcile and
feedback, and the redacted read-only judge app. Real Mongo replica set, fake Stripe."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import Deps, create_app, create_judge_app
from pipeline_fixtures import claim, env, run  # noqa: F401


def test_portal_request_is_a_verified_requester_and_never_calls_stripe_directly(env):
    def llm(_):
        return json.dumps({"order_ref": None, "remedy": "unclear", "quote": "wrong item",
                           "new_destination_requested": False, "amount_cents": None})
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe, llm=llm)))
    r = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042",
                                           "remedy": "refund", "message": "wrong item"})
    assert r.status_code == 200
    assert r.json()["receipt"]["outcome"] == "refunded" and r.json()["receipt"]["stripe_status"] == "succeeded"
    other = api.post("/portal/requests", json={"customer_id": "cus_gold", "order_id": "1043"}).json()
    assert other["receipt"]["reason"] == "unverified_requester"  # someone else's order
    assert len(env.stripe.creates) == 1


def test_portal_response_never_discloses_the_billing_record(env):
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    r = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042", "remedy": "refund"})
    body = r.json()
    assert set(body) == {"receipt", "decision_ms"} and body["receipt"]["outcome"] == "refunded"
    text = r.text
    for secret in ("cfo@acme-supply.com", "billing_contact", "verified_requesters", "ap-billing@acme-supply.com",
                   "fp_acme", "known_domains"):
        assert secret not in text, secret
    held = api.post("/portal/requests", json={"customer_id": "cus_gold", "order_id": "1043"}).json()
    assert held["receipt"]["reason"] == "unverified_requester" and "boss@goldco.com" not in json.dumps(held)


def test_queue_shows_what_stripe_reported_not_just_the_decision(env):
    env.stripe.script = ["failed", "lose_reply"]
    failed, lost, held = run(env, claim("1042")), run(env, claim("1043")), run(env, claim("1044"))
    private = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    judge = TestClient(create_judge_app(Deps("judge", env.client, env.db)))
    for rows in (private.get("/admin/queue").json(), judge.get("/queue").json()):
        by_case = {r["case_id"]: r for r in rows}
        assert by_case[failed["_id"]]["outcome"] == "refunded" and by_case[failed["_id"]]["stripe_status"] == "failed"
        assert by_case[lost["_id"]]["stripe_status"] == "unknown"
        assert by_case[held["_id"]]["outcome"] == "held" and by_case[held["_id"]]["stripe_status"] is None


def test_post_thread_through_intake_and_judge_view_is_read_only_and_redacted(env):
    def llm(prompt):
        return json.dumps({"order_ref": "1042", "remedy": "refund", "amount_cents": 4500,
                           "new_destination_requested": False, "quote": "Please refund order 1042."})
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe, llm)))
    out = api.post("/threads", json={"thread_id": "t1", "raw_text":
                   "From: AP <ap-billing@acme-supply.com>\nSubject: refund\n\nPlease refund order 1042, $45."}).json()
    assert out["receipt"]["outcome"] == "refunded" and out["decision_ms"] < 10_000
    judge = TestClient(create_judge_app(Deps("judge", env.client, env.db)))
    cid = out["case"]["_id"] if "_id" in out["case"] else out["receipt"]["case_id"]
    rec = judge.get(f"/receipts/{cid}").json()
    assert "billing_contact" not in rec["confirmed"] and rec["said"]["sender_email"] == "a***@acme-supply.com"
    assert judge.get("/queue").json()[0]["outcome"] == "refunded"
    assert judge.get("/budget/today").json()["remaining_cents"] == 100_000 - 4500
    for path in ("/threads", "/portal/requests", f"/cases/{cid}/review"):
        assert judge.post(path, json={}).status_code in (404, 405)



def test_admin_reconcile_and_feedback_endpoints(env):
    env.stripe.script = ["lose_reply"]
    case = run(env, claim("1042"))
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    assert api.get(f"/admin/receipts/{case['_id']}").json()["receipt"]["stripe_status"] == "unknown"
    out = api.post(f"/cases/{case['_id']}/reconcile").json()
    assert out["receipt"]["stripe_status"] == "succeeded" and out["receipt"]["stripe_refund_id"] == "re_1"
    assert api.post(f"/cases/{case['_id']}/reconcile").status_code == 409
    assert api.post("/cases/nope/feedback", json={"reviewer": "r", "text": "x"}).status_code == 404
    assert api.post(f"/cases/{case['_id']}/feedback", json={"reviewer": "r", "text": "looks right"}).status_code == 200
    assert env.db.events.count_documents({"case_id": case["_id"], "type": "feedback"}) == 1


def test_review_endpoint_maps_errors(env):
    case = run(env, claim("1045"))  # day 45, standard: no cash entitlement
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    r = api.post(f"/cases/{case['_id']}/review", json={"action": "approve", "reviewer": "r", "reason": "pls"})
    assert r.status_code == 409 and not env.stripe.creates
    assert api.post("/cases/nope/review", json={"action": "deny", "reviewer": "r", "reason": "x"}).status_code == 404


def test_judge_app_works_with_the_real_read_only_user(env):
    """The 8080 process connects as clawback_judge: it can build receipts and never write."""
    from helpers import setup_roles_db, user_client, eventually  # noqa: E402
    case = run(env, claim("1042"))
    setup_roles_db(env.client, env.db.name)
    judge_client = user_client(env.db.name, "clawback_judge", "judge-pw-test")
    judge = TestClient(create_judge_app(Deps("judge", judge_client, judge_client[env.db.name])))
    rec = eventually(lambda: judge.get(f"/receipts/{case['_id']}").json())
    assert rec["outcome"] == "refunded" and "billing_contact" not in rec["confirmed"]
    assert judge.get("/queue").json()[0]["case_id"] == case["_id"]
    assert judge.get("/budget/today").json()["reserved_cents"] == 4500
    with pytest.raises(Exception):
        judge_client[env.db.name].cases.update_one({"_id": case["_id"]}, {"$set": {"x": 1}})



def test_stored_cases_hold_no_private_customer_data_but_the_admin_receipt_still_has_the_contact(env):
    """The judge database user reads `cases`, so the billing contact (and the other private
    customer fields) must not be stored there; only the admin read path re-attaches the contact."""
    from app import pipeline

    case = run(env, claim("1042"))
    stored = json.dumps(env.db.cases.find_one({"_id": case["_id"]}), default=str)
    for secret in ("cfo@acme-supply.com", "fp_acme", "verified_requesters", "known_domains"):
        assert secret not in stored
    assert env.db.cases.find_one({"_id": case["_id"]})["facts"]["customer"] == {
        "_id": "cus_acme", "name": "Acme Supply", "tier": "standard"}
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    admin = api.get(f"/admin/receipts/{case['_id']}").json()["receipt"]
    assert admin["confirmed"]["billing_contact"] == "cfo@acme-supply.com"
    # and a reviewer approving a hold keeps the stored facts private too
    held = run(env, claim("1043", new_destination_requested=True))
    pipeline.review_case(env.client, env.db, held["_id"], "approve", "rev", "verified by phone", stripe_client=env.stripe)
    assert "cfo@acme-supply.com" not in json.dumps(env.db.cases.find_one({"_id": held["_id"]}), default=str)


def test_judge_user_cannot_read_the_billing_contact_anywhere_it_can_read(env):
    from helpers import eventually, setup_roles_db, user_client

    case = run(env, claim("1042"))
    setup_roles_db(env.client, env.db.name)
    judge = user_client(env.db.name, "clawback_judge", "judge-pw-test")[env.db.name]
    seen = eventually(lambda: [json.dumps(d, default=str) for c in ("cases", "events", "budget_days")
                               for d in judge[c].find()])
    assert seen and not any("cfo@acme-supply.com" in s or "fp_acme" in s for s in seen)
    assert case["_id"] in " ".join(seen)


def test_admin_results_report_observed_counts_statuses_and_timing(env):
    env.stripe.script = ["pending"]
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    assert api.get("/admin/results").json()["decision_time"] is None  # nothing observed, nothing invented
    run(env, claim("1042"))                                  # refunded, Stripe says pending
    run(env, claim("1042", thread_id="again"))               # replayed
    run(env, claim("1043", new_destination_requested=True))  # held
    out = api.get("/admin/results").json()
    assert out["cases"] == 3
    assert out["by_outcome"] == {"refunded": 1, "replayed": 1, "held": 1}
    assert out["by_outcome_reason"]["held/redirect_blocked"] == 1
    assert out["entitlement_status"] == {"pending": 1} and out["refund_ids_recorded"] == 1
    t = out["decision_time"]
    assert t["n"] == 3 and t["under_10s"] == 3 and 0 <= t["median_ms"] <= t["max_ms"]
    assert api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1045"}).json()["decision_ms"] >= 0


@pytest.mark.parametrize(("samples", "middle", "p95"), [
    ([100, 900], 500, 900),
    (list(range(1, 21)), 10.5, 19),
])
def test_results_use_sample_median_and_nearest_rank_p95(env, samples, middle, p95):
    env.db.cases.insert_many([{"decision_ms": ms} for ms in samples])
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    timing = api.get("/admin/results").json()["decision_time"]
    assert (timing["median_ms"], timing["p95_ms"]) == (middle, p95)


def test_sanitize_legacy_cases_preserves_the_ledger_and_can_be_repeated(env):
    from app.sanitize_cases import sanitize_cases

    case = run(env, claim("1042"))
    env.db.cases.update_one({"_id": case["_id"]}, {"$set": {
        "facts.customer.billing_contact": "sensitive", "facts.charge.requester_email": "sensitive"}})
    assert sanitize_cases(env.db) == 1
    assert sanitize_cases(env.db) == 0
    assert env.db.cases.find_one({"_id": case["_id"]}) == case
    assert env.db.customers.find_one({"_id": "cus_acme"})["billing_contact"]


def test_receipts_keep_case_budget_and_follow_reconciled_replays(env):
    env.stripe.script = ["lose_reply"]
    original = run(env, claim("1042"))
    replay = run(env, claim("1042"))
    held = run(env, claim("1044"))
    run(env, claim("1043"))
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    judge = TestClient(create_judge_app(Deps("judge", env.client, env.db)))
    assert judge.get("/budget/today").json()["reserved_cents"] == 9000
    for case in (original, replay, held):
        receipt = judge.get(f"/receipts/{case['_id']}").json()
        assert receipt["budget"]["reserved_cents"] == 4500
    assert api.post(f"/cases/{original['_id']}/reconcile").status_code == 200
    recovered = judge.get(f"/receipts/{replay['_id']}").json()
    assert recovered["stripe_status"] == "succeeded"
    assert recovered["stripe_refund_id"] == "re_1"


@pytest.mark.parametrize(("output", "reason"), [
    (json.dumps({"order_ref": None, "remedy": "refund", "quote": "new bank",
                 "new_destination_requested": True, "amount_cents": None}), "redirect_blocked"),
    ("bad extraction", "ambiguous_request"),
])
def test_portal_verifies_destination_before_reservation(env, output, reason):
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe, llm=lambda _: output)))
    response = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042",
                        "message": "Send the refund to another bank."})
    assert response.json()["receipt"]["reason"] == reason
    assert not env.stripe.creates and env.db.entitlements.count_documents({}) == 0

@pytest.mark.parametrize("legacy", [False, True])
def test_replay_exposes_original_case_to_private_and_judge_views(env, legacy):
    original = run(env, claim("1042"))
    replay = run(env, claim("1042"))
    if legacy:
        env.db.cases.update_one({"_id": replay["_id"]},
                                {"$unset": {"facts.existing_entitlement.case_id": ""}})
    judge = TestClient(create_judge_app(Deps("judge", env.client, env.db)))
    admin = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    assert judge.get(f"/receipts/{replay['_id']}").json()["original_case_id"] == original["_id"]
    assert admin.get(f"/admin/receipts/{replay['_id']}").json()["receipt"]["original_case_id"] == original["_id"]

def test_portal_partial_amount_does_not_become_a_full_refund(env):
    extraction = json.dumps({"order_ref": None, "remedy": "refund", "amount_cents": 500,
                             "new_destination_requested": False, "quote": "Refund five dollars."})
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe, llm=lambda _: extraction)))
    response = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042",
                                                  "message": "Refund five dollars."})
    assert response.json()["receipt"]["reason"] == "partial_not_automatic"
    assert env.db.entitlements.count_documents({}) == 0 and not env.stripe.creates

def test_portal_confirmed_amount_is_strict_integer_cents(env):
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    form = {"customer_id": "cus_acme", "order_id": "1042", "amount_cents": 500}
    assert api.post("/portal/requests", json=form).json()["receipt"]["reason"] == "partial_not_automatic"
    assert api.post("/portal/requests", json={**form, "amount_cents": "500"}).status_code == 422
    assert not env.stripe.creates
