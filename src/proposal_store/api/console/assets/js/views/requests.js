/** Distribute, Requests: the briefs buyers send, whose turn each one is, and the conversation that ends in a proposal
 *  for that buyer alone. */

import { act, api } from "../api.js";
import { OV, refreshCounts } from "../app.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { bindFilter, filterMenu } from "../components/menu.js";
import { $, $$, badge, costMethod, dayAfter, esc, fmtDate, fmtMoney, fmtTime, lastDay, tile } from "../util.js";

const TURN = {seller: ["pending", "Your turn"], buyer: ["open", "Waiting on buyer"], won: ["booked", "Won"], closed: ["withdrawn", "Closed"]};
const DID = {proposal: "sent", price: "showed the price", change: "asked for a change", declined: "turned it down", withdrawn: "walked away"};
let show = "all";

export async function viewRequests(main, id){
  const {requests} = await api("/admin/v1/requests"), count = t => requests.filter(r => r.turn === t).length;
  const order = Object.keys(TURN), rows = requests.filter(r => show === "all" || r.turn === show).sort((x, y) => order.indexOf(x.turn) - order.indexOf(y.turn));
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Requests</h2>
    ${requests.length ? `<div class="toolbar">${filterMenu({show: [["all", "Everything", requests.length], ...order.map(t => [t, TURN[t][1], count(t)])], at: show, open: $(".fmenu", main)?.open})}</div>` : ""}
    ${rows.length ? `<div class="tbl-wrap conns"><table><thead><tr><th>Buyer</th><th>Request</th><th>Status</th><th class="num">Last message</th></tr></thead><tbody>
      ${rows.map(r => `<tr class="click" data-r="${esc(r.request_id)}" tabindex="0"><td><span class="t">${esc(r.buyer_name)}</span>${r.client ? `<span class="s plain">${esc(r.client)}</span>` : ""}</td>
        <td class="brief">${esc(r.price_for ? `Price: ${r.price_for.name}` : r.message)}</td><td>${badge(...TURN[r.turn])}${r.turn === "seller" && r.suggestion && !r.suggestion.problems.length ? `<span class="s plain">Draft ready</span>` : ""}</td><td class="num">${fmtTime(r.messages.at(-1).at)}</td></tr>`).join("")}
    </tbody></table></div>` : requests.length ? `<div class="empty"><b>Nothing matches</b>Change the filter to see more.</div>` : `<div class="empty"><b>No requests yet</b></div>`}</div>`;
  const again = () => { refreshCounts(); return viewRequests(main); };
  bindFilter(main, {showing: v => { show = v || "all"; }, again: () => viewRequests(main)});
  $$("[data-r]", main).forEach(tr => { tr.onclick = () => requestDrawer(tr.dataset.r, again); tr.onkeydown = e => { if (e.key === "Enter") tr.click(); }; });  // returning false would trap the Tab key
  if (id) requestDrawer(id, again);
}

/** A detail sent with a brief, in words: a list, or dates and other pairs. */
const detail = v => Array.isArray(v) ? v.map(detail).join(", ") : v && typeof v === "object" ? (v.start && v.end ? `${detail(v.start)} – ${detail(v.end)}` : Object.entries(v).map(([k, x]) => `${k.replace(/_/g, " ")} ${detail(x)}`).join(", ")) : /^\d{4}-\d{2}-\d{2}$/.test(v) ? fmtDate(v) : String(v);

/** One message: who wrote it, a person or an agent, and what it says or did. */
function message(m, r){
  const who = m.by === "buyer" ? r.buyer_name : m.agent ? "Your agent" : "You";
  const did = m.kind === "proposal" ? `sent <a href="#proposal/${esc(m.proposal_id)}">version ${m.version}</a>` : DID[m.kind] || "";
  return `<li class="${m.by === "buyer" ? "them" : "us"}"><div class="by"><b>${esc(who)}</b>${did ? ` ${did}` : ""}<time>${fmtTime(m.at)}</time></div>${m.text ? `<p>${esc(m.text)}</p>` : ""}</li>`;
}

/** A buyer that asks to see one price: the conversation, and yes or no. */
function priceDrawer(r, done){
  const open = r.turn === "seller" || r.turn === "buyer", ctx = Object.entries(r.context || {});
  const d = drawer({title: r.buyer_name, sub: `${r.client ? esc(r.client) + " · " : ""}${TURN[r.turn][1]}`, body: `
      <a href="#proposal/${esc(r.price_for.proposal_id)}" data-go><b>${esc(r.price_for.name)}</b></a>
      ${r.price_for.over_limit ? `<p class="note">Reached its limit of price unlocks</p>` : ""}
      <div class="topics">${ctx.map(([k, v]) => `<span class="topic">${esc(k)}: ${esc(k === "budget" ? fmtMoney(v) : detail(v))}</span>`).join("")}</div>
      <ol class="talk">${r.messages.map(m => message(m, r)).join("")}</ol>
      ${open ? `<div class="fld"><label for="rText">Message</label><textarea id="rText" maxlength="5000"></textarea></div><p class="err" id="rErr" role="alert"></p>` : ""}`,
    foot: open ? `<button class="btn btn-ghost" id="rNo">Turn down</button><button class="btn btn-ghost" id="rAsk">Send message</button><button class="btn btn-brand" id="rShow">Show price</button>` : ""});
  $("[data-go]", d).onclick = closeDrawer;
  if (!open) return;
  const text = $("#rText", d), said = () => text.value.trim(), err = $("#rErr", d);
  const go = async (e, what, body) => { err.textContent = ""; e.target.disabled = true; try { await api(`/admin/v1/requests/${encodeURIComponent(r.request_id)}/${what}`, {method: "POST", body}); closeDrawer(); await done(); } catch (x) { err.textContent = x.message; e.target.disabled = false; } };
  const needs = why => { err.textContent = why; text.focus(); };
  $("#rShow", d).onclick = e => go(e, "show-price", {note: said() || null});
  $("#rAsk", d).onclick = e => said() ? go(e, "ask", {message: said()}) : needs("Write a message first.");
  $("#rNo", d).onclick = e => said() ? go(e, "close", {reason: said()}) : needs("Say why in the message, so the buyer knows.");
}

/** A request: the conversation, and while it is still going, the proposal to send and what else can be said. */
async function requestDrawer(id, done){
  const got = await act(() => Promise.all([api(`/admin/v1/requests/${encodeURIComponent(id)}`), api(`/admin/v1/requests/${encodeURIComponent(id)}/lines`)])).catch(() => null);
  if (!got) return;
  if (got[0].price_for) return priceDrawer(got[0], done);
  let [r, {line_items: lines}] = got; const open = r.turn === "seller" || r.turn === "buyer", ctx = Object.entries(r.context || {});
  const post = (what, body) => api(`/admin/v1/requests/${encodeURIComponent(id)}/${what}`, {method: "POST", body});
  const options = r.turn === "seller" ? [r.suggestion, ...(r.alternatives || [])].filter(s => s?.offer) : [];
  const named = r.client ? "" : Object.entries(r.clients);

  // The proposal being put together: line id -> {rate, audiences}. It starts from the agent's draft, or from the last version.
  const start = o => new Map((o?.lines || []).filter(l => lines.some(x => x.line_item_id === l.line_item_id)).map(l => [l.line_item_id, {rate: l.rate, audiences: l.audiences}]));
  let from = options[0]?.offer || r.offer || null, picked = start(from);

  const d = drawer({title: r.buyer_name, sub: `${r.client ? esc(r.client) + " · " : ""}${TURN[r.turn][1]}`, wide: true, body: `
      <ol class="talk">${r.messages.map(m => message(m, r)).join("")}</ol>
      ${ctx.length ? `<div class="topics">${ctx.map(([k, v]) => `<span class="topic">${esc(k.replace(/_/g, " "))}: ${esc(detail(v))}</span>`).join("")}</div>` : ""}
      ${open ? `<div class="mix">${options.length ? `<div class="opts" role="radiogroup" aria-label="Drafts from the agent">${options.map((s, i) => `<label class="pick"><input type="radio" name="opt" value="${i}"${i ? "" : " checked"}><span><b>${esc(s.name || `Option ${i + 1}`)}</b>${i || options.length < 2 ? "" : `<small>Recommended</small>`}</span></label>`).join("")}</div><p class="note" id="rWhy"></p>` : ""}
        <div id="rLines"></div>
        <div class="grid3">${named ? `<div class="fld"><label for="rClient">Client</label><select id="rClient"><option value="">Choose</option>${named.map(([k, v]) => `<option value="${esc(k)}">${esc(v)}</option>`).join("")}</select></div>` : ""}
          <div class="fld"><label for="rSold">Sold</label><select id="rSold"><option value="whole">All together</option><option value="separately">Line by line</option></select></div>
          <div class="fld"><label for="rFrom">First day</label><input id="rFrom" type="date"></div>
          <div class="fld"><label for="rTo">Last day</label><input id="rTo" type="date"></div>
          <div class="fld"><label for="rUntil">Good until</label><input id="rUntil" type="date"></div></div>
        <div class="fld"><label for="rText">Message</label><textarea id="rText" maxlength="5000"></textarea></div><p class="err" id="rErr" role="alert"></p></div>` : ""}`,
    foot: open ? `<button class="btn btn-ghost" id="rNo">Turn down</button>${OV.store.agent && r.turn === "seller" ? `<button class="btn btn-ghost" id="rAgain">Ask the agent</button>` : ""}<button class="btn btn-ghost" id="rAsk">Send message</button><button class="btn btn-brand" id="rSend">${r.replaces ? `Send version ${r.replaces + 1}` : "Send proposal"}</button>` : ""});
  $$(".talk a", d).forEach(a => a.onclick = closeDrawer);
  if (!open) return;

  // The dates in the brief, when the buyer's agent sent them as dates.
  const day = v => /^\d{4}-\d{2}-\d{2}$/.test(v) ? v : "", asked = {start: day(r.context?.flight?.start), end: day(r.context?.flight?.end)};
  const line = x => lines.find(l => l.line_item_id === x);
  const terms = () => { $("#rSold", d).value = from?.sold_as?.mode || "whole"; $("#rUntil", d).value = from?.valid_until ? lastDay(from.valid_until) : ""; $("#rFrom", d).value = from?.flight_start || asked.start || ""; $("#rTo", d).value = from?.flight_end || asked.end || ""; };

  // What the store refuses names lines by id; the seller knows them by name.
  const byName = said => [...picked.keys()].reduce((t, x) => t.replaceAll(x, line(x).name), said);

  const draw = () => {
    const rest = lines.filter(l => !picked.has(l.line_item_id));
    $("#rLines", d).innerHTML = `${picked.size ? `<table class="mixed"><thead><tr><th>Line item</th><th>Audiences</th><th class="num">Rate</th><th></th></tr></thead><tbody>${[...picked].map(([x, v]) => { const l = line(x), on = v.audiences;
        return `<tr data-line="${esc(x)}"><td><span class="row">${tile(l.channel)}<span><span class="t">${esc(l.name)}</span>${l.remaining_units === 0 ? `<span class="s plain bad">Sold out</span>` : ""}</span></span></td>
          <td>${l.audiences.length ? `<details class="fmenu dd"><summary><span>${on ? `${on.length} of ${l.audiences.length}` : "All"}</span></summary><div class="fpanel">${l.audiences.map(a => `<label><input type="checkbox" value="${esc(a.id)}"${a.included || !on || on.includes(a.id) ? " checked" : ""}${a.included ? " disabled" : ""}>${esc(a.name)}</label>`).join("")}</div></details>` : `<span class="muted">—</span>`}</td>
          <td class="num"><input class="mini" type="number" min="0" step="0.01" value="${v.rate ?? l.rate}" aria-label="Rate for ${esc(l.name)}"><span class="s plain">${esc(costMethod(l.cost_method))}${l.floor ? `, floor ${fmtMoney(l.floor, l.currency)}` : ""}</span></td>
          <td><button class="icon-btn" data-drop aria-label="Remove ${esc(l.name)}">✕</button></td></tr>`; }).join("")}</tbody></table>` : ""}
      ${rest.length ? `<details class="fmenu dd add"><summary class="btn btn-ghost">+ Line item</summary><div class="fpanel"><input type="search" placeholder="Find" aria-label="Find a line item">${rest.map(l => `<button type="button" data-add="${esc(l.line_item_id)}"${l.remaining_units === 0 ? " disabled" : ""}><span class="row">${tile(l.channel)}<span class="grow">${esc(l.name)}</span><span class="note">${l.remaining_units === 0 ? "Sold out" : fmtMoney(l.rate, l.currency)}</span></span></button>`).join("")}</div></details>` : ""}`;
    $$("[data-line]", d).forEach(tr => { const x = tr.dataset.line, v = picked.get(x), l = line(x);
      $("[data-drop]", tr).onclick = () => { picked.delete(x); draw(); };
      $(".mini", tr).oninput = e => { const n = parseFloat(e.target.value); v.rate = n === l.rate ? null : n; };
      const ticks = $$(".fpanel input", tr); ticks.forEach(i => i.onchange = () => { const on = ticks.filter(t => t.checked).map(t => t.value); v.audiences = on.length === l.audiences.length ? null : on; $("summary span", tr).textContent = v.audiences ? `${on.length} of ${l.audiences.length}` : "All"; }); });
    const add = $(".add", d); if (!add) return;
    $("input", add).oninput = e => { const q = e.target.value.trim().toLowerCase(); $$("[data-add]", add).forEach(b => { b.hidden = !line(b.dataset.add).name.toLowerCase().includes(q); }); };
    $$("[data-add]", add).forEach(b => b.onclick = () => { picked.set(b.dataset.add, {rate: null, audiences: null}); draw(); $(".add summary", d)?.focus(); });
  };
  const why = i => { const s = options[i]; if (s) $("#rWhy", d).innerHTML = `${esc(s.rationale || "")}${s.problems.length ? `<span class="err">${esc(byName(s.problems.join("; ")))}</span>` : ""}`; };
  $$("[name=opt]", d).forEach(o => o.onchange = () => { from = options[o.value].offer; picked = start(from); terms(); draw(); why(o.value); moved(); });
  terms(); draw(); why(0);
  // A client can have its own discount, and each year its own prices, so the rates follow both.
  const reprice = async () => {
    const q = new URLSearchParams(), c = $("#rClient", d)?.value, start = $("#rFrom", d).value; if (c) q.set("advertiser", c); if (start) q.set("flight_start", start);
    const x = await act(() => api(`/admin/v1/requests/${encodeURIComponent(id)}/lines?${q}`)).catch(() => null);
    if (x && c === $("#rClient", d)?.value && start === $("#rFrom", d)?.value) { lines = x.line_items; draw(); }
  };
  if ($("#rClient", d)) $("#rClient", d).onchange = reprice;
  let year = ""; const yearOf = () => $("#rFrom", d).value.slice(0, 4), moved = () => { if (yearOf() !== year) { year = yearOf(); reprice(); } };
  $("#rFrom", d).onchange = moved; moved();

  const text = $("#rText", d), err = $("#rErr", d);
  const go = async (button, job) => { err.textContent = ""; button.disabled = true; try { await job(); closeDrawer(); await done(); } catch (e) { err.textContent = byName(e.message); err.scrollIntoView({block: "nearest"}); button.disabled = false; } };
  const needs = said => { err.textContent = said; text.focus(); };
  $("#rAsk", d).onclick = e => text.value.trim() ? go(e.target, () => post("ask", {message: text.value.trim()})) : needs("Write a message first.");
  $("#rNo", d).onclick = e => text.value.trim() ? go(e.target, () => post("close", {reason: text.value.trim()})) : needs("Say why in the message, so the buyer knows.");
  if ($("#rAgain", d)) $("#rAgain", d).onclick = async e => { e.target.disabled = true; const x = await act(() => post("redraft")).catch(() => null); if (x) { await done(); requestDrawer(id, done); } else e.target.disabled = false; };
  $("#rSend", d).onclick = e => {
    if (!picked.size) { err.textContent = "Add a line item first."; return; }
    if ([...picked.values()].some(v => v.rate != null && !(v.rate > 0))) { err.textContent = "Each line item needs a rate."; return; }
    const until = $("#rUntil", d).value;
    go(e.target, () => post("send", {lines: [...picked].map(([line_item_id, v]) => ({line_item_id, ...v})), based_on: from?.based_on, name: from?.name, description: from?.description,
      sold_as: {...from?.sold_as, mode: $("#rSold", d).value}, valid_until: until ? dayAfter(until) : null, flight_start: $("#rFrom", d).value || null, flight_end: $("#rTo", d).value || null, note: text.value.trim() || null, advertiser: $("#rClient", d)?.value || null, replaces: r.replaces}));
  };
}
