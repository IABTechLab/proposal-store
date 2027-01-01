"""PubMatic: its MCP client (`live.py`). The deal logic is `adapters/deals.py`.

Lifted from the IAB Tech Lab seller agent's `ssp_mcp_client.py` (Apache-2.0), written by
Green Mountain Systems AI Inc. and donated to IAB Tech Lab."""

from .live import LivePubMatic

__all__ = ["LivePubMatic"]
