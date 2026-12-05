// The three questions a billing reviewer asks, answered from the receipt alone.
// Pure function: it only rephrases fields the rules and Stripe already produced and never
// decides anything. Words are chosen so a held case never reads as a success.
import { words } from "./lib.js";

// Holds raised after the cash-window check (6): the order was inside the cash window.
const PAST_WINDOW_CHECK = new Set(["over_per_refund_limit", "daily_budget", "balance_below_full"]);

export function answers(r) {
  const clause = r.clause_id ? ` (clause ${r.clause_id})` : "";
  let owed, may;
  switch (r.outcome) {
    case "refunded":
      owed = { text: `Yes${clause}.`, tone: "ok" };
      may = { text: "Yes. The rules authorized this refund.", tone: "ok" };
      break;
    case "replayed":
      owed = { text: "Yes. An entitlement already exists for this charge.", tone: "info" };
      may = { text: "Use the existing entitlement. No second refund is made.", tone: "info" };
      break;
    case "credit_offer_pending":
      owed = r.reason === "credit_requested"
        ? { text: "The customer requested credit. The cash window is still open.", tone: "info" }
        : { text: `Gold customer in the credit-offer window${clause}.`, tone: "neutral" };
      may = { text: "No. A reviewer decides on the credit offer; nothing is issued.", tone: "warn" };
      break;
    case "no_cash_entitlement":
      owed = { text: `No${clause}. Outside the cash-refund window.`, tone: "neutral" };
      may = { text: "No. There is nothing to issue.", tone: "neutral" };
      break;
    default: // held
      owed = PAST_WINDOW_CHECK.has(r.reason)
        ? { text: `Yes, inside the cash window, but it needs a person: ${words(r.reason)}.`, tone: "warn" }
        : { text: `Not established: ${words(r.reason)}.`, tone: "warn" };
      may = { text: `No. ${r.next_action || "A reviewer must resolve it."}`, tone: "warn" };
  }

  const id = r.stripe_refund_id;
  let happened;
  if (r.review_action === "deny") {
    happened = { text: "The reviewer denied this request. Review is closed.", tone: "neutral" };
  } else if (r.outcome === "replayed") {
    happened = { text: id ? `Same refund as before: ${id} (${r.stripe_status ?? "status not recorded"}).` : "The original entitlement was reused. A Stripe refund ID is unavailable.", tone: "info" };
  } else if (r.stripe_status == null) {
    happened = { text: r.outcome === "credit_offer_pending"
      ? "Offer recorded for review. Nothing was sent to Stripe; no cash or credit moved."
      : "Nothing was sent to Stripe. No cash moved.", tone: "neutral" };
  } else if (r.stripe_status === "succeeded") {
    happened = { text: `Stripe confirmed: refund ${id ?? ""} succeeded.`.replace("  ", " "), tone: "ok" };
  } else if (r.stripe_status === "pending") {
    happened = { text: `Stripe accepted refund ${id ?? ""}; settlement is pending.`.replace("  ", " "), tone: "info" };
  } else if (r.stripe_status === "failed") {
    happened = { text: "Stripe reported the refund failed. The reservation was released.", tone: "bad" };
  } else {
    happened = { text: "Stripe's reply is not confirmed. The reservation is kept and no second refund will be made.", tone: "unv" };
  }
  return [
    { q: "Is a cash refund owed?", ...owed },
    { q: "May the agent issue it?", ...may },
    { q: "What actually happened?", ...happened },
  ];
}
