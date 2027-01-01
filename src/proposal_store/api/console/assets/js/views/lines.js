/** Line items: everything the seller sells, one row each, and the form that adds more from the ad server. */

import { act, api } from "../api.js";
import { refreshCounts } from "../app.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { bindFilter, channelTicks, filterMenu } from "../components/menu.js";
import { bindPlaces, bindRows, holders, placePills } from "../components/places.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, costMethod, esc, fmtMoney, fmtNum, mechanisms, pr, tile } from "../util.js";

let channels = new Set();
let show = "active";
let sort = {by: "name", dir: 1};

/** Spec §5.1.1: the media a channel defines; a line in one of these channels names its medium. */
export const MEDIA = {audio: ["streaming", "podcast", "broadcast"], ooh: ["static", "digital", "both"], linear_tv: ["traditional", "addressable"], print: ["newspaper", "magazine"]};

/** A system's short mark, by its type; the full name is in the title. */
const MARKS = {gam: "GAM", freewheel: "FW", operative: "OP", opendirect: "OD"};
const mark = c => `<span class="mark" role="img" title="${esc(c.name)}" aria-label="${esc(c.name)}">${esc(MARKS[c.type] || c.name.slice(0, 2).toUpperCase())}</span>`;

/** The ad server that books a line: the one it is pinned to, else the one that takes its channel. */
export function adServerOf(li, {connections, fallback}){
  const active = connections.filter(c => c.active);
  return connections.find(c => c.connection_id === li.execution_connection) || active.find(c => c.channels.includes(li.channel)) || active.find(c => c.default) || {name: fallback.label, type: fallback.name};
}

const soldOf = li => li.stock ? Math.round((li.stock - li.remaining_units) / li.stock * 100) : null;
const COLUMNS = {
  name: {label: "Line item", first: 1, of: li => li.name.toLowerCase()},
  type: {label: "Deal type", first: 1, of: li => mechanisms(li)},
  price: {label: "List price", first: -1, of: li => pr(li).gross_rate ?? 0},
  uses: {label: "Proposals", first: -1, of: li => li.proposals.length},
  sent: {label: "Sent to", first: -1, of: li => holders(li.sent, "route").length + holders(li.sent, "buyer").length},
  sold: {label: "Sold", first: -1, of: li => soldOf(li) ?? -1},
  source: {label: "Ad server", first: 1, of: () => ""},
};

export async function viewLines(main){
  const [{line_items: all}, systems] = await Promise.all([api("/admin/v1/line-items?include_retired=true"), api("/admin/v1/connections")]);
  await refreshCounts();
  const retired = all.filter(li => li.retired), base = show === "retired" ? retired : all.filter(li => !li.retired);
  const ticks = [channelTicks(all, channels)];
  COLUMNS.source.of = li => adServerOf(li, systems).name;
  const {of} = COLUMNS[sort.by];
  const rows = base.filter(li => !channels.size || channels.has(li.channel)).sort((a, b) => { const x = of(a), y = of(b); return (x < y ? -1 : x > y ? 1 : 0) * sort.dir || a.name.localeCompare(b.name); });
  const th = by => { const on = sort.by === by; return `<th${on ? ` aria-sort="${sort.dir > 0 ? "ascending" : "descending"}"` : ""}><button class="sort" data-sort="${by}">${COLUMNS[by].label}<span aria-hidden="true">${on ? (sort.dir > 0 ? "↑" : "↓") : ""}</span></button></th>`; };
  const sold = li => { const n = soldOf(li); return n == null ? `<span class="muted">No limit</span>` : `<div class="row" style="flex-wrap:nowrap" title="${fmtNum(li.remaining_units)} of ${fmtNum(li.stock)} left"><div class="bar" style="width:56px"><i style="width:${n}%"></i></div>${n}%</div>`; };
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Line items</h2>
    <div class="toolbar">${all.length ? filterMenu({show: retired.length ? [["active", "In use", all.length - retired.length], ["retired", "Retired", retired.length]] : [], at: show, ticks, open: $(".fmenu", main)?.open}) : ""}
      <button class="btn btn-brand" id="newLine">+ New line item</button></div>
    ${rows.length ? `<div class="tbl-wrap"><table class="tpls lines"><thead><tr>${Object.keys(COLUMNS).map(th).join("")}</tr></thead><tbody>${rows.map(li => `<tr class="click${li.retired ? " muted" : ""}" data-l="${esc(li.line_item_id)}" tabindex="0">
      <td><div class="what" title="${esc(li.name)}">${tile(li.channel)}<span><span class="t">${esc(li.name)}</span><span class="s2"><span class="sid" style="margin:0">${esc(li.line_item_id)}</span></span></span></div></td>
      <td>${esc(mechanisms(li))}</td>
      <td>${pr(li).gross_rate === 0 ? "Included" : `${fmtMoney(pr(li).gross_rate)} <span class="note">${esc(costMethod(pr(li).cost_method))}</span>`}</td>
      <td>${li.proposals.length ? `<span title="${esc(li.proposals.map(p => p.name).join("\n"))}">${li.proposals.length}</span>` : `<span class="muted">None</span>`}</td>
      <td>${placePills(li.line_item_id, li.sent)}</td><td>${sold(li)}</td><td>${mark(adServerOf(li, systems))}</td></tr>`).join("")}</tbody></table></div>`
      : `<div class="empty"><b>${all.length ? "Nothing matches" : "No line items yet"}</b>${all.length ? "Change the filter to see more." : "Add one from your ad server's inventory."}</div>`}</div>`;
  bindRows(main, "l", "line");
  bindPlaces(main, id => { const li = all.find(x => x.line_item_id === id); return {name: li.name, copies: li.sent}; });
  bindFilter(main, {showing: v => { show = v || "active"; }, ticks, again: () => viewLines(main)});
  $$("[data-sort]", main).forEach(b => b.onclick = () => { const by = b.dataset.sort; sort = {by, dir: sort.by === by ? -sort.dir : COLUMNS[by].first}; viewLines(main).then(() => $(`[data-sort="${by}"]`, main)?.focus()); });
  $("#newLine").onclick = () => newLines();
}

/** A line's commitment terms with this minimum spend; its other bounds stay. */
export function withMin(c, min){
  const bounds = (c?.bounds || []).filter(b => b.unit !== "spend"), spend = {...((c?.bounds || []).find(b => b.unit === "spend") || {unit: "spend"}), min};
  if (spend.min != null || spend.max != null) bounds.unshift(spend);
  return bounds.length ? {...c, bounds} : null;
}

/** What a new line's channel has to say about itself (spec §5.7). */
const PLACEMENTS = [["1", "In-stream"], ["2", "With other content"], ["3", "Interstitial"], ["4", "Standalone"]];
const EPISODES = [["new", "New episodes"], ["catalog", "Older episodes"], ["all", "All episodes"]];
function needs({unit, medium, placement, episodes}){
  if (unit.channel === "video") return {video: {placement: {plcmt: +(placement || 1)}}};
  if (unit.channel === "audio") return {audio: {placement: {feed: medium === "podcast" ? 3 : medium === "broadcast" ? 2 : 1}, ...(medium === "podcast" ? {episodes: episodes || "new"} : {})}};
  if (unit.channel === "ooh" && medium !== "static") return {ooh: {delivery_counting: {play_tolerance_ms: 500}}};
  return {};
}

/** Adds a line item for each piece of ad server inventory picked. The rest of its fields are edited on its page. */
async function newLines(){
  const {units, adapter} = await act(() => api("/admin/v1/inventory"));
  let picks = [];
  const d = drawer({title: "New line item", sub: `From the inventory in ${esc(adapter)}. Prices go on the rate card.`,
    body: `<div class="fld"><label for="nFind">Inventory</label><input id="nFind" type="search" placeholder="Find by name or channel"></div><div id="nl" style="display:grid;gap:10px"></div><p class="err" id="nErr" role="alert"></p>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="nGo">Add</button>`});
  const choose = (p, key, label, options) => `<div class="fld"><label>${label}<select data-f="${key}" data-u="${esc(p.id)}">${options.map(([v, name]) => `<option value="${v}"${p[key] === v ? " selected" : ""}>${esc(name)}</option>`).join("")}</select></label></div>`;
  const number = (p, key, label, min) => `<div class="fld"><label>${label}<input type="number" step="any" min="${min}" data-f="${key}" data-u="${esc(p.id)}" value="${p[key] ?? ""}"></label></div>`;
  const fields = p => `<div class="fld"><label>Name<input data-f="name" data-u="${esc(p.id)}" value="${esc(p.name)}" maxlength="120"></label></div><div class="grid2">${number(p, "rate", "List price, CPM", 0)}${number(p, "floor", "Floor", 0)}${number(p, "cap", "Units to sell", 1)}${number(p, "min", "Minimum spend", 0)}
    ${MEDIA[p.unit.channel] ? choose(p, "medium", "Medium", MEDIA[p.unit.channel].map(m => [m, m])) : ""}${p.unit.channel === "video" ? choose(p, "placement", "Where it plays", PLACEMENTS) : ""}${p.unit.channel === "audio" && p.medium === "podcast" ? choose(p, "episodes", "Episodes", EPISODES) : ""}</div>`;
  const render = () => {
    const words = $("#nFind", d).value.toLowerCase().split(/\s+/).filter(Boolean);
    $("#nl", d).innerHTML = units.filter(u => picks.some(p => p.id === u.id) || words.every(w => `${u.name} ${u.channel}`.toLowerCase().includes(w))).map(u => { const p = picks.find(x => x.id === u.id);
      return `<div class="linecard"><label class="pick" style="background:var(--surface)"><input type="checkbox" data-unit="${esc(u.id)}"${p ? " checked" : ""}>${tile(u.channel)}<span class="grow"><b>${esc(u.name)}</b><small>${fmtNum(u.capacity_units)} available${u.attributes?.connection ? ` · ${esc(u.attributes.connection)}` : ""}</small></span></label>${p ? fields(p) : ""}</div>`; }).join("") || `<p class="note">Nothing matches.</p>`;
    $("#nGo", d).textContent = picks.length > 1 ? `Add ${picks.length}` : "Add";
    $$("[data-unit]", d).forEach(c => c.onchange = () => { const u = units.find(x => x.id === c.dataset.unit); if (c.checked) picks.push({id: u.id, unit: u, name: u.name, rate: null, floor: null, cap: u.capacity_units || null, min: null, medium: MEDIA[u.channel]?.[0] || null}); else picks = picks.filter(x => x.id !== u.id); render(); $(`[data-unit="${CSS.escape(u.id)}"]`, d)?.focus(); });
    $$("[data-f]", d).forEach(i => i.oninput = () => { picks.find(x => x.id === i.dataset.u)[i.dataset.f] = i.type === "number" ? (i.value === "" ? null : +i.value) : i.value; if (i.dataset.f === "medium") render(); });
  };
  const lineFor = p => {
    const ch = p.unit.channel, formats = p.unit.formats.filter(f => /^[\w-]+$/.test(f)).map(f => `${ch === "ooh" ? "dooh" : ch}/${f}`);
    return {line_item_id: p.id.replace(/^au-/, ""), name: p.name.trim(), channel: ch, medium: p.medium,
      pricing: [{pricing_id: "cpm", cost_method: "CPM", gross_rate: p.rate, min_rate: p.floor, currency: "USD"}],
      formats: formats.length ? {available: formats, included: formats} : null,
      commitment: withMin(null, p.min), inventory_refs: [p.id], capacity_units: p.cap, ...needs(p), execution_connection: p.unit.attributes?.connection_id || null};
  };
  $("#nFind", d).oninput = render;
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#nGo", d).onclick = async e => {
    const wrong = !picks.length ? "Pick some inventory." : picks.some(p => !p.name.trim()) ? "Each line item needs a name." : picks.some(p => !(p.rate > 0)) ? "Each line item needs a list price above zero." : picks.some(p => p.floor > p.rate) ? "A floor can't be above its list price." : "";
    if (wrong) { $("#nErr", d).textContent = wrong; return; }
    e.target.disabled = true;
    let made;
    try { while (picks.length) { made = await api("/admin/v1/line-items", {method: "POST", body: lineFor(picks[0])}); picks.shift(); } }
    catch (err) { render(); $("#nErr", d).textContent = err.message; e.target.disabled = false; return; }
    toast("Added"); closeDrawer(); location.hash = "line/" + encodeURIComponent(made.line_item_id);
  };
  render();
}
