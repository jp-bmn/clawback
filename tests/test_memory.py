from app.memory import parse_suggestion


def test_accepts_one_recalled_order_with_a_stored_source():
    assert parse_suggestion(["ORDER: ORD-3004 CASE: c17"], ["ORD-3004"], ["c17"]) == (
        "ORD-3004", "Reviewer note on case c17")


def test_unknown_ambiguous_or_unverified_suggestions_are_held():
    for reply in ("UNKNOWN", "ORDER: ORD-3004 CASE: other", "ORDER: ORD-3003 CASE: c17",
                  "ORDER: ORD-3004 CASE: c17; ORDER: ORD-3003 CASE: c17"):
        assert parse_suggestion([reply], ["ORD-3004"], ["c17"]) == (None, None)
