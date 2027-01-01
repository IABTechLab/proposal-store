/** Reads a catalog the seller pastes or picks from a file: JSON, or CSV with a header row. */

const NUMBERS = ["addressable_scale", "delta_cpm", "delta_flat", "delta_pct"];
const TAXONOMY = {taxonomy: "taxonomy", taxonomy_version: "version", taxonomy_id: "id"};
export const CSV_COLUMNS = ["id", "name", ...Object.keys(TAXONOMY), "provenance", ...NUMBERS, "buyers"];

/** The entries in the text and what each adds to the rate. Throws an Error that says which row or column to fix. */
export function parseEntries(text){
  const t = String(text).replace(/^﻿/, "").trim();
  if (!t) throw new Error("Paste the entries, or choose a file.");
  if (!/^[[{]/.test(t)) return priced(fromCsv(t));
  let data;
  try { data = JSON.parse(t); } catch (e) { throw new Error(`The JSON does not parse: ${e.message}`); }
  const entries = Array.isArray(data) ? data : data.entries;
  if (!Array.isArray(entries) || !entries.length) throw new Error("The JSON must be a list of entries.");
  return priced(entries, data.pricing);
}

/** The store keeps prices beside the entries: {entries, pricing: {id: {delta_cpm}}}. */
function priced(entries, pricing = {}){
  const out = {entries: [], pricing: {...pricing}};
  for (const {delta_cpm, delta_flat, delta_pct, ...e} of entries) {
    const price = Object.fromEntries(Object.entries({delta_cpm, delta_flat, delta_pct}).filter(([, v]) => v != null));
    if (Object.keys(price).length) out.pricing[e.id] = price;
    out.entries.push(e);
  }
  return out;
}

function fromCsv(text){
  const [head, ...rows] = csvRows(text);
  const cols = head.map(c => c.trim().toLowerCase());
  const unknown = cols.filter(c => !CSV_COLUMNS.includes(c));
  if (unknown.length) throw new Error(`Unknown column ${unknown.join(", ")}. Use ${CSV_COLUMNS.join(", ")}.`);
  for (const need of ["id", "name"]) if (!cols.includes(need)) throw new Error(`The header row needs an ${need} column.`.replace("an name", "a name"));
  if (!rows.length) throw new Error("There are no entries under the header row.");
  return rows.map((cells, i) => {
    const row = i + 2;
    if (cells.length > cols.length) throw new Error(`Row ${row} has more cells than the header.`);
    const entry = {}, ref = {};
    cols.forEach((col, n) => {
      const v = (cells[n] ?? "").trim();
      if (!v) return;
      if (NUMBERS.includes(col)) { entry[col] = Number(v); if (!Number.isFinite(entry[col])) throw new Error(`Row ${row}: ${col} must be a number, not "${v}".`); }
      else if (col in TAXONOMY) ref[TAXONOMY[col]] = v;
      else if (col === "buyers") entry.buyers = v.split(";").map(s => s.trim()).filter(Boolean);
      else entry[col] = v;
    });
    if (!entry.id || !entry.name) throw new Error(`Row ${row} needs an id and a name.`);
    if (Object.keys(ref).length) {
      if (Object.keys(ref).length < 3) throw new Error(`Row ${row}: give taxonomy, taxonomy_version and taxonomy_id together.`);
      entry.taxonomy_ref = ref;
    }
    return entry;
  });
}

/** CSV into rows of cells: quoted cells may hold commas, line breaks and "" for a quote. */
function csvRows(text){
  const rows = []; let row = [], cell = "", quoted = false;
  const endRow = () => { row.push(cell); if (row.some(c => c.trim())) rows.push(row); row = []; cell = ""; };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) { if (c !== '"') cell += c; else if (text[i + 1] === '"') { cell += c; i++; } else quoted = false; }
    else if (c === '"') quoted = true;
    else if (c === ",") { row.push(cell); cell = ""; }
    else if (c === "\n") endRow();
    else if (c !== "\r") cell += c;
  }
  if (quoted) throw new Error("A quoted cell is never closed.");
  endRow();
  return rows;
}
