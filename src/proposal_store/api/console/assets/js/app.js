/** The console: the hash router, the nav counts, and start-up. */

import "./theme.js";
import { api, onConnect } from "./api.js";
import { draw } from "./components/loader.js";
import { $, esc } from "./util.js";
import { viewApprovals } from "./views/approvals.js";
import { viewCatalogs } from "./views/catalogs.js";
import { viewConnections } from "./views/connections.js";
import { viewDiscover } from "./views/discover.js";
import { viewLine } from "./views/line.js";
import { viewLines } from "./views/lines.js";
import { viewPassport } from "./views/passport.js";
import { viewFiles } from "./views/files.js";
import { viewPartners } from "./views/partners.js";
import { viewModules } from "./views/modules.js";
import { viewProposal } from "./views/proposal.js";
import { viewProposals } from "./views/proposals.js";
import { viewRateCard } from "./views/ratecard.js";
import { viewRegistry } from "./views/registry.js";
import { viewRequests } from "./views/requests.js";
import { viewAudiences, viewBlocked, viewCreative, viewKeys } from "./views/setup.js";
import { viewTemplate } from "./views/template.js";
import { viewWorkflow } from "./views/workflow.js";

export const VIEWS = {lines: viewLines, line: viewLine, template: viewTemplate, proposals: viewProposals, proposal: viewProposal, catalogs: viewCatalogs, ratecard: viewRateCard, approvals: viewApprovals, requests: viewRequests, discover: viewDiscover, partners: viewPartners, workflow: viewWorkflow, connections: viewConnections, modules: viewModules, blocked: viewBlocked, audiences: viewAudiences, creative: viewCreative, registry: viewRegistry, passport: viewPassport, files: viewFiles, keys: viewKeys};

export const NAV = {line: "lines", template: "proposals", proposal: "proposals", audiences: "modules", creative: "modules"};

/** The header: one section per part of the Proposal Store, and named after it: the Distribution
    Engine, the Proposal Book and the Execution Gateway. */
export const SECTIONS = [
  {label: "Distribute", pages: [["partners", "Partners"], ["requests", "Requests"], ["discover", "Discover"]]},
  {label: "Book", pages: [["proposals", "Proposals"], ["lines", "Line items"], ["catalogs", "Catalogs"], ["ratecard", "Rate card"]]},
  {label: "Execute", pages: [["approvals", "Approvals"], ["workflow", "Workflow"]]},
];

/** The gear at the top right: what a seller sets up once. */
const SETTINGS = {pages: [["connections", "Connections"], ["modules", "Modules"], ["blocked", "Blocked categories"], ["registry", "Registry"], ["passport", "Buyer Passport"], ["files", "ads.txt"], ["keys", "Keys"]]};

let current = "proposals";

function counts(){
  return OV ? {approvals: OV.pending_approvals + OV.stuck_bookings + OV.open_problems, requests: OV.open_requests, partners: OV.pending_buyers} : {};
}

function badge(n){ return n ? ` <span class="count">${n}</span>` : ""; }

/** Draws the header's sections, with counts rolled up to each, and the active section's pages as tabs. */
export function renderNav(active = current){
  current = active;
  const n = counts();
  const section = [...SECTIONS, SETTINGS].find(s => s.pages.some(([id]) => id === active)) || SECTIONS[0];
  $("#nav").innerHTML = SECTIONS.map(s => {
    const total = s.pages.reduce((sum, [id]) => sum + (n[id] || 0), 0);
    return `<a href="#${s.pages[0][0]}"${s === section ? ' aria-current="true"' : ""}>${esc(s.label)}${badge(total)}</a>`;
  }).join("");
  if (section === SETTINGS) $("#settingsBtn").setAttribute("aria-current", "page"); else $("#settingsBtn").removeAttribute("aria-current");
  $("#subnav").innerHTML = section.pages.filter(([id]) => (id !== "passport" || OV?.store.passport || id === active) && (id !== "files" || OV?.store.seller_files || id === active)).map(([id, label]) =>
    `<a href="#${id}" data-nav="${id}"${id === active ? ' aria-current="page"' : ""}>${esc(label)}${badge(n[id])}</a>`).join("");
}

function pageFromHash(){
  const [name] = (location.hash.slice(1) || "proposals").split("/");
  const view = VIEWS[name] ? name : "proposals";
  return NAV[view] || view;
}

export let OV = null;

export async function route(){
  const [name, id] = (location.hash.slice(1) || "proposals").split("/");
  const view = VIEWS[name] ? name : "proposals";
  const active = NAV[view] || view;
  renderNav(active);
  if (await draw(main => VIEWS[view](main, id && decodeURIComponent(id)), failed)) window.scrollTo(0, 0);
}

/** What a page that did not load says. Nothing when the connect dialog is up, which says it already. */
const failed = e => e.message === "not connected" || e.message === "unauthorized" ? "" : `<div class="wrap page"><div class="empty"><b>Something went wrong</b>${esc(e.message)}</div></div>`;

/** Whether a page is holding edits nobody has saved: its save bar is showing. */
export const unsaved = () => $("#saveBar")?.hidden === false;

window.addEventListener("hashchange", e => {
  if (unsaved() && !confirm("Leave without saving your changes?")) history.replaceState(null, "", e.oldURL);
  else route();
});
window.addEventListener("beforeunload", e => { if (unsaved()) e.preventDefault(); });
onConnect(boot);

export async function refreshCounts(){
  OV = await api("/admin/v1/overview");
  $("#seller").textContent = OV.store.seller_name;
  renderNav();
}

export async function boot(){ if (await draw(refreshCounts, failed)) route(); }

renderNav(pageFromHash());
boot();
