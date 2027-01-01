"""One deal, in the fields each DSP's own deal has.

Lifted from the IAB Tech Lab seller agent's deal export (Apache-2.0, Green Mountain Systems AI Inc.). No
DSP has confirmed these as an upload format.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..deals import Deal

SHORT = {"programmatic_guaranteed": "PG", "preferred_deal": "PD", "private_auction": "PA"}


def trade_desk(deal: Deal, on: bool) -> dict[str, Any]:
    kind = {"PG": "ProgrammaticGuaranteed", "PD": "PreferredDeal", "PA": "PrivateAuction"}
    return {
        "DealId": deal.deal_id,
        "DealType": kind[SHORT[deal.mechanism]],
        "BidFloor": deal.price,
        "Currency": deal.currency,
        "Status": "Active" if on else "Inactive",
    }


def dv360(deal: Deal, on: bool) -> dict[str, Any]:
    units, nanos = divmod(round(deal.price * 1_000_000_000), 1_000_000_000)
    return {
        "dealId": deal.deal_id,
        "displayName": deal.name,
        "dealType": SHORT[deal.mechanism],
        "fixedCpm": {"currencyCode": deal.currency, "units": str(units), "nanos": nanos},
        "status": "ACCEPTED" if on else "PENDING",
    }


def amazon(deal: Deal, on: bool) -> dict[str, Any]:
    return {
        "dealId": deal.deal_id,
        "dealName": deal.name,
        "auctionType": "SECOND_PRICE" if deal.mechanism == "private_auction" else "FIXED_PRICE",
        "priceAmount": deal.price,
        "priceCurrency": deal.currency,
    }


def xandr(deal: Deal, on: bool) -> dict[str, Any]:
    return {
        "id": deal.deal_id,
        "name": deal.name,
        "type": SHORT[deal.mechanism],
        "floor_price": deal.price,
        "currency": deal.currency,
        "active": on,
    }


def other(deal: Deal, on: bool) -> dict[str, Any]:
    return {
        "deal_id": deal.deal_id,
        "name": deal.name,
        "type": deal.mechanism,
        "price": deal.price,
        "currency": deal.currency,
        "impressions": deal.units,
        "status": "active" if on else "cancelled",
    }


FORMATS: dict[str, tuple[str, Callable[[Deal, bool], dict[str, Any]]]] = {
    "": ("Any DSP", other),
    "ttd": ("The Trade Desk", trade_desk),
    "dv360": ("Display & Video 360", dv360),
    "amazon": ("Amazon DSP", amazon),
    "xandr": ("Xandr", xandr),
}
