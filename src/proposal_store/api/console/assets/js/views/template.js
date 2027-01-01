/** One proposal before it is sent: what it says, the line items it holds, and the form that sends it. */

import { act, api } from "../api.js";
import { OV, route, unsaved } from "../app.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { isSet, compact } from "../components/field.js";
import { draftOf, options, problemWith, proposalForm } from "../components/proposal-form.js";
import { say } from "../components/terms.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, costMethod, dayAfter, esc, fmtMoney, lastDay, pr, tile } from "../util.js";
import { asOpenProposal, jsonDrawer } from "./line.js";
import { linePicker } from "./proposals.js";

const priceOf = li => pr(li).gross_rate === 0 ? "Included" : `${fmtMoney(pr(li).agreed_rate ?? pr(li).gross_rate, pr(li).currency)} ${costMethod(pr(li).cost_method)}`;

export async function viewTemplate(main, id){
  const [t, {proposals}, {line_items: library}] = await Promise.all([api(`/admin/v1/templates/${id}`), api(`/admin/v1/proposals?template_id=${id}`), api("/admin/v1/line-items")]);
  const open = proposals.filter(p => p.audience.kind === "buyer" && p.stage === "open"), behind = proposals.filter(p => p.audience.kind === "buyer" && p.changed);
  main.innerHTML = `<section class="hero"><div class="wrap">
      <div class="crumbs"><a href="#proposals">Proposals</a>/<span style="color:var(--ink)">${esc(t.name)}</span></div>
      <div class="titled"><h1>${esc(t.name)}</h1>${t.retired ? badge("withdrawn", "Retired") : ""}
        <div class="row" style="margin-left:auto;flex-wrap:nowrap"><details class="fmenu"><summary class="btn btn-ghost">Actions</summary><div class="fpanel">${behind.length ? `<button id="updateBtn" title="${esc(behind.map(p => p.audience_name).join(", "))}">Send ${behind.length} update${behind.length === 1 ? "" : "s"}</button>` : ""}<button id="jsonBtn">View JSON</button>${t.retired ? "" : `<button id="retireBtn">Retire</button>`}</div></details>
        ${t.retired ? "" : `<button class="btn btn-brand" id="issueBtn">Send</button>`}</div></div>
    </div></section>
    <div class="wrap spec">
      <section class="sbox"><header><h3>Line items</h3></header><div class="sg" id="held"></div></section>
      <section class="sbox"><div id="form" class="sg" style="border-top:0"></div></section>
      <div class="savebar" id="saveBar" hidden><span class="grow" id="saveNote" role="status"></span><button class="btn btn-ghost" id="undoBtn">Discard</button>${open.length ? `<button class="btn btn-ghost" id="saveOnly">Save only</button>` : ""}<button class="btn btn-brand" id="saveBtn" title="${open.length ? `Updates ${esc(open.map(p => p.audience_name).join(", "))}` : ""}">${open.length ? `Save and update ${open.length}` : "Save"}</button></div>
    </div>`;
  $$(".hero .fpanel button", main).forEach(b => b.addEventListener("click", () => { b.closest("details").open = false; }));
  if (behind.length) $("#updateBtn").onclick = async e => { if (unsaved()) return toast("Save or discard your changes first", true); e.target.disabled = true; await sendUpdates(behind); route(); };
  $("#jsonBtn").onclick = () => jsonDrawer(compact({name: t.name, description: t.description, sold_as: t.sold_as, case_studies: t.case_studies, line_items: t.line_items.map(asOpenProposal)}));
  if (t.retired) {
    $("#held").innerHTML = t.line_items.map(li => heldRow(li, false)).join("");
    $("#form").innerHTML = `<dl class="kv">${["description", "sold_as", "case_studies[]"].filter(k => isSet(t[k.replace("[]", "")])).map(k => `<dt><code>${k}</code></dt><dd>${say("proposal", k, compact(t[k.replace("[]", "")]))}</dd>`).join("")}</dl>`;
    return;
  }
  editing(t, library, open);
  const saved = fn => () => { if (unsaved()) toast("Save or discard your changes first", true); else fn(); };
  $("#issueBtn").onclick = saved(() => issueWizard(t));
  $("#retireBtn").onclick = async () => { if (!confirm(`Retire “${t.name}”? Copies already sent stay live.`)) return; await act(() => api(`/admin/v1/templates/${id}/retire`, {method: "POST"}), "Retired"); route(); };
}

/** When a buyer sees the price. */
const PRICE = {open: "Open", unlock: "Unlock with dates and budget", ask: "Ask me"};

const heldRow = (li, edit) => `<div class="held">${tile(li.channel)}<a class="grow" href="#line/${encodeURIComponent(li.library_id || li.line_item_id)}"><b>${esc(li.name)}</b></a><span class="note">${esc(priceOf(li))}</span>${edit ? `<button class="icon-btn" data-out="${esc(li.line_item_id)}" aria-label="Take out ${esc(li.name)}" title="Take out">✕</button>` : ""}</div>`;

/** Sends each buyer the proposal as it is now, and says how it went. */
async function sendUpdates(copies, saved = ""){
  const failed = [];
  for (const p of copies) try { await api(`/admin/v1/proposals/${p.proposal_id}/update`, {method: "POST"}); } catch (err) { failed.push(`${p.audience_name}: ${err.message}`); }
  if (failed.length) toast(`${saved}Not sent to ${failed.join("; ")}`, true); else toast(`${saved}${copies.length} updated`);
}

/** The line items, the form and the bar that saves them. Copies already sent keep what they have. */
function editing(t, library, open){
  let lines = t.line_items;
  const draft = {...draftOf(t), line_items: lines.map(li => li.line_item_id)}, start = JSON.stringify(draft);
  const changed = () => { $("#saveBar").hidden = JSON.stringify(draft) === start; $("#saveNote").classList.remove("err"); $("#saveNote").textContent = "Unsaved changes"; };
  const setLines = next => {
    lines = next; draft.line_items = lines.map(li => li.line_item_id);
    const kept = ids => ids?.filter(x => draft.line_items.includes(x));
    draft.sold_as.unlocks = draft.sold_as.unlocks.map(u => ({...u, ...(u.applies_to ? {applies_to: kept(u.applies_to)} : {}), ...(u.add_ons ? {add_ons: kept(u.add_ons)} : {})})).filter(u => u.add_ons?.length || u.price_entries?.length);
    draw(); changed();
  };
  const draw = () => {
    $("#held").innerHTML = `${lines.map(li => heldRow(li, lines.length > 1)).join("")}<div style="margin-top:10px"><button class="btn btn-ghost btn-sm" id="addLine">+ Add line item</button></div>`;
    $$("[data-out]").forEach(b => b.onclick = () => setLines(lines.filter(li => li.line_item_id !== b.dataset.out)));
    $("#addLine").onclick = () => {
      const has = new Set(lines.map(li => li.library_id || li.line_item_id)), spare = library.filter(li => !has.has(li.line_item_id)), picked = [];
      const d = drawer({title: "Add line items", body: `<div id="aLines" style="display:grid;gap:8px"></div>`, foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="aGo">Add</button>`});
      linePicker($("#aLines", d), spare, picked);
      $("[data-cancel]", d).onclick = closeDrawer;
      $("#aGo", d).onclick = () => { closeDrawer(); if (picked.length) setLines([...lines, ...picked.map(x => spare.find(li => li.line_item_id === x))]); };
    };
    proposalForm($("#form"), draft, lines, changed);
    $("#form").insertAdjacentHTML("beforeend", `<div class="ef"><label for="approval">Bookings</label><div class="ec"><select id="approval">${options({"": "Approved by the store's rules", yes: "Always need a person's approval"}, draft.approval_required ? "yes" : "")}</select></div></div>`);
    if (draft.price_access && (OV.store.passport || draft.price_access !== "open")) {
      $("#form").insertAdjacentHTML("beforeend", `<div class="ef"><label for="priceAt">Price</label><div class="ec"><select id="priceAt">${options(PRICE, draft.price_access)}</select></div></div>`);
      $("#priceAt").onchange = e => { draft.price_access = e.target.value; changed(); };
    }
    $("#approval").onchange = e => { draft.approval_required = !!e.target.value; changed(); };
  };
  draw();
  const redraw = async () => { const y = scrollY; $("#saveBar").hidden = true; await route(); scrollTo(0, y); };
  $("#undoBtn").onclick = redraw;
  const buttons = $$("#saveBar button");
  const save = async update => {
    const fail = said => { $("#saveNote").classList.add("err"); $("#saveNote").textContent = said; buttons.forEach(b => b.disabled = false); };
    const problem = problemWith(draft, lines);
    if (problem) return fail(problem);
    buttons.forEach(b => b.disabled = true);
    let problems = [];
    try { ({problems = []} = await api(`/admin/v1/templates/${t.template_id}`, {method: "PUT", body: {...draft, name: draft.name.trim(), offer_window: t.offer_window}})); }
    catch (err) { return fail(err.message); }
    if (update && open.length) await sendUpdates(open, "Saved. "); else if (!problems.length) toast("Saved");
    if (problems.length) toast(`Saved, but not changed on ${problems.map(p => `${p.marketplace}: ${p.why}`).join("; ")}`, true);
    await redraw();
  };
  $("#saveBtn").onclick = () => save(true);
  if ($("#saveOnly")) $("#saveOnly").onclick = () => save(false);
}

/** Which of the buyer's advertisers a copy is for, where the store has their company details. */
const clients = b => { const known = b.advertisers.filter(a => b.advertiser_parties?.[a]); return known.length ? `<select class="mini" style="width:190px;flex:none" aria-label="Advertiser ${esc(b.name)} buys for">${known.map((a, i) => `<option value="${esc(a)}"${i ? "" : " selected"}>${esc(b.advertiser_parties[a].legal_name)}</option>`).join("")}<option value="">No advertiser: cannot be agreed</option></select>` : b.kind === "advertiser" ? "" : `<span class="note" style="flex:none">No advertiser yet</span>`; };

export async function issueWizard(t){
  const [{buyers}, {routes}] = await Promise.all([api("/admin/v1/buyers"), api("/admin/v1/routes")]);
  const today = new Date().toISOString().slice(0, 10), usual = lastDay(t.offer_window.end);
  const active = buyers.filter(b => b.status === "active");
  const d = drawer({title:"Send", sub:esc(t.name),
    body:`<div class="fld"><span class="lbl">Send to</span><div style="display:grid;gap:8px">
        ${active.map(b => `<label class="pick"><input type="checkbox" data-kind="buyer" value="${esc(b.buyer_id)}"><span class="grow"><b>${esc(b.name)}</b><small>${esc(b.kind)}${b.discount ? ` · ${b.discount}% off` : ""}${b.domain ? "" : " · needs a domain first"}</small></span>${clients(b)}</label>`).join("")}
        ${routes.filter(r => r.active).map(r => `<label class="pick"><input type="checkbox" data-kind="route" value="${esc(r.route_id)}"><span class="grow"><b>${esc(r.name)}</b><small>Marketplace</small></span></label>`).join("")}
      </div></div>
      <div class="fld"><span class="lbl">Line items</span><div style="display:grid;gap:8px">${t.line_items.map(li => `<label class="pick"><input type="checkbox" data-line value="${esc(li.line_item_id)}" checked>${tile(li.channel)}<span class="grow"><b>${esc(li.name)}</b><small>${fmtMoney(pr(li).gross_rate)} ${esc(costMethod(pr(li).cost_method))}</small></span></label>`).join("")}</div></div>
      <div class="fld"><label for="iUntil">Last day of the offer</label><input id="iUntil" type="date" min="${today}" value="${usual >= today ? usual : ""}"></div>
      <p class="err" id="iErr"></p>`,
    foot:`<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="iGo">Send</button>`});
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#iGo").onclick = async e => {
    const audiences = $$("input[data-kind]:checked", d).map(i => { const advertiser = $("select", i.closest(".pick"))?.value; return {kind: i.dataset.kind, id: i.value, ...(advertiser ? {advertiser} : {})}; });
    const lines = $$("input[data-line]:checked", d).map(i => i.value);
    if (!audiences.length) { $("#iErr").textContent = "Pick at least one buyer or marketplace."; return; }
    if (!lines.length) { $("#iErr").textContent = "Pick at least one line item."; return; }
    const until = $("#iUntil").value;
    if (!until) { $("#iErr").textContent = "Give the last day of the offer."; return; }
    e.target.disabled = true;
    try {
      const r = await api(`/admin/v1/templates/${t.template_id}/issue`, {method:"POST", body:{audiences, line_item_ids: lines.length === t.line_items.length ? null : lines, valid_until: until === usual ? t.offer_window.end : dayAfter(until)}});
      toast(`Sent to ${r.proposals.length}`); closeDrawer(); route();
    } catch (err) { $("#iErr").textContent = err.message; e.target.disabled = false; }
  };
}
