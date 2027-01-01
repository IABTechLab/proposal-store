"""The live Index Exchange client: its Deals API, with the publisher's API token.

The token is used as given. Index's production tokens expire, and renewing one is not built yet.
"""

from __future__ import annotations

from typing import Any

import httpx

from ...errors import AdapterError

HOST = "https://app.indexexchange.com"
DEALS = "/api/deals/v3/deals"
SEATS = "/api/deals/v1/dsps/-/seats"
PAGE, PAGES = 100, 5  # `search` matches loosely, so results are paged and compared exactly


class LiveIndexExchangeTransport:
    def __init__(self, token: str, http: httpx.AsyncBaseTransport | None = None) -> None:
        self._token = token
        self.http = http  # tests pass an httpx.MockTransport

    async def _send(
        self, method: str, path: str, headers: dict[str, str] | None = None, **kwargs: Any
    ) -> httpx.Response:
        try:
            async with httpx.AsyncClient(transport=self.http, base_url=HOST, timeout=30) as client:
                res = await client.request(
                    method,
                    path,
                    headers={"authorization": f"Bearer {self._token}", **(headers or {})},
                    **kwargs,
                )
        except httpx.HTTPError as exc:
            raise AdapterError(f"Index Exchange could not be reached ({type(exc).__name__})") from exc
        if res.status_code == 401:
            raise AdapterError("Index Exchange did not accept the API token; it may have expired")
        if not res.is_success:
            raise AdapterError(f"Index Exchange answered {res.status_code}: {res.text[:300]}")
        return res

    async def _call(self, method: str, path: str, **kwargs: Any) -> Any:
        res = await self._send(method, path, **kwargs)
        try:
            return res.json()
        except ValueError:
            raise AdapterError("Index Exchange answered without JSON") from None

    async def _page(self, account_id: int, page: int, size: int, **params: Any) -> list[dict[str, Any]]:
        params = {**params, "accountIDs": account_id, "pageOffset": page, "pageSize": size}
        return (await self._call("GET", DEALS, params=params)).get("deals") or []

    async def ping(self, account_id: int) -> None:
        await self._page(account_id, 0, 1)

    async def find_deal(self, external_id: str, account_id: int) -> dict[str, Any] | None:
        for page in range(PAGES):
            deals = await self._page(account_id, page, PAGE, search=external_id)
            for deal in deals:
                if deal.get("externalDealID") == external_id:
                    return deal
            if len(deals) < PAGE:
                return None
        raise AdapterError(f"too many Index Exchange deals look like {external_id}; check there first")

    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        """If the answer is lost the deal may exist: the error stands, and a retry looks for it first."""
        return await self._call("POST", DEALS, json=deal)

    async def update_deal(self, internal_id: str, updates: dict[str, Any]) -> None:
        """Index takes a change only with the ETag of the deal it changes."""
        path = f"{DEALS}/{internal_id}"
        tag = (await self._send("GET", path)).headers.get("etag")
        if not tag:
            raise AdapterError("Index Exchange did not say which version of the deal it has")
        await self._send("PATCH", path, json=updates, headers={"if-match": tag})

    async def seats(self, seat_id: str) -> list[dict[str, Any]]:
        found = (await self._call("GET", SEATS, params={"seatIDs": seat_id})).get("seats") or []
        return [s for s in found if s.get("status") == "A"]  # active seats only
