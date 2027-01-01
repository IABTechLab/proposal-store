/** Distribute, Discover: buyers in the Agent Registry and marketplaces the store can reach. Adding one makes it a partner. */

import { act, api } from "../api.js";
import { refreshCounts } from "../app.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { bindFilter, filterMenu } from "../components/menu.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, esc } from "../util.js";
import { KIND } from "./partners.js";

const TYPES = [["agency", "Agency"], ["advertiser", "Brand"], ["dsp", "DSP"], ["agent", "Buying agent"], ["marketplace", "Marketplace"]];
let q = "", types = new Set();

/** The kind of buyer a registry entry becomes. */
const kindOf = a => ["agency", "dsp", "advertiser"].includes(a.category) ? a.category : "agent";

/** Marketplaces to pick by name, each with the one already connected under it. Their registry text is always escaped. */
function marketRows({routes, marketplaces = []}){
  return marketplaces.map(m => ({id: `m:${m.key}`, kind: "marketplace", name: m.label, detail: m.base_url ? "" : "Test version", market: m,
    partner: routes.find(r => r.config.marketplace === m.key || r.route_id === `route_${m.key}`)?.route_id}));
}

const buyerRows = (agents, buyers) => agents.map(a => ({id: `a:${a.id}`, kind: kindOf(a), name: a.legal_name || a.agent_name, detail: a.primary_domain, agent: a,
  partner: a.linked_buyer || a.domain_buyer, waiting: buyers.find(b => b.buyer_id === (a.linked_buyer || a.domain_buyer))?.status === "pending"}));

export async function viewDiscover(main){
  const [reg, routes, {buyers}] = await Promise.all([api("/admin/v1/registry"), api("/admin/v1/routes"), api("/admin/v1/buyers")]);
  let failed = "";
  const found = reg.mode === "off" ? {agents: [], total: 0} : await api(`/admin/v1/registry/agents?${new URLSearchParams({q, side: "buyer"})}`).catch(e => { failed = e.message; return {agents: [], total: 0}; });
  const markets = marketRows(routes).filter(m => m.name.toLowerCase().includes(q.trim().toLowerCase()));
  const all = [...buyerRows(found.agents, buyers), ...markets];
  const rows = all.filter(r => !types.size || types.has(r.kind)).sort((a, b) => !!a.partner - !!b.partner || a.name.localeCompare(b.name));
  const ticks = [["Type", "type", TYPES, types]];
  const verb = r => r.kind === "marketplace" ? "Connect" : "Add";
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Discover</h2>
    <div class="toolbar"><input type="search" class="find" id="dFind" placeholder="Find a company" aria-label="Find a company" value="${esc(q)}">${filterMenu({ticks, open: $(".fmenu", main)?.open})}</div>
    ${reg.mode === "off" ? `<p class="note gap">Buyers are hidden because the registry is off. <a href="#registry">Turn it on</a></p>` : failed ? `<p class="err gap" role="alert">${esc(failed)} <a href="#registry">Check the registry</a></p>` : ""}
    ${rows.length ? `<div class="tbl-wrap conns"><table class="tpls"><thead><tr><th>Company</th><th>Type</th><th>Verified</th><th></th></tr></thead><tbody>${rows.map(r => `<tr class="click" data-row="${esc(r.id)}" tabindex="0">
      <td><span class="t">${esc(r.name)}</span><span class="s">${esc(r.detail)}</span></td><td>${KIND[r.kind]}</td>
      <td>${r.agent ? (r.agent.domain_verified ? badge("ok", "Verified domain") : `<span class="muted">Not verified</span>`) : ""}</td>
      <td class="num">${r.waiting ? `<a href="#partners">Wants access</a>` : r.partner ? `<span class="muted">Added</span>` : `<button class="btn btn-ghost btn-sm" data-add="${esc(r.id)}" aria-label="${verb(r)} ${esc(r.name)}">${verb(r)}</button>`}</td></tr>`).join("")}</tbody></table></div>`
      : `<div class="empty"><b>Nothing matches</b>Change the search or the filter to see more.</div>`}
    ${found.total > found.agents.length ? `<p class="note" style="margin-top:12px">Showing ${found.agents.length} of ${found.total} buyers. Search to find others.</p>` : ""}</div>`;

  const again = () => viewDiscover(main);
  const get = id => rows.find(r => r.id === id);
  const add = async r => {
    try { await act(() => r.market ? connectMarket(r.market) : addBuyer(r.agent, buyers)); } catch { return; }
    closeDrawer(); toast(`${r.name} added to Partners`); refreshCounts(); await again(); $("#dFind")?.focus();
  };
  let timer = 0;
  $("#dFind").oninput = e => { q = e.target.value; clearTimeout(timer); timer = setTimeout(async () => { if (!e.target.isConnected) return; const at = e.target.selectionStart; await again(); const box = $("#dFind"); if (box) { box.focus(); box.setSelectionRange(at, at); } }, 250); };
  bindFilter(main, {ticks, again});
  $$("[data-add]", main).forEach(b => b.onclick = async e => { e.stopPropagation(); b.disabled = true; await add(get(b.dataset.add)); b.disabled = false; });
  $$("a", main).forEach(a => a.addEventListener("click", e => e.stopPropagation()));
  $$("[data-row]", main).forEach(tr => {
    tr.onclick = () => { const r = get(tr.dataset.row); r.partner ? location.hash = "partners/" + encodeURIComponent(r.partner) : about(r, verb(r), () => add(r)); };
    tr.onkeydown = e => e.key === "Enter" && e.target === tr && tr.click();
  });
}

/** What is known about a company before it is added. */
function about(r, verb, go){
  const a = r.agent, facts = a ? [["Domain", a.primary_domain], ["Type", KIND[r.kind]], ["Agent", a.agent_name], ["Agent address", a.endpoint_url], ["Certified", a.certifications.join(", ")]] : [["Type", "Marketplace"], ["Connection", r.market.base_url ? "Live once you add your token" : "Test version. Nothing is sent to it."]];
  const d = drawer({title: r.name, sub: esc(a?.description || ""), body: `<dl class="kv">${facts.filter(([, v]) => v).map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="dGo">${verb}</button>`});
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#dGo", d).onclick = async e => { e.target.disabled = true; await go(); e.target.disabled = false; };
}

const connectMarket = m => api(`/admin/v1/routes/${encodeURIComponent(`route_${m.key}`)}`, {method: "PUT", body: {route_id: `route_${m.key}`, name: m.label, adapter: m.adapter,
  config: {marketplace: m.key, ...(m.base_url ? {base_url: m.base_url} : {})}, ...(m.domain ? {nodes: [{domain: m.domain, role: "reseller", name: m.label, hp: true}]} : {})}});

/** Adds a registry entry as a buyer, under an id nobody has, and keeps what the registry said about it. */
async function addBuyer(agent, buyers){
  const {suggested} = await api(`/admin/v1/registry/agents/${agent.id}`);
  let id = suggested.buyer_id, n = 2; while (buyers.some(b => b.buyer_id === id)) id = `${suggested.buyer_id}_${n++}`;
  await api(`/admin/v1/buyers/${encodeURIComponent(id)}`, {method: "PUT", body: {...suggested, buyer_id: id}});
  await api(`/admin/v1/buyers/${encodeURIComponent(id)}/registry`, {method: "POST", body: {agent_id: agent.id}});
}
