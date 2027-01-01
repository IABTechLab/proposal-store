/** The Agent Registry: its page in Settings, adding a buyer by hand, and linking or re-checking a buyer.
 * Registry text is the listing company's own words: always escaped. */

import { act, api } from "../api.js";
import { pct } from "../components/discount.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, esc, fmtTime } from "../util.js";

const MODES = [
  ["off", "Off", "Add buyers by hand only."],
  ["sandbox", "Sandbox", "A made-up list, for demos. No network."],
  ["temporary", "Temporary", "Anonymous 60-minute token from the registry. No setup; rate-limited."],
  ["permanent", "Permanent", "A Tools Portal account's token. Exact domain lookups; falls back to temporary if refused."],
];

/** What the registry said about a buyer. */
export function registryState(b){
  const r = b.registry;
  if (!r) return `<span class="muted">Not checked</span>`;
  const state = !r.found ? badge("failed", "Not found") : r.domain_verified ? badge("ok", "Verified domain") : badge("pending", "Not verified");
  return `<span title="${esc(r.primary_domain)} · checked ${esc(fmtTime(r.checked_at))}">${state}</span>`;
}

/** Settings: how the store reaches the registry. The token is never shown again. */
export async function viewRegistry(main){
  const reg = await api("/admin/v1/registry"), done = () => viewRegistry(main);
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Registry</h2><form id="regF" style="display:grid;gap:12px;max-width:640px">
      <div class="fld"><label>Access</label><div style="display:grid;gap:8px">${MODES.map(([k, l, help]) => `<label class="pick"><input type="radio" name="mode" value="${k}" ${reg.mode === k ? "checked" : ""}><span class="grow"><b>${esc(l)}</b><small>${esc(help)}</small></span></label>`).join("")}</div></div>
      <div class="fld"><label for="r_url">Registry URL</label><input id="r_url" name="url" value="${esc(reg.url)}"></div>
      <div class="fld" id="r_tok"><label for="r_token">Tools Portal token</label><input id="r_token" name="token" type="password" autocomplete="off" placeholder="${reg.token ? (reg.token_source === "env" ? "Set in .env; type to replace" : "Saved; type to replace") : "Paste the token"}"><small class="note">Kept by the store, never shown again. Or set PROPOSAL_STORE_REGISTRY_TOKEN in .env.</small></div>
      <label class="pick" id="r_fb"><input type="checkbox" name="fallback" ${reg.fallback ? "checked" : ""}><span><b>Fall back to temporary</b><small>If the registry refuses the token, read with an anonymous token instead</small></span></label>
      <p class="note" id="r_status">${reg.status ? (reg.status.ok ? `Last read: ${reg.status.agents} agents with ${esc(reg.status.mode_used)} access, ${fmtTime(reg.status.checked_at)}.` : `Last read failed: ${esc(reg.status.error)}`) : ""}</p>
      <p class="err" id="r_err" role="alert"></p><div class="row"><button class="btn btn-brand" type="submit">Save</button><button type="button" class="btn btn-ghost" id="r_test">Save and test</button></div></form></div>`;
  const d = main;
  const mode = () => $('input[name="mode"]:checked', d)?.value || "off";
  const sync = () => { const m = mode(); $("#r_tok", d).hidden = $("#r_fb", d).hidden = m !== "permanent"; $("#r_url", d).closest(".fld").hidden = m === "off" || m === "sandbox"; };
  $$('input[name="mode"]', d).forEach(i => i.onchange = sync); sync();
  const save = () => api("/admin/v1/registry", {method:"PUT", body:{mode: mode(), url: $("#r_url", d).value.trim() || null, token: $("#r_token", d).value.trim() || null, fallback: $('input[name="fallback"]', d).checked}});
  $("#regF", d).onsubmit = async e => { e.preventDefault(); try { await save(); toast("Saved"); done(); } catch (err) { $("#r_err", d).textContent = err.message; } };
  $("#r_test", d).onclick = async () => {
    $("#r_err", d).textContent = ""; $("#r_status", d).textContent = "Reading the registry…";
    try { await save(); const r = await api("/admin/v1/registry/test", {method:"POST"});
      $("#r_status", d).textContent = r.ok ? `Connected with ${r.mode_used} access: ${r.agents} agents, ${r.buy_side} on the buy side.` : "";
      if (!r.ok) $("#r_err", d).textContent = r.error; }
    catch (err) { $("#r_status", d).textContent = ""; $("#r_err", d).textContent = err.message; }
  };
}

/** A list of registry agents to choose from. `pick(agent)` runs when one is chosen. */
function picker(host, {q = "", action = "Use", pick}){
  host.innerHTML = `<div style="display:grid;gap:10px">
    <div class="row" style="flex-wrap:nowrap"><input id="g_q" class="grow" placeholder="Name or domain, e.g. agency-alpha.example" value="${esc(q)}" aria-label="Search the Agent Registry"><label class="row" style="gap:6px;flex-wrap:nowrap;font-size:13px"><input type="checkbox" id="g_buy" checked> Buy side only</label></div>
    <p class="note" id="g_note"></p><div id="g_list" style="display:grid;gap:8px"></div></div>`;
  let timer = 0, seq = 0;
  const load = async () => {
    const n = ++seq, list = $("#g_list", host), note = $("#g_note", host);
    if (!list) return; // the picker was replaced (an agent was chosen) or closed
    const params = new URLSearchParams({q: $("#g_q", host).value.trim(), side: $("#g_buy", host).checked ? "buyer" : "all"});
    try {
      const r = await api(`/admin/v1/registry/agents?${params}`);
      if (n !== seq || !list.isConnected) return; // a newer search, or the picker is gone
      note.textContent = `${r.total} found · read with ${r.mode_used} access${r.total > r.agents.length ? ` · showing ${r.agents.length}` : ""}`;
      list.innerHTML = r.agents.map(a => `<div class="pick" style="cursor:default"><span class="grow"><b>${esc(a.agent_name)}</b>
        <small>${esc(a.primary_domain)} · ${esc(a.category || "no category")}${a.legal_name ? ` · ${esc(a.legal_name)}` : ""}</small>
        <span class="row" style="gap:6px;margin-top:4px">${a.domain_verified ? badge("ok", "Verified domain") : badge("pending", "Domain not verified")}${a.gpp_id ? `<span class="topic">GPP ${esc(a.gpp_id)}</span>` : ""}${a.linked_buyer ? `<span class="topic">Linked to ${esc(a.linked_buyer)}</span>` : a.domain_buyer ? `<span class="topic">Domain used by ${esc(a.domain_buyer)}</span>` : ""}</span></span>
        <button class="btn btn-ghost btn-sm" data-agent="${a.id}">${esc(action)}</button></div>`).join("") || `<div class="empty">No agents match. Most buyers are not listed yet; add them by hand.</div>`;
      $$("[data-agent]", list).forEach(b => b.onclick = () => pick(r.agents.find(a => String(a.id) === b.dataset.agent)));
    } catch (err) { if (n === seq && list.isConnected) { note.textContent = ""; list.innerHTML = `<p class="err">${esc(err.message)}</p>`; } }
  };
  $("#g_q", host).oninput = () => { clearTimeout(timer); timer = setTimeout(load, 200); };
  $("#g_buy", host).onchange = load;
  load();
}

/** "volt | volt.example | Volt Motors, Inc.; kite" or a plain "volt, kite". Only those with details can be named on a proposal. */
export function advertisersFrom(text){
  const rows = text.split(text.includes("|") ? ";" : ",").map(r => r.split("|").map(s => s.trim())).filter(([id]) => id);
  return {advertisers: rows.map(([id]) => id), advertiser_parties: Object.fromEntries(rows.filter(r => r[1] && r[2]).map(([id, domain, legal_name]) => [id, {domain, legal_name}]))};
}

const KINDS = [["agency", "Agency"], ["advertiser", "Brand"], ["dsp", "DSP"], ["agent", "Buying agent"]];

/** Add a buyer by hand. Discover adds the ones in the registry. */
export function addBuyerDrawer(done){
  const d = drawer({title:"New buyer", sub:"It can connect as soon as you add it.",
    body:`<form id="bf" style="display:grid;gap:12px">
      <div class="fld"><label for="b_name">Company</label><input id="b_name" name="name" required></div>
      <div class="fld"><label for="b_dom">Domain</label><input id="b_dom" name="domain" placeholder="agency.example" required></div>
      <div class="grid2"><div class="fld"><label for="b_kind">Type</label><select id="b_kind" name="kind">${KINDS.map(([k, l]) => `<option value="${k}">${l}</option>`).join("")}</select></div>
        <div class="fld"><label for="b_off">Discount</label>${pct(`id="b_off" name="discount"`, 0, 0, "Discount")}</div></div>
      <div class="fld"><label for="b_adv">Buys for</label><input id="b_adv" name="advertisers" placeholder="volt | volt.example | Volt Motors, Inc."></div>
      <p class="err" id="b_err" role="alert"></p></form>`,
    foot:`<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" form="bf" type="submit">Add</button>`});
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#bf", d).onsubmit = async e => {
    e.preventDefault(); const f = Object.fromEntries(new FormData(e.target)), domain = f.domain.trim().toLowerCase();
    try {
      const {buyers} = await api("/admin/v1/buyers"), same = buyers.find(b => (b.domain || "").toLowerCase() === domain);
      if (same) throw new Error(`${same.name} already uses ${domain}`);
      const base = "buyer_" + (domain.split(".")[0].replace(/[^a-z0-9]+/g, "_") || "new"); let id = base, n = 2; while (buyers.some(b => b.buyer_id === id)) id = `${base}_${n++}`;
      await api(`/admin/v1/buyers/${encodeURIComponent(id)}`, {method:"PUT", body:{buyer_id: id, name: f.name.trim(), domain, kind: f.kind, discount: +f.discount || 0, ...advertisersFrom(f.advertisers)}});
      toast("Buyer added"); closeDrawer(); done();
    } catch (err) { $("#b_err", d).textContent = err.message; }
  };
}

/** Link a buyer already in the store (added by hand, or asking for access) to its registry entry. */
export function linkDrawer(b, done){
  const d = drawer({title:`Link ${b.name} to the Agent Registry`, sub:"Choose the entry for this buyer's agent. The store keeps what the registry says about it, and when.", body:`<div id="l_host"></div>`});
  picker($("#l_host", d), {q: b.domain || b.name, action: "Link", pick: async a => {
    await act(() => api(`/admin/v1/buyers/${encodeURIComponent(b.buyer_id)}/registry`, {method:"POST", body:{agent_id: a.id}}), `Linked to ${a.agent_name}`);
    closeDrawer(); done();
  }});
}

/** Read the linked entry again and say what changed. */
export async function recheck(buyerId, done){
  const r = await act(() => api(`/admin/v1/buyers/${encodeURIComponent(buyerId)}/registry/recheck`, {method:"POST"}));
  toast(!r.found ? "No longer in the Agent Registry; the last details are kept" : r.changed.length ? `Changed in the registry: ${r.changed.join(", ").replace(/_/g, " ")}` : "Checked: nothing changed", !r.found);
  done();
}
