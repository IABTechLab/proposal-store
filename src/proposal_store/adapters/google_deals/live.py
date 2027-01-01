"""The live Google Ad Manager deals client: the REST API v1, with the service account GAM already uses.

A private auction holds one deal here. Google makes up the deal id (`externalDealId`), so the buyer bids
on that one. Neither object has room for the store's id, so the auction's name ends with it, and a retry
finds the auction by that name. A deal cannot be cancelled through the API: stopping one ends it now.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from ...errors import AdapterError
from ..deals import Deal, Sent, targeting_by_hand
from ..gam.live import ServiceAccount
from ..http_api import JsonApi

HOST = "https://admanager.googleapis.com/v1"
PAGE = 500
OVER = {"CANCELED", "COMPLETED"}


class LiveGoogleDeals:
    def __init__(
        self, network_code: str, account: ServiceAccount, http: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.account = account
        self.network = f"networks/{network_code}"
        self.api = JsonApi("Google Ad Manager", HOST, self._headers, http)
        self._zone: ZoneInfo | None = None

    async def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {await self.account.token()}"}

    async def _pages(self, kind: str, key: str, filter: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"pageSize": PAGE, **({"filter": filter} if filter else {})}
        found: list[dict[str, Any]] = []
        while True:
            body = await self.api.call("GET", f"/{self.network}/{kind}", params=params) or {}
            found += body.get(key) or []
            if not body.get("nextPageToken"):
                return found
            params["pageToken"] = body["nextPageToken"]

    async def ping(self) -> None:
        await self._timezone()

    async def _timezone(self) -> ZoneInfo:
        if self._zone is None:
            body = await self.api.call("GET", f"/{self.network}")
            try:
                self._zone = ZoneInfo(body["timeZone"])
            except (KeyError, ZoneInfoNotFoundError):
                raise AdapterError("Google Ad Manager did not give the network's time zone") from None
        return self._zone

    def check(self, deal: Deal) -> None:
        if not deal.seats:
            raise AdapterError("this buyer has no DSP seat on its account, and a deal needs one")
        if not deal.inventory or not all(i.isdecimal() for i in deal.inventory):
            raise AdapterError(f"{deal.line_item_id}: a Google deal needs the line's ad units in Ad Manager")

    async def _buyer(self, seats: list[str]) -> str:
        buyers = [
            b
            for b in await self._pages("programmaticBuyers", "programmaticBuyers")
            if str(b.get("buyerAccountId")) in seats or str(b.get("partnerClientId")) in seats
        ]
        if len(buyers) != 1:
            named = ", ".join(b.get("displayName", "") for b in buyers)
            problem = f"more than one buyer ({named})" if buyers else "no buyer"
            raise AdapterError(f"Google Ad Manager has {problem} with seat {', '.join(seats)}")
        return buyers[0]["name"]

    async def _targeting(self, deal: Deal) -> tuple[dict[str, Any], tuple[str, ...]]:
        units = [
            {"adUnit": f"{self.network}/adUnits/{i}", "includeDescendants": True} for i in deal.inventory
        ]
        targeting: dict[str, Any] = {"inventoryTargeting": {"targetedAdUnits": units}}
        geo = deal.targeting.get("geo") or []
        if not geo or not all(len(g) == 2 and g.isalpha() for g in geo):
            return targeting, targeting_by_hand(deal)
        places = []
        for code in geo:  # countries only
            found = await self._pages(
                "geoTargets", "geoTargets", f'regionCode = "{code.upper()}" AND type = "Country"'
            )
            place = next((g["name"] for g in found if g.get("targetable", True)), None)
            if place is None:
                raise AdapterError(f"Google Ad Manager cannot target {code}")
            places.append(place)
        targeting["geoTargeting"] = {"targetedGeos": places}
        return targeting, targeting_by_hand(deal, ("geo",))

    async def _terms(self, deal: Deal) -> dict[str, Any]:
        zone = await self._timezone()
        units, nanos = divmod(round(deal.price * 1_000_000_000), 1_000_000_000)
        terms: dict[str, Any] = {
            "floorPrice": {"currencyCode": deal.currency, "units": str(units), "nanos": nanos},
            "endTime": _at(deal.end + timedelta(days=1), zone, -1),
        }
        start = datetime.combine(deal.start, time(), zone)
        if start > datetime.now(UTC):  # a start in the past is refused; left out, it is now
            terms["startTime"] = _at(deal.start, zone)
        return terms

    async def _in(self, auction: str) -> dict[str, Any] | None:
        found = await self._pages(
            "privateAuctionDeals", "privateAuctionDeals", f'privateAuction = "{auction}"'
        )
        return found[0] if found else None

    async def _auction(self, deal: Deal) -> str | None:
        name = deal.name.replace("\\", "").replace('"', "")
        found = await self._pages("privateAuctions", "privateAuctions", f'displayName = "{name}"')
        return next((a["name"] for a in found if a.get("displayName") == name), None)

    async def find(self, deal: Deal) -> Sent | None:
        auction = await self._auction(deal)
        made = await self._in(auction) if auction else None
        return self._sent(made, (await self._targeting(deal))[1]) if made else None

    @staticmethod
    def _sent(made: dict[str, Any], by_hand: tuple[str, ...]) -> Sent:
        if not made.get("externalDealId"):
            raise AdapterError("Google Ad Manager has not given the deal its id yet; retry in a moment")
        return Sent(made["name"], str(made["externalDealId"]), by_hand)

    async def create(self, deal: Deal) -> Sent:
        buyer = await self._buyer(deal.seats)  # before anything is made
        targeting, by_hand = await self._targeting(deal)
        terms = await self._terms(deal)
        auction = await self._auction(deal)
        if auction is None:
            made = await self.api.call(
                "POST",
                f"/{self.network}/privateAuctions",
                json={
                    "displayName": deal.name.replace("\\", "").replace('"', ""),
                    "description": f"{deal.advertiser}, for {deal.buyer}",
                },
            )
            auction = made["name"]
        made = await self.api.call(
            "POST",
            f"/{self.network}/privateAuctionDeals",
            json={
                "privateAuction": auction,
                "programmaticBuyer": buyer,
                "buyerPermissionType": "NEGOTIATOR_ONLY",
                "targeting": targeting,
                **terms,
            },
        )
        return self._sent(made, by_hand)

    async def finish(self, sent: Sent, deal: Deal) -> None:
        return None

    async def change(self, deal_ref: str, deal: Deal) -> None:
        terms = await self._terms(deal)
        await self.api.call("PATCH", f"/{deal_ref}", params={"updateMask": ",".join(terms)}, json=terms)

    async def stop(self, deal_ref: str) -> None:
        now = await self.api.call("GET", f"/{deal_ref}")
        ends = now.get("endTime")
        if now.get("status") in OVER or (ends and datetime.fromisoformat(ends) <= datetime.now(UTC)):
            return
        soon = datetime.now(UTC) + timedelta(minutes=1)
        body = {"endTime": soon.strftime("%Y-%m-%dT%H:%M:%SZ")}
        starts = now.get("startTime")
        if starts and datetime.fromisoformat(starts) >= soon:  # it must still start before it ends
            body["startTime"] = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        await self.api.call("PATCH", f"/{deal_ref}", params={"updateMask": ",".join(body)}, json=body)


def _at(day: date, zone: ZoneInfo, seconds: int = 0) -> str:
    """Midnight there, as Google writes times."""
    at = datetime.combine(day, time(), zone).astimezone(UTC) + timedelta(seconds=seconds)
    return at.strftime("%Y-%m-%dT%H:%M:%SZ")
