// Shared helpers for the Clawback UI. No build step, no dependencies.
// Everything from the API is rendered with textContent (via h()), never innerHTML:
// email text and names are untrusted.

export function h(tag, props, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === "class") el.className = v;
    else if (k.startsWith("on") && typeof v === "function") el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) {
    if (kid == null || kid === false) continue;
    el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  }
  return el;
}

export const $ = (sel, root = document) => root.querySelector(sel);

// Money is integer cents everywhere; format without floating point.
export function usd(cents) {
  if (!Number.isInteger(cents)) return "—";
  const abs = Math.abs(cents);
  const dollars = Math.trunc(abs / 100).toLocaleString("en-US");
  return `${cents < 0 ? "-" : ""}$${dollars}.${String(abs % 100).padStart(2, "0")}`;
}

export const words = (s) => (s == null ? "—" : String(s).replace(/_/g, " "));

export function badge(value, label) {
  const v = value == null ? "none" : String(value);
  return h("span", { class: `badge b-${v.replace(/[^a-z_]/g, "")}` }, label ?? words(value ?? "no call"));
}

// Stripe result badge. "unknown" is shown as "unverified": Stripe's reply was not confirmed,
// which is neither a hold nor a success.
export function stripeBadge(status) {
  if (status == null) return h("span", { class: "mute" }, "—");
  if (status === "unknown") return h("span", { class: "badge b-unverified", title: "Stripe's reply is not confirmed" }, "⚠ unverified");
  return badge(status);
}

// A refund decision is only as good as Stripe's confirmation: never show it as plain "refunded"
// until Stripe has said pending, succeeded or failed.
export function outcomeBadge(outcome, stripeStatus) {
  const unconfirmed = (outcome === "refunded" || outcome === "replayed") && stripeStatus === "unknown";
  if (unconfirmed) return h("span", { class: "badge b-unverified", title: "Decided to refund; Stripe has not confirmed" }, `⚠ ${words(outcome)} · unverified`);
  if (outcome === "refunded" && stripeStatus === "failed") return h("span", { class: "badge b-failed" }, "refund failed");
  return badge(outcome);
}

export function shortId(id) {
  const s = String(id ?? "");
  return s.length > 10 ? s.slice(0, 8) : s;
}

export function when(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return isNaN(d) ? String(iso) : d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

// Same-origin JSON call. FastAPI errors carry {detail}; surface it.
export async function call(method, path, body) {
  const res = await fetch(path, {
    method,
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body ? JSON.stringify(body) : undefined,
  });
  let data = null;
  try { data = await res.json(); } catch { /* empty body */ }
  if (!res.ok) {
    const d = data && data.detail;
    const err = new Error(typeof d === "string" ? d : d ? JSON.stringify(d) : `${res.status} ${res.statusText}`);
    err.status = res.status;
    throw err;
  }
  return data;
}

export const enc = encodeURIComponent;

export function budgetMeter(b) {
  const reserved = b?.reserved_cents ?? 0;
  const cap = b?.cap_cents || 100000;
  const pct = Math.min(100, Math.floor((reserved * 100) / cap));
  const cls = pct >= 100 ? "full" : pct >= 80 ? "warn" : "";
  return h("div", { class: "budget", id: "budget" },
    h("div", { class: "label" },
      h("span", null, `Daily budget ${b?.day ?? ""}`),
      h("span", null, b ? `${usd(reserved)} reserved · ${usd(b.remaining_cents ?? cap - reserved)} left of ${usd(cap)}` : "loading…")),
    h("div", { class: `meter ${cls}` }, h("div", { style: `width:${pct}%` })));
}
