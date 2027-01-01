"""Buyer Passport: check who sent a request and which client it may buy for.

Follows the Buyer Passport 1.0 working draft (https://github.com/IABTechLab/buyer-passport); the
section numbers below refer to it. Off unless `PROPOSAL_STORE_PASSPORT_ISSUER` names the registry this
store trusts.

A request carries a proof signed by the registry (`Buyer-Passport`) and a signature by the agent the
proof names. `PassportChecker.check` runs every step of § 7.2 in order and refuses at the first that
fails. A request that fails is never answered as if it had proved less.

Names in a proof are the buyer's own words: the store keeps them as data and never acts on them.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import secrets
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, StrictInt, ValidationError, model_validator

from .errors import StoreError

HEADER = "buyer-passport"
TAG = "buyer-passport"
CONFIG, STATE = "config", "passport"
NONCES = "passport_nonces"
SKEW = 60  # seconds of clock difference allowed (§ 7.2)
PROOF_MAX = 24 * 60 * 60
SIGNATURE_MAX = 300
LIST_MAX_AGE = 60 * 60  # § 7.3: a copy no more than one hour old
RETRY = 60  # ask the registry again no sooner than this, whatever the reason
USER_AGENT = "openproposal-proposal-store/0.1"

Level = Literal["company_verified", "agency_declared", "client_confirmed", "own_brand"]
CONFIRMED = ("client_confirmed", "own_brand")
SIGN_IN_TYPE = "buyer-passport-signin+jwt"
SELLER_TAG = "buyer-passport-seller"
ACCESS = "passport_access"  # what the seller shows at each level, in the config collection
DEAL_MAX_AGE = 5 * 60  # § 7.3: how old the cancelled list may be when a deal is booked

Rates = Literal["client", "list", "none"]


class Access(BaseModel):
    """What this seller shows a buyer, by how sure it is of the client (§ 3). `client`: the prices agreed for
    that client, and deals. `list`: list prices. `none`: products without prices."""

    model_config = ConfigDict(extra="forbid")

    declared: Rates = Field(default="list", description="Only the buyer says it acts for the client.")
    email: Rates = Field(default="client", description="Someone at the client's domain confirmed by email.")
    domain: Rates = Field(default="client", description="The client proved its domain and confirmed it.")
    book_when_registry_down: bool = Field(
        default=False,
        description="Whether an agent's order goes ahead when the registry can't say if its passport was "
        "cancelled in the last few minutes.",
    )


class PassportRefused(StoreError):
    """A failed check, as the problem document of § 7.2."""

    code = "passport_refused"
    media_type = "application/problem+json"

    def __init__(self, reason: str, message: str, status: int = 401) -> None:
        super().__init__(message)
        self.reason, self.status = reason, status

    def to_dict(self) -> dict[str, Any]:
        problem = {"title": "Buyer Passport refused", "status": self.status, "detail": self.message}
        return {**super().to_dict(), **problem, "reason": self.reason}


def bad_proof(message: str) -> PassportRefused:
    return PassportRefused("proof_invalid", message)


def bad_signature(message: str) -> PassportRefused:
    return PassportRefused("signature_invalid", message)


# --- The proof (§ 4) ---------------------------------------------------------

DOMAIN = r"^([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z0-9-]{2,63}$"
Domain = Annotated[str, Field(max_length=253, pattern=DOMAIN)]
Name = Annotated[str, Field(min_length=1, max_length=200)]


class Claims(BaseModel):
    model_config = ConfigDict(extra="ignore")  # § 4.2: a receiver ignores claims it does not know


class PassportParty(Claims):
    domain: Domain
    legal_name: Name
    registry_id: Name | None = None


class PassportAgent(Claims):
    id: Name
    name: Name | None = None


class PassportBrand(Claims):
    name: Name
    domain: Domain | None = None


class PassportPeriod(Claims):
    start: datetime | None = None
    end: datetime | None = None

    @model_validator(mode="after")
    def _zoned(self) -> PassportPeriod:
        if any(at is not None and at.tzinfo is None for at in (self.start, self.end)):
            raise ValueError("scope.period needs times with an offset")
        return self


class PassportScope(Claims):
    """What the link covers (§ 4.3). A key left out does not limit it."""

    brands: list[PassportBrand] | None = Field(default=None, min_length=1)
    countries: list[Annotated[str, Field(pattern=r"^[A-Z]{2}$")]] | None = Field(default=None, min_length=1)
    channels: list[str] | None = Field(default=None, min_length=1)
    period: PassportPeriod | None = None


class PassportSeat(Claims):
    platform: Domain
    seat_id: Annotated[str, Field(min_length=1, max_length=64)]


class AgentJwk(Claims):
    kty: Literal["OKP"]
    crv: Literal["Ed25519"]
    x: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{43}$")]

    @model_validator(mode="before")
    @classmethod
    def _public(cls, data: Any) -> Any:
        if isinstance(data, dict) and "d" in data:
            raise ValueError("the proof carries a private key")
        return data


class Confirmation(Claims):
    jwk: AgentJwk


class SignedInPerson(Claims):
    may_approve: bool


class Passport(Claims):
    """A proof's claims, after every check has passed. It names an agent and its key (§ 4), or a person who
    signed in here (§ 4.5)."""

    iss: str
    sub: Domain
    jti: Annotated[str, Field(min_length=22, max_length=128)]
    iat: StrictInt
    exp: StrictInt
    cnf: Confirmation | None = None
    version: Literal["1.0"]
    buyer: PassportParty
    agent: PassportAgent | None = None
    aud: Domain | None = None
    person: SignedInPerson | None = None
    level: Level
    client: PassportParty | None = None
    scope: PassportScope | None = None
    seats: list[PassportSeat] | None = Field(default=None, min_length=1)
    confirmed_on: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")] | None = None
    confirmed_by: Literal["email", "domain"] | None = None
    _unlocks: Rates | None = PrivateAttr(default=None)
    _signed: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="after")
    def _agrees(self) -> Passport:
        if self.sub != self.buyer.domain:
            raise ValueError("sub is not the buyer's domain")
        if not 0 < self.exp - self.iat <= PROOF_MAX:
            raise ValueError("a proof lasts at most 24 hours")
        if self.level == "company_verified":
            if self.client or self.scope:
                raise ValueError("company_verified names no client or scope")
        elif self.client is None:
            raise ValueError(f"{self.level} must name its client")
        for claim in ("confirmed_on", "confirmed_by"):
            if (self.level == "client_confirmed") != (getattr(self, claim) is not None):
                raise ValueError(f"{claim} goes with client_confirmed, and only with it")
        agent, person = (self.cnf, self.agent), (self.aud, self.person)
        if None in (agent if self.person is None else person) or any(
            x is not None for x in (person if self.person is None else agent)
        ):
            raise ValueError("a proof is for an agent and its key, or for a person at one seller")
        end = self.scope.period.end if self.scope and self.scope.period else None
        if end is not None and self.exp > end.timestamp():
            raise ValueError("the proof outlasts its scope")
        return self

    @property
    def confirmed(self) -> bool:
        return self.level in CONFIRMED

    @property
    def unlocks(self) -> Rates:
        """What this seller shows for this proof. The seller's own choice, once the checker has set it."""
        if self.client is None:
            return "none"
        return self._unlocks or ("client" if self.confirmed else "list")

    @property
    def trusted(self) -> bool:
        """Whether the seller deals on this proof."""
        return self.unlocks == "client"

    def evidence(self) -> dict[str, Any]:
        """What the store writes down about the proof behind a decision. Never the proof itself."""
        return {
            "level": self.level,
            "buyer": self.buyer.domain,
            "client": self.client.domain if self.client else None,
            "agent": self.agent.id if self.agent else None,
            "proof_id": self.jti,
            "confirmed_on": self.confirmed_on,
            "confirmed_by": self.confirmed_by,
        }

    def signed_message(self) -> dict[str, str]:
        """The request this proof came with, as `still_matches` reads it. It holds the proof, which the
        signature covers: keep it in the store and never send it on (§ 10)."""
        return dict(self._signed)


def _decode(part: str) -> bytes:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", part):
        raise ValueError("not base64url")
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _read_jwt(token: str, typ: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    """A compact JWT's header, claims, signed bytes and signature. Nothing is verified yet."""
    head, body, signature = token.split(".")
    header, claims = json.loads(_decode(head)), json.loads(_decode(body))
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise ValueError("not a JWT")
    if header.get("typ") != typ or header.get("alg") != "EdDSA" or "crit" in header:
        raise ValueError(f"expected an EdDSA token of type {typ}")
    if not isinstance(header.get("kid"), str):
        raise ValueError("the token names no key")
    return header, claims, f"{head}.{body}".encode(), _decode(signature)


def _verifies(x: str, signed: bytes, signature: bytes) -> bool:
    try:
        Ed25519PublicKey.from_public_bytes(_decode(x)).verify(signature, signed)
    except (InvalidSignature, ValueError):
        return False
    return True


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def thumbprint(x: str) -> str:
    """RFC 7638, for an Ed25519 key."""
    canonical = json.dumps({"crv": "Ed25519", "kty": "OKP", "x": x}, separators=(",", ":"))
    return b64url(hashlib.sha256(canonical.encode()).digest())


# --- The request signature (§ 5.2) ---------------------------------------------

_MEMBER = re.compile(
    r'([a-z*][a-z0-9_.*-]*)=(\(((?:"[a-z0-9@-]+"(?: (?=")|(?=\))))*)\)((?:;[a-z]+=(?:"[^"\\]*"|\d{1,12}))*))'
)
_PARAM = re.compile(r';([a-z]+)=(?:"([^"\\]*)"|(\d+))')
_BYTES = re.compile(r"([a-z*][a-z0-9_.*-]*)=:([A-Za-z0-9+/]+={0,2}):")


def _members(header: str) -> list[str]:
    """A dictionary field's members: split at commas that are not inside quotes."""
    parts, quoted, start = [], False, 0
    for i, c in enumerate(header):
        if c == '"':
            quoted = not quoted
        elif c == "," and not quoted:
            parts.append(header[start:i].strip())
            start = i + 1
    return [p for p in (*parts, header[start:].strip()) if p]


class _Signature:
    def __init__(self, headers: Mapping[str, str]) -> None:
        inputs = _members(headers.get("signature-input", ""))
        ours = []
        for member in inputs:
            found = _MEMBER.fullmatch(member)
            if found is None:
                continue  # another scheme's signature, not ours to judge
            pairs = [(k, text or number) for k, text, number in _PARAM.findall(found[4])]
            if dict(pairs).get("tag") == TAG:
                ours.append((found, pairs))
        if len(ours) != 1:
            raise bad_signature("expected exactly one signature tagged buyer-passport")
        found, pairs = ours[0]
        self.label, self.raw = found[1], found[2]
        self.components = [c.strip('"') for c in found[3].split(" ")] if found[3] else []
        params = dict(pairs)
        if len(params) != len(pairs) or len(set(self.components)) != len(self.components):
            raise bad_signature("a signature parameter or component is repeated")
        if sum(m.startswith(f"{self.label}=") for m in inputs) != 1:
            raise bad_signature("two signatures have the same label")
        values = [m for m in _members(headers.get("signature", "")) if m.startswith(f"{self.label}=")]
        value = _BYTES.fullmatch(values[0]) if len(values) == 1 else None
        if value is None:
            raise bad_signature("expected one Signature value for the label")
        self.nonce, self.keyid = params.get("nonce", ""), params.get("keyid", "")
        if not (params.get("created", "").isdigit() and params.get("expires", "").isdigit() and self.keyid):
            raise bad_signature("created, expires, nonce, keyid and tag are all needed")
        if not 22 <= len(self.nonce) <= 128:
            raise bad_signature("the nonce must hold at least 128 random bits")
        self.created, self.expires = int(params["created"]), int(params["expires"])
        try:
            self.value = base64.b64decode(value[2], validate=True)
        except ValueError:
            raise bad_signature("the Signature value is not base64") from None

    def base(self, method: str, target_uri: str, headers: Mapping[str, str]) -> bytes:
        """The signature base (RFC 9421 § 2.5) for this request, from what the store itself received."""
        lines = []
        for name in self.components:
            if name.startswith("@"):
                value = {"@method": method.upper(), "@target-uri": target_uri}.get(name)
            else:
                value = headers.get(name)
            if value is None:
                raise bad_signature(f"the signature covers {name}, which this store cannot check")
            lines.append(f'"{name}": {value.strip()}')
        return "\n".join([*lines, f'"@signature-params": {self.raw}']).encode()


def _digest_matches(header: str, body: bytes) -> bool:
    expected = base64.b64encode(hashlib.sha256(body).digest()).decode()
    return [m for m in _members(header) if m.startswith("sha-256=")] == [f"sha-256=:{expected}:"]


def still_matches(kept: Mapping[str, str]) -> bool:
    """Whether a kept message is still the one the buyer's agent signed: the registry's key signed the proof,
    the proof's key signed the request, and the body is the one it covered. Says nothing about today: the
    proof has long expired. For a deal a person approved here, the registry's key signed the proof it got."""
    try:
        if "proof" in kept:
            _, _, signed, signature = _read_jwt(kept["proof"], SIGN_IN_TYPE)
            return _verifies(kept["registry_key"], signed, signature)
        base, body = kept["base"], kept["body"].encode()
        lines = dict(line[1:].split('": ', 1) for line in base.split("\n"))
        _, claims, signed, signature = _read_jwt(lines[HEADER], "buyer-passport+jwt")
        return (
            _verifies(kept["registry_key"], signed, signature)
            and _verifies(claims["cnf"]["jwk"]["x"], base.encode(), base64.b64decode(kept["signature"]))
            and _digest_matches(lines["content-digest"], body)
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        return False


# --- Agreement with the message (§ 5.3) ------------------------------------------


def check_message(passport: Passport, body: bytes) -> None:
    """Refuse a message that names another buyer or advertiser than its proof."""
    try:
        data = json.loads(body) if body else None
    except ValueError:
        return  # not JSON: the route refuses it
    if not isinstance(data, dict):
        return
    client = passport.client.domain if passport.client else None
    issued = data.get("issued_to") if isinstance(data.get("issued_to"), dict) else {}
    context = data.get("context") if isinstance(data.get("context"), dict) else {}
    claimed = _domain(issued.get("buyer"))
    if claimed and claimed != passport.buyer.domain:
        raise PassportRefused("client_mismatch", "the message names another buyer than its proof", 403)
    for named in (issued.get("advertiser"), data.get("advertiser"), context.get("advertiser")):
        domain = _domain(named)
        if domain and domain != client:
            raise PassportRefused("client_mismatch", "the message names another client than its proof", 403)


def _domain(party: Any) -> str | None:
    """The domain a message names, when it names one. A bare name such as "Acme" is not a domain."""
    value = party.get("domain") if isinstance(party, dict) else party
    value = value.strip().lower() if isinstance(value, str) else ""
    return value if re.fullmatch(DOMAIN, value) else None


# --- The registry's keys and cancelled list (§ 7.1, § 7.3) -------------------------


class PassportChecker:
    def __init__(
        self,
        storage: Any,
        clock: Callable[[], datetime],
        issuer: str = "",
        url: str = "",
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.storage, self.clock = storage, clock
        self.issuer, self.url = issuer.strip().rstrip("/"), url.strip().rstrip("/")
        self.transport = transport  # tests pass an httpx.MockTransport
        if self.issuer:
            for name, value in (("passport_issuer", self.issuer), ("passport_url", self.url)):
                if not _safe(value):
                    raise ValueError(f"{name} must be an https address when Buyer Passport is on")
        self._state: dict[str, Any] | None = None
        self._tried = 0.0  # when the registry was last asked
        self._seen: dict[str, int] = {}  # proofs already checked against a fresh list, and their expiry
        self._purged = 0.0
        self._lock = asyncio.Lock()

    @property
    def on(self) -> bool:
        return bool(self.issuer)

    def now(self) -> float:
        return self.clock().timestamp()

    def access(self) -> Access:
        return Access.model_validate(self.storage.get(CONFIG, ACCESS) or {})

    def set_access(self, access: Access) -> None:
        self.storage.put(CONFIG, ACCESS, access.model_dump())

    def _judge(self, passport: Passport) -> Passport:
        """Put the seller's own choice for this kind of proof on it."""
        chosen = self.access()
        if passport.level == "agency_declared":
            passport._unlocks = chosen.declared
        elif passport.level == "client_confirmed":
            passport._unlocks = chosen.domain if passport.confirmed_by == "domain" else chosen.email
        return passport

    async def check(
        self, method: str, target: str, headers: Sequence[tuple[str, str]], body: bytes
    ) -> Passport:
        """Every step of § 7.2. `target` is the path and query the store was asked for; the address in
        front of it comes from the store's own settings, never from the Host header."""
        fields: dict[str, list[str]] = {}
        for name, value in headers:
            fields.setdefault(name.lower(), []).append(value.strip())
        # 1
        proofs = fields.get(HEADER, [])
        if len(proofs) != 1:
            raise bad_proof("send exactly one Buyer-Passport field")
        try:
            header, claims, signed, signature = _read_jwt(proofs[0], "buyer-passport+jwt")
        except (ValueError, RecursionError):
            raise bad_proof("the Buyer-Passport field does not hold a passport") from None
        # 2 to 5
        passport, key = await self._proof(header, claims, signed, signature)
        if passport.cnf is None:
            raise bad_proof("this proof is for a person, not for an agent")
        # 6
        joined = {name: ", ".join(values) for name, values in fields.items()}
        sig = _Signature(joined)
        needed = {"@method", "@target-uri", HEADER} | ({"content-digest"} if body else set())
        if not needed <= set(sig.components):
            raise bad_signature(f"the signature must cover {', '.join(sorted(needed))}")
        # 7
        x = passport.cnf.jwk.x
        base = sig.base(method, self.url + target, joined)
        if sig.keyid != thumbprint(x) or not _verifies(x, base, sig.value):
            raise bad_signature("the signature does not match the proof's key, this address and this request")
        # 8
        if "content-digest" in sig.components and not _digest_matches(joined["content-digest"], body):
            raise bad_signature("content-digest does not match the body")
        # 9
        now = self.now()
        if not 0 < sig.expires - sig.created <= SIGNATURE_MAX:
            raise PassportRefused("signature_expired", "a signature lasts at most 300 seconds")
        if not sig.created - SKEW <= now <= sig.expires + SKEW:
            raise PassportRefused("signature_expired", "the signature is out of date")
        # 10
        self._purge(now)
        if not self.storage.insert(NONCES, f"{sig.keyid}:{sig.nonce}", {"until": sig.expires + SKEW}):
            raise PassportRefused("replayed", "this request was already sent; sign each one with a new nonce")
        # 11
        check_message(passport, body)
        passport._signed = {
            "base": base.decode(),
            "signature": base64.b64encode(sig.value).decode(),
            "body": body.decode(errors="replace"),
            "registry_key": key,
        }
        return self._judge(passport)

    async def check_sign_in(self, token: str, seller: str, max_age: float = LIST_MAX_AGE) -> Passport:
        """Check a sign-in proof this store got from the registry itself (§ 4.5). Never call it with one
        that came with a request."""
        try:
            header, claims, signed, signature = _read_jwt(token, SIGN_IN_TYPE)
        except (ValueError, RecursionError):
            raise bad_proof("the registry did not send a sign-in proof") from None
        passport, key = await self._proof(header, claims, signed, signature, max_age)
        if passport.person is None or passport.aud != seller:
            raise bad_proof("the sign-in proof is not for this seller")
        passport._signed = {"proof": token, "registry_key": key}
        return self._judge(passport)

    async def ask_sign_in(self, private: Ed25519PrivateKey, email: str, client: str | None) -> str:
        """A new sign-in proof for someone who has just signed in here, or is still signed in (§ 9.2)."""
        await self._refresh(LIST_MAX_AGE)
        url = self._held().get("sign_in_uri")
        if not isinstance(url, str) or not _safe(url):
            raise PassportRefused("registry_unavailable", "the registry does not offer sign-in", 503)
        body = json.dumps({"email": email, **({"client": client} if client else {})}).encode()
        headers = {**seller_headers(private, url, body, int(self.now())), "user-agent": USER_AGENT}
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=5.0) as http:
                r = await http.post(url, content=body, headers=headers)
            told = r.json()
            if r.status_code == 429:
                raise PassportRefused("rate_limited", "the registry is busy; try again in an hour", 429)
            if r.status_code in (403, 404):
                code = told.get("code") or told.get("reason") or "sign_in_refused"
                raise PassportRefused(
                    str(code), str(told.get("message") or told.get("error") or "the registry refused"), 403
                )
            proof = told["data"]["proof"]
            if r.status_code not in (200, 201) or not isinstance(proof, str):
                raise ValueError(f"the registry answered {r.status_code}")
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise PassportRefused(
                "registry_unavailable", "the registry cannot be reached; try again", 503
            ) from None
        return proof

    async def listed_at(self, domain: str) -> str | None:
        """The address the registry gives buyers for this seller's store. None: it isn't listed."""
        await self._refresh(LIST_MAX_AGE)
        url = self._held().get("stores_uri")
        try:
            if not isinstance(url, str) or not _safe(url):
                raise ValueError("the registry has no list of stores")
            async with httpx.AsyncClient(transport=self.transport, timeout=5.0) as http:
                r = await http.get(url, params={"domain": domain}, headers={"user-agent": USER_AGENT})
            if r.status_code != 200:
                raise ValueError(f"the registry answered {r.status_code}")
            return next((str(s["connect_url"]) for s in r.json()["stores"] if s["domain"] == domain), None)
        except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
            raise PassportRefused(
                "registry_unavailable", "the registry cannot be reached; try again", 503
            ) from None

    async def still_good(self, passport: Passport) -> None:
        """Just before a deal is booked: the proof is not on a cancelled list from the last five minutes
        (§ 7.3). If the registry can't be reached, the seller's setting decides."""
        await self._refresh(DEAL_MAX_AGE)
        held = self._held()
        if passport.jti in held["cancelled"]:
            raise PassportRefused("proof_cancelled", "the registry has cancelled this proof")
        if self.now() - held["fetched_at"] > DEAL_MAX_AGE and not self.access().book_when_registry_down:
            raise PassportRefused(
                "registry_unavailable", "the registry cannot be reached to check this deal; try again", 503
            )

    async def _proof(
        self,
        header: dict[str, Any],
        claims: dict[str, Any],
        signed: bytes,
        signature: bytes,
        max_age: float = LIST_MAX_AGE,
    ) -> tuple[Passport, str]:
        """Steps 2 to 5 of § 7.2, and the key that signed it."""
        # 2
        if claims.get("iss") != self.issuer:
            raise bad_proof("this store does not trust that issuer")
        await self._refresh(max_age)
        key = self._key(header["kid"])
        if key is None:
            await self._refresh(0)
            key = self._key(header["kid"])
        if key is None or not _verifies(key, signed, signature):
            raise bad_proof("the registry did not sign this proof")
        # 3
        try:
            passport = Passport.model_validate(claims)
        except ValidationError as exc:
            first = exc.errors()[0]
            where = ".".join(str(p) for p in first["loc"])
            raise bad_proof(f"the proof's claims are not valid: {where} {first['msg']}".strip()) from None
        # 4
        now = self.now()
        if not passport.iat - SKEW <= now <= passport.exp + SKEW:
            raise PassportRefused("proof_expired", "the proof has expired, or is not valid yet")
        # 5
        if passport.level != "company_verified" and passport.jti not in self._seen:
            await self._refresh(0)  # § 7.3: a new copy before first showing a client's rates
        if passport.jti in self._held()["cancelled"]:
            raise PassportRefused("proof_cancelled", "the registry has cancelled this proof")
        self._seen[passport.jti] = passport.exp
        return passport, key

    def _purge(self, now: float) -> None:
        if now - self._purged < RETRY:
            return
        self._purged = now
        self.storage.delete_below(NONCES, "until", now)
        self._seen = {jti: exp for jti, exp in self._seen.items() if exp + SKEW > now}

    # --- what the registry publishes ---------------------------------------------

    def _held(self) -> dict[str, Any]:
        """The newest keys and list the store has. Kept in the store, so a restart does not forget them."""
        if self._state is None:
            saved = self.storage.get(CONFIG, STATE)
            self._state = saved if saved and saved.get("issuer") == self.issuer else None
        if self._state is None:
            raise PassportRefused("registry_unavailable", "the registry cannot be reached; try again", 503)
        return self._state

    def _key(self, kid: str) -> str | None:
        return self._held()["keys"].get(kid)

    async def _refresh(self, max_age: float) -> None:
        """Fetch the keys and the cancelled list unless the copy is newer than `max_age`. If that fails the
        store goes on with the newest copy it has (§ 7.3)."""
        async with self._lock:
            now = self.now()
            try:
                if now - self._held()["fetched_at"] <= max_age:
                    return
            except PassportRefused:
                pass  # nothing held yet
            if abs(now - self._tried) < RETRY:
                return
            self._tried = now
            try:
                state = await self._fetch(now)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, RecursionError):
                return
            self._state = state
            self.storage.put(CONFIG, STATE, state)

    async def _fetch(self, now: float) -> dict[str, Any]:
        async with httpx.AsyncClient(
            transport=self.transport, timeout=5.0, headers={"user-agent": USER_AGENT}
        ) as http:

            async def get(url: Any) -> httpx.Response:
                if not isinstance(url, str) or not _safe(url):
                    raise ValueError("the registry published an address that is not https")
                r = await http.get(url)
                if r.status_code != 200:
                    raise ValueError(f"the registry answered {r.status_code}")
                return r

            about = (await get(f"{self.issuer}/.well-known/buyer-passport")).json()
            if about["issuer"] != self.issuer:
                raise ValueError("the registry names another issuer")
            keys = {
                k["kid"]: k["x"]
                for k in (await get(about["keys_uri"])).json()["keys"]
                if k.get("kty") == "OKP" and k.get("crv") == "Ed25519" and k.get("use", "sig") == "sig"
            }
            token = (await get(about["cancelled_uri"])).text.strip()
        header, claims, signed, signature = _read_jwt(token, "buyer-passport-cancelled+jwt")
        if not _verifies(keys[header["kid"]], signed, signature) or claims["iss"] != self.issuer:
            raise ValueError("the registry did not sign the cancelled list")
        iat, exp, cancelled = claims["iat"], claims["exp"], claims["cancelled"]
        if not 0 < exp - iat <= PROOF_MAX or not iat - SKEW <= now <= exp + SKEW:
            raise ValueError("the cancelled list is out of date")
        if not isinstance(cancelled, list) or not all(isinstance(j, str) for j in cancelled):
            raise ValueError("the cancelled list is not a list of ids")
        if self._state is not None and iat < self._state["list_iat"]:
            raise ValueError("the cancelled list is older than the one held")
        return {
            "issuer": self.issuer,
            "keys": keys,
            "cancelled": cancelled,
            "sign_in_uri": about.get("sign_in_uri"),
            "stores_uri": about.get("stores_uri"),
            "list_iat": iat,
            "fetched_at": now,
        }


def _safe(url: str) -> bool:
    return bool(re.match(r"https://[^/?#]+|http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)", url))


# --- Asking the registry for a sign-in proof (§ 9.2) ------------------------------


def seller_headers(private: Ed25519PrivateKey, url: str, body: bytes, now: int) -> dict[str, str]:
    """The headers of a POST this seller signs with its own registered key, as § 5.2 asks."""
    x = b64url(private.public_key().public_bytes_raw())
    digest = f"sha-256=:{base64.b64encode(hashlib.sha256(body).digest()).decode()}:"
    raw = (
        f'("@method" "@target-uri" "content-digest");created={now};expires={now + SIGNATURE_MAX}'
        f';nonce="{secrets.token_urlsafe(16)}";keyid="{thumbprint(x)}";tag="{SELLER_TAG}"'
    )
    base = f'"@method": POST\n"@target-uri": {url}\n"content-digest": {digest}\n"@signature-params": {raw}'
    signature = base64.b64encode(private.sign(base.encode())).decode()
    return {
        "content-type": "application/json",
        "content-digest": digest,
        "signature-input": f"sig1={raw}",
        "signature": f"sig1=:{signature}:",
    }
