"""A stand-in registry and buyer's agent that sign with real keys, for tests and local trials.

Not for production: anyone who holds the `Registry` object can prove anything.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import secrets
from typing import Any

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ..passport import thumbprint


def b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


class Key:
    def __init__(self) -> None:
        self.private = Ed25519PrivateKey.generate()
        self.x = b64(self.private.public_key().public_bytes_raw())
        self.kid = thumbprint(self.x)

    @property
    def jwk(self) -> dict[str, str]:
        return {"kty": "OKP", "crv": "Ed25519", "x": self.x}

    def jwt(self, typ: str, claims: dict[str, Any], **header: Any) -> str:
        head = {"typ": typ, "alg": "EdDSA", "kid": self.kid, **header}
        signed = ".".join(b64(json.dumps(part).encode()) for part in (head, claims))
        return f"{signed}.{b64(self.private.sign(signed.encode()))}"


class Registry:
    def __init__(self, clock: Any, issuer: str = "https://registry.example") -> None:
        self.clock, self.issuer = clock, issuer
        self.key = Key()
        self.keys = [{**self.key.jwk, "kid": self.key.kid, "use": "sig"}]
        self.cancelled: list[str] = []
        self.list_at: int | None = None  # None: signed as it is asked for
        self.down = False
        self.reads = 0
        # Sign-in (§ 9.2): each buyer's email domain, its clients with their level, and who may approve.
        self.sellers: dict[str, str] = {}  # the thumbprint of a seller's key, and its domain
        self.buyers: dict[str, dict[str, Any]] = {}
        self.asked: list[dict[str, Any]] = []
        self.stores: dict[str, str] = {}  # listed sellers, and the address buyers connect to

    def now(self) -> int:
        return int(self.clock().timestamp())

    def cancelled_list(self) -> str:
        at = self.list_at or self.now()
        claims = {"iss": self.issuer, "iat": at, "exp": at + 86_400, "cancelled": self.cancelled}
        return self.key.jwt("buyer-passport-cancelled+jwt", claims)

    def answer(self, request: httpx.Request) -> httpx.Response:
        self.reads += 1
        if self.down:
            return httpx.Response(503)
        path = request.url.path
        if path == "/.well-known/buyer-passport":
            urls = {"keys_uri": f"{self.issuer}/keys", "cancelled_uri": f"{self.issuer}/cancelled"}
            urls |= {"sign_in_uri": f"{self.issuer}/sign-in", "stores_uri": f"{self.issuer}/stores"}
            return httpx.Response(200, json={"issuer": self.issuer, **urls})
        if path == "/sign-in" and request.method == "POST":
            return self._sign_in(request)
        if path == "/stores":
            domain = request.url.params["domain"]
            found = [{"domain": d, "connect_url": u} for d, u in self.stores.items() if d == domain]
            return httpx.Response(200, json={"stores": found, "more": False})
        if path == "/keys":
            return httpx.Response(200, json={"keys": self.keys})
        return (
            httpx.Response(200, text=self.cancelled_list()) if path == "/cancelled" else httpx.Response(404)
        )

    def _sign_in(self, request: httpx.Request) -> httpx.Response:
        def no(status: int, code: str) -> httpx.Response:
            return httpx.Response(status, json={"success": False, "code": code, "message": code})

        keyid = re.search(r'keyid="([^"]+)"', request.headers.get("signature-input", ""))
        seller = self.sellers.get(keyid[1]) if keyid else None
        if seller is None or 'tag="buyer-passport-seller"' not in request.headers["signature-input"]:
            return no(403, "seller_unknown")
        asked = json.loads(request.content)
        self.asked.append(asked)
        domain = asked["email"].split("@")[1]
        buyer = self.buyers.get(domain)
        if buyer is None:
            return no(404, "buyer_unknown")
        if asked["email"] in buyer.get("refused", []):
            return no(403, "sign_in_not_allowed")
        client = asked.get("client")
        level = buyer["clients"].get(client) if client else None
        proof = self.sign_in_proof(
            domain,
            seller,
            level or "company_verified",
            client if level else None,
            may_approve=asked["email"] in buyer.get("approvers", []),
        )
        return httpx.Response(200, json={"success": True, "data": {"proof": proof}})

    def sign_in_proof(
        self,
        buyer: str,
        seller: str,
        level: str,
        client: str | None,
        may_approve: bool = False,
        **claims: Any,
    ) -> str:
        level, _, how = level.partition(":")  # "client_confirmed:domain"
        now = self.now()
        body = {
            "iss": self.issuer,
            "sub": buyer,
            "aud": seller,
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "exp": now + 86_400,
            "version": "1.0",
            "buyer": {"domain": buyer, "legal_name": "A Buyer Ltd"},
            "person": {"may_approve": may_approve},
            "level": level,
            "client": {"domain": client, "legal_name": "A Client Inc."} if client else None,
            "confirmed_on": "2026-11-01" if level == "client_confirmed" else None,
            "confirmed_by": (how or "email") if level == "client_confirmed" else None,
            **claims,
        }
        return self.key.jwt("buyer-passport-signin+jwt", {k: v for k, v in body.items() if v is not None})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.answer)

    def proof(self, agent: Agent, level: str, client: str | None = None, **claims: Any) -> str:
        """A proof for an agent's key. `claims` replace or add claims; None takes one out."""
        now = self.now()
        body = {
            "iss": self.issuer,
            "sub": agent.domain,
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "exp": now + 86_400,
            "cnf": {"jwk": agent.key.jwk},
            "version": "1.0",
            "buyer": {"domain": agent.domain, "legal_name": "A Buyer Ltd"},
            "agent": {"id": "agt_1", "name": "Planner"},
            "level": level,
            "client": {"domain": client, "legal_name": "A Client Inc."} if client else None,
            "confirmed_on": "2026-11-01" if level == "client_confirmed" else None,
            "confirmed_by": "email" if level == "client_confirmed" else None,
            **claims,
        }
        return self.key.jwt("buyer-passport+jwt", {k: v for k, v in body.items() if v is not None})


class Agent:
    def __init__(self, clock: Any, domain: str) -> None:
        self.clock, self.domain, self.key = clock, domain, Key()

    def sign(self, proof: str, method: str, url: str, body: bytes = b"", **change: Any) -> dict[str, str]:
        """The headers for one request. `change` alters a signature parameter, or `covers`."""
        created = change.pop("created", int(self.clock().timestamp()))
        headers = {"buyer-passport": proof}
        if body:
            digest = base64.b64encode(hashlib.sha256(body).digest()).decode()
            headers["content-digest"] = f"sha-256=:{digest}:"
        covers = change.pop("covers", ["@method", "@target-uri", *headers])
        params = {
            "created": created,
            "expires": created + 300,
            "nonce": secrets.token_urlsafe(16),
            "keyid": self.key.kid,
            "tag": "buyer-passport",
            **change,
        }
        values = {"@method": method, "@target-uri": url, **headers}
        inner = "(" + " ".join(f'"{c}"' for c in covers) + ")"
        raw = inner + "".join(f";{k}={v}" if isinstance(v, int) else f';{k}="{v}"' for k, v in params.items())
        lines = [*(f'"{c}": {values[c]}' for c in covers), f'"@signature-params": {raw}']
        signature = base64.b64encode(self.key.private.sign("\n".join(lines).encode())).decode()
        return {**headers, "signature-input": f"sig1={raw}", "signature": f"sig1=:{signature}:"}
