/** Where things have been sent: pills for the lists, and a side panel that names every buyer and marketplace. */

import { $$, badge, esc } from "../util.js";
import { closeDrawer, drawer } from "./drawer.js";

export const CLOSED = ["declined", "withdrawn", "expired", "failed", "cancelled"];

/** The two ways a proposal goes out: through a marketplace (or another route), or straight to a buyer. */
export const PLACES = {route: "Marketplace", buyer: "Direct"};

export const icon = paths => `<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${paths}</svg>`;
export const ICONS = {
  route: icon(`<path d="M4 10v10h16V10M3 9l2-5h14l2 5a3 3 0 0 1-6 0 3 3 0 0 1-6 0 3 3 0 0 1-6 0M10 20v-5h4v5"/>`),
  buyer: icon(`<circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/>`),
  clock: icon(`<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>`),
};

export const live = copies => copies.filter(p => !CLOSED.includes(p.stage));

/** Everyone of one kind who has a live copy, each named once. */
export const holders = (copies, kind) => [...new Set(live(copies).filter(p => p.audience.kind === kind).map(p => p.audience_name))].sort();

/** Direct and Marketplace pills, with how many of each when it is more than one. */
export function placePills(id, copies){
  const pill = kind => { const names = holders(copies, kind), says = `${PLACES[kind]}: ${names.join(", ")}`;
    return names.length ? `<button class="place ${kind}" data-gone="${esc(id)}" data-kind="${kind}" title="${esc(says)}" aria-label="${esc(says)}">${ICONS[kind]}${PLACES[kind]}${names.length > 1 ? `<b>${names.length}</b>` : ""}</button>` : `<span></span>`; };
  return live(copies).length ? `<div class="places">${pill("buyer")}${pill("route")}</div>` : `<span class="muted">Not sent</span>`;
}

/** Opens the panel from a pill. `find(id)` gives the name and copies behind it. */
export function bindPlaces(el, find){
  $$("[data-gone]", el).forEach(b => { b.onkeydown = e => e.stopPropagation(); b.onclick = e => { e.stopPropagation(); const {name, copies} = find(b.dataset.gone); placesDrawer(name, copies, b.dataset.kind); }; });
}

function placesDrawer(name, copies, kind){
  const list = k => { const rows = live(copies).filter(p => p.audience.kind === k).sort((a, b) => a.audience_name.localeCompare(b.audience_name));
    return rows.length ? `<h3 class="sec-h">${PLACES[k]}</h3><div class="tbl-wrap" style="margin-bottom:20px"><table><tbody>${rows.map(p => `<tr class="click" data-p="${esc(p.proposal_id)}" tabindex="0"><td><span class="t">${esc(p.audience_name)}</span><span class="s">${esc(p.proposal_id)}</span></td><td class="num">${p.changed ? `<span class="behind">Changed since</span> ` : ""}${badge(p.stage)}</td></tr>`).join("")}</tbody></table></div>` : ""; };
  const d = drawer({title: "Sent to", sub: esc(name), body: [kind, kind === "route" ? "buyer" : "route"].map(list).join("")});
  bindRows(d, "p", "proposal", closeDrawer);
}

/** Makes each row with data-<key> open its page. */
export function bindRows(el, key, page, first = () => {}){
  $$(`tr[data-${key}]`, el).forEach(r => { r.onclick = () => { first(); location.hash = `${page}/${encodeURIComponent(r.dataset[key])}`; }; r.onkeydown = e => e.key === "Enter" && e.target === r && r.click(); });
}
