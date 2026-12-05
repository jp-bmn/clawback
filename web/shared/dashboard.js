// Queue + receipt dashboard. body[data-mode] is "judge" (read-only, redacted, port 8080 API)
// or "admin" (private API on port 8000: submit threads, review, reconcile, feedback).
import { h, $, call, enc, usd, words, shortId, when, budgetMeter, outcomeBadge, stripeBadge } from "../shared/lib.js";
import { renderReceipt, deltaStrip } from "../shared/receipt.js";

const MODE = document.body.dataset.mode;
const ADMIN = MODE === "admin";
const POLL_MS = 5000;

const api = ADMIN
  ? {
      queue: () => call("GET", "/admin/queue"),
      receipt: async (id) => (await call("GET", `/admin/receipts/${enc(id)}`)).receipt,
    }
  : {
      queue: () => call("GET", "/queue"),
      receipt: (id) => call("GET", `/receipts/${enc(id)}`),
    };

const state = { rows: [], current: null, compare: new Set(), comparing: false, detailVersion: 0 };

// ---------------------------------------------------------------- budget

async function refreshBudget() {
  try {
    const b = await call("GET", "/budget/today");
    $("#budget").replaceWith(budgetMeter(b));
  } catch (e) { /* keep the last meter; the queue shows connection errors */ }
}

// ---------------------------------------------------------------- queue

function connMessage(e) {
  if (e.status === 401 || e.status === 403) {
    return "The private API requires an admin token. Set ADMIN_TOKEN in the environment of `python -m web.serve --mode admin` (same value as the API) and restart it.";
  }
  if (e.status === 503) return `The private API refused the request: ${e.message}`;
  if (e.status === 502) return e.message;
  return `Cannot reach the API: ${e.message}`;
}

function queueTable() {
  if (!state.rows.length) return h("div", { class: "empty" }, "No cases yet.");
  return h("table", null,
    h("thead", null, h("tr", null,
      h("th", null, ""),
      h("th", null, "Time"), h("th", null, "Outcome"), h("th", null, "Reason"),
      h("th", { class: "right" }, "Amount"), h("th", null, "Stripe"), h("th", null, "Case"))),
    h("tbody", null, state.rows.map((r) => {
      const sel = state.current === r.case_id;
      return h("tr", { class: sel ? "sel" : "", onclick: () => select(r.case_id) },
        h("td", { onclick: (e) => e.stopPropagation() },
          h("input", {
            type: "checkbox", title: "Select two cases to compare side by side",
            checked: state.compare.has(r.case_id) || null,
            onchange: (e) => toggleCompare(r.case_id, e.target.checked),
          })),
        h("td", { class: "mute" }, when(r.created_at)),
        h("td", null, outcomeBadge(r.outcome, r.stripe_status)),
        h("td", null, words(r.reason)),
        h("td", { class: "right" }, usd(r.amount_cents)),
        h("td", null, r.outcome === "replayed" && !r.stripe_status ? h("span", { class: "mute" }, "existing refund") : stripeBadge(r.stripe_status)),
        h("td", { class: "mono mute" }, shortId(r.case_id)));
    })));
}

function paintQueue() {
  $("#queue").replaceChildren(queueTable());
  $("#count").textContent = state.rows.length ? `(${state.rows.length})` : "";
}

async function refreshQueue() {
  try {
    state.rows = await api.queue();
    $("#conn").textContent = "";
  } catch (e) {
    $("#conn").textContent = connMessage(e);
  }
  paintQueue();
}

// ---------------------------------------------------------------- receipts

async function select(caseId) {
  state.current = caseId;
  state.comparing = false;
  $("#detail").replaceChildren(h("div", { class: "mute" }, "Loading receipt…"));
  paintQueue();
  await paintDetail(true);
}

async function paintDetail(rebuildActions) {
  const panel = $("#detail");
  if (state.comparing) return paintCompare();
  const version = ++state.detailVersion;
  if (!state.current) {
    panel.replaceChildren(h("div", { class: "empty" }, "Select a case to see its receipt."));
    return;
  }
  const caseId = state.current;
  let receipt;
  try { receipt = await api.receipt(caseId); }
  catch (e) {
    if (version === state.detailVersion) panel.replaceChildren(h("div", { class: "msg err" }, `Could not load receipt: ${e.message}`));
    return;
  }
  if (version !== state.detailVersion || receipt.case_id !== caseId) return;
  let body = $("#receipt-body");
  if (!body || rebuildActions) {
    panel.replaceChildren(h("div", { class: "card" }, h("div", { id: "receipt-body" }), h("div", { id: "replay-link" })),
      ADMIN ? h("div", { id: "actions" }) : null);
    body = $("#receipt-body");
  }
  body.replaceChildren(renderReceipt(receipt));
  $("#replay-link").replaceChildren(...(receipt.outcome === "replayed" ? [replayLink(receipt)] : []));
  if (ADMIN) {
    const controls = $("#actions");
    const actionKey = JSON.stringify([caseId, receipt.outcome, receipt.reason, receipt.review_action,
      receipt.stripe_status, receipt.original_case_id]);
    if (controls.dataset.actionKey !== actionKey) {
      controls.replaceChildren(...actions(receipt));
      controls.dataset.actionKey = actionKey;
    }
  }
}

// ---------------------------------------------------------------- compare (Stage 2)

function updateToolbar() {
  const n = state.compare.size;
  $("#compare-btn").disabled = n !== 2;
  $("#compare-note").textContent = n === 0 ? "Tick two cases to compare them side by side." : n === 1 ? "Tick one more case." : "Ready to compare.";
}

function toggleCompare(id, on) {
  if (on) state.compare.add(id); else state.compare.delete(id);
  if (state.comparing) {
    state.comparing = false;
    paintDetail(true);
  }
  if (state.compare.size > 2) { // keep the two most recent picks
    const [first] = state.compare; state.compare.delete(first);
  }
  updateToolbar();
  paintQueue();
}

function startCompare() {
  if (state.compare.size !== 2) return;
  state.comparing = true;
  paintCompare();
}

function closeCompare() {
  state.comparing = false;
  state.compare.clear();
  updateToolbar();
  paintQueue();
  paintDetail(true);
}

function replayLink(replay) {
  if (!replay.original_case_id) return h("div", { class: "mute" }, "Original case unavailable.");
  return h("button", { onclick: () => {
    state.compare = new Set([replay.original_case_id, replay.case_id]);
    updateToolbar();
    paintQueue();
    startCompare();
  } }, "Compare with the original refund");
}

async function paintCompare() {
  const version = ++state.detailVersion;
  const ids = [...state.compare];
  $("#detail").replaceChildren(h("div", { class: "mute" }, "Loading comparison…"));
  let receipts;
  try { receipts = await Promise.all(ids.map((id) => api.receipt(id))); }
  catch (e) {
    if (version !== state.detailVersion) return;
    $("#detail").replaceChildren(h("div", { class: "msg err" }, `Could not load receipts: ${e.message}`),
      h("button", { class: "sec", onclick: closeCompare }, "Close"));
    return;
  }
  if (version !== state.detailVersion) return;
  // Original refund on the left, the later request on the right.
  receipts.sort((a, b) => (a.outcome === "replayed") - (b.outcome === "replayed"));
  const [left, right] = receipts;
  const isReplayPair = right.outcome === "replayed" && right.original_case_id === left.case_id && left.outcome === "refunded";
  $("#detail").replaceChildren(
    h("div", { class: "compare-bar" }, h("strong", null, "Side by side"),
      h("button", { class: "sec", onclick: closeCompare }, "Close")),
    isReplayPair ? deltaStrip(left, right) : null,
    h("div", { class: "grid2" }, receipts.map((r, i) => h("div", { class: "card" },
      h("div", { class: "mute", style: "font-size:12px;margin-bottom:6px" }, isReplayPair ? (i === 0 ? "ORIGINAL REQUEST" : "SECOND REQUEST") : `CASE ${i + 1}`),
      renderReceipt(r)))));
}

// ---------------------------------------------------------------- admin actions

function reviewerName() { return localStorage.getItem("clawback.reviewer") || ""; }

function actions(r) {
  const out = [];
  const needsReview = r.review_action !== "deny" && (r.outcome === "held" || r.outcome === "credit_offer_pending");
  const refundCaseId = r.outcome === "replayed" ? r.original_case_id : r.outcome === "refunded" ? r.case_id : null;
  const canReconcile = refundCaseId && ["unknown", "pending"].includes(r.stripe_status);

  if (needsReview) out.push(reviewForm(r));
  if (canReconcile) out.push(reconcileCard(refundCaseId, r.stripe_status));
  if (needsReview) out.push(feedbackForm(r));
  return out;
}

function msgBox() { return h("div", { class: "msg" }); }
function setMsg(box, text, ok) { box.className = `msg ${ok ? "ok" : "err"}`; box.textContent = text; }

async function runAction(box, fn, okText) {
  try {
    await fn();
    setMsg(box, okText, true);
    await Promise.all([refreshQueue(), refreshBudget()]);
    await paintDetail(true);
  } catch (e) { setMsg(box, e.message, false); }
}

function reviewForm(r) {
  const box = msgBox();
  const f = h("form", { class: "f", onsubmit: (e) => {
    e.preventDefault();
    const v = Object.fromEntries(new FormData(e.target));
    localStorage.setItem("clawback.reviewer", v.reviewer);
    const body = { action: v.action, reviewer: v.reviewer.trim(), reason: v.reason.trim() };
    if (v.order_id && v.order_id.trim()) body.order_id = v.order_id.trim();
    runAction(box, () => call("POST", `/cases/${enc(r.case_id)}/review`, body), "Review recorded.");
  } },
    h("div", { class: "grid2" },
      h("label", null, "Action", h("select", { name: "action" }, h("option", { value: "approve" }, "Approve"), h("option", { value: "deny" }, "Deny"))),
      h("label", null, "Reviewer", h("input", { name: "reviewer", required: true, value: reviewerName(), placeholder: "your name" }))),
    r.reason === "ambiguous_request"
      ? h("label", null, "Order the customer meant (order ID)", h("input", { name: "order_id", placeholder: "e.g. ORD-3002" })) : null,
    h("label", null, "Reason (recorded in the event log)", h("input", { name: "reason", required: true })),
    h("div", { class: "row" }, h("button", { type: "submit" }, "Record review")),
    h("div", { class: "mute", style: "font-size:12.5px" }, "A reviewer cannot redirect a refund, exceed the remaining balance or pay twice. The server refuses those."),
    box);
  return h("div", { class: "card" }, h("h2", null, "Review this case"), f);
}

function reconcileCard(caseId, status) {
  const box = msgBox();
  return h("div", { class: "card" }, h("h2", null, status === "pending" ? "Stripe refund is pending" : "Stripe result is unknown"),
    h("div", { class: "mute" }, status === "pending" ? "Check whether Stripe has finished processing this refund." : "Retry the original operation using its existing idempotency key."),
    h("div", { class: "row", style: "margin-top:8px" },
      h("button", { onclick: () => runAction(box, () => call("POST", `/cases/${enc(caseId)}/reconcile`), "Refund status refreshed.") }, status === "pending" ? "Refresh Stripe status" : "Reconcile")),
    box);
}

function feedbackForm(r) {
  const box = msgBox();
  return h("div", { class: "card" }, h("h2", null, "Note for Cognee"),
    h("form", { class: "f", onsubmit: (e) => {
      e.preventDefault();
      const v = Object.fromEntries(new FormData(e.target));
      localStorage.setItem("clawback.reviewer", v.reviewer);
      runAction(box, async () => { await call("POST", `/cases/${enc(r.case_id)}/feedback`, { reviewer: v.reviewer.trim(), text: v.text.trim() }); e.target.reset(); }, "Note saved.");
    } },
      h("label", null, "Reviewer", h("input", { name: "reviewer", required: true, value: reviewerName() })),
      h("label", null, "Note (suggests, never authorizes)", h("textarea", { name: "text", required: true, style: "min-height:60px", placeholder: "At <customer>, 'my last order' means …" })),
      h("div", { class: "row" }, h("button", { class: "sec", type: "submit" }, "Save note")),
      box));
}

// ---------------------------------------------------------------- admin: send a thread

async function threadCard() {
  let demos = [];
  try { demos = await call("GET", "/demo/threads"); } catch { /* served only by web.serve */ }
  const box = msgBox();
  const idIn = h("input", { name: "thread_id", required: true, placeholder: "thread id" });
  const text = h("textarea", { name: "raw_text", required: true, placeholder: "From: sender@example.com\n\nPlease refund …" });
  const pick = h("select", { onchange: (e) => {
    const d = demos[Number(e.target.value)];
    if (d) { idIn.value = d.thread_id; text.value = d.raw_text; }
  } }, h("option", { value: "" }, demos.length ? "Load a demo thread…" : "No demo threads available"),
    demos.map((d, i) => h("option", { value: i }, `${d.case} (${d.thread_id})`)));
  const form = h("form", { class: "f", onsubmit: async (e) => {
    e.preventDefault();
    const btn = $("button", e.target); btn.disabled = true; setMsg(box, "Working…", true);
    try {
      const res = await call("POST", "/threads", { thread_id: idIn.value.trim(), raw_text: text.value });
      const id = res.receipt?.case_id;
      setMsg(box, `Decided in ${res.decision_ms} ms: ${words(res.receipt?.outcome)}${res.receipt?.reason ? ` (${words(res.receipt.reason)})` : ""}.`, true);
      await Promise.all([refreshQueue(), refreshBudget()]);
      if (id) await select(id);
    } catch (err) { setMsg(box, err.message, false); }
    finally { btn.disabled = false; }
  } }, pick, idIn, text, h("div", { class: "row" }, h("button", { type: "submit" }, "Send thread")), box);
  $("#thread-slot").replaceChildren(h("div", { class: "card" }, h("h2", null, "Send a thread"), form));
}

// ---------------------------------------------------------------- boot

async function boot() {
  $("#budget").replaceWith(budgetMeter(null));
  if (ADMIN) threadCard();
  $("#compare-btn").addEventListener("click", startCompare);
  updateToolbar();
  await Promise.all([refreshQueue(), refreshBudget()]);
  paintDetail(true);
  async function poll() {
    await Promise.all([refreshQueue(), refreshBudget()]);
    if (state.current && !state.comparing) await paintDetail(false);
    setTimeout(poll, POLL_MS);
  }
  setTimeout(poll, POLL_MS);
}
boot();
