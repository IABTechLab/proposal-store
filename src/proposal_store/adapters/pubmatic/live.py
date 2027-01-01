"""The live PubMatic client: its MCP server's `deal_management` tool.

The tool takes a sentence, not fields, so what comes back is what counts. An answer with no deal id, or
with a price or date that is not the one asked for, fails the step and says which deal to look at.
Whatever the answer does not confirm is left for a person to check there. PubMatic makes up the deal id.
The tool offers no way to look a deal up, change one or stop one that can be relied on, so those are done
in PubMatic.
"""

from __future__ import annotations

from typing import Any

from ...errors import AdapterError
from ..base import NotSupported
from ..deals import Deal, Sent, targeting_by_hand
from ..mcp_tools import McpTools

URL = "https://mcp.pubmatic.com/v1"
STATES = {
    "active": "active",
    "healthy": "active",
    "live": "active",
    "paused": "paused",
    "inactive": "paused",
    "pending": "waiting",
    "expired": "ended",
    "ended": "ended",
    "completed": "ended",
}
TYPE = {"programmatic_guaranteed": "PG", "preferred_deal": "Preferred", "private_auction": "PMP"}


class LivePubMatic:
    def __init__(self, api_key: str, url: str = URL, server: Any = None) -> None:
        async def headers() -> dict[str, str]:
            return {"X-API-Key": api_key}

        self.tools = McpTools("PubMatic", url, headers, server)

    async def ping(self) -> None:
        await self.tools.offers("deal_management")

    def check(self, deal: Deal) -> None:
        if not deal.seats:
            raise AdapterError("this buyer has no DSP seat on its account, and a deal needs one")

    async def find(self, deal: Deal) -> Sent | None:
        return None

    async def create(self, deal: Deal) -> Sent:
        name = deal.name.replace("'", "")
        query = (
            f"Create a new {TYPE[deal.mechanism]} deal for advertiser {deal.advertiser} with a "
            f"{deal.price:.2f} {deal.currency} CPM named '{name}' running from {deal.start} to {deal.end} "
            f"for buyer seats: {', '.join(deal.seats)} with {deal.units} impression goal"
        )
        answer = await self.tools.call("deal_management", {"query": query, "message_history": []})
        info = answer.get("deal_info") if isinstance(answer, dict) else None
        info = info if isinstance(info, dict) else {}
        ref = info.get("id") or info.get("deal_id")
        if not ref:
            raise AdapterError(
                f"PubMatic did not say it made the deal: {_words(answer)}. Look there for “{name}” before "
                "you retry"
            )
        asked: dict[str, tuple[str, Any]] = {
            "price": ("cpm", deal.price),
            "start date": ("start_date", deal.start.isoformat()),
            "end date": ("end_date", deal.end.isoformat()),
        }
        wrong = [k for k, (key, want) in asked.items() if info.get(key) and not _same(info[key], want)]
        if wrong:
            raise AdapterError(
                f"PubMatic made deal {ref} with a different {' and '.join(wrong)}; remove it there before "
                "you retry"
            )
        unsaid = [k for k, (key, _) in asked.items() if not info.get(key)]
        return Sent(str(ref), str(ref), (*unsaid, "buyer seat", "impressions", *targeting_by_hand(deal)))

    async def look(self, deal_ref: str) -> tuple[str, list[str]]:
        """PubMatic's own check of the deal. Its answer has no fixed shape, so what is not a known state is
        shown in its words."""
        answer = await self.tools.call("deal_troubleshooting", {"deal_id": deal_ref})
        body = answer if isinstance(answer, dict) else {}
        said = str(body.get("status") or "").lower().replace("_", " ")
        issues = body.get("primary_issues") or body.get("issues") or []
        problems = [_words(i) for i in (issues if isinstance(issues, list) else [issues])]
        state = STATES.get(said, "unknown")
        if state == "unknown" and not problems:
            problems = [_words(answer)]
        return state, problems

    async def finish(self, sent: Sent, deal: Deal) -> None:
        return None

    async def change(self, deal_ref: str, deal: Deal) -> None:
        raise NotSupported(f"change deal {deal_ref} in PubMatic; the store cannot do that there")

    async def stop(self, deal_ref: str) -> None:
        raise NotSupported(f"stop deal {deal_ref} in PubMatic; the store cannot do that there")


def _same(got: Any, want: Any) -> bool:
    if isinstance(want, float):
        try:
            return abs(float(str(got).strip("$ ").replace(",", "")) - want) < 0.005
        except ValueError:
            return False
    return str(got)[:10] == want


def _words(answer: Any) -> str:
    if isinstance(answer, dict):
        answer = answer.get("message") or answer.get("response") or answer
    return str(answer)[:300]
