/** Places (spec §5.3.2 GeoEntry) by name: countries, states, TV markets, postal codes and circles on the map. */

import { esc } from "../util.js";

const inEnglish = new Intl.DisplayNames(["en"], {type: "region"});
const NOT_COUNTRIES = ["AC", "CP", "CQ", "DG", "EA", "EU", "EZ", "IC", "QO", "TA", "UN", "XA", "XB", "ZZ", "AN", "BU", "CS", "DD", "DY", "FX", "HV", "NH", "NQ", "NT", "PC", "PU", "PZ", "RH", "SU", "TP", "UK", "VD", "WK", "YD", "YU", "ZR", "FQ", "JT", "MI", "CT"];
const letters = [..."ABCDEFGHIJKLMNOPQRSTUVWXYZ"];
const COUNTRIES = Object.fromEntries(letters.flatMap(a => letters.map(b => a + b)).filter(c => !NOT_COUNTRIES.includes(c) && inEnglish.of(c) !== c).map(c => [c, inEnglish.of(c)]).sort((a, b) => a[1].localeCompare(b[1])));
const STATES = Object.fromEntries("AL Alabama,AK Alaska,AZ Arizona,AR Arkansas,CA California,CO Colorado,CT Connecticut,DE Delaware,DC District of Columbia,FL Florida,GA Georgia,HI Hawaii,ID Idaho,IL Illinois,IN Indiana,IA Iowa,KS Kansas,KY Kentucky,LA Louisiana,ME Maine,MD Maryland,MA Massachusetts,MI Michigan,MN Minnesota,MS Mississippi,MO Missouri,MT Montana,NE Nebraska,NV Nevada,NH New Hampshire,NJ New Jersey,NM New Mexico,NY New York,NC North Carolina,ND North Dakota,OH Ohio,OK Oklahoma,OR Oregon,PA Pennsylvania,PR Puerto Rico,RI Rhode Island,SC South Carolina,SD South Dakota,TN Tennessee,TX Texas,UT Utah,VT Vermont,VA Virginia,WA Washington,WV West Virginia,WI Wisconsin,WY Wyoming".split(",").map(s => ["US-" + s.slice(0, 2), s.slice(3)]));
/** The larger Nielsen DMAs. Any other goes in by its number. */
const MARKETS = {501: "New York", 803: "Los Angeles", 602: "Chicago", 504: "Philadelphia", 623: "Dallas-Ft. Worth", 618: "Houston", 524: "Atlanta", 511: "Washington, DC", 506: "Boston", 807: "San Francisco-Oakland-San Jose", 753: "Phoenix", 819: "Seattle-Tacoma", 539: "Tampa-St. Petersburg", 505: "Detroit", 613: "Minneapolis-St. Paul", 751: "Denver", 534: "Orlando", 528: "Miami-Ft. Lauderdale", 862: "Sacramento", 510: "Cleveland-Akron", 517: "Charlotte", 820: "Portland, OR", 609: "St. Louis", 508: "Pittsburgh", 512: "Baltimore", 825: "San Diego"};

/** The kinds of place: what each is called, its list to pick from, and how a typed one is read. */
export const KINDS = {
  country: {name: "Country", list: COUNTRIES},
  region: {name: "State or region", list: STATES, typed: "Or a code, like GB-LND", read: t => /^[A-Z]{2}-[A-Z0-9]{1,3}$/.test(t.toUpperCase()) && t.toUpperCase(), wrong: "Use an ISO region code, like GB-LND."},
  metro: {name: "TV market", list: MARKETS, typed: "Or a Nielsen DMA number", read: t => /^\d{3}$/.test(t) && t, wrong: "Use a three-digit Nielsen DMA number.", more: {system: "nielsen_dma"}},
  postal: {name: "ZIP code", typed: "10001", read: t => /^\d{5}$/.test(t) && t, wrong: "Use a five-digit US ZIP code.", more: {country: "US"}},
  point_radius: {name: "Around a point", typed: "Latitude, longitude, meters", read: t => { const n = t.split(",").map(x => x.trim() === "" ? NaN : +x); return n.length === 3 && n.every(Number.isFinite) && Math.abs(n[0]) <= 90 && Math.abs(n[1]) <= 180 && n[2] > 0 && {lat: n[0], lon: n[1], m: n[2]}; }, wrong: "Use latitude, longitude and meters, like 40.75, -73.99, 500."},
};

export const placeName = (entry, v) => typeof v === "object" ? `${v.m != null ? `${v.m} m around ` : ""}${v.lat}, ${v.lon}` : KINDS[entry.type]?.list?.[v] && (entry.type !== "metro" || (entry.system ?? "nielsen_dma") === "nielsen_dma") ? KINDS[entry.type].list[v] + (entry.type === "metro" ? " market" : "") : entry.type === "postal" ? `ZIP ${v}` : entry.type === "metro" ? `Market ${v}` : String(v);
export const allPlaces = entries => (entries || []).flatMap((e, i) => (e.values || []).map((v, j) => ({i, j, name: placeName(e, v)})));

/** The entries with one more place, beside others of its kind. */
export function addPlace(entries, type, value){
  const more = KINDS[type].more || {}, list = structuredClone(entries || []), same = list.find(e => e.type === type && Object.entries(more).every(([k, v]) => e[k] === v));
  if (same) { if (!same.values.some(v => JSON.stringify(v) === JSON.stringify(value))) same.values.push(value); } else list.push({type, ...more, values: [value]});
  return list;
}
export const dropPlace = (entries, i, j) => entries.map((e, x) => x === i ? {...e, values: e.values.filter((_, y) => y !== j)} : e).filter(e => e.values.length);
export const listOf = (type, taken) => Object.entries(KINDS[type].list || {}).filter(([c]) => !taken.has(c)).sort((a, b) => a[1].localeCompare(b[1])).map(([c, name]) => `<option value="${esc(c)}">${esc(name)}</option>`).join("");
