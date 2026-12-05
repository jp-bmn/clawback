# Clawback front end: design brief

Paste this file into Claude (or any design assistant) and ask for visual designs and CSS/markup that drop into the existing `web/` code. The working UI already exists and is functional but plain. The goal now is a polished, demo-ready look.

## 1. What Clawback is

Clawback lets a billing lead hand a routine refund to an agent without giving the inbox authority to move money. It refunds an eligible charge **once**, to the **original payment method**, and explains every case it holds. It is a **test-mode prototype**: Stripe test mode and synthetic data only.

The UI exists to answer three questions for a billing reviewer, without replaying the case:

1. Is a cash refund owed?
2. May the agent issue it?
3. What actually happened?

It is shown live at a hackathon (Agentic Finance Hack, Payments track) and judged from a shared link, so first impressions on the **judge view** matter most.

## 2. Audiences and screens

| Screen | File | Who | Access |
| --- | --- | --- | --- |
| Judge view | `web/judge/index.html` | Hackathon judges, public link | Read-only, redacted. The only screen shared outside the team |
| Reviewer dashboard | `web/admin/index.html` | Billing reviewer (Joel, Jason) | Private. Can send threads, review, reconcile, add notes |
| Customer portal | `web/portal/index.html` | A customer | Private. Shows only the result of their own request |

The judge view and reviewer dashboard share one layout: a header with a daily budget meter, a queue on the left, and a receipt on the right.

## 3. The moments the design must make obvious

The live demo has three stages. The design should make each one readable in a few seconds on a projector.

1. **Refund.** A verified sender asks for $45 on day 12. Result: **refunded**, with the policy clause and a real Stripe test refund ID and status.
2. **Replay.** A new thread about the same charge. Result: **replayed**. It returns the existing refund; **the budget meter does not move**. Two receipts shown **side by side** (the compare feature) are the key visual.
3. **Hold.** The same sender asks to send a refund to a new bank account. Result: **held, `redirect_blocked`**. Nothing goes to Stripe. The receipt cites the original-payment-method rule and the next action is "verify with the billing contact on file."

Other cases to look distinct but secondary: suspected impersonation (with domain evidence), vague request ("my last order") resolved by Cognee, Gold customer day 45 (credit offer pending, no cash), over $200, balance below the full refund, Stripe result unknown.

## 4. What a receipt contains

Keep **"customer said"**, **"Cognee suggested"** and **"billing record confirms"** visibly separate. The separation is the product's central idea: what someone claimed is never mixed up with what the records prove.

- **Header:** outcome badge, reason, amount, case ID, thread ID, policy version and clause.
- **Next action** callout when a human has to do something.
- **Customer said:** sender, order, remedy, amount, "wants a new destination" (flag in red), the quote.
- **Cognee suggested:** order and its source (for example "reviewer note on case 17"), or "No suggestion". It is a suggestion only; the rules confirm it.
- **Billing record confirms:** verified requester, customer, tier, charge ID and amount, already refunded, remaining balance, paid date, disputed. The reviewer view also shows the billing contact; the judge view hides it. For suspected impersonation: sender domain, closest known domain, edit distance, days since registration.
- **Stripe:** status and refund ID. A warning when execution is **unverified**.
- **Budget after this case:** reserved of cap, remaining, and a meter.
- **Timeline:** event types with timestamps (`proposed`, `decided`, `reserved`, `stripe_result`, `stripe_unreachable`, `reconcile_attempt`, `budget_released`, `reviewed`).

## 5. Vocabulary (use exactly these)

**Outcomes** (one badge style each): `refunded`, `replayed`, `held`, `no_cash_entitlement`, `credit_offer_pending`.

**Hold reasons:** `ambiguous_request`, `redirect_blocked`, `unverified_requester`, `suspected_impersonation`, `charge_unverified`, `disputed`, `balance_below_full`, `over_per_refund_limit`, `daily_budget`.

**Stripe statuses shown to users:** `pending`, `succeeded`, `failed`, `unknown`, or none (no Stripe call). Nothing else is ever displayed.

Colors currently map as: green = refunded/succeeded, blue = replayed/pending, amber = held/unknown, gray = no cash, purple = credit offer, red = failed. These can change, but `held` and `unknown` must never look like success.

## 6. Data the screens receive

The UI is fed by JSON from the API. Designs only need these fields.

**Queue row** (`GET /queue` on the judge app, `GET /admin/queue` on the private app):
```json
{"case_id": "f89e29eb...", "thread_id": "portal-5848d272", "outcome": "held",
 "reason": "over_per_refund_limit", "amount_cents": 25000,
 "stripe_status": null, "created_at": "2026-12-05T19:56:26.451000"}
```

**Receipt** (`GET /receipts/{id}`):
```json
{"case_id": "...", "thread_id": "...", "outcome": "refunded", "reason": "eligible",
 "clause_id": "C1", "policy_version": "v1", "amount_cents": 4500, "next_action": null,
 "said": {"sender_email": "a***@acme-supply.com", "order_ref": "ORD-1001", "remedy": "refund",
          "amount_cents": 4500, "new_destination_requested": false, "quote": "Cracked lamp base"},
 "suggested": {"order_id": "ORD-3004", "source": "reviewer note on case 17"},
 "confirmed": {"verified_requester": true, "customer_id": "cust_acme", "tier": "standard",
               "charge_id": "ch_...", "charge_amount_cents": 4500, "refunded_cents": 0,
               "remaining_cents": 4500, "paid_at": "2026-11-23", "disputed": false,
               "domain_evidence": {"sender_domain": "...", "closest_known_domain": "...",
                                   "edit_distance": 1, "registered_days_ago": 6, "lookup_ok": true}},
 "stripe_status": "succeeded", "stripe_refund_id": "re_...", "execution_verified": true,
 "budget": {"reserved_cents": 4500, "cap_cents": 100000, "remaining_cents": 95500},
 "timeline": [{"type": "reserved", "at": "..."}]}
```

**Budget** (`GET /budget/today`): `{"day": "2026-12-05", "reserved_cents": 4500, "cap_cents": 100000, "remaining_cents": 95500}`

All money is **integer cents** and is formatted as dollars in the UI (`usd()` in `web/shared/lib.js`). Never show a float amount or a computed "savings" number.

## 7. States the designs must cover

- Empty queue ("No cases yet") and no case selected
- Loading and API unreachable (banner above the queue)
- Each outcome, plus Stripe `unknown` with the "execution unverified" warning
- Compare mode with two receipts side by side (Stage 2)
- Replay callout ("no second refund and no second budget reservation")
- Held case with a next-action callout
- Reviewer forms: review (approve/deny, reviewer, reason, optional order ID for ambiguous requests), reconcile button, Cognee note, send-a-thread with a demo-thread picker. Inline success and error messages
- Budget meter at three levels: normal, 80% or more, full
- Narrow screens (the grids collapse to one column below about 980px)

## 8. Hard constraints for any markup or CSS you produce

- **No build step and no dependencies.** Plain HTML, CSS and ES modules. No React, Tailwind, npm or CDN scripts. The Coder workspace has no Node.
- **Do not change how data is rendered.** All API text goes through `h()` in `web/shared/lib.js` using `textContent`, never `innerHTML`, because email text is untrusted. If a design needs new markup, describe the element structure and class names; I will wire them in `web/shared/dashboard.js` and `web/shared/receipt.js`.
- **Keep the judge view read-only.** No buttons, forms or links that write. Reviewer-only controls live only on the reviewer page.
- **Never reveal the billing contact on the judge view.** The sender is masked (`a***@domain`).
- **Customer portal:** no field for payout details. Refunds only go back to the original payment method.
- **Same-origin paths only.** Pages call `/queue`, `/admin/queue`, `/portal/...` on their own origin.
- **Accessible:** do not rely on color alone (badges carry text), 4.5:1 text contrast, keyboard-reachable rows and buttons, readable when projected.
- **Honest copy.** Test mode only. Do not say "fraud prevented", "dollars saved" or imply production money. A held amount is not "fraud dollars saved".

## 9. Current implementation (to restyle)

- `web/shared/style.css`: all styling; CSS variables at the top for color tokens; classes such as `.badge`, `.b-<outcome>`, `.card`, `.col.said|sugg|conf`, `.callout.next|warn|ok`, `.meter`, `.compare-bar`.
- `web/shared/lib.js`: `h()`, `usd()`, `badge()`, `budgetMeter()`, API `call()`.
- `web/shared/receipt.js`: receipt markup.
- `web/shared/dashboard.js`: queue, compare, reviewer actions. Row clicks select a case; checkboxes pick two cases to compare.
- `web/judge/index.html`, `web/admin/index.html`, `web/portal/index.html` plus `web/portal/portal.js`.

Run it: `python -m web.serve --mode judge` (port 8090) and `--mode admin` (port 8001) with the API on 8080 and 8000 (see the PR description for the full commands).

## 10. What I'd like back

1. A visual direction: palette, type, spacing, badge styles, receipt layout, and how the Stage 2 side-by-side compare and the budget meter should look.
2. Mock designs or annotated wireframes for: judge queue plus receipt, compare mode, a held case (`redirect_blocked`), a suspected-impersonation receipt, the reviewer actions, and the customer portal result.
3. A replacement `web/shared/style.css` that keeps the existing class names (or a list of renames and new classes), so I can drop it in. Optional additions to the HTML structure should be described, not assumed.
4. Anything that would make the judge view stronger when someone opens the link cold, with no explanation: a one-line tagline in the header, a legend for outcomes, or an inline "how to read this receipt".

Tone: calm, precise and trustworthy, like a finance back-office tool, not a consumer app and not a "security dashboard". Dense but readable.
