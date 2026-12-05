// Receipt rendering. Shared by the judge (read-only) and admin views.
import { h, usd, words, badge } from "./lib.js";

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

function suggested(r) {
  const s = r.suggested;
  return h("div", { class: "col sugg" }, h("h3", null, "Cognee suggested"),
    s ? kv([["Order", s.order_id], ["Source", s.source]])
      : h("div", { class: "mute" }, "No suggestion"),
    s ? h("div", { class: "mute", style: "margin-top:8px;font-size:12.5px" }, "A suggestion only. The rules confirm it against the billing record.") : null);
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
    ["Already refunded", usd(c.refunded_cents)],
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
  const items = [
    ["Stripe status", called ? badge(r.stripe_status) : badge(null, "no Stripe call")],
    ["Refund ID", r.stripe_refund_id ? h("span", { class: "mono" }, r.stripe_refund_id) : "—"],
  ];
  const warn = called && !r.execution_verified
    ? h("div", { class: "callout warn" }, "Execution unverified: Stripe has not confirmed pending, succeeded or failed. The reservation is kept and no second refund is made.")
    : null;
  return h("div", null, kv(items), warn);
}

function budgetBlock(r) {
  const b = r.budget;
  if (!b) return h("div", { class: "mute" }, "Budget position not available.");
  const pct = Math.min(100, Math.floor((b.reserved_cents * 100) / (b.cap_cents || 100000)));
  return h("div", null,
    h("div", null, `${usd(b.reserved_cents)} reserved of ${usd(b.cap_cents)} · ${usd(b.remaining_cents)} remaining`),
    h("div", { class: "meter", style: "background:#e3e7ee;margin-top:6px" }, h("div", { style: `width:${pct}%;background:#1d5fb4` })));
}

export function renderReceipt(r) {
  const next = r.next_action
    ? h("div", { class: "callout next" }, h("strong", null, "Next action: "), r.next_action) : null;
  const ok = r.outcome === "replayed"
    ? h("div", { class: "callout ok" }, "Replay: this request matches an existing entitlement. No second refund and no second budget reservation.") : null;
  return h("div", { class: "receipt" },
    h("div", { class: "rhead" },
      badge(r.outcome), h("h2", null, words(r.reason)),
      h("span", { class: "amt" }, usd(r.amount_cents))),
    h("div", { class: "mute mono", style: "margin-top:4px" },
      `case ${r.case_id} · thread ${r.thread_id} · policy ${r.policy_version || "—"}${r.clause_id ? ` · clause ${r.clause_id}` : ""}`),
    next, ok,
    ...(r.notes || []).map(note => h("div", { class: "callout" }, note)),
    h("div", { class: "grid3", style: "margin-top:12px" }, said(r), suggested(r), confirmed(r)),
    h("div", { class: "grid2", style: "margin-top:14px" },
      h("div", null, h("h3", null, "Stripe"), stripeBlock(r)),
      h("div", null, h("h3", null, "Budget after this case"), budgetBlock(r))),
    h("h3", { style: "margin-top:14px" }, "Timeline"),
    r.timeline?.length
      ? h("ol", { class: "timeline" }, r.timeline.map((e) => h("li", null, h("span", { class: "mono" }, e.type), " ", h("span", { class: "mute" }, e.at))))
      : h("div", { class: "mute" }, "No events recorded."));
}
