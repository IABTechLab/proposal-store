/** What a buyer's passport proved, in words. */

import { badge } from "../util.js";

/** Strongest first. */
export const LEVELS = {own_brand: ["ok", "Own brand"], client_confirmed: ["ok", "Client confirmed"], agency_declared: ["pending", "Client not confirmed"], company_verified: ["pending", "Company verified"]};
const HOW = {email: "Confirmed by email", domain: "Confirmed by client"};
export const level = p => p.level === "client_confirmed" && HOW[p.confirmed_by] ? badge("ok", HOW[p.confirmed_by]) : badge(...(LEVELS[p.level] || ["pending", p.level]));

/** Whether an order was signed with a Buyer Passport, and what that proved. */
export const verified = s => !s ? `<span class="note">No passport</span>` : s.matches ? level(s) : badge("failed", "Doesn't match");
