/** Distribute, Partners: every buyer and marketplace the seller works with, in one table. */

import { act, api, KEY } from "../api.js";
import { refreshCounts } from "../app.js";
import { bindDiscount, discountRows, pct, percent } from "../components/discount.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { looks, looksTable } from "../components/looks.js";
import { bindFilter, filterMenu } from "../components/menu.js";
import { LEVELS, level } from "../components/passport.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, esc, fmtMoney, fmtTime, lastDay, results } from "../util.js";
import { addBuyerDrawer, linkDrawer, recheck, registryState } from "./registry.js";

export const KIND = {agency: "Agency", advertiser: "Brand", dsp: "DSP", agent: "Buying agent", marketplace: "Marketplace"};
let show = "all", types = new Set();

const optional = path => fetch(path, {headers: {authorization: "Bearer " + KEY}}).then(r => r.ok ? r.json() : null);
const saveBuyer = ({account, passports, prices_unlocked, ...buyer}, edits) => api(`/admin/v1/buyers/${encodeURIComponent(buyer.buyer_id)}`, {method: "PUT", body: {...buyer, ...edits}});
const saveRoute = (r, edits) => api(`/admin/v1/routes/${encodeURIComponent(r.route_id)}`, {method: "PUT", body: {...r, ...edits}});
const pick = (attrs, options, at) => `<select ${attrs}>${options.map(([v, name]) => `<option value="${esc(v)}"${v === at ? " selected" : ""}>${esc(name)}</option>`).join("")}</select>`;

/** Copies a buyer can still act on: what it sees. One that answers its own request is not picked here. */
const OUT = ["open", "negotiating", "approval", "failed"];
const isOut = p => OUT.includes(p.stage) && !p.request_id;
/** The clients a buyer buys for that a proposal can name. */
const clientsOf = b => b.advertisers.filter(a => b.advertiser_parties?.[a]);

/** Nobody has checked who this is: it shows no passport, and the seller hasn't found it in the registry. */
const unchecked = b => b.status === "pending" && !b.passports?.length && !b.registry;

/** What a partner sees, in a word or a count. */
function seesCell(p){
  if (["pending", "suspended", "off"].includes(p.access)) return `<span class="muted">—</span>`;
  if (p.buyer?.sees === "all") return "Everything";
  return p.out ? `${p.out} proposal${p.out === 1 ? "" : "s"}` : `<span class="muted">Nothing yet</span>`;
}

/** The strongest passport a buyer has shown, and the clients it holds for. */
function passportCell(b){
  if (unchecked(b)) return badge("pending", "Not checked");
  const {passports = []} = b;
  const best = Object.keys(LEVELS).find(l => passports.some(p => p.level === l));
  if (!best) return `<span class="muted">None yet</span>`;
  const same = passports.filter(p => p.level === best), clients = same.map(p => p.client).filter(Boolean);
  return `${level(same[0])}${best !== "own_brand" && clients.length ? `<span class="s plain">${esc(clients.length === 1 ? clients[0] : `${clients.length} clients`)}</span>` : ""}`;
}

/** Buyers and marketplaces as one kind of row. */
function partnersOf(buyers, routes, proposals){
  const sold = (kind, id) => results(proposals.filter(p => p.audience.kind === kind && p.audience.id === id));
  const out = (kind, id) => new Set(proposals.filter(p => p.audience.kind === kind && p.audience.id === id && OUT.includes(p.stage)).map(p => p.request_id ? p.proposal_id : p.template_id)).size;
  return [...buyers.map(b => ({id: b.buyer_id, kind: b.kind, name: b.name, detail: b.domain || "No domain", off: b.discount, differ: clientsOf(b).filter(c => (b.client_discounts[c] ?? b.discount) !== b.discount).length, buyer: b, sold: sold("buyer", b.buyer_id), out: out("buyer", b.buyer_id),
      access: b.status, choices: [...(b.status === "pending" ? [["pending", "Wants access"]] : []), ["active", "Allowed"], ["suspended", "Blocked"]]})),
    ...routes.map(r => ({id: r.route_id, kind: "marketplace", name: r.name, detail: "", test: !r.config.base_url, off: r.discount, route: r, sold: sold("route", r.route_id), out: out("route", r.route_id),
      access: r.active ? "on" : "off", choices: [["on", "On"], ["off", "Off"]]}))]
    .sort((a, b) => (b.access === "pending") - (a.access === "pending") || a.name.localeCompare(b.name));
}

export async function viewPartners(main, id){
  const [{buyers}, {routes, adapters, lists, passports}, {proposals}, reg, trust] = await Promise.all([api("/admin/v1/buyers"), api("/admin/v1/routes"), api("/admin/v1/proposals"), api("/admin/v1/registry"), optional("/admin/v1/creatives/rules")]);
  const all = partnersOf(buyers, routes, proposals), waiting = all.filter(p => p.access === "pending").length;
  const ticks = [["Type", "type", Object.entries(KIND).filter(([k]) => all.some(p => p.kind === k)), types]];
  const rows = all.filter(p => (show === "all" || p.access === "pending") && (!types.size || types.has(p.kind)));
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Partners</h2>
    <div class="toolbar">${all.length ? filterMenu({show: waiting || show !== "all" ? [["all", "Everyone", all.length], ["pending", "Wants access", waiting]] : [], at: show, ticks, open: $(".fmenu", main)?.open}) : ""}
      <details class="fmenu" id="newP"><summary class="btn btn-brand">+ New</summary><div class="fpanel"><fieldset><a href="#discover">Find a company</a></fieldset><fieldset><legend>Add by hand</legend><button id="newBuyer">Buyer</button><button id="newMarket">Marketplace</button></fieldset></div></details></div>
    ${rows.length ? `<div class="tbl-wrap conns"><table class="tpls partners"><thead><tr><th>Partner</th><th>Type</th><th>Passport</th><th>Access</th><th>Sees</th><th>Discount</th><th class="num">Booked</th></tr></thead><tbody>${rows.map(p => `<tr class="click" data-row="${esc(p.id)}" tabindex="0">
      <td><span class="t">${esc(p.name)}</span>${p.detail ? `<span class="s">${esc(p.detail)}</span>` : ""}</td><td>${KIND[p.kind] || esc(p.kind)}${p.test ? `<span class="s plain">Test version</span>` : ""}</td><td>${p.buyer ? passportCell(p.buyer) : ""}</td>
      <td>${pick(`id="pa-${esc(p.id)}" data-access="${esc(p.id)}" aria-label="Access for ${esc(p.name)}"${p.access === "pending" ? ` class="waits"` : ""}`, p.choices, p.access)}</td>
      <td>${seesCell(p)}</td><td>${pct(`id="pt-${esc(p.id)}" data-pct="${esc(p.id)}"`, p.off, 0, `Discount for ${p.name}`)}${p.differ ? `<span class="s plain">${p.differ} client${p.differ === 1 ? " differs" : "s differ"}</span>` : ""}</td>
      <td class="num">${p.sold.value ? fmtMoney(p.sold.value) : `<span class="muted">—</span>`}</td></tr>`).join("")}</tbody></table></div>`
      : all.length ? `<div class="empty"><b>Nothing matches</b>Change the filter to see more.</div>` : `<div class="empty"><b>No partners yet</b><a href="#discover">Find buyers and marketplaces</a></div>`}</div>`;

  const again = async () => { const focus = document.activeElement?.id; refreshCounts(); await viewPartners(main); if (focus) document.getElementById(focus)?.focus(); };
  const change = async (job, said) => { let r = null; try { r = await act(job, said); } catch { /* act said why */ } await again(); return r; };
  const get = x => all.find(p => p.id === x);
  const open = p => p.buyer ? buyerDrawer(p.buyer, proposals, reg, trust, again) : marketDrawer(p.route, again, [], [], lists ? proposals : null, passports);

  bindFilter(main, {showing: v => { show = v || "all"; }, ticks, again: () => viewPartners(main)});
  $$("[data-access]", main).forEach(el => el.onchange = async () => {
    const p = get(el.dataset.access), to = el.value;
    if (p.route) return change(() => saveRoute(p.route, {active: to === "on"}), "Saved");
    if (p.access === "pending" && to === "active") { el.value = "pending"; return open(p); }  // you choose what it sees first
    return change(() => saveBuyer(p.buyer, {status: to}), "Saved");
  });
  $$("[data-pct]", main).forEach(el => el.onchange = () => { const p = get(el.dataset.pct), edit = {discount: percent(el)};
    change(() => p.buyer ? saveBuyer(p.buyer, edit) : saveRoute(p.route, edit), "Saved"); });
  $$("[data-row]", main).forEach(tr => {
    tr.onclick = e => { if (!e.target.closest("select,.pct")) open(get(tr.dataset.row)); };
    tr.onkeydown = e => { if (e.key === "Enter" && e.target === tr) open(get(tr.dataset.row)); };  // returning false would stop typing in the row
  });
  $("#newBuyer").onclick = () => { $("#newP").open = false; addBuyerDrawer(again); };
  $("#newMarket").onclick = () => { $("#newP").open = false; marketDrawer(null, again, adapters, routes); };
  if (id && get(id)) open(get(id));
}

/** A new key, shown the one time it can be. */
function showKey(who, key){
  const d = drawer({title: "New key", sub: `For ${esc(who)}. Shown once, so copy it now.`, body: `<pre class="json">${esc(key)}</pre><button class="btn btn-ghost" id="copyKey">Copy</button>`});
  $("#copyKey", d).onclick = () => { navigator.clipboard?.writeText(key); toast("Copied"); };
}

/** The button in a marketplace's drawer that makes it another key. */
function bindKey(d, subject, name){
  $("[data-key]", d).onclick = async () => { const r = await act(() => api("/admin/v1/keys", {method: "POST", body: {kind: "route", subject, label: "console"}})).catch(() => null); if (r) showKey(name, r.api_key); };
}

const row = (name, body, id = "") => `<div class="prow">${id ? `<label for="${id}">${name}</label>` : `<b>${name}</b>`}<div>${body}</div></div>`;

/** The proposals on sale, and any a partner still has a copy of. */
function pickable(templates, mine){
  const today = new Date().toISOString().slice(0, 10);
  return templates.filter(t => lastDay(t.offer_window.end) >= today || mine.some(p => p.template_id === t.template_id)).sort((x, y) => x.name.localeCompare(y.name));
}

/** Why a copy can't be taken back now. */
function working(copies){
  const p = copies.find(p => p.stage !== "open" || (p.holds || []).some(h => h.state === "held"));
  return p ? (p.stage === "open" ? "On hold" : {negotiating: "Negotiating", approval: "Being booked", failed: "Booking failed"}[p.stage]) : "";
}

const pickBox = listed => `${listed.length > 8 ? `<input id="af-find" type="search" placeholder="Find" aria-label="Find a proposal">` : ""}<div id="aList"></div>`;

/** The tick list in a partner's page. `copies(id)` are the ones it has now and `on` the ids ticked. With
    `again`, a copy that has changed since can be listed again, and its id goes there. */
function drawPicks(d, {listed, copies, on, again}){
  const box = $("#af-find", d), find = (box?.value || "").trim().toLowerCase(), was = id => copies(id).length > 0;
  $("#aList", d).innerHTML = listed.filter(t => t.name.toLowerCase().includes(find)).sort((x, y) => was(y.template_id) - was(x.template_id)).map(t => {
    const id = t.template_id, why = working(copies(id)) || (!was(id) && t.line_items.some(li => li.remaining_units === 0) ? "Sold out" : "");
    const stale = again && !why && on.has(id) && copies(id).some(p => p.changed);
    return `<label class="check"><input type="checkbox" value="${esc(id)}" ${on.has(id) ? "checked" : ""} ${why ? "disabled" : ""}><span>${esc(t.name)}</span>${why ? `<span class="note">${why}</span>` : ""}${stale ? `<button type="button" class="btn btn-ghost btn-sm" data-again="${esc(id)}" aria-pressed="${again.has(id)}">${again.has(id) ? "Will update" : "Update"}</button>` : ""}</label>`; }).join("") || `<span class="muted">${find ? "Nothing matches" : "Nothing on sale"}</span>`;
  const redraw = () => drawPicks(d, {listed, copies, on, again});
  $$("input", $("#aList", d)).forEach(i => i.onchange = () => { if (i.checked) on.add(i.value); else { on.delete(i.value); again?.delete(i.value); } if (again) redraw(); });
  $$("[data-again]", d).forEach(x => x.onclick = () => { const id = x.dataset.again; again.has(id) ? again.delete(id) : again.add(id); redraw(); });
  if (box) { box.oninput = redraw; box.onkeydown = e => e.key === "Enter" && e.preventDefault(); }
}

const sayProblems = problems => problems.length && toast(problems.map(p => `${p.name}: ${p.why}`).join(". "), true);

/** One buyer: who it is, what it sees, its rates, whether it can ask, and what a direct booking is checked
    against. For one that wants access, it ends in Allow or Block. */
async function buyerDrawer(b, proposals, reg, trust, done){
  const [{templates}, {line_items: lines}, saw] = await Promise.all([api("/admin/v1/templates"), api("/admin/v1/line-items"), looks({buyer_id: b.buyer_id})]);
  const a = b.account || {msa_signed: false, credit_limit: null, credit_used: 0, payment_terms: ""}, r = b.registry;
  const waits = b.status === "pending", trusted = !!trust?.trusted_buyers.includes(b.buyer_id);
  const clients = clientsOf(b), named = c => b.advertiser_parties?.[c]?.legal_name || c;
  const shown = (b.passports || []).map(p => `<div class="row">${level(p)}<span>${esc(p.client || "No client")}</span><span class="note">${fmtTime(p.at)}</span></div>`).join("");

  // Per client: the copies out now, and the proposals ticked for it.
  const mine = proposals.filter(p => p.audience.kind === "buyer" && p.audience.id === b.buyer_id && isOut(p));
  const copies = (c, id) => mine.filter(p => p.template_id === id && [c || null, null].includes(p.advertiser ?? null));
  const listed = pickable(templates, mine);
  // Sent before the client was on record, so nobody can accept it: saving sends one that names the client.
  const unnamed = (c, id) => c && b.kind !== "advertiser" && copies(c, id).every(p => !p.advertiser);
  const seen = c => new Set(listed.filter(t => copies(c, t.template_id).length).map(t => t.template_id));
  const ticks = new Map((clients.length ? clients : [""]).map(c => [c, seen(c)]));

  const d = drawer({title: b.name, sub: esc([KIND[b.kind] || b.kind, b.domain].filter(Boolean).join(" · ")),
    body: `<form id="af" class="prows">
      ${b.domain ? "" : row("Domain", `<input id="ad" name="domain" placeholder="agency.example"><small class="note">Needed before it can see a proposal</small>`, "ad")}
      ${row("Passport", shown || (unchecked(b) ? badge("pending", "Not checked") : `<span class="muted">None yet</span>`))}
      ${clients.length || !b.advertisers.length ? "" : row("Buys for", b.advertisers.map(esc).join(", "))}
      ${discountRows(row, {off: b.discount, clients: clients.map(c => [c, named(c)]), own: b.client_discounts, lines})}
      ${b.can_ask === undefined ? "" : row("Requests", pick(`id="aq" name="ask"`, [["yes", "Can ask"], ["no", "Can't ask"]], b.can_ask ? "yes" : "no"), "aq")}
      ${b.price_limit === undefined ? "" : row("Price unlocks", `<input id="au" name="unlocks" type="number" min="0" step="1" required value="${b.price_limit}"><small class="note">In 30 days. ${b.prices_unlocked ?? 0} of ${b.price_limit} used</small>`, "au")}
      ${b.sees === undefined ? "" : row("Sees", `${pick(`id="as" name="sees"`, [["picked", "Proposals I pick"], ["all", "Everything on sale"]], b.sees)}
        <div id="aPick">${clients.length > 1 ? `<select id="ac" aria-label="Client">${clients.map(c => `<option value="${esc(c)}">For ${esc(named(c))}</option>`).join("")}</select>` : ""}${pickBox(listed)}</div>
        <small class="note" id="aAll">New ones go out as you save them</small>`, "as")}
      ${row("To book", `<label class="check"><input type="checkbox" name="msa" ${a.msa_signed ? "checked" : ""}>Contract signed</label>
        <div class="grid2"><div class="fld"><label for="al">Credit limit (USD)</label><input id="al" name="limit" type="number" min="0" step="1" value="${a.credit_limit ?? ""}" placeholder="No limit"></div><div class="fld"><label for="at">Payment terms</label><input id="at" name="terms" value="${esc(a.payment_terms || "")}"></div></div>
        ${a.credit_used ? `<small class="note">${fmtMoney(a.credit_used)} used</small>` : ""}${clients.length || b.kind === "advertiser" ? "" : `<small class="note">No client on record, so it can't agree a deal yet</small>`}`)}
      ${seenRow(saw, "proposal")}
      <details class="prow more"><summary>More</summary><div>
        ${trust ? `<label class="check"><input type="checkbox" name="trusted" ${trusted ? "checked" : ""}>Trust its creative</label>` : ""}
        <div class="fld"><label>DSP seats</label>${[...(b.seats || []), {platform: "", seat_id: ""}].map(s => `<div class="grid2"><input name="dsp" aria-label="DSP domain" placeholder="dsp.example" value="${esc(s.platform)}"><input name="seat" aria-label="Seat id" placeholder="Seat id" value="${esc(s.seat_id)}"></div>`).join("")}</div>
        <div class="fld"><label>Registry</label><div class="row">${registryState(b)}${reg.mode === "off" ? "" : r ? `<button type="button" class="btn btn-ghost btn-sm" data-rcheck>Check again</button>` : `<button type="button" class="btn btn-ghost btn-sm" data-rlink>Find it</button>`}</div></div>
      </div></details></form>`,
    foot: `${waits ? `<button class="btn btn-danger" data-block>Block</button>` : `<button class="btn btn-ghost" data-cancel>Cancel</button>`}<button class="btn btn-brand" form="af" type="submit">${waits ? "Allow" : "Save"}</button>`});

  const discount = bindDiscount(d, lines);
  const client = () => $("#ac", d)?.value ?? clients[0] ?? "";
  const drawList = () => {
    $("#aPick", d).hidden = $("#as", d).value === "all"; $("#aAll", d).hidden = !$("#aPick", d).hidden;
    const c = client();
    drawPicks(d, {listed, copies: id => copies(c, id), on: ticks.get(c)});
  };
  if ($("#as", d)) { $("#as", d).onchange = drawList; if ($("#ac", d)) $("#ac", d).onchange = drawList; drawList(); }

  if ($("[data-cancel]", d)) $("[data-cancel]", d).onclick = closeDrawer;
  if ($("[data-block]", d)) $("[data-block]", d).onclick = async () => { try { await act(() => saveBuyer(b, {status: "suspended"}), `${b.name} blocked`); } catch { return; } closeDrawer(); done(); };
  if ($("[data-rlink]", d)) $("[data-rlink]", d).onclick = () => linkDrawer(b, done);
  if ($("[data-rcheck]", d)) $("[data-rcheck]", d).onclick = async e => { e.target.disabled = true; try { await recheck(b.buyer_id, () => { closeDrawer(); done(); }); } catch { e.target.disabled = false; } };

  $("#af", d).onsubmit = async e => { e.preventDefault(); const f = new FormData(e.target), url = `/admin/v1/buyers/${encodeURIComponent(b.buyer_id)}`;
    const ids = f.getAll("seat").map(s => s.trim()), seats = f.getAll("dsp").map((p, i) => ({platform: p.trim(), seat_id: ids[i]})).filter(s => s.platform || s.seat_id);
    if (seats.some(s => !s.platform || !s.seat_id)) return toast("A DSP seat needs the DSP's domain and the seat id", true);
    const own = {...Object.fromEntries(Object.entries(b.client_discounts).filter(([c]) => !clients.includes(c))), ...discount.own()};
    const edits = {...((f.get("domain") || "").trim() ? {domain: f.get("domain").trim()} : {}), ...(JSON.stringify(seats) !== JSON.stringify(b.seats || []) ? {seats} : {}),
      ...(discount.off() !== b.discount ? {discount: discount.off()} : {}), ...(JSON.stringify(own) !== JSON.stringify(b.client_discounts) ? {client_discounts: own} : {}),
      ...(b.can_ask !== undefined && (f.get("ask") === "yes") !== b.can_ask ? {can_ask: f.get("ask") === "yes"} : {}),
      ...(b.price_limit !== undefined && +f.get("unlocks") !== b.price_limit ? {price_limit: +f.get("unlocks")} : {})};
    const sees = f.get("sees"), moves = sees === "picked" ? [...ticks].map(([c, on]) => { const was = seen(c); return {sees, ...(c ? {advertiser: c} : {}), send: [...on].filter(x => !was.has(x) || unnamed(c, x)), take_back: [...was].filter(x => !on.has(x))}; }).filter(m => m.send.length || m.take_back.length) : [];
    if (sees && sees !== b.sees && !moves.length) moves.push({sees});
    const back = moves.reduce((n, m) => n + (m.take_back?.length || 0), 0);
    if (back && !confirm(`Take back ${back} proposal${back === 1 ? "" : "s"}? ${b.name} can no longer accept ${back === 1 ? "it" : "them"}.`)) return;
    const go = $('[type="submit"]', d); go.disabled = true;
    let allowed = false; const problems = [];
    try { await act(async () => {
      if (Object.keys(edits).length) await saveBuyer(b, edits);
      const account = {msa_signed: f.get("msa") === "on", credit_limit: f.get("limit") ? +f.get("limit") : null, credit_used: a.credit_used, payment_terms: f.get("terms") || null};
      if (b.account || account.msa_signed || account.credit_limit != null || account.payment_terms) await api(`/admin/v1/accounts/${encodeURIComponent(b.account_ref || b.buyer_id)}`, {method: "PUT", body: account});
      if (trust && (f.get("trusted") === "on") !== trusted) await api("/admin/v1/creatives/rules", {method: "PUT", body: {trusted_buyers: trusted ? trust.trusted_buyers.filter(x => x !== b.buyer_id) : [...trust.trusted_buyers, b.buyer_id]}});
      if (waits) { await api(`${url}/approve`, {method: "POST", body: {}}); allowed = true; }
      for (const m of moves) problems.push(...(await api(`${url}/sees`, {method: "PUT", body: m})).problems);
    }, waits ? `${b.name} allowed` : "Saved"); } catch { go.disabled = false; if (!allowed) return; }
    closeDrawer(); await done();
    sayProblems(problems); };
}

/** The prices a partner was shown, folded away since the list can be long. */
const seenRow = (found, by) => found.length ? `<details class="prow more"><summary>Prices seen</summary><div>${looksTable(found, by, true)}</div></details>` : "";

/** One marketplace: its rates, whether it shows a price, who can buy, what it lists, and the address and token it is reached with. With no `r`, a new one. */
async function marketDrawer(r, done, adapters = [], routes = [], proposals = null, passports = false){
  const mine = r && proposals ? proposals.filter(p => p.audience.kind === "route" && p.audience.id === r.route_id && isOut(p)) : [];
  const listed = r && proposals ? pickable((await api("/admin/v1/templates")).templates, mine) : [];
  const lines = r ? (await api("/admin/v1/line-items")).line_items : [];
  const saw = r ? await looks({route_id: r.route_id}) : [];
  const copies = id => mine.filter(p => p.template_id === id), was = new Set(mine.map(p => p.template_id)), on = new Set(was), again = new Set();
  const first = r?.nodes?.[0];
  const reach = `<div class="fld"><label for="m_url">Address</label><input id="m_url" name="base_url" type="url" placeholder="https://" value="${esc(r?.config.base_url || "")}"></div>
      <div class="fld"><label for="m_tok">Token</label><input id="m_tok" name="token" type="password" autocomplete="off" ${r?.config.token ? `placeholder="Saved; type to replace"` : ""}></div>`;
  const name = `<div class="fld"><label for="m_name">Name</label><input id="m_name" name="name" required maxlength="60" value="${esc(r?.name || "")}"></div>`;
  const d = drawer({title: r ? r.name : "New marketplace", sub: r ? (r.config.base_url ? "Marketplace" : "Marketplace · Test version, so nothing leaves the store") : "Without an address it runs as a test version.",
    body: r ? `<form id="mf" class="prows">
      ${discountRows(row, {off: r.discount, lines})}
      ${!passports ? "" : row("Price", pick(`id="ap" name="price"`, [["shown", "Shown"], ["on_request", "On request"]], r.price), "ap")
        + row("Buyers", pick(`id="ab"`, [["anyone", "Anyone"], ["passport", "Passport only"]], r.buyers), "ab")}
      ${!proposals ? "" : row("Lists", `<div id="aPick">${pickBox(listed)}</div>`)}
      ${seenRow(saw, "buyer")}
      ${row("Your account", `<div class="grid2"><div class="fld"><label for="m_asi">Its name in ads.txt</label><input id="m_asi" name="asi" placeholder="marketplace.example" value="${esc(first?.asi || first?.domain || "")}"></div><div class="fld"><label for="m_sid">Your seller ID</label><input id="m_sid" name="sid" maxlength="64" value="${esc(first?.sid || "")}"></div></div>`)}
      <details class="prow more"><summary>More</summary><div>${name}${reach}</div></details><p class="err" role="alert"></p></form>`
      : `<form id="mf" style="display:grid;gap:12px">${name}
      ${adapters.length > 1 ? `<div class="fld"><label for="m_ad">Connection</label>${pick(`id="m_ad" name="adapter"`, adapters.map(x => [x, x]), adapters[0])}</div>` : ""}${reach}<p class="err" role="alert"></p></form>`,
    foot: `${r ? `<button class="btn btn-ghost" data-key style="margin-right:auto">New key</button>` : ""}<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" form="mf" type="submit">Save</button>`});
  $("[data-cancel]", d).onclick = closeDrawer;
  if (r) { bindKey(d, r.route_id, r.name); if (proposals) drawPicks(d, {listed, copies, on, again}); }
  const discount = r && bindDiscount(d, lines);
  // With no price to see, a buyer has to come to the store and show who it is.
  const price = $("#ap", d), buyers = $("#ab", d), sync = () => { buyers.disabled = price.value === "on_request"; buyers.value = buyers.disabled ? "passport" : chosen; };
  let chosen = r?.buyers;
  if (price) { price.onchange = sync; buyers.onchange = () => { chosen = buyers.value; }; sync(); }
  $("#mf", d).onsubmit = async e => { e.preventDefault(); const f = Object.fromEntries(new FormData(e.target)), {base_url, token, ...kept} = r?.config || {};
    const config = {...kept, ...(f.base_url.trim() ? {base_url: f.base_url.trim()} : {}), ...(f.token || token ? {token: f.token || token} : {})};
    const asi = (f.asi || "").trim().toLowerCase(), sid = (f.sid || "").trim();
    if (sid && !asi) { $(".err", d).textContent = "Add its name in ads.txt"; return; }
    const {asi: _a, sid: _s, ...same} = first || {role: "reseller", name: r?.name, hp: true};
    const nodes = r && (asi || first) ? [...(asi ? [{...same, domain: first?.domain || asi, ...(sid ? {asi, sid} : {})}] : []), ...r.nodes.slice(1)] : r?.nodes;
    const renodes = r && ["asi", "sid"].some(k => (k === "asi" ? asi : sid) !== (k === "asi" ? first?.asi || first?.domain || "" : first?.sid || ""));
    const slug = `route_${f.name.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g, "") || "marketplace"}`; let id = slug, n = 2; while (routes.some(x => x.route_id === id)) id = `${slug}_${n++}`;
    const terms = price ? {price: price.value, buyers: buyers.value} : {}, moved = Object.keys(terms).some(k => terms[k] !== r[k]);
    if (moved) was.forEach(x => { if (on.has(x) && !working(copies(x))) again.add(x); });  // what is up there says the old thing
    const off = [...was].filter(x => !on.has(x)), move = {send: [...[...on].filter(x => !was.has(x)), ...again], take_back: [...off, ...again]};
    if (off.length && !confirm(`Take ${off.length} proposal${off.length === 1 ? "" : "s"} off ${r.name}?`)) return;
    const go = $('[type="submit"]', d); go.disabled = true;
    let problems = [];
    try {
      const edited = !r || f.name.trim() !== r.name || JSON.stringify(config) !== JSON.stringify(r.config) || discount.off() !== r.discount || moved || renodes;
      if (edited) await saveRoute(r || {route_id: id, adapter: f.adapter || adapters[0]}, {name: f.name.trim(), config, ...(r ? {discount: discount.off()} : {}), ...(renodes ? {nodes} : {}), ...terms});
      if (move.send.length || move.take_back.length) ({problems} = await api(`/admin/v1/routes/${encodeURIComponent(r.route_id)}/lists`, {method: "PUT", body: move}));
      toast("Saved");
    } catch (err) { $(".err", d).textContent = err.message; go.disabled = false; return; }
    closeDrawer(); await done(); sayProblems(problems);
    if (!r) location.hash = `partners/${id}`;  // straight on to what it lists
  };
}
