"""People who sign in to this store with a code sent to their work email (Buyer Passport § 6).

An AI assistant cannot show who is using it, and a person has no key. So the store checks the person, then
gets a sign-in proof from the registry that says which company they belong to and which client it buys for.
The assistant only ever gets this store's own token.

* A **session** is one browser. It lasts up to 30 days from the code that started it.
* A **link** is one assistant, connected by one person for one client. It ends when its session would have.
* A **question** is a deal an assistant wants to make. Only a person can say yes to it, on a page here.

Codes, tokens and browser sessions are kept as hashes. The proof never leaves the store.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..errors import Conflict, Forbidden, Invalid, NotFound, StoreError, Unauthorized
from ..models import Booking, ChangeRequest, Commitment, Principal, new_id
from ..passport import DEAL_MAX_AGE, DOMAIN, LIST_MAX_AGE, RETRY, Passport, PassportRefused, b64url

if TYPE_CHECKING:
    from ..mail import SendMail
    from ..store import ProposalStore

MINUTE, HOUR, DAY = 60, 3600, 86_400
CODE_LIFE, CODE_TRIES = 10 * MINUTE, 5
SESSION_LIFE, TOKEN_LIFE = 30 * DAY, HOUR
APPROVE_WITHIN = DAY  # a code this fresh is needed to approve a deal (§ 6.4)
QUESTION_LIFE = DAY
TICKET_LIFE = 15 * MINUTE
APP_LIFE = 30 * DAY  # an assistant that registered and was never used
TO_ONE_ADDRESS, FROM_ONE_SOURCE = 5, 30  # codes an hour. The first is for each source, so that a stranger
TO_ONE_ADDRESS_IN_ALL = 15  # can't easily use up someone else's
REUSE_GRACE = 30  # an assistant may send two renewals at once
TOKEN = "pss_"
ENDS = ("buyer_unknown", "sign_in_not_allowed")  # refusals that end a link for good

KEY = "passport_key"
TRIES, SENT = "signin_codes", "signin_sent"
SESSIONS, LINKS, TOKENS = "signin_sessions", "signin_links", "signin_tokens"
APPS, TICKETS = "signin_apps", "signin_tickets"
QUESTIONS = "signin_questions"
Kind = Literal["accept", "change", "answer"]
# Not every address the mail rules allow: "=?" starts encoded text and "%" an old kind of forwarding, and with
# either a mail program can send to another address than the one after the @.
EMAIL = re.compile(r"(?=.{1,64}$)[a-z0-9_+'-]+(\.[a-z0-9_+'-]+)*")


class NeedsPerson(StoreError):
    """Not an error to the caller: the deal is waiting for a person. See `api/app.py`."""

    status = 202
    code = "needs_approval"

    def __init__(self, address: str) -> None:
        super().__init__(
            "Not done yet: a person has to approve this. Give them the link, and don't open it yourself. "
            "Once they say they have approved it, check proposal_status."
        )
        self.address = address

    def to_dict(self) -> dict[str, Any]:
        return {"state": "needs_approval", "message": self.message, "approve_at": self.address}


def hashed(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def address(text: str) -> str:
    """A work email address, in the one form the store keeps. Raises for anything else."""
    name, _, domain = text.strip().lower().rpartition("@")
    if not EMAIL.fullmatch(name) or not re.fullmatch(DOMAIN, domain) or len(domain) > 253:
        raise Invalid("that isn't an email address")
    return f"{name}@{domain}"


def client_domain(text: str) -> str | None:
    """`nike.com` from what a person typed: a domain, or an address copied from a browser."""
    domain = re.sub(r"^[a-z]+://", "", text.strip().lower()).split("/")[0].removeprefix("www.")
    if domain and not re.fullmatch(DOMAIN, domain):
        raise Invalid("type the client's website, such as voltmotors.example")
    return domain or None


class SignIn:
    def __init__(self, store: ProposalStore, send: SendMail | None) -> None:
        self.store, self.storage, self.passports = store, store.storage, store.passports
        self.send = send
        self._tried: dict[str, float] = {}  # when each link's proof was last asked for, and not got
        self._purged = 0.0

    @property
    def on(self) -> bool:
        return self.store.settings.passport_sign_in and self.passports.on

    @property
    def url(self) -> str:
        return self.passports.url

    @property
    def seller(self) -> str:
        return self.store.settings.seller_domain.strip().lower()

    def problem(self) -> str | None:
        """What still has to be set before anyone can sign in."""
        if self.send is None:
            return "Set a mail server"
        return None if self.seller else "Set your domain"

    def now(self) -> float:
        return self.store.clock().timestamp()

    def sign_code(self, challenge: str) -> str:
        """Signs the registry's challenge, to show this store holds its key (§ 8.5). It signs nothing else, so
        the key can't be used to agree to anything."""
        start = f"buyer-passport-seller:{self.passports.issuer}:{self.seller}:"
        nonce = challenge.removeprefix(start)
        if not self.seller or nonce == challenge or not re.fullmatch(r"[A-Za-z0-9_-]{16,128}", nonce):
            raise Invalid("That isn't a code from your registry for your domain")
        return b64url(self.key().sign(challenge.encode()))

    def key(self) -> Ed25519PrivateKey:
        """This seller's own key, registered in the Agent Registry (§ 8.5). Made the first time."""
        self.storage.insert("config", KEY, {"seed": Ed25519PrivateKey.generate().private_bytes_raw().hex()})
        saved = self.storage.get("config", KEY)
        assert saved is not None
        return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(saved["seed"]))

    def _get(self, kind: str, id: str) -> dict[str, Any] | None:
        found = self.storage.get(kind, id)
        return found if found and found["until"] > self.now() else None

    def purge(self) -> None:
        now = self.now()
        if now - self._purged < MINUTE:
            return
        self._purged = now
        for kind in (TRIES, SENT, SESSIONS, LINKS, TOKENS, APPS, TICKETS, QUESTIONS):
            self.storage.delete_below(kind, "until", now)

    # --- the code (§ 6.2) ------------------------------------------------------------

    def count(self, who: str, most: int) -> bool:
        """Count one more, unless there were already that many in the last hour."""
        now = self.now()
        with self.storage.transaction():
            sent = [x for x in self.storage.list(SENT, who=who) if x["until"] > now]
            if len(sent) >= most:
                return False
            self.storage.put(SENT, secrets.token_hex(12), {"who": who, "until": now + HOUR})
            return True

    async def start(self, email: str, source: str) -> str:
        """Send a code. Returns the secret for this browser's cookie; the code works only beside it. Whether
        anyone knows the address is not said, or looked up, until the code is entered."""
        self.purge()
        email = address(email)
        if self.problem():
            raise Conflict("nobody can sign in here yet")
        name, domain = email.split("@")
        box = f"{name.split('+')[0]}@{domain}"  # sam+1@ and sam+2@ are one person's mail
        if not (
            self.count(f"from:{hashed(source)}", FROM_ONE_SOURCE)
            and self.count(f"to:{hashed(f'{box} {source}')}", TO_ONE_ADDRESS)
            and self.count(f"to:{hashed(box)}", TO_ONE_ADDRESS_IN_ALL)
        ):
            raise Conflict("too many codes were asked for. Try again in an hour")
        browser, code = secrets.token_urlsafe(32), f"{secrets.randbelow(1_000_000):06d}"
        self.storage.put(
            TRIES,
            hashed(browser),
            {
                "email": email,
                "code": hashed(browser + code),
                "left": CODE_TRIES,
                "until": self.now() + CODE_LIFE,
            },
        )
        name = self.store.settings.seller_name
        assert self.send is not None
        await self.send(
            email,
            f"{code} is your code for {name}",
            f"Your code to sign in to {name} is {code}\n\n"
            f"Type it only on {name}'s own page, at {self.url}. It works for 10 minutes.\n"
            "Don't give it to anyone, and don't paste it into an AI assistant.\n\n"
            "If you didn't ask for it, ignore this email.\n",
        )
        return browser

    def waiting_for(self, browser: str) -> str | None:
        """The address this browser's code went to, while it still works."""
        found = self._get(TRIES, hashed(browser)) if browser else None
        return found["email"] if found and found["left"] > 0 else None

    def finish(self, browser: str, code: str) -> str:
        """Check the code. Returns the secret for a new signed-in browser session."""
        key, code = hashed(browser), re.sub(r"\D", "", code)
        with self.storage.transaction():
            found = self._get(TRIES, key)
            if found is None or found["left"] <= 0:
                raise Forbidden("that code has expired. Ask for a new one", reason="code_expired")
            right = secrets.compare_digest(found["code"], hashed(browser + code))
            if right:
                self.storage.delete(TRIES, key)
            else:
                self.storage.put(TRIES, key, {**found, "left": found["left"] - 1})
        if not right:
            raise Forbidden("that isn't the code we sent", reason="code_wrong")
        session, now = secrets.token_urlsafe(32), self.now()
        self.storage.put(
            SESSIONS, hashed(session), {"email": found["email"], "code_at": now, "until": now + SESSION_LIFE}
        )
        return session

    def session(self, secret: str) -> dict[str, Any] | None:
        return self._get(SESSIONS, hashed(secret)) if secret else None

    def sign_out(self, secret: str) -> None:
        self.storage.delete(SESSIONS, hashed(secret))

    # --- the proof (§ 4.5, § 9.2) --------------------------------------------------------

    async def prove(
        self, email: str, client: str | None, max_age: float = LIST_MAX_AGE
    ) -> tuple[Passport, str]:
        """A new proof from the registry for someone who has signed in here. When the registry has no usable
        link to the client, the proof names no client."""
        token = await self.passports.ask_sign_in(self.key(), email, client)
        passport = await self.passports.check_sign_in(token, self.seller, max_age)
        if passport.client and passport.client.domain != client:
            raise PassportRefused("client_mismatch", "the registry proved another client than was asked", 403)
        return passport, token

    def principal(self, passport: Passport) -> Principal:
        """The buyer a proof belongs to here. A company that is new asks for access by signing in."""
        self.store.distribution.met(passport)
        return self.store.identity.from_passport(passport, {})

    # --- assistants -----------------------------------------------------------------------

    def connect(self, session: dict[str, Any], app_id: str, app: str, passport: Passport, proof: str) -> str:
        link = new_id("link")
        body = {
            "link_id": link,
            "email": session["email"],
            "app_id": app_id,
            "app": app,
            "buyer": passport.buyer.domain,
            "client": passport.client.domain if passport.client else None,
            "proof": proof,
            "renew_at": (passport.iat + passport.exp) / 2,
            "at": self.store.clock().isoformat(),
            "until": session["code_at"] + SESSION_LIFE,
        }
        self.storage.put(LINKS, link, body)
        return link

    def links(self, email: str) -> list[dict[str, Any]]:
        now = self.now()
        return [x for x in self.storage.list(LINKS, email=email) if x["until"] > now]

    def _mine(self, email: str, link_id: str) -> dict[str, Any]:
        link = self._get(LINKS, link_id)
        if link is None or link["email"] != email:
            raise NotFound("that assistant is not connected")
        return link

    async def switch(self, email: str, link_id: str, client: str | None) -> Passport:
        """Use a connected assistant for another client, with no new code (§ 6.1)."""
        link = self._mine(email, link_id)
        passport, proof = await self.prove(email, client)
        if client is None or passport.client:
            self._renewed(link, passport, proof, switch=True)
        return passport

    def disconnect(self, email: str, link_id: str) -> None:
        self._end(self._mine(email, link_id)["link_id"])

    def _end(self, link_id: str) -> None:
        with self.storage.transaction():
            self.storage.delete(LINKS, link_id)
            for t in self.storage.list(TOKENS, link_id=link_id):
                self.storage.delete(TOKENS, t["id"])

    def _renewed(self, link: dict[str, Any], passport: Passport, proof: str, switch: bool = False) -> bool:
        """Keep a new proof. False, with nothing kept, when the link changed while the registry was asked. A
        client whose link to the agency ended stays on a renewed link, in case it is confirmed again."""
        if passport.buyer.domain != link["buyer"]:
            self._end(link["link_id"])
            raise Unauthorized("sign in again")
        changed = {
            "client": (passport.client.domain if passport.client else None) if switch else link["client"],
            "proof": proof,
            "renew_at": (passport.iat + passport.exp) / 2,
        }
        with self.storage.transaction():
            now = self.storage.get(LINKS, link["link_id"])
            same = now and (now["client"], now["proof"]) == (link["client"], link["proof"])
            if not now or not (switch or same):
                return False
            self.storage.put(LINKS, link["link_id"], {**now, **changed})
            return True

    def issue(self, link_id: str, app_id: str) -> tuple[str, str]:
        """An access token for an hour and the token that renews it."""
        link = self._get(LINKS, link_id)
        if link is None:
            raise Unauthorized("sign in again")
        pair = TOKEN + secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        ends = {"access": min(self.now() + TOKEN_LIFE, link["until"]), "refresh": link["until"]}
        for (kind, until), token in zip(ends.items(), pair, strict=True):
            id = hashed(token)
            body = {"id": id, "kind": kind, "link_id": link_id, "app_id": app_id, "until": until}
            self.storage.put(TOKENS, id, body)
        return pair

    def token(self, token: str, kind: Literal["access", "refresh"]) -> dict[str, Any] | None:
        found = self._get(TOKENS, hashed(token))
        return found if found and found["kind"] == kind and self._get(LINKS, found["link_id"]) else None

    def use_refresh(self, token: str) -> bool:
        """True the first time. A second use means two hold it, and one may be a thief: the link ends."""
        with self.storage.transaction():
            found = self.token(token, "refresh")
            if found is None:
                return False
            if "used" not in found:
                self.storage.put(TOKENS, found["id"], {**found, "used": self.now()})
                return True
            if self.now() - found["used"] > REUSE_GRACE:
                self._end(found["link_id"])
            return False

    def revoke(self, token: str) -> None:
        if found := self.storage.get(TOKENS, hashed(token)):
            self._end(found["link_id"])

    async def caller(self, token: str) -> Principal:
        """The buyer behind an assistant's token, on a proof that is good now (§ 6.3)."""
        self.purge()
        found = self.token(token, "access")
        link = self._get(LINKS, found["link_id"]) if found else None
        if link is None:
            raise Unauthorized("sign in again")
        return self.principal(await self._proof(link))

    async def _proof(self, link: dict[str, Any]) -> Passport:
        now, id, held = self.now(), link["link_id"], None
        try:
            held = await self.passports.check_sign_in(link["proof"], self.seller)
        except PassportRefused as exc:
            if exc.reason not in ("proof_expired", "proof_cancelled"):
                raise
        if held and (now < link["renew_at"] or now - self._tried.get(id, 0) < RETRY):
            return held
        try:
            passport, proof = await self.prove(link["email"], link["client"])
        except PassportRefused as exc:
            if exc.status == 503 and held:  # the registry is down: go on until the proof runs out
                self._tried[id] = now
                return held
            if exc.reason in ENDS:
                self._end(id)
            raise
        self._tried.pop(id, None)
        if self._renewed(link, passport, proof):
            return passport
        changed = self._get(LINKS, id)  # the person switched its client, or another call renewed it
        if changed is None:
            raise Unauthorized("sign in again")
        return await self._proof(changed)

    # --- a person says yes (§ 6.4) -----------------------------------------------------------

    def ask(self, who: Principal, kind: Kind, proposal_id: str, body: dict[str, Any]) -> NeedsPerson:
        """Put a deal to a person. The same deal asked for again gets the same page."""
        assert who.passport is not None
        client = who.passport.client.domain if who.passport.client else None
        what = {"kind": kind, "proposal_id": proposal_id, "buyer_id": who.id, "client": client}
        what |= {"version": self.store.book.proposal(proposal_id).version, "body": body}
        same = hashed(json.dumps(what, sort_keys=True, default=str))
        now = self.now()
        open_ones = [q for q in self.storage.list(QUESTIONS, same=same) if q["until"] > now]
        if waiting := [q for q in open_ones if q["state"] == "waiting"]:
            id = waiting[0]["id"]
        else:
            id = secrets.token_urlsafe(24)
            self.storage.put(
                QUESTIONS,
                id,
                {**what, "id": id, "same": same, "state": "waiting", "until": now + QUESTION_LIFE},
            )
        return NeedsPerson(f"{self.url}/approve/{id}")

    async def look(
        self, session: dict[str, Any], id: str, max_age: float = LIST_MAX_AGE
    ) -> tuple[dict[str, Any], Principal, str]:
        """A question, and the person reading it as the buyer it was asked for. To anyone else it does not
        exist."""
        question = self._get(QUESTIONS, id)
        if question is None:
            raise NotFound("there is no such deal to approve")
        passport, proof = await self.prove(session["email"], question["client"], max_age)
        who = self.principal(passport)
        client = passport.client.domain if passport.client else None
        if (who.id, client) != (question["buyer_id"], question["client"]):
            raise NotFound("there is no such deal to approve")
        return question, who, proof

    async def effect(self, question: dict[str, Any], booking_id: str) -> tuple[dict[str, Any], str]:
        """What a change would do to the order now, and a mark for exactly that. What has delivered and how
        much notice is left both move, so the page sends back the mark of what it showed."""
        await self.store.gateway.refresh(booking_id)
        request = ChangeRequest.model_validate(question["body"])
        before, after, notice = self.store.changes.preview(booking_id, request)
        out: dict[str, Any] = {
            k: x.model_dump(mode="json") for k, x in (("before", before), ("after", after))
        }
        if notice:
            out["notice"] = notice.model_dump(mode="json", exclude={"notice_received_at"})
        return out, hashed(json.dumps(out, sort_keys=True))

    async def answer(self, session: dict[str, Any], id: str, yes: bool, seen: str = "") -> Booking | None:
        """Approve or turn down. The registry is asked again who this is, now. `seen` is from `effect`."""
        if self.now() - session["code_at"] > APPROVE_WITHIN:
            raise Forbidden("sign in again to approve", reason="code_too_old")
        question, who, proof = await self.look(session, id, DEAL_MAX_AGE)
        assert who.passport is not None and who.passport.person is not None
        if not who.passport.person.may_approve:
            raise Forbidden("your company has not named you to approve deals", reason="not_an_approver")
        if question["state"] != "waiting":
            raise Conflict("this was already answered")
        if not yes:
            self.storage.put(QUESTIONS, id, {**question, "state": "declined"})
            self.store.book.log(
                question["proposal_id"],
                "passport.not_approved",
                f"buyer:{who.id}",
                {"by": session["email"], "kind": question["kind"]},
            )
            return None
        booking = await self._do(question, who, session["email"], proof, seen)
        self.storage.put(QUESTIONS, id, {**question, "state": "approved"})
        await self._copy(session["email"], booking)
        return booking

    async def _do(
        self, question: dict[str, Any], who: Principal, email: str, proof: str, seen: str
    ) -> Booking:
        store, kind, pid = self.store, question["kind"], question["proposal_id"]
        proposal = store.distribution.to_deal(
            who,
            pid,
            question["body"].get("line_item_ids") if kind == "accept" else None,
            needs_price=kind == "accept",
        )
        if proposal.version != question["version"]:
            raise Conflict("the proposal has changed since. Ask for it again", reason="stale_version")
        me = f"buyer:{who.id}"
        assert who.passport is not None
        evidence = {**who.passport.evidence(), "approved_by": email}
        if kind == "accept":
            commitment = Commitment.model_validate(question["body"])
            booking = await store.gateway.accept(proposal, who, commitment)
            if booking.commitment != commitment:
                raise Conflict("this order was already made with other terms")
            store.book.log(pid, "passport.accepted", me, {**evidence, "record_digest": booking.record_digest})
            store.book.keep_signed(booking, {**evidence, **who.passport.signed_message()})
            return booking
        if kind == "change":
            if seen != (await self.effect(question, str(proposal.booking_id)))[1]:
                raise Conflict("what this change would do has moved since you opened the page. Open it again")
            booking = await store.changes.ask(proposal, who, ChangeRequest.model_validate(question["body"]))
            change_id = booking.changes[-1].change_id
        else:
            change_id = question["body"]["change_id"]
            assert proposal.booking_id is not None
            booking = await store.changes.approve(proposal.booking_id, change_id, me)
        store.book.log(pid, "passport.changed", me, {**evidence, "change_id": change_id})
        return booking

    async def _copy(self, email: str, booking: Booking) -> None:
        """The buyer's own copy of what was approved. The deal stands whether or not the email goes."""
        c, name = booking.commitment, self.store.settings.seller_name
        proposal = self.store.book.proposal(booking.proposal_id)
        lines = "\n".join(
            f"  {proposal.line(b.line_item_id).name}: {b.units:,} at {b.agreed_rate:,.2f} {b.cost_method}, "
            f"{b.amount:,.2f} {c.currency}"
            for b in booking.lines
        )
        text = (
            f"You approved this with {name}:\n\n{proposal.name}\n{lines}\n\n"
            f"Dates: {c.flight_start} to {c.flight_end}\nTotal: {booking.total:,.2f} {c.currency}\n"
            f"Order: {booking.booking_id}\nRecord: {booking.record_digest or ''}\n"
            f"Approved: {datetime.now().astimezone().isoformat(timespec='minutes')}\n"
        )
        try:
            assert self.send is not None
            await self.send(email, f"What you approved with {name}", text)
        except Exception:  # noqa: BLE001 - any mail failure
            logging.getLogger(__name__).exception(
                "could not email a buyer its copy of %s", booking.booking_id
            )
