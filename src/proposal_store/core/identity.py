"""Who is connecting. Part of the Distribution Engine.

* The publisher's team and demand routes (SSPs, DSPs) send an API key the publisher made. Only its
  SHA-256 hash is kept, and it can be cancelled.
* A buyer sends a Buyer Passport (`passport.py`), which proves the company and the client it buys for.
  Nothing else lets a buyer in: a key would prove the company and not the client.
"""

from __future__ import annotations

import hashlib
import secrets
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import Any

from ..errors import Forbidden, NotFound, Unauthorized
from ..models import Buyer, Principal, now
from ..passport import Passport, PassportRefused
from ..storage import SqliteStorage

BUYERS, ROUTES = "buyers", "routes"
NEEDS_PASSPORT = "buyers sign in with a Buyer Passport, not an API key"
PASSPORTS = "passports_seen"
KEY_PREFIX = "ps_"
SEEN_EVERY = timedelta(minutes=5)  # how often the same passport is noted again
SEEN_MAX = 50  # clients kept for one buyer


def hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Identity:
    def __init__(self, storage: SqliteStorage, clock: Callable[[], datetime] = now) -> None:
        self.storage = storage
        self.clock = clock

    # --- keys --------------------------------------------------------------

    def mint_key(self, kind: str, subject: str, label: str | None = None) -> str:
        if kind not in ("operator", "route"):
            raise ValueError(f"no keys for {kind!r}: only an operator or a route has one")
        key = f"{KEY_PREFIX}{kind[0]}_{secrets.token_urlsafe(32)}"
        self.storage.put_key(
            {
                "key_hash": hash_key(key),
                "key_prefix": key[:12],
                "kind": kind,
                "subject": subject,
                "label": label,
                "created_at": self.clock().isoformat(),
            }
        )
        return key

    def revoke_key(self, key_prefix: str) -> bool:
        return self.storage.revoke_key(key_prefix, self.clock().isoformat()) > 0

    # --- authentication ----------------------------------------------------

    def authenticate(self, headers: Mapping[str, str]) -> Principal:
        """The operator or route an API key belongs to."""
        auth = headers.get("authorization", "")
        if not auth.lower().startswith("bearer "):
            raise Unauthorized("buyers send a Buyer Passport; marketplaces and sellers send an API key")
        principal = self._from_key(auth[7:].strip())
        if principal.kind == "route":
            route = self.storage.get(ROUTES, principal.id)
            if not route or not route.get("active", True):
                raise Forbidden(f"route {principal.id} is not active")
        return principal

    def from_passport(self, passport: Passport, headers: Mapping[str, str]) -> Principal:
        """The buyer a checked passport belongs to. The proof names the client; the seller's own record of
        the buyer only gives that client its id here."""
        found = [b for b in self.buyers() if (b.domain or "").lower() == passport.buyer.domain]
        if not found:
            raise Forbidden(
                f"{passport.buyer.domain} is not a buyer here yet; ask for access first",
                reason="buyer_unknown",
                onboarding="/op/v1/access-requests",
            )
        buyer = next((b for b in found if b.status == "active"), found[0])
        self._remember(buyer.buyer_id, passport)  # also while it waits, so the seller can see who is asking
        if buyer.status == "pending":
            raise Forbidden(
                f"{buyer.name} has asked for access. The seller hasn't answered yet; try again later",
                reason="access_pending",
            )
        if buyer.status != "active":
            raise Forbidden(f"buyer {buyer.buyer_id} is {buyer.status}")
        client = passport.client.domain if passport.client else None
        parties = buyer.advertiser_parties
        acting_for = next(
            (a for a in buyer.advertisers if a in parties and parties[a].domain.lower() == client), None
        )
        asked = headers.get("op-acting-for")
        if asked and asked != acting_for:
            raise PassportRefused("client_mismatch", "OP-Acting-For names another client than the proof", 403)
        return Principal(kind="buyer", id=buyer.buyer_id, acting_for=acting_for, passport=passport)

    def _remember(self, buyer_id: str, passport: Passport) -> None:
        """Keep the last passport a buyer showed for each client. For the seller to read; access never
        depends on it, since every request is checked on its own proof."""
        client = passport.client
        about = {
            "client": client.legal_name if client else None,
            "domain": client.domain if client else None,
            "level": passport.level,
            "confirmed_by": passport.confirmed_by,
        }
        kept = self.passports(buyer_id)
        last = next((p for p in kept if p["domain"] == about["domain"]), None)
        at = self.clock()
        if last and {**last, "at": None} == {**about, "at": None}:
            if at - datetime.fromisoformat(last["at"]) < SEEN_EVERY:
                return
        rest = [p for p in kept if p is not last]
        self.storage.put(PASSPORTS, buyer_id, {"seen": [{**about, "at": at.isoformat()}, *rest][:SEEN_MAX]})

    def passports(self, buyer_id: str) -> list[dict[str, Any]]:
        """The passports a buyer has shown here, newest first: one for each client."""
        return (self.storage.get(PASSPORTS, buyer_id) or {}).get("seen", [])

    def _from_key(self, key: str) -> Principal:
        row = self.storage.find_key(hash_key(key)) if key.startswith(KEY_PREFIX) else None
        if row is None:
            raise Unauthorized("unknown or revoked API key")
        if row["kind"] == "buyer":  # made before buyers needed a passport
            raise Unauthorized(NEEDS_PASSPORT)
        return Principal(kind=row["kind"], id=row["subject"])

    # --- counterparties ----------------------------------------------------

    def buyer(self, buyer_id: str) -> Buyer:
        body = self.storage.get(BUYERS, buyer_id)
        if body is None:
            raise NotFound(f"buyer {buyer_id} not found")
        return Buyer.model_validate(body)

    def buyers(self) -> list[Buyer]:
        return [Buyer.model_validate(b) for b in self.storage.list(BUYERS)]

    def save_buyer(self, buyer: Buyer) -> Buyer:
        self.storage.put(BUYERS, buyer.buyer_id, buyer.model_dump(mode="json"))
        return buyer
