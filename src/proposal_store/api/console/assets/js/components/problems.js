/** Problems a buyer reported on an order, and the two answers to them: seen, and resolved with a note. */

import { act, api } from "../api.js";
import { toast } from "./toast.js";
import { $$, badge, esc, nice } from "../util.js";

export const openProblems = b => (b?.issues || []).filter(i => i.state !== "resolved");

/** What is wrong: "Tracking, Display. No clicks since Monday". */
export function problemWords(i, names = {}){
  const {category, line_item_id: line, description, severity} = i.report;
  return `${badge(severity === "critical" ? "failed" : "approval", severity === "critical" ? "Critical" : "Problem")} ${esc(nice(category).replace(/^./, c => c.toUpperCase()))}${line ? `, ${esc(names[line] || line)}` : ""}<div class="note">${esc(description)}</div>`;
}

export const problemButtons = i => `${i.state === "open" ? `<button class="btn btn-ghost btn-sm" data-pr="${esc(i.issue_id)}" data-a="seen">Seen</button>` : ""}<button class="btn btn-brand btn-sm" data-pr="${esc(i.issue_id)}" data-a="resolved">Resolve</button>`;

export function problemsCard(b, names){
  if (!b?.issues?.length) return "";
  return `<div class="side"><h4>Problems</h4>${[...b.issues].reverse().map(i => `<div style="display:grid;gap:6px;padding:8px 0;border-top:1px solid var(--line)"><div>${problemWords(i, names)}</div>
    ${i.state === "resolved" ? `<div class="note">Resolved: ${esc(i.note)}</div>` : `<div class="row">${problemButtons(i)}</div>`}</div>`).join("")}</div>`;
}

/** Wires the answer buttons inside `el`. `find` gives the booking a button belongs to. */
export function wireProblems(el, find, done){
  $$("[data-pr]", el).forEach(btn => btn.onclick = async () => {
    const answer = btn.dataset.a, note = answer === "resolved" ? prompt("What was done? The buyer sees this:") : null;
    if (answer === "resolved" && !note?.trim()) return;
    btn.disabled = true;
    try { await act(() => api(`/admin/v1/bookings/${encodeURIComponent(find(btn).booking_id)}/problems/${encodeURIComponent(btn.dataset.pr)}`, {method: "POST", body: {answer, note}})); toast(answer === "seen" ? "The buyer can see you have it" : "Resolved"); } catch { /* act said why */ }
    done();
  });
}
