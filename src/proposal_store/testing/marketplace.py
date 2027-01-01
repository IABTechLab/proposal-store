"""A stand-in marketplace: it takes what a store lists, shows it to anyone, and hears about its deals.

    python -m proposal_store.testing.marketplace --port 8700

Give a marketplace in Partners the address http://localhost:8700 and it lists there. Open that address to
see what the marketplace knows. Not for production: it checks no token and forgets everything when it stops.
"""

from __future__ import annotations

import argparse
import html
from typing import Any

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route


def _price(proposal: dict[str, Any]) -> str:
    prices = [p for li in proposal["line_items"] for p in li.get("pricing", [])]
    if not prices:
        return "On request"
    low = min(prices, key=lambda p: p["gross_rate"])
    return f"From {low['gross_rate']:,.2f} {low['currency']} {low['cost_method']}"


class StandInMarketplace:
    def __init__(self) -> None:
        self.listings: dict[str, dict[str, Any]] = {}
        self.deals: list[dict[str, Any]] = []
        self.app = Starlette(
            routes=[
                Route("/", self.page),
                Route("/openproposal/v1/proposals", self.listed, methods=["GET"]),
                Route("/openproposal/v1/proposals", self.take, methods=["POST"]),
                Route("/openproposal/v1/proposals/{ref}", self.drop, methods=["DELETE"]),
                Route("/deals", self.deal, methods=["POST"]),
            ]
        )

    async def take(self, request: Request) -> Response:
        body = await request.json()
        self.listings[body["proposal_id"]] = body
        return JSONResponse({"id": body["proposal_id"]}, status_code=201)

    async def drop(self, request: Request) -> Response:
        self.listings.pop(request.path_params["ref"], None)
        return Response(status_code=204)

    async def listed(self, request: Request) -> Response:
        return JSONResponse({"proposals": list(self.listings.values())})

    async def deal(self, request: Request) -> Response:
        self.deals.append(await request.json())
        return JSONResponse({"ok": True}, status_code=201)

    async def page(self, request: Request) -> Response:
        def table(heads: list[str], rows: list[list[Any]]) -> str:
            cells = "".join(
                "<tr>" + "".join(f"<td>{html.escape(str(c))}</td>" for c in row) + "</tr>" for row in rows
            )
            top = "".join(f"<th>{h}</th>" for h in heads)
            return f"<table><tr>{top}</tr>{cells}</table>" if rows else "<p>None yet</p>"

        listings = [
            [
                p["name"],
                p["seller"].get("legal_name"),
                _price(p),
                "Passport only" if p.get("ext", {}).get("listing") else "Anyone",
                p["proposal_id"],
            ]
            for p in self.listings.values()
        ]
        deals = [[d["name"], f"{d['price']:,.2f} {d['currency']}", d["id"]] for d in self.deals]
        style = "body{font:16px system-ui;margin:40px}td,th{padding:8px 16px 8px 0;text-align:left}"
        return HTMLResponse(
            f"<!doctype html><meta charset=utf-8><title>Test marketplace</title><style>{style}</style>"
            f"<h1>Test marketplace</h1>{table(['Listing', 'Seller', 'Price', 'Buyers', 'Id'], listings)}"
            f"<h2>Deals</h2>{table(['Deal', 'Price', 'Id'], deals)}"
        )


def main() -> None:
    import uvicorn

    parser = argparse.ArgumentParser(description="A stand-in marketplace, for local trials.")
    parser.add_argument("--port", type=int, default=8700)
    uvicorn.run(StandInMarketplace().app, host="127.0.0.1", port=parser.parse_args().port)


if __name__ == "__main__":
    main()
