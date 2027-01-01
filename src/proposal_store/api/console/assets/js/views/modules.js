/** Settings, Modules: what is added to the store, and where each one's work shows up. */

import { act, api } from "../api.js";
import { refreshCounts } from "../app.js";
import { badge, esc } from "../util.js";

const AGENTS = {rules: "Simple rules", claude: "Claude", http: "Your own"};
/** Who answers a request: a person, the agent once a person says yes, or the agent. */
const ANSWERS = [["off", "A person"], ["suggest", "Agent, you approve"], ["issue", "Agent"]];
const JOBS = {
  audiences: {name: "Audiences", at: ["lines", "Book"], open: "audiences"},
  creatives: {name: "Creative", at: ["approvals", "Execute"], open: "creative"},
};

export async function viewModules(main){
  const {store} = await api("/admin/v1/overview"), on = store.modules;
  const ours = Object.entries(JOBS).map(([key, j]) => ({...j, using: "Built in", on: on.includes(key)}));
  const agent = {name: "Agent", using: AGENTS[store.agent] || store.agent, at: ["requests", "Requests"], on: !!store.agent, answers: store.agent_mode};
  // anything else was added by the publisher's own team
  const added = on.filter(key => !JOBS[key]).map(key => ({name: key, using: "Your own", on: true}));
  main.innerHTML = `<div class="wrap page"><h2 class="sr">Modules</h2><div class="tbl-wrap"><table class="partners">
    <thead><tr><th>Module</th><th>Using</th><th>Shows up in</th><th>Status</th></tr></thead><tbody>
    ${[...ours, agent, ...added].map(m => `<tr><td>${m.open && m.on ? `<a class="t" href="#${m.open}">${esc(m.name)}</a>` : `<span class="t">${esc(m.name)}</span>`}</td>
      <td>${m.on ? esc(m.using) : `<span class="muted">—</span>`}</td><td>${m.at ? `<a href="#${m.at[0]}">${m.at[1]}</a>` : ""}</td>
      <td>${m.on && m.answers ? `<select id="mAgent" aria-label="Who answers requests">${ANSWERS.map(([v, name]) => `<option value="${v}"${v === m.answers ? " selected" : ""}>${name}</option>`).join("")}</select>` : m.on ? badge("ok", "On") : `<span class="muted">Off</span>`}</td></tr>`).join("")}</tbody></table></div></div>`;
  const pick = document.getElementById("mAgent");
  if (pick) pick.onchange = async () => { try { await act(() => api("/admin/v1/agent-mode", {method: "PUT", body: {mode: pick.value}}), "Saved"); } catch { /* act said why */ } await refreshCounts(); viewModules(main); };
}
