"""A stand-in Index Exchange for development and tests, kept in the store's database."""

from __future__ import annotations

from typing import Any


class SandboxIndexExchangeTransport:
    COLLECTION = "sandbox_index_exchange"

    def __init__(self, storage: Any = None, state_key: str = "state") -> None:
        self.storage = storage
        self.state_ref = (self.COLLECTION, state_key)  # one sandbox per connection
        saved = (storage.get(*self.state_ref) if storage is not None else None) or {}
        self.deals: dict[str, dict[str, Any]] = saved.get("deals", {})

    async def ping(self, account_id: int) -> None:
        return None

    async def find_deal(self, external_id: str, account_id: int) -> dict[str, Any] | None:
        return self.deals.get(external_id)

    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        saved = {**deal, "internalDealID": 500_001 + len(self.deals), "status": "active"}
        self.deals[deal["externalDealID"]] = saved
        self._save()
        return saved

    async def update_deal(self, internal_id: str, updates: dict[str, Any]) -> None:
        deal = next(d for d in self.deals.values() if str(d["internalDealID"]) == internal_id)
        deal.update(updates)
        self._save()

    def _save(self) -> None:
        if self.storage is not None:
            self.storage.put(*self.state_ref, {"deals": self.deals})

    async def seats(self, seat_id: str) -> list[dict[str, Any]]:
        return [{"dspID": 1, "extendedSeatID": seat_id, "status": "A"}]
