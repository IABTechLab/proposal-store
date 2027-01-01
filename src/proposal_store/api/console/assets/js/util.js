/** Small helpers every view uses: DOM lookups, escaping, formatting, badges and channel tiles. */

import { CATEGORY_NAMES } from "./taxonomy.js";

export const $ = (s, el = document) => el.querySelector(s);

export const $$ = (s, el = document) => [...el.querySelectorAll(s)];

export const esc = v => String(v ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

export const fmtMoney = (n, cur = "USD") => n == null ? "—" : new Intl.NumberFormat("en-US", {style:"currency", currency:cur, maximumFractionDigits: n >= 1000 ? 0 : n && Math.abs(n) < 1 ? 3 : 2}).format(n);

/** A cost method (spec §5.5.1) as people say it: "CPM", "per insertion". */
export const costMethod = m => m === "FLAT" ? "flat" : (m || "CPM").replace(/_/g, " ");

export const fmtNum = n => n == null ? "—" : new Intl.NumberFormat("en-US", {notation: n >= 1e6 ? "compact" : "standard", maximumFractionDigits: 1}).format(n);

export const fmtDate = s => s ? new Date(/^\d{4}-\d\d-\d\d$/.test(s) ? s + "T12:00:00" : s).toLocaleDateString("en-US", {month:"short", day:"numeric", year:"numeric"}) : "—";

export const fmtTime = s => s ? new Date(s).toLocaleString("en-US", {month:"short", day:"numeric", hour:"numeric", minute:"2-digit"}) : "—";

export const store = {get(k){try{return localStorage.getItem(k)}catch{return null}}, set(k,v){try{v==null?localStorage.removeItem(k):localStorage.setItem(k,v)}catch{}}};

export const CH = {display:"Di", video:"Vi", ctv:"TV", audio:"Au", native:"Na", ooh:"OH", linear_tv:"LT", print:"Pr", service:"Sv"};

export const tile = ch => `<span class="tile t-${esc(ch)}" style="--tc:var(--c-${esc(ch)})" title="${esc(ch)}">${CH[ch] || "?"}</span>`;

export const LINE_BADGE = {published:"open", under_review:"approval", agreed:"booked", withdrawn:"withdrawn", sold_out:"failed", expired:"expired"};

export const STAGE_LABEL = {open:"Open", negotiating:"Negotiating", approval:"Needs approval", booked:"Booked", live:"Live", failed:"Booking failed", cancelled:"Cancelled", declined:"Declined", withdrawn:"Withdrawn", expired:"Expired"};

export const badge = (s, label) => `<span class="badge b-${esc(s)}">${esc(label || STAGE_LABEL[s] || s.replace(/_/g," "))}</span>`;

export const pr = li => (Array.isArray(li.pricing) ? li.pricing[0] : li.pricing) || {};

export const optId = o => typeof o === "string" ? o : o.id;

export const nice = s => String(s).replace(/^[a-z]+:/, "").replace(/[_/]/g, " ");

/** The channel's own fields, kept under its name (spec §5.7): `ctv: {frequency_cap, serving_mode}`. */
export const profile = li => li[li.channel] && li.channel !== "service" ? li[li.channel] : {};

/** What an option does to the rate: "+$3.00", "+15%", "+$2,500 flat". */
export const delta = d => { const s = n => n < 0 ? "−" : "+";
  return [d.delta_cpm != null && `${s(d.delta_cpm)}${fmtMoney(Math.abs(d.delta_cpm))}`, d.delta_pct != null && `${s(d.delta_pct)}${Math.abs(d.delta_pct)}%`, d.delta_flat != null && `${s(d.delta_flat)}${fmtMoney(Math.abs(d.delta_flat))} flat`].filter(Boolean).join(" "); };

/** An ISO 8601 duration in words: P7D is "7 days". With `one`, P1D is "day". */
export function duration(v, one){
  const m = String(v || "").match(/^P(?:(\d+)Y)?(?:(\d+)M)?(?:(\d+)W)?(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?$/);
  if (!m) return String(v || "");
  const said = ["year", "month", "week", "day", "hour", "minute", "second"].map((u, i) => m[i + 1] && (one && m[i + 1] === "1" ? u : `${+m[i + 1]} ${u}${m[i + 1] === "1" ? "" : "s"}`)).filter(Boolean).join(" ");
  return one && said === "7 days" ? "week" : said;
}

/** The last day of an Interval, which leaves out its `end` (spec §2.4): an offer that ends at midnight on 1 February runs through 31 January. */
export function lastDay(end){
  if (!end) return "";
  const z = end.match(/([+-])(\d\d):(\d\d)$/), offset = z ? (z[1] === "-" ? -1 : 1) * (z[2] * 60 + +z[3]) : 0;
  return new Date(Date.parse(end) - 1 + offset * 6e4).toISOString().slice(0, 10);
}

/** An offer window's start or last day, as dated in the offer rather than in this browser's timezone. */
export const firstDate = w => fmtDate(w.start.slice(0, 10) + "T12:00:00Z");
export const lastDate = w => w.end ? fmtDate(lastDay(w.end) + "T12:00:00Z") : "open";

/** An Interval leaves out its end, so an offer whose last day is the 31st ends as the 1st starts. */
export const dayAfter = day => new Date(Date.parse(day) + 864e5).toISOString().slice(0, 10) + "T00:00:00Z";

/** GeoEntry values (spec §5.3.2) as codes. */
export const places = v => (v || []).flatMap(e => typeof e === "string" ? [e] : (e.values || []).map(x => typeof x === "object" ? `${x.lat}, ${x.lon}` : e.type === "country" || e.type === "region" ? x : `${e.type} ${x}`));

const TAXONOMIES = {"iab-content": "Content", "iab-ad-product": "Ad Product", "iab-audience": "Audience", "dooh-venue": "Venue"};

/** A TaxonomyRef by name, or "Audience 1.1 · 687" when the name is not in the table. */
export const taxonomy = t => typeof t === "string" ? t : CATEGORY_NAMES[`${t.taxonomy} ${t.version}`]?.[t.id] || `${TAXONOMIES[t.taxonomy] || t.taxonomy} ${t.version} · ${t.id}`;

export const pct = v => v <= 1 ? Math.round(v * 1000) / 10 + "%" : fmtNum(v);

/** The smallest spend a line takes (spec §5.5.2 commitment.bounds). */
export const minSpend = li => (li.commitment?.bounds || []).find(b => b.unit === "spend")?.min ?? null;

/** Spec §4.1.6: "$100,000 spend", "1,000,000 units" or "2 lines". */
export const amountText = a => a.spend != null ? `${fmtMoney(a.spend.amount, a.spend.currency)} spend` : a.units != null ? `${fmtNum(a.units)} units` : a.all ? "every line" : `${a.lines} line${a.lines === 1 ? "" : "s"}`;

/** A description's markdown (spec §4.1.2: headings, lists and bold) as HTML. Escaped first, so it can hold no markup of its own. */
export function md(text){
  const inline = s => esc(s).replace(/\*\*(.+?)\*\*/g, "<b>$1</b>");
  return String(text || "").split(/\n{2,}/).map(block => {
    const lines = block.split("\n").filter(l => l.trim());
    if (!lines.length) return "";
    const head = lines[0].match(/^#{1,6}\s+(.*)/);
    if (head) return `<h4>${inline(head[1])}</h4>${lines.length > 1 ? md(lines.slice(1).join("\n")) : ""}`;
    if (lines.every(l => /^\s*[-*]\s/.test(l))) return `<ul>${lines.map(l => `<li>${inline(l.replace(/^\s*[-*]\s+/, ""))}</li>`).join("")}</ul>`;
    return `<p>${lines.map(inline).join("<br>")}</p>`;
  }).join("");
}

/** The first sentence or two of a description, for a card. */
export const plain = text => (String(text || "").split(/\n{2,}/).find(b => !/^#/.test(b)) || String(text || "").replace(/^#+\s*/, "")).replace(/\*\*/g, "");

/** Paid options a buyer can add on a line: "clean room +$1.50", "log level +$2,500 flat". */
export function paidOptions(li){
  const out = [];
  for (const v of [...Object.values(li), ...Object.values(profile(li))]) {
    if (!v || typeof v !== "object" || !Array.isArray(v.available) || !v.pricing) continue;
    for (const [id, d] of Object.entries(v.pricing)) {
      out.push(`${nice(id)} ${delta(d)}`);
    }
  }
  return out;
}

export const CHANNEL_NAMES = {display:"Display", video:"Video", ctv:"CTV", audio:"Audio", native:"Native", ooh:"OOH", linear_tv:"Linear TV", print:"Print", service:"Service"};

/** Deal types as sellers say them. */
export const MECHANISMS = {programmatic_guaranteed: "PG", preferred_deal: "PD", private_auction: "PMP", direct_io: "Direct IO"};

export const mechanisms = li => li.channel === "service" ? "Service" : (li.transaction_mechanism?.included?.length ? li.transaction_mechanism.included : ["direct_io"]).map(m => MECHANISMS[m] || nice(m)).join(", ");

/** True once a proposal has a booking that went through (not rejected or failed). */
export const isBooked = p => !!p.booking && !["rejected", "failed"].includes(p.booking.state);

/** Issued, booked and booked value for a set of issued proposals. */
export function results(list){
  const booked = list.filter(isBooked);
  return {issued: list.length, booked: booked.length, value: booked.reduce((a, p) => a + (p.booking.total || 0), 0)};
}

/** Share of issued copies that booked, as "33%", or "—" before anything is issued. */
export const bookRate = r => r.issued ? Math.round(r.booked / r.issued * 100) + "%" : "—";
