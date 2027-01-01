"""Custom requests: a buyer's brief, the conversation about it, and the proposal made for that buyer alone.

* The buyer writes what it needs in plain words. The seller asks for what is missing, sends a proposal or
  turns it down; the buyer answers, asks for a change, accepts, or walks away.
* The conversation is on the request (`messages`), and `turn` says whose move it is. Acceptance is on
  the proposal, like any other.
* A custom proposal holds line items from anywhere in the book. It is kept as a template of its own with a
  `request_id`, so its stock, execution and rate card are those of the line items, and it is never listed.
* Rates start at the buyer's own, and nothing haggles: a counter on a custom proposal is a message, and
  the seller answers it with the proposal's next version.
* An agent, if one is installed, may ask questions and draft options without a person. Its draft waits for
  a person unless the seller lets it answer (`agent_mode`: off | suggest | issue).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Literal

from pydantic import ValidationError

from ..errors import Conflict, Forbidden, Invalid, NotFound, StoreError
from ..models import (
    AgentSuggestion,
    Audience,
    AudienceKind,
    Buyer,
    Counter,
    CustomRequest,
    Decline,
    HistoryEntry,
    Interval,
    IssueTo,
    LineItem,
    Offer,
    OfferLine,
    Principal,
    Proposal,
    RequestMessage,
    SoldAs,
    Stage,
    Template,
    TemplateInput,
    new_id,
)
from . import access
from . import recipient as recipients
from .hooks import Ask, Draft, HookContext, clean_draft, describe_agent_error
from .usage import Usage

if TYPE_CHECKING:
    from .distribution import DistributionEngine as Desk
else:
    Desk = object

REQUESTS = "requests"
AGENT_MODES = ("off", "suggest", "issue")
USUAL_DAYS = 90  # how long an offer lasts when none of its line items is in a proposal with dates
WHICH_CLIENT = "Which client is this for?"
REPEATED = timedelta(days=1)  # the same brief again, with no answer yet, is a retry
Turn = Literal["seller", "buyer", "won", "closed"]
LIVE = (Stage.OPEN, Stage.NEGOTIATING)
WON = (Stage.APPROVAL, Stage.BOOKED, Stage.LIVE, Stage.FAILED)


class Requests(Desk):
    """The part of the Distribution Engine that answers briefs."""

    # --- whose move it is ----------------------------------------------------

    def turn(self, request: CustomRequest) -> Turn:
        if request.status == "closed":
            return "closed"
        if request.proposal_id:
            stage = self.book.proposal(request.proposal_id).stage
            if stage in WON:
                return "won"
            # An offer that ran out while the buyer waited for an answer is still the seller's to answer.
            if stage not in LIVE and not (stage == Stage.EXPIRED and request.waiting_on == "seller"):
                return "closed"
        return request.waiting_on or "closed"

    def live(self, request: CustomRequest) -> Proposal | None:
        """The proposal the buyer can act on now."""
        proposal = self.book.proposal(request.proposal_id) if request.proposal_id else None
        return proposal if proposal and proposal.stage in LIVE else None

    def _going(self, request: CustomRequest) -> None:
        turn = self.turn(request)
        if turn == "won":
            raise Conflict("the buyer has accepted; change or cancel the order instead")
        if turn == "closed":
            raise Conflict(f"request {request.request_id} is closed")

    # --- the buyer -----------------------------------------------------------

    async def submit_request(
        self, principal: Principal, message: str, context: dict[str, Any], key: str | None = None
    ) -> CustomRequest:
        """`key`: the buyer's own. The same one again gives the same request back."""
        if principal.kind != "buyer":
            raise Forbidden("custom requests come from a buyer")
        if not self.identity.buyer(principal.id).can_ask:
            raise Forbidden("this seller isn't taking custom requests from you", reason="requests_off")
        if again := self._sent_before(principal, message, context, key):
            return again
        actor, at = f"buyer:{principal.id}", self.clock()
        request = CustomRequest(
            request_id=new_id("req"),
            buyer_id=principal.id,
            acting_for=self._proven(principal),
            proof_level=principal.passport.level if principal.passport else None,
            client_domain=claimed_client(principal),
            message=message,
            context=context,
            messages=[RequestMessage(by="buyer", kind="brief", text=message, actor=actor, key=key, at=at)],
            created_at=at,
        )
        self._save_request(request)
        self.book.log(request.request_id, "request.received", actor, {"message": message[:200]})
        self._wake_agent(request.request_id)
        return self.request(request.request_id)

    def _sent_before(
        self, principal: Principal, message: str, context: dict[str, Any], key: str | None
    ) -> CustomRequest | None:
        """The request this one repeats: it has the same key, or it says the same with no key and nobody has
        said anything since."""
        client = (self._acts_for(principal), claimed_client(principal))
        for r in self.requests_for(principal):
            if r.price_for:
                continue
            same = (r.message, r.context) == (message, context)
            if key and r.messages[0].key == key:
                if not same:
                    raise Conflict("idempotency_key was already used for a different request")
                return r
            quiet = r.status == "open" and len(r.messages) == 1 and r.messages[0].key is None
            recent = self.clock() - r.created_at < REPEATED
            if same and not key and quiet and recent and (r.acting_for, r.client_domain) == client:
                return r
        return None

    def request_for(self, principal: Principal, request_id: str) -> CustomRequest:
        """A request someone else sent looks exactly like one that does not exist."""
        request = self.request(request_id)
        mine = principal.kind == "buyer" and request.buyer_id == principal.id
        if not mine or (principal.passport and not access.asked_with(principal.passport, request)):
            raise NotFound(f"request {request_id} not found")
        return request

    def requests_for(self, principal: Principal) -> list[CustomRequest]:
        if principal.kind != "buyer":
            return []
        passport = principal.passport
        mine = self.requests(buyer_id=principal.id)
        return [r for r in mine if passport is None or access.asked_with(passport, r)]

    async def reply(
        self,
        principal: Principal,
        request_id: str,
        text: str,
        client: str | None = None,
        key: str | None = None,
    ) -> CustomRequest:
        """The buyer answers a question, adds to its brief, or asks for a change to the proposal it has.
        `client`: which of its clients this is for, if the brief did not say. `key`: the buyer's own; the
        same one again adds nothing."""
        request = self.request_for(principal, request_id)
        if key and any(m.key == key for m in request.messages):
            return request
        self._going(request)
        update: dict[str, Any] = {}
        claimed = claimed_client(principal)
        if request.acting_for is None and request.client_domain in (None, claimed):
            update = {"acting_for": self._proven(principal), "client_domain": claimed}
            if principal.passport:
                update["proof_level"] = principal.passport.level
            elif client:
                known = self._client_named(self.identity.buyer(request.buyer_id), client)
                update["acting_for"] = known or update["acting_for"]
                if known is None:  # for the seller to look into; nothing is issued for it by itself
                    text = f"{text}\nClient: {client}"
            update["client_domain"] = claimed or self._domain(request.buyer_id, update["acting_for"])
        return self._from_buyer(request.model_copy(update=update), principal, text, key)

    async def counter(self, proposal: Proposal, principal: Principal, counter: Counter) -> Proposal:
        """A counter from a buyer. On a custom proposal it is a message, which the seller decides on."""
        if not proposal.request_id:
            return await self.gateway.counter(proposal, principal, counter)
        if proposal.stage not in LIVE:
            raise Conflict(f"proposal is {proposal.stage.value}; only open proposals take counters")
        text = _said(proposal, counter)
        self._from_buyer(self.request(proposal.request_id), principal, text)
        return self.book.proposal(proposal.proposal_id)

    async def decline(self, proposal: Proposal, principal: Principal, decline: Decline) -> Proposal:
        """The buyer walks away from a proposal, and from the request it answered."""
        proposal = await self.gateway.decline(proposal, principal, decline)
        if proposal.request_id:
            self._walked_away(self.request(proposal.request_id), principal, decline.reason)
        return proposal

    async def walk_away(
        self, principal: Principal, request_id: str, reason: str | None = None
    ) -> CustomRequest:
        request = self.request_for(principal, request_id)
        self._going(request)
        if live := self.live(request):
            await self.decline(self.to_deal(principal, live.proposal_id), principal, Decline(reason=reason))
            return self.request(request_id)
        return self._walked_away(request, principal, reason)

    def _from_buyer(
        self, request: CustomRequest, principal: Principal, text: str, key: str | None = None
    ) -> CustomRequest:
        last = request.messages[-1]
        if last.by == "buyer" and last.text == text and not (key and last.key):  # sent twice
            self._save_request(request)
            return request
        kind: Literal["change", "reply"] = "change" if self.live(request) else "reply"
        actor = f"{principal.kind}:{principal.id}"
        # What the agent drafted before this was said no longer answers it.
        request = request.model_copy(update={"suggestion": None, "alternatives": []})
        request = self._say(request, "buyer", kind, actor, text, waiting_on="seller", key=key)
        self.book.log(request.request_id, "request.replied", actor, {"kind": kind, "message": text[:200]})
        self._wake_agent(request.request_id)
        return request

    def _walked_away(self, request: CustomRequest, principal: Principal, reason: str | None) -> CustomRequest:
        actor = f"{principal.kind}:{principal.id}"
        request = request.model_copy(update={"status": "closed"})
        request = self._say(request, "buyer", "withdrawn", actor, reason, waiting_on=None)
        self.book.log(request.request_id, "request.withdrawn", actor, {"reason": reason})
        return request

    # --- the seller ----------------------------------------------------------

    def ask(self, request_id: str, text: str, actor: str) -> CustomRequest:
        """Ask the buyer for what is missing."""
        request = self.request(request_id)
        self._going(request)
        request = self._say(request, "seller", "question", actor, text, waiting_on="buyer")
        self.book.log(request_id, "request.asked", actor, {"message": text[:200]})
        return request

    async def close_request(self, request_id: str, actor: str, reason: str | None = None) -> CustomRequest:
        """Turn a request down. A proposal already sent for it is taken back."""
        request = self.request(request_id)
        self._going(request)
        if live := self.live(request):
            await self.withdraw(live.proposal_id, actor)
        request = request.model_copy(update={"status": "closed"})
        request = self._say(request, "seller", "declined", actor, reason, waiting_on=None)
        self.book.log(request_id, "request.closed", actor, {"reason": reason} if reason else {})
        return request

    async def send(self, request_id: str, offer: Offer, actor: str) -> Proposal:
        """Send the buyer a proposal for this request, or the next version of the one it has."""
        async with self._answering:
            request = self.request(request_id)
            if request.price_for:
                raise Conflict("this buyer asked to see a price; show it, or turn the request down")
            self._going(request)
            live = self.live(request)
            if offer.replaces != (live.version if live else None):
                raise Conflict(
                    f"this request was already answered; the buyer has version {live.version}"
                    if live
                    else "the proposal this replaces is no longer open; send a new one",
                    reason="stale_version",
                )
            self._check_client(request, offer, live)
            if live and self._held(live):
                raise Conflict("the buyer is holding inventory on this proposal; release the hold first")
            unnamed = None
            if live and not recipients.recipient(self.book, self.identity, live).get("advertiser"):
                # Sent before every price named its client. Nobody can accept it, and issued_to never
                # changes, so a new proposal takes its place.
                live, unnamed = None, live
            data, refs = self._composed(request, offer)
            problems = await self._offer_problems(request, offer, data, live)
            if problems:
                raise Invalid("the draft does not pass the gateway's checks", problems=problems)

            if request.template_id:
                template = await self.book.revise_template(request.template_id, data, actor, refs)
            else:
                template = await self.book.shelve(data, actor, refs, request_id=request_id)
                request = request.model_copy(update={"template_id": template.template_id})
                self._save_request(request)
            if live:
                proposal = await self._revise(request, live, template, offer, actor)
            else:
                to = IssueTo(kind=AudienceKind.BUYER, id=request.buyer_id, advertiser=offer.advertiser)
                [proposal] = await self.issue(
                    template.template_id, [to], actor, None, offer.valid_until, request=request, offer=offer
                )
            if unnamed:
                await self.withdraw(unnamed.proposal_id, actor)
            request = self.request(request_id)  # with anything the buyer said while this was priced
            client = request.acting_for or proposal.advertiser
            request = request.model_copy(
                update={
                    "status": "drafted",
                    "proposal_id": proposal.proposal_id,
                    "acting_for": client,
                    # So the conversation is only for that client's passport, as the proposal is.
                    "client_domain": request.client_domain or self._domain(request.buyer_id, client),
                    "offer": offer,
                }
            )
            self._say(
                request,
                "seller",
                "proposal",
                actor,
                offer.note,
                waiting_on="buyer",
                proposal_id=proposal.proposal_id,
                version=proposal.version,
            )
            data_ = {"proposal_id": proposal.proposal_id, "version": proposal.version}
            self.book.log(request_id, "request.answered", actor, data_)
            return proposal

    async def answer(
        self,
        request_id: str,
        template_id: str,
        actor: str,
        line_item_ids: list[str] | None = None,
        rates: dict[str, float] | None = None,
    ) -> Proposal:
        """Answer with one proposal from the book, or some of its lines."""
        return await self.send(request_id, self._offer(Draft(template_id, line_item_ids, rates)), actor)

    async def lines_for(
        self, request_id: str, advertiser: str | None = None, first_day: date | None = None
    ) -> list[dict[str, Any]]:
        """Every line item on sale, at this buyer's own rate, with the audiences it could be offered.
        `advertiser`: the client it is for, when the request does not say. `first_day`: when it would run
        from, since each year has its own prices."""
        request = self.request(request_id)
        buyer = self.identity.buyer(request.buyer_id)
        client = advertiser or self._client_for(request, None, self.live(request))
        window = Interval(start=self.clock(), end=self.clock() + timedelta(days=USUAL_DAYS))
        starts = datetime.combine(first_day, time(tzinfo=UTC)) if first_day else None
        usage, holders, out = Usage(self.book), self.book.holders(), []
        for record in self.book.library.records():
            line = self.book.library.get(record["line_item_id"], window, starts)
            line = await self._own_price(line, buyer, client)
            price = line.price()
            out.append(
                {
                    "line_item_id": line.line_item_id,
                    "name": line.name,
                    "channel": line.channel,
                    "cost_method": price.cost_method,
                    "currency": price.currency,
                    "rate": price.gross_rate,
                    "floor": price.min_rate,
                    "remaining_units": usage.remaining("", line),
                    "audiences": self._audiences(line, buyer.buyer_id),
                    "proposals": [h["name"] for h in holders.get(line.line_item_id, [])],
                }
            )
        return out

    def _audiences(self, line: LineItem, reader: str) -> list[dict[str, Any]]:
        sel = line.selectable("audiences")
        if sel is None:
            return []
        found = {_option(o)["id"]: _option(o) for o in sel.available}
        if sel.available_from and self.book.catalog:
            source = self.book.catalog.get(sel.available_from.catalog, sel.available_from.version)
            for entry in source.seen_by(reader):
                found.setdefault(entry["id"], _option(entry))
        return [{**o, "included": i in sel.included} for i, o in found.items()]

    async def _own_price(self, line: LineItem, buyer: Buyer, advertiser: str | None) -> LineItem:
        extra = {"valid_until": None, "reader": buyer.buyer_id, "line_ids": {}}
        ctx = HookContext(buyer=buyer, discount=buyer.discount_for(advertiser), extra=extra)
        return await self._priced(line, ctx)

    def _client_for(self, request: CustomRequest, offer: Offer | None, live: Proposal | None) -> str | None:
        """The buyer's client a custom proposal is for, which may have a discount of its own."""
        if live and live.advertiser:
            return live.advertiser
        buyer, named = self.identity.buyer(request.buyer_id), offer.advertiser if offer else None
        to = IssueTo(kind=AudienceKind.BUYER, id=request.buyer_id, advertiser=named)
        return advertiser_for(buyer, to, request)

    # --- making the proposal -------------------------------------------------

    def _offer(self, draft: Draft, replaces: int | None = None) -> Offer:
        """A draft that names a proposal's lines, or line items from anywhere, as an offer of line items."""
        library, codes, sold_as = self.book.library, {}, None
        if draft.template_id:
            template = self.book.template(draft.template_id)
            if template.retired:
                raise Conflict(f"template {draft.template_id} is retired")
            for code in (li.line_item_id for li in template.line_items):
                codes[code] = codes[library.key(draft.template_id, code)] = library.key(
                    draft.template_id, code
                )
            named = draft.line_item_ids or [li.line_item_id for li in template.line_items]
            if not set(named) <= set(codes):
                raise Invalid("some line_item_ids are not on this template")
        else:
            named = draft.line_item_ids or []
            for line_id in named:
                if library.record(line_id)["retired"]:
                    raise Conflict(f"line item {line_id} is retired")
        rates = {codes.get(k, k): v for k, v in (draft.rates or {}).items()}
        ids = list(dict.fromkeys(codes.get(x, x) for x in named))
        if draft.template_id:
            sold_as = self._sold_as(template, set(ids))
        return Offer(
            based_on=draft.template_id,
            sold_as=sold_as,
            lines=[OfferLine(line_item_id=i, rate=rates.get(i)) for i in ids],
            replaces=replaces,
        )

    def _composed(self, request: CustomRequest, offer: Offer) -> tuple[TemplateInput, dict[str, str]]:
        """The offer as a template: its line items in full, on the dates of the proposals they are sold in."""
        ids, at = [li.line_item_id for li in offer.lines], self.clock()
        holders = self.book.holders()
        held_in = {h["template_id"] for i in ids for h in holders.get(i, [])}
        sold_in = [self.book.template(x) for x in held_in]
        shelf = [t for t in sold_in if t.valid_until > at]
        base = self.book.template(offer.based_on) if offer.based_on else None
        # A line item that needs a person's approval in any proposal needs it here too.
        must_approve = any(t.approval_required for t in [*sold_in, *([base] if base else [])])
        if base:
            shelf = [base]
        window = Interval(
            start=min([at, *(t.valid_from for t in shelf)]),
            end=max((t.valid_until for t in shelf), default=at + timedelta(days=USUAL_DAYS)),
        )
        if offer.valid_until and offer.valid_until <= at:
            raise Invalid("the offer has to end after today")
        if offer.flight_end:  # nobody can accept it once its last day is over
            over = datetime.combine(offer.flight_end + timedelta(days=1), time(tzinfo=UTC))
            if over <= at:
                raise Invalid("the last day is in the past")
            if offer.valid_until and offer.valid_until > over:
                raise Invalid("the offer has to end by its last day")
            window = Interval(start=window.start, end=min(window.end or over, over))
        if window.end is None or (window.end <= at and not offer.valid_until):
            raise Invalid("the proposal this starts from is past its last day")
        if offer.valid_until and offer.valid_until > window.end:
            window = Interval(start=window.start, end=offer.valid_until)
        sold_as = offer.sold_as or (self._sold_as(base, set(ids)) if base else SoldAs())
        body = {
            "name": offer.name or (base.name if base else self._title(request, offer)),
            "description": offer.description or (base.description if base else ""),
            "line_items": ids,
            "sold_as": sold_as.limited_to(set(ids)),
            "offer_window": window,
            "case_studies": base.case_studies if base else [],
            "approval_required": must_approve,
        }
        filled, refs = self.book.compose(_plain(body), request.template_id)
        try:
            return TemplateInput.model_validate(filled), refs
        except ValidationError as exc:
            raise Invalid("; ".join(e["msg"] for e in exc.errors())) from exc

    def _title(self, request: CustomRequest, offer: Offer) -> str:
        buyer = self.identity.buyer(request.buyer_id)
        to = IssueTo(kind=AudienceKind.BUYER, id=buyer.buyer_id, advertiser=offer.advertiser)
        client = buyer.advertiser_parties.get(advertiser_for(buyer, to, request) or "")
        return f"Proposal for {client.legal_name if client else buyer.name}"[:120]

    def _sold_as(self, base: Template, ids: set[str]) -> SoldAs:
        """A shelf proposal's terms, naming its lines by their own ids."""
        own = {c: self.book.library.key(base.template_id, c) for c in self.book.line_codes(base.template_id)}
        unlocks = [
            u.model_copy(
                update={
                    "applies_to": [own.get(x, x) for x in u.applies_to],
                    "add_ons": [own.get(x, x) for x in u.add_ons],
                }
            )
            for u in base.sold_as.unlocks
        ]
        return base.sold_as.model_copy(update={"unlocks": unlocks}).limited_to(ids)

    async def _offer_problems(
        self, request: CustomRequest, offer: Offer, data: TemplateInput, live: Proposal | None
    ) -> list[str]:
        """The gateway's verdict, before anything is saved."""
        template = Template(template_id=request.template_id or "draft", **data.model_dump())
        client = self._client_for(request, offer, live)
        ctx = self._price_ctx(template, self._buyer(request.buyer_id), client, template.valid_until)
        mine = live.proposal_id if live else None
        lines = template.line_items
        return (await self._price_and_check(template, lines, ctx, offer, request, mine))[1]

    async def check_draft(self, request: CustomRequest, offer: Offer) -> list[str]:
        """What would stop this offer from being sent. Nothing is saved or issued."""
        try:
            data, _ = self._composed(request, offer)
            return await self._offer_problems(request, offer, data, self.live(request))
        except StoreError as exc:
            return [str(p) for p in exc.details.get("problems") or []] or [exc.message]

    async def _revise(
        self, request: CustomRequest, proposal: Proposal, template: Template, offer: Offer, actor: str
    ) -> Proposal:
        """The next version of a custom proposal, with what the buyer asked for since the last one."""
        until = offer.valid_until or template.valid_until
        ctx = self._price_ctx(template, self._audience(proposal.audience), proposal.advertiser, until)
        lines, _ = await self._price_and_check(
            template, template.line_items, ctx, offer, request, proposal.proposal_id
        )
        if self.book.catalog is not None:
            lines = [self.book.catalog.for_reader(li, proposal.audience.id) for li in lines]
        version = proposal.version + 1
        # A request answered before it had a conversation has only its brief and what was said since.
        sent = next((i for i, m in reversed(list(enumerate(request.messages))) if m.kind == "proposal"), 0)
        asked = [
            HistoryEntry(version=proposal.version, actor="buyer", action="requested", at=m.at, message=m.text)
            for m in request.messages[sent + 1 :]
            if m.by == "buyer"
        ]
        entry = HistoryEntry(
            version=version,
            actor="seller",
            action="countered" if asked else "published",
            at=self.clock(),
            message=offer.note,
        )
        revised = proposal.model_copy(
            update={
                "version": version,
                "template_id": template.template_id,
                "request_id": request.request_id,
                "name": template.name,
                "description": template.description,
                "case_studies": template.case_studies,
                "offer_window": Interval(start=proposal.offer_window.start, end=until),
                "sold_as": template.sold_as,
                "line_items": lines,
                "withdrawn_lines": [],
                "left_out": [],
                "template_version": template.version,
                "line_versions": self._line_versions(template.template_id, lines),
                "negotiation_history": [*proposal.negotiation_history, *asked, entry],
            }
        )
        kind = "proposal.updated" if proposal.stage == Stage.OPEN else "proposal.revised"
        return self.book.record(
            revised, kind, actor, {"version": version, "template_version": template.version}
        )

    # --- which client --------------------------------------------------------

    def _proven(self, principal: Principal) -> str | None:
        """The client the caller acts for, on the buyer's record. A trusted passport puts it there."""
        passport = principal.passport
        if principal.acting_for or passport is None or not passport.trusted or not passport.client:
            return principal.acting_for
        return self._client(principal)

    def _acts_for(self, principal: Principal) -> str | None:
        """The client on the buyer's record the caller acts for, without putting one there."""
        party, buyer = claimed_client(principal), self.identity.buyer(principal.id)
        if principal.acting_for or not party or not (principal.passport and principal.passport.trusted):
            return principal.acting_for
        return self._client_named(buyer, party)

    def _client_named(self, buyer: Buyer, client: str) -> str | None:
        asked = client.strip().lower()
        parties = buyer.advertiser_parties
        return next(
            (
                a
                for a in buyer.advertisers
                if asked == a.lower()
                or (a in parties and asked in (parties[a].domain or "", parties[a].legal_name.lower()))
            ),
            None,
        )

    def _domain(self, buyer_id: str, client: str | None) -> str | None:
        party = self.identity.buyer(buyer_id).advertiser_parties.get(client or "")
        return party.domain.lower() if party else None

    def client_of(self, request: CustomRequest) -> str | None:
        """The client on the buyer's record that a request is for."""
        return asked_for(self.identity.buyer(request.buyer_id), request)

    def _check_client(self, request: CustomRequest, offer: Offer, live: Proposal | None) -> None:
        """A price goes out only for a client the proposal can name, and only for the one that asked."""
        if live and live.advertiser:
            if offer.advertiser not in (None, live.advertiser):
                raise Conflict("a proposal's client cannot change; the buyer has to send a new request")
            return
        said = request.acting_for or request.client_domain
        if said and offer.advertiser and offer.advertiser != self.client_of(request):
            raise Conflict("a request's client cannot change; the buyer has to send a new request")
        if not self._unnamed(request, offer):
            return
        if said:
            name = self.identity.buyer(request.buyer_id).name
            raise Conflict(
                f"add {said}'s domain and legal name to {name} before sending a price",
                reason="client_required",
            )
        raise Conflict("ask which client this is for before sending a price", reason="client_required")

    def _unnamed(self, request: CustomRequest, offer: Offer | None = None) -> bool:
        """Whether a proposal sent now would name no client, so that its price could not be agreed."""
        named = offer.advertiser if offer else None
        to = IssueTo(kind=AudienceKind.BUYER, id=request.buyer_id, advertiser=named)
        advertiser = advertiser_for(self.identity.buyer(request.buyer_id), to, request)
        return not recipients.issued_to(self.book, self.identity, to, advertiser).get("advertiser")

    # --- the agent -----------------------------------------------------------

    def _wake_agent(self, request_id: str) -> None:
        """The agent works after the buyer has its answer: never in the request path."""
        if self.agent and self.settings.agent_mode != "off":
            task = asyncio.create_task(self.run_agent(request_id))
            self._pending.add(task)
            task.add_done_callback(self._pending.discard)

    async def drain(self) -> None:
        """Wait for agent drafts still running (tests, seeding, shutdown)."""
        while self._pending:
            await asyncio.gather(*list(self._pending), return_exceptions=True)

    async def run_agent(self, request_id: str) -> CustomRequest:
        """Give the agent the conversation. A question goes to the buyer at once. In `suggest` mode (the
        default) a person sends its draft; in `issue` mode a draft that passes every check goes out. Any
        agent failure leaves the request with the team."""
        request = self.request(request_id)
        if (
            not self.agent or self.turn(request) != "seller" or request.price_for
        ):  # a price is a person's call
            return request
        actor = f"agent:{self.agent.name}"
        try:
            answer: Ask | list[Draft] | None
            if self._unnamed(request):  # before any price
                # One the buyer named that isn't on its record is for a person to look into.
                said = request.acting_for or request.client_domain
                answer = None if said else Ask(WHICH_CLIENT)
            else:
                shelf = await self._shelf(
                    self.identity.buyer(request.buyer_id), self._client_for(request, None, self.live(request))
                )
                raw = await asyncio.wait_for(
                    self.agent.draft(request, shelf), timeout=self.settings.agent_timeout
                )
                answer = clean_draft(raw)
        except Exception as exc:  # an agent must never break the store
            self.book.log(request_id, "request.agent_failed", actor, {"error": describe_agent_error(exc)})
            return request
        if isinstance(answer, Ask):
            return self._agent_asks(request, answer.text, actor)
        if answer is None:
            self.book.log(request_id, "request.agent_passed", actor)
            return request

        options = [await self._option(request, d) for d in answer]
        if self._moved_on(request):
            return self.request(request_id)
        # The one it recommends comes first, unless it can't be sent and another can.
        best = next((o for o in options if not o.problems), options[0])
        others = [o for o in options if o is not best]
        request = self.request(request_id).model_copy(update={"suggestion": best, "alternatives": others})
        self._save_request(request)
        summary = {"template_id": best.template_id, "options": len(options), "problems": best.problems}
        if best.problems:
            self.book.log(request_id, "request.agent_draft_rejected", "gateway", summary)
        elif self.settings.agent_mode == "issue":
            await self.issue_suggestion(request_id, actor)
        else:
            self.book.log(request_id, "request.agent_suggested", actor, summary)
        return self.request(request_id)

    def _moved_on(self, request: CustomRequest) -> bool:
        """Whether something was said while the agent worked, so its answer is to an older conversation."""
        current = self.request(request.request_id)
        return len(current.messages) != len(request.messages) or self.turn(current) != "seller"

    def _agent_asks(self, request: CustomRequest, text: str, actor: str) -> CustomRequest:
        if self._moved_on(request):
            return self.request(request.request_id)
        asked = [m.text for m in request.messages if m.agent and m.kind == "question"]
        if len(asked) >= self.settings.agent_questions or text in asked:
            self.book.log(request.request_id, "request.agent_passed", actor, {"question": text[:200]})
            return request
        return self.ask(request.request_id, text, actor)

    async def _shelf(self, buyer: Buyer, client: str | None) -> list[Template]:
        """The proposals on sale at this buyer's own rates, each line by the id it has in the book."""
        out = []
        for t in self.book.templates():
            if t.valid_until <= self.clock():
                continue
            if t.price_access == "ask" and self.settings.agent_mode == "issue":
                continue  # only a person shows this price, and here nobody checks what the agent sends
            ctx = self._price_ctx(t, buyer, client, t.valid_until)
            lines = [await self._priced(li, ctx) for li in t.line_items]
            ids = ctx.extra["line_ids"]
            lines = [li.model_copy(update={"line_item_id": ids[li.line_item_id]}) for li in lines]
            out.append(t.model_copy(update={"line_items": lines}))
        return out

    async def _option(self, request: CustomRequest, draft: Draft) -> AgentSuggestion:
        assert self.agent is not None
        live = self.live(request)
        offer, problems = None, []
        try:
            offer = self._offer(draft, live.version if live else None)
        except StoreError as exc:
            problems = [exc.message]
        return AgentSuggestion(
            agent=self.agent.name,
            name=draft.name,
            template_id=draft.template_id,
            line_item_ids=draft.line_item_ids,
            rates=draft.rates,
            rationale=draft.rationale,
            offer=offer,
            problems=await self.check_draft(request, offer) if offer else problems,
            at=self.clock(),
        )

    async def issue_suggestion(self, request_id: str, actor: str) -> Proposal:
        """Send the agent's recommended draft as it stands. To change it first, use `send`."""
        s = self.request(request_id).suggestion
        if s is None:
            raise NotFound(f"request {request_id} has no agent suggestion")
        offer = s.offer or self._offer(Draft(s.template_id, s.line_item_ids, s.rates))
        return await self.send(request_id, offer, actor)

    # --- storage -------------------------------------------------------------

    def request(self, request_id: str) -> CustomRequest:
        body = self.book.storage.get(REQUESTS, request_id)
        if body is None:
            raise NotFound(f"request {request_id} not found")
        return CustomRequest.model_validate(body)

    def requests(self, buyer_id: str | None = None) -> list[CustomRequest]:
        where = {"buyer_id": buyer_id} if buyer_id else {}
        return [CustomRequest.model_validate(b) for b in self.book.storage.list(REQUESTS, **where)]

    def _save_request(self, request: CustomRequest) -> None:
        self.book.storage.put(REQUESTS, request.request_id, request.model_dump(mode="json"))

    def _say(
        self,
        request: CustomRequest,
        by: Literal["buyer", "seller"],
        kind: str,
        actor: str,
        text: str | None,
        *,
        waiting_on: Literal["buyer", "seller"] | None,
        **sent: Any,
    ) -> CustomRequest:
        """Add one entry to the conversation, and say whose move it is now."""
        said = RequestMessage.model_validate(
            {"by": by, "kind": kind, "text": text or None, "actor": actor, "at": self.clock(), **sent}
            | {"agent": by == "seller" and actor.startswith("agent:")}
        )
        request = request.model_copy(update={"messages": [*request.messages, said], "waiting_on": waiting_on})
        self._save_request(request)
        return request


def claimed_client(principal: Principal) -> str | None:
    passport = principal.passport
    return passport.client.domain if passport and passport.client else None


def asked_for(buyer: Buyer, request: CustomRequest) -> str | None:
    """The client on the buyer's record that a request names: the one the buyer acts for, or the one its
    passport is about, by domain, whether or not that client has confirmed it."""
    parties = buyer.advertiser_parties
    if request.acting_for:
        return request.acting_for if request.acting_for in parties else None
    domain = request.client_domain
    return next(
        (
            a
            for a in buyer.advertisers
            if domain and a in parties and parties[a].domain.lower() == domain.lower()
        ),
        None,
    )


def advertiser_for(buyer: Buyer | None, audience: Audience, request: CustomRequest | None) -> str | None:
    """Which of the buyer's advertisers this copy is for: the one the seller names, or the one the buyer's
    request was for, if its company details are on record. A request that does not say is for the buyer's
    only advertiser on record, so that the copy can be agreed (spec §5.5.2)."""
    named = audience.advertiser if isinstance(audience, IssueTo) else None
    if named is None:
        if request is None or buyer is None:
            return None
        if request.acting_for or request.client_domain:
            return asked_for(buyer, request)
        if request.proof_level is not None:
            return None  # the proof names no client; never guess one
        known = [a for a in buyer.advertisers if a in buyer.advertiser_parties]
        return known[0] if len(known) == 1 else None
    if buyer is None:
        raise Invalid("an advertiser is named for a buyer, not for a route")
    if named not in buyer.advertisers:
        raise Invalid(f"{buyer.name} does not act for {named}", available=sorted(buyer.advertisers))
    if named not in buyer.advertiser_parties:
        raise Invalid(f"add {named}'s domain and legal name to {buyer.name} before issuing for it")
    return named


def _said(proposal: Proposal, counter: Counter) -> str:
    """A counter in words, for the conversation."""
    asks = [
        f"{proposal.line(a.line_item_id).name}: {a.gross_rate:,.2f} "
        f"{proposal.line(a.line_item_id).price(a.cost_method).cost_method}"
        for a in counter.asks
    ]
    asks += [f"{proposal.line(m.line_item_id).name}: {m.metric} {m.value:g}" for m in counter.metrics]
    asks += [
        f"{proposal.line(m.line_item_id).name}: materials due {m.materials_due}"
        for m in counter.materials_due
    ]
    return "\n".join([*([counter.note] if counter.note else []), *asks])


def _option(option: Any) -> dict[str, Any]:
    if isinstance(option, dict):
        return {"id": str(option.get("id")), "name": option.get("name") or str(option.get("id"))}
    return {"id": str(option), "name": str(option)}


def _plain(body: dict[str, Any]) -> dict[str, Any]:
    def dump(v: Any) -> Any:
        if hasattr(v, "model_dump"):
            return v.model_dump(mode="json", exclude_none=True)
        return [dump(x) for x in v] if isinstance(v, list) else v

    return {k: dump(v) for k, v in body.items()}
