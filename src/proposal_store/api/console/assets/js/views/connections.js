/** Settings, Connections: each system the seller uses, signed in to once. Workflow picks from these. */

import { act, api } from "../api.js";
import { toast } from "../components/toast.js";
import { $, $$, esc } from "../util.js";

export const ROLES = {ad_server: "Ad server", oms: "OMS", crm: "CRM", ssp: "SSP"};
const at = id => `/admin/v1/connections/${encodeURIComponent(id)}`;
let opened = null;  // the one whose settings are showing

/** Saves a connection as it is, with `edits` on top. */
export const saveConnection = (c, edits = {}) => { const {name, type, channels, every_order, active, config} = c;
  return api(at(c.connection_id), {method: "PUT", body: {name, type, channels, default: c.default, every_order, active, config, ...edits}}); };

/** The first free id and name for one more connection of this type. */
export function nextConnection(t, connections){
  let n = 1; const id = () => n === 1 ? t.key : `${t.key}-${n}`; while (connections.some(c => c.connection_id === id())) n++;
  return {connection_id: id(), name: n === 1 ? t.label : `${t.label} ${n}`, type: t.key, channels: [], default: false, every_order: t.role !== "ad_server", active: false, config: {}};
}

/** One setting: a dropdown when it has set options. */
export const settingInput = (c, f, attrs = "") => { const id = `cf_${esc(c.connection_id)}_${esc(f.key)}`;
  return f.choices?.length ? `<select id="${id}" data-field="${esc(f.key)}" ${attrs}>${f.choices.map(([v, name]) => `<option value="${esc(v)}"${(c.config[f.key] || "") === v ? " selected" : ""}>${esc(name)}</option>`).join("")}</select>`
    : `<input id="${id}" data-field="${esc(f.key)}" ${f.secret ? `type="password" autocomplete="off"` : ""} value="${esc(f.secret ? "" : c.config[f.key] || "")}" ${f.secret && c.config[f.key] ? `placeholder="Saved; type to replace"` : ""} ${attrs}>`; };

export async function viewConnections(main, id){
  if (id) opened = id;
  const {connections, types} = await api("/admin/v1/connections"), typeOf = c => types.find(t => t.key === c.type);
  const systems = connections.filter(c => typeOf(c) && typeOf(c).role !== "file");
  const form = c => { const t = typeOf(c); return `<tr class="wset"><td colspan="5"><form data-form="${esc(c.connection_id)}">
      ${t.live_available ? "" : `<p class="note">Test version only. The live ${esc(t.label)} connection isn't built yet.</p>`}
      <div class="grid2">${t.fields.map(f => `<div class="fld"><label for="cf_${esc(c.connection_id)}_${esc(f.key)}">${esc(f.label)}</label>${settingInput(c, f)}${f.help ? `<small class="note">${esc(f.help)}</small>` : ""}</div>`).join("")}</div>
      <p class="err" role="alert"></p><div class="row"><button class="btn btn-brand btn-sm" type="submit">Save</button><button class="btn btn-ghost btn-sm" type="button" data-test>Test</button></div></form></td></tr>`; };
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Connections</h2>
    <div class="toolbar"><details class="fmenu"><summary class="btn btn-brand" id="newConn">+ New</summary><div class="fpanel">${Object.entries(ROLES).map(([role, name]) => `<fieldset><legend>${name}</legend>${types.filter(t => t.role === role).map(t => `<button data-new="${esc(t.key)}">${esc(t.label)}</button>`).join("")}</fieldset>`).join("")}</div></details></div>
    ${systems.length ? `<div class="tbl-wrap conns"><table><thead><tr><th>Name</th><th>System</th><th>Connection</th><th>In workflow</th><th></th></tr></thead><tbody>
    ${systems.map(c => `<tr><td><label class="wname"><input data-name="${esc(c.connection_id)}" value="${esc(c.name)}" maxlength="60" aria-label="Name of ${esc(c.name)}"></label></td><td>${esc(c.type_label)} <span class="note">${ROLES[typeOf(c).role]}</span></td>
      <td><button class="btn btn-ghost btn-sm" id="c-${esc(c.connection_id)}" data-set="${esc(c.connection_id)}" aria-expanded="${opened === c.connection_id}">${c.mode === "live" ? "Live" : "Sandbox"}</button></td><td>${c.active ? "Yes" : `<span class="muted">No</span>`}</td>
      <td class="num">${c.in_use ? "" : `<button class="icon-btn" data-drop="${esc(c.connection_id)}" aria-label="Remove ${esc(c.name)}">×</button>`}</td></tr>${opened === c.connection_id ? form(c) : ""}`).join("")}</tbody></table></div>`
      : `<div class="empty"><b>No connections yet</b>Add the systems you book in.</div>`}</div>`;

  const again = async () => { const focus = document.activeElement?.id; await viewConnections(main); if (focus) document.getElementById(focus)?.focus(); };
  const change = async (job, said) => { try { await act(job, said); } catch { /* act said why */ } await again(); };
  const get = id => connections.find(c => c.connection_id === id);
  $$("[data-new]", main).forEach(b => b.onclick = () => { const c = nextConnection(types.find(t => t.key === b.dataset.new), connections); opened = c.connection_id; change(() => saveConnection(c), "Added"); });
  $$("[data-set]", main).forEach(b => b.onclick = () => { opened = opened === b.dataset.set ? null : b.dataset.set; again(); });
  $$("[data-name]", main).forEach(el => el.onchange = () => { const c = get(el.dataset.name), name = el.value.trim(); if (name) change(() => saveConnection(c, {name}), "Saved"); else el.value = c.name; });
  $$("[data-drop]", main).forEach(b => b.onclick = () => { const c = get(b.dataset.drop); if (confirm(c.active ? `Remove ${c.name}? It leaves the workflow too.` : `Remove ${c.name}?`)) change(() => api(at(c.connection_id), {method: "DELETE"}), "Removed"); });
  $$("[data-form]", main).forEach(f => {
    const c = get(f.dataset.form), err = $(".err", f);
    const save = () => saveConnection(c, {config: Object.fromEntries($$("[data-field]", f).map(i => [i.dataset.field, i.value.trim()]).filter(([, v]) => v))});
    f.onsubmit = async e => { e.preventDefault(); err.textContent = ""; try { await save(); toast("Saved"); await again(); } catch (x) { err.textContent = x.message; } };
    $("[data-test]", f).onclick = async e => { e.target.disabled = true;
      const r = await act(() => api(`${at(c.connection_id)}/test`, {method: "POST"})).catch(() => null); e.target.disabled = false;
      if (r) toast(r.ok ? `${c.name} answered${r.mode === "live" ? "" : " (sandbox)"}` : r.error, !r.ok); };
  });
}
