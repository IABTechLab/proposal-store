/** Settings, ads.txt: whether the public files back up what the store sells, and where. */

import { act, api } from "../api.js";
import { $, badge, esc } from "../util.js";

const SAYS = {yes: ["ok", "Yes"], no: ["rejected", "No"], unknown: ["pending", "Check it"]};
const RIGHT = {owner: "You own it", direct: "You sell it directly", reseller: "You resell it"};

/** One answer, and why when it isn't yes. A file that leaves out a place the site isn't sold through is no problem. */
function cell(c, site = ""){
  if (c.sold === false && c.answer !== "yes") return `<span class="muted">Not sold here</span>`;
  if (c.why === "Apps aren't checked") return `<span class="muted">${esc(c.why)}</span>`;
  const [kind, label] = SAYS[c.answer];
  return `${badge(kind, label)}${c.why ? `<span class="s plain" style="white-space:normal;max-width:30ch">${esc(c.why.replace(`${site}/`, ""))}</span>` : ""}`;
}

export async function viewFiles(main, _, found = null){
  const f = found || await api("/admin/v1/seller-files"), {accounts, sites} = f;
  const where = a => a.kind === "marketplace" ? `#partners/${encodeURIComponent(a.id)}` : `#connections/${encodeURIComponent(a.id)}`;
  const held = accounts.filter(a => a.sid);
  main.innerHTML = `<div class="wrap page" style="display:grid;gap:20px"><h2 class="sr">ads.txt and sellers.json</h2>
    <div class="toolbar" style="margin:0"><button class="btn btn-ghost" id="fAgain"${f.waiting ? " disabled" : ""}>${f.waiting ? "Checking…" : "Check again"}</button></div>
    ${accounts.length ? `<div class="tbl-wrap"><table class="tpls"><thead><tr><th>You sell through</th><th>Your seller ID</th><th>In its sellers.json</th></tr></thead><tbody>${accounts.map(a => `<tr>
      <td><a class="t" href="${where(a)}">${esc(a.name)}</a><span class="s">${esc(a.asi || "")}</span></td><td>${a.sid ? `<span class="mono">${esc(a.sid)}</span>` : `<a href="${where(a)}">Add it</a>`}</td>
      <td>${a.sid ? cell(a.sellers_json) : `<span class="muted">—</span>`}</td></tr>`).join("")}</tbody></table></div>` : ""}
    ${sites.length ? `<div class="tbl-wrap"><table class="tpls"><thead><tr><th>Website</th><th>Yours to sell</th>${held.map(a => `<th>In its ads.txt: ${esc(a.name)}</th>`).join("")}</tr></thead><tbody>${sites.map(s => `<tr>
      <td><span class="t">${esc(s.name)}</span><span class="s">${esc(s.domain)}</span></td><td>${cell(s.owner, s.domain)}${s.owner.answer === "yes" ? `<span class="s plain">${RIGHT[s.relationship]}</span>` : ""}</td>
      ${s.accounts.filter((_, i) => accounts[i].sid).map(c => `<td>${cell(c, s.domain)}</td>`).join("")}</tr>`).join("")}</tbody></table></div>${sites.length >= f.most_sites ? `<p class="muted">Only the first ${f.most_sites} are checked.</p>` : ""}`
      : `<div class="empty"><b>No websites on sale</b>They come from your line items.</div>`}</div>`;
  const check = again => act(() => api(`/admin/v1/seller-files/check?again=${again}`, {method: "POST"}), again ? "Checked" : undefined);
  const show = r => { if (main.contains($("#fAgain", main)) && location.hash.startsWith("#files")) viewFiles(main, null, {...r, waiting: false}); };
  $("#fAgain", main).onclick = async e => { e.target.disabled = true; e.target.textContent = "Checking…"; try { show(await check(true)); } catch { show(f); } };
  if (f.waiting) check(false).then(show, () => show(f));
}
