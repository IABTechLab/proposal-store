/** Workflow: what happens after a buyer accepts. Approvals and systems in the seller's order, each set in its own row. */

import { act, api } from "../api.js";
import { $, $$, CHANNEL_NAMES, esc } from "../util.js";
import { nextConnection, ROLES, saveConnection, settingInput } from "./connections.js";

const LIMITS = [[null, "No time limit"], [4, "Within 4 hours"], [24, "Within 24 hours"], [48, "Within 48 hours"], [72, "Within 3 days"], [168, "Within a week"]];

export async function viewWorkflow(main){
  const flow = await api("/admin/v1/workflow"), {steps, connections, types} = flow;
  const conn = s => connections.find(c => c.connection_id === s.connection_id), typeOf = c => types.find(t => t.key === c.type);
  const books = s => s.kind === "system" && !conn(s)?.every_order;
  const sends = s => s.kind === "system" && !!s.connection_id && ["ssp", "file"].includes(typeOf(conn(s))?.role), commits = s => books(s) || sends(s);
  const off = connections.filter(c => !c.active && typeOf(c) && typeOf(c).role !== "file");
  // an approval cannot come after a system that books, an SSP or a file follows them all, and the .env system stays put
  const canSwap = i => { const a = steps[i], b = steps[i + 1]; return !!a && !!b && ![a, b].some(s => s.kind === "system" && !s.connection_id) && !(a.kind === "approval" && commits(b)) && !(sends(b) && !sends(a)) && !(sends(a) && !sends(b)); };

  const gets = (s, i) => {
    if (s.kind === "approval") return `<div class="when"><select id="w-${i}" data-when="${i}" aria-label="Orders ${esc(s.name)} approves"><option value="all">Every order</option><option value="over"${s.over == null ? "" : " selected"}>Orders from</option></select>${s.over == null ? "" : `<label>$<input class="mini" type="number" min="0" step="any" data-over="${i}" value="${s.over}" aria-label="Smallest order ${esc(s.name)} approves"></label>`}</div>`;
    const c = conn(s);
    if (!c) return "Everything else";
    if (typeOf(c)?.role === "crm") return "Every order";
    if (sends(s)) return esc(typeOf(c).gets);
    const said = c.every_order ? "Every order" : [...c.channels.map(ch => CHANNEL_NAMES[ch] || ch), ...(c.default ? [c.channels.length ? "everything else" : "Everything else"] : [])].join(", ");
    const taken = ch => connections.find(o => o.active && o !== c && o.channels.includes(ch));
    return `<details class="fmenu dd" data-dd="${esc(c.connection_id)}"><summary id="g-${i}"><span class="ddsay">${said ? esc(said) : `<span class="muted">Choose channels</span>`}</span></summary><div class="fpanel">
      ${typeOf(c)?.role === "oms" ? `<label><input type="checkbox" data-every="${i}"${c.every_order ? " checked" : ""}>Every order</label>` : ""}
      ${c.every_order ? "" : `<label><input type="checkbox" data-rest="${i}"${c.default ? " checked" : ""}>Everything else</label>${Object.entries(CHANNEL_NAMES).map(([ch, name]) => `<label><input type="checkbox" data-ch="${i}" value="${ch}"${c.channels.includes(ch) ? " checked" : ""}>${esc(name)}${taken(ch) ? `<span class="n">${esc(taken(ch).name)}</span>` : ""}</label>`).join("")}`}</div></details>`;
  };
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Workflow</h2>
    <div class="toolbar"><details class="fmenu"><summary class="btn btn-brand" id="newStep">+ New</summary><div class="fpanel">
      <button data-new="">Approval</button>${Object.entries(ROLES).map(([role, name]) => { const own = off.filter(c => typeOf(c).role === role); return own.length ? `<fieldset><legend>${name}</legend>${own.map(c => `<button data-on="${esc(c.connection_id)}">${esc(c.name)}</button>`).join("")}</fieldset>` : ""; }).join("")}
      <fieldset><legend>File</legend>${types.filter(t => t.role === "file").map(t => `<button data-new="${esc(t.key)}">${esc(t.label)}</button>`).join("")}</fieldset>
      <fieldset><a href="#connections">Connect a system</a></fieldset></div></details></div>
    <div class="tbl-wrap flow"><table><thead><tr><th></th><th>After a buyer accepts</th><th>Orders</th><th></th><th></th></tr></thead><tbody>
    ${steps.map((s, i) => { const c = conn(s), name = s.kind === "approval" ? s.name : c?.name || s.label;
      return `<tr><td class="num">${i + 1}</td>
        <td>${s.kind === "system" ? c && typeOf(c)?.role === "file" ? esc(name) : `${books(s) ? "Book in" : sends(s) ? "Send to" : "Record in"} ${esc(name)}` : `<label class="wname"><span>Approval by</span><input data-name="${i}" value="${esc(name)}" maxlength="60" aria-label="Name of step ${i + 1}"></label>`}</td>
        <td>${gets(s, i)}</td>
        <td>${c && typeOf(c)?.role === "file" ? typeOf(c).fields.map(f => settingInput(c, f, `data-cfg="${i}" aria-label="${esc(f.label)}"${f.choices?.length ? "" : ` placeholder="${esc(f.label)}"`}`)).join("") : c ? `<a class="note" href="#connections/${encodeURIComponent(c.connection_id)}">${c.mode === "live" ? "Live" : "Sandbox"}</a>` : s.kind === "system" ? `<span class="muted">Set in .env</span>` : `<select id="h-${i}" data-hours="${i}" aria-label="Time ${esc(name)} has to answer">${(LIMITS.some(([h]) => h === s.hours) ? LIMITS : [...LIMITS, [s.hours, `Within ${s.hours} hours`]]).map(([h, word]) => `<option value="${h ?? ""}"${h === s.hours ? " selected" : ""}>${word}</option>`).join("")}</select>`}</td>
        <td class="num"><div class="row wact">${s.kind === "system" && !c ? "" : `<button class="icon-btn" id="u-${i}" data-swap="${i - 1}" aria-label="Move ${esc(name)} up"${canSwap(i - 1) ? "" : " disabled"}>↑</button><button class="icon-btn" id="d-${i}" data-swap="${i}" aria-label="Move ${esc(name)} down"${canSwap(i) ? "" : " disabled"}>↓</button><button class="icon-btn" data-drop="${i}" aria-label="Remove ${esc(name)}">×</button>`}</div></td></tr>`; }).join("")}
    </tbody></table></div></div>`;

  /** Draws the page again, keeping the open dropdown and the keyboard's place. */
  const again = async () => {
    const id = document.activeElement?.id, dd = $("details.dd[open]", main)?.dataset.dd;
    await viewWorkflow(main);
    if (dd) { const d = $$("details.dd", main).find(x => x.dataset.dd === dd); if (d) d.open = true; }
    if (id) document.getElementById(id)?.focus();
  };
  /** Runs a change, then shows what the store now holds, also when it was refused. */
  const change = async (job, said = "Saved") => { try { await act(job, said); } catch { /* act said why */ } await again(); };
  const saveSteps = list => api("/admin/v1/workflow", {method: "PUT", body: {steps: list.map(({label, ...s}) => s)}});
  const saveConn = saveConnection;
  const step = (i, edits) => saveSteps(steps.map((s, n) => n === i ? {...s, ...edits} : s));

  $$("[data-name]", main).forEach(el => el.onchange = () => { const i = +el.dataset.name, name = el.value.trim(); if (name) change(() => step(i, {name})); else el.value = steps[i].name; });
  $$("[data-when]", main).forEach(el => el.onchange = () => change(() => step(+el.dataset.when, {over: el.value === "over" ? 10000 : null})));
  $$("[data-over]", main).forEach(el => el.onchange = () => change(() => step(+el.dataset.over, {over: Math.max(0, +el.value || 0)})));
  $$("[data-hours]", main).forEach(el => el.onchange = () => change(() => step(+el.dataset.hours, {hours: +el.value || null})));
  $$("[data-swap]", main).forEach(b => b.onclick = () => { const i = +b.dataset.swap, list = [...steps]; [list[i], list[i + 1]] = [list[i + 1], list[i]]; change(() => saveSteps(list)); });
  $$("[data-drop]", main).forEach(b => b.onclick = () => { const s = steps[+b.dataset.drop], c = conn(s);
    if (!c) return change(() => saveSteps(steps.filter(x => x !== s)), "Removed");
    if (typeOf(c).role === "file" && !c.in_use) return change(() => api(`/admin/v1/connections/${encodeURIComponent(c.connection_id)}`, {method: "DELETE"}), "Removed");
    change(() => saveConn(c, {active: false, default: false}), "Removed"); });
  $$("[data-every]", main).forEach(el => el.onchange = () => { const c = conn(steps[+el.dataset.every]); change(() => saveConn(c, {every_order: el.checked})); });
  $$("[data-rest]", main).forEach(el => el.onchange = () => change(() => saveConn(conn(steps[+el.dataset.rest]), {default: el.checked})));
  $$("[data-ch]", main).forEach(el => el.onchange = () => { const c = conn(steps[+el.dataset.ch]), ch = el.value, other = el.checked && connections.find(o => o.active && o !== c && o.channels.includes(ch));
    change(async () => { if (other) await saveConn(other, {channels: other.channels.filter(x => x !== ch)}); return saveConn(c, {channels: el.checked ? [...c.channels, ch] : c.channels.filter(x => x !== ch)}); }); });
  $$("[data-cfg]", main).forEach(el => el.onchange = () => { const c = conn(steps[+el.dataset.cfg]), config = {...c.config, [el.dataset.field]: el.value.trim()}; change(() => saveConn(c, {config: Object.fromEntries(Object.entries(config).filter(([, v]) => v))})); });
  $$("[data-on]", main).forEach(b => b.onclick = () => { const c = connections.find(x => x.connection_id === b.dataset.on), on = connections.filter(x => x.active);
    change(() => saveConn(c, {active: true, channels: c.channels.filter(ch => !on.some(o => o.channels.includes(ch))), default: !c.every_order && !on.some(o => o.default)}), "Added"); });
  $$("[data-new]", main).forEach(b => b.onclick = () => {
    const t = types.find(x => x.key === b.dataset.new);
    if (!t) { const i = steps.findIndex(commits), n = i < 0 ? steps.length : i; return change(() => saveSteps([...steps.slice(0, n), {step_id: `stp_${crypto.getRandomValues(new Uint32Array(2)).join("")}`, kind: "approval", name: "Approver", over: null, connection_id: null}, ...steps.slice(n)]), "Added"); }
    const old = connections.find(c => !c.active && c.type === t.key);  // used before, then taken out
    change(() => saveConn(old || nextConnection(t, connections), {active: true}), "Added");
  });
}
