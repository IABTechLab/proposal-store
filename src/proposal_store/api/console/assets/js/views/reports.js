/** Reports: delivery across every booking, its filters, the day by day and the CSV. */

import { act, api, KEY } from "../api.js";
import { columnChart } from "../components/column-chart.js";
import { drawer } from "../components/drawer.js";
import { toast } from "../components/toast.js";
import { $, $$, badge, esc, fmtDate, fmtMoney, fmtNum, fmtTime, store } from "../util.js";

export const PACE = {"on pace":["ok","On pace"], "ahead":["open","Ahead"], "behind":["pending","Behind"], "completed":["booked","Completed"], "under-delivered":["failed","Under-delivered"], "not started":["withdrawn","Not started"]};

export let RF = {};

try { RF = JSON.parse(store.get("ps-report-filters") || "{}"); } catch { RF = {}; }

export const reportQuery = () => new URLSearchParams(Object.entries(RF).filter(([k, v]) => v != null && (v !== "" || k === "connection_id"))).toString();

export const pctOf = n => n == null ? "—" : `${Math.round(n * 100)}%`;

export async function viewReports(main){
  const q = reportQuery();
  const r = await api(`/admin/v1/reports${q ? "?" + q : ""}`);
  const t = r.totals;
  const opt = (list, cur, all) => `<option value="">${all}</option>` + list.map(o => `<option value="${esc(o.id)}" ${o.id === cur ? "selected" : ""}>${esc(o.name || "From .env")}</option>`).join("");
  const meterCls = s => s === "behind" ? "warn" : s === "under-delivered" ? "bad" : "ok";
  main.innerHTML = `<div class="wrap page">
    <div class="ph"><div><h2 class="sr">Reports</h2><p>Every booked line: what was booked, what its ad server has delivered, and whether it is on pace. Click a row for the day by day.</p></div>
      <div class="row"><button class="btn btn-ghost" id="rCsv">Download CSV</button><button class="btn btn-brand" id="rRefresh">Refresh from ad servers</button></div></div>
    <p class="note" style="margin:-10px 0 16px">${r.fetched_at ? `Last refreshed ${esc(fmtTime(r.fetched_at))}.` : "Not refreshed yet: delivered numbers are what each booking last reported."}${r.errors.length ? ` <span class="err">${r.errors.map(esc).join("; ")}</span>` : ""}</p>
    <div class="rfilters">
      <div class="fld"><label for="rfT">Proposal</label><select id="rfT" data-rf="template_id">${opt(r.filters.templates, RF.template_id, "All proposals")}</select></div>
      <div class="fld"><label for="rfB">Buyer</label><select id="rfB" data-rf="buyer_id">${opt(r.filters.buyers, RF.buyer_id, "All buyers")}</select></div>
      <div class="fld"><label for="rfA">Ad server</label><select id="rfA" data-rf="connection_id">${`<option value="__all">All ad servers</option>` + r.filters.ad_servers.map(o => `<option value="${esc(o.id)}" ${RF.connection_id === o.id ? "selected" : ""}>${esc(o.name || "From .env")}</option>`).join("")}</select></div>
      <div class="fld"><label for="rfF">From</label><input id="rfF" type="date" data-rf="date_from" value="${esc(RF.date_from || "")}"></div>
      <div class="fld"><label for="rfTo">To</label><input id="rfTo" type="date" data-rf="date_to" value="${esc(RF.date_to || "")}"></div>
      <div class="fld" style="align-self:end"><button class="btn btn-ghost" id="rClear" ${q ? "" : "disabled"}>Clear</button></div>
    </div>
    <div class="kpis">
      <div class="kpi"><span>Booked</span><b>${fmtMoney(t.booked_amount)}</b><small class="note">${t.bookings} booking${t.bookings === 1 ? "" : "s"} · ${t.lines} line${t.lines === 1 ? "" : "s"}</small></div>
      <div class="kpi"><span>Delivered</span><b>${fmtNum(t.delivered)}</b><small class="note">of ${fmtNum(t.units)} booked · ${t.clicks == null ? "clicks not reported" : `${fmtNum(t.clicks)} clicks`}</small></div>
      <div class="kpi"><span>Pacing</span><b>${pctOf(t.pacing)}</b><small class="note">${t.expected ? `${fmtNum(t.expected)} expected by today` : "No flight has started"}</small></div>
      <div class="kpi"><span>Revenue</span><b>${t.revenue_estimated ? "≈ " : ""}${fmtMoney(t.revenue)}</b><small class="note">${t.revenue_estimated ? "Partly estimated from agreed rates" : "As the ad servers report it"}</small></div>
    </div>
    ${r.rows.length ? `<div class="tbl-wrap"><table><thead><tr><th>Proposal</th><th>Ad server</th><th>Flight</th><th class="num">Delivered</th><th>Pacing</th><th class="num">Clicks</th><th class="num">Revenue</th></tr></thead><tbody>
      ${r.rows.map(x => { const [b, label] = PACE[x.status] || ["pending", x.status]; const fill = x.units ? Math.min(100, Math.round(x.delivered / x.units * 100)) : 0;
        return `<tr class="click" tabindex="0" data-rbook="${esc(x.booking_id)}">
        <td><span class="t">${esc(x.proposal_name)} · ${esc(x.line_name)}</span><span class="s">${esc(x.template_name)} · ${esc(x.buyer_name)} · <span class="mono">${esc(x.deal_id)}</span></span></td>
        <td><span class="t">${esc(x.booked_in || "—")}</span><span class="s mono">${x.order_ref ? `order ${esc(x.order_ref)}` : ""}${x.line_ref ? ` · ${esc(x.line_ref)}` : ""}</span></td>
        <td class="note" style="white-space:nowrap">${esc(fmtDate(x.flight_start))} – ${esc(fmtDate(x.flight_end))}</td>
        <td class="num" style="min-width:150px"><div>${fmtNum(x.delivered)} <span class="muted">/ ${fmtNum(x.units)}</span></div><div class="bar ${meterCls(x.status)}" role="meter" aria-valuemin="0" aria-valuemax="${x.units}" aria-valuenow="${x.delivered}" aria-label="Delivered"><i style="width:${fill}%"></i></div></td>
        <td style="white-space:nowrap">${badge(b, label)} <span class="note">${x.pacing == null ? "" : pctOf(x.pacing)}</span></td>
        <td class="num">${x.clicks == null ? `<span class="muted" title="This ad server does not report clicks">—</span>` : fmtNum(x.clicks)}</td>
        <td class="num" title="${x.revenue_estimated ? "Estimated from the agreed rate" : "As the ad server reports it"}">${x.revenue_estimated ? "≈ " : ""}${fmtMoney(x.revenue)}</td></tr>`; }).join("")}
    </tbody></table></div>
    <p class="note" style="margin-top:8px">Pacing compares delivery with an even spread across the flight. ≈ marks revenue estimated from the agreed rate, for ad servers that do not report it.</p>`
    : `<div class="empty"><b>No booked lines${q ? " match these filters" : " yet"}</b>${q ? "Clear a filter to see more." : "Once a booking is booked, its delivery shows here."}</div>`}
  </div>`;
  $$("[data-rf]", main).forEach(el => el.onchange = () => {
    const v = el.value;
    if (el.dataset.rf === "connection_id") { if (v === "__all") delete RF.connection_id; else RF.connection_id = v; }
    else if (v) RF[el.dataset.rf] = v; else delete RF[el.dataset.rf];
    store.set("ps-report-filters", JSON.stringify(RF)); viewReports(main);
  });
  $("#rClear").onclick = () => { RF = {}; store.set("ps-report-filters", null); viewReports(main); };
  $("#rRefresh").onclick = async e => {
    e.target.disabled = true; e.target.textContent = "Asking the ad servers…";
    try { const run = await act(() => api("/admin/v1/reports/refresh", {method:"POST"})); toast(run.errors.length ? `Refreshed, with ${run.errors.length} error${run.errors.length === 1 ? "" : "s"}` : `Refreshed ${run.bookings} booking${run.bookings === 1 ? "" : "s"}`, run.errors.length > 0); }
    finally { viewReports(main); }
  };
  $("#rCsv").onclick = async () => {
    const res = await fetch(`/admin/v1/reports.csv${q ? "?" + q : ""}`, {headers: {authorization: "Bearer " + KEY}});
    if (!res.ok) return toast(`Download failed (HTTP ${res.status})`, true);
    const a = document.createElement("a"); a.href = URL.createObjectURL(await res.blob()); a.download = "delivery-report.csv"; a.click(); URL.revokeObjectURL(a.href);
  };
  $$("[data-rbook]", main).forEach(row => { const open = () => dailyDrawer(row.dataset.rbook); row.onclick = open; row.onkeydown = e => { if (e.key === "Enter") open(); }; });
}

/** One booking's delivery day by day: a column per day (all its lines), and the table under it. */
export async function dailyDrawer(bookingId){
  const d = await api(`/admin/v1/reports/${encodeURIComponent(bookingId)}/daily`);
  const names = Object.fromEntries(d.lines.map(l => [l.line_item_id, l.name]));
  const byDay = new Map();
  for (const row of d.days) byDay.set(row.date, (byDay.get(row.date) || 0) + row.impressions);
  const days = [...byDay.entries()];
  const systems = [...new Set(d.lines.map(l => l.booked_in).filter(Boolean))].join(" and ") || "its ad server";
  const body = d.has_report && d.days.length ? `<div class="chart" id="dChart" aria-label="Impressions per day"></div>
      <div class="tbl-wrap"><table><thead><tr><th>Date</th><th>Line</th><th class="num">Impressions</th><th class="num">Clicks</th><th class="num">Revenue</th></tr></thead><tbody>
      ${d.days.map(x => `<tr><td style="white-space:nowrap">${esc(fmtDate(x.date + "T12:00:00"))}</td><td>${esc(names[x.line_item_id] || x.line_item_id)}</td><td class="num">${fmtNum(x.impressions)}</td><td class="num">${fmtNum(x.clicks)}</td><td class="num">${x.revenue == null ? "—" : fmtMoney(x.revenue)}</td></tr>`).join("")}
      </tbody></table></div>`
    : `<div class="empty"><b>${d.has_report ? "Nothing delivered yet" : "No daily report"}</b>${d.has_report ? "Days appear once the flight starts and the ad server counts delivery." : "Refresh from ad servers to fetch one. Ad servers that send no daily report show only their delivered total on the Reports page."}</div>`;
  const dr = drawer({title: d.proposal_name, sub: `Day by day, as ${esc(systems)} reported it${d.fetched_at ? ` · ${esc(fmtTime(d.fetched_at))}` : ""}`, body});
  if (days.length) columnChart($("#dChart", dr), days);
}
