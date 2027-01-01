"""Load a seed file through the store's own operations, so seeded data obeys every rule."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .adapters.base import Account
from .models import (
    Buyer,
    Commitment,
    Counter,
    Decline,
    HoldRequest,
    IssueTo,
    PolicyRule,
    Principal,
    Route,
    SelectRequest,
    SupplyRequest,
    TemplateInput,
)
from .modules import Activation
from .store import ProposalStore

SEED_ACTOR = "operator:seed"
EXAMPLES = Path(__file__).resolve().parents[2] / "examples"
DEMO_SEED = EXAMPLES / "seed.json"  # three packages
SHOWCASE = EXAMPLES / "showcase.json"  # the rest of the shelf: every channel, more buyers and routes


async def load_demo(store: ProposalStore, activity: bool = True) -> dict[str, str]:
    """The whole demo shelf. Without `activity`, seed.json's proposals are left untouched for a
    walkthrough to act on; the showcase always comes with its deals."""
    ids = await load_seed(store, DEMO_SEED, activity)
    return {**ids, **await load_seed(store, SHOWCASE)}


async def load_seed(store: ProposalStore, path: str | Path, activity: bool = True) -> dict[str, str]:
    """Returns the template id for each template key in the file."""
    data: dict[str, Any] = json.loads(Path(path).read_text())
    if "seller" in data:
        seller = data["seller"]
        store.set_seller(seller["seller_id"], seller["seller_name"], seller.get("seller_domain", ""))

    for c in data.get("catalog", []):
        store.book.catalog.publish(c["collection"], c["entries"], c.get("pricing"), c.get("namespace"))
    for b in data.get("buyers", []):
        store.identity.save_buyer(Buyer.model_validate(b))
    for ref, acct in data.get("accounts", {}).items():
        store.accounts.set(ref, Account.model_validate(acct))  # type: ignore[attr-defined]
    for r in data.get("routes", []):
        store.distribution.save_route(Route.model_validate(r))
    for p in data.get("policies", []):
        store.gateway.save_policy(PolicyRule.model_validate(p))

    ids: dict[str, str] = {}
    for t in data.get("templates", []):
        key = t.pop("key")
        ids[key] = (await store.book.shelve(TemplateInput.model_validate(t), SEED_ACTOR)).template_id

    audiences = store.module("audiences")
    for segment_id, activation in (data.get("audience_map") or {}).items():
        if audiences:
            audiences.set(segment_id, Activation.model_validate(activation))

    issued: dict[tuple[str, str], str] = {}
    for spec in data.get("issue", []):
        audiences = [IssueTo.model_validate(a) for a in spec["audiences"]]
        for p in await store.distribution.issue(
            ids[spec["template"]], audiences, SEED_ACTOR, spec.get("line_item_ids")
        ):
            issued.setdefault((p.audience.id, spec["template"]), p.proposal_id)

    if activity:
        for step in data.get("activity", []):
            who = Principal(kind="buyer", id=step["buyer"], acting_for=step.get("acting_for"))
            if step["action"] == "request":
                await store.distribution.submit_request(who, step["message"], step.get("context", {}))
                continue
            proposal = store.book.proposal(issued[(step["buyer"], step["template"])])
            if step["action"] == "counter":
                await store.gateway.counter(proposal, who, Counter.model_validate(step["counter"]))
            elif step["action"] == "supply":
                await store.gateway.supply(proposal, who, SupplyRequest.model_validate(step["supply"]))
            elif step["action"] == "hold":
                await store.gateway.hold(proposal, who, HoldRequest.model_validate(step["hold"]))
            elif step["action"] == "accept":
                commitment = Commitment.model_validate(step["commitment"])
                picks = {
                    lid: chosen
                    for lid, chosen in (commitment.selections or {}).items()
                    if store.book.catalog.unwritten(proposal.line(lid), chosen)
                }
                if picks:  # spec §2.2: catalog picks are written out before the buyer commits
                    proposal = store.gateway.select(proposal, who, SelectRequest(selections=picks))
                await store.gateway.accept(proposal, who, commitment)
            elif step["action"] == "decline":
                await store.gateway.decline(proposal, who, Decline(reason=step.get("reason")))
        await store.distribution.drain()  # let an installed agent finish its drafts
    return ids
