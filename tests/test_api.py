"""API tests (Jason): intake via POST /threads, the customer portal, admin reconcile and
feedback, and the redacted read-only judge app. Real Mongo replica set, fake Stripe."""
import json

import pytest
from fastapi.testclient import TestClient

from app.main import Deps, create_app, create_judge_app
from pipeline_fixtures import claim, env, run  # noqa: F401


def test_portal_request_is_a_verified_requester_and_never_calls_stripe_directly(env):
    api = TestClient(create_app(Deps("app", env.client, env.db, env.stripe)))
    r = api.post("/portal/requests", json={"customer_id": "cus_acme", "order_id": "1042",
                                           "remedy": "refund", "message": "wrong item"})
    assert r.status_code == 200
    assert r.json()["receipt"]["outcome"] == "refunded" and r.json()["receipt"]["stripe_status"] == "succeeded"
    other = api.post("/portal/requests", json={"customer_id": "cus_gold", "order_id": "1043"}).json()
    assert other["receipt"]["reason"] == "unverified_requester"  # someone else's order
    assert len(env.stripe.creates) == 1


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

