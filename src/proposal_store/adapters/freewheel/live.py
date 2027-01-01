"""The live FreeWheel client: Streaming Hub's Programmatic Deal Open API V4, signed in with an API
application's client id and secret.

A deal is created, given its details, then activated. FreeWheel makes up a deal id when it creates one;
the store's own replaces it, so the buyer bids on the id in the proposal. What FreeWheel called each deal
is kept, and a deal left half made by a failed booking is finished by the retry.

FreeWheel targets by its own numeric ids. The store does not have those for places, devices, dayparts or
audiences, so a line that needs them is refused: that targeting belongs in the inventory package.
"""

from __future__ import annotations

from typing import Any

import httpx

from ...errors import AdapterError
from ..base import NoOrder
from ..http_api import JsonApi, Kept, Token

HOST = "https://api.freewheel.tv"
DEALS = "/services/v4/programmatic/deals"
BUYERS = "/services/v4/programmatic/buyers"
PACKAGES = "/services/v4/inventory_packages"
PAGE = 50
# the store's deal type -> (FreeWheel's, pricing model)
TYPES = {
    "programmatic_guaranteed": ("PROGRAMMATIC_GUARANTEED_DEAL", "FIXED"),
    "preferred_deal": ("DEAL", "FIXED"),
    "private_auction": ("DEAL", "FIRST_FLOOR"),
}
MINUTES = {"hour": 60, "day": 1440, "week": 10080, "month": 43200}


class LiveFreeWheelTransport:
    def __init__(
        self,
        client_id: str,
        client_secret: str,
        ad_unit_ids: list[str],
        time_zone: str,
        platform: str | None = None,
        channel: str = "video",
        kept: Kept | None = None,
        http: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = (client_id, client_secret)
        self.ad_unit_ids = ad_unit_ids
        self.time_zone = time_zone
        self.platform = platform
        self.channel = channel  # packages do not say; it is the connection's own
        self.kept = kept or Kept()
        self.token = Token(self._sign_in)
        self.api = JsonApi("FreeWheel", HOST, self._headers, http, self.token.forget)

    async def _sign_in(self) -> tuple[str, float]:
        body = await self.api.call(
            "POST",
            "/auth/token",
            signed=False,
            auth=self._client,
            data={"grant_type": "client_credentials"},
        )
        return str(body["access_token"]), float(body.get("expires_in") or 3600)

    async def _headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {await self.token()}", "accept": "application/json"}

    async def _pages(self, path: str, key: str, **params: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, 1001):
            body = await self.api.call("GET", path, params={**params, "page": page, "per_page": PAGE})
            body = body.get("data") or body
            rows = body.get(key) or []
            found += rows
            if len(rows) < PAGE or len(found) >= int(body.get("total") or 0) > 0:
                break
        return found

    async def list_inventory(self) -> list[dict[str, Any]]:
        packages = await self._pages(PACKAGES, "inventory_packages", status="ACTIVE")
        return [{"id": str(p["id"]), "name": p["name"], "channel": self.channel} for p in packages]

    async def buyers(self, seat_ids: list[str]) -> list[int]:
        """FreeWheel's ids for the buyer's DSP seats."""
        if not seat_ids:
            raise AdapterError("this buyer has no DSP seat on its account, and a FreeWheel deal needs one")
        found = [
            b
            for b in await self._pages(BUYERS, "items")
            if str(b.get("external_seat_id")) in seat_ids
            and str(b.get("status", "ACTIVE")).upper() == "ACTIVE"
            and (not self.platform or str(b.get("buyer_platform", "")).lower() == self.platform.lower())
        ]
        seats = ", ".join(seat_ids)
        if not found:
            where = f" on {self.platform}" if self.platform else ""
            raise AdapterError(f"FreeWheel has no active buyer with seat {seats}{where}")
        platforms = sorted({str(b.get("buyer_platform")) for b in found})
        if len(platforms) > 1:
            raise AdapterError(
                f"seat {seats} is on more than one buyer platform ({', '.join(platforms)}); name the one to "
                "use on the connection"
            )
        return sorted({int(b["id"]) for b in found})

    async def _read(self, fw_id: str) -> dict[str, Any] | None:
        body = await self.api.call("GET", f"{DEALS}/{fw_id}", missing_ok=True)
        return (body.get("data") or body) if body else None

    async def _find(self, name: str, deal_id: str) -> dict[str, Any] | None:
        for d in await self._pages(DEALS, "items", name=name):
            if d.get("external_deal_id") == deal_id or d.get("name") == name:
                return d
        return None

    async def get_deal(self, deal_id: str) -> dict[str, Any] | None:
        """A finished deal; one that was created but never activated reads as not there yet."""
        link = self.kept.get(deal_id)
        if not link or not link.get("done"):
            return None
        deal = await self._read(link["id"])
        return {**deal, "deal_id": deal_id} if deal else None

    async def book_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        deal_id, name = deal["deal_id"], deal["name"]
        details = self._details(deal)  # refuses what FreeWheel cannot take before anything is created
        link = self.kept.get(deal_id)
        if link is None:
            made = await self._find(name, deal_id)
            if made is None:
                answer = await self.api.call(
                    "POST",
                    DEALS,
                    json={"deal_type": TYPES[deal["deal_type"]][0], "name": name},
                )
                made = answer.get("data") or answer
            link = self.kept.put(deal_id, {"id": str(made["id"]), "done": False})
        path = f"{DEALS}/{link['id']}"
        await self.api.call("PATCH", path, json=details)
        now = await self._read(link["id"]) or {}
        if str(now.get("status", "")).upper() != "ACTIVE":
            await self.api.call("PUT", f"{path}/activate")
            now = await self._read(link["id"]) or {}
        if str(now.get("external_deal_id")) != deal_id:
            raise AdapterError(f"FreeWheel did not take {deal_id} as the deal's id; the buyer could not bid")
        self.kept.put(deal_id, {**link, "done": True})
        return {**now, "deal_id": deal_id}

    async def update_deal(self, deal_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        link = self.kept.get(deal_id)
        if link is None:
            raise NoOrder(f"FreeWheel has no deal {deal_id} from this store")
        path = f"{DEALS}/{link['id']}"
        updates = dict(updates)
        status = updates.pop("status", None)
        if updates:
            await self.api.call("PATCH", path, json=self._details(updates))
        if status:
            now = await self._read(link["id"]) or {}
            if str(now.get("status", "")).upper() != status:
                await self.api.call("PUT", f"{path}/{'activate' if status == 'ACTIVE' else 'deactivate'}")
        return {**(await self._read(link["id"]) or {}), "deal_id": deal_id}

    def _details(self, deal: dict[str, Any]) -> dict[str, Any]:
        """The parts of a deal given here, in FreeWheel's shape."""
        out: dict[str, Any] = {}
        if "deal_id" in deal:
            out["external_deal_id"] = deal["deal_id"]
            out["ad_units"] = {"items": [{"id": i, "status": "ACTIVE"} for i in self.ad_unit_ids]}
        if deal.get("buyer_ids"):
            out["buyers"] = {"valid": True, "value": deal["buyer_ids"]}
        if deal.get("inventory_ids"):
            packages = [int(i) for i in deal["inventory_ids"]]
            out["content_targeting"] = {"inventory_packages": {"include": packages}}
        price = deal.get("fixed_price", deal.get("floor_price"))
        if price is not None:
            out["pricing"] = {
                "model": TYPES[deal["deal_type"]][1],
                "price": price,
                "currency_override": deal["currency"],
            }
        if "start_time" in deal:
            out["schedule"] = {
                "start_time": deal["start_time"][:16],
                "end_time": deal["end_time"][:16],
                "time_zone": self.time_zone,
            }
        if "impressions_goal" in deal:
            out["volume"] = {
                "no_limit": False,
                "control_pace": "EVEN",
                "control_period": "LIFECYCLE",
                "impression_goal": str(deal["impressions_goal"]),
                "time_zone": self.time_zone,
            }
        if deal.get("targeting"):
            out["frequency_caps"] = {"items": [_cap(deal["targeting"])]}
        return out


def _cap(targeting: dict[str, Any]) -> dict[str, Any]:
    needs = sorted(k.replace("_", " ") for k in targeting if k != "frequency_cap")
    if needs:
        raise AdapterError(
            f"FreeWheel targets {', '.join(needs)} by its own ids, which the store does not have; put it in "
            "the inventory package and take it off the line"
        )
    cap = targeting["frequency_cap"]
    if cap["period"] in ("lifetime", "flight"):
        return {"value": int(cap["max"]), "type": "LIFETIME"}
    if cap["period"] not in MINUTES:
        raise AdapterError(f"FreeWheel has no frequency cap per {cap['period']}")
    return {"value": int(cap["max"]), "period": MINUTES[cap["period"]], "type": "TIME"}
