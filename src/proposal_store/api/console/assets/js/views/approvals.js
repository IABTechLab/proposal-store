/** Approvals: orders waiting for a person, orders a system refused, and problems buyers reported. */

import { act, api } from "../api.js";
import { refreshCounts } from "../app.js";
import { byBuyer, byHandIn, cancelTerms, changeWords, failedIn, wireChanges } from "../components/changes.js";
import { verified } from "../components/passport.js";
import { openProblems, problemButtons, problemWords, wireProblems } from "../components/problems.js";
import { toast } from "../components/toast.js";
import { $$, badge, esc, fmtDate, fmtMoney, fmtTime } from "../util.js";

export async function viewApprovals(main){
  const {bookings} = await api("/admin/v1/bookings");
  const asked = c => c.state === "waiting" && byBuyer(c);  // a change this publisher asked for waits for the buyer
  const rows = bookings.filter(b => b.state === "pending_approval" || b.stuck || b.changes.some(asked));
  const problems = bookings.flatMap(b => openProblems(b).map(i => ({b, r: {what: problemWords(i, b.line_names), at: i.reported_at, total: `<b>${fmtMoney(b.total)}</b>`, buttons: problemButtons(i)}, critical: i.report.severity === "critical"})));
  const open = b => b.changes.find(c => asked(c) || failedIn(c).length || byHandIn(c).length);
  const act1 = (c, a, word, k) => `<button class="btn btn-${k} btn-sm" data-ch="${esc(c.change_id)}" data-a="${a}">${word}</button>`;
  const change = (b, c) => { const bad = failedIn(c), hand = byHandIn(c);
    return {what: `${bad.length ? badge("failed", "Change not finished") : hand.length ? badge("approval", "Change by hand") : badge("approval", "Change")} ${esc(changeWords(c, b.line_names))}${cancelTerms(c)}${[...bad, ...hand].map(s => `<div class="note">${esc(s.error?.startsWith(s.name) ? s.error : `${s.name}: ${s.error || "did not answer"}`)}</div>`).join("")}${c.request.reason && c.state === "waiting" ? `<div class="note">${esc(c.request.reason)}</div>` : ""}`,
      at: c.asked_at, total: c.state === "waiting" && c.after.total !== c.before.total ? `${fmtMoney(c.before.total)} to <b>${fmtMoney(c.after.total)}</b>` : `<b>${fmtMoney(b.total)}</b>`,
      buttons: c.state === "waiting" ? act1(c, "approve", "Approve", "brand") + act1(c, "decline", "Decline", "danger") : (bad.length ? act1(c, "retry", "Retry", "brand") : "") + act1(c, "done", "Done by hand", "ghost")}; };
  const row = b => { const c = open(b); if (c) return change(b, c);
    return {at: b.created_at, total: `<b>${fmtMoney(b.total)}</b>`,
      what: b.stuck ? `${badge("failed", b.state === "booked" ? "Booked, not finished" : "Not booked")} <div class="note" style="white-space:pre-line">${esc(brief(why(b)))}</div>` : `${esc(waiting(b)?.name || "Approval")}${waiting(b)?.due ? `<div class="note">by ${fmtTime(waiting(b).due)}</div>` : ""}`,
      buttons: b.stuck ? `<button class="btn btn-brand btn-sm" data-again="${esc(b.booking_id)}">Retry</button>${b.state === "failed" ? `<button class="btn btn-danger btn-sm" data-undo="${esc(b.booking_id)}">Cancel order</button>` : ""}` : `<button class="btn btn-brand btn-sm" data-ok="${esc(b.booking_id)}" data-step="${esc(waiting(b)?.step_id || "")}">Approve</button><button class="btn btn-danger btn-sm" data-no="${esc(b.booking_id)}">Reject</button>`}; };
  const waiting = b => b.steps.find(s => s.kind === "approval" && s.state === "waiting");
  const brief = text => { const all = text.split("\n"); return all.length > 3 ? [...all.slice(0, 3), `and ${all.length - 3} more`].join("\n") : text; };  // the proposal page has all of it
  const why = b => { const s = b.steps.find(x => x.state === "failed"); return b.unfinished.find(u => u.error)?.error || b.error || (!s ? "" : s.error?.startsWith(s.name) ? s.error : `${s.name}: ${s.error || "did not answer"}`); };
  const all = [...problems.filter(x => x.critical), ...rows.map(b => ({b, r: row(b)})), ...problems.filter(x => !x.critical)];
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Approvals</h2>
    ${all.length ? `<div class="tbl-wrap"><table><thead><tr><th>Proposal</th><th>Buyer</th><th>Flight</th><th class="num">Total</th><th>Waiting on</th><th class="num">Requested</th><th></th></tr></thead><tbody>
      ${all.map(({b, r}) => { return `<tr data-b="${esc(b.booking_id)}"><td><a class="t" href="#proposal/${esc(b.proposal_id)}">${esc(b.proposal_name)}</a></td><td>${esc(b.audience_name)}${b.acting_for ? `<span class="note"> for ${esc(b.acting_for)}</span>` : ""}<div>${verified(b.signed)}</div></td>
        <td><span class="nw">${fmtDate(b.commitment.flight_start)} –</span> <span class="nw">${fmtDate(b.commitment.flight_end)}</span></td><td class="num">${r.total}</td>
        <td style="min-width:200px">${r.what}</td><td class="num">${fmtTime(r.at)}</td>
        <td class="num"><div class="row wact">${r.buttons}</div></td></tr>`; }).join("")}
    </tbody></table></div>` : `<div class="empty"><b>Nothing waiting</b>Orders that need a person appear here.</div>`}</div>`;
  const at = btn => bookings.find(b => b.booking_id === btn.closest("tr").dataset.b), again = async () => { await refreshCounts(); viewApprovals(main); };
  wireChanges(main, at, again); wireProblems(main, at, again);
  const run = async (btn, what, body, said) => {
    btn.disabled = true;
    try { const b = await act(() => api(`/admin/v1/bookings/${encodeURIComponent(btn.dataset.ok || btn.dataset.no || btn.dataset.again || btn.dataset.undo)}/${what}`, {method: "POST", body})); toast(said(b), !!b.stuck); } catch { /* act said why */ }
    await refreshCounts(); viewApprovals(main);
  };
  const after = b => b.stuck ? (b.state === "booked" ? "Booked, but a step failed" : "Not booked") : b.state === "pending_approval" ? `Approved. Waiting on ${waiting(b)?.name || "the next approval"}` : "Booked";
  $$("[data-ok]", main).forEach(b => b.onclick = () => run(b, "approve", {step_id: b.dataset.step || null}, after));
  $$("[data-again]", main).forEach(b => b.onclick = () => run(b, "retry", undefined, after));
  $$("[data-no]", main).forEach(b => b.onclick = () => { const reason = prompt("Reason for rejecting (the buyer sees this):"); if (reason !== null) run(b, "reject", {reason}, () => "Rejected"); });
  $$("[data-undo]", main).forEach(b => b.onclick = () => { const reason = prompt("Reason for cancelling (the buyer sees this):"); if (reason !== null) run(b, "reject", {reason}, r => r.stuck ? "Cancelled, but a system still has it" : "Cancelled"); });
}
