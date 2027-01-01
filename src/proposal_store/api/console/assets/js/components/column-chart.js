/** A single-series column chart with a hairline grid and a tooltip per column. */

import { $, $$, esc, fmtDate, fmtNum } from "../util.js";

/** A single-series column chart: one column per day, a hairline grid, a tooltip per column. */
export function columnChart(el, points){
  const W = 560, H = 180, L = 44, B = 22, T = 8;
  const max = Math.max(...points.map(p => p[1]), 1);
  const step = 10 ** Math.floor(Math.log10(max)); const top = Math.ceil(max / step) * step;
  const slot = (W - L) / points.length; const bw = Math.max(2, Math.min(24, slot - 2));
  const y = v => T + (H - T - B) * (1 - v / top);
  const ticks = [0, top / 2, top];
  const svg = `<svg viewBox="0 0 ${W} ${H}" width="100%" role="img" aria-label="Impressions per day">
    ${ticks.map(v => `<line x1="${L}" x2="${W}" y1="${y(v)}" y2="${y(v)}" stroke="var(--line)" stroke-width="1"/><text x="${L - 6}" y="${y(v) + 4}" text-anchor="end" font-size="10.5" fill="var(--muted)">${new Intl.NumberFormat("en-US", {notation:"compact", maximumFractionDigits:1}).format(v)}</text>`).join("")}
    ${points.map(([day, v], i) => { const x = L + i * slot + (slot - bw) / 2, h = Math.max(0, H - B - y(v)), r = Math.min(4, bw / 2, h);
      return `<path class="col" tabindex="0" data-i="${i}" fill="var(--info)" d="M${x},${H - B} v${-(h - r)} q0,${-r} ${r},${-r} h${bw - 2 * r} q${r},0 ${r},${r} v${h - r} z"/>`; }).join("")}
    <text x="${L}" y="${H - 6}" font-size="10.5" fill="var(--muted)">${esc(fmtDate(points[0][0] + "T12:00:00"))}</text>
    <text x="${W}" y="${H - 6}" font-size="10.5" fill="var(--muted)" text-anchor="end">${esc(fmtDate(points[points.length - 1][0] + "T12:00:00"))}</text></svg>
    <div class="tip" hidden><b></b><span></span></div>`;
  el.innerHTML = svg;
  const tip = $(".tip", el);
  const show = (node, e) => {
    const [day, v] = points[Number(node.dataset.i)];
    $("b", tip).textContent = `${fmtNum(v)} impressions`; $("span", tip).textContent = fmtDate(day + "T12:00:00");
    tip.hidden = false;
    const box = el.getBoundingClientRect(), b = node.getBoundingClientRect();
    tip.style.left = `${Math.min(box.width - 150, Math.max(0, b.left - box.left + b.width / 2 - 70))}px`; tip.style.top = `${Math.max(0, b.top - box.top - 52)}px`;
  };
  $$(".col", el).forEach(c => { c.onpointerenter = e => show(c, e); c.onfocus = e => show(c, e); c.onpointerleave = c.onblur = () => { tip.hidden = true; }; });
}
