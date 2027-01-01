/** The side drawer every form and detail opens in; Escape closes it. */

import { $, esc } from "../util.js";

export function drawer({title, sub = "", body, foot = "", wide = false}){
  closeDrawer();
  const scrim = document.createElement("div"); scrim.className = "scrim"; scrim.id = "scrim";
  const d = document.createElement("aside"); d.className = wide ? "drawer wide" : "drawer"; d.id = "drawer"; d.setAttribute("role","dialog"); d.setAttribute("aria-modal","true"); d.setAttribute("aria-label", title);
  d.innerHTML = `<header><div class="grow"><h3>${esc(title)}</h3>${sub ? `<p>${sub}</p>` : ""}</div><button class="icon-btn" data-close aria-label="Close">✕</button></header><div class="body">${body}</div>${foot ? `<footer>${foot}</footer>` : ""}`;
  scrim.onclick = closeDrawer; $("[data-close]", d).onclick = closeDrawer;
  document.body.append(scrim, d);
  setTimeout(() => $("input,select,textarea,button:not([data-close])", d)?.focus(), 30);
  return d;
}

export function closeDrawer(){ $("#drawer")?.remove(); $("#scrim")?.remove(); }

document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
