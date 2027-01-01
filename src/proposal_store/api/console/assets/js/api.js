/** The admin API: the operator key (kept for this tab only), calls, errors and the connect dialog. */

import { toast } from "./components/toast.js";
import { $, esc, store } from "./util.js";

export let KEY = null;
/** What to run once an operator key is entered (the app sets it to its boot). */
let connected = () => {};
export function onConnect(fn){ connected = fn; }

try { KEY = sessionStorage.getItem("ps-key"); } catch {}

export async function api(path, opts = {}){
  if (!KEY) { connect(); throw new Error("not connected"); }
  const res = await fetch(path, {method: opts.method || "GET", headers: {"authorization": "Bearer " + KEY, ...(opts.body ? {"content-type":"application/json"} : {})}, body: opts.body ? JSON.stringify(opts.body) : undefined});
  const data = res.status === 204 ? {} : await res.json().catch(() => ({}));
  if (res.status === 401) { KEY = null; connect("That key was not accepted."); throw new Error("unauthorized"); }
  if (!res.ok) {
    const problems = data.details?.problems?.join("; ");
    const detail = Array.isArray(data.detail) ? data.detail.map(d => `${(d.loc||[]).slice(1).join(".")}: ${d.msg}`).join("; ") : data.detail;
    throw new Error(problems || data.message || detail || `HTTP ${res.status}`);
  }
  return data;
}

export async function act(fn, ok){ try { const r = await fn(); if (ok) toast(ok); return r; } catch (e) { if (e.message !== "not connected" && e.message !== "unauthorized") toast(e.message, true); throw e; } }

export function connect(msg){
  if ($("#connect")) return;
  const m = document.createElement("div");
  m.className = "modal"; m.id = "connect";
  m.innerHTML = `<form><h3 style="font-size:19px">Connect to this store</h3>
    <p class="muted" style="font-size:13.5px">Paste an operator key. <span class="mono">proposal-store serve</span> prints one on first run, or run <span class="mono">proposal-store create-operator-key</span>.</p>
    <div class="fld"><label for="opkey">Operator key</label><input id="opkey" class="mono" autocomplete="off" placeholder="ps_o_…" required></div>
    ${msg ? `<p class="err">${esc(msg)}</p>` : ""}
    <div class="row" style="justify-content:flex-end"><button class="btn btn-brand" type="submit">Connect</button></div></form>`;
  document.body.append(m);
  $("#opkey").focus();
  $("form", m).onsubmit = e => { e.preventDefault(); KEY = $("#opkey").value.trim(); try { sessionStorage.setItem("ps-key", KEY); } catch {} m.remove(); connected(); };
}

$("#keyBtn").onclick = () => { KEY = null; try { sessionStorage.removeItem("ps-key"); } catch {} connect(); };
