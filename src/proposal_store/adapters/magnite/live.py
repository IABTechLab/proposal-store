"""The live Magnite ClearLine client: its Deals API, signed in with a ClearLine user.

ClearLine takes a deal's id, price and type, and a note. It has no fields for dates, buyer, impressions
or targeting, so those go in the note, and the deal is made switched off unless the connection says
otherwise: a person sets the rest in ClearLine and switches it on.
"""

from __future__ import annotations

from typing import Any

import httpx

from ...errors import AdapterError
from ..deals import Deal, Sent, targeting_by_hand
from ..http_api import JsonApi, Token

HOST = "https://console.clearline.magnite.com"
DEALS = "/api/v1/clearline_deals"
AUCTION = {
    "programmatic_guaranteed": "pg",
    "preferred_deal": "fixed_price",
    "private_auction": "auction_price",
}


class LiveClearLine:
    def __init__(
        self,
        email: str,
        password: str,
        active: bool = False,
        http: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._login = {"email": email, "password": password}
        self.active = active
        self.token = Token(self._sign_in)
        self.api = JsonApi("Magnite", HOST, self._headers, http, self.token.forget)

    async def _sign_in(self) -> tuple[str, float]:
        body = await self.api.call("POST", "/api/v0/auth", signed=False, json=self._login)
        token = (body or {}).get("token")
        if not token:
            raise AdapterError("Magnite did not accept the sign-in")
        return str(token), 7200

    async def _headers(self) -> dict[str, str]:
        return {"authorization": await self.token(), "accept": "*/*"}

    async def ping(self) -> None:
        await self.token()

    def check(self, deal: Deal) -> None:
        if deal.currency != "USD":
            raise AdapterError(f"{deal.line_item_id}: ClearLine deals are in USD, not {deal.currency}")

    async def find(self, deal: Deal) -> Sent | None:
        return None  # ClearLine has no way to look a deal up by its external id

    @staticmethod
    def _note(deal: Deal) -> str:
        parts = [
            f"{deal.start} to {deal.end}",
            f"{deal.units:,} impressions",
            f"buyer {deal.buyer}" + (f", seat {', '.join(deal.seats)}" if deal.seats else ""),
            f"advertiser {deal.advertiser}",
            *targeting_by_hand(deal),
        ]
        return "; ".join(parts)

    def _setting(self, deal: Deal) -> dict[str, Any]:
        return {
            "external_deal_id": deal.deal_id,
            "auction_type": AUCTION[deal.mechanism],
            "gross_rate": f"{deal.price:.2f}",
        }

    async def create(self, deal: Deal) -> Sent:
        made = await self.api.call(
            "POST",
            DEALS,
            json={
                "is_active": self.active,
                "name": deal.name,
                "note": self._note(deal),
                "deal_setting_attributes": self._setting(deal),
            },
        )
        by_hand = ("dates", "buyer", "impressions", *targeting_by_hand(deal))
        return Sent(str(made["id"]), deal.deal_id, by_hand + (() if self.active else ("switch it on",)))

    async def finish(self, sent: Sent, deal: Deal) -> None:
        return None

    async def change(self, deal_ref: str, deal: Deal) -> None:
        """The price and the note; a change of dates or impressions is in the note only."""
        path = f"{DEALS}/{deal_ref}"
        now = await self.api.call("GET", path)
        setting = {"id": now["deal_setting"]["id"], **self._setting(deal)}
        await self.api.call("PUT", path, json={"note": self._note(deal), "deal_setting_attributes": setting})

    async def stop(self, deal_ref: str) -> None:
        await self.api.call("PUT", f"{DEALS}/{deal_ref}", json={"is_active": False})
