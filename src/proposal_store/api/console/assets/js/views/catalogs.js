/** Catalogs: the lists of audiences, sites and formats buyers pick from, where each came from, and what one buyer sees of it. */

import { act, api } from "../api.js";
import { route } from "../app.js";
import { CSV_COLUMNS, parseEntries } from "../catalog-file.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { toast } from "../components/toast.js";
import { $, $$, delta, esc, fmtDate, fmtNum, nice, taxonomy, tile } from "../util.js";

let reader = "", find = "";
const path = catalog => `/admin/v1/catalog/${catalog.split("/").map(encodeURIComponent).join("/")}`;
/** A catalog's name without its path or dashes. */
export const short = catalog => nice(catalog.split("/").pop().replace(/-/g, " ")).replace(/^tv\b/, "TV").replace(/^./, c => c.toUpperCase());

export async function viewCatalogs(main, id){
  const [{collections}, {buyers}, {routes}, systems] = await Promise.all([api("/admin/v1/catalog"), api("/admin/v1/buyers"), api("/admin/v1/routes"), api("/admin/v1/connections")]);
  const head = collections.find(c => c.catalog === id) || collections[0];
  const names = {...Object.fromEntries(routes.map(r => [r.route_id, r.name])), ...Object.fromEntries(buyers.map(b => [b.buyer_id, b.name]))};
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Catalogs</h2>
    <div class="toolbar"><button class="btn btn-brand" id="newCat">+ New catalog</button></div>
    ${head ? `<div class="cats"><nav class="catlist" aria-label="Catalogs">${collections.map(c => `<a href="#catalogs/${encodeURIComponent(c.catalog)}"${c === head ? ' aria-current="true"' : ""}><b>${esc(short(c.catalog))}</b><small>${c.origin ? esc(c.origin) : "Source not recorded"}</small></a>`).join("")}</nav>
      <section class="sbox"><header><h3>${esc(short(head.catalog))}</h3><button class="btn btn-ghost btn-sm" id="nextCat">Replace entries</button></header>
        <div class="sg grid2"><div class="fld"><label for="cFrom">Comes from</label><input id="cFrom" list="cSystems" maxlength="120" value="${esc(head.origin || "")}" placeholder="Not recorded"><datalist id="cSystems">${[...new Set([...systems.connections.map(c => c.name), systems.fallback.label, ...collections.map(c => c.origin).filter(Boolean)])].map(n => `<option value="${esc(n)}">`).join("")}</datalist></div>
          <div class="fld"><label for="cAs">See it as</label><select id="cAs"><option value="">You</option><optgroup label="Buyers">${buyers.map(b => `<option value="${esc(b.buyer_id)}">${esc(b.name)}</option>`).join("")}</optgroup><optgroup label="Marketplaces">${routes.map(r => `<option value="${esc(r.route_id)}">${esc(r.name)}</option>`).join("")}</optgroup></select></div></div>
        <div class="sg" style="padding:0"><div id="cOut"></div></div>
        <div class="sg"><h4>Used by</h4>${head.used_by.map(u => `<a class="lnk" href="#line/${encodeURIComponent(u.line_item_id)}">${tile(u.channel)}<b>${esc(u.name)}</b>${u.version !== head.version ? `<span class="note">on version ${u.version}</span>` : ""}</a>`).join("") || `<p class="note">No line item yet. Choose it from a line item's dropdowns.</p>`}
          <p class="note" style="margin-top:8px"><span class="mono">${esc(head.catalog)}</span> · version ${head.version}, ${fmtDate(head.created_at)}</p></div></section></div>`
      : `<div class="empty"><b>No catalogs yet</b>Add a list of audiences, sites or formats from a CSV or JSON file.</div>`}</div>`;
  $("#newCat").onclick = () => fileDrawer(null, null, systems.connections);
  if (!head) return;
  let last = 0;
  const load = async () => {
    const mine = ++last, q = new URLSearchParams({limit: 100});
    if (reader) q.set("reader", reader);
    if (find) q.set("q", find);
    const r = await api(`${path(head.catalog)}?${q}`);
    if (mine !== last || !$("#cOut")) return;
    const about = e => [e.provenance && nice(e.provenance), e.addressable_scale && `reach ${fmtNum(e.addressable_scale)}`, ...(e.ids || []).map(i => i.value), ...[e.taxonomy_ref, ...(e.content_categories || [])].filter(Boolean).map(taxonomy)].filter(Boolean).join(" · ");
    $("#cOut").innerHTML = `${head.count > 10 ? `<div class="fld" style="padding:12px 18px"><input type="search" id="cFind" value="${esc(find)}" placeholder="Find an entry" aria-label="Find an entry"></div>` : ""}
      ${r.entries.length ? `<div class="flat"><table><thead><tr><th>Entry</th>${reader ? "" : "<th>Who sees it</th>"}<th class="num">Adds</th></tr></thead><tbody>${r.entries.map(e => `<tr><td><span class="t">${esc(e.name || e.id)}</span><span class="note">${esc(about(e))}</span></td>${reader ? "" : `<td>${e.buyers?.length ? esc(e.buyers.map(b => names[b] || b).join(", ")) : `<span class="muted">Everyone</span>`}</td>`}<td class="num">${r.pricing[e.id] ? esc(delta(r.pricing[e.id])) : "—"}</td></tr>`).join("")}</tbody></table></div>` : `<p class="note" style="padding:14px 18px">${reader ? `${esc(names[reader] || "This buyer")} sees nothing here.` : "Nothing matches."}</p>`}
      <p class="note" style="padding:10px 18px">${r.matches > r.entries.length ? `First ${r.entries.length} of ${fmtNum(r.matches)}` : `${fmtNum(r.matches)} ${r.matches === 1 ? "entry" : "entries"}`}${reader && r.matches < head.count && !find ? ` of ${fmtNum(head.count)}` : ""} · <a href="#ratecard">Prices are on the rate card</a></p>`;
    if ($("#cFind")) $("#cFind").oninput = async e => { find = e.target.value.trim(); const at = e.target.selectionStart; await load(); $("#cFind")?.focus(); $("#cFind")?.setSelectionRange(at, at); };
  };
  find = "";
  if (!names[reader]) reader = "";
  $("#cAs").value = reader;
  $("#cAs").onchange = e => { reader = e.target.value; load(); };
  $("#cFrom").onchange = async e => { await act(() => api(`${path(head.catalog)}/origin`, {method: "PUT", body: {origin: e.target.value.trim() || null}}), "Saved"); route(); };
  $("#nextCat").onclick = async e => { e.target.disabled = true; try { fileDrawer(head, await act(() => whole(head)), systems.connections); } finally { e.target.disabled = false; } };
  await load();
}

/** Every entry of a catalog, page by page. */
async function whole(head){
  const entries = [];
  for (let more = true; more;) {
    const r = await api(`${path(head.catalog)}?limit=200&offset=${entries.length}`);
    entries.push(...r.entries); more = r.entries.length > 0 && entries.length < r.matches;
  }
  return entries;
}

/** Adds a catalog, or replaces what is in one. The entries that stay keep the prices they have on the rate card. */
function fileDrawer(head = null, start = null, systems = []){
  let file = "", found = null;
  const readable = systems.filter(s => s.audiences);
  const d = drawer({wide: true, title: head ? `Replace ${short(head.catalog)}` : "New catalog", sub: head ? "Line items that use it move to the new list. Proposals already sent keep the old one." : "",
    body: `<form id="kf" style="display:grid;gap:12px">
      ${head ? "" : `<div class="fld"><label for="kn">Name (no spaces)</label><input id="kn" placeholder="sports-fans" pattern="[^\\/@\\s]+" required></div>`}
      ${readable.length ? `<div class="fld"><label for="kSys">Take them from</label><select id="kSys"><option value="">A file</option>${readable.map(s => `<option value="${esc(s.connection_id)}">Audiences in ${esc(s.name)}</option>`).join("")}</select></div>` : ""}
      <div id="kPick" hidden></div>
      <div id="kFile" style="display:grid;gap:12px"><div class="fld"><label for="kfile">CSV or JSON file</label><input id="kfile" type="file" accept=".csv,.json,text/csv,application/json"></div>
      <div class="fld"><label for="kt">Or paste the entries</label><textarea id="kt" class="mono" style="min-height:240px" spellcheck="false" placeholder="id,name,provenance,addressable_scale&#10;hs:auto,Auto intenders,first_party,4200000"></textarea></div>
      <div class="fld"><label for="ko">Comes from</label><input id="ko" maxlength="120" value="${esc(head?.origin || "")}" placeholder="The system or file it came from"></div>
      <details class="more"><summary>Columns</summary><p class="note" style="margin-top:6px">${CSV_COLUMNS.map(c => `<span class="mono">${c}</span>`).join(", ")}. Only id and name are required. In <span class="mono">buyers</span>, list who may see an entry, separated by semicolons; leave it empty for everyone.</p></details></div>
      <p class="err" id="kErr" role="alert"></p></form>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" form="kf" type="submit" id="kGo">${head ? "Replace" : "Add catalog"}</button>`});
  if (start) $("#kt").value = JSON.stringify(start, null, 2);
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#kfile").onchange = async e => { const f = e.target.files[0]; if (!f) return; $("#kt").value = await f.text(); $("#kErr").textContent = ""; if (!$("#ko").value || $("#ko").value === file) $("#ko").value = f.name; file = f.name; };
  const picked = new Set((start || []).map(e => e.id));
  if ($("#kSys")) $("#kSys").onchange = async e => {
    const id = e.target.value; found = null; $("#kErr").textContent = ""; $("#kFile").hidden = !!id; $("#kFile").style.display = id ? "none" : "grid"; $("#kPick").hidden = !id;
    if (!id) return;
    $("#kPick").innerHTML = `<p class="note">Reading…</p>`;
    try { const r = await api(`/admin/v1/connections/${encodeURIComponent(id)}/audiences`); if ($("#kSys")?.value !== id) return; found = r.entries; $("#ko").value = r.origin; }
    catch (err) { if ($("#kSys")?.value === id) { $("#kPick").innerHTML = ""; $("#kErr").textContent = err.message; } return; }
    const draw = () => { const q = $("#kFind")?.value.trim().toLowerCase() || "", hits = found.filter(x => x.name.toLowerCase().includes(q));
      $("#kList").innerHTML = hits.slice(0, 200).map(x => `<label class="pick"><input type="checkbox" value="${esc(x.id)}"${picked.has(x.id) ? " checked" : ""}><span class="grow"><b>${esc(x.name)}</b>${x.addressable_scale ? `<small>reach ${fmtNum(x.addressable_scale)}</small>` : ""}</span></label>`).join("") + (hits.length > 200 ? `<p class="note">First 200 of ${fmtNum(hits.length)}. Search to see the rest.</p>` : hits.length ? "" : `<p class="note">${found.length ? "Nothing matches." : "It has no active audiences of yours."}</p>`);
      $$("#kList input").forEach(i => i.onchange = () => { i.checked ? picked.add(i.value) : picked.delete(i.value); }); };
    $("#kPick").innerHTML = `${found.length > 10 ? `<div class="fld"><input type="search" id="kFind" placeholder="Find an audience" aria-label="Find an audience"></div>` : ""}<div id="kList" style="display:grid;gap:8px;margin-top:8px"></div>`;
    if ($("#kFind")) $("#kFind").oninput = draw;
    draw();
  };
  /** The audiences ticked, keeping what the seller set on the ones already in the catalog. */
  const taken = () => { const old = Object.fromEntries((start || []).map(e => [e.id, e])), entries = found.filter(x => picked.has(x.id)).map(x => ({...old[x.id], ...x}));
    if (!entries.length) throw new Error("Choose at least one audience."); return {entries}; };
  $("#kf").onsubmit = async e => {
    e.preventDefault(); $("#kErr").textContent = ""; $("#kGo").disabled = true;
    try {
      const made = await api("/admin/v1/catalog/collections", {method: "POST", body: {collection: head ? head.catalog : $("#kn").value.trim(), ...($("#kSys")?.value ? found ? taken() : (() => { throw new Error("The audiences are not read yet."); })() : parseEntries($("#kt").value)), origin: $("#ko").value.trim() || null, move_lines: !!head}});
      toast(`${short(made.catalog)} has ${fmtNum(made.count)} entries`); closeDrawer();
      const to = "#catalogs/" + encodeURIComponent(made.catalog); if (location.hash === to) route(); else location.hash = to;
    } catch (err) { $("#kErr").textContent = err.message; $("#kGo").disabled = false; }
  };
}
