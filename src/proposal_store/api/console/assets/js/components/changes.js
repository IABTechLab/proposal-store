/** Changes to a booked order, in words, and the drawer a seller makes one in. */

import { act, api } from "../api.js";
import { closeDrawer, drawer } from "./drawer.js";
import { toast } from "./toast.js";
import { $, $$, esc, fmtDate, fmtMoney, fmtNum } from "../util.js";

/** What a change does: "Last day Jan 5, 2027, Display 1.2M units". `names`: each line's name by its id. */
export function changeWords(c, names = {}){
  const {request: r, before: was, after: will} = c, name = id => names[id] || id;
  if (r.cancel) return "Cancel the order";
  const out = [];
  if (will.flight_start !== was.flight_start) out.push(`First day ${fmtDate(will.flight_start)}`);
  if (will.flight_end !== was.flight_end) out.push(`Last day ${fmtDate(will.flight_end)}`);
  for (const [id, x] of Object.entries(r.lines || {})) {
    if (x.extra_units) out.push(`${name(id)}: ${fmtNum(x.extra_units)} free units`);
    if (x.units) out.push(`${name(id)}: ${fmtNum(was.lines[id].units)} to ${fmtNum(x.units)} units`);
    if (x.agreed_rate) out.push(`${name(id)}: ${fmtMoney(was.lines[id].agreed_rate)} to ${fmtMoney(x.agreed_rate)}`);
  }
  return out.join(", ");
}

/** What the agreed terms say about a buyer cancelling: whether they allow it, and the fee. */
export function cancelTerms(c){
  const t = c.cancellation; if (!t) return "";
  return `<div class="note">${t.within_terms ? "Within the agreed terms" : `Outside the agreed terms: ${esc(t.why || "")}`}</div>${t.fee ? `<div class="note">Fee ${fmtMoney(t.fee)}</div>` : ""}`;
}

/** The systems a change has not reached: ones that refused it, and ones a person has to change. */
export const failedIn = c => c.state === "applied" ? c.systems.filter(s => s.state === "failed" || s.state === "waiting") : [];
export const byHandIn = c => c.state === "applied" ? c.systems.filter(s => s.state === "by_hand") : [];

/** Whether the buyer asked for it. The other side answers. */
export const byBuyer = c => /^(buyer|route):/.test(c.asked_by);

export const answerChange = (b, c, answer, note) => api(`/admin/v1/bookings/${encodeURIComponent(b.booking_id)}/changes/${encodeURIComponent(c.change_id)}`, {method: "POST", body: {answer, note}});

/** Change a booked order: its dates, each line's units and rate, free units, or cancel it. */
export function changeDrawer(b, names, done){
  const c = b.commitment, lines = b.lines.filter(l => l.deal_id);
  const d = drawer({title: "Change order", sub: `${fmtMoney(b.total)} booked. The buyer has to agree, except to free units. Only the buyer can ask for a change that costs more.`, wide: true,
    body: `<div class="grid2"><div class="fld"><label for="chStart">First day</label><input id="chStart" type="date" value="${esc(c.flight_start)}"></div><div class="fld"><label for="chEnd">Last day</label><input id="chEnd" type="date" value="${esc(c.flight_end)}"></div></div>
      <div class="tbl-wrap"><table><thead><tr><th>Line item</th><th class="num">Delivered</th><th>Units</th><th>Rate</th><th>Free units</th></tr></thead><tbody>
      ${lines.map(l => { const flat = l.cost_method === "FLAT" ? " disabled" : "", what = esc(names[l.line_item_id] || l.line_item_id); return `<tr data-line="${esc(l.line_item_id)}"><td>${what}</td><td class="num">${fmtNum(l.delivered_units)}</td>
        <td><input class="mini" data-k="units" type="number" min="1" step="1" value="${l.units}" aria-label="Units of ${what}"${flat}></td><td><input class="mini" data-k="agreed_rate" type="number" min="0" step="any" value="${l.agreed_rate}" aria-label="Rate of ${what}"></td><td><input class="mini" data-k="extra_units" type="number" min="0" step="1" placeholder="0" aria-label="Free units of ${what}"${flat}></td></tr>`; }).join("")}</tbody></table></div>
      <div class="fld"><label for="chWhy">Reason, for the buyer</label><input id="chWhy" maxlength="500"></div><p class="err" id="chErr" role="alert"></p>`,
    foot: `<button class="btn btn-brand" id="chSave">Send to buyer</button><button class="btn btn-danger" id="chCancel">Cancel order</button>`});
  const send = async body => {
    $("#chErr").textContent = ""; $$("footer button", d).forEach(x => x.disabled = true);
    try { const r = await api(`/admin/v1/bookings/${encodeURIComponent(b.booking_id)}/changes`, {method: "POST", body: {...body, reason: $("#chWhy").value.trim() || null}}); closeDrawer(); toast(r.changes.at(-1)?.state === "waiting" ? "Sent to the buyer" : "Order changed"); done(); }
    catch (e) { $("#chErr").textContent = e.message; $$("footer button", d).forEach(x => x.disabled = false); }
  };
  $("#chSave").onclick = () => {
    const changed = {};
    $$("[data-line]", d).forEach(row => { const l = lines.find(x => x.line_item_id === row.dataset.line), x = {};
      $$("[data-k]", row).forEach(i => { const v = +i.value; if (v && v !== l[i.dataset.k]) x[i.dataset.k] = v; });
      if (Object.keys(x).length) changed[l.line_item_id] = x; });
    const body = {lines: changed}, start = $("#chStart").value, end = $("#chEnd").value;
    if (start && start !== c.flight_start) body.flight_start = start;
    if (end && end !== c.flight_end) body.flight_end = end;
    send(body);
  };
  $("#chCancel").onclick = () => { if (confirm("Ask the buyer to cancel this order? What has delivered is still owed.")) send({cancel: true}); };
}

/** The order's changes, newest first, with what is left to do for each. */
export function changesCard(b, names){
  if (!b?.changes?.length) return "";
  const said = c => c.state === "waiting" ? ["approval", byBuyer(c) ? "Waiting" : "Waiting for the buyer"] : c.state === "declined" ? ["withdrawn", byBuyer(c) === /^(buyer|route):/.test(c.decided_by) ? "Withdrawn" : "Declined"] : failedIn(c).length ? ["failed", "Not finished"] : byHandIn(c).length ? ["approval", "By hand"] : ["booked", "Done"];
  return `<div class="side"><h4>Changes</h4>${[...b.changes].reverse().map(c => { const [k, word] = said(c), left = [...failedIn(c), ...byHandIn(c)];
    return `<div style="display:grid;gap:4px;padding:8px 0;border-top:1px solid var(--line)"><div class="row" style="justify-content:space-between"><span>${esc(changeWords(c, names))}</span><span class="badge b-${k}">${word}</span></div>
      ${cancelTerms(c)}${c.before.total !== c.after.total ? `<div class="note">${fmtMoney(c.before.total)} to ${fmtMoney(c.after.total)}</div>` : ""}${c.request.reason ? `<div class="note">${esc(c.request.reason)}</div>` : ""}
      ${left.map(s => `<div class="note">${esc(s.error?.startsWith(s.name) ? s.error : `${s.name}: ${s.error || "did not answer"}`)}</div>`).join("")}
      ${c.state === "declined" && c.note ? `<div class="note">${esc(c.note)}</div>` : ""}
      ${c.state === "waiting" && !byBuyer(c) ? `<div class="row"><button class="btn btn-ghost btn-sm" data-ch="${esc(c.change_id)}" data-a="decline" data-own>Withdraw</button></div>` : c.state === "waiting" ? `<div class="row"><button class="btn btn-brand btn-sm" data-ch="${esc(c.change_id)}" data-a="approve">Approve</button><button class="btn btn-danger btn-sm" data-ch="${esc(c.change_id)}" data-a="decline">Decline</button></div>` : left.length ? `<div class="row">${failedIn(c).length ? `<button class="btn btn-brand btn-sm" data-ch="${esc(c.change_id)}" data-a="retry">Retry</button>` : ""}<button class="btn btn-ghost btn-sm" data-ch="${esc(c.change_id)}" data-a="done">Done by hand</button></div>` : ""}</div>`; }).join("")}</div>`;
}

/** Wires every answer button inside `el`. `find` gives the booking a button belongs to. */
export function wireChanges(el, find, done){
  $$("[data-ch]", el).forEach(btn => btn.onclick = async () => {
    const b = find(btn), c = b.changes.find(x => x.change_id === btn.dataset.ch), answer = btn.dataset.a;
    const own = "own" in btn.dataset, note = answer === "decline" && !own ? prompt("Reason for declining (the buyer sees this):") : null;
    if (answer === "decline" && !own && note === null) return;
    btn.disabled = true;
    try { const r = await act(() => answerChange(b, c, answer, note)), now = r.changes.find(x => x.change_id === c.change_id), failed = failedIn(now).length;
      toast(own ? "Withdrawn" : answer === "decline" ? "Declined" : failed ? "Changed, but a system refused it" : answer === "done" ? "Marked done" : "Order changed", !!failed); } catch { /* act said why */ }
    done();
  });
}
