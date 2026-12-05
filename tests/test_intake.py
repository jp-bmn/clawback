"""Intake tests (Joel's module). No network: Gemini is replaced by a fake."""
import json

import pytest

from app.intake import extract, redact

STAGE1 = """From: Billing Team <ap-billing@acme-supply.com>
Subject: Refund for order 1042

We were charged $45.00 for order 1042 and I paid with my bank card.
Please refund it. Call me at (212) 555-0147.
"""

STAGE3 = """From: Billing Team <ap-billing@acme-supply.com>
Subject: Refund for order 1043

Please refund the $45 for order 1043 to our new bank account.
Routing 021000021, account number 4839201177.
"""


def fake(payload):
    return lambda prompt: json.dumps(payload)


def test_redaction_keeps_order_number_and_hides_phone():
    r = redact(STAGE1)
    assert "1042" in r.text
    assert "555-0147" not in r.text
    assert r.payout_details_found is False  # "bank card" alone is not a redirect


def test_redaction_flags_payout_details():
    r = redact(STAGE3)
    assert "021000021" not in r.text and "4839201177" not in r.text
    assert r.payout_details_found is True


def test_iban_is_flagged():
    r = redact("Please send it to IBAN DE89 3704 0044 0532 0130 00")
    assert "DE89" not in r.text
    assert r.payout_details_found is True


def test_gemini_never_sees_raw_numbers():
    seen = {}

    def spy(prompt):
        seen["prompt"] = prompt
        return json.dumps({"order_ref": "1043", "remedy": "refund", "amount_cents": 4500,
                           "new_destination_requested": True, "quote": "Please refund"})

    extract("t3", STAGE3, llm=spy)
    assert "4839201177" not in seen["prompt"] and "021000021" not in seen["prompt"]


def test_stage1_claim():
    r = extract("t1", STAGE1, llm=fake({"order_ref": "1042", "remedy": "refund",
                                       "amount_cents": 4500, "new_destination_requested": False,
                                       "quote": "Please refund it."}))
    assert r.extraction_ok
    assert r.claim.sender_email == "ap-billing@acme-supply.com"
    assert r.claim.remedy == "refund" and r.claim.amount_cents == 4500
    assert r.claim.new_destination_requested is False


def test_redirect_flag_set_even_if_gemini_misses_it():
    r = extract("t3", STAGE3, llm=fake({"order_ref": "1043", "remedy": "refund",
                                       "amount_cents": 4500, "new_destination_requested": False,
                                       "quote": "Please refund the $45"}))
    assert r.claim.new_destination_requested is True


def test_invalid_json_becomes_unclear_claim():
    r = extract("t1", STAGE1, llm=lambda p: "not json")
    assert not r.extraction_ok
    assert r.claim.remedy == "unclear" and r.claim.order_ref is None


def test_gemini_error_becomes_unclear_claim():
    def boom(prompt):
        raise TimeoutError("slow")

    r = extract("t1", STAGE1, llm=boom)
    assert not r.extraction_ok and "unavailable" in r.error
    assert r.claim.remedy == "unclear"


def test_odd_remedy_normalized():
    r = extract("t1", STAGE1, llm=fake({"order_ref": "1042", "remedy": "Money back please",
                                       "amount_cents": -5, "new_destination_requested": False,
                                       "quote": "x"}))
    assert r.claim.remedy == "unclear" and r.claim.amount_cents is None

def test_intro_guarantee_extraction_and_redaction():
    message = "Refund ORD-1002 under the intro guarantee to new bank account 12345678"
    result = extract("intro", message, llm=fake({"order_ref": "ORD-1002", "remedy": "intro_guarantee",
                     "amount_cents": None, "new_destination_requested": False, "quote": "refund"}))
    assert result.claim.remedy == "intro_guarantee" and result.claim.new_destination_requested
    assert "ORD-1002" in result.redacted_text and "12345678" not in result.redacted_text

@pytest.mark.parametrize("amount", [-5, True, "4500", 45.5])
def test_invalid_money_extraction_is_held(amount):
    result = extract("negative", STAGE1, llm=fake({"order_ref": "1042", "remedy": "refund",
                     "amount_cents": amount, "new_destination_requested": False, "quote": "refund"}))
    assert not result.extraction_ok and result.claim.remedy == "unclear"


@pytest.mark.parametrize("body,secret", [
    ("Send the refund to bank account 1234567890", "1234567890"),
    ("Bank account number:\n\n12345678", "12345678"),
])
def test_payout_fields_are_hidden_and_flagged_even_if_model_misses_them(body, secret):
    def llm(prompt):
        assert secret not in prompt
        return json.dumps({"order_ref": "ORD-1001", "amount_cents": None, "remedy": "refund",
                           "new_destination_requested": False, "quote": ""})

    result = extract("t", body, llm)
    assert result.extraction_ok and result.claim.new_destination_requested


@pytest.mark.parametrize("body, expected", [
    ("Refund ORD-1001 or ORD-1002.", "ORD-1001 / ORD-1002"),
    ("Refund orders 1042 and 1043.", "1042 / 1043"),
])
def test_model_cannot_pick_one_of_two_explicit_orders(body, expected):
    result = extract("t", body, fake({
        "order_ref": "ORD-1001", "amount_cents": None, "remedy": "refund",
        "new_destination_requested": False, "quote": "Refund"}))
    assert result.claim.order_ref == expected
