"""Who saw which price. For the seller only.

Every price a buyer reads passes through `DistributionEngine.render_for`, which notes it here: the buyer,
the client its passport named, the rates it was shown and when. Seeing the same rates again adds to the
same record; a new version, another client or a changed rate starts another. A product shown without its
price is not noted.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from ..models import LineItem, Proposal
from ..passport import Passport
from ..storage import SqliteStorage

LOOKS = "price_looks"
ONE_LOOK = timedelta(minutes=5)  # an agent reads a proposal several times in a row; that is one look
RATE = {"pricing_id", "cost_method", "gross_rate", "agreed_rate", "currency"}


class Looks:
    def __init__(self, storage: SqliteStorage, clock: Callable[[], datetime]) -> None:
        self.storage = storage
        self.clock = clock

    def note(
        self,
        buyer_id: str,
        passport: Passport,
        proposal: Proposal,
        lines: list[LineItem],
        shown: dict[str, str],
    ) -> None:
        """`shown`: how each line was answered, `client`, `list` or `none` (see `access`)."""
        client = passport.client
        prices = [
            {
                "line_item_id": li.line_item_id,
                "name": li.name,
                "rates": shown[li.line_item_id],
                "pricing": [p.model_dump(mode="json", include=RATE, exclude_none=True) for p in li.pricing],
            }
            for li in lines
            if shown[li.line_item_id] != "none" and li.pricing
        ]
        if client is None or not prices:
            return
        what = [proposal.proposal_id, proposal.version, buyer_id, client.domain, prices]
        key = hashlib.sha256(json.dumps(what, sort_keys=True).encode()).hexdigest()[:32]
        at = self.clock()
        with self.storage.transaction():
            last = self.storage.get(LOOKS, key)
            if last and at - datetime.fromisoformat(last["last_at"]) < ONE_LOOK:
                return
            look = {
                "proposal_id": proposal.proposal_id,
                "name": proposal.name,
                "version": proposal.version,
                "template_id": proposal.template_id,
                "buyer_id": buyer_id,
                "client": {"domain": client.domain, "name": client.legal_name},
                "level": passport.level,
                "confirmed_by": passport.confirmed_by,
                "via": proposal.via,
                "prices": prices,
                "first_at": last["first_at"] if last else at.isoformat(),
                "last_at": at.isoformat(),
                "times": last["times"] + 1 if last else 1,
            }
            self.storage.put(LOOKS, key, look)

    def find(self, **where: Any) -> list[dict[str, Any]]:
        """Newest first."""
        return sorted(self.storage.list(LOOKS, **where), key=lambda x: x["last_at"], reverse=True)
