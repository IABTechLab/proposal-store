"""What a caller with a Buyer Passport may see of a proposal issued to it.

Each line is answered at one of three levels (Buyer Passport § 3). The seller chooses which kind of
confirmation gets which; these are the defaults:

* **client**: the proposal as issued. The client has confirmed the buyer, or is the buyer.
* **list**: the template's own terms at list rates. The buyer says it acts for the client.
* **none**: the product without prices. No client is named, or the line is outside what the client's
  confirmation covers (§ 4.3).

A proposal for another client of the same buyer does not exist to the caller. A marketplace
signs in with a key and sees what it is sent.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ..errors import Forbidden
from ..models import CustomRequest, LineItem, Principal, Proposal, Settable
from ..passport import Passport, PassportScope, Rates


def concerns(passport: Passport, issued_to: dict[str, Any]) -> bool:
    """Whether a proposal is about the client in the proof: it names that client, or names nobody."""
    named = ((issued_to.get("advertiser") or {}).get("domain") or "").lower()
    client = passport.client.domain if passport.client else passport.buyer.domain
    return named in ("", client)


def asked_with(passport: Passport, request: CustomRequest) -> bool:
    """Whether a custom request was sent with a passport for the same client. One with no proof on record
    proved no client, so a passport does not show it. One that named no client yet is any of its clients',
    until the seller or the buyer names one."""
    client = passport.client.domain if passport.client else None
    return request.proof_level is not None and request.client_domain in (None, client)


def rates(passport: Passport, issued_to: dict[str, Any], line: LineItem, at: datetime) -> Rates:
    return passport.unlocks if covers(passport.scope, issued_to, line, at) else "none"


def unproven(passport: Passport) -> Forbidden:
    """Why a buyer this seller doesn't trust yet can't go on, and what would change that."""
    if passport.confirmed:
        return Forbidden(
            "this seller needs more than an email confirmation: ask the client to prove its domain in the "
            "Agent Registry",
            reason="stronger_proof_needed",
            level=passport.level,
        )
    return Forbidden(
        "the client has not confirmed that you buy for it; ask it to confirm you in the Agent Registry",
        reason="client_not_confirmed",
        level=passport.level,
    )


def covers(scope: PassportScope | None, issued_to: dict[str, Any], line: LineItem, at: datetime) -> bool:
    """Whether the link covers this line. What the line does not say is not covered (§ 4.3)."""
    if scope is None:
        return True
    if scope.channels and line.channel not in scope.channels:
        return False
    if scope.period and scope.period.start and at < scope.period.start:
        return False
    if scope.period and scope.period.end and at >= scope.period.end:
        return False
    if scope.countries:
        sold = countries(line)
        if not sold or not sold <= set(scope.countries):
            return False
    if scope.brands:  # a proposal names a company, so only a brand with that company's domain matches
        named = ((issued_to.get("advertiser") or {}).get("domain") or "").lower()
        return bool(named) and any(b.domain == named for b in scope.brands)
    return True


def countries(line: LineItem) -> set[str]:
    """Every country a line can run in. Empty when it does not say, or says it another way."""
    allowed = line.geo.allowed if isinstance(line.geo, Settable) else line.geo
    found: set[str] = set()
    for entry in allowed if isinstance(allowed, list) else []:
        entry = entry if isinstance(entry, dict) else {}
        if entry.get("type") in ("country", "region"):
            found |= {str(v)[:2].upper() for v in entry.get("values") or []}
        elif entry.get("country"):
            found.add(str(entry["country"]).upper())
        else:
            return set()
    return found


def may_deal(
    who: Principal, proposal: Proposal, issued_to: dict[str, Any], at: datetime, line_ids: list[str]
) -> None:
    """Pricing, holding, negotiating and buying need the client's confirmation for every line involved."""
    if who.passport is None:
        return
    lines = [li for li in proposal.line_items if not line_ids or li.line_item_id in line_ids]
    short = [li.line_item_id for li in lines if rates(who.passport, issued_to, li, at) != "client"]
    if not short:
        return
    if who.passport.trusted:
        raise Forbidden(
            "the client's confirmation does not cover these lines", reason="outside_scope", lines=short
        )
    raise unproven(who.passport)
