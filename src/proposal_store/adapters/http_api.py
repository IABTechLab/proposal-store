"""What the live clients share: JSON calls to a vendor's REST API, a token kept until it expires, and a
note of what the vendor called each thing the store sent it."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..errors import AdapterError

LOCAL = ("localhost", "127.0.0.1", "::1")


class Unanswered(AdapterError):
    """The call may or may not have taken effect: no answer came back, or a server error did."""


def https_url(value: str, what: str) -> str:
    """An address credentials are sent to: https, or this computer."""
    parts = urlsplit(value.strip())
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in LOCAL):
        raise AdapterError(f"the {what} must start with https://")
    if not parts.hostname or parts.username or parts.password:
        raise AdapterError(f"the {what} is not a web address")
    return value.strip().rstrip("/")


class JsonApi:
    """Calls one vendor. Every failure is an AdapterError that names the vendor, never a credential."""

    def __init__(
        self,
        name: str,
        base: str,
        headers: Callable[[], Awaitable[dict[str, str]]] | None = None,
        http: httpx.AsyncBaseTransport | None = None,
        forget: Callable[[], None] | None = None,
    ) -> None:
        self.name = name
        self.base = base
        self.headers = headers
        self.http = http  # tests pass an httpx.MockTransport
        self.forget = forget  # called on a 401, so the next call signs in again

    async def call(
        self, method: str, path: str, signed: bool = True, missing_ok: bool = False, **kwargs: Any
    ) -> Any:
        """The answer's JSON, None if it has no body (or is a 404 and `missing_ok`)."""
        headers = await self.headers() if signed and self.headers else {}
        try:
            async with httpx.AsyncClient(transport=self.http, timeout=30) as client:
                res = await client.request(method, f"{self.base}{path}", headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise Unanswered(f"{self.name} could not be reached ({type(exc).__name__})") from exc
        if res.status_code == 404 and missing_ok:
            return None
        if res.status_code == 401:
            if signed and self.forget:
                self.forget()
            raise AdapterError(f"{self.name} did not accept the sign-in")
        if not res.is_success:
            kind = Unanswered if res.status_code >= 500 else AdapterError
            raise kind(f"{self.name} answered {res.status_code}: {why(res)}")
        if not res.content.strip():
            return None
        try:
            return res.json()
        except ValueError:
            raise Unanswered(f"{self.name} answered without JSON") from None


def why(res: httpx.Response) -> str:
    """The reason in an error answer, whichever of the usual shapes it has."""
    try:
        body = res.json()
    except ValueError:
        return "no reason given"
    while isinstance(body, (dict, list)) and body:
        if isinstance(body, list):
            body = body[0]
            continue
        found = next(
            (body[k] for k in ("message", "error_description", "error", "errors", "detail") if body.get(k)),
            None,
        )
        if found is None:
            return str(body)[:300]
        body = found
    return str(body)[:300] if body else "no reason given"


class Token:
    """An access token, asked for again shortly before it expires."""

    def __init__(self, fetch: Callable[[], Awaitable[tuple[str, float]]]) -> None:
        self.fetch = fetch  # (token, seconds it lasts)
        self._kept: tuple[str, float] | None = None

    async def __call__(self) -> str:
        if self._kept is None or self._kept[1] <= time.monotonic():
            token, seconds = await self.fetch()
            self._kept = (token, time.monotonic() + max(0.0, seconds - 60))
        return self._kept[0]

    def forget(self) -> None:
        self._kept = None


class Kept:
    """What a vendor called each thing the store sent it, in the store's database. A vendor that has no
    place for the store's own id can only be found again by its own."""

    COLLECTION = "execution_links"

    def __init__(self, storage: Any = None, connection_id: str = "") -> None:
        self.storage = storage
        self.connection_id = connection_id
        self._here: dict[str, dict[str, Any]] = {}

    def get(self, key: str) -> dict[str, Any] | None:
        if self.storage is None:
            return self._here.get(key)
        return self.storage.get(self.COLLECTION, f"{self.connection_id}:{key}")

    def put(self, key: str, body: dict[str, Any]) -> dict[str, Any]:
        if self.storage is None:
            self._here[key] = body
        else:
            self.storage.put(self.COLLECTION, f"{self.connection_id}:{key}", body)
        return body
