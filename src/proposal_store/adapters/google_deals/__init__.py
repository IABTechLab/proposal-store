"""Private auction deals in Google Ad Manager: its REST client (`live.py`). The deal logic is
`adapters/deals.py`.

Lifted from the IAB Tech Lab seller agent's `gam_rest_client.py` (Apache-2.0), written by
Green Mountain Systems AI Inc. and donated to IAB Tech Lab."""

from .live import LiveGoogleDeals

__all__ = ["LiveGoogleDeals"]
