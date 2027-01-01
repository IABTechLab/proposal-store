/** Settings, Buyer Passport: what a buyer sees, by who says it buys for the client. */

import { act, api } from "../api.js";
import { badge, esc } from "../util.js";

const PROOF = [["declared", "The agency only"], ["email", "The client, by email"], ["domain", "The client, with its domain proved"]];
const SEES = [["client", "Their prices, and can buy"], ["list", "List prices"], ["none", "No prices"]];
const LISTED = {listed: ["ok", "Listed"], not_listed: ["pending", "Not listed"], other_address: ["failed", "Listed with another address"]};
const DOWN = [["false", "Wait"], ["true", "Book it"]];

const pick = (id, label, options, now) => `<select data-set="${id}" aria-label="${esc(label)}">${options.map(([v, name]) => `<option value="${v}"${v === String(now) ? " selected" : ""}>${esc(name)}</option>`).join("")}</select>`;

export async function viewPassport(main){
  const {store} = await api("/admin/v1/overview"), s = store.passport ? await api("/admin/v1/passport") : null;
  if (!s) { main.innerHTML = `<div class="wrap page"><h2 class="sr">Buyer Passport</h2><div class="empty"><b>Buyer Passport is off</b></div></div>`; return; }
  const {access, sign_in: people} = s;
  const row = (name, value) => `<tr><td><span class="t">${name}</span></td><td>${value}</td></tr>`;
  main.innerHTML = `<div class="wrap page" style="display:grid;gap:20px"><h2 class="sr">Buyer Passport</h2>
    <div class="tbl-wrap"><table class="partners"><thead><tr><th>Who says they buy for the client</th><th>They see</th></tr></thead><tbody>
      ${PROOF.map(([id, name]) => row(name, pick(id, name, SEES, access[id]))).join("")}</tbody></table></div>
    <div class="tbl-wrap"><table class="partners"><thead><tr><th>Setup</th><th></th></tr></thead><tbody>
      ${row("Registry", esc(s.issuer))}
      ${row("If the registry is down, an agent's order", pick("book_when_registry_down", "If the registry is down, an agent's order", DOWN, access.book_when_registry_down))}
      ${row("Sign-in from Claude or ChatGPT", people.on ? people.missing ? badge("pending", esc(people.missing)) : badge("ok", "On") : `<span class="muted">Off</span>`)}
      ${people.on ? row("Address buyers connect to", `<span class="mono">${esc(people.address)}</span>`) + (people.domain ? row("Buyers can find you in the registry", `<span id="listing" role="status"><span class="muted">Checking…</span></span>`) : "") + row("Your public key", `<span class="mono">${esc(people.public_key)}</span>`) + row("Code from the registry", `<form id="sign" class="wname" style="display:flex;gap:8px"><input name="challenge" required maxlength="1000" autocomplete="off" aria-label="Code from the registry"><button class="btn">Sign</button></form><span class="mono" id="signature" role="status"></span>`) : ""}</tbody></table></div></div>`;
  const listing = main.querySelector("#listing");
  if (listing) api("/admin/v1/passport/listing").then(({state}) => {
    listing.innerHTML = `${badge(LISTED[state][0], LISTED[state][1])} ${state === "listed" ? "" : `<a href="${esc(s.issuer)}/passport-seller" target="_blank" rel="noopener">${state === "not_listed" ? "List it" : "Change it"}</a>`}`;
  }, e => { listing.textContent = e.message; });
  const form = main.querySelector("#sign");
  if (form) form.onsubmit = async e => {
    e.preventDefault();
    try { main.querySelector("#signature").textContent = (await act(() => api("/admin/v1/passport/signature", {method: "POST", body: {challenge: form.challenge.value}}), "Signed")).signature; } catch { /* act said why */ }
  };
  main.querySelectorAll("[data-set]").forEach(el => el.onchange = async () => {
    const value = el.dataset.set === "book_when_registry_down" ? el.value === "true" : el.value;
    try { await act(() => api("/admin/v1/passport", {method: "PUT", body: {...access, [el.dataset.set]: value}}), "Saved"); } catch { /* act said why */ }
    viewPassport(main);
  });
}
