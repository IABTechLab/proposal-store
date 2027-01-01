/** Proposals: each one with who it was sent to and how it is doing, or every copy that was sent. */

import { api } from "../api.js";
import { refreshCounts, route } from "../app.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { bindFilter, channelTicks, filterMenu } from "../components/menu.js";
import { bindPlaces, bindRows, CLOSED, holders, ICONS, placePills } from "../components/places.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, dayAfter, esc, fmtMoney, fmtTime, lastDate, pr, tile } from "../util.js";

let show = "proposals";
let channels = new Set(), stages = new Set();
let sort = {by: "name", dir: 1};

const STAGES = [["open", "Open"], ["negotiating", "Negotiating"], ["approval", "Needs approval"], ["booked", "Booked"], ["live", "Live"], ["closed", "Closed"]];
/** A proposal's end date shows in its row once it is this close. */
const SOON = 30 * 864e5;

const COLUMNS = {
  name: {label: "Proposal", first: 1, of: x => x.t.name.toLowerCase()},
  sent: {label: "Sent to", first: -1, of: x => holders(x.copies, "route").length * 1000 + holders(x.copies, "buyer").length},
  open: {label: "Status", first: -1, of: x => x.copies.filter(p => !CLOSED.includes(p.stage)).length},
};

export async function viewProposals(main){
  const [{templates}, {candidates}, {proposals}] = await Promise.all([api("/admin/v1/templates?include_retired=true"), api("/admin/v1/promotion-candidates"), api("/admin/v1/proposals")]);
  await refreshCounts();
  const lines = templates.flatMap(t => t.line_items), copies = show === "copies";
  const ticks = [channelTicks(lines, channels), ...(copies ? [["Status", "st", STAGES, stages]] : [])];
  const has = p => !channels.size || p.line_items.some(li => channels.has(li.channel));
  const at = p => !stages.size || stages.has(CLOSED.includes(p.stage) ? "closed" : p.stage);
  const rows = templates.filter(has), sent = proposals.filter(p => has(p) && at(p));
  const fresh = candidates.filter(c => !c.promoted_to.length);
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Proposals</h2>
    <div class="toolbar">${templates.length ? filterMenu({show: [["proposals", "Proposals", templates.length], ["copies", "Every copy sent", proposals.length]], at: show, ticks, open: $(".fmenu", main)?.open}) : ""}
      <button class="btn btn-brand" id="newProp">+ New proposal</button></div>
    ${copies ? copiesTable(sent) : proposalsTable(rows, proposals)}
    ${fresh.length && !copies ? `<div class="section" style="margin-top:28px"><h3 class="sec-h">Custom work that sold</h3><div class="tbl-wrap"><table><thead><tr><th>Sent to</th><th>Status</th><th class="num">Booked</th></tr></thead><tbody>
      ${fresh.map(c => { const p = proposals.find(x => x.proposal_id === c.proposal_id); return `<tr class="click" data-p="${esc(c.proposal_id)}" tabindex="0"><td><span class="t">${esc(p?.audience_name || c.name)}</span><span class="s">${esc(c.name)}</span></td><td>${badge(c.stage)}</td><td class="num">${fmtMoney(c.booked_total)}</td></tr>`; }).join("")}</tbody></table></div></div>` : ""}</div>`;
  bindRows(main, "p", "proposal"); bindRows(main, "t", "template");
  bindPlaces(main, id => ({name: templates.find(t => t.template_id === id).name, copies: proposals.filter(p => p.template_id === id)}));
  bindFilter(main, {showing: v => { show = v || "proposals"; stages.clear(); }, ticks, again: () => viewProposals(main)});
  $$("[data-sort]", main).forEach(b => b.onclick = () => { const by = b.dataset.sort; sort = {by, dir: sort.by === by ? -sort.dir : COLUMNS[by].first}; viewProposals(main).then(() => $(`[data-sort="${by}"]`, main)?.focus()); });
  $("#newProp").onclick = newProposal;
}

function proposalsTable(templates, proposals){
  if (!templates.length) return `<div class="empty"><b>No proposals here</b>A proposal is one or more line items you can send.</div>`;
  const {of} = COLUMNS[sort.by];
  const rows = templates.map(t => ({t, copies: proposals.filter(p => p.template_id === t.template_id)}))
    .sort((a, b) => { const x = of(a), y = of(b); return !!a.t.retired - !!b.t.retired || (x < y ? -1 : x > y ? 1 : 0) * sort.dir || a.t.name.localeCompare(b.t.name); });
  const th = by => { const on = sort.by === by; return `<th${on ? ` aria-sort="${sort.dir > 0 ? "ascending" : "descending"}"` : ""}><button class="sort" data-sort="${by}">${COLUMNS[by].label}<span aria-hidden="true">${on ? (sort.dir > 0 ? "↑" : "↓") : ""}</span></button></th>`; };
  const status = copies => {
    const at = (...s) => copies.filter(p => s.includes(p.stage)), open = at("open", "negotiating"), closed = at(...CLOSED).length;
    const next = open.map(p => p.offer_window).filter(w => w?.end).sort((a, b) => Date.parse(a.end) - Date.parse(b.end))[0];
    const n = {open: open.length, approval: at("approval").length, booked: at("booked", "live").length}, behind = copies.filter(p => p.changed).length;
    const pills = [["open", "open"], ["approval", "to approve"], ["booked", "booked"]].filter(([k]) => n[k]).map(([k, word]) => badge(k, `${n[k]} ${word}`));
    if (behind) pills.push(`<span class="behind">Changed since</span>`);
    if (next && Date.parse(next.end) - Date.now() < SOON) pills.push(`<span class="soon">${ICONS.clock}${lastDate(next).replace(/, \d+$/, "")}</span>`);
    return `<div class="row" style="gap:6px;flex-wrap:nowrap" title="${[closed ? `${closed} closed` : "", next ? `Next expires ${lastDate(next)}` : ""].filter(Boolean).join(". ")}">${pills.join("") || `<span class="muted">${closed ? `${closed} closed` : "Not sent"}</span>`}</div>`;
  };
  const what = t => { const [head, ...rest] = t.name.split(" · "), all = [...new Set(t.line_items.map(li => li.channel))], media = all.filter(c => c !== "service"), n = t.line_items.length;
    return `<div class="what" title="${esc(t.line_items.map(li => li.name).join("\n"))}"><span class="stack">${(media.length ? media : all).slice(0, 3).map(tile).join("")}</span>
      <span><span class="t">${esc(head)}${t.retired ? ` ${badge("withdrawn", "Retired")}` : ""}</span><span class="s2">${rest.length ? `${esc(rest.join(" · "))} · ` : ""}${n} line item${n === 1 ? "" : "s"}</span></span></div>`; };
  return `<div class="tbl-wrap"><table class="tpls"><thead><tr>${Object.keys(COLUMNS).map(th).join("")}</tr></thead><tbody>${rows.map(({t, copies}) => `<tr class="click${t.retired ? " muted" : ""}" data-t="${esc(t.template_id)}" tabindex="0"><td>${what(t)}</td><td>${placePills(t.template_id, copies)}</td><td>${status(copies)}</td></tr>`).join("")}</tbody></table></div>`;
}

const copiesTable = sent => sent.length ? `<div class="tbl-wrap"><table><thead><tr><th>Sent to</th><th>Proposal</th><th>Status</th><th class="num">Booked</th><th class="num">Updated</th></tr></thead><tbody>
  ${sent.map(p => `<tr class="click" data-p="${esc(p.proposal_id)}" tabindex="0"><td><span class="t">${esc(p.audience_name)}</span><span class="s">${esc(p.proposal_id)}</span></td><td>${esc(p.name)}</td><td>${badge(p.stage)}${p.changed ? ` <span class="behind">Changed since</span>` : ""}</td>
    <td class="num">${p.booking && p.booking.state !== "rejected" ? fmtMoney(p.booking.total) : "—"}</td><td class="num">${fmtTime(p.updated_at)}</td></tr>`).join("")}</tbody></table></div>` : `<div class="empty"><b>Nothing matches</b>Change the filter to see more.</div>`;

/** A list of line items to tick, with a search box when it is long. `picked` keeps the order they were ticked in. */
export function linePicker(el, lines, picked, changed = () => {}){
  el.innerHTML = `${lines.length > 8 ? `<input type="search" data-find placeholder="Find a line item" aria-label="Find a line item">` : ""}<div style="display:grid;gap:8px;max-height:52vh;overflow:auto">${lines.map(li => `<label class="pick" data-words="${esc(`${li.name} ${li.channel}`.toLowerCase())}"><input type="checkbox" value="${esc(li.line_item_id)}"${picked.includes(li.line_item_id) ? " checked" : ""}>${tile(li.channel)}<span class="grow"><b>${esc(li.name)}</b><small>${pr(li).gross_rate === 0 ? "Included" : fmtMoney(pr(li).gross_rate)}</small></span></label>`).join("") || `<p class="note">No line items yet.</p>`}</div>`;
  if ($("[data-find]", el)) $("[data-find]", el).oninput = e => { const words = e.target.value.toLowerCase().split(/\s+/).filter(Boolean); $$("[data-words]", el).forEach(l => l.hidden = !words.every(w => l.dataset.words.includes(w))); };
  $$("input[type=checkbox]", el).forEach(c => c.onchange = () => { if (c.checked) picked.push(c.value); else picked.splice(picked.indexOf(c.value), 1); changed(); });
}

async function newProposal(){
  const {line_items: lines} = await api("/admin/v1/line-items"), picked = [];
  const d = drawer({title: "New proposal", sub: "Nobody sees it until you send it.",
    body: `<div class="fld"><label for="qName">Name</label><input id="qName" maxlength="120"></div><div class="fld"><label for="qText">Description</label><textarea id="qText" placeholder="What it is and why it works"></textarea></div><div class="fld"><span class="lbl">Line items</span><div id="qLines" style="display:grid;gap:8px"></div></div><p class="err" id="qErr" role="alert"></p>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="qGo">Create</button>`});
  linePicker($("#qLines", d), lines, picked);
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#qGo", d).onclick = async e => {
    const name = $("#qName", d).value.trim(), description = $("#qText", d).value.trim();
    const wrong = !name ? "Give it a name." : !description ? "Give it a description." : !picked.length ? "Pick at least one line item." : "";
    if (wrong) { $("#qErr", d).textContent = wrong; return; }
    const day = new Date().toISOString().slice(0, 10), year = new Date(Date.now() + 364 * 864e5).toISOString().slice(0, 10);
    e.target.disabled = true;
    try {  // The dates a buyer has are set when it is sent; until then it is on offer for a year.
      const t = await api("/admin/v1/templates", {method: "POST", body: {name, description, line_items: picked, offer_window: {start: day + "T00:00:00Z", end: dayAfter(year)}}});
      toast("Created"); closeDrawer(); location.hash = "template/" + t.template_id;
    } catch (err) { $("#qErr", d).textContent = err.message; e.target.disabled = false; }
  };
}
