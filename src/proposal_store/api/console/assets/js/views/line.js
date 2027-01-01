/** One line item, laid out as OpenProposal defines it and edited in place. */

import { act, api } from "../api.js";
import { route, unsaved } from "../app.js";
import { choices, pool, read } from "../components/choices.js";
import { drawer } from "../components/drawer.js";
import { compact, isSet } from "../components/field.js";
import { CLOSED } from "../components/places.js";
import { options } from "../components/proposal-form.js";
import { setting, startOf } from "../components/settings.js";
import { say } from "../components/terms.js";
import { toast } from "../components/toast.js";
import { IN_APP, LINE_ITEM, PROFILES, SHARED } from "../spec.js";
import { $, $$, badge, costMethod, esc, fmtMoney, fmtNum, minSpend, nice, pr, tile } from "../util.js";
import { adServerOf, MEDIA, withMin } from "./lines.js";

/** Line fields that are only filled in on a proposal that was sent. The page leaves them out. */
const LATER = {
  line: ["status", "hold", "availability", "assets[]", "external_references[]"],
  profile: ["buyer_supplied", "rotation", "material_reference", "app.exclusions"],
};
/** Fields with a place of their own at the top of the page. */
const BASICS = ["line_item_id", "name", "channel", "medium", "pricing[]"];

/** What this store keeps on a line for itself. Everything else on a line is OpenProposal's. */
export const STORE_LINE = ["inventory_refs", "execution_connection", "capacity_units", "capacity_pool", "remaining_units", "requestable_limits", "ext"];
const OWN = {group: "Kept by this store", section: "", own: true, fields: [
  {name: "inventory_refs", meaning: "The ad server's ids for the inventory this line sells. Buyers never see them.", keys: []},
  {name: "requestable_limits", meaning: "How far the store may move on its own when a buyer asks for other terms. Buyers never see it.", keys: []},
  {name: "ext", meaning: "Anything else you keep on the line.", keys: []},
]};
/** What the API adds to a line item for this page. */
const ADDED = ["version", "retired", "updated_at", "stock", "remaining_units", "proposals", "sent"];
const CHOICES = ["properties", "audiences", "formats", "measurement", "cancellation_policy", "exclusivity", "reporting", "transaction_mechanism", "environments", "activation_route", "break_position"];

const bare = name => name.replace("[]", "");
const plainLine = li => Object.fromEntries(Object.entries(li).filter(([k]) => !ADDED.includes(k)));

/** A line's channel profile (spec section 5.7): its own keys, then the ones it shares with other channels. */
export function profileOf(li){
  const p = PROFILES[li.channel];
  if (!p) return null;
  const fields = [...p.fields, ...SHARED.filter(f => f.channels.includes(li.channel) && !p.fields.some(x => x.name === f.name)), ...(["display", "video", "native"].includes(li.channel) ? IN_APP : [])];
  const known = new Set(fields.map(f => f.name));
  const other = Object.keys(li[li.channel] || {}).filter(k => isSet(li[li.channel][k]) && !known.has(k)).map(name => ({name, meaning: "A key this store holds that OpenProposal 1.0 does not name for this channel.", keys: []}));
  return {group: `${nice(li.channel)} profile`, section: p.section, status: p.status, fields: [...fields, ...other]};
}

/** The fields to show, grouped as the spec groups them, each with where it sits. */
function groupsOf(li){
  const p = profileOf(li), service = li.channel === "service";
  const groups = LINE_ITEM.map(g => ({...g, fields: g.fields.filter(f => !BASICS.includes(f.name) && !LATER.line.includes(f.name) && (service || f.name !== "service")).map(f => ({...f, where: "line", section: g.section}))}));
  if (p) groups.push({...p, fields: p.fields.filter(f => !LATER.profile.includes(f.name) && !f.name.includes(".")).map(f => ({...f, where: "profile", section: p.section}))});
  return [...groups, {...OWN, fields: OWN.fields.map(f => ({...f, where: "line", section: ""}))}].filter(g => g.fields.length);
}

/** Fields the spec rules out on a line, so it does not offer to add them (§5.1.2, §5.3.3, §5.7). */
const NOT_SERVICE = ["properties", "content_scope", "audiences", "geo", "daypart", "formats", "specs", "creative_delivery"], NOT_ADDRESSED = ["environments", "device", "frequency_cap"];
const barred = (li, f) => li.channel === "service" ? NOT_SERVICE.includes(bare(f.name)) : li.channel === "audio" && li.medium !== "streaming" && (NOT_ADDRESSED.includes(bare(f.name)) || (li.medium === "podcast" && f.name === "daypart"));

const get = (li, f) => f.where === "profile" ? li[li.channel]?.[bare(f.name)] : li[bare(f.name)];
function put(li, f, value){
  if (f.where === "profile") li[li.channel] = {...li[li.channel], [bare(f.name)]: value};
  else li[bare(f.name)] = value;
}
const empty = f => /^Array|\[\]$/.test(f.type || "") || f.name.endsWith("[]") || ["inventory_refs"].includes(f.name) ? [] : ["requestable_limits", "ext"].includes(f.name) ? {} : null;

export async function viewLine(main, id){
  const [li, {line_items: all}, systems, {collections}] = await Promise.all([api(`/admin/v1/line-items/${encodeURIComponent(id)}`), api("/admin/v1/line-items"), api("/admin/v1/connections"), api("/admin/v1/catalog")]);
  const draft = structuredClone(plainLine(li)), start = JSON.stringify(compact(draft)), groups = groupsOf(li), price = pr(li);
  const open = li.sent.filter(p => !CLOSED.includes(p.stage) && p.audience.kind === "buyer" && p.stage === "open");
  const books = adServerOf(li, systems), pools = all.filter(x => x.line_item_id !== id && !x.capacity_pool);
  main.innerHTML = `<section class="hero"><div class="wrap">
      <div class="crumbs"><a href="#lines">Line items</a>/<span class="mono" style="color:var(--ink)">${esc(id)}</span></div>
      <div class="titled">${tile(li.channel)}<h1>${esc(li.name)}</h1>${li.retired ? badge("withdrawn", "Retired") : ""}
        <details class="fmenu"><summary class="btn btn-ghost">Actions</summary><div class="fpanel"><button id="dupBtn">Duplicate</button><button id="jsonBtn">View JSON</button><button id="retireBtn">${li.retired ? "Restore" : "Retire"}</button></div></details></div>
    </div></section>
    <div class="wrap spec">
      <div>
        <section class="sbox"><div class="sg basics">
          <div class="fld" style="grid-column:1/-1"><label for="bName">Name</label><input id="bName" maxlength="120" value="${esc(li.name)}"></div>
          <div class="fld"><span class="lbl">List price</span><a class="readonly" href="#ratecard">${price.gross_rate === 0 ? "Included" : `${fmtMoney(price.gross_rate, price.currency)} ${esc(costMethod(price.cost_method))}`}<span class="note">Rate card</span></a></div>
          ${MEDIA[li.channel] ? `<div class="fld"><label for="bMedium">Medium</label><select id="bMedium">${options(Object.fromEntries(MEDIA[li.channel].map(m => [m, nice(m)])), li.medium)}</select></div>` : ""}
          ${li.channel === "service" ? "" : `<div class="fld"><label for="bMin">Minimum spend</label><input id="bMin" type="number" min="0" step="any" value="${minSpend(li) ?? ""}" placeholder="None"></div>
          <div class="fld"><label for="bUnits">Units to sell</label><input id="bUnits" type="number" min="1" step="1" value="${li.capacity_units ?? ""}" placeholder="No limit"${li.capacity_pool ? " disabled" : ""}></div>
          <div class="fld"><label for="bPool">Stock</label><select id="bPool"><option value="">Its own</option>${pools.map(x => `<option value="${esc(x.line_item_id)}"${x.line_item_id === li.capacity_pool ? " selected" : ""}>Shared with ${esc(x.name)}</option>`).join("")}</select></div>
          <div class="fld"><label for="bServer">Ad server</label><select id="bServer"><option value="">${esc(li.execution_connection ? "Whichever takes this channel" : `${books.name} (takes this channel)`)}</option>${systems.connections.map(c => `<option value="${esc(c.connection_id)}"${c.connection_id === li.execution_connection ? " selected" : ""}>${esc(c.name)}</option>`).join("")}</select></div>`}
        </div></section>
        <section class="sbox" id="fields"></section>
        <div class="savebar" id="saveBar" hidden><span class="grow" id="saveNote" role="status"></span><button class="btn btn-ghost" id="undoBtn">Discard</button><button class="btn btn-ghost" id="saveOnly">Save only</button><button class="btn btn-brand" id="saveBtn">Save</button></div>
      </div>
    </div>`;

  const bar = $("#saveBar"), note = $("#saveNote");
  const changed = () => { bar.hidden = JSON.stringify(compact(draft)) === start; note.classList.remove("err"); note.textContent = "Unsaved changes"; buttons(); };
  const buttons = () => { const n = open.length; $("#saveOnly").hidden = !n; $("#saveBtn").textContent = n ? `Save and update ${n}` : "Save"; $("#saveBtn").title = n ? `Updates ${open.map(p => p.audience_name).join(", ")}` : ""; };

  // --- the fields -----------------------------------------------------------
  const field = at => { const [g, i] = at.split("."); return groups[g].fields[i]; };
  const about = {draft, names: Object.fromEntries(all.filter(x => x.channel !== "service").map(x => [x.line_item_id, x.name]))};
  const drawFields = () => {
    $("#fields").innerHTML = groups.map((g, gi) => { const at = f => `${gi}.${g.fields.indexOf(f)}`, on = g.fields.filter(f => isSet(get(draft, f)) || f.shown), off = g.fields.filter(f => !on.includes(f) && !barred(draft, f));
      return on.length || off.length ? `<section class="sg"><h4>${esc(g.group)}${g.section ? `<span class="note">§ ${esc(g.section)}</span>` : ""}</h4>
        ${on.map(f => `<div class="sf"><code title="${esc(f.meaning)}">${esc(f.name)}</code><div class="sd" data-at="${at(f)}"></div></div>`).join("")}
        ${off.length ? `<div class="rest"><span class="note">Not set</span>${off.map(f => `<button data-set="${at(f)}" title="${esc(f.meaning)}">${esc(f.name)}</button>`).join("")}</div>` : ""}</section>` : ""; }).join("");
    $$("[data-at]", $("#fields")).filter(el => el.classList.contains("sd")).forEach(el => {
      const f = field(el.dataset.at), change = v => { f.shown = true; put(draft, f, v ?? empty(f)); if (f.name === "commitment") $("#bMin").value = minSpend(draft) ?? ""; changed(); };
      if (CHOICES.includes(f.name) && read(get(draft, f))) choices(el, {name: f.name, value: get(draft, f), all: pool([...all, draft], x => get(x, f), f.name), catalogs: ["properties", "audiences", "formats", "measurement"].includes(f.name) ? collections : [], change});
      else setting(el, {where: f.where, name: f.name, value: get(draft, f), li: about, said: v => say(f.where, f.name, v), change, clear: f.required ? null : () => { f.shown = false; put(draft, f, empty(f)); if (f.name === "commitment") $("#bMin").value = ""; changed(); drawFields(); }});
    });
    $$("[data-set]").forEach(b => b.onclick = e => {
      e.stopPropagation();
      const at = b.dataset.set, f = field(at), start = CHOICES.includes(f.name) ? null : startOf(f.where, f.name, about);
      f.shown = true; if (start) { put(draft, f, start); changed(); }
      drawFields();
      const row = $(`.sd[data-at="${at}"]`), menu = $("details", row); if (menu) menu.open = true;
      $(menu ? ".fpanel :is(select,input)" : "select,input", row)?.focus();
    });
  };

  // --- the top box, saving and actions -----------------------------------------
  const num = v => v === "" ? null : +v, on = (sel, ev, fn) => { if ($(sel)) $(sel)[ev] = e => { fn(e.target.value); changed(); }; };
  on("#bName", "oninput", v => { draft.name = v; });
  on("#bMedium", "onchange", v => { draft.medium = v; drawFields(); });
  on("#bMin", "oninput", v => { draft.commitment = withMin(draft.commitment, num(v)); drawFields(); });
  on("#bUnits", "oninput", v => { draft.capacity_units = num(v); });
  on("#bPool", "onchange", v => { draft.capacity_pool = v || null; $("#bUnits").disabled = !!v; });
  on("#bServer", "onchange", v => { draft.execution_connection = v || null; });
  const redraw = async () => { const y = scrollY; bar.hidden = true; await route(); scrollTo(0, y); };
  const save = async update => {
    const fail = said => { note.classList.add("err"); note.textContent = said; $$("button", bar).forEach(b => b.disabled = false); };
    if (!draft.name.trim()) return fail("Give it a name.");
    if (draft.capacity_units != null && li.stock && !draft.capacity_pool && draft.capacity_units < li.stock - li.remaining_units) return fail(`${fmtNum(li.stock - li.remaining_units)} units are already sold.`);
    $$("button", bar).forEach(b => b.disabled = true);
    try { await api(`/admin/v1/line-items/${encodeURIComponent(id)}`, {method: "PUT", body: {...draft, name: draft.name.trim()}}); } catch (err) { return fail(err.message); }
    const failed = [];
    let done = 0;
    if (update) for (const p of open) { try { await api(`/admin/v1/proposals/${p.proposal_id}/update`, {method: "POST"}); done++; } catch (err) { failed.push(`${p.audience_name}: ${err.message}`); } }
    if (failed.length) toast(`Saved, but not sent to ${failed.join("; ")}`, true); else toast(done ? `Saved, and ${done} updated` : "Saved");
    await redraw();
  };
  $("#undoBtn").onclick = redraw;
  $("#saveOnly").onclick = () => save(false);
  $("#saveBtn").onclick = () => save(true);
  $$(".hero .fpanel button", main).forEach(b => b.addEventListener("click", () => { b.closest("details").open = false; }));
  $("#dupBtn").onclick = async () => { if (unsaved()) return toast("Save or discard your changes first", true); const made = await act(() => api(`/admin/v1/line-items/${encodeURIComponent(id)}/duplicate`, {method: "POST"}), "Duplicated. It shares this line item's stock"); location.hash = "line/" + encodeURIComponent(made.line_item_id); };
  $("#jsonBtn").onclick = () => jsonDrawer(asOpenProposal(li));
  $("#retireBtn").onclick = async () => { if (unsaved()) return toast("Save or discard your changes first", true); await act(() => api(`/admin/v1/line-items/${encodeURIComponent(id)}/${li.retired ? "restore" : "retire"}`, {method: "POST"}), li.retired ? "Restored" : "Retired"); route(); };
  drawFields(); buttons();
  if (li.retired) { $$(".basics input,.basics select", main).forEach(x => x.disabled = true); $("#fields").inert = true; }
}

/** A line as OpenProposal writes it: no empty keys, and none of this store's own. */
export const asOpenProposal = li => compact(Object.fromEntries(Object.entries(li).filter(([k]) => ![...STORE_LINE, ...ADDED, "library_id"].includes(k))));

export function jsonDrawer(value){
  const text = JSON.stringify(value, null, 2);
  const d = drawer({title: "OpenProposal JSON", sub: "As the spec writes it. It includes your floor, which buyers see only if you share it.", wide: true, body: `<pre class="ojson">${esc(text)}</pre>`, foot: `<button class="btn btn-ghost" id="jsonCopy">Copy</button>`});
  $("#jsonCopy", d).onclick = async () => { await navigator.clipboard.writeText(text); toast("Copied"); };
}
