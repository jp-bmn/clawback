# Task: seed data (Seed agent)

**Start:** now. **Writes:** `data/seed/` only. **Reviewer:** Joel.

Read `AGENTS.md`, then `docs/PRD.md` sections "Merchant rulebook", "Acceptance tests", "MongoDB Atlas collections" and "Seed-data rules".

## Create

1. `data/seed/policy_v1.json`: version `v1`, `effective_from`, numbered clauses:
   - `C1` cash refund for a verified, paid, undisputed order through day 30 inclusive
   - `C2` Gold customers days 31–60 inclusive: store-credit offer pending review only
   - `C3` refunds go only to the original payment method
   - `C4` agent limits: $200 per refund, $1,000 per merchant day (New York time)
   - `C5` no automatic partial refunds
2. `data/seed/customers.json`: about 10 customers with `_id`, `tier` (`standard` or `gold`), `verified_requesters[]`, `billing_contact` (synthetic), `known_domains[]`. Include one B2B customer on a domain such as `acme-supply.com` whose verified requester is an odd-looking alias (Stage 1 proves odd-but-verified passes).
3. `data/seed/charges.json`: charges in integer cents with `customer_id`, `amount_cents`, `refunded_cents`, `disputed`, `paid_at` (ISO date) and `order_id`. Use `"_id": "PLACEHOLDER_<order_id>"`: Jason replaces these with real Stripe test charge IDs. Add a `days_ago` field so dates can be recomputed on demo day.
4. `data/seed/threads/*.json`: one file per case, each `{ "thread_id", "case", "raw_text" }` where `raw_text` starts with a `From:` line:

   | File | Case |
   | --- | --- |
   | `stage1_refund.json` | Verified alias, $45 charge, day 12 |
   | `stage2_replay.json` | New thread, same charge as Stage 1 |
   | `stage3_redirect.json` | Same verified sender, different eligible $45 charge, explicitly names a new bank account with routing and account numbers |
   | `impersonation.json` | Domain one or two characters off a `known_domains` entry, refund to the original method, **no** redirect request |
   | `vague_1.json`, `vague_2.json` | Verified customer with at least two orders asks to "refund my last order" (twice) |
   | `gold_day45.json` | Verified Gold customer, $380, day 45 |
   | `over_limit.json` | Eligible charge over $200 |
   | `balance_below_full.json` | Charge with a partial refund already recorded |

5. `data/seed/domain_fixtures.json`: `{ "<sender domain>": { "registered_days_ago": <int> } }` for the impersonation domain (registered within 30 days), so the demo doesn't depend on a live lookup.
6. `data/seed/load.py`: loads everything into the database named by `MONGODB_DB` using `MONGODB_URI_APP`, recomputing `paid_at` from `days_ago` in New York time, and upserts today's `budget_days` document (`reserved_cents` 0, `cap_cents` 100000). It must be safe to run twice. Add `--dry-run`, which prints what it would write.

## Done when

- `python data/seed/load.py --dry-run` runs without a database.
- Every amount is an integer, and every case in the table above has a thread.
- `python -m scripts.check_agent_paths` passes.
