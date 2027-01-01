"""The live Salesforce client: the REST API, signed in with a connected app's client credentials."""

from __future__ import annotations

import time
from typing import Any
from urllib.parse import urlsplit

import httpx

from ...errors import AdapterError

API = "v61.0"


def org_url(value: str) -> str:
    """The org's own https address. Only Salesforce's domain, since the client secret is sent there."""
    parts = urlsplit(value if "://" in value else f"https://{value}")
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host.endswith(".my.salesforce.com") or parts.username or parts.port:
        raise AdapterError("use your org's My Domain address, e.g. https://harbor.my.salesforce.com")
    return f"https://{host}"


def _quoted(value: str) -> str:
    """A string inside a SOQL query."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def website_host(website: str | None) -> str:
    """The domain in an account's Website, which people type with or without https:// and www."""
    value = (website or "").strip()
    try:
        host = urlsplit(value if "://" in value else f"https://{value}").hostname or ""
    except ValueError:
        return ""
    return host.lower().removeprefix("www.")


class LiveSalesforceTransport:
    def __init__(
        self,
        url: str,
        client_id: str,
        client_secret: str,
        http: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.url = org_url(url)
        self.client_id, self._secret = client_id, client_secret
        self.http = http  # tests pass an httpx.MockTransport
        self._token: tuple[str, float] | None = None

    async def _call(self, method: str, path: str, signed: bool = True, **kwargs: Any) -> httpx.Response:
        headers = {"authorization": f"Bearer {await self._sign_in()}"} if signed else {}
        try:
            async with httpx.AsyncClient(transport=self.http, timeout=30) as client:
                res = await client.request(method, f"{self.url}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise AdapterError(f"Salesforce could not be reached ({type(exc).__name__})") from exc
        if res.status_code == 401 and signed:
            self._token = None  # signs in again on the next try
        if not res.is_success:
            raise AdapterError(f"Salesforce answered {res.status_code}: {_why(res)}")
        return res

    async def _sign_in(self) -> str:
        if self._token and self._token[1] > time.monotonic():
            return self._token[0]
        res = await self._call(
            "POST",
            "/services/oauth2/token",
            signed=False,
            data={
                "grant_type": "client_credentials",
                "client_id": self.client_id,
                "client_secret": self._secret,
            },
        )
        token = str(res.json()["access_token"])
        self._token = (token, time.monotonic() + 900)
        return token

    async def _rows(self, soql: str) -> list[dict[str, Any]]:
        res = await self._call("GET", f"/services/data/{API}/query", params={"q": soql})
        return list(res.json()["records"])

    async def _query(self, soql: str) -> dict[str, Any] | None:
        rows = await self._rows(soql)
        return rows[0] if rows else None

    async def ping(self) -> None:
        await self._query("SELECT Id FROM Opportunity LIMIT 1")

    async def find_account(self, name: str, domain: str | None) -> dict[str, Any] | None:
        if domain:
            like = _quoted(domain).replace("%", "\\%").replace("_", "\\_")
            rows = await self._rows(
                f"SELECT Id, Website FROM Account WHERE Website LIKE '%{like}%' "
                "ORDER BY CreatedDate LIMIT 200"
            )
            # LIKE also finds "myvolt.example" for "volt.example"
            if found := next((r for r in rows if website_host(r.get("Website")) == domain.lower()), None):
                return found
        return await self._query(
            f"SELECT Id FROM Account WHERE Name = '{_quoted(name)}' ORDER BY CreatedDate LIMIT 1"
        )

    async def find_tagged(self, tag: str) -> dict[str, Any] | None:
        return await self._query(
            f"SELECT Id, AccountId FROM Opportunity WHERE Name LIKE '%{_quoted(tag)}' LIMIT 1"
        )

    async def create(self, kind: str, fields: dict[str, Any]) -> str:
        res = await self._call("POST", f"/services/data/{API}/sobjects/{kind}", json=fields)
        return str(res.json()["id"])

    async def update(self, kind: str, record_id: str, fields: dict[str, Any]) -> None:
        await self._call("PATCH", f"/services/data/{API}/sobjects/{kind}/{record_id}", json=fields)


def _why(res: httpx.Response) -> str:
    try:
        body = res.json()
        first = body[0] if isinstance(body, list) else body
        return str(first.get("message") or first.get("error_description") or first.get("error"))[:300]
    except (ValueError, LookupError, AttributeError):
        return "no reason given"
