"""Holding back a price until the buyer says what it is planning.

Each proposal in the book has a `price_access`:

* **open**: a buyer reads its price, as its passport allows (see `access`).
* **unlock**: no price until the buyer gives its dates and budget. Then it shows at once.
* **ask**: no price until the seller says yes. The question is a request, answered in Requests.

Unlocking has two checks. Only the lines that can run on the buyer's dates, within its budget, show their
price. And each buyer can unlock a number of proposals in any 30 days (`Buyer.price_limit`), counted once for
all its clients; after that, unlock works as ask does. A yes from the seller shows every line and isn't
counted.

It is read from the book each time, so a change also covers the copies already sent. A buyer whose price has
been shown for a client keeps it, and so does one already dealing. A proposal made for one buyer's request
always shows that buyer its price. OpenProposal 1.0 has no field for this, so the wire says it in
`ext.price_access`.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..errors import Conflict, Forbidden, Invalid
from ..models import (
    AudienceKind,
    CustomRequest,
    PriceAccess,
    PriceAsk,
    PriceFor,
    Principal,
    Proposal,
    RequestMessage,
    Stage,
    new_id,
)
from ..passport import Passport
from . import access, packages
from .requests import Requests, claimed_client

if TYPE_CHECKING:
    from .looks import Looks

UNLOCKS = "price_unlocks"
DEALING = (Stage.NEGOTIATING, Stage.APPROVAL, Stage.FAILED, Stage.BOOKED, Stage.LIVE)
NEEDS = {"unlock": ["flight_start", "flight_end", "budget"], "ask": ["flight_start", "flight_end", "budget"]}
HOW = {
    "unlock": "The price is held back. Send your dates and budget to see it",
    "ask": "The price is held back. Send your dates and budget, and the publisher decides whether to show it",
}
OVER = (
    "The price is held back. You have unlocked as many prices as this publisher allows for now. "
    "Send your dates and budget, and the publisher decides whether to show it"
)
MISFIT = "These lines don't fit the dates and budget you gave, so their price is held back. Send a new plan"
LIMIT_DAYS = timedelta(days=30)
CONFIRM_FIRST = "The price is held back. Your client has to confirm you in the Agent Registry before you ask"
PROVE_MORE = (
    "The price is held back. Your client has to prove its domain in the Agent Registry before you ask"
)


class Asking(Requests):
    """The part of the Distribution Engine that decides when a held price is shown."""

    looks: Looks

    def held_back(self, proposal: Proposal) -> PriceAccess:
        """How the price of this proposal is reached, for whoever has not reached it yet."""
        return "open" if proposal.request_id else self.book.price_access(proposal.template_id)

    def price_held(self, principal: Principal, proposal: Proposal) -> set[str]:
        """The lines whose price this buyer has not reached yet."""
        passport = principal.passport
        if principal.kind != "buyer" or passport is None or self.held_back(proposal) == "open":
            return set()
        lines = {li.line_item_id for li in proposal.line_items}
        if passport.trusted and passport.client:
            client = passport.client.domain
            record = self.unlocked(proposal.template_id, principal.id, client)
            if record and record["lines"] is None:  # the seller said yes
                return set()
            if record is None and (
                proposal.booking_id or proposal.stage in DEALING or self._held(proposal)
            ):  # it was dealing before the price was held back
                return set()
            lines -= set(record["lines"] if record else [])
            seen = self.looks.find(
                template_id=proposal.template_id, buyer_id=principal.id, client__domain=client
            )
            lines -= {p["line_item_id"] for look in seen for p in look["prices"] if p["rates"] == "client"}
        return lines

    def _reached_by(self, buyer_id: str, proposal: Proposal) -> tuple[PriceAccess, bool]:
        """How this buyer gets the price now, and whether that is because it is over its limit."""
        how = self.held_back(proposal)
        over = how == "unlock" and not self._may_unlock(buyer_id, proposal.template_id)
        return ("ask" if over else how), over

    def price_note(self, principal: Principal, proposal: Proposal, held: set[str]) -> dict[str, Any]:
        """`ext.price_access`: that the price is held back, and how to get it. `lines`: which lines, when
        the price of others shows."""
        passport = principal.passport
        assert passport is not None
        how, over = self._reached_by(principal.id, proposal)
        note: dict[str, Any] = {"price": "held", "how": how, "needs": NEEDS[how]}
        some = held != {li.line_item_id for li in proposal.line_items}
        if some:
            note["lines"] = [li.line_item_id for li in proposal.line_items if li.line_item_id in held]
        if not (passport.trusted and passport.client):
            return {**note, "message": f"{PROVE_MORE if passport.confirmed else CONFIRM_FIRST}."}
        path = f"POST /op/v1/proposals/{proposal.proposal_id}/price, or the ask_for_price tool"
        said = OVER if over else MISFIT if some and how == "unlock" else HOW[how]
        note["message"] = f"{said}: {path}."
        if over:
            note["limit_reached"] = True
        if how == "ask" and (last := self._price_request(principal, proposal)):
            turn, said = self.turn(last), last.messages[-1].kind
            answer = {"seller": "waiting", "buyer": "question"}.get(turn, said)
            if answer in ("waiting", "question", "declined"):
                note.update(request_id=last.request_id, answer=answer)
        return note

    def unlocked(self, template_id: str, buyer_id: str, client: str) -> dict[str, Any] | None:
        return self.book.storage.get(UNLOCKS, f"{template_id}/{buyer_id}/{client}")

    def _counted(self, buyer_id: str) -> dict[str, str]:
        """The proposals this buyer unlocked in the last 30 days, and since when each one counts."""
        since = self.clock() - LIMIT_DAYS
        found: dict[str, str] = {}
        for x in self.book.storage.list(UNLOCKS, buyer_id=buyer_id):
            at = x["counts_from"]
            if at and datetime.fromisoformat(at) > since:
                found[x["template_id"]] = min(at, found.get(x["template_id"], at))
        return found

    def prices_unlocked(self, buyer_id: str) -> int:
        return len(self._counted(buyer_id))

    def _may_unlock(self, buyer_id: str, template_id: str) -> bool:
        counted = self._counted(buyer_id)
        return template_id in counted or len(counted) < self.identity.buyer(buyer_id).price_limit

    async def ask_price(self, principal: Principal, proposal_id: str, ask: PriceAsk) -> Proposal:
        """A buyer says what it is planning, to see a price. The id can be a marketplace listing's."""
        if principal.kind != "buyer":
            raise Forbidden(
                "a buyer asks for a price with its own Buyer Passport", reason="passport_required"
            )
        proposal = await self.open(principal, proposal_id)
        held = self.price_held(principal, proposal)
        if not held:
            return proposal
        passport = principal.passport
        assert passport is not None
        if not (passport.trusted and passport.client):
            raise access.unproven(passport)
        if proposal.stage != Stage.OPEN:
            raise Conflict(f"proposal is {proposal.stage.value}, so its price can't be asked for")
        if ask.flight_end < self.clock().date():
            raise Invalid("the last day has already passed")
        how, over = self._reached_by(principal.id, proposal)
        if how == "ask":
            self._ask_seller(principal, passport, proposal, ask, over)
            return proposal
        fits = held & packages.fitting(proposal, ask.flight_start, ask.flight_end, ask.budget)
        if not fits:
            raise Invalid("nothing held back here fits those dates and that budget", reason="does_not_fit")
        client = passport.client.domain
        self._unlock(proposal, principal.id, client, ask, f"buyer:{principal.id}", fits)
        return proposal

    def _unlock(
        self,
        proposal: Proposal,
        buyer_id: str,
        client: str,
        ask: PriceAsk,
        actor: str,
        lines: set[str] | None = None,
    ) -> None:
        """`lines`: the ones a buyer unlocked for itself. None: every line, because the seller said yes."""
        last = self.unlocked(proposal.template_id, buyer_id, client)
        counts_from = last["counts_from"] if last else None
        if lines is not None:
            lines |= set(last["lines"] or []) if last else set()
            counts_from = self._counted(buyer_id).get(proposal.template_id, self.clock().isoformat())
        plan = {
            **ask.model_dump(mode="json", exclude={"note"}),
            "currency": proposal.line_items[0].price().currency,
        }
        with self.book.storage.transaction():
            self.book.storage.put(
                UNLOCKS,
                f"{proposal.template_id}/{buyer_id}/{client}",
                {
                    "template_id": proposal.template_id,
                    "buyer_id": buyer_id,
                    "client": client,
                    "plan": plan,
                    "lines": None if lines is None else sorted(lines),
                    "counts_from": counts_from,
                    "by": actor,
                    "at": self.clock().isoformat(),
                },
            )
            self.book.log(proposal.proposal_id, "price.unlocked", actor, {"client": client, **plan})

    # --- when the seller decides ----------------------------------------------

    def _price_request(self, principal: Principal, proposal: Proposal) -> CustomRequest | None:
        """The last time this buyer asked for this price, for the same client."""
        client = claimed_client(principal)
        mine = [
            r
            for r in self.requests(buyer_id=principal.id)
            if r.price_for and r.price_for.template_id == proposal.template_id and r.client_domain == client
        ]
        return mine[-1] if mine else None

    def _ask_seller(
        self, principal: Principal, passport: Passport, proposal: Proposal, ask: PriceAsk, over: bool
    ) -> CustomRequest:
        if not self.identity.buyer(principal.id).can_ask:
            raise Forbidden("this seller isn't taking requests from you", reason="requests_off")
        context = {
            "flight": {"start": ask.flight_start.isoformat(), "end": ask.flight_end.isoformat()},
            "budget": ask.budget,
        }
        text = ask.note or f"What does {proposal.name} cost?"
        last, actor, at = self._price_request(principal, proposal), f"buyer:{principal.id}", self.clock()
        if last:
            going = self.turn(last) in ("seller", "buyer")
            same = last.context == context and (not ask.note or ask.note in [m.text for m in last.messages])
            if same and (going or last.messages[-1].kind == "declined"):
                return last  # sent twice, or the same question after a no
            if going:
                return self._from_buyer(last.model_copy(update={"context": context}), principal, text)
        request = CustomRequest(
            request_id=new_id("req"),
            buyer_id=principal.id,
            acting_for=self._proven(principal),
            proof_level=passport.level,
            client_domain=claimed_client(principal),
            message=text,
            context=context,
            messages=[RequestMessage(by="buyer", kind="brief", text=text, actor=actor, at=at)],
            price_for=PriceFor(
                proposal_id=proposal.proposal_id,
                template_id=proposal.template_id,
                name=proposal.name,
                over_limit=over,
            ),
            created_at=at,
        )
        self._save_request(request)
        self.book.log(request.request_id, "request.received", actor, {"price_for": proposal.proposal_id})
        return request

    def show_price(self, request_id: str, actor: str, note: str | None = None) -> CustomRequest:
        """The seller says yes to a buyer that asked for a price."""
        with self.book.storage.transaction():
            request = self.request(request_id)
            if not request.price_for:
                raise Conflict("this request doesn't ask for a price; send a proposal instead")
            self._going(request)
            proposal = self.book.proposal(request.price_for.proposal_id)
            if proposal.stage != Stage.OPEN:
                raise Conflict(f"that proposal is {proposal.stage.value} now; turn the request down")
            flight = request.context["flight"]
            ask = PriceAsk(
                flight_start=flight["start"], flight_end=flight["end"], budget=request.context["budget"]
            )
            assert request.client_domain is not None
            self._unlock(proposal, request.buyer_id, request.client_domain, ask, actor)
            request = request.model_copy(update={"status": "closed"})
            request = self._say(request, "seller", "price", actor, note, waiting_on=None)
            self.book.log(request_id, "request.price_shown", actor, {"proposal_id": proposal.proposal_id})
            return request

    async def relist(self, template_id: str, actor: str) -> list[dict[str, Any]]:
        """Put a proposal up again on every marketplace that has it, so that none goes on showing a price
        the seller now holds back. Returns what could not be moved."""
        up = {
            p.audience.id
            for p in self.book.proposals(template_id=template_id)
            if p.audience.kind == AudienceKind.ROUTE and p.stage == Stage.OPEN
        }
        problems: list[dict[str, Any]] = []
        for route_id in sorted(up):
            moved = await self.set_lists(route_id, actor, [template_id], [template_id])
            problems += [{"marketplace": self.route(route_id).name, **x} for x in moved["problems"]]
        return problems
