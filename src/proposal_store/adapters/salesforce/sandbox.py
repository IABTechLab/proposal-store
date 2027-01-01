"""A stand-in Salesforce org for development and tests, kept in the store's database."""

from __future__ import annotations

from typing import Any

from .live import website_host


class SandboxSalesforceTransport:
    COLLECTION = "sandbox_salesforce"

    def __init__(self, storage: Any = None, state_key: str = "state") -> None:
        self.storage = storage
        self.state_ref = (self.COLLECTION, state_key)  # one sandbox per connection
        saved = (storage.get(*self.state_ref) if storage is not None else None) or {}
        self.records: dict[str, dict[str, dict[str, Any]]] = saved.get(
            "records", {"Account": {}, "Opportunity": {}}
        )
        self._next = saved.get("next", 1)

    def _save(self) -> None:
        if self.storage is not None:
            self.storage.put(*self.state_ref, {"records": self.records, "next": self._next})

    async def ping(self) -> None:
        return None

    async def find_account(self, name: str, domain: str | None) -> dict[str, Any] | None:
        accounts = list(self.records["Account"].values())
        by_site = (a for a in accounts if domain and website_host(a.get("Website")) == domain.lower())
        return next(by_site, None) or next((a for a in accounts if a["Name"] == name), None)

    async def find_tagged(self, tag: str) -> dict[str, Any] | None:
        return next((r for r in self.records["Opportunity"].values() if r["Name"].endswith(tag)), None)

    async def create(self, kind: str, fields: dict[str, Any]) -> str:
        prefix = {"Account": "001", "Opportunity": "006"}[kind]  # as Salesforce numbers them
        record_id = f"{prefix}SANDBOX{self._next:05d}"
        self._next += 1
        self.records[kind][record_id] = {**fields, "Id": record_id}
        self._save()
        return record_id

    async def update(self, kind: str, record_id: str, fields: dict[str, Any]) -> None:
        self.records[kind][record_id].update(fields)
        self._save()
