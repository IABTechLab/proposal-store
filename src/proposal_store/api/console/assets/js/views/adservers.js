/** Ad servers: where bookings go, set up once per system. */

import { act, api } from "../api.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, CHANNEL_NAMES, esc, tile } from "../util.js";

export async function viewAdServers(main){
  const {connections, types, fallback} = await api("/admin/v1/connections");
  const active = connections.filter(c => c.active);
  const goesTo = ch => active.find(c => c.channels.includes(ch)) || active.find(c => c.default);
  main.innerHTML = `<div class="wrap page">
    <div class="ph"><div><h2 class="sr">Ad servers</h2><p>Where bookings go. Set up each system once; every booked line goes to the one that books its channel, and its creative, targeting and delivery follow it there.</p></div>
      <div class="row"><button class="btn btn-brand" id="addConn">+ Ad server</button></div></div>
    ${connections.length ? `<div class="section"><div class="tbl-wrap"><table><thead><tr><th>Ad server</th><th>Type</th><th>Books</th><th>Mode</th><th></th></tr></thead><tbody>
      ${connections.map(c => `<tr><td><span class="t">${esc(c.name)} ${c.default ? badge("open","Default") : ""} ${c.active ? "" : badge("withdrawn","Off")}</span><span class="s">${esc(c.connection_id)}</span></td>
        <td>${esc(c.type_label)}</td>
        <td><div class="topics">${c.channels.map(ch => `<span class="topic">${esc(CHANNEL_NAMES[ch] || ch)}</span>`).join("")}${c.default ? `<span class="note">and anything no other claims</span>` : ""}${!c.channels.length && !c.default ? `<span class="note">only lines pinned to it</span>` : ""}</div></td>
        <td>${c.mode === "live" ? badge("ok","Live") : badge("pending","Sandbox")}</td>
        <td class="num"><div class="row" style="justify-content:flex-end;flex-wrap:nowrap"><button class="btn btn-ghost btn-sm" data-ctest="${esc(c.connection_id)}">Test</button><button class="btn btn-ghost btn-sm" data-cedit="${esc(c.connection_id)}">Edit</button>${c.in_use ? "" : `<button class="btn btn-danger btn-sm" data-cdel="${esc(c.connection_id)}">Remove</button>`}</div></td></tr>`).join("")}
    </tbody></table></div></div>
    <div class="section"><h3 class="sec-h">Where each channel books</h3><div class="tbl-wrap"><table><thead><tr><th>Channel</th><th>Books in</th></tr></thead><tbody>
      ${Object.keys(CHANNEL_NAMES).map(ch => { const c = goesTo(ch); return `<tr><td><span class="row" style="gap:10px;flex-wrap:nowrap">${tile(ch)}<span>${esc(CHANNEL_NAMES[ch])}</span></span></td><td>${c ? esc(c.name) : `<span class="muted">${esc(fallback.label)} · from .env</span>`}</td></tr>`; }).join("")}
    </tbody></table></div><p class="note" style="margin-top:8px">A line item can also be tied to one ad server, on its own page.</p></div>`
    : `<div class="empty"><b>No ad servers set up here yet</b>Every booking goes to ${esc(fallback.label)}, which <span class="mono">.env</span> chooses (<span class="mono">PROPOSAL_STORE_EXECUTION</span>). Add your ad servers to send each channel where it already books.</div>`}
  </div>`;
  const again = () => viewAdServers(main);
  $("#addConn").onclick = () => connectionDrawer(null, types, again);
  $$("[data-cedit]", main).forEach(b => b.onclick = () => connectionDrawer(connections.find(c => c.connection_id === b.dataset.cedit), types, again));
  $$("[data-cdel]", main).forEach(b => b.onclick = async () => { if (!confirm("Remove this ad server? New bookings for its channels go elsewhere.")) return; await act(() => api(`/admin/v1/connections/${encodeURIComponent(b.dataset.cdel)}`, {method:"DELETE"}), "Ad server removed"); again(); });
  $$("[data-ctest]", main).forEach(b => b.onclick = async () => {
    b.disabled = true;
    const r = await act(() => api(`/admin/v1/connections/${encodeURIComponent(b.dataset.ctest)}/test`, {method:"POST"})).finally(() => { b.disabled = false; });
    if (r.ok) toast(`Connected (${r.mode}): ${r.units} inventory units in ${r.channels.join(", ") || "no channels"}`); else toast(r.error, true);
  });
}

/** Add or edit an ad server: its type decides the settings to fill in. Secrets are never shown again. */
export function connectionDrawer(conn, types, done){
  const editing = !!conn;
  const state = {type: conn?.type || types[0].key};
  const d = drawer({title: editing ? `Edit ${esc(conn.name)}` : "Add an ad server",
    sub: "Set it up once. Leave the credentials empty to run it in its sandbox.",
    body:`<form id="connF" style="display:grid;gap:12px">
      <div class="grid2"><div class="fld"><label for="c_name">Name</label><input id="c_name" name="name" required value="${esc(conn?.name || "")}" placeholder="Harbor GAM 360"></div>
        <div class="fld"><label for="c_id">Id</label><input id="c_id" name="connection_id" required pattern="[a-z0-9][a-z0-9_\\-]{0,47}" value="${esc(conn?.connection_id || "")}" ${editing ? "readonly" : ""} placeholder="harbor-gam"></div></div>
      <div class="fld"><label for="c_type">Type</label><select id="c_type" name="type" ${editing && conn.in_use ? "disabled" : ""}>${types.map(t => `<option value="${esc(t.key)}" ${t.key === state.type ? "selected" : ""}>${esc(t.label)}</option>`).join("")}</select><small class="note" id="c_desc"></small></div>
      <div id="c_fields" style="display:grid;gap:12px"></div>
      <div class="fld"><label>Channels it books</label><div class="topics" id="c_ch">${Object.entries(CHANNEL_NAMES).map(([k, n]) => `<label class="pick" style="padding:6px 10px"><input type="checkbox" value="${k}" ${conn?.channels.includes(k) ? "checked" : ""}><span>${esc(n)}</span></label>`).join("")}</div></div>
      <label class="pick"><input type="checkbox" id="c_default" ${conn?.default ? "checked" : ""}><span><b>Default</b><small>Also books every channel no other ad server claims</small></span></label>
      ${editing ? `<label class="pick"><input type="checkbox" id="c_active" ${conn.active ? "checked" : ""}><span><b>On</b><small>Off: new bookings go elsewhere; what it booked still reaches it</small></span></label>` : ""}
      <p class="err" id="c_err"></p></form>`,
    foot:`<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" form="connF" type="submit">Save</button>`});
  const fields = () => {
    const t = types.find(x => x.key === state.type);
    $("#c_desc", d).textContent = t.description + (t.live_available ? "" : " Sandbox for now: the live connection comes in a later release.");
    $("#c_fields", d).innerHTML = t.fields.map(f => `<div class="fld"><label for="cf_${esc(f.key)}">${esc(f.label)}${f.live ? " (live)" : ""}</label><input id="cf_${esc(f.key)}" data-field="${esc(f.key)}" ${f.secret ? `type="password" autocomplete="off"` : ""} value="${esc(conn && conn.type === t.key ? conn.config[f.key] || "" : "")}" placeholder="${f.secret && conn?.config[f.key] ? "Saved; type to replace" : ""}">${f.help ? `<small class="note">${esc(f.help)}</small>` : ""}</div>`).join("");
  };
  $("#c_type", d).onchange = e => { state.type = e.target.value; fields(); };
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#connF", d).onsubmit = async e => {
    e.preventDefault();
    const id = $("#c_id", d).value.trim();
    const body = {name: $("#c_name", d).value.trim(), type: state.type, default: $("#c_default", d).checked, active: editing ? $("#c_active", d).checked : true,
      channels: $$("#c_ch input:checked", d).map(i => i.value), config: Object.fromEntries($$("[data-field]", d).map(i => [i.dataset.field, i.value.trim()]).filter(([, v]) => v))};
    try { await api(`/admin/v1/connections/${encodeURIComponent(id)}`, {method:"PUT", body}); toast(editing ? "Ad server saved" : "Ad server added"); closeDrawer(); done(); }
    catch (err) { $("#c_err", d).textContent = err.message; }
  };
  fields();
}
