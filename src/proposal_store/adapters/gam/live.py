"""The live Google Ad Manager transport: `GamAdapter`'s calls made against a real GAM network.

It speaks GAM's SOAP API (`API_VERSION`) over HTTPS, signed in with a service account: the JSON key
a publisher downloads from Google Cloud, whose service account is added as an API user in the GAM
network. A booking becomes, in that network:

* an order, in Draft: the publisher's ad ops review and approve it in GAM before anything serves,
  unless the connection is set to approve orders itself.
  Its name carries a short hash of the commitment's idempotency key (`[op:...]`), so a retry finds
  it instead of creating a second;
* one line item per proposal line, targeting the line's ad units, with the store's deal id in its
  notes. Programmatic deals in GAM's Marketplace are not created yet;
* for creative, a third-party creative per asset and its line item association.

Targeting maps countries, device categories, frequency caps and the publisher's own audience segments.
Targeting it cannot map yet (dayparts, regions) is refused, never dropped.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import time
from datetime import date, datetime, timedelta
from typing import Any
from xml.etree import ElementTree as ET
from xml.sax.saxutils import escape

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

from ...errors import AdapterError
from ..base import NotYet
from . import mapping

API_VERSION = "v202608"


NS = f"https://www.google.com/apis/ads/publisher/{API_VERSION}"


SCOPE = "https://www.googleapis.com/auth/admanager"


XSI = "http://www.w3.org/2001/XMLSchema-instance"


PAGE = 500


ENDPOINT = f"https://ads.google.com/apis/ads/publisher/{API_VERSION}"


class ServiceAccount:
    """Google's OAuth for a service account: a signed JWT exchanged for an hour-long access token."""

    def __init__(self, key_json: str, http: httpx.AsyncBaseTransport | None = None) -> None:
        try:
            key = json.loads(key_json)
            self.email, self.token_uri = key["client_email"], key["token_uri"]
            self._key = serialization.load_pem_private_key(key["private_key"].encode(), None)
        except Exception as exc:  # never echo the key
            raise AdapterError(
                f"the GAM service account key is not a valid JSON key ({type(exc).__name__})"
            ) from None
        self.http = http
        self._token: tuple[str, float] | None = None

    async def token(self) -> str:
        if self._token and self._token[1] > time.time() + 60:
            return self._token[0]
        now = int(time.time())
        claims = {"iss": self.email, "scope": SCOPE, "aud": self.token_uri, "iat": now, "exp": now + 3600}
        unsigned = _b64(json.dumps({"alg": "RS256", "typ": "JWT"})) + "." + _b64(json.dumps(claims))
        signature = self._key.sign(unsigned.encode(), padding.PKCS1v15(), hashes.SHA256())  # type: ignore[union-attr,call-arg]
        assertion = unsigned + "." + base64.urlsafe_b64encode(signature).rstrip(b"=").decode()
        async with httpx.AsyncClient(transport=self.http, timeout=30) as client:
            r = await client.post(
                self.token_uri,
                data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion},
            )
        if r.status_code != 200:
            raise AdapterError(f"Google refused the GAM service account ({r.status_code}): {r.text[:200]}")
        body = r.json()
        self._token = (body["access_token"], time.time() + int(body.get("expires_in", 3600)))
        return self._token[0]


def _b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).rstrip(b"=").decode()


# --- XML ---------------------------------------------------------------------------------------


def xml(tag: str, value: Any) -> str:
    """A GAM object as XML. A dict's "xsi:type" key becomes the element's type; lists repeat the tag;
    None is left out."""
    if value is None:
        return ""
    if isinstance(value, list):
        return "".join(xml(tag, v) for v in value)
    if isinstance(value, dict):
        kind = value.get("xsi:type")
        attr = f' xsi:type="{kind}"' if kind else ""
        return (
            f"<{tag}{attr}>" + "".join(xml(k, v) for k, v in value.items() if k != "xsi:type") + f"</{tag}>"
        )
    if isinstance(value, bool):
        value = "true" if value else "false"
    return f"<{tag}>{escape(str(value))}</{tag}>"


def parse(el: ET.Element) -> Any:
    """XML as dicts: text for a leaf, a dict otherwise; a tag that repeats becomes a list."""
    children = list(el)
    if not children:
        return el.text or ""
    out: dict[str, Any] = {}
    for child in children:
        key, value = child.tag.split("}")[-1], parse(child)
        if key in out:
            out[key] = out[key] if isinstance(out[key], list) else [out[key]]
            out[key].append(value)
        else:
            out[key] = value
    return out


def many(value: Any) -> list[Any]:
    return [] if value is None or value == "" else value if isinstance(value, list) else [value]


def statement(query: str, **values: str | int) -> dict[str, Any]:
    """A PQL statement with bound values (never pasted into the query)."""
    bound = [
        {
            "key": k,
            "value": {"xsi:type": "NumberValue" if isinstance(v, int) else "TextValue", "value": v},
        }
        for k, v in values.items()
    ]
    return {"query": query, "values": bound}


class GamSoap:
    """One GAM network's SOAP API."""

    def __init__(
        self,
        network_code: str,
        account: ServiceAccount,
        http: httpx.AsyncBaseTransport | None = None,
        application: str = "OpenProposal Proposal Store",
    ) -> None:
        self.network_code = network_code
        self.account = account
        self.http = http
        self.application = application

    async def call(self, service: str, method: str, *args: tuple[str, Any]) -> Any:
        root = await self.raw(service, method, "".join(xml(tag, value) for tag, value in args))
        rval = root.find(f".//{{{NS}}}{method}Response/{{{NS}}}rval")
        return None if rval is None else parse(rval)

    async def raw(self, service: str, method: str, body: str) -> ET.Element:
        """Call `method` with an XML body; the response envelope, or AdapterError on a SOAP fault."""
        envelope = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/" '
            f'xmlns:xsi="{XSI}">'
            f'<soapenv:Header><RequestHeader xmlns="{NS}">'
            f"<networkCode>{escape(self.network_code)}</networkCode>"
            f"<applicationName>{escape(self.application)}</applicationName></RequestHeader></soapenv:Header>"
            f'<soapenv:Body><{method} xmlns="{NS}">{body}</{method}></soapenv:Body></soapenv:Envelope>'
        )
        headers = {
            "Authorization": f"Bearer {await self.account.token()}",
            "Content-Type": "text/xml; charset=utf-8",
            "SOAPAction": '""',
        }
        try:
            async with httpx.AsyncClient(transport=self.http, timeout=60) as client:
                r = await client.post(f"{ENDPOINT}/{service}", content=envelope.encode(), headers=headers)
        except httpx.HTTPError as exc:
            raise AdapterError(f"GAM is unreachable: {type(exc).__name__}") from None
        try:
            root = ET.fromstring(r.text)
        except ET.ParseError:
            raise AdapterError(f"GAM {service}.{method} answered {r.status_code} without XML") from None
        fault = root.find(".//{http://schemas.xmlsoap.org/soap/envelope/}Fault")
        if fault is not None:
            raise AdapterError(f"GAM {method}: {(fault.findtext('faultstring') or '').strip()}")
        if r.status_code != 200 or root.find(f".//{{{NS}}}{method}Response") is None:
            raise AdapterError(f"GAM {service}.{method} answered {r.status_code}")
        return root

    async def query(self, service: str, method: str, stmt: dict[str, Any]) -> list[dict[str, Any]]:
        page = await self.call(service, method, ("filterStatement", stmt))
        return many((page or {}).get("results"))

    async def every(self, service: str, method: str, where: str, **values: str | int) -> list[dict[str, Any]]:
        """Every result, page by page."""
        found: list[dict[str, Any]] = []
        while True:
            query = f"{where} ORDER BY id ASC LIMIT {PAGE} OFFSET {len(found)}"
            page = await self.query(service, method, statement(query, **values))
            found += page
            if len(page) < PAGE:
                return found

    async def pql(self, query: str, **values: str | int) -> list[list[str]]:
        """Rows of a PQL table (Geo_Target, Device_Category, ...), as text."""
        result = await self.call(
            "PublisherQueryLanguageService", "select", ("selectStatement", statement(query, **values))
        )
        return [
            [v.get("value", "") for v in many(row.get("values"))] for row in many((result or {}).get("rows"))
        ]


# --- the transport -----------------------------------------------------------------------------


def _tag(external_id: str) -> str:
    return "[op:" + hashlib.sha256(external_id.encode()).hexdigest()[:12] + "]"


def _datetime(day: str, end: bool, tz: str) -> dict[str, Any]:
    d = date.fromisoformat(day[:10])
    hms = (23, 59, 59) if end else (0, 0, 0)
    return {
        "date": {"year": d.year, "month": d.month, "day": d.day},
        "hour": hms[0],
        "minute": hms[1],
        "second": hms[2],
        "timeZoneId": tz,
    }


def _day(dt: Any) -> str:
    d = (dt or {}).get("date") or {}
    return f"{int(d['year']):04d}-{int(d['month']):02d}-{int(d['day']):02d}" if d else ""


def _audiences(segments: dict[str, list[str]]) -> dict[str, Any]:
    """In any of the included segments and in none of the excluded ones. GAM takes an OR of ANDs."""
    named = [str(s) for ids in segments.values() for s in ids]
    wrong = [s for s in named if not s.isdecimal()]
    if wrong:
        raise AdapterError(f"{', '.join(wrong)} is not the id of a Google audience segment")
    leaves = [
        {"xsi:type": "AudienceSegmentCriteria", "operator": operator, "audienceSegmentIds": segments[key]}
        for operator, key in (("IS", "include"), ("IS_NOT", "exclude"))
        if segments.get(key)
    ]
    both = {"xsi:type": "CustomCriteriaSet", "logicalOperator": "AND", "children": leaves}
    return {"logicalOperator": "OR", "children": [both]}


class LiveGamTransport:
    """`GamTransport` over a real network. `name_prefix` marks test orders ("OpenProposal TEST · ")."""

    def __init__(
        self,
        soap: GamSoap,
        advertiser_id: str | None = None,
        name_prefix: str = "",
        today: Any = None,
    ) -> None:
        self.soap = soap
        self.advertiser_id = advertiser_id
        self.name_prefix = name_prefix
        self.today = today or (lambda: datetime.now().date())
        self._network: dict[str, Any] | None = None
        self._user_id: str | None = None
        self._units: dict[str, dict[str, Any]] = {}
        self.report_polls = 30
        self.sleep = asyncio.sleep

    async def network(self) -> dict[str, Any]:
        if self._network is None:
            self._network = await self.soap.call("NetworkService", "getCurrentNetwork")
        return self._network

    # --- inventory ---------------------------------------------------------------------------

    async def list_ad_units(self) -> list[dict[str, Any]]:
        root = (await self.network()).get("effectiveRootAdUnitId")
        units = await self.soap.every(
            "InventoryService", "getAdUnitsByStatement", "WHERE status = :status", status="ACTIVE"
        )
        out = []
        for u in units:
            if u["id"] == root or not u.get("parentId"):
                continue
            sizes = many(u.get("adUnitSizes"))
            video = any(s.get("environmentType") == "VIDEO_PLAYER" for s in sizes)
            out.append(
                {
                    "id": u["id"],
                    "name": u["name"],
                    "channel": "video" if video else "display",
                    "capacity": None,
                    "sizes": [s.get("fullDisplayString") for s in sizes if s.get("fullDisplayString")],
                    "code": u.get("adUnitCode"),
                    "parent_id": u.get("parentId"),
                }
            )
        self._units = {u["id"]: u for u in out}
        return [dict(u) for u in out]

    async def list_audience_segments(self) -> list[dict[str, Any]]:
        """The publisher's own active segments. Lifted from the seller agent's GAM client, which read the
        first 500."""
        found = await self.soap.every(
            "AudienceSegmentService",
            "getAudienceSegmentsByStatement",
            "WHERE status = :status AND type = :type",
            status="ACTIVE",
            type="FIRST_PARTY",
        )
        return [
            {"ref": s["id"], "name": s["name"], "size": int(s["size"]) if s.get("size") else None}
            for s in found
        ]

    # --- orders ------------------------------------------------------------------------------

    async def find_order(self, external_id: str) -> dict[str, Any] | None:
        found = await self.soap.query(
            "OrderService",
            "getOrdersByStatement",
            statement("WHERE name LIKE :name LIMIT 1", name=f"%{_tag(external_id)}"),
        )
        return self._order(found[0], external_id) if found else None

    def _order(self, o: dict[str, Any], external_id: str) -> dict[str, Any]:
        return {
            "id": o["id"],
            "name": o["name"],
            "externalOrderId": external_id,
            "advertiser": o["advertiserId"],
            "status": o.get("status"),
        }

    async def create_order(self, order: dict[str, Any]) -> dict[str, Any]:
        tag = _tag(order["externalOrderId"])
        name = (self.name_prefix + order["name"])[: 255 - len(tag) - 1] + " " + tag
        created = await self.soap.call(
            "OrderService",
            "createOrders",
            (
                "orders",
                {
                    "name": name,
                    "notes": order.get("notes"),
                    "advertiserId": await self._advertiser(order["advertiser"]),
                    "traffickerId": await self._user(),
                },
            ),
        )
        return self._order(many(created)[0], order["externalOrderId"])

    async def _user(self) -> str:
        if self._user_id is None:
            self._user_id = (await self.soap.call("UserService", "getCurrentUser"))["id"]
        return self._user_id

    async def _advertiser(self, name: str) -> str:
        if self.advertiser_id:
            return self.advertiser_id
        found = await self.soap.query(
            "CompanyService",
            "getCompaniesByStatement",
            statement("WHERE name = :name AND type = :type LIMIT 1", name=name[:127], type="ADVERTISER"),
        )
        if found:
            return found[0]["id"]
        created = await self.soap.call(
            "CompanyService", "createCompanies", ("companies", {"name": name[:127], "type": "ADVERTISER"})
        )
        return many(created)[0]["id"]

    async def approve_order(self, order_id: str) -> None:
        """Approve a draft order, so it can deliver. Lifted from the seller agent's GAM client."""
        try:
            done = await self.soap.call(
                "OrderService",
                "performOrderAction",
                ("orderAction", {"xsi:type": "ApproveOrders"}),
                ("filterStatement", statement("WHERE id = :id", id=int(order_id))),
            )
        except AdapterError as exc:
            if "NO_FORECAST_YET" in exc.message:
                raise NotYet("a forecast, so it can approve the order") from exc
            raise
        if int((done or {}).get("numChanges") or 0) < 1:
            raise AdapterError("GAM did not approve the order; approve it there")

    async def archive_order(self, order_id: str) -> None:
        """Archive an order and its line items."""
        await self.soap.call(
            "OrderService",
            "performOrderAction",
            ("orderAction", {"xsi:type": "ArchiveOrders"}),
            ("filterStatement", statement("WHERE id = :id", id=int(order_id))),
        )

    async def cancel_order(self, order_id: str) -> None:
        """Pause an approved order, so its line items stop, then archive it."""
        where = ("filterStatement", statement("WHERE id = :id", id=int(order_id)))
        found = await self.soap.query("OrderService", "getOrdersByStatement", where[1])
        if not found:
            raise AdapterError(f"no GAM order {order_id}")
        if found[0].get("status") == "APPROVED":
            action = ("orderAction", {"xsi:type": "PauseOrders"})
            await self.soap.call("OrderService", "performOrderAction", action, where)
        if found[0].get("isArchived") != "true":
            await self.archive_order(order_id)

    # --- line items --------------------------------------------------------------------------

    async def create_line_item(self, line_item: dict[str, Any]) -> dict[str, Any]:
        tz = (await self.network()).get("timeZone", "America/New_York")
        if line_item["costType"] not in ("CPM", "CPC"):
            raise AdapterError(
                f"{line_item['externalId']}: live GAM books CPM or CPC lines, not {line_item['costType']}"
            )
        if not self._units:
            await self.list_ad_units()
        unit_ids = line_item["targeting"]["adUnitIds"]
        unknown = [u for u in unit_ids if u not in self._units]
        if unknown:
            raise AdapterError(f"{line_item['externalId']}: no active GAM ad unit {', '.join(unknown)}")
        video = any(self._units[u]["channel"] == "video" for u in unit_ids)
        sizes = sorted({s for u in unit_ids for s in self._units[u]["sizes"] if "x" in s}) or [
            "640x480" if video else "300x250"
        ]
        start_now = date.fromisoformat(line_item["startDate"]) <= self.today()
        sponsorship = line_item["lineItemType"] == "SPONSORSHIP"
        goal = (
            {"goalType": "DAILY", "unitType": "IMPRESSIONS", "units": 100}
            if sponsorship
            else {
                "goalType": "LIFETIME",
                "unitType": "CLICKS" if line_item["costType"] == "CPC" else "IMPRESSIONS",
                "units": line_item["unitsBought"],
            }
        )
        body = {
            "orderId": line_item["orderId"],
            "name": _unique_name(self.name_prefix + line_item["name"], line_item["externalId"]),
            "externalId": line_item["externalId"],
            "startDateTime": None if start_now else _datetime(line_item["startDate"], False, tz),
            "startDateTimeType": "IMMEDIATELY" if start_now else "USE_START_DATE_TIME",
            "endDateTime": _datetime(line_item["endDate"], True, tz),
            "frequencyCaps": await self._caps(line_item["targeting"]),
            "lineItemType": line_item["lineItemType"],
            "costPerUnit": {
                "currencyCode": line_item["costPerUnit"]["currencyCode"],
                "microAmount": math.floor(line_item["costPerUnit"]["amount"] * 1_000_000 + 0.5),
            },
            "costType": line_item["costType"],
            "creativePlaceholders": [
                {
                    "size": {
                        "width": int(s.split("x")[0]),
                        "height": int(s.split("x")[1]),
                        "isAspectRatio": False,
                    }
                }
                for s in sizes
            ],
            "environmentType": "VIDEO_PLAYER" if video else "BROWSER",
            "notes": f"OpenProposal deal_id={line_item.get('dealId', '')}"[:65535],
            "primaryGoal": goal,
            "targeting": await self._targeting(line_item["targeting"], video),
        }
        created = await self.soap.call("LineItemService", "createLineItems", ("lineItems", body))
        return self._line_item(many(created)[0])

    async def _caps(self, t: dict[str, Any]) -> list[dict[str, Any]] | None:
        return [
            {"maxImpressions": c["maxImpressions"], "numTimeUnits": 1, "timeUnit": c["timeUnit"]}
            for c in t.get("frequencyCaps", [])
        ] or None

    async def _targeting(self, t: dict[str, Any], video: bool) -> dict[str, Any]:
        if "dayPartTargeting" in t:
            raise AdapterError("live GAM cannot map dayparts targeting yet")
        out: dict[str, Any] = {}
        geo = (t.get("geoTargeting") or {}).get("targetedLocations")
        if geo:
            allowed, blocked = (
                (geo, []) if isinstance(geo, list) else (geo.get("allowed", []), geo.get("blocked", []))
            )
            ids = await self._countries([*allowed, *blocked])
            out["geoTargeting"] = {
                "targetedLocations": [{"id": ids[c]} for c in allowed] or None,
                "excludedLocations": [{"id": ids[c]} for c in blocked] or None,
            }
        out["inventoryTargeting"] = {
            "targetedAdUnits": [{"adUnitId": u, "includeDescendants": True} for u in t["adUnitIds"]]
        }
        devices = (t.get("technologyTargeting") or {}).get("deviceCategories")
        if devices:
            ids = await self._devices(devices)
            out["technologyTargeting"] = {
                "deviceCategoryTargeting": {"targetedDeviceCategories": [{"id": ids[d]} for d in devices]}
            }
        segments = t.get("audienceSegmentTargeting")
        if segments:
            out["customTargeting"] = _audiences(segments)
        if video:
            out["requestPlatformTargeting"] = {"targetedRequestPlatforms": "VIDEO_PLAYER"}
        return out

    async def _countries(self, codes: list[str]) -> dict[str, str]:
        out = {}
        for code in dict.fromkeys(codes):
            if len(code) != 2 or not code.isalpha():
                raise AdapterError(f"live GAM maps country codes so far, not '{code}'")
            rows = await self.soap.pql(
                "SELECT Id FROM Geo_Target WHERE Type = :type AND CountryCode = :code LIMIT 1",
                type="COUNTRY",
                code=code.upper(),
            )
            if not rows:
                raise AdapterError(f"GAM has no country {code}")
            out[code] = rows[0][0]
        return out

    async def _devices(self, names: list[str]) -> dict[str, str]:
        rows = {
            name: i for i, name in await self.soap.pql("SELECT Id, DeviceCategoryName FROM Device_Category")
        }
        out = {}
        for d in names:
            gam_name = mapping.DEVICE.get(str(d).lower())
            if gam_name not in rows:
                raise AdapterError(f"live GAM has no device category for '{d}'")
            out[d] = rows[gam_name]
        return out

    def _line_item(self, li: dict[str, Any]) -> dict[str, Any]:
        notes = li.get("notes") or ""
        stats = li.get("stats") or {}
        delivered = stats.get("clicksDelivered" if li.get("costType") == "CPC" else "impressionsDelivered", 0)
        inventory = ((li.get("targeting") or {}).get("inventoryTargeting") or {}).get("targetedAdUnits")
        return {
            "id": li["id"],
            "orderId": li["orderId"],
            "externalId": li.get("externalId", ""),
            "name": li["name"],
            "dealId": notes.split("deal_id=", 1)[1].split()[0] if "deal_id=" in notes else "",
            "startDate": _day(li.get("startDateTime")),
            "endDate": _day(li.get("endDateTime")),
            "unitsBought": int((li.get("primaryGoal") or {}).get("units") or 0),
            "status": mapping.STATE.get(li.get("status", ""), "pending"),
            "gam_status": li.get("status"),
            "delivered": int(delivered or 0),
            "targeting": {"adUnitIds": [u["adUnitId"] for u in many(inventory)]},
        }

    async def create_deal(self, deal: dict[str, Any]) -> dict[str, Any]:
        """The deal id is in the line item's notes; Marketplace deals are not created yet."""
        return deal

    async def line_items_for_order(self, order_id: str) -> list[dict[str, Any]]:
        found = await self.soap.query(
            "LineItemService",
            "getLineItemsByStatement",
            statement("WHERE orderId = :oid ORDER BY id ASC", oid=int(order_id)),
        )
        return [self._line_item(li) for li in found]

    async def update_line_item(self, line_item_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Change a line item's targeting, or its dates, units and rate. GAM updates take the whole line
        item, so this sends back the one GAM has, with only that changed."""
        raw = await self._raw_line_item(line_item_id)
        current = self._line_item(parse(raw))
        if "targeting" in patch:
            await self._put_targeting(raw, patch)
        if "endDate" in patch:
            await self._put_terms(raw, current, patch)
        ET.register_namespace("", NS)
        ET.register_namespace("xsi", XSI)
        raw.tag = f"{{{NS}}}lineItems"
        root = await self.soap.raw("LineItemService", "updateLineItems", ET.tostring(raw, encoding="unicode"))
        updated = root.find(f".//{{{NS}}}updateLineItemsResponse/{{{NS}}}rval")
        return self._line_item(parse(updated)) if updated is not None else current

    async def _put_terms(self, raw: ET.Element, current: dict[str, Any], patch: dict[str, Any]) -> None:
        tz = (await self.network()).get("timeZone", "America/New_York")
        if patch["startDate"] != current["startDate"] and patch["startDate"] > self.today().isoformat():
            _replace(raw, "startDateTime", _datetime(patch["startDate"], False, tz))
            _replace(raw, "startDateTimeType", "USE_START_DATE_TIME")
        if patch["endDate"] != current["endDate"]:
            _replace(raw, "endDateTime", _datetime(patch["endDate"], True, tz))
        rate = patch["costPerUnit"]
        micros = math.floor(rate["amount"] * 1_000_000 + 0.5)
        _replace(raw, "costPerUnit", {"currencyCode": rate["currencyCode"], "microAmount": micros})
        goal = raw.find(f"{{{NS}}}primaryGoal")
        if goal is not None and goal.findtext(f"{{{NS}}}goalType") == "LIFETIME":
            _replace(goal, "units", patch["unitsBought"])

    async def _put_targeting(self, raw: ET.Element, patch: dict[str, Any]) -> None:
        video = raw.findtext(f"{{{NS}}}environmentType") == "VIDEO_PLAYER"
        new = ET.fromstring(
            f'<targeting xmlns="{NS}">'
            + _inner(await self._targeting(patch["targeting"], video))
            + "</targeting>"
        )
        old = raw.find(f"{{{NS}}}targeting")
        index = list(raw).index(old) if old is not None else len(list(raw))
        if old is not None:
            raw.remove(old)
        raw.insert(index, new)
        caps = await self._caps(patch["targeting"])
        for c in raw.findall(f"{{{NS}}}frequencyCaps"):
            raw.remove(c)
        if caps:
            at = next((i for i, el in enumerate(raw) if el.tag.endswith("}lineItemType")), 0)
            for c in reversed(caps):
                raw.insert(at, ET.fromstring(f'<frequencyCaps xmlns="{NS}">{_inner(c)}</frequencyCaps>'))

    async def _raw_line_item(self, line_item_id: str) -> ET.Element:
        """The line item as GAM's own XML, to send back unchanged but for what an update changes."""
        stmt = xml("filterStatement", statement("WHERE id = :id", id=int(line_item_id)))
        root = await self.soap.raw("LineItemService", "getLineItemsByStatement", stmt)
        found = root.find(f".//{{{NS}}}results")
        if found is None:
            raise AdapterError(f"no GAM line item {line_item_id}")
        return found

    # --- reporting ---------------------------------------------------------------------------

    async def report(self, order_ids: list[str], start: date, end: date) -> list[dict[str, Any]]:
        """GAM's delivery report for these orders only: impressions, clicks and revenue per line item
        per day. GAM runs it as a job; this waits for it (up to about a minute) and reads its CSV."""
        if not order_ids:
            return []
        if not all(str(o).isdigit() for o in order_ids):
            raise AdapterError("GAM order ids are numbers")
        today = self.today()
        three_years = today.replace(
            year=today.year - 3, day=min(today.day, 28) if today.month == 2 else today.day
        )
        start = max(start, three_years + timedelta(days=1))  # GAM keeps three years
        end = min(end, today)
        if start > end:
            return []
        d = lambda x: {"year": x.year, "month": x.month, "day": x.day}  # noqa: E731
        query = {
            "dimensions": ["DATE", "ORDER_ID", "LINE_ITEM_ID"],
            "columns": ["AD_SERVER_IMPRESSIONS", "AD_SERVER_CLICKS", "AD_SERVER_CPM_AND_CPC_REVENUE"],
            "startDate": d(start),
            "endDate": d(end),
            "dateRangeType": "CUSTOM_DATE",
            "statement": {"query": f"WHERE ORDER_ID IN ({', '.join(str(o) for o in order_ids)})"},
        }
        job = await self.soap.call("ReportService", "runReportJob", ("reportJob", {"reportQuery": query}))
        for _ in range(self.report_polls):
            status = await self.soap.call("ReportService", "getReportJobStatus", ("reportJobId", job["id"]))
            if status == "COMPLETED":
                break
            if status == "FAILED":
                raise AdapterError(f"GAM report job {job['id']} failed")
            await self.sleep(2)
        else:
            raise AdapterError(f"GAM report job {job['id']} is still running; refresh again shortly")
        url = await self.soap.call(
            "ReportService",
            "getReportDownloadUrlWithOptions",
            ("reportJobId", job["id"]),
            (
                "reportDownloadOptions",
                {
                    "exportFormat": "CSV_DUMP",
                    "includeReportProperties": False,
                    "includeTotalsRow": False,
                    "useGzipCompression": False,
                },
            ),
        )
        async with httpx.AsyncClient(transport=self.soap.http, timeout=60) as client:
            r = await client.get(url)
        if r.status_code != 200:
            raise AdapterError(f"GAM report download answered {r.status_code}")
        return mapping.report_rows(r.text)

    # --- creative ----------------------------------------------------------------------------

    async def create_creative(self, creative: dict[str, Any]) -> dict[str, Any]:
        name = f"{self.name_prefix}{creative['name']}"[: 255 - 18] + " " + _tag(creative["externalId"])
        found = await self.soap.query(
            "CreativeService",
            "getCreativesByStatement",
            statement(
                "WHERE name = :name AND advertiserId = :adv LIMIT 1",
                name=name,
                adv=int(creative["advertiser"]),
            ),
        )
        if found:
            return {"id": found[0]["id"], "externalId": creative["externalId"]}
        size = creative["size"]
        if "x" not in size or not all(p.isdigit() for p in size.split("x")):
            raise AdapterError(f"live GAM takes display creative with a size like 300x250, not '{size}'")
        width, height = (int(p) for p in size.split("x"))
        snippet = creative["snippet"]
        if not snippet.lstrip().startswith("<"):
            snippet = (
                f'<iframe src="{escape(snippet)}" width="{width}" height="{height}" '
                'frameborder="0" scrolling="no"></iframe>'
            )
        created = await self.soap.call(
            "CreativeService",
            "createCreatives",
            (
                "creatives",
                {
                    "xsi:type": "ThirdPartyCreative",
                    "advertiserId": creative["advertiser"],
                    "name": name,
                    "size": {"width": width, "height": height, "isAspectRatio": False},
                    "snippet": snippet,
                },
            ),
        )
        return {"id": many(created)[0]["id"], "externalId": creative["externalId"]}

    async def associate(self, line_item_id: str, creative_id: str) -> None:
        found = await self.soap.query(
            "LineItemCreativeAssociationService",
            "getLineItemCreativeAssociationsByStatement",
            statement(
                "WHERE lineItemId = :li AND creativeId = :cr LIMIT 1",
                li=int(line_item_id),
                cr=int(creative_id),
            ),
        )
        if found:
            return
        try:
            await self.soap.call(
                "LineItemCreativeAssociationService",
                "createLineItemCreativeAssociations",
                ("lineItemCreativeAssociations", {"lineItemId": line_item_id, "creativeId": creative_id}),
            )
        except AdapterError as exc:
            if "RequiredSizeError" in exc.message:
                raise AdapterError(
                    f"creative {creative_id} is not a size line item {line_item_id} takes"
                ) from None
            raise


def _unique_name(name: str, external_id: str) -> str:
    """GAM wants line item names unique within their order."""
    return f"{name[: 250 - len(external_id)]} [{external_id}]"


def _replace(parent: ET.Element, name: str, value: Any) -> None:
    """Put a new value where the old one was: GAM reads a line item's fields in order."""
    old = parent.find(f"{{{NS}}}{name}")
    if old is None:
        raise AdapterError(f"the GAM line item has no {name} to change")
    inner = _inner(value) if isinstance(value, dict) else escape(str(value))
    index = list(parent).index(old)
    parent.remove(old)
    parent.insert(index, ET.fromstring(f'<{name} xmlns="{NS}">{inner}</{name}>'))


def _inner(value: dict[str, Any]) -> str:
    return "".join(xml(k, v) for k, v in value.items() if k != "xsi:type")
