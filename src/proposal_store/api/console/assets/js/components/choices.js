/** A field a buyer picks from (spec §3.1), as a dropdown: where its options come from, and which ones are in the price. */

import { $, $$, duration, esc, nice, pct, taxonomy } from "../util.js";
import { controls } from "./controls.js";
import { compact, isSet, show } from "./field.js";
import { NEW_OPTION } from "./settings.js";

const isObject = v => v !== null && typeof v === "object" && !Array.isArray(v);
export const idOf = o => isObject(o) ? String(o.id ?? "") : String(o);
const says = {
  cancellation_policy: o => o.max_share === 0 ? "Cannot be cancelled" : o.notice_duration && `${duration(o.notice_duration)} notice${o.max_share != null && o.max_share < 1 ? `, up to ${pct(o.max_share)}` : ""}${o.notice_reference === "period_start" ? ", for each period" : ""}`,
  exclusivity: o => o.scope === "sole" ? `Only advertiser in the ${nice(o.separation)}` : o.categories?.length && `No other ${o.categories.map(taxonomy).join(", ")} in the ${nice(o.separation)}`,
  measurement: o => o.measured_by && `${o.measured_by === "seller" ? "You" : o.measured_by}${o.qualifier ? `, ${o.qualifier}` : ""}`,
  reporting: o => o.report_type && `${nice(o.report_type).replace(/^./, c => c.toUpperCase())}${o.cadence ? `, ${nice(o.cadence)}` : ""}`,
};
const labelFor = name => o => isObject(o) ? says[name]?.(o) || o.name || nice(o.id ?? show(o)) : nice(o);

/** Fields whose options are entries with an id and more; a plain word is not enough for one of these. */
const RICH = ["properties", "audiences", "measurement", "cancellation_policy", "exclusivity", "reporting"];
const KNOWN = {transaction_mechanism: ["programmatic_guaranteed", "preferred_deal", "private_auction", "direct_io"]};

/** What a field offers: {from, max, options: [{option, included}]}, or null when it holds a fixed term instead. */
export function read(v){
  if (v == null) return {from: null, max: null, options: []};
  if (Array.isArray(v)) return {from: null, max: null, options: v.map(option => ({option, included: true}))};
  if (!isObject(v)) return {from: null, max: null, options: [{option: v, included: true}]};
  if (!["available", "available_from", "included"].some(k => k in v)) return null;
  const available = v.available || [], included = (v.included || []).map(idOf), listed = new Set(available.map(idOf));
  return {from: v.available_from || null, max: v.max_select ?? null, options: [...available.map(option => ({option, included: included.includes(idOf(option))})), ...(v.included || []).filter(o => !listed.has(idOf(o))).map(option => ({option, included: true}))]};
}

/** The field with those options. Its other keys stay, and so do the prices of the options that are left. */
function write(was, {from, max, options}){
  if (!options.length && !from) return null;
  const keep = isObject(was) ? was : {}, ids = new Set(options.map(o => idOf(o.option)));
  const pricing = Object.fromEntries(Object.entries(keep.pricing || {}).filter(([id]) => ids.has(id) && !options.find(o => idOf(o.option) === id).included));
  // Entries from a catalog that are in the price are named by id only; the catalog holds the rest.
  return {...keep, available: options.filter(o => isObject(o.option) || !from).map(o => o.option), included: options.filter(o => o.included).map(o => idOf(o.option)), available_from: from ? {catalog: from.catalog, version: from.version} : null, max_select: max, pricing};
}

/** Every option any line item has for a field, so one can be added without typing it out. */
export function pool(lines, get, name){
  const labelOf = labelFor(name), found = new Map((KNOWN[name] || []).map(o => [labelOf(o), o]));
  for (const li of lines) for (const {option} of read(get(li))?.options || []) if (idOf(option) && (isObject(option) || !RICH.includes(name)) && !found.has(labelOf(option))) found.set(labelOf(option), option);
  return found;
}

/** Fills `el` with the dropdown. `change(value)` gets the field's new value each time something is picked. */
export function choices(el, {name, value, all, catalogs, change}){
  const state = read(value), labelOf = labelFor(name);
  let making = null, billed = name === "measurement" ? value?.invoiced_on ?? null : null;
  const said = () => { const list = o => o.map(x => labelOf(x.option)).join(", "), inside = state.options.filter(o => o.included), extra = state.options.filter(o => !o.included);
    return `${state.from ? `<b>Buyer picks from ${esc(state.from.catalog.split("/").pop())}</b>` : ""}${inside.length ? `<span>${esc(list(inside))}</span>` : ""}${extra.length ? `<span class="muted">+ ${esc(list(extra))}</span>` : ""}` || `<span class="muted">Not set</span>`; };
  const draw = open => {
    const spare = [...all].filter(([label]) => !state.options.some(o => labelOf(o.option) === label)).sort((a, b) => a[0].localeCompare(b[0]));
    const heads = [...catalogs, ...(state.from && !catalogs.some(c => c.catalog === state.from.catalog) ? [state.from] : [])];
    el.innerHTML = `<details class="fmenu dd"${open ? " open" : ""}><summary><span class="ddsay">${said()}</span></summary><div class="fpanel">
      ${heads.length ? `<label class="ddrow"><span>Options from</span><select data-from><option value="">This line item</option>${heads.map(c => `<option value="${esc(c.catalog)}"${state.from?.catalog === c.catalog ? " selected" : ""}>${esc(c.catalog.split("/").pop())}</option>`).join("")}</select></label>` : ""}
      ${state.options.map((o, i) => `<label class="ddrow"><span>${esc(labelOf(o.option))}</span><select data-at="${i}"><option value="in"${o.included ? " selected" : ""}>In the price</option><option value="add"${o.included ? "" : " selected"}>Buyer can add</option><option value="no">Remove</option></select></label>`).join("")}
      ${making ? `<div class="ddgroup"><div data-making></div><p class="err" data-wrong role="alert"></p><div class="row"><button type="button" class="btn btn-ghost btn-sm" data-drop>Cancel</button><button type="button" class="btn btn-ink btn-sm" data-keep>Add</button></div></div>`
        : spare.length || NEW_OPTION[name] ? `<label class="ddrow"><span>Add</span><select data-more><option value="">Choose…</option>${spare.map(([label]) => `<option value="${esc(label)}">${esc(label)}</option>`).join("")}${NEW_OPTION[name] ? `<option value="+">New…</option>` : ""}</select></label>` : ""}
      ${name === "measurement" && state.options.length ? `<label class="ddrow"><span>Billed on</span><select data-billed>${state.options.map(o => `<option value="${esc(idOf(o.option))}"${idOf(o.option) === billed ? " selected" : ""}>${esc(labelOf(o.option))}</option>`).join("")}</select></label>` : ""}
      ${RICH.includes(name) ? "" : `<label class="ddrow"><span>Add another</span><input data-new placeholder="Type and press Enter"></label>`}
      ${state.from || state.options.length > 1 ? `<label class="ddrow"><span>Most a buyer can pick</span><input type="number" min="1" step="1" data-max value="${state.max ?? ""}" placeholder="No limit"></label>` : ""}</div></details>`;
    const done = focus => {
      let v = write(value, state);
      if (name === "measurement" && v && state.options.length) { if (!state.options.some(o => idOf(o.option) === billed)) billed = idOf(state.options[0].option); v = {...v, invoiced_on: billed}; }
      change(v); draw(true); if (focus) $(focus, el)?.focus();
    };
    // Two lines may use one id for different terms, so an id already taken here gets a number.
    const add = given => { let option = given, n = 2; while (state.options.some(o => idOf(o.option) === idOf(option))) option = {...given, id: `${given.id}-${n++}`}; state.options.push({option, included: !state.options.length && !state.from}); };
    if ($("[data-from]", el)) $("[data-from]", el).onchange = e => { const c = heads.find(x => x.catalog === e.target.value); state.from = c ? {catalog: c.catalog, version: c.version} : null; done("[data-from]"); };
    $$("[data-at]", el).forEach(s => s.onchange = () => { if (s.value === "no") state.options.splice(s.dataset.at, 1); else state.options[s.dataset.at].included = s.value === "in"; done(s.value === "no" ? "summary" : `[data-at="${s.dataset.at}"]`); });
    if ($("[data-more]", el)) $("[data-more]", el).onchange = e => { if (e.target.value === "+") { making = structuredClone(NEW_OPTION[name].start); draw(true); $("[data-making] :is(input,select)", el)?.focus(); } else { add(all.get(e.target.value)); done("[data-more]"); } };
    if ($("[data-billed]", el)) $("[data-billed]", el).onchange = e => { billed = e.target.value; done("[data-billed]"); };
    if (making) {
      const kind = NEW_OPTION[name];
      controls($("[data-making]", el), kind.form, making, () => { $("[data-wrong]", el).textContent = ""; });
      $("[data-drop]", el).onclick = () => { making = null; draw(true); $("[data-more]", el)?.focus(); };
      $("[data-keep]", el).onclick = () => {
        const left = kind.need.find(k => !isSet(making[k])) || (making.scope === "category" && !making.categories?.length && "categories") || (making.ids && making.ids.some(x => !x.value) && "ids");
        if (left) { $("[data-wrong]", el).textContent = `Set “${kind.form.find(c => c.k === left).label}” first.`; return; }
        const option = {id: String(kind.id(making)).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, ""), ...compact(making)};
        making = null; add(option); done("[data-more]");
      };
    }
    if ($("[data-new]", el)) $("[data-new]", el).onkeydown = e => { const v = e.target.value.trim(); if (e.key !== "Enter" || !v) return; e.preventDefault(); if (!state.options.some(o => idOf(o.option) === v)) add(v); done("[data-new]"); };
    if ($("[data-max]", el)) $("[data-max]", el).onchange = e => { state.max = e.target.value ? +e.target.value : null; done("[data-max]"); };
  };
  draw(false);
}
