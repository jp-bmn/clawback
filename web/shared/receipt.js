// Receipt rendering. Shared by the judge (read-only) and admin views.
import { h, usd, words, badge, outcomeBadge, stripeBadge } from "./lib.js";
import { answers } from "./answers.js";

const kv = (rows) =>
  h("dl", { class: "kv" }, rows.filter(Boolean).flatMap(([k, v]) => [h("dt", null, k), h("dd", null, v ?? "—")]));

const yesNo = (v) => (v == null ? "—" : v ? "yes" : "no");

function contact(c) {
  if (!c) return null;
  if (typeof c === "string") return c;
  return [c.name, c.email && `<${c.email}>`, c.phone].filter(Boolean).join(" ");
}

function said(r) {
  const s = r.said || {};
  return h("div", { class: "col said" }, h("h3", null, "Customer said"),
    kv([
      ["Sender", s.sender_email],
      ["Order", s.order_ref],
      ["Remedy", s.remedy],
      ["Amount", s.amount_cents == null ? "—" : usd(s.amount_cents)],
      ["New destination", s.new_destination_requested ? h("span", { class: "flag" }, "yes — blocked by policy") : yesNo(s.new_destination_requested)],
    ]),
    s.quote ? h("blockquote", null, s.quote) : null);
}

// Cognee's suggestion is a hint, never proof. Empty: one quiet line. Present: its own panel.
function suggestion(r) {
  const s = r.suggested;
  if (!s) return h("div", { class: "chip-row" }, h("span", { class: "chip" }, "Cognee: no suggestion"));
  return h("div", { class: "col sugg", style: "margin-top:12px" }, h("h3", null, "Cognee suggested"),
    kv([["Order", s.order_id], ["Source", s.source]]),
    h("div", { class: "mute", style: "margin-top:8px;font-size:12.5px" }, "A suggestion only. The rules confirm it against the billing record."));
}

function confirmed(r) {
  const c = r.confirmed || {};
  const d = c.domain_evidence;
  const rows = [
    ["Verified requester", yesNo(c.verified_requester)],
    ["Customer", c.customer_id],
    ["Tier", c.tier],
    ["Order", c.order_id],
    ["Charge", c.charge_id],
    ["Charge amount", c.charge_amount_cents == null ? "—" : usd(c.charge_amount_cents)],
    ["Already refunded", c.refunded_cents == null ? "—" : usd(c.refunded_cents)],
    ["Remaining at decision", c.remaining_cents == null ? "—" : usd(c.remaining_cents)],
    ["Paid", c.paid_at ? String(c.paid_at).slice(0, 10) : "—"],
    ["Disputed", yesNo(c.disputed)],
    c.billing_contact ? ["Billing contact", contact(c.billing_contact)] : null,
  ];
  const domain = d && h("div", { style: "margin-top:10px" }, h("h3", null, "Domain evidence"),
    kv([
      ["Sender domain", d.sender_domain],
      ["Closest known", d.closest_known_domain],
      ["Edit distance", d.edit_distance],
      ["Registered", d.registered_days_ago == null ? "unknown (lookup counts for nothing)" : `${d.registered_days_ago} days ago`],
      ["Lookup ok", yesNo(d.lookup_ok)],
    ]));
  return h("div", { class: "col conf" }, h("h3", null, "Billing record confirms"), kv(rows), domain);
}

function stripeBlock(r) {
  const called = r.stripe_status != null;
  return kv([
    ["Stripe status", called ? stripeBadge(r.stripe_status) : badge(null, "no Stripe call")],
    ["Refund ID", r.stripe_refund_id ? h("span", { class: "mono" }, r.stripe_refund_id) : "—"],
  ]);
}

function budgetBlock(r) {
  const b = r.budget;
  if (!b) return h("div", { class: "mute" }, "Budget position not available.");
  const pct = Math.min(100, Math.floor((b.reserved_cents * 100) / (b.cap_cents || 100000)));
  return h("div", null,
    h("div", null, `${usd(b.reserved_cents)} reserved of ${usd(b.cap_cents)} · ${usd(b.remaining_cents)} remaining`),
    h("div", { class: "meter", style: "background:#e3e7ee;margin-top:6px" }, h("div", { style: `width:${pct}%;background:#1d5fb4` })));
}

// One distinct, loud state for "Stripe has not confirmed". Not an amber hold, never a success.
function stripeState(r) {
  if (r.stripe_status === "unknown") {
    return h("div", { class: "callout unv", role: "status" },
      h("strong", null, "⚠ Stripe's reply is not confirmed. "),
      "The reservation is kept and no second refund will be made. Reconciling retries Stripe with the same idempotency key and can recover the original refund; it cannot start a new one.");
  }
  if (r.stripe_status === "failed") {
    return h("div", { class: "callout warn", role: "status" },
      h("strong", null, "Stripe reported this refund failed. "),
      "The budget reservation was released. Later requests on this charge come back as replays, and a human reset is needed to retry.");
  }
  if (r.outcome === "replayed") {
    return h("div", { class: "callout ok" }, h("strong", null, "Replay. "), "This request matches an existing entitlement: no second refund and no second budget reservation.");
  }
  return null;
}

export function renderReceipt(r) {
  const next = r.next_action
    ? h("div", { class: "callout next" }, h("strong", null, "Next action: "), r.next_action) : null;
  return h("div", { class: "receipt" },
    h("div", { class: "rhead" },
      outcomeBadge(r.outcome, r.stripe_status), h("h2", null, words(r.reason)),
      h("span", { class: "amt" }, usd(r.amount_cents))),
    h("div", { class: "mute mono", style: "margin-top:4px" },
      `case ${r.case_id} · thread ${r.thread_id} · policy ${r.policy_version || "—"}${r.clause_id ? ` · clause ${r.clause_id}` : ""}`),
    h("div", { class: "answers" }, answers(r).map((a) =>
      h("div", { class: `answer t-${a.tone}` }, h("div", { class: "q" }, a.q), h("div", { class: "a" }, a.text)))),
    next,
    ...(r.notes || []).map(note => h("div", { class: "callout" }, note)),
    stripeState(r),
    h("div", { class: "grid2", style: "margin-top:12px" }, said(r), confirmed(r)),
    suggestion(r),
    h("div", { class: "grid2", style: "margin-top:14px" },
      h("div", null, h("h3", null, "Stripe"), stripeBlock(r)),
      h("div", null, h("h3", null, "Budget after this case"), budgetBlock(r))),
    h("details", { class: "timeline-box" },
      h("summary", null, `Timeline (${r.timeline?.length ?? 0} events)`),
      r.timeline?.length
        ? h("ol", { class: "timeline" }, r.timeline.map((e) => h("li", null, h("span", { class: "mono" }, e.type), " ", h("span", { class: "mute" }, e.at))))
        : h("div", { class: "mute" }, "No events recorded.")));
}

// ---- Stage 2: what the two receipts prove about a replay -----------------------------------

const count = (r, types) => (r.timeline || []).filter((e) => types.includes(e.type)).length;
const STRIPE_EVENTS = ["stripe_result", "stripe_unreachable"];

// `original` is the case that made the refund; `replay` is the later request about the same charge.
export function deltaStrip(original, replay) {
  const sameCharge = original.confirmed?.charge_id && original.confirmed.charge_id === replay.confirmed?.charge_id;
  const idA = original.stripe_refund_id, idB = replay.stripe_refund_id;
  const sameRefund = idA && idB ? idA === idB : null;
  const resA = count(original, ["reserved"]), resB = count(replay, ["reserved"]);
  const stripeA = count(original, STRIPE_EVENTS), stripeB = count(replay, STRIPE_EVENTS);
  const proven = original.outcome === "refunded" && replay.original_case_id === original.case_id && replay.outcome === "replayed" && sameCharge && sameRefund === true && resB === 0 && stripeB === 0 && resA >= 1;

  const row = (label, a, b, same) => h("tr", null,
    h("td", null, label), h("td", null, a), h("td", null, b),
    h("td", { class: same === true ? "same" : same === false ? "diff" : "mute" }, same === true ? "same" : same === false ? "different" : "—"));
  return h("div", { class: "card delta" },
    proven
      ? h("div", { class: "callout ok" }, h("strong", null, "Replay confirmed. "), "Same charge and Stripe refund ID. The replay recorded no additional reservation or processor result.")
      : h("div", { class: "callout next" }, "These receipts do not by themselves prove a replay. Compare the rows below."),
    h("table", null,
      h("thead", null, h("tr", null, h("th", null, ""), h("th", null, "Original"), h("th", null, "Second request"), h("th", null, ""))),
      h("tbody", null,
        row("Charge", original.confirmed?.charge_id ?? "—", replay.confirmed?.charge_id ?? "—", sameCharge ? true : original.confirmed?.charge_id ? false : null),
        row("Stripe refund ID", idA ?? "—", idB ?? "—", sameRefund),
        row("Budget reservations recorded", String(resA), String(resB), resA === resB),
        row("Stripe results recorded", String(stripeA), String(stripeB), stripeA === stripeB))));
}
