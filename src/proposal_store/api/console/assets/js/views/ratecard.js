/** Rate card: the one place a price is changed. Each line item's list price and floor for a year, what the extras a
 *  buyer can add cost, and the most a counteroffer can take off. What a partner gets off is set under Partners. */

import { act, api } from "../api.js";
import { route } from "../app.js";
import { idOf, read } from "../components/choices.js";
import { bindFilter, channelTicks, filterMenu } from "../components/menu.js";
import { toast } from "../components/toast.js";
import { $, $$, costMethod, esc, nice, pr, tile } from "../util.js";
import { short } from "./catalogs.js";

let show = "lines", channels = new Set(), year = null;

const FIELDS = ["properties", "audiences", "formats", "measurement", "cancellation_policy", "exclusivity", "reporting", "transaction_mechanism", "environments", "activation_route", "break_position"];
const UNITS = {delta_cpm: "$ on the rate", delta_pct: "% on the rate", delta_flat: "$ flat"};
const path = catalog => `/admin/v1/catalog/${catalog.split("/").map(encodeURIComponent).join("/")}`;

export async function viewRateCard(main){
  const [{line_items: lines}, {collections}, {store}] = await Promise.all([api("/admin/v1/line-items"), api("/admin/v1/catalog"), api("/admin/v1/overview")]);
  const ticks = [channelTicks(lines, channels)], extras = show === "extras";
  const shown = lines.filter(li => !channels.size || channels.has(li.channel)).sort((a, b) => a.name.localeCompare(b.name));
  const now = String(new Date().getFullYear()), years = [...new Set(lines.flatMap(li => Object.keys(li.rate_card)))].sort();
  if (!years.includes(year)) year = years.includes(now) ? now : years[0];
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Rate card</h2>
    <div class="toolbar">${extras || !years.length ? "" : `<select class="period" id="rYear" aria-label="Year">${years.map(y => `<option${y === year ? " selected" : ""}>${y}</option>`).join("")}</select><label class="pct">Counteroffers up to <input id="rMost" type="number" min="0" max="100" step="any" value="${store.max_counter_discount ?? ""}" placeholder="Any">% off</label>`}${filterMenu({show: [["lines", "Line items"], ["extras", "Extras"]], at: show, ticks, open: $(".fmenu", main)?.open})}</div>
    <div id="rc"></div>
    <div class="savebar" id="saveBar" hidden><span class="grow" id="saveNote" role="status"></span><button class="btn btn-ghost" id="undoBtn">Discard</button><button class="btn btn-brand" id="saveBtn">Save</button></div></div>`;
  const bar = $("#saveBar"), note = $("#saveNote");
  const mark = n => { bar.hidden = !n; note.classList.remove("err"); note.textContent = "Unsaved changes. Proposals already sent keep their price."; };
  const leave = () => { if (!bar.hidden && !confirm("Leave without saving your changes?")) return false; bar.hidden = true; return true; };
  bindFilter(main, {showing: v => { show = v || "lines"; }, ticks, again: () => leave() && viewRateCard(main)});
  if ($("#rYear")) $("#rYear").onchange = e => { if (!leave()) { e.target.value = year; return; } year = e.target.value; viewRateCard(main); };
  if ($("#rMost")) $("#rMost").onchange = e => { const v = e.target.value, most_off = v === "" ? null : Math.min(100, Math.max(0, +v)); e.target.value = most_off ?? ""; act(() => api("/admin/v1/counter-limit", {method: "PUT", body: {most_off}}), "Saved").catch(() => { e.target.value = store.max_counter_discount ?? ""; }); };
  $("#undoBtn").onclick = () => { bar.hidden = true; viewRateCard(main); };
  /** Runs the saves one by one and stops at the first that is refused, saying which. */
  const save = jobs => async e => {
    e.target.disabled = true;
    try { for (const [what, job] of jobs()) try { await job(); } catch (err) { throw new Error(`${what}: ${err.message}`); } }
    catch (err) { note.classList.add("err"); note.textContent = err.message; e.target.disabled = false; return; }
    bar.hidden = true; toast("Saved"); route();
  };
  if (extras) return drawExtras(shown, channels.size ? [] : collections, mark, save);

  // --- list prices and floors ---------------------------------------------------
  const prices = Object.fromEntries(shown.map(li => [li.line_item_id, {...li.rate_card[year][pr(li).pricing_id]}])), was = structuredClone(prices);
  const changed = () => shown.filter(({line_item_id: id}) => prices[id].gross_rate !== was[id].gross_rate || prices[id].min_rate !== was[id].min_rate);
  $("#rc").innerHTML = shown.length ? `<div class="tbl-wrap"><table class="rates"><thead><tr><th>Line item</th><th class="num">Price</th><th class="num">Floor</th></tr></thead><tbody>${shown.map(li => { const id = li.line_item_id, p = prices[id];
    return `<tr><td><div class="row" style="flex-wrap:nowrap">${tile(li.channel)}<a class="t" href="#line/${encodeURIComponent(id)}">${esc(li.name)}</a></div></td>
      <td class="num"><input class="mini" type="number" step="any" min="0" data-price="${esc(id)}" value="${p.gross_rate}" aria-label="Price of ${esc(li.name)}"><span class="note unit">${esc(costMethod(pr(li).cost_method))}</span></td>
      <td class="num"><input class="mini" type="number" step="any" min="0" data-floor="${esc(id)}" value="${p.min_rate ?? ""}" placeholder="None" aria-label="Floor of ${esc(li.name)}"></td></tr>`; }).join("")}</tbody></table></div>`
    : `<div class="empty"><b>${lines.length ? "Nothing matches" : "No line items yet"}</b>${lines.length ? "Change the filter to see more." : "Add one under Line items first."}</div>`;
  $$("[data-price]").forEach(i => i.oninput = () => { prices[i.dataset.price].gross_rate = +i.value; mark(changed().length); });
  $$("[data-floor]").forEach(i => i.oninput = () => { prices[i.dataset.floor].min_rate = i.value === "" ? null : +i.value; mark(changed().length); });
  $("#saveBtn").onclick = save(() => changed().map(li => [li.name, () => api(`/admin/v1/line-items/${encodeURIComponent(li.line_item_id)}/price`, {method: "PUT", body: {year: year === now ? null : +year, pricing: {[pr(li).pricing_id]: prices[li.line_item_id]}}})]));
}

/** What each option adds to the rate: a line item's own options, and the entries of each catalog. */
async function drawExtras(lines, collections, mark, save){
  const field = (li, f) => li[f] ?? (li.channel === "service" ? null : li[li.channel]?.[f]);
  const groups = lines.map(li => ({name: li.name, tile: tile(li.channel), href: `#line/${encodeURIComponent(li.line_item_id)}`, line: li.line_item_id,
    rows: FIELDS.flatMap(f => { const v = field(li, f), r = read(v); return (r?.options || []).filter(o => !o.included && idOf(o.option)).map(o => ({key: idOf(o.option), field: f, name: typeof o.option === "object" && o.option.name || nice(idOf(o.option)), price: v.pricing?.[idOf(o.option)]})); })}))
    .filter(g => g.rows.length).sort((a, b) => a.name.localeCompare(b.name));
  const books = await Promise.all(collections.map(async c => { const r = await api(`${path(c.catalog)}?limit=200`); return {name: short(c.catalog), href: `#catalogs/${encodeURIComponent(c.catalog)}`, catalog: c.catalog, more: r.matches - r.entries.length, rows: r.entries.map(e => ({key: e.id, field: "", name: e.name || e.id, price: r.pricing[e.id]}))}; }));
  const all = [...books, ...groups].filter(g => g.rows.length), edits = new Map();
  const unitOf = p => p?.delta_pct != null ? "delta_pct" : p?.delta_flat != null ? "delta_flat" : "delta_cpm";
  $("#rc").innerHTML = all.length ? all.map((g, gi) => `<div class="section"><h3 class="sec-h">${g.tile || ""}<a href="${g.href}">${esc(g.name)}</a>${g.catalog ? `<span class="note">Catalog</span>` : ""}</h3><div class="tbl-wrap"><table class="rates"><tbody>${g.rows.map((r, i) => `<tr><td>${esc(r.name)}${r.field ? ` <span class="note">${esc(nice(r.field))}</span>` : ""}</td>
      <td class="num"><input class="mini" type="number" step="any" data-x="${gi}.${i}" value="${r.price?.[unitOf(r.price)] ?? ""}" placeholder="0" aria-label="What ${esc(r.name)} adds"> <select class="mini" style="width:130px" data-xu="${gi}.${i}" aria-label="Counted as">${Object.entries(UNITS).map(([k, v]) => `<option value="${k}"${unitOf(r.price) === k ? " selected" : ""}>${v}</option>`).join("")}</select></td></tr>`).join("")}</tbody></table></div>${g.more > 0 ? `<p class="note">${g.more} more. Set those from a file under Catalogs.</p>` : ""}</div>`).join("") : `<div class="empty"><b>No extras yet</b>An extra is an option a buyer can add to a line item.</div>`;
  $$("[data-x],[data-xu]").forEach(el => el[el.tagName === "SELECT" ? "onchange" : "oninput"] = () => {
    const at = el.dataset.x || el.dataset.xu, n = $(`[data-x="${at}"]`).value, unit = $(`[data-xu="${at}"]`).value, [g, i] = at.split("."), r = all[g].rows[i], next = n === "" || +n === 0 ? null : {[unit]: +n};
    const before = r.price ? {[unitOf(r.price)]: r.price[unitOf(r.price)]} : null;
    if (JSON.stringify(next) === JSON.stringify(before)) edits.delete(at); else edits.set(at, next);
    mark(edits.size);
  });
  $("#saveBtn").onclick = save(() => all.flatMap((g, gi) => {
    const mine = g.rows.map((r, i) => [r, edits.get(`${gi}.${i}`), edits.has(`${gi}.${i}`)]).filter(x => x[2]);
    if (!mine.length) return [];
    if (g.catalog) return [[g.name, () => api(`${path(g.catalog)}/prices`, {method: "PUT", body: Object.fromEntries(mine.map(([r, v]) => [r.key, v]))})]];
    const options = {}; for (const [r, v] of mine) (options[r.field] ??= {})[r.key] = v;
    return [[g.name, () => api(`/admin/v1/line-items/${encodeURIComponent(g.line)}/price`, {method: "PUT", body: {options}})]];
  }));
}
