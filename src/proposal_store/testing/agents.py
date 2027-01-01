"""Conformance test for the Agent module: anything that drafts custom proposals and answers
counters for the publisher (a rule set, a vendor's service, an LLM). Agent vendors run:

    problems = await check_agent(MyAgent(...))
    assert not problems, problems

It installs the agent in a store and asks it for what the store asks for:

* an answer to a buyer's custom request, which must be None (hand it to the team), a question, or drafts
  that name a template on the shelf and lines on it, with positive rates, and pass the store's own checks;
* an answer to a buyer's counter, which must be None (use the core rule) or positive rates for
  lines on that proposal;
* both within the store's agent timeout, without raising. The store survives an agent that fails,
  but the publisher's team then does the work.

Whatever the agent answers, the store keeps rates between the floor and the current rate; the test
does not hold an agent to that.
"""

from __future__ import annotations

import time
from typing import Any

from ..core.hooks import AgentModule
from ..models import Counter, CounterAsk
from .harness import ACTOR, BUYER, describe, errors, make_store, template_input, to_buyer


async def check_agent(agent: AgentModule, timeout: float = 30.0) -> list[str]:
    problems = _shape(agent)
    if problems:
        return problems
    store = make_store(agent=agent, agent_timeout=timeout)
    template = await store.book.shelve(template_input(), ACTOR)
    lines = {li.line_item_id for li in template.line_items}

    # draft
    request = await store.distribution.submit_request(
        BUYER,
        "Display and video for an EV launch in December, about $40,000.",
        {"budget": 40_000, "channels": ["display", "video"], "category": "automotive"},
    )
    started = time.monotonic()
    await store.distribution.drain()
    took = time.monotonic() - started
    failed = errors(store, request.request_id, "request.agent_failed")
    if failed:
        problems.append(f"draft() failed: {failed[0]}")
    request = store.distribution.request(request.request_id)
    for s in [x for x in (request.suggestion, *request.alternatives) if x]:
        if s.template_id not in (None, template.template_id):
            problems.append(f"draft() named template {s.template_id!r}, which is not on the shelf")
        stray = set(s.line_item_ids or []) - lines
        if stray:
            problems.append(f"draft() named lines that are not on the template: {sorted(stray)}")
        if s.problems:
            problems.append(f"draft() did not pass the store's checks: {'; '.join(s.problems)}")
    if took > timeout:
        problems.append(f"draft() took {took:.1f}s, longer than the store waits ({timeout:.0f}s)")

    # counter
    [proposal] = await store.distribution.issue(template.template_id, [to_buyer()], ACTOR)
    ask = Counter(asks=[CounterAsk(line_item_id="cf-display", gross_rate=17.0)], note="Tighter CPM, please.")
    started = time.monotonic()
    try:
        raw: Any = await agent.counter(proposal, ask)
    except Exception as exc:
        problems.append(f"counter() raised {describe(exc)}")
        raw = None
    took = time.monotonic() - started
    if took > timeout:
        problems.append(f"counter() took {took:.1f}s, longer than the store waits ({timeout:.0f}s)")
    if raw is not None:
        rates = raw.get("rates", raw) if isinstance(raw, dict) else None
        if not isinstance(rates, dict):
            problems.append('counter() must return None, {"rates": {...}} or {line_id: rate}')
        else:
            stray = set(rates) - {li.line_item_id for li in proposal.line_items}
            if stray:
                problems.append(f"counter() answered lines that are not on the proposal: {sorted(stray)}")
            if any(isinstance(r, bool) or not isinstance(r, int | float) or r <= 0 for r in rates.values()):
                problems.append("counter() rates must be positive numbers")
    answered = await store.gateway.counter(proposal, BUYER, ask)  # and through the store
    failed = errors(store, answered.proposal_id, "agent.failed")
    if failed:
        problems.append(f"counter() failed inside the store: {failed[0]}")
    store.close()
    return list(dict.fromkeys(problems))


def _shape(agent: Any) -> list[str]:
    problems = []
    if not isinstance(getattr(agent, "name", None), str) or not agent.name:
        problems.append("an agent needs a non-empty name")
    for verb in ("draft", "counter"):
        if not callable(getattr(agent, verb, None)):
            problems.append(f"an agent needs an async {verb}()")
    return problems
