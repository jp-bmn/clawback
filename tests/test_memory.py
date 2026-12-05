from app.memory import parse_suggestion


def test_accepts_one_recalled_order_with_a_stored_source():
    assert parse_suggestion(["ORDER: ORD-3004 CASE: c17"], ["ORD-3004"], {"c17": "ORD-3004"}) == (
        "ORD-3004", "Reviewer note on case c17")


def test_unknown_ambiguous_or_unverified_suggestions_are_held():
    for reply in ("UNKNOWN", "ORDER: ORD-3004 CASE: other", "ORDER: ORD-3003 CASE: c17",
                  "ORDER: ORD-3004 CASE: c17; ORDER: ORD-3003 CASE: c17"):
        assert parse_suggestion([reply], ["ORD-3004"], {"c17": "ORD-3004"}) == (None, None)


def test_only_the_generated_graph_answer_can_cite_a_note():
    answer = "ORDER: ORD-3004 CASE: c17"
    def parse(payload):
        return parse_suggestion(payload, ["ORD-3004"], {"c17": "ORD-3004"})
    assert parse([{"source": "graph", "text": answer}]) == ("ORD-3004", "Reviewer note on case c17")
    for invalid in ([{"source": "graph", "text": "UNKNOWN", "raw": answer}],
                    [{"source": "session", "text": answer}], ["Do not use " + answer],
                    ["UNKNOWN", answer], [answer + " is unverified."]):
        assert parse(invalid) == (None, None)


def test_no_paid_order_for_requester_cannot_expand_to_account_wide_candidates(monkeypatch):
    import asyncio
    import sys
    from types import SimpleNamespace
    from app import memory

    async def recall(*args, **kwargs):
        return ["ORDER: ORD-3004 CASE: c17"]
    monkeypatch.setitem(sys.modules, "cognee", SimpleNamespace(recall=recall))
    monkeypatch.setattr(memory, "ENABLED", True)
    assert asyncio.run(memory.suggest_order("a@example.com", "my last order", ["ORD-3004"],
                        customer_id="account", paid_orders=[], sources={"c17": "ORD-3004"})) == (None, None)

def test_citation_must_match_the_order_supported_by_its_own_note():
    sources = {"c17": "ORD-3004"}
    assert parse_suggestion(["ORDER: ORD-3003 CASE: c17"], ["ORD-3003", "ORD-3004"], sources) == (None, None)


def test_account_convention_must_resolve_to_one_order_and_agree_with_direct_review():
    from app.memory import supported_sources
    phrase, sender = "my last order", "bill@example.com"
    note = {"case_id": "c1", "type": "feedback", "payload": {"sent_to_cognee": True,
            "text": "At Merchant, 'my last order' means the most recent paid order placed by the requester."}}
    direct = {"case_id": "c2", "type": "review_note", "payload": {
              "sent_to_cognee": True, "order_id": "o1", "order_ref": phrase}}
    def check(events, dates, reviewer=sender):
        return supported_sources(events, "Merchant", sender, phrase, list(zip(("o1", "o2"), dates)), {"c2": reviewer})
    assert check([note], ["2026-01-01", "2026-02-01"]) == {"c1": "o2"}
    assert check([note], ["2026-01-01", "2026-01-01"]) == {}
    assert check([note, direct], ["2026-01-01", "2026-02-01"]) == {}
    assert check([direct], ["2026-01-01", "2026-02-01"], reviewer="other@example.com") == {}
    other = {**note, "payload": {"sent_to_cognee": True, "text": "Nothing to resolve here."}}
    assert check([other], ["2026-01-01", "2026-02-01"]) == {}
