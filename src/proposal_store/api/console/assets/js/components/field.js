/** What a field holds: whether it says anything, without its empty keys, and as a line of text. */

import { duration, taxonomy } from "../util.js";

const isObject = v => v !== null && typeof v === "object" && !Array.isArray(v);

/** Whether a field says anything. false and 0 do; null, "", [] and {} do not. */
export const isSet = v => v != null && v !== "" && (typeof v !== "object" || Object.values(v).some(isSet));

/** A value without the keys it leaves empty. */
export const compact = v => Array.isArray(v) ? v.filter(isSet).map(compact) : isObject(v) ? Object.fromEntries(Object.entries(v).filter(([, x]) => isSet(x)).map(([k, x]) => [k, compact(x)])) : v;

/** A value as one line of text. */
export function show(v){
  if (Array.isArray(v)) return v.map(show).join(", ");
  if (isObject(v)) return v.taxonomy ? taxonomy(v) : Object.entries(v).filter(([, x]) => isSet(x)).map(([k, x]) => `${k}: ${isObject(x) && !x.taxonomy ? `{ ${show(x)} }` : show(x)}`).join(", ");
  if (typeof v === "string" && /^P[\dYMWDTHS]*\d[YMWDHS]$/.test(v)) return `${v} (${duration(v)})`;
  return String(v);
}
