/** Controls that set the parts of a field: one row each, drawn from a list such as [{k: "due.by", label: "Due", t: "dur"}]. */

import { CATEGORY_NAMES } from "../taxonomy.js";
import { $, esc, lastDay, nice, taxonomy } from "../util.js";
import { isSet } from "./field.js";
import { addPlace, allPlaces, dropPlace, KINDS, listOf } from "./geo.js";

const isObject = v => v !== null && typeof v === "object" && !Array.isArray(v);
export const title = s => nice(s).replace(/^./, c => c.toUpperCase());
/** {id: words} from "a b c" or a list of ids. */
export const words = list => Object.fromEntries((typeof list === "string" ? list.split(" ") : list).map(v => [v, title(v)]));

export const getAt = (o, path) => path.split(".").reduce((v, k) => v?.[k], o);
/** Sets a part of a value. Clearing one takes away the object it leaves empty. */
export function setAt(o, path, value){
  const [head, ...rest] = path.split(".");
  if (!rest.length) { if (isSet(value)) o[head] = value; else delete o[head]; return; }
  if (!isObject(o[head])) o[head] = {};
  setAt(o[head], rest.join("."), value);
  if (!isSet(o[head])) delete o[head];
}

// --- days, in the time zone the seller's dates are in -----------------------------
const ZONES = ["America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles"];
const offsetIn = (zone, at) => { const p = new Intl.DateTimeFormat("en-US", {timeZone: zone, timeZoneName: "longOffset"}).formatToParts(at).find(x => x.type === "timeZoneName").value.slice(3); return p || "+00:00"; };
const offsetOf = iso => { const z = String(iso || "").match(/([+-]\d\d:\d\d|Z)$/)?.[1]; return !z || z === "Z" ? "+00:00" : z; };
/** A day and time, in the zone that the seller's other dates were written in. */
export function stamp(day, time, others){
  const dates = others.filter(Boolean), noon = d => new Date(d.slice(0, 10) + "T17:00:00Z");
  const zone = dates.some(d => offsetOf(d) !== "+00:00") && ZONES.find(z => dates.every(d => offsetIn(z, noon(d)) === offsetOf(d)));
  const offset = zone ? offsetIn(zone, noon(day)) : offsetOf(dates[0]);
  return `${day}T${time}:00${offset === "+00:00" ? "Z" : offset}`;
}
const next = day => new Date(Date.parse(day) + 864e5).toISOString().slice(0, 10);

const DAYS = {mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun"};
const clock = v => { const [h, m] = v.split(":"); return v === "24:00" ? "Midnight, end of day" : `${h % 12 || 12}:${m} ${h < 12 ? "am" : "pm"}`; };
const HOURS = Array.from({length: 49}, (_, i) => `${String(i >> 1).padStart(2, "0")}:${i % 2 ? "30" : "00"}`);
const hours = now => Object.fromEntries([...new Set([...HOURS, ...(now ? [now] : [])])].sort().map(v => [v, clock(v)]));
const SPANS = {H: "hours", D: "days", W: "weeks", M: "months", Y: "years"};
const split = v => { const m = String(v ?? "").match(/^P(?:T(\d+)(H)|(\d+)([DWMY]))$/); return m ? [m[1] || m[3], m[2] || m[4]] : null; };
const span = (n, u) => `P${u === "H" ? "T" : ""}${n}${u}`;

const opts = (list, now, none) => { const known = now == null || now === "" || String(now) in list ? list : {...list, [now]: nice(now)};
  return `${none == null ? "" : `<option value="">${esc(none)}</option>`}${Object.entries(known).map(([v, name]) => `<option value="${esc(v)}"${String(now ?? "") === v ? " selected" : ""}>${esc(name)}</option>`).join("")}`; };
const chips = (names, label = "Remove") => names.length ? `<span class="chips">${names.map((n, i) => `<span class="chip">${esc(n)}<button type="button" data-off="${i}" aria-label="${label} ${esc(n)}">✕</button></span>`).join("")}</span>` : "";

/** The parts of a value no control is listed for, so nothing on a line is out of reach. */
function unlisted(form, value, path = ""){
  if (!isObject(value)) return [];
  return Object.entries(value).filter(([, v]) => isSet(v)).flatMap(([k, v]) => { const at = path + k, under = form.filter(c => c.k && (c.k === at || c.k.startsWith(at + ".")));
    if (["value", "selected"].includes(k) || under.some(c => c.k === at)) return [];
    return under.length ? unlisted(form, v, at + ".") : guess(at, v); });
}
/** Controls for a value whose shape the spec leaves open, from what is in it. */
export function guess(at, v){
  const label = title(at.split(".").pop());
  if (Array.isArray(v)) return v.every(isObject) ? v.length && v.every(x => x.taxonomy) ? [{k: at, label, t: "tax", from: `${v[0].taxonomy} ${v[0].version}`}] : [{k: at, label, t: "rows", form: [...new Map(v.flatMap(x => Object.entries(x).flatMap(([k, y]) => guess(k, y))).map(c => [c.k, c])).values()]}] : [{k: at, label, t: "tags", num: v.length > 0 && v.every(x => typeof x === "number")}];
  if (isObject(v)) return Object.entries(v).flatMap(([k, x]) => guess(`${at}.${k}`, x));
  return [{k: at, label, t: typeof v === "boolean" ? "yes" : typeof v === "number" ? "num" : split(v) ? "dur" : /^\d{4}-\d\d-\d\d(T.*)?$/.test(v) ? "day" : "text"}];
}

/** Draws the rows in `el`, writing into `obj`. `changed()` runs after each edit. A row is
 *  {k, label, t, of (its options), none (what an empty choice says), more (what to add with it), under (what goes when it is cleared), now (how it reads), swap (choices that set `under` whole)}. */
export function controls(el, form, obj, changed, inline = false){
  const all = [...form, ...unlisted(form, obj)];
  const shown = all.filter(c => !c.when || c.when(obj)).map(c => c.t === "day" && String(getAt(obj, c.k)).includes("T") ? {...c, t: "at"} : c);
  const html = (c, i) => {
    const v = c.now ? c.now(obj) : getAt(obj, c.k), id = `data-c="${i}" aria-label="${esc(c.label)}"`, req = c.need ? null : c.none ?? "Not set";
    switch (c.t) {
      case "sel": return `<select ${id}>${opts(c.of, v, c.need && isSet(v) ? null : c.need ? "Choose…" : req)}</select>`;
      case "yes": return `<select ${id}>${opts({true: "Yes", false: "No"}, v, req)}</select>`;
      case "bit": return `<select ${id}>${opts({1: "Yes", 0: "No"}, v, req)}</select>`;
      case "dur": { const [n, u] = split(v) || ["", "D"]; if (v && !split(v)) return `<input ${id} value="${esc(v)}">`;
        return `<span class="pair"><input type="number" min="0" step="1" ${id} value="${n}" placeholder="None"><select data-span aria-label="${esc(c.label)}, counted in">${opts(Object.fromEntries(Object.entries(SPANS).filter(([s]) => c.long || "HDW".includes(s))), u)}</select></span>`; }
      case "pct": return `<span class="pair"><input type="number" step="any" min="0" max="100" ${id} value="${v == null ? "" : +(v * 100).toFixed(4)}"><span>%</span></span>`;
      case "num": case "int": return `<input type="number" step="${c.t === "int" ? 1 : "any"}" ${id} value="${esc(v ?? "")}" placeholder="${esc(c.none ?? "Not set")}">`;
      case "day": return `<input type="date" ${id} value="${esc(v ?? "")}">`;
      case "at": return `<input type="datetime-local" ${id} value="${esc(String(v ?? "").slice(0, 16))}">`;
      case "hour": return `<select ${id}>${opts(hours(v), v, c.need ? "Choose…" : req)}</select>`;
      case "first": case "last": { const w = getAt(obj, c.k) || {}, day = c.t === "first" ? (w.start || "").slice(0, 10) : lastDay(w.end); return `<input type="date" ${id} value="${day}">`; }
      case "togs": return `<span class="togs">${Object.entries({...c.of, ...words((v || []).map(String).filter(x => !(x in c.of)))}).map(([x, name]) => `<label class="tog"><input type="checkbox" value="${esc(x)}"${(v || []).map(String).includes(x) ? " checked" : ""}>${esc(name)}</label>`).join("")}</span>`;
      case "pick": case "tax": { const list = c.t === "tax" ? CATEGORY_NAMES[c.from] || {} : c.of, has = (v || []).map(x => String(x.id ?? x)), rest = Object.fromEntries(Object.entries(list).filter(([x]) => !has.includes(x)));
        return `${chips((v || []).map(x => c.t === "tax" ? taxonomy(x) : list[x] || String(x)))}<select data-add aria-label="Add to ${esc(c.label)}"><option value="">Add…</option>${Object.entries(rest).sort((a, b) => a[1].localeCompare(b[1])).map(([x, name]) => `<option value="${esc(x)}">${esc(name)}</option>`).join("")}</select>`; }
      case "tags": return `${chips((v || []).map(String))}<input data-tag${c.num ? ' type="number" step="any"' : ""} placeholder="${esc(c.hint || "Type and press Enter")}" aria-label="Add to ${esc(c.label)}">`;
      case "places": { const kind = el.dataset.showing || v?.at(-1)?.type || "country", k = KINDS[kind] || KINDS.country, taken = new Set((v || []).filter(e => e.type === kind).flatMap(e => e.values.map(String)));
        return `${chips(allPlaces(v).map(p => p.name))}<div class="addplace"><select data-kind aria-label="Kind of place">${opts(Object.fromEntries(Object.entries(KINDS).map(([x, y]) => [x, y.name])), kind)}</select>
          ${k.list ? `<select data-place aria-label="Add a place"><option value="">Add…</option>${listOf(kind, taken)}</select>` : ""}${k.typed ? `<input data-typed placeholder="${esc(k.typed)}" aria-label="${esc(k.typed)}">` : ""}</div><p class="err" data-wrong role="alert"></p>`; }
      case "rows": return `${(v || []).map((_, r) => `<div class="ddgroup"><div data-row="${r}"></div>${c.min && v.length <= c.min ? "" : `<button type="button" class="linkish" data-del="${r}">Remove</button>`}</div>`).join("")}<button type="button" class="btn btn-ghost btn-sm" data-more>+ ${esc(c.add || "Add")}</button>`;
      case "say": return `<span class="note">${esc(c.say(v))}</span>`;
      default: return `<input ${id} value="${esc(v ?? "")}" placeholder="${esc(c.none ?? "Not set")}">`;
    }
  };
  const wide = c => ["togs", "pick", "tax", "tags", "places", "rows"].includes(c.t);
  el.innerHTML = shown.map((c, i) => inline ? `<div class="ddin" data-i="${i}">${html(c, i)}</div>` : `<div class="ddrow${wide(c) ? " wide" : ""}" data-i="${i}">${c.label && !(c.t === "places") ? `<span>${esc(c.label)}</span>` : ""}${html(c, i)}</div>`).join("");
  const redraw = focus => { controls(el, form, obj, changed, inline); if (focus != null) $(focus, el)?.focus(); };
  shown.forEach((c, i) => {
    const row = [...el.children].find(x => x.dataset.i === String(i)), one = s => [...row.querySelectorAll(s)].find(x => x.closest("[data-i]") === row), many = s => [...row.querySelectorAll(s)].filter(x => x.closest("[data-i]") === row);
    const put = (v, again) => {
      if (c.swap?.[v]) { setAt(obj, c.under, c.swap[v]()); changed(); return redraw(again); }
      if (!isSet(v) && c.under) setAt(obj, c.under, undefined); else setAt(obj, c.k, v);
      if (isSet(v)) for (const [k, x] of Object.entries(c.more || {})) if (!isSet(getAt(obj, k))) setAt(obj, k, x);
      changed(); if (again) redraw(again);
    };
    const list = () => [...(getAt(obj, c.k) || [])], main = `[data-i="${i}"] `;
    const input = one("[data-c]");
    if (input) {
      const read = () => { const t = input.value.trim(); return t === "" ? undefined : c.t === "yes" ? t === "true" : ["bit", "num"].includes(c.t) || c.num ? +t : c.t === "int" ? Math.round(+t) : c.t === "at" ? stamp(t.slice(0, 10), t.slice(11, 16), [getAt(obj, c.k)]) : c.t === "pct" ? +(+t / 100).toFixed(6) : c.t === "dur" ? (one("[data-span]") ? span(Math.round(+t), one("[data-span]").value) : t) : t; };
      if (c.t === "first" || c.t === "last") input.onchange = () => { const was = getAt(obj, c.k) || {}, w = {...was}, k = c.t === "first" ? "start" : "end"; if (input.value) w[k] = stamp(c.t === "first" ? input.value : next(input.value), "00:00", [was.start, was.end]); else delete w[k]; put(w); };
      else { const redraws = c.more || c.under || shown.length !== all.length || all.some(x => x.when);
        input[input.tagName === "SELECT" || ["day", "at"].includes(c.t) ? "onchange" : "oninput"] = () => put(read(), redraws && input.tagName === "SELECT" ? `[data-c="${i}"]` : null);
        if (one("[data-span]")) one("[data-span]").onchange = () => { if (input.value) put(read()); }; }
    }
    if (c.t === "togs") many("input").forEach(x => x.onchange = () => { const at = many("input").filter(y => y.checked).map(y => c.num ? +y.value : y.value); put(at); });
    many("[data-off]").forEach(b => b.onclick = () => { if (c.t === "places") { const p = allPlaces(getAt(obj, c.k))[b.dataset.off]; put(dropPlace(getAt(obj, c.k), p.i, p.j), main + "select"); } else { const l = list(); l.splice(b.dataset.off, 1); put(l, main + "select," + main + "[data-tag]"); } });
    if (one("[data-add]")) one("[data-add]").onchange = e => { if (!e.target.value) return; const [taxo, version] = (c.from || "").split(" "); put([...list(), c.t === "tax" ? {taxonomy: taxo, version, id: e.target.value} : c.num ? +e.target.value : e.target.value], main + "[data-add]"); };
    if (one("[data-tag]")) { const t = one("[data-tag]"), add = again => { const v = t.value.trim(); if (!v) return; t.value = ""; if (!list().map(String).includes(v)) put([...list(), c.num ? +v : v], again); };
      t.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); add(main + "[data-tag]"); } }; t.onblur = () => { if (t.isConnected && t.value.trim()) setTimeout(() => t.isConnected && add(main)); }; }
    if (c.t === "places") {
      one("[data-kind]").onchange = e => { el.dataset.showing = e.target.value; redraw("[data-place],[data-typed]"); };
      const add = v => { const kind = one("[data-kind]").value; el.dataset.showing = kind; put(addPlace(getAt(obj, c.k), kind, v), main + "[data-place]," + main + "[data-typed]"); };
      if (one("[data-place]")) one("[data-place]").onchange = e => { if (e.target.value) add(e.target.value); };
      if (one("[data-typed]")) { const t = one("[data-typed]"), go = () => { const v = t.value.trim(), k = KINDS[one("[data-kind]").value]; if (!v) return; const code = k.read(v); if (code) add(code); else one("[data-wrong]").textContent = k.wrong; };
        t.onkeydown = e => { if (e.key === "Enter") { e.preventDefault(); go(); } }; t.onchange = () => { if (t.isConnected && t.value.trim()) go(); }; }
    }
    if (c.t === "rows") {
      many("[data-row]").forEach(r => controls(r, c.form, getAt(obj, c.k)[r.dataset.row], changed));
      many("[data-del]").forEach(b => b.onclick = () => { const l = list(); l.splice(b.dataset.del, 1); put(l, main + "[data-more]"); });
      one("[data-more]").onclick = () => { const l = list(); l.push(structuredClone(c.make || {})); const [head, ...rest] = c.k.split("."), at = rest.length ? (obj[head] ??= {}) : obj; at[rest[0] ?? head] = l; changed(); redraw(main + `[data-row="${l.length - 1}"] :is(input,select)`); };
    }
  });
}
