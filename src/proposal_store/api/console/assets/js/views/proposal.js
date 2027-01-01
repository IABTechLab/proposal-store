/** One proposal: its lifecycle, booking, Booked in, creative, audiences and counters. */

import { act, api } from "../api.js";
import { refreshCounts, route } from "../app.js";
import { changeDrawer, changesCard, wireChanges } from "../components/changes.js";
import { closeDrawer, drawer } from "../components/drawer.js";
import { looks, looksTable } from "../components/looks.js";
import { problemsCard, wireProblems } from "../components/problems.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, dayAfter, duration, esc, fmtDate, fmtMoney, fmtNum, fmtTime, lastDate, lastDay, LINE_BADGE, minSpend, nice, pct, places, pr, profile, tile, costMethod } from "../util.js";
import { CLOSED } from "../components/places.js";

export async function viewProposal(main, id){
  const [p, seen] = await Promise.all([api(`/admin/v1/proposals/${id}`), looks({proposal_id: id})]);
  const ev = p.events, has = k => ev.some(e => e.kind === k), at = k => ev.find(e => e.kind === k)?.at;
  const allHolds = (p.holds || []).slice().sort((x, y) => y.requested_at.localeCompare(x.requested_at));
  const held = allHolds.filter(h => h.state === "held"), holds = held.length ? held : allHolds.slice(0, 1);
  const b = p.booking, names = Object.fromEntries(p.line_items.map(li => [li.line_item_id, li.name]));
  const closed = CLOSED.includes(p.stage) && p.stage !== "failed";
  const negotiation = ev.filter(e => e.kind === "proposal.countered" || e.kind === "proposal.revised");
  const steps = [
    {n:"Build", done:true, body:`From <a href="#template/${esc(p.template_id)}">${esc(p.name)}</a>`},
    {n:"Send", done:true, body:`To <b>${esc(p.audience_name)}</b> as <span class="mono">${esc(p.proposal_id)}</span>${ev.find(e => e.kind === "route.published") ? " · published on the route" : ""}${ev.find(e => e.kind === "route.failed") ? ` · <span class="err">route publish failed</span>` : ""}`, when: at("proposal.issued")},
    {n:"Price", done: p.stage !== "open" || negotiation.length > 0, body: negotiation.length ? `<div class="log">${negotiation.map(e => `<div><time>${fmtTime(e.at)}</time><span>${e.kind === "proposal.countered" ? `Buyer asked ${asked(e.data)}` : `Rule answered ${answered(e.data)}${e.data.met ? " (met)" : ""}${why(e, negotiation, p)}`}</span></div>`).join("")}</div>` : `Price fixed when sent. ${p.stage === "open" ? "No counter yet." : ""}`},
    {n:"Book", done: ["booked","live"].includes(p.stage), go: ["approval","failed"].includes(p.stage), body: b ? composition(b, p) + `<div class="row">${badge(b.state)} <span>${fmtMoney(b.total)} for ${fmtDate(b.commitment.flight_start)} – ${fmtDate(b.commitment.flight_end)}${b.acting_for ? ` · for ${esc(b.acting_for)}` : ""}</span></div>${b.error ? `<div class="err" style="margin-top:6px;white-space:pre-line">${esc(b.error)}</div>` : ""}${b.approved_by ? `<div class="note">Approved by ${esc(b.steps.filter(s => s.kind === "approval" && s.by).map(s => `${s.by.replace(/^operator:/, "")} for ${s.name}`).join(", ") || b.approved_by.replace(/^operator:/, ""))}</div>` : ""}` : (closed ? "Closed before booking." : "Waiting for the buyer to accept.")},
    {n:"Report", done: p.stage === "live", go: p.stage === "booked", body: b && b.state === "booked" ? `<div style="display:grid;gap:10px">` + b.lines.filter(l => l.deal_id).map(l => { const pct = l.units ? Math.min(100, Math.round(l.delivered_units / l.units * 100)) : 0; return `<div style="display:grid;gap:4px"><div class="row note" style="justify-content:space-between"><span class="mono">${esc(l.line_item_id)} · ${esc(l.deal_id)}</span><span>${fmtNum(l.delivered_units)} / ${fmtNum(l.units)}</span></div><div class="bar ok"><i style="width:${pct}%"></i></div>${auction((p.win_loss || {})[l.line_item_id])}</div>`; }).join("") + `</div>` : "Delivery appears here once booked."},
  ];
  const current = steps.findIndex(s => !s.done);
  main.innerHTML = `<section class="hero"><div class="wrap">
      <div class="crumbs"><a href="#proposals">Proposals</a>/<span class="mono" style="color:var(--ink)">${esc(p.proposal_id)}</span></div>
      <h1>${esc(p.name)}</h1><p class="lead">${p.via_name ? `Opened by ${esc(p.audience_name)} from ${esc(p.via_name)}` : `Sent to ${esc(p.audience_name)}`}${p.request_id ? " in answer to a custom request" : ""}. Status on the wire: <b>${esc(p.status)}</b>.</p>
      <div class="stats">${badge(p.stage)}<span class="badge plain">Version ${p.version}</span>${p.changed ? `<span class="behind"${p.audience.kind === "route" ? ` title="A marketplace can't take an update yet. Withdraw this copy and send it again."` : ""}>Changed since</span>` : ""}<span class="badge plain">Offer open to ${lastDate(p.offer_window)}</span></div>
      <div class="acts">
        ${p.changed && p.audience.kind === "buyer" ? `<button class="btn btn-brand" id="sendUpdate">Send update</button>` : ""}
        ${b && b.state === "pending_approval" ? `<button class="btn btn-brand" id="approve">Approve booking</button><button class="btn btn-danger" id="reject">Reject</button>` : ""}
        ${b && b.state === "failed" ? `<button class="btn btn-brand" id="retryBooking">Retry booking</button><button class="btn btn-danger" id="undoBooking">Cancel order</button>` : ""}
        ${["booked","live"].includes(p.stage) ? `<button class="btn btn-ghost" id="refresh">Refresh delivery</button><button class="btn btn-ghost" id="changeOrder">Change order</button>` : ""}
        ${["open","negotiating","failed"].includes(p.stage) && !b?.placed ? `<button class="btn btn-danger" id="withdraw">Withdraw</button>` : ""}
        <button class="btn btn-ghost" id="wire">What the buyer sees</button>
        ${p.request_id ? `<button class="btn btn-ghost" id="promote">Sell it again</button>` : ""}
      </div>${(p.promoted_to || []).length ? `<p class="note" style="margin-top:10px">On sale again as ${p.promoted_to.map(t => `<a href="#template/${esc(t)}">a proposal</a>`).join(", ")}.</p>` : ""}</div></section>
    <div class="wrap two">
      <div>
        <h3 class="sec-h">Lifecycle</h3>
        <div class="rmap">${steps.map((s, i) => `<div class="node ${s.done ? "done" : (i === current && !closed) || s.go ? "go" : ""}"><span class="num">${s.done ? "✓" : i + 1}</span>
          <div class="hd"><h3>${s.n}</h3>${s.when ? `<span class="sub" style="margin-left:auto">${fmtTime(s.when)}</span>` : ""}</div><div style="font-size:13.5px">${s.body}</div></div>`).join("")}</div>
        <h3 class="sec-h" style="margin-top:28px">Line items</h3>
        <div class="tbl-wrap"><table><thead><tr><th>Line</th><th>Status</th><th class="num">List</th><th class="num">Agreed</th><th class="num">Floor</th><th class="num">Min spend</th><th></th></tr></thead><tbody>
          ${p.line_items.map(li => { const bl = b && b.state !== "rejected" ? b.lines.find(l => l.line_item_id === li.line_item_id) : null; const agreed = bl ? bl.agreed_rate : pr(li).agreed_rate; const ls = (p.line_status || {})[li.line_item_id] || p.status; const live = Object.values(p.line_status || {}).filter(x => x !== "withdrawn").length; const canWithdraw = ["open","negotiating"].includes(p.stage) && ls !== "withdrawn" && live > 1;
            return `<tr><td><div class="row">${tile(li.channel)}<span><span class="t">${esc(li.name)}</span><span class="s">${esc(li.line_item_id)}</span></span></div></td><td>${badge(LINE_BADGE[ls] || "open", nice(ls))}</td><td class="num">${fmtMoney(pr(li).gross_rate)}</td><td class="num">${agreed != null ? fmtMoney(agreed) : "—"}</td><td class="num">${fmtMoney(pr(li).min_rate)}</td><td class="num">${fmtMoney(minSpend(li))}</td><td class="num">${canWithdraw ? `<button class="btn btn-danger btn-sm" data-wline="${esc(li.line_item_id)}">Withdraw</button>` : ""}</td></tr>`; }).join("")}
        </tbody></table></div>
        ${seen.length ? `<h3 class="sec-h" style="margin-top:28px">Seen by</h3>${looksTable(seen, p.audience.kind === "route" ? "buyer" : "client")}` : ""}
        <h3 class="sec-h" style="margin-top:28px">Audit trail</h3>
        <div class="side"><div class="log">${ev.map(e => `<div><time>${fmtTime(e.at)}</time><span><span class="mono">${esc(e.kind)}</span> <span class="muted">by ${esc(e.actor)}</span></span></div>`).join("")}</div></div>
      </div>
      <aside class="rail">
        <div class="side"><h4>${p.audience.kind === "route" ? "Route" : "Buyer"}</h4><dl class="kv"><dt>Name</dt><dd>${esc(p.audience_name)}</dd><dt>Id</dt><dd class="mono">${esc(p.audience.id)}</dd><dt>Request</dt><dd>${p.request_id ? `<a href="#requests/${esc(p.request_id)}">Open</a>` : "none"}</dd></dl></div>
        ${b ? `<div class="side"><h4>Booking ${badge(b.state)}</h4><dl class="kv"><dt>Total</dt><dd>${fmtMoney(b.total)}</dd><dt>Flight</dt><dd>${fmtDate(b.commitment.flight_start)} – ${fmtDate(b.commitment.flight_end)}</dd>${signedBy(p.signed)}<dt>Key</dt><dd class="mono">${esc(b.idempotency_key)}</dd>${b.state === "booked" ? b.lines.filter(l => l.deal_id).map(l => `<dt>Deal · ${esc(l.line_item_id)}</dt><dd class="mono">${esc(l.deal_id)}</dd>`).join("") : ""}</dl></div>` : ""}
        ${holds.map(hold => `<div class="side"><h4>Hold ${badge(hold.state === "held" ? "approval" : "withdrawn", hold.state)}</h4><dl class="kv">${Object.entries(hold.lines).map(([k, v]) => `<dt>${esc(k)}</dt><dd>${fmtNum(v)} units</dd>`).join("")}<dt>${hold.state === "held" ? "Until" : "Ended"}</dt><dd>${fmtTime(hold.state === "held" ? hold.hold_expires_at : hold.closed_at || hold.hold_expires_at)}</dd>${hold.reason ? `<dt>Why</dt><dd>${esc(hold.reason)}</dd>` : ""}</dl>${hold.state === "held" ? `<button class="btn btn-ghost btn-sm" data-release="${esc(hold.hold_id)}">Release hold</button>` : ""}</div>`).join("")}
        ${(p.assent || []).length ? `<div class="side"><h4>Assent</h4><div class="log">${p.assent.map(a => `<div><time>v${a.version}</time><span>${esc(a.role)} <span class="mono muted" title="${esc(a.record_digest)}">${esc(a.record_digest.slice(7, 19))}…</span></span></div>`).join("")}</div><p class="note">Each side can work out this digest from the record it holds.</p></div>` : ""}
        ${problemsCard(b, names)}
        ${changesCard(b, names)}
        ${bookedInCard(b)}
        ${creativeCard(b)}
        ${audienceCard(b)}
        <div class="side"><h4>History</h4><div class="log">${p.negotiation_history.map(h => `<div><time>v${h.version}</time><span>${esc(h.actor)} ${esc(h.action)}${h.paths?.length ? ` <span class="muted">${esc([...new Set(h.paths.map(x => `${x.line_item_id} ${pathName(x.pointer)}`))].join(", "))}</span>` : ""}</span></div>`).join("")}</div></div>
      </aside>
    </div>`;
  const reload = () => { refreshCounts(); viewProposal(main, id); };
  $("#sendUpdate") && ($("#sendUpdate").onclick = async e => { e.target.disabled = true; try { await act(() => api(`/admin/v1/proposals/${id}/update`, {method:"POST"}), "Update sent"); reload(); } catch { e.target.disabled = false; } });
  $("#approve") && ($("#approve").onclick = async () => { await act(() => api(`/admin/v1/bookings/${b.booking_id}/approve`, {method:"POST", body:{step_id: b.steps?.find(s => s.state !== "done")?.step_id ?? null}})); reload(); });
  $("#reject") && ($("#reject").onclick = async () => { const reason = prompt("Reason for rejecting (the buyer sees this):"); if (reason === null) return; await act(() => api(`/admin/v1/bookings/${b.booking_id}/reject`, {method:"POST", body:{reason}}), "Booking rejected"); reload(); });
  $("#retryBooking") && ($("#retryBooking").onclick = async () => { const r = await act(() => api(`/admin/v1/bookings/${b.booking_id}/retry`, {method:"POST"})); toast(r.state === "booked" ? "Booked" : "Still failing: " + (r.error || ""), r.state !== "booked"); reload(); });
  $("#refresh") && ($("#refresh").onclick = async () => { await act(() => api(`/admin/v1/bookings/${b.booking_id}/refresh`, {method:"POST"}), "Delivery refreshed"); reload(); });
  $("#changeOrder") && ($("#changeOrder").onclick = () => changeDrawer(b, names, reload));
  $("#undoBooking") && ($("#undoBooking").onclick = async () => { const reason = prompt("Reason for cancelling (the buyer sees this):"); if (reason === null) return; await act(() => api(`/admin/v1/bookings/${b.booking_id}/reject`, {method:"POST", body:{reason}}), "Order cancelled"); reload(); });
  wireChanges(main, () => b, reload); wireProblems(main, () => b, reload);
  if (b?.state === "booked") dealStates(b, names);
  $$("[data-file]", main).forEach(btn => btn.onclick = async () => {
    const body = await act(() => api(`/admin/v1/bookings/${b.booking_id}/files/${encodeURIComponent(btn.dataset.file)}`)), a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([JSON.stringify(body, null, 2)], {type: "application/json"})); a.download = btn.dataset.name; a.click(); URL.revokeObjectURL(a.href);
  });
  $("#withdraw") && ($("#withdraw").onclick = async () => { if (!confirm("Withdraw this proposal? The buyer can no longer accept it.")) return; await act(() => api(`/admin/v1/proposals/${id}/withdraw`, {method:"POST"}), "Proposal withdrawn"); reload(); });
  $$("[data-release]", main).forEach(btn => btn.onclick = async () => { await act(() => api(`/admin/v1/holds/${btn.dataset.release}/release`, {method:"POST", body:{reason:"released by seller"}}), "Hold released"); reload(); });
  $$("[data-wline]", main).forEach(btn => btn.onclick = async () => { if (!confirm(`Withdraw ${btn.dataset.wline} from this proposal? The other lines stay on offer.`)) return; await act(() => api(`/admin/v1/proposals/${id}/lines/${encodeURIComponent(btn.dataset.wline)}/withdraw`, {method:"POST"}), "Line withdrawn"); reload(); });
  $("#retarget") && ($("#retarget").onclick = async () => { await act(() => api(`/admin/v1/bookings/${b.booking_id}/retarget`, {method:"POST"}), "Targeting pushed"); reload(); });
  $$("[data-review]", main).forEach(btn => btn.onclick = async () => {
    const approve = btn.dataset.decision === "approve";
    const note = approve ? null : prompt("What should the buyer change?");
    if (!approve && note === null) return;
    await act(() => api(`/admin/v1/bookings/${b.booking_id}/assets/${encodeURIComponent(btn.dataset.review)}/review`, {method:"POST", body:{decision: btn.dataset.decision, note}}), approve ? "Creative approved" : "Creative rejected");
    reload();
  });
  $("#promote") && ($("#promote").onclick = () => promoteDrawer(p));
  $("#wire").onclick = () => drawer({title:"What the buyer sees", sub:"The OpenProposal this buyer receives. Inventory ids and floors stay on your side.", body:`<pre class="json">${esc(JSON.stringify(p.wire, null, 2))}</pre>`});
}

/** Who signed the order with a Buyer Passport, and whether the message the store kept is still what they signed. */
export function signedBy(s){
  if (!s) return `<dt>Signed</dt><dd class="muted">No</dd>`;
  return `<dt>Signed</dt><dd>${esc(s.buyer)}${s.client && s.client !== s.buyer ? `<br><span class="note">for ${esc(s.client)}</span>` : ""}${s.approved_by ? `<br><span class="note">${esc(s.approved_by)}</span>` : ""}<br><span class="note">${fmtTime(s.at)}</span>${s.matches ? "" : `<br>${badge("failed", "Doesn't match")}`}</dd>`;
}

/** How each audience on the booking activates (Audiences module), with a push for changed maps. */
export function audienceCard(b){
  if (!b || !["booked","pending_approval","booking"].includes(b.state)) return "";
  const acts = b.lines.flatMap(l => (l.activations || []).map(a => ({...a, line: l.line_item_id})));
  if (!acts.length) return "";
  const ROUTE = {ad_server:"ad server", bidstream:"bidstream", clean_room:"clean room", id_partner:"ID partner", unmapped:"unmapped"};
  const unmapped = acts.some(a => a.route === "unmapped");
  return `<div class="side"><h4>Audiences ${unmapped ? badge("pending", "needs mapping") : ""}</h4>
    ${acts.map(a => `<div style="display:grid;gap:2px;padding:6px 0;border-top:1px solid var(--line)">
      <div class="row" style="justify-content:space-between"><span style="font-size:13px">${esc(nice(a.segment_id))}</span><span class="badge ${a.route === "unmapped" ? "b-pending" : "plain"}">${esc(ROUTE[a.route] || a.route)}${a.kind === "exclude" ? " · exclude" : ""}</span></div>
      <div class="note">${esc(a.line)} · ${a.source === "buyer" ? `buyer via ${esc(a.provider)}` : "publisher"}${a.matched_size != null ? ` · ${fmtNum(a.matched_size)} matched` : ""}${a.ref ? ` · <span class="mono">${esc(a.ref)}</span>` : ""}</div>
    </div>`).join("")}
    ${b.state === "booked" ? `<button class="btn btn-ghost btn-sm" id="retarget">Push targeting</button>` : ""}
  </div>`;
}

/** Where the booking was placed: the execution system by name, its order and each line's id there. */
export function bookedInCard(b){
  if (!b || b.state !== "booked") return "";
  const systems = new Map();  // each system the lines went to, with its order and line ids there
  for (const l of b.lines) {
    const name = l.booked_in || b.booked_in || "the ad server";
    if (!systems.has(name)) systems.set(name, []);
    systems.get(name).push(...(l.external_references || []).map(r => ({...r, line: l.line_item_id})));
  }
  const sent = (b.steps || []).filter(s => s.every_order && s.external_references.length);
  const given = s => `<p style="margin:2px 0 8px;font-weight:600">${esc(s.name)}</p><dl class="kv" style="margin:0 0 12px">${s.external_references.map(r => r.role === "file" ? `<dt>File</dt><dd><button class="btn btn-ghost btn-sm" data-file="${esc(r.id)}" data-name="${esc(r.name)}">Download</button></dd>`
    : r.role === "deal" ? `<dt>${esc(r.line_item_id)} · deal</dt><dd class="mono">${esc(r.deal_id)}</dd>${r.by_hand ? `<dt>Set there by hand</dt><dd>${esc(r.by_hand)}</dd>` : ""}` : `<dt>${esc(r.role.replace(/_/g, " "))}</dt><dd class="mono">${esc(r.id)}</dd>`).join("")}</dl>`;
  return `<div class="side"><h4>Booked in</h4>${[...systems].map(([name, refs]) => {
    const isOrder = r => r.role === "order" || r.role === "sales_order";
    const orders = [...new Set(refs.filter(isOrder).map(r => r.id))];
    return `<p style="margin:2px 0 8px;font-weight:600">${esc(name)}</p>
    <dl class="kv" style="margin:0 0 12px">${orders.map(o => `<dt>Order</dt><dd class="mono">${esc(o)}</dd>`).join("")}${refs.filter(r => !isOrder(r)).map(r => `<dt>${esc(r.line)} · ${esc(r.role.replace(/_/g, " "))}</dt><dd class="mono">${esc(r.id)}</dd>`).join("")}</dl>`;
  }).join("")}${sent.map(given).join("")}${(b.unfinished || []).map(u => `<p class="note${u.error ? " err" : ""}">${u.error ? esc(u.error) : `${esc(u.name)} is waiting for ${esc(u.waiting_for)}. The store tries again by itself.`}</p>`).join("")}<div id="dealStates"></div></div>`;
}

/** How the deals stand now, asked of each system that can say. Drawn after the page, since a system can be slow. */
async function dealStates(b, names){
  const el = $("#dealStates"); if (!el) return;
  let systems; try { ({systems} = await api(`/admin/v1/bookings/${encodeURIComponent(b.booking_id)}/deals`)); } catch { return; }
  const BADGE = {active: "booked", paused: "approval", waiting: "approval", ended: "withdrawn", missing: "failed", unknown: "withdrawn"};
  el.innerHTML = systems.map(s => `<p style="margin:2px 0 8px;font-weight:600">${esc(s.system)} deals</p>${s.error ? `<p class="note err">${esc(s.error)}</p>` : s.deals.map(d => `<div style="padding:4px 0 8px"><div class="row" style="justify-content:space-between"><span>${esc(names[d.line_item_id] || d.line_item_id)}</span>${badge(BADGE[d.state], nice(d.state))}</div>${d.problems.map(x => `<div class="note">${esc(x)}</div>`).join("")}</div>`).join("")}`).join("");
}

/** Creative and audience data the buyer sent, with the seller's review actions. */
export function creativeCard(b){
  if (!b || !["booked","pending_approval","booking"].includes(b.state)) return "";
  const assets = b.lines.flatMap(l => (l.assets || []).map(a => ({...a, line: l.line_item_id, system: l.booked_in || b.booked_in})));
  const data = b.lines.filter(l => (l.segments || []).length || l.suppression_list);
  const STATUS = {pending:"pending", approved:"booked", rejected:"failed"};
  return `<div class="side"><h4>Creative &amp; data <span class="muted mono">${assets.length}</span></h4>
    ${assets.length ? assets.map(a => `<div style="display:grid;gap:6px;padding:8px 0;border-top:1px solid var(--line)">
      <div class="row" style="justify-content:space-between"><span class="mono" style="font-size:12px">${esc(a.asset_id)}</span>${badge(STATUS[a.approval_status], a.approval_status)}</div>
      <div class="note">${esc(a.line)} · ${esc(a.format_ref)}${a.late ? ` · <span class="err">late</span>` : ""}${a.trafficked_at ? (a.ad_server_ref ? ` · in ${esc(a.system || "the ad server")} as <span class="mono">${esc(a.ad_server_ref)}</span>` : ` · cleared for ${esc(a.system || "the ad server")}`) : ""}</div>
      ${a.review_note ? `<div class="note">${a.review_note.startsWith("approved by rule") ? esc(a.review_note) : `“${esc(a.review_note)}”`}</div>` : ""}
      ${a.approval_status === "pending" ? `<div class="row"><button class="btn btn-brand btn-sm" data-review="${esc(a.asset_id)}" data-decision="approve">Approve</button><button class="btn btn-danger btn-sm" data-review="${esc(a.asset_id)}" data-decision="reject">Reject</button></div>` : ""}
    </div>`).join("") : `<p class="note">No creative yet. The buyer sends it after accepting.</p>`}
    ${data.map(l => `<div class="note" style="border-top:1px solid var(--line);padding-top:8px">${esc(l.line_item_id)}: ${(l.segments || []).length} buyer segment${(l.segments || []).length === 1 ? "" : "s"}${l.suppression_list ? " · suppression list" : ""}</div>`).join("")}
  </div>`;
}

/** A field in the negotiation history (spec §4.1.8), from its JSON Pointer: "/pricing/0/gross_rate" is "rate". */
const PATHS = {pricing: "rate", guarantee: "guarantee", creative_delivery: "creative deadline"};
const pathName = pointer => PATHS[pointer.split("/")[1]] || nice(pointer.split("/")[1] || "");

/** Why the rule answered as it did: the agent's rationale when it gave one, else what the floors decided. */
export function why(e, negotiation, p){
  const held = (e.data.held_by_limit || []).length ? "held at your counteroffer limit" : "";
  if (e.data.rationale || held) return `<br><span class="note">Why: ${esc([e.data.rationale, held].filter(Boolean).join("; "))}</span>`;
  const ask = negotiation.slice(0, negotiation.indexOf(e)).reverse().find(x => x.kind === "proposal.countered");
  const reasons = Object.entries(e.data.rates || {}).map(([id, rate]) => {
    const a = (ask?.data.asks || []).find(x => x.line_item_id === id), li = p.line_items.find(x => x.line_item_id === id);
    const floor = li ? pr(li).min_rate : null;
    if (!a) return null;
    if (Math.abs(rate - a.gross_rate) < 0.005) return `${esc(id)} accepted: the ask is at or above the floor`;
    if (floor != null && Math.abs(rate - floor) < 0.005) return `${esc(id)} held at the floor of ${fmtMoney(floor)}`;
    return `${esc(id)} kept at ${fmtMoney(rate)}: ${floor == null ? "this line has no floor, so the rate does not move" : "the ask was below the floor"}`;
  }).filter(Boolean);
  const other = Object.keys(e.data.metrics || {}).length || Object.keys(e.data.materials_due || {}).length;
  if (other) reasons.push(e.data.met ? "metrics and dates fall inside the limits you set" : "metrics and dates countered at the limits you set");
  return reasons.length ? `<br><span class="note">Why: ${reasons.join("; ")}</span>` : "";
}

/** A counter in words: rates, guaranteed metrics and creative deadlines. */
export function asked(d){
  return [...(d.asks || []).map(a => `${esc(a.line_item_id)} at ${fmtMoney(a.gross_rate)}`),
    ...(d.metrics || []).map(m => `${esc(m.line_item_id)} ${esc(nice(m.metric))} ${pct(m.value)}`),
    ...(d.materials_due || []).map(m => `${esc(m.line_item_id)} creative due ${fmtDate(m.materials_due)}`)].join(", ");
}

export function answered(d){
  return [...Object.entries(d.rates || {}).map(([k, v]) => `${esc(k)} at ${fmtMoney(v)}`),
    ...Object.entries(d.metrics || {}).flatMap(([k, ms]) => Object.entries(ms).map(([m, v]) => `${esc(k)} ${esc(nice(m))} ${pct(v)}`)),
    ...Object.entries(d.materials_due || {}).map(([k, v]) => `${esc(k)} creative due ${/^\d{4}-/.test(v) ? fmtDate(v) : esc(v)}`)].join(", ");
}

/** What the buyer composed on each booked line: rate, units, the options beyond the base, targeting. */
export function composition(b, p){
  const rows = b.lines.map(l => {
    const li = p.line_items.find(x => x.line_item_id === l.line_item_id) || {};
    const extras = Object.entries(l.selections || {}).flatMap(([f, ids]) => { const inc = (li[f] || profile(li)[f])?.included || []; return ids.filter(id => !inc.includes(id)).map(nice); });
    const t = l.settings || {};
    const target = [t.geo && places(t.geo.include || t.geo).join(", "), t.frequency_cap && `cap ${t.frequency_cap.count} per ${duration(t.frequency_cap.period, 1)}`].filter(Boolean);
    return `<div class="row note" style="gap:6px"><span class="mono" style="color:var(--ink)">${esc(l.line_item_id)}</span><span>${li.channel === "service" ? (l.amount ? fmtMoney(l.amount) : "Included") : `${fmtMoney(l.agreed_rate)} ${esc(costMethod(l.cost_method))} · ${fmtNum(l.units)} units`}${l.fees ? ` · ${fmtMoney(l.fees)} fees` : ""}${l.addressable_scale ? ` · reach ${fmtNum(l.addressable_scale)}` : ""}</span>${extras.map(x => `<span class="topic">+ ${esc(x)}</span>`).join("")}${target.map(x => `<span class="topic">${esc(x)}</span>`).join("")}</div>`;
  }).join("");
  return `<div style="display:grid;gap:6px;margin-bottom:8px">${rows}</div>`;
}

/* What the route reports about a deal in the auction: bids, wins and why it lost. */
export function auction(w){
  if (!w) return "";
  const rate = w.win_rate == null ? "" : ` (${Math.round(w.win_rate * 100)}%)`;
  const top = Object.entries(w.loss_reasons || {})[0];
  return `<div class="note">Auction ${fmtDate(w.from)} – ${fmtDate(w.to)}: ${fmtNum(w.bids)} bids · ${fmtNum(w.wins)} won${rate}${w.spend ? ` · ${fmtMoney(w.spend)} spent` : ""}${top ? ` · lost mostly to ${esc(top[0].replaceAll("_", " "))}` : ""}</div>`;
}

export function promoteDrawer(p){
  const lines = p.line_items.filter(li => !(p.withdrawn_lines || []).includes(li.line_item_id));
  const rate = (li, how) => { const x = pr(li); return how === "agreed" && x.agreed_rate != null ? x.agreed_rate : x.gross_rate; };
  const d = drawer({title: "Sell it again", sub: `A new proposal from ${esc(p.name)}, with line items of its own.`,
    body: `<div class="fld"><label for="pName">Name</label><input id="pName" value="${esc(p.name)}"></div>
      <div class="fld"><label for="pPrice">List rate</label><select id="pPrice"><option value="agreed">The negotiated rate</option><option value="shelf">The list rate it was sent at</option></select></div>
      <div class="fld"><label>Lines</label><div id="pLines" style="display:grid;gap:8px"></div></div>
      <div style="display:grid;grid-template-columns:1fr 1fr;gap:12px"><div class="fld"><label for="pFrom">Valid from</label><input id="pFrom" type="date" value="${esc(p.offer_window.start.slice(0, 10))}"></div><div class="fld"><label for="pUntil">Valid until</label><input id="pUntil" type="date" value="${esc(lastDay(p.offer_window.end))}"></div></div>
      <p class="note">Floors carry over. The buyer, the negotiation and this flight's creative deadlines stay behind. The new line items share stock with the ones they came from.</p><p class="err" id="pErr"></p>`,
    foot: `<button class="btn btn-ghost" data-cancel>Cancel</button><button class="btn btn-brand" id="pGo">Create</button>`});
  const draw = () => { $("#pLines").innerHTML = lines.map(li => `<label class="pick"><input type="checkbox" value="${esc(li.line_item_id)}" checked>${tile(li.channel)}<span class="grow"><b>${esc(li.name)}</b><small>list ${fmtMoney(rate(li, $("#pPrice").value))}${pr(li).min_rate ? " · floor " + fmtMoney(pr(li).min_rate) : ""}</small></span></label>`).join(""); };
  $("#pPrice").onchange = draw; draw();
  $("[data-cancel]", d).onclick = closeDrawer;
  $("#pGo").onclick = async e => {
    const ids = $$('#pLines input:checked').map(i => i.value);
    if (!ids.length) { $("#pErr").textContent = "Keep at least one line."; return; }
    e.target.disabled = true;
    try {
      const t = await api(`/admin/v1/proposals/${p.proposal_id}/promote`, {method: "POST", body: {name: $("#pName").value.trim() || null, pricing: $("#pPrice").value, line_item_ids: ids, valid_from: $("#pFrom").value + "T00:00:00Z", valid_until: dayAfter($("#pUntil").value)}});
      toast("Created"); closeDrawer(); location.hash = "template/" + t.template_id;
    } catch (err) { $("#pErr").textContent = err.message; e.target.disabled = false; }
  };
}
