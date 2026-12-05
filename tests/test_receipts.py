"""Receipt tests (Joel's module). Pure dict inputs; no database."""
from app.receipts import build_receipt, judge_view

CASE = {
    "_id": "case-1",
    "claim": {"request_id": "r1", "thread_id": "t1", "sender_email": "ap-billing@acme-supply.com",
              "order_ref": "1042", "remedy": "refund", "amount_cents": 4500,
              "new_destination_requested": False, "quote": "Please refund it."},
    "facts": {"verified_requester": True,
              "customer": {"_id": "cus_acme", "tier": "standard", "billing_contact": "cfo@acme-supply.com"},
              "charge": {"_id": "ch_1", "amount_cents": 4500, "refunded_cents": 0,
                         "disputed": False, "paid_at": "2026-11-23"}},
    "decision": {"outcome": "refunded", "reason": "eligible", "clause_id": "C1",
                 "policy_version": "v1", "amount_cents": 4500, "entitlement_id": "ch_1:full",
                 "next_action": None},
}


def test_refund_with_stripe_result():
    events = [{"type": "reserved", "at": "1"},
              {"type": "stripe_result", "at": "2",
               "payload": {"status": "succeeded", "raw_status": "succeeded", "refund_id": "re_1"}}]
    r = build_receipt(CASE, events, {"reserved_cents": 4500, "cap_cents": 100000})
    assert r.stripe_status == "succeeded" and r.stripe_refund_id == "re_1"
    assert r.execution_verified
    assert r.confirmed["remaining_cents"] == 4500
    assert r.budget["remaining_cents"] == 95500


def test_missing_or_malformed_charge_state_is_unknown_on_receipt():
    for charge in ({"amount_cents": 4500}, {"amount_cents": 4500, "refunded_cents": "0", "disputed": 0}):
        confirmed = build_receipt({"facts": {"charge": charge}}, []).confirmed
        assert confirmed["refunded_cents"] is None
        assert confirmed["remaining_cents"] is None
        assert confirmed["disputed"] is None


def test_never_invents_a_stripe_result():
    r = build_receipt(CASE, [{"type": "reserved", "at": "1"}])
    assert r.stripe_status == "unknown" and r.stripe_refund_id is None
    assert not r.execution_verified


def test_unreachable_is_unknown():
    r = build_receipt(CASE, [{"type": "stripe_unreachable", "at": "2"}])
    assert r.stripe_status == "unknown" and not r.execution_verified


def test_judge_view_hides_contact_and_masks_sender():
    d = judge_view(build_receipt(CASE, []))
    assert "billing_contact" not in d["confirmed"]
    assert d["said"]["sender_email"] == "a***@acme-supply.com"


def test_legacy_replay_shows_unverified_and_omits_unrecorded_budget():
    case = {"decision": {"outcome": "replayed", "notes": ["promo_already_used"]},
            "facts": {"charge": {"order_id": "ORD-2000"},
                      "existing_entitlement": {"status": "authorized"}}}
    r = build_receipt(case, [])
    assert r.stripe_status == "unknown" and not r.execution_verified
    assert r.budget is None
    assert r.notes == ["promo_already_used"]
    assert r.confirmed["order_id"] == "ORD-2000"


def test_legacy_timeout_after_terminal_result_keeps_confirmed_state():
    events = [{"type": "stripe_result", "at": "1", "payload": {"status": "succeeded", "refund_id": "re_old"}},
              {"type": "stripe_unreachable", "at": "2", "payload": {"error": "TimeoutError"}}]
    receipt = build_receipt(CASE, events)
    assert receipt.execution_verified
    assert (receipt.stripe_status, receipt.stripe_refund_id) == ("succeeded", "re_old")
