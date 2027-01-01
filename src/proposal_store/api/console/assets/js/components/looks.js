/** Who saw which price: on a proposal, a buyer and a marketplace. */

import { KEY } from "../api.js";
import { costMethod, esc, fmtDate, fmtMoney, fmtTime } from "../util.js";

/** The looks for one of `proposal_id`, `buyer_id` or `route_id`, newest first. None from a store that keeps no record. */
export const looks = async where => fetch(`/admin/v1/price-looks?${new URLSearchParams(where)}`, {headers: {authorization: "Bearer " + KEY}}).then(async r => r.ok ? (await r.json()).looks : []);

const rate = p => (p.agreed_rate ?? p.gross_rate) === 0 ? "Included" : `${fmtMoney(p.agreed_rate ?? p.gross_rate, p.currency)} ${esc(costMethod(p.cost_method))}`;
const saw = l => l.prices.map(x => `<div>${l.prices.length > 1 ? `${esc(x.name)} · ` : ""}${x.pricing.map(rate).join(", ")}${x.rates === "list" ? ` <span class="muted">list price</span>` : ""}</div>`).join("");

const whose = l => l.prices.some(x => x.rates === "client") ? "Own price" : "List price";

/** What the buyer said it was planning, to see a price that was held back. */
const plan = l => l.plan ? `<span class="s plain">${fmtMoney(l.plan.budget, l.plan.currency)}, ${fmtDate(l.plan.flight_start)} – ${fmtDate(l.plan.flight_end)}</span>` : "";

/** `by`: what the first column names, "client", "buyer" or "proposal". `short`: whose price it was, and not each rate. */
export function looksTable(found, by, short = false){
  const who = l => by === "proposal" ? `<a href="#proposal/${esc(l.proposal_id)}">${esc(l.name)}</a><span class="s plain">${esc(l.client.name)}</span>`
    : by === "buyer" ? `${esc(l.buyer_name)}<span class="s plain">${esc(l.client.name)}</span>` : esc(l.client.name);
  return `<div class="tbl-wrap"><table><thead><tr><th>${{proposal: "Proposal", buyer: "Buyer", client: "Client"}[by]}</th><th>Price</th><th>Last look</th><th class="num">Looks</th></tr></thead><tbody>
    ${found.map(l => `<tr><td>${who(l)}${plan(l)}</td><td>${short ? whose(l) : saw(l)}</td><td title="First ${fmtTime(l.first_at)}">${fmtTime(l.last_at)}</td><td class="num">${l.times}</td></tr>`).join("")}</tbody></table></div>`;
}
