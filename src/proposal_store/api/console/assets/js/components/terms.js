/** What each OpenProposal 1.0 field says, in a line: the line item and proposal pages' middle column. */

import { amountText, costMethod, delta, duration, esc, firstDate, fmtDate, fmtMoney, fmtNum, lastDate, nice, pct, places, plain, taxonomy } from "../util.js";
import { catalogLink } from "./catalog.js";
import { show } from "./field.js";

const list = xs => xs.filter(Boolean).join(", ");
/** An option's id. One saved before 1.0 may be only a pointer into a catalog: "ns/collection/entry@2". */
const optionId = o => typeof o !== "object" ? String(o) : String(o.id ?? o.catalog_ref?.split("/").pop().replace(/@.*$/, "") ?? show(o));
const label = o => o.name || nice(optionId(o));
const text = f => (...args) => esc(f(...args));
const FEW = 4;

/** A selectable field: solid options are in the rate, dashed ones a buyer can add, and the collection behind them. */
function choice(s, describe = () => ""){
  if (Array.isArray(s) || typeof s !== "object") return esc(show(s));
  const id = optionId, listed = new Set((s.available || []).map(id));
  const all = [...(s.available || []), ...(s.included || []).filter(x => !listed.has(id(x)))];
  const pill = o => { const d = s.pricing?.[id(o)], said = describe(o), inRate = s.included?.map(String).includes(id(o));
    return `<span class="topic${inRate ? "" : " opt"}" title="${inRate ? "In the rate" : "A buyer can add it"}">${esc(label(o))}${d ? ` <span class="muted">${esc(delta(d))}</span>` : ""}${said ? ` <span class="muted">${esc(said)}</span>` : ""}</span>`; };
  return `<span class="topics">${all.slice(0, FEW).map(pill).join("")}${all.length > FEW ? `<span class="note">+${all.length - FEW} more</span>` : ""}${s.available_from ? catalogLink(s.available_from) : ""}${s.max_select > 1 ? `<span class="note">pick up to ${s.max_select}</span>` : ""}</span>`;
}

const interval = w => w.start || w.end ? `${w.start ? firstDate(w) : "when issued"} – ${lastDate(w)}` : "";
const due = d => typeof d === "string" ? `by ${fmtDate(d)}` : `${duration(d.by)}${d.business_days ? " (business days)" : ""} before ${nice(d.before)}`;
const metric = m => `${nice(m.metric)} ${m.direction === "at_most" ? "at most" : "at least"} ${pct(m.level)}`;
const bound = b => { const f = n => b.unit === "spend" ? fmtMoney(n) : `${fmtNum(n)} ${n === 1 ? nice(b.unit).replace(/s$/, "") : nice(b.unit)}`;
  return `${b.min != null && b.max != null ? `${f(b.min)} to ${f(b.max)}` : b.min != null ? `at least ${f(b.min)}` : b.max != null ? `up to ${f(b.max)}` : nice(b.unit)}${b.per && b.per !== "flight" ? ` per ${nice(b.per)}` : ""}`; };
const price = p => `<span class="topic"><b>${esc(fmtMoney(p.gross_rate, p.currency))}</b> ${esc(costMethod(p.cost_method))}${p.min_rate != null ? ` <span class="muted">floor ${esc(fmtMoney(p.min_rate, p.currency))}</span>` : ""}</span>`;
const daypart = d => d.named ? nice(d.named) : `${(d.days || []).join(", ")} ${d.start}–${d.end}`;
const capped = v => { const a = v.allowed || {}, n = a.count?.max ?? a.count; return n == null ? show(v) : `up to ${n}${a.period ? ` per ${duration(typeof a.period === "string" ? a.period : show(a.period), 1)}` : ""}${a.basis ? `, per ${show(a.basis)}` : ""}`; };

const PROPOSAL = {
  offer_window: text(interval),
  sold_as: text(s => list([s.mode === "separately" ? "Lines sold separately" : "Sold as one package", s.minimum && `at least ${amountText(s.minimum)}`, s.price && `${fmtMoney(s.price.gross_rate, s.price.currency)} for all`, ...(s.unlocks || []).map(u => `${amountText(u.threshold)} unlocks ${list([...(u.add_ons || []), ...(u.price_entries || []).map(p => `price ${p}`)])}`)])),
  description: text(plain),
  "case_studies[]": text(cs => cs.map(c => c.title).join("; ")),
};

const LINE = {
  service: text(s => list([nice(s.type), s.provider && `by ${s.provider.name || s.provider.domain}`, s.deliverable && nice(s.deliverable)])),
  properties: s => choice(s, o => o.units ? `${o.units} units` : ""),
  content_scope: text(c => list([...(c.sections || []), ...(c.genres || []).map(taxonomy), c.rating_ceiling && `up to ${c.rating_ceiling.value || c.rating_ceiling}`, c.excludes?.length && `not ${c.excludes.map(taxonomy).join(", ")}`])),
  audiences: s => choice(s),
  geo: text(g => places(g.allowed).join(", ")),
  daypart: text(d => (d.allowed || []).map(daypart).join("; ")),
  formats: s => choice(s),
  specs: text(ss => ss.map(s => `${s.format}${s.tighten ? `: ${show(s.tighten)}` : ""}`).join("; ")),
  creative_delivery: text(d => list([d.method && nice(d.method), d.due && due(d.due), d.review?.sla && `reviewed within ${duration(d.review.sla)}`])),
  "pricing[]": ps => `<span class="topics">${ps.map(price).join("")}</span>`,
  commitment: text(c => (c.bounds || []).map(bound).join("; ")),
  flight: text(f => f.allowed ? interval(f.allowed) : show(f)),
  hold_terms: text(h => h.available ? `Holds for ${duration(h.duration || "P7D")}${h.extendable ? ", can be extended" : ""}` : "No holds"),
  guarantee: text(g => list([nice(g.delivery_type), ...(g.metrics || []).map(metric), g.makegood && `${nice(g.makegood.type)} if it falls short`])),
  measurement: s => choice(s, o => s.invoiced_on === o.id ? "billed on this" : ""),
  cancellation_policy: s => (s.available ? text(xs => xs.map(c => c.max_share === 0 ? "cannot be cancelled" : `${duration(c.notice_duration)} notice${c.max_share != null ? `, up to ${pct(c.max_share)} of the buy` : ""}`).join("; "))(s.available) : choice(s)),
  exclusivity: s => choice(s),
  preemption: text(p => list([(p.reasons || []).map(nice).join(" or "), p.notice_duration && `${duration(p.notice_duration)} notice`])),
  transaction_mechanism: s => choice(s),
  reporting: s => choice(s, o => o.cadence && o.cadence !== o.id ? o.cadence : ""),
  billing: text(b => list([b.invoice_period && `each ${nice(b.invoice_period)}`, b.over_delivery && `over-delivery ${nice(b.over_delivery)}`, b.invoicing_party && `from ${b.invoicing_party.legal_name || b.invoicing_party.domain}`])),
};

const PROFILE = {addressable_scale: text(fmtNum), frequency_cap: text(capped), shareoftime: text(pct)};

/** A list of entries by name: "Back page", "2027-01-09". */
const named = xs => `<span class="topics">${xs.slice(0, FEW).map(x => `<span class="topic">${esc(x.name || x.title || x.id || show(Object.values(x)[0]))}${x.delta_pct != null || x.delta_flat != null || x.delta_cpm != null ? ` <span class="muted">${esc(delta(x))}</span>` : ""}</span>`).join("")}${xs.length > FEW ? `<span class="note">+${xs.length - FEW} more</span>` : ""}</span>`;

/** A field's value in one line of HTML. `where` is proposal, line or profile. */
export function say(where, name, value){
  const own = {proposal: PROPOSAL, line: LINE, profile: PROFILE}[where][name]?.(value);
  return own || (value?.available || value?.included ? choice(value) : Array.isArray(value) && value.every(x => typeof x === "object" && !x.taxonomy) ? named(value) : esc(show(value)));
}
