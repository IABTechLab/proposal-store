/** What a partner gets off the rate card, and what that makes it pay. */

import { $, $$, esc, fmtMoney, pr } from "../util.js";

export const pct = (attrs, value, usual, label) => `<span class="pct"><input type="number" min="0" max="99" step="any" ${attrs} value="${value || ""}" placeholder="${usual}" aria-label="${esc(label)}">% off</span>`;
export const percent = el => Math.min(99, Math.max(0, +el.value || 0));

/** A line item's rate at this discount, as the store works it out when a proposal is sent. `held`: at the floor. */
export function pays(li, off){
  const {gross_rate: list, min_rate: floor} = pr(li), less = list * (1 - off / 100), held = off > 0 && floor != null && less <= floor;
  const rate = held ? floor : less;
  return {list, held, rate: rate >= 1 ? Math.round((rate + 1e-9) * 100) / 100 : Math.round(rate * 1e4) / 1e4};
}

/** The Discount and Pays rows of a partner's page. `clients`: [id, name]; `own`: the clients with their own discount. */
export function discountRows(row, {off, clients = [], own = {}, lines}){
  return row("Discount", `<table class="disc"><tbody><tr><td>${clients.length ? "All clients" : "Every line item"}</td><td>${pct(`id="dAll"`, off, 0, "Discount")}</td></tr>
      ${clients.map(([id, name]) => `<tr><td>${esc(name)}</td><td><span class="pct"><input type="number" min="0" max="99" step="any" data-off="${esc(id)}" value="${own[id] ?? ""}" placeholder="${off}" aria-label="Discount for ${esc(name)}">% off</span></td></tr>`).join("")}</tbody></table>`)
    + (lines.length ? row("Pays", `${clients.length ? `<select id="dWho" aria-label="Client"><option value="">Any client</option>${clients.map(([id, name]) => `<option value="${esc(id)}">${esc(name)}</option>`).join("")}</select>` : ""}<table class="pay"><tbody id="dPay"></tbody></table>`) : "");
}

/** Keeps those rows up to date as they are typed in. Returns how to read them. */
export function bindDiscount(d, lines){
  const all = $("#dAll", d), each = $$("[data-off]", d), who = $("#dWho", d);
  const draw = () => {
    if (!lines.length) return;
    const one = each.find(e => e.dataset.off === who?.value), off = percent(one && one.value !== "" ? one : all);
    $("#dPay", d).innerHTML = lines.map(li => { const p = pays(li, off), money = n => fmtMoney(n, pr(li).currency);
      return `<tr><td>${esc(li.name)}</td><td class="num">${p.held ? `<span class="note">Floor</span> ` : ""}${p.rate < p.list ? `<s>${money(p.list)}</s> ` : ""}${p.list ? money(p.rate) : "Included"}</td></tr>`; }).join("");
  };
  all.oninput = () => { each.forEach(e => { e.placeholder = percent(all); }); draw(); };
  each.forEach(e => e.oninput = () => { who.value = e.dataset.off; draw(); });
  if (who) who.onchange = draw;
  draw();
  return {off: () => percent(all), own: () => Object.fromEntries(each.filter(e => e.value !== "").map(e => [e.dataset.off, percent(e)]))};
}
