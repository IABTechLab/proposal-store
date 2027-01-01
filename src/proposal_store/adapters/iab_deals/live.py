"""The live IAB Tech Lab Deals API client: the MCP tools of a server that implements it.

The server makes up its own deal id (`externalDealId`), and that is the one the buyer sees. A deal is
found again by its name, which ends with the store's deal id. With a provider set on the connection the
deal is also sent on to the buyer's seat there; the server then allows no more changes to it, only a
pause.
"""

from __future__ import annotations

from typing import Any

from ...errors import AdapterError
from ..deals import Deal, Sent, targeting_by_hand
from ..mcp_tools import McpTools
from .countries import ALPHA3

FIRST_PRICE, FIXED = 1, 3
AD_TYPES = {"display": [1], "video": [2], "ctv": [2], "linear": [2], "audio": [3], "native": [4]}
PAUSED = 1


class LiveDealsApi:
    def __init__(
        self,
        url: str,
        origin: str,
        seller: str,
        api_key: str | None = None,
        provider: str | None = None,
        server: Any = None,
    ) -> None:
        async def headers() -> dict[str, str]:
            return {"x-api-key": api_key} if api_key else {}

        self.tools = McpTools("The Deals API", url, headers, server)
        self.origin, self.seller, self.provider = origin, seller, provider

    async def _call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await self.tools.call(tool, arguments)
        if not isinstance(answer, dict) or not answer.get("success"):
            why = answer.get("error") if isinstance(answer, dict) else answer
            sent = answer.get("providerResponse") if isinstance(answer, dict) else None
            why = why or (sent or {}).get("message") or "no reason given"
            raise AdapterError(f"the Deals API refused {tool}: {str(why)[:300]}")
        return answer

    async def ping(self) -> None:
        await self._call("deals_list", {"page": 1, "pageSize": 1})

    def check(self, deal: Deal) -> None:
        if self.provider and not deal.seats:
            raise AdapterError("this buyer has no DSP seat on its account, and a deal needs one")

    def _countries(self, deal: Deal) -> list[str]:
        """Only when every place is a country; a region cannot be widened to one."""
        geo = deal.targeting.get("geo") or []
        return [ALPHA3[g] for g in geo] if all(g in ALPHA3 for g in geo) else []

    def _terms(self, deal: Deal) -> dict[str, Any]:
        terms: dict[str, Any] = {
            "name": deal.name,
            "dealFloor": deal.price,
            "currency": deal.currency,
            "startDate": f"{deal.start}T00:00:00Z",
            "endDate": f"{deal.end}T23:59:59Z",
            "guar": int(deal.mechanism == "programmatic_guaranteed"),
            "units": deal.units,
            "totalCost": deal.amount,
        }
        if self._countries(deal):
            terms["countries"] = self._countries(deal)
        return terms

    def _sent(self, deal: Deal, found: dict[str, Any]) -> Sent:
        taken = ("geo",) if self._countries(deal) else ()
        return Sent(
            str(found["id"]),
            str(found.get("externalDealId") or found["id"]),
            targeting_by_hand(deal, taken),
        )

    async def find(self, deal: Deal) -> Sent | None:
        for page in range(1, 1001):
            answer = await self._call("deals_list", {"page": page, "pageSize": 100})
            deals = answer.get("deals") or []
            for found in deals:
                if found.get("name") == deal.name:
                    return self._sent(deal, found)
            if len(deals) < 100:
                return None
        raise AdapterError("the Deals API has too many deals to look through")

    async def create(self, deal: Deal) -> Sent:
        body = {
            **self._terms(deal),
            "origin": self.origin,
            "seller": self.seller,
            "description": f"{deal.advertiser}, for {deal.buyer}"[:250],
            "priceType": FIRST_PRICE if deal.mechanism == "private_auction" else FIXED,
            "adTypes": AD_TYPES.get(deal.channel, []),
        }
        if deal.seats:
            body["wseat"] = deal.seats
        return self._sent(deal, (await self._call("deals_create", body))["deal"])

    async def finish(self, sent: Sent, deal: Deal) -> None:
        for seat in deal.seats if self.provider else []:
            await self._call("deals_send", {"dealId": sent.id, "providerId": self.provider, "seatId": seat})

    async def change(self, deal_ref: str, deal: Deal) -> None:
        await self._call("deals_update", {"id": deal_ref, **self._terms(deal)})

    async def stop(self, deal_ref: str) -> None:
        now = (await self._call("deals_status", {"dealId": deal_ref}))["deal"]
        if now.get("sellerStatus") != PAUSED:
            await self._call("deals_pause", {"dealId": deal_ref, "reason": "The order was cancelled"})
