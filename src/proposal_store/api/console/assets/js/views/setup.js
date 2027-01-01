/** Settings: the lists a seller sets up once. Blocked categories, audiences, creative sizes and keys. */

import { act, api } from "../api.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, esc, fmtTime } from "../util.js";

const page = (title, add, table, under = "") => `<div class="wrap page"><h2 class="sr">${title}</h2>${under ? `<div class="crumbs"><a href="#modules">Modules</a>/<span style="color:var(--ink)">${title}</span></div>` : ""}${add ? `<div class="toolbar"><button class="btn btn-brand" id="addOne">+ New</button></div>` : ""}${table}</div>`;
const table = (heads, rows) => `<div class="tbl-wrap"><table><thead><tr>${heads.map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>`;
const empty = (title, text) => `<div class="empty"><b>${title}</b>${text}</div>`;
const remove = (attr, id, name) => `<td class="num"><button class="icon-btn" ${attr}="${esc(id)}" aria-label="Remove ${esc(name)}">×</button></td>`;

function formDrawer(title, fields, submit, done){
  const d = drawer({title, body: `<form id="ff" style="display:grid;gap:12px">${fields.map(([k, label, {options, optional, hint} = {}]) => `<div class="fld"><label for="f_${k}">${esc(label)}</label>${options ? `<select id="f_${k}" name="${k}">${options.map(([v, name]) => `<option value="${esc(v)}">${esc(name)}</option>`).join("")}</select>` : `<input id="f_${k}" name="${k}" placeholder="${esc(hint || "")}" ${optional ? "" : "required"}>`}</div>`).join("")}<p class="err" id="fErr" role="alert"></p></form>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" form="ff" type="submit">Save</button>`});
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#ff", d).onsubmit = async e => { e.preventDefault(); try { await submit(Object.fromEntries(new FormData(e.target))); toast("Saved"); closeDrawer(); done(); } catch (err) { $("#fErr", d).textContent = err.message; } };
}

const bindRemove = (main, attr, path, again) => $$(`[${attr}]`, main).forEach(b => b.onclick = async () => { try { await act(() => api(`${path}/${encodeURIComponent(b.getAttribute(attr))}`, {method: "DELETE"}), "Removed"); } catch { return; } again(); });

/** Categories that can't be sold in a place. A booking that breaks one is refused. */
export async function viewBlocked(main){
  const {policies} = await api("/admin/v1/policies"), again = () => viewBlocked(main);
  main.innerHTML = page("Blocked categories", true, policies.length ? table(["Place", "Blocked categories", "Note", ""], policies.map(p => `<tr><td>${p.market === "*" ? "Everywhere" : esc(p.market)}</td><td>${p.blocked_categories.map(c => `<span class="topic">${esc(c)}</span>`).join(" ")}</td><td class="muted">${esc(p.note || "")}</td>${remove("data-unpol", p.rule_id, `the rule for ${p.market}`)}</tr>`)) : empty("Nothing is blocked", "Add a category you can't sell somewhere."));
  bindRemove(main, "data-unpol", "/admin/v1/policies", again);
  $("#addOne").onclick = () => formDrawer("Block a category", [["market", "Place", {hint: "US-UT, or * for everywhere"}], ["blocked_categories", "Categories", {hint: "alcohol, gambling"}], ["note", "Note", {optional: true}]], v => {
    const base = `rule_${v.market.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "") || "everywhere"}`; let id = base, n = 2; while (policies.some(p => p.rule_id === id)) id = `${base}_${n++}`;
    return api(`/admin/v1/policies/${encodeURIComponent(id)}`, {method: "PUT", body: {rule_id: id, market: v.market.trim(), blocked_categories: v.blocked_categories.split(",").map(s => s.trim()).filter(Boolean), note: v.note || null}}); }, again);
}

/** What each audience the seller sells is called in the system it runs in. */
export async function viewAudiences(main){
  const {map} = await api("/admin/v1/audiences"), again = () => viewAudiences(main), where = {ad_server: "Ad server", bidstream: "Bidstream"};
  main.innerHTML = page("Audiences", true, map.length ? table(["Audience", "Runs in", "Its id there", ""], map.map(m => `<tr><td><span class="t">${esc(m.name || m.segment_id)}</span><span class="s">${esc(m.segment_id)}</span></td><td>${where[m.route] || esc(m.route)}</td><td class="mono">${esc(m.ref)}</td>${remove("data-unmap", m.segment_id, m.name || m.segment_id)}</tr>`)) : empty("No audiences yet", "Match one you sell to its id in your ad server."), "modules");
  bindRemove(main, "data-unmap", "/admin/v1/audiences", again);
  $("#addOne").onclick = () => formDrawer("Match an audience", [["segment_id", "Audience id", {hint: "hs:cfo"}], ["name", "Name", {optional: true}], ["route", "Runs in", {options: Object.entries(where)}], ["ref", "Its id there"]],
    v => api(`/admin/v1/audiences/${encodeURIComponent(v.segment_id)}`, {method: "PUT", body: {route: v.route, ref: v.ref, name: v.name || null}}), again);
}

/** The ad formats the seller takes. */
export async function viewCreative(main){
  const {specs} = await api("/admin/v1/creatives/specs");
  main.innerHTML = page("Creative", false, table(["Format", "Size", "Length", "File types", "Largest file"], Object.entries(specs).map(([f, s]) => `<tr><td class="mono">${esc(f)}</td><td>${s.width ? `${s.width}×${s.height}` : "—"}</td><td>${s.duration_s ? s.duration_s + "s" : "—"}</td><td class="note">${esc((s.mime_types || []).join(", "))}${s.vast_versions ? ` · VAST ${esc(s.vast_versions.join("/"))}` : ""}</td><td>${s.max_file_kb ? s.max_file_kb + " KB" : "—"}</td></tr>`)), "modules");
}

/** Every key that opens the store. */
export async function viewKeys(main){
  const [{keys}, {buyers}, {routes}] = await Promise.all([api("/admin/v1/keys"), api("/admin/v1/buyers"), api("/admin/v1/routes")]);
  const who = k => k.kind === "operator" ? "Your team" : buyers.find(b => b.buyer_id === k.subject)?.name || routes.find(r => r.route_id === k.subject)?.name || k.subject;
  main.innerHTML = page("Keys", false, keys.length ? table(["Key", "For", "Made", ""], keys.map(k => `<tr><td class="mono">${esc(k.key_prefix)}…</td><td>${esc(who(k))}</td><td>${fmtTime(k.created_at)}</td><td class="num">${k.revoked_at ? badge("withdrawn", "Cancelled") : `<button class="btn btn-danger btn-sm" data-revoke="${esc(k.key_prefix)}">Cancel</button>`}</td></tr>`)) : empty("No keys", "Make one from a marketplace."));
  $$("[data-revoke]", main).forEach(b => b.onclick = async () => { if (!confirm("Cancel this key? Anything using it stops working.")) return; try { await act(() => api(`/admin/v1/keys/${encodeURIComponent(b.dataset.revoke)}/revoke`, {method: "POST"}), "Key cancelled"); } catch { return; } viewKeys(main); });
}
