"""IAB Tech Lab's Deals API: its MCP client (`live.py`). The deal logic is `adapters/deals.py`.

Lifted from the IAB Tech Lab seller agent's `deals_api_mcp_client.py` (Apache-2.0), written by
Green Mountain Systems AI Inc. and donated to IAB Tech Lab."""

from .live import LiveDealsApi

__all__ = ["LiveDealsApi"]
