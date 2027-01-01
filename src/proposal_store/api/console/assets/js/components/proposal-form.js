/** The Proposal fields as a form (spec section 4): its name, how it is sold, its pitch and its proof. */

import { CATEGORY_NAMES } from "../taxonomy.js";
import { $, $$, dayAfter, esc, lastDay, nice } from "../util.js";
import { closeDrawer, drawer } from "./drawer.js";
import { compact } from "./field.js";

const MODES = {whole: "As one package: buyers take every line together", separately: "Line by line: buyers pick the lines they want"};
const KINDS = {spend: "Spend", units: "Units", lines: "Line items", all: "Every line"};
const NEEDS = {spend: "an amount to spend", units: "a number of units", lines: "a number of line items"};
const PRODUCTS = "iab-ad-product 2.0";

export const options = (choices, now) => Object.entries(choices).map(([v, said]) => `<option value="${esc(v)}"${v === String(now ?? "") ? " selected" : ""}>${esc(said)}</option>`).join("");
const words = list => Object.fromEntries(list.map(v => [v, nice(v).replace(/^./, c => c.toUpperCase())]));

const kindOf = a => Object.keys(KINDS).find(k => a?.[k] != null) || "";
const numberOf = a => kindOf(a) === "spend" ? a.spend.amount : a?.[kindOf(a)];
const amount = (kind, n, was) => !kind ? undefined : kind === "all" ? {all: true} : {[kind]: kind === "spend" ? {amount: n, currency: was?.spend?.currency || "USD"} : n};

/** What the form edits, taken from a saved proposal. */
export const draftOf = t => { const s = compact(t.sold_as || {}); return structuredClone({name: t.name, description: t.description, sold_as: {...s, mode: s.mode || "separately", unlocks: s.unlocks || []}, case_studies: compact(t.case_studies || []), approval_required: t.approval_required, ...(t.price_access ? {price_access: t.price_access} : {})}); };

/** What is wrong with a draft, or "". */
export function problemWith(d, lines){
  const bad = a => kindOf(a) && kindOf(a) !== "all" && !(numberOf(a) > 0) ? NEEDS[kindOf(a)] : "";
  const addOns = new Set(d.sold_as.unlocks.flatMap(u => u.add_ons || []));
  if (!d.name.trim()) return "Give it a name.";
  if (!d.description.trim()) return "Give it a description.";
  if (bad(d.sold_as.minimum)) return `The smallest buy needs ${bad(d.sold_as.minimum)}.`;
  for (const u of d.sold_as.unlocks) {
    if (bad(u.threshold)) return `Each add-on rule needs ${bad(u.threshold)}.`;
    if (!u.add_ons?.length && !u.price_entries?.length) return "Each add-on rule needs at least one line item to add.";
  }
  return lines.every(li => addOns.has(li.line_item_id)) ? "At least one line has to be sold on its own, not as an add-on." : "";
}

const field = (name, label, html) => `<div class="ef"><label${label ? ` for="${label}"` : ""}><code>${name}</code></label><div class="ec">${html}</div></div>`;

/** Draws the form in `el`, writing every change to `d` and then calling `changed`. */
export function proposalForm(el, d, lines, changed){
  const s = d.sold_as;
  const pickAmount = (at, a, kinds, none) => `<select data-kind="${at}" aria-label="Counted in">${options({...(none ? {"": none} : {}), ...Object.fromEntries(kinds.map(k => [k, KINDS[k]]))}, kindOf(a))}</select>${kindOf(a) && kindOf(a) !== "all" ? `<input type="number" min="1" step="${kindOf(a) === "spend" ? "0.01" : "1"}" data-amount="${at}" value="${esc(numberOf(a) ?? "")}" aria-label="At least">${kindOf(a) === "spend" ? `<span class="note">${esc(a.spend.currency)}</span>` : ""}` : ""}`;
  const toggles = (at, picked) => `<span class="togs">${lines.map(li => `<label class="tog"><input type="checkbox" data-${at}="${esc(li.line_item_id)}"${picked?.includes(li.line_item_id) ? " checked" : ""}>${esc(li.name)}</label>`).join("")}</span>`;
  const draw = () => {
    el.innerHTML = field("name", "pfName", `<input id="pfName" maxlength="120" value="${esc(d.name)}">`)
      + field("sold_as", "pfMode", `<select id="pfMode">${options(MODES, s.mode)}</select>
          <div class="eg"><span class="lbl">Smallest buy</span>${pickAmount("min", s.minimum, ["spend", "units", "lines"], "No minimum")}</div>
          ${s.unlocks.map((u, i) => `<fieldset class="rule" data-rule="${i}"><legend class="sr">Add-on rule ${i + 1}</legend>
            <div class="eg"><span class="lbl">When a buyer takes</span>${pickAmount(i, u.threshold, ["lines", "spend", "units", "all"])}<button class="btn btn-ghost btn-sm" data-drop>Remove</button></div>
            <div class="eg"><span class="lbl">Counting</span>${toggles("of", u.applies_to)}${u.applies_to?.length ? "" : `<span class="note">Any main line</span>`}</div>
            <div class="eg"><span class="lbl">They can add</span>${toggles("add", u.add_ons)}</div></fieldset>`).join("")}
          ${lines.length > 1 ? `<div><button class="btn btn-ghost btn-sm" id="pfRule">+ Add-on rule</button></div>` : ""}`)
      + field("description", "pfText", `<textarea id="pfText" maxlength="10000">${esc(d.description)}</textarea><span class="note">## heading, - list, **bold**</span>`)
      + field("case_studies[]", "", `${d.case_studies.map((c, i) => `<div class="cs"><span class="grow"><b>${esc(c.title)}</b><small class="note">${esc(nice(c.objective))}</small></span><button class="btn btn-ghost btn-sm" data-cs="${i}">Edit</button><button class="btn btn-ghost btn-sm" data-csdrop="${i}">Remove</button></div>`).join("")}
          ${d.case_studies.length < 10 ? `<div><button class="btn btn-ghost btn-sm" id="pfCase">+ Case study</button></div>` : ""}`);
    const redo = focus => { draw(); changed(); if (focus) $(focus, el)?.focus(); };
    const grow = () => { const t = $("#pfText", el); t.style.height = "auto"; t.style.height = t.scrollHeight + 2 + "px"; };
    $("#pfName", el).oninput = e => { d.name = e.target.value; changed(); };
    $("#pfText", el).oninput = e => { d.description = e.target.value; grow(); changed(); };
    $("#pfMode", el).onchange = e => { s.mode = e.target.value; changed(); };
    const at = key => key === "min" ? [s, "minimum"] : [s.unlocks[key], "threshold"];
    $$("[data-kind]", el).forEach(x => x.onchange = () => { const [o, k] = at(x.dataset.kind), next = amount(x.value, null, o[k]); if (next) o[k] = next; else delete o[k]; redo(`[data-amount="${x.dataset.kind}"]`); });
    $$("[data-amount]", el).forEach(x => x.oninput = () => { const [o, k] = at(x.dataset.amount); o[k] = amount(kindOf(o[k]) || x.closest(".eg").querySelector("select").value, x.value === "" ? null : +x.value, o[k]); changed(); });
    $$("[data-rule]", el).forEach(r => { const u = s.unlocks[r.dataset.rule];
      $("[data-drop]", r).onclick = () => { s.unlocks.splice(r.dataset.rule, 1); redo("#pfRule"); };
      for (const [name, key] of [["of", "applies_to"], ["add", "add_ons"]]) $$(`[data-${name}]`, r).forEach(c => c.onchange = () => { u[key] = $$(`[data-${name}]:checked`, r).map(x => x.dataset[name]); redo(`[data-rule="${r.dataset.rule}"] [data-${name}="${CSS.escape(c.dataset[name])}"]`); }); });
    if ($("#pfRule", el)) $("#pfRule", el).onclick = () => { let n = 1; while (s.unlocks.some(u => u.id === `add-on-${n}`)) n++; s.unlocks.push({id: `add-on-${n}`, threshold: {lines: 1}, add_ons: []}); redo(`[data-rule="${s.unlocks.length - 1}"] select`); };
    if ($("#pfCase", el)) $("#pfCase", el).onclick = () => caseStudy(null, lines, d.case_studies, c => { d.case_studies.push(c); redo(); });
    $$("[data-cs]", el).forEach(b => b.onclick = () => caseStudy(d.case_studies[b.dataset.cs], lines, d.case_studies, c => { d.case_studies[b.dataset.cs] = c; redo(); }));
    $$("[data-csdrop]", el).forEach(b => b.onclick = () => { d.case_studies.splice(b.dataset.csdrop, 1); redo("#pfCase"); });
    grow();
  };
  draw();
}

const OBJECTIVES = words(["awareness", "consideration", "traffic", "conversions", "brand_lift", "sales_lift", "other"]);
const LEVELS = {self_reported: "By us", third_party_measured: "Measured by a third party", third_party_attested: "Attested by a third party"};
const CHANNELS = ["display", "video", "ctv", "audio", "native", "ooh", "linear_tv", "print", "service"];

/** One case study (spec section 4.2.1). Keys the form does not show are kept as they are. */
function caseStudy(was, lines, all, done){
  const c = structuredClone(was || {results: [{metric: "", value: null, unit: ""}], channels: [...new Set(lines.map(l => l.channel))], verification: {level: "self_reported"}});
  const products = {"": "Choose one", ...CATEGORY_NAMES[PRODUCTS]}, category = c.category && `${c.category.taxonomy} ${c.category.version}` === PRODUCTS ? c.category.id : "";
  if (category && !products[category]) products[category] = category;
  const text = (id, label, value, more = "") => `<div class="fld"><label for="${id}">${label}</label><input id="${id}" value="${esc(value ?? "")}" ${more}></div>`;
  const pick = (id, label, choices, now) => `<div class="fld"><label for="${id}">${label}</label><select id="${id}">${options(choices, now)}</select></div>`;
  const toggles = (name, choices, picked) => `<span class="togs">${choices.map(([v, said]) => `<label class="tog"><input type="checkbox" data-${name}="${esc(v)}"${picked?.includes(v) ? " checked" : ""}>${esc(said)}</label>`).join("")}</span>`;
  const row = r => `<div class="res"><input data-k="metric" value="${esc(r.metric ?? "")}" placeholder="brand_awareness" aria-label="What was measured"><input data-k="value" type="number" step="any" value="${esc(r.value ?? "")}" placeholder="12" aria-label="Result"><input data-k="unit" value="${esc(r.unit ?? "")}" placeholder="points" aria-label="Unit"><input data-k="benchmark" type="number" step="any" value="${esc(r.benchmark ?? "")}" placeholder="Benchmark" aria-label="Benchmark (optional)"><button class="icon-btn" data-less aria-label="Remove result">✕</button></div>`;
  const d = drawer({title: was ? "Edit case study" : "New case study", wide: true, body: `
      ${text("csTitle", "Title", c.title, 'maxlength="120"')}
      <div class="grid2">${pick("csCat", "What was advertised", products, category)}${pick("csObj", "Objective", OBJECTIVES, c.objective)}</div>
      <div class="grid2">${text("csFrom", "First day", c.period?.start?.slice(0, 10), 'type="date"')}${text("csTo", "Last day", c.period?.end ? lastDay(c.period.end) : "", 'type="date"')}</div>
      <div class="fld"><span class="lbl">Channels</span>${toggles("ch", CHANNELS.map(x => [x, nice(x)]), c.channels)}</div>
      <div class="fld"><span class="lbl">Results</span><div id="csRes">${c.results.map(row).join("")}</div><div><button class="btn btn-ghost btn-sm" id="csMore">+ Result</button></div></div>
      ${pick("csLevel", "Who checked it", LEVELS, c.verification?.level)}
      <div class="grid2" id="csBy">${text("csVName", "Their name", c.verification?.verifier?.name)}${text("csVDomain", "Their domain", c.verification?.verifier?.domain, 'placeholder="example.com"')}</div>
      <div class="grid2">${text("csAdv", "Advertiser (optional)", c.advertiser?.legal_name)}${text("csAdvD", "Advertiser's domain (optional)", c.advertiser?.domain)}</div>
      <div class="fld"><label for="csSum">Summary (optional)</label><textarea id="csSum" maxlength="2000">${esc(c.summary ?? "")}</textarea></div>
      <div class="fld"><span class="lbl">Lines it relates to (optional)</span>${toggles("li", lines.map(l => [l.line_item_id, l.name]), c.line_item_ids)}</div>
      <p class="err" id="csErr"></p>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="csOk">${was ? "Update" : "Add"}</button>`});
  const v = id => $("#" + id, d).value.trim(), num = x => x === "" ? undefined : +x;
  const by = () => { $("#csBy", d).hidden = v("csLevel") === "self_reported"; };
  by(); $("#csLevel", d).onchange = by;
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#csMore", d).onclick = () => $("#csRes", d).insertAdjacentHTML("beforeend", row({}));
  $("#csRes", d).onclick = e => e.target.closest("[data-less]")?.closest(".res").remove();
  $("#csOk", d).onclick = () => {
    const results = $$(".res", d).map(r => { const get = k => $(`[data-k="${k}"]`, r).value.trim(); return {metric: get("metric"), value: num(get("value")), unit: get("unit") || undefined, benchmark: num(get("benchmark"))}; }).filter(r => r.metric || r.value != null);
    const channels = $$("[data-ch]:checked", d).map(x => x.dataset.ch), checked = v("csLevel") !== "self_reported", from = v("csFrom"), to = v("csTo");
    const wrong = !v("csTitle") ? "Give it a title." : !v("csCat") && !c.category ? "Choose what was advertised." : !from || !to ? "Give its first and last day." : to < from ? "The last day must not be before the first." : !channels.length ? "Pick at least one channel." : !results.length ? "Add at least one result." : results.some(r => !r.metric || r.value == null) ? "Each result needs a name and a number." : checked && !(v("csVName") && v("csVDomain")) ? "Say who checked it: a name and a domain." : v("csAdvD") && !v("csAdv") ? "Give the advertiser's name too." : "";
    if (wrong) { $("#csErr", d).textContent = wrong; return; }
    let n = 1; while (all.some(x => x.id === `case-study-${n}`)) n++;
    const [taxonomy, version] = PRODUCTS.split(" ");
    const period = {start: from === c.period?.start?.slice(0, 10) ? c.period.start : from + "T00:00:00Z", end: c.period?.end && to === lastDay(c.period.end) ? c.period.end : dayAfter(to)};
    const {verifier, ...verification} = c.verification || {};
    const next = {...c, id: c.id || `case-study-${n}`, title: v("csTitle"), category: v("csCat") ? {taxonomy, version, id: v("csCat")} : c.category, objective: v("csObj"), period, channels, results,
      verification: {...verification, level: v("csLevel"), ...(checked ? {verifier: {...verifier, name: v("csVName"), domain: v("csVDomain")}} : {})},
      advertiser: v("csAdv") ? {...c.advertiser, legal_name: v("csAdv"), domain: v("csAdvD") || undefined} : undefined,
      summary: v("csSum") || undefined, line_item_ids: $$("[data-li]:checked", d).map(x => x.dataset.li)};
    closeDrawer(); done(compact(next));
  };
}
