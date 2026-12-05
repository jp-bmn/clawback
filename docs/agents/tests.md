# Task: money-safety tests (Test agent)

**Start:** when `app/ledger.py` and `app/execute.py` are no longer stubs. You may start `tests/test_rules.py` as soon as `app/rules.py` has `decide()`. **Writes:** `tests/` only (not `conftest.py`). **Reviewer:** Jason.

Read `AGENTS.md`, then `docs/PRD.md` sections "Authorization", "Refund once" and "Acceptance tests". Use the fixtures in `tests/conftest.py` (`fake_stripe`, `test_db`, `mongo_client`, `today_budget`). Start the local replica set with `bash scripts/local_mongo.sh` and set `MONGO_TEST_URI`.

## `tests/test_money_safety.py`

1. Two threads for the same entitlement produce one Stripe refund and one budget reservation.
2. Two eligible $45 claims race (two threads) with $45 of budget left: exactly one transaction commits.
3. `fake_stripe.script("connection_error", "succeeded")`: status becomes `unknown`; reconcile's retry with the same key returns the original refund; `len(fake_stripe.refunds) == 1`.
4. A Gold day-45 case never calls Stripe even if the proposal says refund.
5. Inserting `amount_cents = 45.5` is rejected by the schema validator (skip with a reason if validators aren't created in the test database by an app helper).
6. `fake_stripe.script("failed")`: entitlement `failed`, budget reservation released, a `budget_released` event exists, and a second thread does not call Stripe.
7. `fake_stripe.script("requires_action")`: status stored as `unknown`, raw status in the event.

## `tests/test_rules.py` (pure, no database)

8. A redirect from an unverified sender is held as `redirect_blocked`.
9. A lookalike domain registered within 30 days is held as `suspected_impersonation`.
10. The same sender with `lookup_ok = False` is held as `unverified_requester`.
11. A Cognee suggestion that doesn't match a charge owned by the customer is held.
12. Each of: over $200, balance below full, disputed charge, day 31 for a standard customer gets its own reason and no refund decision.

## `tests/test_roles.py`

13. Using `MONGODB_URI_APP` against the Atlas test database, updating a document in `events` is refused. Skip with a clear reason if the variable isn't set.

## Done when

All tests are written, run, and committed; the final reply lists pass/fail/skip counts and the reason for each failure. Don't edit `app/` to make a test pass.
