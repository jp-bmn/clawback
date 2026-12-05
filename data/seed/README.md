# Seed data

Synthetic data for the Clawback demo. Fictional merchant (Fernhill Goods Co.), USD, Stripe test mode only.

| File | Contents |
| --- | --- |
| `merchant.json` | One merchant |
| `policy_v1.json` | Policy v1: clauses C1-C6 (cash through day 30, Gold credit offer days 31-60, original payment method only, $200 per refund, $1,000 per day, full refund only) |
| `customers.json` | 10 customers with `tier`, `verified_requesters`, `known_domains` and a private `billing_contact` |
| `charges.json` | 15 charges in integer cents. `paid_days_ago` is turned into `paid_at` (New York time) when loaded |
| `threads/*.json` | One demo thread per case. Post `{thread_id, raw_text}` to `POST /threads`. `expected` and `fixtures` are answer keys for tests and demos; the app must not read `expected` |
| `load_seed.py` | Loader (`MONGODB_URI_APP`, optional `MONGODB_DB`, default `clawback`) |

## Cases

| Thread | Sender | Charge | Expected |
| --- | --- | --- | --- |
| `stage1_refund` | verified plus-alias, Harbor & Finch | ORD-1001, $45, day 12 | refunded (C1) |
| `stage2_replay` | second verified requester, same customer | ORD-1001 | replayed; budget unchanged |
| `stage3_redirect` | same sender as Stage 1 | ORD-1002, $45, day 9, new bank account named | held: `redirect_blocked` |
| `impersonation` | `northwindoutfiters.example` (1 edit from known domain), registered 6 days ago (fixture) | ORD-2001, $60 | held: `suspected_impersonation` |
| `vague_1_held` | Priya, Tidewater Books (2 orders) | "my last order" | held: `ambiguous_request`; reviewer note in `expected` |
| `vague_2_resolved` | Marcus, Tidewater Books (2 orders) | "my last order" -> ORD-3004, $38 | refunded after Cognee suggests it from the note |
| `gold_day45` | Gold, Brightwater Studio | ORD-4001, $380, day 45 | `credit_offer_pending` (C2) |
| `over_200` | Copperline | ORD-5001, $250, day 10 | held: `over_per_refund_limit` |
| `balance_below_full` | Juniper Labs | ORD-6001, $120 with $50 already refunded | held: `balance_below_full` |

## Stripe charges

This folder does not create Stripe charges. Each entry in `charges.json` has `"stripe_charge_id": "REPLACE_WITH_STRIPE_TEST_CHARGE_ID"`. Create test charges during the event and paste each ID into that field. Charges that need it for the demo: `stage1_charge`, `stage3_charge`, `impersonation_charge`, `vague_marcus_last` (and the rest if you run their cases).

## Loading

```
python data/seed/load_seed.py --dry-run             # validate only
python data/seed/load_seed.py --allow-placeholders  # local dev: charge _id = placeholder_<seed_key>
python data/seed/load_seed.py                       # refuses placeholder Stripe IDs
```

Needs `pymongo` (not required for `--dry-run`). Re-running is safe: policies, customers and threads are replaced; `charges` and today's `budget_days` are only inserted if missing, so refunded balances and reservations are never reset. The loader never writes `events`, `entitlements` or `cases`.
