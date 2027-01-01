/** Catalog collections (spec §2.2): where a line's options come from, and a drawer that searches one. */

import { api } from "../api.js";
import { drawer } from "./drawer.js";
import { $, $$, delta, esc, fmtNum, fmtTime, nice, taxonomy } from "../util.js";

const PAGE = 50;

/** "harborstreet-media/audiences · v2 · 10 entries", opening the collection. */
export const catalogLink = a => `<button class="topic cat" data-catalog="${esc(a.catalog)}" data-version="${a.version}" title="Search this collection">${esc(a.catalog)} <span class="muted">· v${a.version}${a.count != null ? ` · ${fmtNum(a.count)} entries` : ""}</span></button>`;

export function bindCatalog(el){
  $$("[data-catalog]", el).forEach(b => b.onclick = () => catalogDrawer(b.dataset.catalog, b.dataset.version));
}

export function entryRow(e, price){
  const about = [e.provenance && nice(e.provenance), e.addressable_scale && `reach ${fmtNum(e.addressable_scale)}`, ...(e.ids || []).map(i => `${i.type} ${i.value}`), ...[e.taxonomy_ref, ...(e.content_categories || [])].filter(Boolean).map(taxonomy)].filter(Boolean);
  return `<tr><td><span class="t">${esc(e.name || e.id)}</span><span class="s mono">${esc(e.id)}</span></td><td class="note">${about.map(esc).join(" · ")}</td><td>${e.buyers?.length ? e.buyers.map(b => `<span class="topic">${esc(b)}</span>`).join(" ") : `<span class="muted">Every buyer</span>`}</td><td class="num">${price ? esc(delta(price)) : "—"}${Object.entries(e.buyer_pricing || {}).map(([b, p]) => `<div class="note">${esc(b)}: ${esc(delta(p))}</div>`).join("")}</td></tr>`;
}

export async function catalogDrawer(catalog, version){
  const path = `/admin/v1/catalog/${catalog.split("/").map(encodeURIComponent).join("/")}`;
  const d = drawer({wide: true, title: catalog, sub: `Version ${esc(version)}. A version never changes once published, so every proposal that names it offers these entries.`,
    body: `<div class="grid2"><div class="fld"><label for="cq">Search by name or id</label><input id="cq" autocomplete="off"></div><div class="fld"><label for="cp">Source of the data</label><select id="cp"><option value="">Any</option>${["first_party", "modeled", "third_party", "panel"].map(p => `<option value="${p}">${nice(p)}</option>`).join("")}</select></div></div><div id="cOut" style="margin-top:14px"></div>`});
  let last = 0;
  const load = async () => {
    const mine = ++last, q = new URLSearchParams({version, limit: PAGE});
    if ($("#cq", d).value.trim()) q.set("q", $("#cq", d).value.trim());
    if ($("#cp", d).value) q.set("provenance", $("#cp", d).value);
    let r;
    try { r = await api(`${path}?${q}`); } catch (e) { $("#cOut", d).innerHTML = `<p class="err">${esc(e.message)}</p>`; return; }
    if (mine !== last) return;
    const used = r.used_by.filter(u => u.version === r.version), newest = Math.max(...r.versions);
    $("#cOut", d).innerHTML = `<p class="note" style="margin-bottom:10px">${r.matches > r.entries.length ? `First ${r.entries.length} of ${fmtNum(r.matches)}` : fmtNum(r.matches)}${r.matches !== r.count ? ` matching, ${fmtNum(r.count)} in all` : " entries"} · published ${fmtTime(r.created_at)}${newest > r.version ? ` · version ${newest} is the newest` : ""}</p>
      ${r.entries.length ? `<div class="tbl-wrap"><table><thead><tr><th>Entry</th><th>About</th><th>Who sees it</th><th class="num">Adds to the rate</th></tr></thead><tbody>${r.entries.map(e => entryRow(e, r.pricing[e.id])).join("")}</tbody></table></div>` : `<div class="empty">Nothing matches.</div>`}
      <h4 style="margin:18px 0 8px">Lines that use this version</h4>${used.length ? used.map(u => `<div class="note"><a href="#line/${encodeURIComponent(u.line_item_id)}">${esc(u.name)}</a> · ${esc(nice(u.field))}</div>`).join("") : `<p class="note">None yet.</p>`}`;
  };
  $("#cq", d).oninput = load; $("#cp", d).onchange = load;
  load();
}
