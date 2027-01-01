/** Short status messages in the corner. */

import { $ } from "../util.js";

export function toast(msg, bad = false){
  const t = document.createElement("div");
  t.className = "toast" + (bad ? " bad" : ""); t.textContent = msg;
  $("#toasts").append(t); setTimeout(() => t.remove(), bad ? 6000 : 3200);
}
