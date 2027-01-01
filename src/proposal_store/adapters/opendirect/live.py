"""The live OpenDirect 2.1 client: the publisher's own OMS, at the address it gives.

The spec leaves room where the store needs certainty, so this keeps to what it requires:

* Buyers and advertisers are organizations with ids the OMS makes, found or added by name.
* `ext` may not come back. What the store wrote there is kept here, by the id the OMS gave each object.
* Each step first looks for what an earlier try left behind, by the store's id in `providerdata`.
* Booking may finish later (PendingBooking). That is accepted; delivery status then shows it. A line
  the OMS declines fails the booking with its reason.
* A booked line changes by a change request the publisher approves in the OMS, so `update_line` says it
  has to be done there. Cancelling is a line action, and works.
"""

from __future__ import annotations

from typing import Any

import httpx

from ...errors import AdapterError
from ..base import NotSupported
from ..http_api import JsonApi, Kept, Token, https_url

PAGE = 250
DONE = {
    "book": {"PendingBooking", "Booked", "InFlight", "Finished"},
    "reserve": {"PendingReservation", "Reserved"},
    "cancel": {"Canceled", "Cancelled", "Expired", "Declined", "Finished", "Stopped"},
}


class LiveOpenDirectTransport:
    def __init__(
        self,
        url: str,
        access_token: str | None = None,
        token_url: str | None = None,
        client_id: str = "",
        client_secret: str = "",
        channel: str = "display",
        kept: Kept | None = None,
        http: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.channel = channel  # products do not say; it is the connection's own
        self.kept = kept or Kept()
        self._given = access_token
        self._client = (client_id, client_secret)
        self.token = Token(self._sign_in)
        self.api = JsonApi("The OMS", https_url(url, "OMS address"), self._headers, http, self.token.forget)
        self.auth = (
            JsonApi("The OMS sign-in", https_url(token_url, "token address"), http=http)
            if token_url
            else None
        )

    async def _sign_in(self) -> tuple[str, float]:
        if self.auth is None:
            assert self._given is not None
            return self._given, 3600
        body = await self.auth.call(
            "POST", "", signed=False, auth=self._client, data={"grant_type": "client_credentials"}
        )
        return str(body["access_token"]), float(body.get("expires_in") or 3600)

    async def _headers(self) -> dict[str, str]:
        return {"AccessToken": await self.token(), "accept": "application/json"}

    async def _all(self, path: str, key: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for offset in range(0, 1000 * PAGE, PAGE):
            body = await self.api.call("GET", path, params={"count": PAGE, "offset": offset})
            rows = (
                body
                if isinstance(body, list)
                else next((v for k, v in (body or {}).items() if k.lower() == key), None)
            )
            new = [r for r in rows or [] if r not in found]  # an OMS without paging repeats itself
            found += new
            if len(new) < PAGE:
                break
        return found

    async def list_products(self) -> list[dict[str, Any]]:
        products = await self._all("/products", "products")
        return [
            {
                **p,
                "id": str(p["id"]),
                "name": p.get("name") or str(p["id"]),
                "ext": {"channel": self.channel, **(p.get("ext") or {})},
            }
            for p in products
        ]

    # --- accounts ---------------------------------------------------------------

    async def _organization(self, name: str, kind: str, create: bool) -> str | None:
        for o in await self._all("/organizations", "organizations"):
            if str(o.get("name", "")).casefold() == name.casefold():
                return str(o["id"])
        if not create:
            return None
        made = await self.api.call(
            "POST", "/organizations", json={"name": name[:120], "organizationtype": kind}
        )
        return str(made["id"])

    async def find_account(self, buyerid: str, advertiserid: str) -> dict[str, Any] | None:
        link = self.kept.get(f"account:{buyerid}:{advertiserid}")
        return {"id": link["id"]} if link else None

    async def create_account(self, account: dict[str, Any]) -> dict[str, Any]:
        """The OMS's account for this buyer and advertiser, by name, or a new one."""
        buyer = await self._organization(account["name"], "agency", create=True)
        named = account["advertiserid"]
        same = named == account["buyerid"]
        advertiser = buyer if same else await self._organization(named, "advertiser", create=True)
        found = next(
            (
                a
                for a in await self._all("/accounts", "accounts")
                if (str(a.get("buyerid")), str(a.get("advertiserid"))) == (buyer, advertiser)
            ),
            None,
        ) or await self.api.call(
            "POST",
            "/accounts",
            json={
                "buyerid": buyer,
                "advertiserid": advertiser,
                "name": (account["name"] if same else named)[:255],
            },
        )
        self.kept.put(f"account:{account['buyerid']}:{named}", {"id": str(found["id"])})
        return {**found, "id": str(found["id"])}

    # --- orders and lines -------------------------------------------------------------

    async def find_order(self, idempotency_key: str) -> dict[str, Any] | None:
        link = self.kept.get(f"order:{idempotency_key}")
        return {"id": link["id"], "accountid": link["account"]} if link else None

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        account, ours = order["accountid"], order["ext"]["openproposal"]
        path = f"/accounts/{account}/orders"
        found = _tagged(await self._all(path, "orders"), ours["idempotency_key"])
        if found is None:
            found = await self.api.call(
                "POST",
                path,
                json={
                    **order,
                    "providerdata": {"campaignid": ours["idempotency_key"], "campaignname": order["name"]},
                },
            )
        body = {"id": str(found["id"]), "account": account}
        self.kept.put(f"order:{ours['idempotency_key']}", body)
        self.kept.put(f"account_of:{body['id']}", {"id": account})
        return {**order, "id": body["id"]}

    def _path(self, order_id: str, line_id: str = "") -> str:
        account = self.kept.get(f"account_of:{order_id}")
        if account is None:
            raise AdapterError(f"the store did not place order {order_id} in the OMS")
        return f"/accounts/{account['id']}/orders/{order_id}/lines" + (f"/{line_id}" if line_id else "")

    def _ours(self, li: dict[str, Any]) -> dict[str, Any]:
        """The line with what the store wrote in `ext`, whether or not the OMS gave it back."""
        li = {**li, "id": str(li["id"]), "bookingstatus": li.get("bookingstatus") or "Draft"}
        kept = self.kept.get(f"line:{li['id']}")
        return {**li, "ext": {**(li.get("ext") or {}), "openproposal": kept}} if kept else li

    async def create_line(self, order_id: str, line: dict[str, Any]) -> dict[str, Any]:
        path, ours = self._path(order_id), line["ext"]["openproposal"]
        found = _tagged(await self._all(path, "lines"), ours["deal_id"])
        if found is None:
            tag = {"campaignid": ours["deal_id"], "campaignname": line["name"]}
            found = await self.api.call("POST", path, json={**line, "providerdata": tag})
        self.kept.put(f"line:{found['id']}", ours)
        return self._ours(found)

    async def lines(self, order_id: str) -> list[dict[str, Any]]:
        """The lines the store placed. A line someone added to the order in the OMS is not its own."""
        rows = [self._ours(li) for li in await self._all(self._path(order_id), "lines")]
        return [li for li in rows if (li.get("ext") or {}).get("openproposal")]

    async def line_action(self, order_id: str, line_id: str, action: str) -> dict[str, Any]:
        path = self._path(order_id, line_id)
        now = self._ours(await self.api.call("GET", path))
        if now["bookingstatus"] in DONE[action]:
            return now
        answer = await self.api.call("PATCH", f"{path}?{action}")
        after = self._ours({**now, **(answer or await self.api.call("GET", path))})
        if after["bookingstatus"] not in DONE[action]:
            reason = after.get("statechangereason") or "no reason given"
            raise AdapterError(
                f"the OMS left {after.get('name', line_id)} {after['bookingstatus']}: {reason}"
            )
        return after

    async def update_line(self, order_id: str, line_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        raise NotSupported("the OMS changes a booked line by a change request; make this change there")

    async def line_stats(self, order_id: str, line_id: str) -> dict[str, Any]:
        body = await self.api.call("GET", f"{self._path(order_id, line_id)}/stats", missing_ok=True)
        rows = body if isinstance(body, list) else (body or {}).get("stats") or []
        return {"delivered": max((int(r.get("impressions") or 0) for r in rows), default=0)}  # to date

    # --- creative ---------------------------------------------------------------------

    async def find_creative(self, account_id: str, asset_id: str) -> dict[str, Any] | None:
        link = self.kept.get(f"creative:{account_id}:{asset_id}")
        return {"id": link["id"]} if link else None

    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]:
        asset, kind = creative["creativeasset"], "display"
        kind, _, size = asset["format"].partition("/")
        ad: dict[str, Any] = {"adm": asset["adm"]}
        w, x, h = size.partition("x")
        if x and w.isdecimal() and h.isdecimal():
            ad |= {"w": int(w), "h": int(h)}
        body = {
            "accountid": creative["accountid"],
            "name": creative["name"],
            "ad": {kind if kind in ("video", "audio") else "display": ad},
            "ext": creative["ext"],
        }
        path = f"/accounts/{creative['accountid']}/creatives"
        made = next((c for c in await self._all(path, "creatives") if c.get("name") == body["name"]), None)
        made = made or await self.api.call("POST", path, json=body)
        asset_id = creative["ext"]["openproposal"]["asset_id"]
        self.kept.put(f"creative:{creative['accountid']}:{asset_id}", {"id": str(made["id"])})
        return {**made, "id": str(made["id"])}

    async def assign(self, account_id: str, creative_id: str, line_id: str) -> dict[str, Any]:
        path = f"/accounts/{account_id}/assignments"
        for a in await self._all(path, "assignments"):
            if (str(a.get("creativeid")), str(a.get("placementid"))) == (creative_id, line_id):
                return a
        return await self.api.call("POST", path, json={"creativeid": creative_id, "placementid": line_id})


def _tagged(rows: list[dict[str, Any]], tag: str) -> dict[str, Any] | None:
    return next((r for r in rows if (r.get("providerdata") or {}).get("campaignid") == tag), None)
