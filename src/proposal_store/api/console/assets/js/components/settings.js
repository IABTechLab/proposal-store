/** How each OpenProposal field is set on a line item: the controls it opens, and what it starts from when it is not set yet. */

import { $, esc, nice } from "../util.js";
import { controls, guess, words } from "./controls.js";
import { compact, isSet } from "./field.js";
import { allPlaces } from "./geo.js";

const one = (t, more = {}) => ({inline: true, form: [{k: "v", t, ...more}]});
const pick = (list, more) => one("sel", {of: typeof list === "string" ? words(list) : list, ...more});
const WEEK = {mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun"};
const CONTENT = "iab-content 3.1";
const APIS = {3: "MRAID 1", 5: "MRAID 2", 6: "MRAID 3", 7: "OMID 1"};
const DEVICES = words("desktop mobile tablet ctv smart_speaker");
const SPOT = {
  display: [{k: "instl", label: "Full screen", t: "bit"}, {k: "reward", label: "Rewarded", t: "bit"}, {k: "api", label: "Supports", t: "togs", of: APIS, num: true}],
  video: [{k: "plcmt", label: "Placement", t: "sel", of: {1: "In-stream", 2: "With other content", 3: "Interstitial", 4: "Standalone"}, num: true, need: true}, {k: "skip", label: "Can be skipped", t: "bit"}, {k: "skipafter", label: "Skippable after, seconds", t: "int", when: v => v.skip === 1}, {k: "reward", label: "Rewarded", t: "bit"}, {k: "api", label: "Supports", t: "togs", of: APIS, num: true}],
  audio: [{k: "feed", label: "Feed", t: "sel", of: {1: "Music service", 2: "Broadcast radio", 3: "Podcast"}, num: true, need: true}],
};
SPOT.ctv = SPOT.video; SPOT.native = SPOT.display;

const SHOWS = {form: [{k: "v", label: "", t: "rows", add: "Program", make: {series: ""}, form: [
  {k: "series", label: "Series", t: "text"}, {k: "title", label: "Title", t: "text"}, {k: "season", label: "Season", t: "text"}, {k: "episodes", label: "Episodes", t: "int"}, {k: "genre", label: "Genre", t: "text"}, {k: "contentrating", label: "Rating", t: "text"}, {k: "livestream", label: "Live", t: "bit"},
  {k: "schedule", label: "Airs", t: "rows", add: "Time", make: {days: ["mon"], start: "20:00", end: "21:00"}, form: [{k: "date", label: "Date", t: "day"}, {k: "days", label: "Days", t: "togs", of: WEEK, when: v => !v.date}, {k: "start", label: "From", t: "hour"}, {k: "end", label: "To", t: "hour"}]},
  {k: "if_not_aired", label: "If it does not air", t: "text"}]}]};
const DATES = (id, first, more) => ({form: [{k: "v", label: "", t: "rows", add: "Date", form: [{k: id, label: "Name", t: "text"}, {k: first, label: nice(first).replace(/^./, c => c.toUpperCase()), t: "day"}, ...more.map(k => ({k, label: nice(k).replace(/^./, c => c.toUpperCase()), t: "day"}))]}]});

const LINE = {
  service: li => ({form: [{k: "v.type", label: "Type", t: "sel", need: true, of: words("brand_lift sales_lift footfall attention audience_insights creative_testing creative_build custom_unit print_production installation other")}, {k: "v.provider.name", label: "Provider", t: "text"}, {k: "v.provider.domain", label: "Provider's domain", t: "text"}, {k: "v.deliverable", label: "Delivers", t: "sel", need: true, of: words("report dashboard data_feed")}, {k: "v.delivered_by", label: "Within", t: "dur"}, {k: "v.conditions", label: "Conditions", t: "text", none: "None"}, {k: "v.methodology_ref", label: "Method, as a link", t: "text"}, {k: "v.applies_to", label: "For line items", t: "pick", of: li.names}]}),
  content_scope: () => ({form: [{k: "v.sections", label: "Sections or shows", t: "tags"}, {k: "v.genres", label: "Genres", t: "tax", from: CONTENT}, {k: "v.excludes", label: "Not next to", t: "tax", from: CONTENT}, {k: "v.rating_ceiling.value", label: "Highest rating", t: "sel", none: "Any", of: {"TV-Y": "TV-Y", "TV-Y7": "TV-Y7", "TV-G": "TV-G", "TV-PG": "TV-PG", "TV-14": "TV-14", "TV-MA": "TV-MA"}, more: {"v.rating_ceiling.system": "us_tv"}, under: "v.rating_ceiling"}, {k: "v.rating_ceiling.system", t: "say", label: "Rating system", when: () => false}]}),
  geo: () => ({form: [{k: "v.allowed", label: "Places", t: "places"}], say: v => allPlaces(v.allowed).map(p => p.name).join(", ")}),
  daypart: () => ({start: {allowed: [{days: ["mon", "tue", "wed", "thu", "fri"], start: "06:00", end: "10:00"}]}, form: [{k: "v.allowed", label: "", t: "rows", add: "Time", make: {days: ["sat", "sun"], start: "06:00", end: "10:00"}, form: [{k: "days", label: "Days", t: "togs", of: WEEK}, {k: "start", label: "From", t: "hour", need: true}, {k: "end", label: "To", t: "hour", need: true}, {k: "named", label: "Named", t: "text", when: v => !!v.named}]}, {k: "v.broadcast_day_start", label: "Broadcast day starts", t: "hour", when: v => !!v.v?.broadcast_day_start}]}),
  specs: li => ({form: [{k: "v", label: "", t: "rows", add: "Spec", form: [{k: "format", label: "Format", t: "sel", need: true, of: Object.fromEntries((li.draft.formats?.available || []).map(f => [f, nice(f)]))}, {k: "tighten.max_file_kb", label: "Largest file, KB", t: "int"}, {k: "tighten.max_duration", label: "Longest, seconds", t: "int"}, {k: "tighten.size", label: "Size", t: "text"}, {k: "tighten.material", label: "Material", t: "text"}, {k: "registry_version", label: "Registry version", t: "say", when: () => false}]}]}),
  creative_delivery: li => ({start: {method: "upload", due: {before: "flight_start", by: "P5D", business_days: true}}, form: [{k: "v.method", label: "Sent as", t: "sel", need: true, of: {tag: "Tag", upload: "File upload", platform: "Through a platform", traffic: "Traffic service", print_file: "Print file", physical: "Printed material"}}, {k: "v.destination", label: "Sent to", t: "text"}, {k: "v.secure_required", label: "HTTPS only", t: "yes", when: v => v.v?.method === "tag" || v.v?.secure_required != null},
    {k: "v.due", label: "Due", t: "at", when: v => typeof v.v?.due === "string"}, {k: "v.due.by", label: "Due", t: "dur", when: v => typeof v.v?.due !== "string", more: {"v.due.before": "flight_start"}, under: "v.due"}, {k: "v.due.before", label: "Before", t: "sel", of: {flight_start: "The flight starts", first_air: "It first airs", issue_date: "The issue date", posting_date: "The posting date", fixed: "A fixed date"}, now: v => typeof v.v?.due === "string" ? "fixed" : v.v?.due?.before, swap: {fixed: () => li.draft.flight?.allowed?.start || new Date(Date.now() + 2592e6).toISOString().slice(0, 11) + "22:00:00Z"}, more: {"v.due.by": "P5D"}, under: "v.due"}, {k: "v.due.business_days", label: "Count business days", t: "yes", when: v => !!v.v?.due?.by},
    {k: "v.review.sla", label: "Reviewed within", t: "dur"}, {k: "v.review.revisions_allowed", label: "Revisions allowed", t: "int", more: {"v.review.sla": "P2D"}}, {k: "v.review.standards", label: "Standards", t: "text", more: {"v.review.sla": "P2D"}}]}),
  commitment: () => ({start: {bounds: [{unit: "spend", min: 10000}]}, form: [{k: "v.bounds", label: "", t: "rows", add: "Limit", make: {unit: "units"}, form: [{k: "unit", label: "Counted in", t: "sel", need: true, of: words("spend impressions units spots insertions points periods weeks mm")}, {k: "min", label: "At least", t: "num", none: "No minimum"}, {k: "max", label: "At most", t: "num", none: "No limit"}, {k: "step", label: "In steps of", t: "num", none: "Any"}, {k: "per", label: "For each", t: "sel", need: true, of: words("flight week insertion")}, {k: "pricing_id", label: "Price", t: "text", when: v => !!v.pricing_id}]}]}),
  flight: () => ({inline: true, sep: "to", form: [{k: "v.allowed", label: "First day", t: "first"}, {k: "v.allowed", label: "Last day", t: "last"}]}),
  hold_terms: () => ({start: {available: true, duration: "P14D"}, form: [{k: "v.available", label: "Can be held", t: "yes", need: true}, {k: "v.duration", label: "For", t: "dur", when: v => v.v?.available}, {k: "v.extendable", label: "Can be extended", t: "yes", when: v => v.v?.available}, {k: "v.max_total", label: "Longest in all", t: "dur", when: v => v.v?.available && v.v?.extendable}, {k: "v.renewal_right", label: "First refusal on the next one", t: "yes", when: v => v.v?.available}]}),
  guarantee: li => ({start: {delivery_type: "guaranteed"}, form: [{k: "v.delivery_type", label: "Delivery", t: "sel", need: true, of: words("guaranteed share_of_voice non_guaranteed")},
    {k: "v.metrics", label: "Promises", t: "rows", add: "Promise", make: {metric: "viewable_rate", direction: "at_least", level: 0.7}, form: [{k: "metric", label: "Measure", t: "sel", need: true, of: words("viewable_rate completion_rate ivt_rate impressions modelled_impressions circulation")}, {k: "direction", label: "Is", t: "sel", need: true, of: words("at_least at_most")}, {k: "level", label: "Share", t: "pct", when: v => /_rate$/.test(v.metric || "")}, {k: "level", label: "Number", t: "num", when: v => !/_rate$/.test(v.metric || "")}, {k: "measurement", label: "Counted by", t: "sel", none: "Whoever is billed on", of: Object.fromEntries((li.draft.measurement?.available || []).map(m => [m.id, m.measured_by === "seller" ? "You" : m.measured_by || nice(m.id)]))}, {k: "audience", label: "Audience", t: "text", none: "Everyone"}]},
    {k: "v.evaluation_period", label: "Judged over", t: "sel", none: "The flight", of: {flight: "The flight", invoice_period: "Each invoice"}}, {k: "v.makegood.type", label: "If it falls short", t: "sel", none: "No makegood", of: words("same_unit comparable_unit added_time"), more: {"v.makegood.window": "P30D"}, under: "v.makegood"}, {k: "v.makegood.window", label: "Made good within", t: "dur", when: v => !!v.v?.makegood}]}),
  preemption: () => ({start: {reasons: ["programming"]}, form: [{k: "v.reasons", label: "You can preempt for", t: "togs", of: words("exclusivity higher_rate programming")}, {k: "v.notice_duration", label: "Notice", t: "dur"}]}),
  billing: () => ({start: {invoice_period: "month", over_delivery: "not_billable"}, form: [{k: "v.invoice_period", label: "Invoiced each", t: "sel", need: true, of: words("month broadcast_month cycle")}, {k: "v.over_delivery", label: "Over-delivery", t: "sel", need: true, of: words("not_billable billable")}, {k: "v.invoicing_party.legal_name", label: "Invoiced by", t: "text", none: "You"}, {k: "v.invoicing_party.domain", label: "Their domain", t: "text", when: v => !!v.v?.invoicing_party}]}),
  inventory_refs: () => ({form: [{k: "v", label: "Ad server ids", t: "tags"}]}),
  requestable_limits: () => ({form: [{k: "v.materials_due_latest", label: "Latest creative date", t: "day"}, {k: "v.committed_metrics.viewable_rate.best", label: "Best viewable rate", t: "pct"}, {k: "v.committed_metrics.completion_rate.best", label: "Best completion rate", t: "pct"}]}),
  ext: () => ({form: [{k: "v.buyer_data.segments_allowed", label: "Buyers can bring segments", t: "yes"}, {k: "v.buyer_data.suppression_allowed", label: "Buyers can bring a suppression list", t: "yes"}, {k: "v.buyer_data.match_rate_expected", label: "Expected match rate", t: "pct"}]}),
};

const bounded = t => ({inline: true, wrap: true, form: [{k: "v", t}]});
const PROFILE = {
  device: () => ({form: [{k: "v.allowed", label: "Devices", t: "togs", of: DEVICES}]}),
  frequency_cap: li => ({start: {allowed: {count: {max: 3}, period: "P1D", basis: ["ctv", "linear_tv"].includes(li.draft.channel) ? "household" : li.draft.channel === "audio" ? "listener" : "device"}}, form: [{k: "v.allowed.count.max", label: "At most", t: "int"}, {k: "v.allowed.period", label: "In", t: "dur"}, {k: "v.allowed.basis", label: "For each", t: "sel", need: true, of: words("device household listener person")}]}),
  addressable_scale: () => one("int"),
  third_party_tags: () => ({form: [{k: "v.vast_versions", label: "VAST versions", t: "togs", of: {"3.0": "3.0", "4.0": "4.0", "4.1": "4.1", "4.2": "4.2", "4.3": "4.3"}}]}),
  serving_mode: li => pick(li.draft.channel === "ooh" ? "scheduled dai" : "client_side ssai dai embedded"),
  placement: li => ({say: v => (SPOT[li.draft.channel] || []).filter(c => isSet(v[c.k])).map(c => c.t === "sel" ? c.of[v[c.k]] || v[c.k] : c.t === "bit" ? `${c.label}: ${v[c.k] ? "yes" : "no"}` : c.t === "togs" ? v[c.k].map(x => c.of[x] || x).join(", ") : `${c.label}: ${v[c.k]}`).join(", ") || Object.keys(v).map(nice).join(", "), form: SPOT[li.draft.channel]?.map(c => ({...c, k: "v." + c.k, ...(c.when ? {when: v => c.when(v.v || {})} : {})})) || []}),
  programs: () => SHOWS,
  episodes: () => pick({new: "New episodes", catalog: "Older episodes", all: "All episodes"}),
  retention: () => one("dur", {long: true}),
  allocation: () => pick({all: "Every listed unit", seller_allocated: "You choose the units"}),
  framecount: () => bounded("int"), sov_share: () => bounded("pct"), slots_per_loop: () => bounded("int"),
  audience_metrics: () => ({form: [{k: "v.reach", label: "Reach", t: "pct"}, {k: "v.frequency", label: "Frequency", t: "num"}, {k: "v.source", label: "Source", t: "text"}]}),
  billing_cycle: () => one("dur"), minflight: () => one("dur"), maxflight: () => one("dur"),
  shareoftime: () => one("pct"),
  sov_basis: () => pick("total_time advertising_time loop impressions"),
  delivery_counting: () => ({form: [{k: "v.play_tolerance_ms", label: "A play can fall short by, ms", t: "int"}, {k: "v.partial_play_credit", label: "Count partial plays", t: "yes"}]}),
  frames: () => ({form: [{k: "v", label: "Frame ids", t: "tags"}]}),
  unit_count: () => one("int"), faces: () => one("int"),
  unit_periods: () => ({form: [{k: "v.length", label: "Each lasts", t: "dur"}, {k: "v.count", label: "How many", t: "int"}]}),
  posting_schedule: () => DATES("cycle_id", "posting_date", ["takedown_date", "booking_close", "materials_close"]),
  insertion_schedule: () => DATES("insertion_id", "publication_date", ["booking_close", "materials_close"]),
  placement_options: () => ({form: [{k: "v", label: "", t: "rows", add: "Position", form: [{k: "name", label: "Name", t: "text"}, {k: "id", label: "Id", t: "text"}, ...["delta_pct", "delta_flat", "delta_cpm"].map(k => ({k, label: "Adds to the price", t: "say", say: n => k === "delta_pct" ? `${n}%` : `$${n}`, when: v => v[k] != null}))]}]}),
  selling_title_type: () => pick("rotator program package"),
  frequency: () => pick({daily: "Daily", weekly: "Weekly", "twice a month": "Twice a month", monthly: "Monthly", quarterly: "Quarterly", "twice a year": "Twice a year", yearly: "Yearly"}),
  ink: () => ({form: [{k: "v", label: "Color", t: "togs", of: {"4c": "Four color", "2c": "Two color", "1c": "One color", black: "Black"}}]}),
  circulation: () => ({form: [{k: "v.quantity", label: "Copies", t: "int"}, {k: "v.basis", label: "Counted as", t: "sel", of: words("printed distributed sold")}, {k: "v.audit_body", label: "Audited by", t: "sel", none: "Nobody", of: {aam: "AAM", ivw: "IVW"}}, {k: "v.date", label: "As of", t: "day"}]}),
  exchange_format: () => ({form: [{k: "v", label: "Formats", t: "tags"}]}),
  space: () => ({form: [{k: "v.columns", label: "Columns", t: "int"}, {k: "v.column_width_mm", label: "Column width, mm", t: "num"}, {k: "v.max_height_mm", label: "Tallest, mm", t: "num"}]}),
};

/** The controls for a field. One the spec gives no shape to takes what is in it, or a line of text. */
function settingOf(where, name, value, li){
  const s = (where === "profile" ? PROFILE : LINE)[name]?.(li);
  if (s?.form.length) return s;
  return isSet(value) && typeof value === "object" ? {form: guess("v", value)} : one(typeof value === "number" ? "num" : "text");
}

/** What a field starts from when it is added to a line. */
export const startOf = (where, name, li) => structuredClone(settingOf(where, name, null, li).start ?? null);

/** Puts a field's control in its row: boxes for a simple one, a dropdown for the rest. `clear` is left out when it can't go. */
export function setting(el, {where, name, value, li, said, change, clear}){
  const s = settingOf(where, name, value, li), holder = {v: structuredClone(compact(value) ?? undefined)};
  // A settable number may be held as {allowed, value} or as the number alone.
  const boxed = s.wrap && holder.v && typeof holder.v === "object" ? holder.v : null;
  if (boxed) holder.v = typeof boxed.allowed === "object" ? boxed.allowed.max : boxed.allowed;
  const tell = () => change(boxed && holder.v != null ? {...boxed, allowed: typeof boxed.allowed === "object" ? {...boxed.allowed, max: holder.v} : holder.v} : isSet(holder.v) ? structuredClone(holder.v) : null);
  if (s.inline) {
    el.innerHTML = `<div class="inl"${s.sep ? ` data-sep="${esc(s.sep)}"` : ""}></div>`;
    controls($(".inl", el), s.form.map(c => ({...c, label: c.label || nice(name)})), holder, tell, true);
    return;
  }
  const say = () => { const v = compact(holder.v); return isSet(v) ? s.say ? esc(s.say(v)) : said(v) : `<span class="muted">Not set</span>`; };
  el.innerHTML = `<details class="fmenu dd"><summary><span class="ddsay">${say()}</span></summary><div class="fpanel"><div class="ddform"></div>${clear ? `<button type="button" class="ddclear">Clear</button>` : ""}</div></details>`;
  controls($(".ddform", el), s.form, holder, () => { tell(); $(".ddsay", el).innerHTML = say(); });
  if (clear) $(".ddclear", el).onclick = clear;
}

// --- options a line can offer that no other line has yet ---------------------------------
const AD = "iab-ad-product 2.0";
export const NEW_OPTION = {
  cancellation_policy: {start: {notice_duration: "P30D", max_share: 1, notice_reference: "flight"}, id: o => o.max_share === 0 ? "firm" : o.notice_duration, need: ["notice_duration", "max_share"], form: [{k: "max_share", label: "Can cancel up to", t: "pct"}, {k: "notice_duration", label: "Notice", t: "dur"}, {k: "notice_reference", label: "Before", t: "sel", need: true, of: {flight: "The flight starts", period_start: "Each period starts"}}]},
  exclusivity: {start: {scope: "category", separation: "inventory"}, id: o => o.scope === "sole" ? "sole" : "category", need: ["scope", "separation"], form: [{k: "scope", label: "Keeps out", t: "sel", need: true, of: {category: "Competitors in a category", sole: "Every other advertiser"}}, {k: "categories", label: "Categories", t: "tax", from: AD, when: o => o.scope === "category"}, {k: "competitors", label: "Named competitors", t: "tags", hint: "A domain, then Enter"}, {k: "separation", label: "Within the same", t: "sel", need: true, of: words("inventory page pod stream episode loop location paid_zone")}]},
  measurement: {start: {measured_by: "", final_after: "P30D"}, id: o => o.measured_by, need: ["measured_by"], form: [{k: "measured_by", label: "Measured by", t: "text", none: "nielsen.com"}, {k: "qualifier", label: "Product", t: "text"}, {k: "final_after", label: "Final after", t: "dur"}]},
  reporting: {start: {report_type: "aggregate", cadence: "weekly"}, id: o => `${o.report_type}-${o.cadence || "once"}`, need: ["report_type"], form: [{k: "report_type", label: "Report", t: "sel", need: true, of: words("aggregate log_level close_out as_run proof_of_performance proof_of_publication")}, {k: "cadence", label: "Sent", t: "sel", none: "Once", of: words("daily weekly monthly")}, {k: "delivery_method", label: "By", t: "sel", of: {api: "API", s3: "S3"}}]},
  audiences: {start: {provenance: "first_party"}, id: o => o.name, need: ["name"], form: [{k: "name", label: "Name", t: "text"}, {k: "provenance", label: "Data", t: "sel", of: words("first_party third_party modeled")}, {k: "addressable_scale", label: "Reach", t: "int"}]},
  properties: {start: {seller_relationship: "owner", child_audience: "general", ids: [{type: "domain", value: ""}]}, id: o => o.name, need: ["name"], form: [{k: "name", label: "Name", t: "text"}, {k: "seller_relationship", label: "You are its", t: "sel", need: true, of: {owner: "Owner", direct: "Direct seller", reseller: "Reseller"}}, {k: "child_audience", label: "Audience", t: "sel", need: true, of: {general: "General", mixed: "Mixed, some children", directed: "Directed to children"}}, {k: "ids", label: "Ids", t: "rows", add: "Id", min: 1, make: {type: "domain"}, form: [{k: "type", label: "Type", t: "sel", need: true, of: words("domain app network call_sign frame venue publication")}, {k: "value", label: "Id", t: "text"}]}, {k: "content_categories", label: "What it is", t: "tax", from: CONTENT, when: (o) => !o.ids?.some(x => ["venue", "frame"].includes(x.type))}, {k: "content_categories", label: "Kind of venue", t: "tax", from: "dooh-venue 1.2", when: (o) => !!o.ids?.some(x => ["venue", "frame"].includes(x.type))}]},
};
