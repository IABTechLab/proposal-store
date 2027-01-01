/** The dropdown menus built on <details class="fmenu">. A click elsewhere or Escape closes them. */

import { $, $$, CHANNEL_NAMES, esc } from "../util.js";

document.addEventListener("click", e => { if (e.target.isConnected) $$(".fmenu[open]").forEach(m => { if (!m.contains(e.target)) m.open = false; }); });
document.addEventListener("keydown", e => { const m = $(".fmenu[open]"); if (m && e.key === "Escape") { m.open = false; $("summary", m).focus(); } });

/** The Filter button. `show` is [[id, label, count]] for the radio group and `at` the one that is on; the first is the
 *  usual one. `ticks` is [[legend, group, [[id, label]], Set of the ones that are on]]. Says beside it what is on. */
export function filterMenu({show = [], at = "", ticks = [], open = false}){
  const using = [...(show.length && at !== show[0][0] ? [show.find(s => s[0] === at)[1]] : []), ...ticks.flatMap(([, , all, on]) => all.filter(([v]) => on.has(v)).map(([, name]) => name))];
  return `${using.length ? `<span class="fnow">${esc(using.join(", "))} <button class="linkish" id="fClear">Clear</button></span>` : ""}
    <details class="fmenu"${open ? " open" : ""}><summary class="btn btn-ghost" id="fBtn">Filter${using.length ? `<span class="n">${using.length}</span>` : ""}</summary><div class="fpanel">
      ${show.length ? `<fieldset><legend>Show</legend>${show.map(([v, name, n]) => `<label><input type="radio" name="fShow" id="fs-${v}" data-show="${v}"${v === at ? " checked" : ""}>${esc(name)}${n == null ? "" : `<span class="n">${n}</span>`}</label>`).join("")}</fieldset>` : ""}
      ${ticks.filter(t => t[2].length > 1 || t[3].size).map(([legend, group, all, on]) => `<fieldset><legend>${esc(legend)}</legend>${all.map(([v, name]) => `<label><input type="checkbox" id="ft-${group}-${v}" data-tick="${group}" value="${esc(v)}"${on.has(v) ? " checked" : ""}>${esc(name)}</label>`).join("")}</fieldset>`).join("")}</div></details>`;
}

/** Wires the menu. `showing(id)` and `clear()` change what the view keeps; `again` draws it and gives focus back. */
export function bindFilter(el, {showing = () => {}, ticks = [], again}){
  const back = id => Promise.resolve(again()).then(() => $("#" + CSS.escape(id))?.focus());
  $$("[data-show]", el).forEach(b => b.onchange = () => { showing(b.dataset.show); back(b.id); });
  $$("[data-tick]", el).forEach(b => b.onchange = () => { const on = ticks.find(t => t[1] === b.dataset.tick)[3]; b.checked ? on.add(b.value) : on.delete(b.value); back(b.id); });
  if ($("#fClear", el)) $("#fClear", el).onclick = () => { ticks.forEach(t => t[3].clear()); showing(null); back("fBtn"); };
}

/** The channels some lines are in, as a tick list. */
export const channelTicks = (lines, on) => ["Channels", "ch", Object.entries(CHANNEL_NAMES).filter(([c]) => c !== "service" && lines.some(li => li.channel === c)), on];
