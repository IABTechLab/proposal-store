"""Index Exchange adapter: an order's programmatic lines, each as a deal the buyer's DSP can bid on.

It runs after the order is approved and the ad server has its lines. Each deal carries the deal id
the store minted (`externalDealID`), so a retry finds the first deal instead of creating a second.
Lines sold by insertion order are not deals and are left out.

Index needs the DSP behind the buyer's seat. It is looked up from the seats on the buyer's account; a
seat id that more than one DSP uses is refused until the connection names the DSP.
"""

from __future__ import annotations

from typing import Any, Protocol

from ...errors import AdapterError
from ..base import (
    BookedRef,
    BookLine,
    BookRequest,
    DealCheck,
    DeliveryStatus,
    ExecutionAdapter,
    InventoryUnit,
    NotSupported,
)
from ..deals import targeting_by_hand, to_deal

DIRECT = 1  # Index's classID for a deal with one buyer
# store mechanism -> (Index auctionType, programmaticGuaranteed)
MECHANISMS = {
    "programmatic_guaranteed": ("fixed", True),
    "preferred_deal": ("fixed", False),
    "private_auction": ("first", False),
}


class IndexExchangeTransport(Protocol):
    async def ping(self, account_id: int) -> None: ...
    async def find_deal(self, external_id: str, account_id: int) -> dict[str, Any] | None: ...
    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]: ...
    async def update_deal(self, internal_id: str, updates: dict[str, Any]) -> None: ...
    async def seats(self, seat_id: str) -> list[dict[str, Any]]: ...


class IndexExchangeAdapter(ExecutionAdapter):
    name = "index_exchange"

    def __init__(self, transport: IndexExchangeTransport, account_id: int, dsp_id: int | None = None) -> None:
        self.transport = transport
        self.account_id = account_id
        self.dsp_id = dsp_id

    @property
    def label(self) -> str:
        return "Index Exchange"

    async def source(self) -> list[InventoryUnit]:
        """No inventory; signing in is what this checks."""
        await self.transport.ping(self.account_id)
        return []

    async def book(self, request: BookRequest) -> list[BookedRef]:
        raise NotSupported("Index Exchange takes deals after the order is booked; it does not book inventory")

    async def status(self, booking: Any) -> list[DeliveryStatus]:
        return []

    def takes(self, line: BookLine) -> bool:
        return line.mechanism in MECHANISMS

    async def check(self, request: BookRequest, record: bool = False) -> list[str]:
        try:
            if self._lines(request):
                await self._buyer(request.buyer_seats)
        except AdapterError as exc:
            return [exc.message]
        return []

    async def record(self, request: BookRequest) -> list[dict[str, str]]:
        lines = self._lines(request)
        refs, buyer = [], None
        for line in lines:
            deal = await self.transport.find_deal(line.deal_id, self.account_id)
            if deal is None:
                buyer = buyer or await self._buyer(request.buyer_seats)
                deal = await self.transport.create_deal(self._deal(request, line, *buyer))
            refs.append(_ref(request, line, deal))
        return refs

    async def check_deals(self, request: BookRequest) -> list[DealCheck]:
        """Index has no check of its own, so this reads the deal. The states are the seller agent's."""
        out = []
        for line in self._lines(request):
            deal = await self.transport.find_deal(line.deal_id, self.account_id)
            state, problems = _standing(deal)
            out.append(
                DealCheck(
                    line_item_id=line.line_item_id, deal_id=line.deal_id, state=state, problems=problems
                )
            )
        return out

    async def change(self, request: BookRequest) -> None:
        for line in self._lines(request):
            deal = await self.transport.find_deal(line.deal_id, self.account_id)
            if deal is None:
                continue  # it was never sent
            terms: dict[str, Any] = {
                "floor": line.agreed_rate,
                "startDate": request.flight_start.isoformat(),
                "endDate": request.flight_end.isoformat(),
            }
            if line.units:
                config = deal.get("directConfigurations") or {}
                terms["directConfigurations"] = {**config, "impressionGoal": line.units}
            await self.transport.update_deal(str(deal["internalDealID"]), terms)

    async def cancel(self, request: BookRequest) -> None:
        for line in self._lines(request):
            deal = await self.transport.find_deal(line.deal_id, self.account_id)
            if deal is not None and deal.get("status") != "paused":
                await self.transport.update_deal(str(deal["internalDealID"]), {"status": "paused"})

    @staticmethod
    def _lines(request: BookRequest) -> list[BookLine]:
        """The lines that are deals, each checked before any is sent."""
        lines = [line for line in request.lines if line.mechanism in MECHANISMS]
        for line in lines:
            if line.cost_method != "CPM" or line.currency != "USD":
                raise AdapterError(
                    f"{line.line_item_id}: Index Exchange deals are priced CPM in USD, not "
                    f"{line.cost_method} in {line.currency}"
                )
        return lines

    async def close(self, idempotency_key: str, booked: bool) -> None:
        """Nothing to finish: a deal is sent only once the order is approved and booked."""

    async def _buyer(self, seat_ids: list[str]) -> tuple[int, list[str]]:
        """The buyer's DSP on Index, and which of its seats are on that DSP."""
        if not seat_ids:
            raise AdapterError("this buyer has no DSP seat on its account, and a deal needs one")
        on: dict[int, list[str]] = {}
        for seat in seat_ids:
            for dsp in {int(s["dspID"]) for s in await self.transport.seats(seat)}:
                on.setdefault(dsp, []).append(seat)
        if self.dsp_id is not None:
            on = {dsp: seats for dsp, seats in on.items() if dsp == self.dsp_id}
        if not on:
            where = f"DSP {self.dsp_id}" if self.dsp_id is not None else "no DSP"
            problem = "does not have" if self.dsp_id is not None else "has"
            raise AdapterError(f"{where} on Index Exchange {problem} seat {', '.join(seat_ids)}")
        if len(on) > 1:
            raise AdapterError(
                f"seat {', '.join(seat_ids)} is on more than one DSP "
                f"({', '.join(map(str, sorted(on)))}); set the DSP id on the connection"
            )
        return on.popitem()

    def _deal(self, request: BookRequest, line: BookLine, dsp_id: int, seats: list[str]) -> dict[str, Any]:
        auction, guaranteed = MECHANISMS[line.mechanism]
        config: dict[str, Any] = {
            "dspID": dsp_id,
            "programmaticGuaranteed": guaranteed,
            "seatIDs": seats,
        }
        if line.units:
            config["impressionGoal"] = line.units
        return {
            "classID": DIRECT,
            "name": f"{line.name} · {request.buyer_name}"[:255],
            "externalDealID": line.deal_id,
            "account": {"accountID": self.account_id},
            "auctionType": auction,
            "floor": line.agreed_rate,
            "startDate": request.flight_start.isoformat(),
            "endDate": request.flight_end.isoformat(),
            "directConfigurations": config,
            "labels": {"advertiser": request.advertiser or request.buyer_name},
        }


def _ref(request: BookRequest, line: BookLine, deal: dict[str, Any]) -> dict[str, str]:
    ref = {
        "system": "index_exchange",
        "id": str(deal["internalDealID"]),
        "role": "deal",
        "line_item_id": line.line_item_id,
        "deal_id": line.deal_id,
    }
    by_hand = targeting_by_hand(to_deal(request, line))
    if by_hand:  # Index targets by its own keys, which the store does not have
        ref["by_hand"] = ", ".join(by_hand)
    return ref


def _standing(deal: dict[str, Any] | None) -> tuple[Any, list[str]]:
    if deal is None:
        return "missing", ["Index Exchange has no such deal"]
    status = str(deal.get("status") or "").lower()
    state = {"active": "active", "paused": "paused", "auto-paused": "paused", "expired": "ended"}.get(status)
    problems = []
    if status == "auto-paused":
        problems.append("Index Exchange paused it because it was not used")
    if state is None:
        problems.append(f"Index Exchange says it is {status or 'nothing'}")
    if not (deal.get("directConfigurations") or {}).get("seatIDs"):
        problems.append("no buyer seat is set on it")
    if not deal.get("floor"):
        problems.append("no price is set on it")
    return state or "unknown", problems
