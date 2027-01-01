"""Magnite ClearLine: its Deals API client (`live.py`). The deal logic is `adapters/deals.py`.

The seller agent names Magnite among the SSPs its `ssp_rest_client.py` can be set up for (Apache-2.0),
written by Green Mountain Systems AI Inc. and donated to IAB Tech Lab."""

from .live import LiveClearLine

__all__ = ["LiveClearLine"]
