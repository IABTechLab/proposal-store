"""Conformance test for demand adapters: the routes proposals go out on (SSPs, DSPs, curators,
buyer agents). Vendors run it against a sandbox of their system:

    problems = await check_demand_adapter(MySspAdapter(), config={"base_url": "https://sandbox..."})
    assert not problems, problems

It plugs the adapter into a store as a route and checks each verb as the store calls it:

* publish: issuing to the route returns the route's reference for the proposal.
* deal_booked: a booking on the route syncs its deal ids, and a retry is safe.
* receive: what the route sends back reads as store reports, and they apply. An adapter that
  overrides `receive` passes `samples`, a function that builds its own payloads from a
  proposal ref and a deal id.
* withdraw: withdrawing the proposal reaches the route, and a retry is safe.
* errors: a route that can't be reached fails with AdapterError, so the store logs it and carries
  on. Pass `unreachable` (a route config that can't connect) to check this.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from pydantic import ValidationError

from ..adapters.base import DemandAdapter
from ..errors import AdapterError, StoreError
from ..models import ROUTE_REPORT, Principal, Route
from .harness import ACTOR, commitment, describe, errors, events, make_store, template_input, to_route

Samples = Callable[[str, str], list[dict[str, Any]]]
"""(proposal_ref, deal_id) -> payloads in the route's own format."""


def standard_reports(proposal_ref: str, deal_id: str) -> list[dict[str, Any]]:
    """Reports in the store's own format, for adapters that keep the default `receive`."""
    return [
        {
            "reports": [
                {
                    "type": "win_loss",
                    "deal_id": deal_id,
                    "period_start": "2026-12-01",
                    "period_end": "2026-12-07",
                    "bids": 100,
                    "wins": 40,
                    "spend": 800.0,
                    "loss_reasons": {"outbid": 60},
                }
            ]
        }
    ]


async def check_demand_adapter(
    adapter: DemandAdapter,
    config: dict[str, Any] | None = None,
    *,
    samples: Samples | None = None,
    unreachable: dict[str, Any] | None = None,
) -> list[str]:
    problems: list[str] = []
    name = "conformance-route"
    route = Route(route_id=name, name="Conformance route", adapter=name, config=config or {})
    store = make_store(demand={name: adapter})
    store.distribution.save_route(route)
    principal = Principal(kind="route", id=name)
    template = await store.book.shelve(template_input(), ACTOR)

    # publish
    try:
        [proposal] = await store.distribution.issue(template.template_id, [to_route(route)], ACTOR)
    except Exception as exc:
        return [f"publish() raised {describe(exc)}; failures must raise AdapterError"]
    failed = errors(store, proposal.proposal_id, "route.failed")
    if failed:
        return [f"publish() failed on a working route: {failed[0]}"]
    ref = store.book.proposal(proposal.proposal_id).route_ref
    if not isinstance(ref, str) or not ref:
        problems.append("publish() must return the route's reference for the proposal as a non-empty string")

    # deal_booked
    booking = None
    try:
        booking = await store.gateway.accept(proposal, principal, commitment(20_000, ["cf-display"]))
    except Exception as exc:
        problems.append(f"booking on the route failed: {describe(exc)}")
    if booking is not None:
        failed = errors(store, proposal.proposal_id, "deal.sync_failed")
        if failed:
            problems.append(f"deal_booked() failed on a working route: {failed[0]}")
        elif "deal.synced" not in events(store, proposal.proposal_id):
            problems.append("deal_booked() was not called for a booking on the route")
        try:  # the store may call it again after a timeout
            await adapter.deal_booked(route, store.book.proposal(proposal.proposal_id), booking)
        except Exception as exc:
            problems.append(f"deal_booked() called again for the same booking raised {describe(exc)}")

    # receive
    custom_receive = type(adapter).receive is not DemandAdapter.receive
    if custom_receive and samples is None:
        problems.append("receive() is overridden, so pass samples: payloads in the route's own format")
    elif booking is not None:
        deal_id = booking.lines[0].deal_id
        for i, payload in enumerate((samples or standard_reports)(proposal.proposal_id, deal_id)):
            try:
                reports = await adapter.receive(route, payload)
            except Exception as exc:
                problems.append(f"receive() could not read sample {i}: {describe(exc)}")
                continue
            if not isinstance(reports, list) or not reports:
                problems.append(f"receive() must return a non-empty list of reports for sample {i}")
                continue
            for j, report in enumerate(reports):
                try:
                    ROUTE_REPORT.validate_python(report)
                except ValidationError as exc:
                    problems.append(
                        f"receive() sample {i}, report {j} is not a store report: {exc.errors()[0]['msg']}"
                    )
            result = await store.distribution.receive_reports(principal, payload)
            for r in result["results"]:
                if not r["ok"]:
                    problems.append(
                        f"receive() sample {i}, report {r['index']} did not apply: "
                        f"{r.get('message') or r.get('problems')}"
                    )
    try:
        junk = await adapter.receive(route, {"conformance": "not a payload this route sends"})
        if not isinstance(junk, list):
            problems.append("receive() must return a list of reports or raise on a payload it can't read")
    except Exception:
        pass  # raising is right; the store answers the route with 422

    # withdraw
    [second] = await store.distribution.issue(template.template_id, [to_route(route)], ACTOR)
    await store.distribution.withdraw(second.proposal_id, ACTOR)
    failed = errors(store, second.proposal_id, "route.failed")
    if failed:
        problems.append(f"withdraw() failed on a working route: {failed[0]}")
    elif second.route_ref and "route.withdrawn" not in events(store, second.proposal_id):
        problems.append("withdraw() did not reach the route")
    if second.route_ref:
        try:
            await adapter.withdraw(route, store.book.proposal(second.proposal_id).route_ref or "")
        except AdapterError:
            pass
        except Exception as exc:
            problems.append(
                f"withdraw() called again raised {describe(exc)}; failures must raise AdapterError"
            )

    # errors
    if unreachable is not None:
        down = Route(route_id="conformance-down", name="Unreachable route", adapter=name, config=unreachable)
        store.distribution.save_route(down)
        try:
            [p] = await store.distribution.issue(template.template_id, [to_route(down)], ACTOR)
            if "route.failed" not in events(store, p.proposal_id):
                problems.append("publish() to an unreachable route did not fail")
        except StoreError as exc:
            problems.append(f"publish() to an unreachable route raised {describe(exc)}")
        except Exception as exc:
            problems.append(
                f"publish() to an unreachable route raised {describe(exc)}; it must raise AdapterError"
            )
    store.close()
    return problems
