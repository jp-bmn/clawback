// Customer portal. A customer sees the result of their request, never the billing record.
// Refunds always go to the original payment method; there is no payout field on purpose.
import { h, $, call, enc, usd, badge, words } from "../shared/lib.js";

const customer = $("#customer"), order = $("#order");

async function loadCustomers() {
  const list = await call("GET", "/portal/customers");
  customer.replaceChildren(...list.map((c) => h("option", { value: c.customer_id }, c.name)));
  await onCustomer();
}

async function onCustomer() {
  const id = customer.value;
  if (!id) return;
  const [orders] = await Promise.all([call("GET", `/portal/customers/${enc(id)}/orders`), loadHistory(id)]);
  order.replaceChildren(...orders.map((o) =>
    h("option", { value: o.order_id }, `${o.order_id} · ${usd(o.amount_cents)}${o.paid_at ? ` · paid ${String(o.paid_at).slice(0, 10)}` : ""}`)));
}

async function loadHistory(id) {
  const rows = await call("GET", `/portal/customers/${enc(id)}/requests`);
  $("#history").replaceChildren(rows.length
    ? h("table", null,
        h("thead", null, h("tr", null, h("th", null, "Order"), h("th", null, "Outcome"), h("th", null, "Reason"))),
        h("tbody", { style: "cursor:default" }, rows.map((r) =>
          h("tr", null, h("td", null, r.order_id ?? "—"), h("td", null, badge(r.outcome)), h("td", null, words(r.reason))))))
    : h("div", { class: "mute" }, "No requests yet."));
}

function result(r, ms) {
  const lines = [
    ["Outcome", badge(r.outcome)],
    ["Why", words(r.reason)],
    r.amount_cents ? ["Amount", usd(r.amount_cents)] : null,
    r.stripe_status ? ["Refund status", badge(r.stripe_status)] : null,
    r.stripe_refund_id ? ["Refund ID", h("span", { class: "mono" }, r.stripe_refund_id)] : null,
  ].filter(Boolean);
  return h("div", { class: "card" },
    h("h2", null, "Result"),
    h("dl", { class: "kv" }, lines.flatMap(([k, v]) => [h("dt", null, k), h("dd", null, v)])),
    r.next_action ? h("div", { class: "callout next" }, h("strong", null, "Next step: "), r.next_action) : null,
    r.stripe_status && !r.execution_verified
      ? h("div", { class: "callout warn" }, "We could not confirm this refund with the payment processor yet. We will not pay twice.") : null,
    ms != null ? h("div", { class: "mute", style: "font-size:12.5px" }, `Decided in ${ms} ms`) : null);
}

$("#form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const btn = $("#submit"), msg = $("#msg");
  btn.disabled = true; msg.className = "msg"; msg.textContent = "Working…";
  try {
    const res = await call("POST", "/portal/requests", {
      customer_id: customer.value, order_id: order.value,
      remedy: $("#remedy").value, message: $("#message").value,
    });
    msg.textContent = "";
    $("#result").replaceChildren(result(res.receipt, res.decision_ms));
    await loadHistory(customer.value);
  } catch (err) { msg.className = "msg err"; msg.textContent = err.message; }
  finally { btn.disabled = false; }
});
customer.addEventListener("change", () => onCustomer().catch((e) => { $("#msg").className = "msg err"; $("#msg").textContent = e.message; }));
loadCustomers().catch((e) => { $("#msg").className = "msg err"; $("#msg").textContent = `Cannot reach the API: ${e.message}`; });
