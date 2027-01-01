"""The store's object model.

Field names and shapes follow OpenProposal 1.0; section numbers
are that document's. Records and input in the earlier draft's shapes are upgraded on the way in
(upgrade.py). Fields the spec does not define are seller-side only and never leave the store:
`template_id`, `inventory_refs`, `execution_connection`, `capacity_units`, `approval_required`, and
`pricing[].min_rate` (the floor the gateway enforces) unless the publisher opts in to sharing it.
"""

from __future__ import annotations

import secrets
from datetime import UTC, date, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    ValidationError,
    model_validator,
)

from . import upgrade
from .passport import Level, Passport


def now() -> datetime:
    return datetime.now(UTC)


def new_id(prefix: str) -> str:
    """An opaque id. Issued proposal ids carry nothing about the template they came from."""
    return f"{prefix}_{secrets.token_hex(8)}"


def money(value: float) -> float:
    """Round a currency amount to cents, half away from zero."""
    return float(f"{value + (1e-9 if value >= 0 else -1e-9):.2f}")


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# --- Shared field shapes (spec §3) -----------------------------------------


Channel = Literal["display", "video", "ctv", "audio", "native", "ooh", "service", "linear_tv", "print"]
CHANNELS: tuple[str, ...] = Channel.__args__  # type: ignore[attr-defined]
CostMethod = Literal[
    "CPM",
    "vCPM",
    "CPCV",
    "CPC",
    "CPA",
    "CPP",
    "FLAT",
    "per_period",
    "per_unit",
    "per_insertion",
    "per_mm",
    "per_thousand_copies",
]
Mechanism = Literal["direct_io", "programmatic_guaranteed", "preferred_deal", "private_auction"]
# §5.6.1: the delivery types each mechanism can carry. One promise per line item.
MECHANISM_DELIVERY: dict[str, tuple[str, ...]] = {
    "direct_io": ("guaranteed", "share_of_voice", "non_guaranteed"),
    "programmatic_guaranteed": ("guaranteed", "share_of_voice"),
    "preferred_deal": ("non_guaranteed",),
    "private_auction": ("non_guaranteed",),
}
FORMAT_REGISTRY = "2026.1"  # Appendix C

# Spec Appendix B. The order is the order the console and the wire list them in. The profile fields
# live under the channel's name on the line (`display.environments`); a buyer picks them by field name.
CORE_SELECTABLE = (
    "properties",
    "audiences",
    "formats",
    "measurement",
    "cancellation_policy",
    "exclusivity",
    "reporting",
    "transaction_mechanism",
)
PROFILE_SELECTABLE = ("environments", "activation_route", "break_position")
SELECTABLE_FIELDS = (*CORE_SELECTABLE, *PROFILE_SELECTABLE)
CORE_SETTABLE = ("geo", "daypart")
PROFILE_SETTABLE = ("device", "frequency_cap", "sov_share", "framecount")
SETTABLE_FIELDS = (*CORE_SETTABLE, *PROFILE_SETTABLE)
# Set by the store or the buyer on an issued line: accepted on input (the spec examples carry them)
# and recomputed.
DERIVED_LINE_FIELDS = ("status", "hold", "availability", "external_references", "assets")


class Delta(Model):
    """Price change for one option. `delta_pct` is in percent of the base rate (15 = +15%)."""

    delta_cpm: float | None = None
    delta_flat: float | None = None
    delta_pct: float | None = None


class AvailableFrom(Model):
    """Spec §2.2: the collection a selectable field's options come from, at a pinned version."""

    catalog: str = Field(
        pattern=r"^[^/@\s]+/[^/@\s]+$", description="namespace/collection, e.g. examplepub/audiences."
    )
    version: int = Field(ge=1)
    count: int | None = Field(default=None, ge=0, description="Entries in it. The store fills this in.")


class Selectable(BaseModel):
    """Spec §3.1: the buyer picks from `available` (and the collection in `available_from`);
    `included` is in the base rate.

    Extra keys are kept (`measurement.invoiced_on`, `properties.total_count`). A field that arrives
    without `available` or `available_from` is a bare value and stays seller-set. The buyer writes
    `selected`, its choice; absent, it is what is `included`.
    """

    model_config = ConfigDict(extra="allow")
    available_from: AvailableFrom | None = None
    available: list[Any] = Field(default_factory=list)
    included: list[str] = Field(default_factory=list)
    selected: list[str] | None = Field(
        default=None, description="The buyer's choice. Dropped from a template; absent means included[]."
    )
    pricing: dict[str, Delta] = Field(default_factory=dict)
    max_select: int | None = Field(default=None, ge=1)

    @property
    def chosen(self) -> list[str]:
        return self.included if self.selected is None else self.selected

    def picking(self, ids: list[str]) -> Selectable:
        """This field with the buyer's choice written in. Choosing just what is included writes nothing."""
        ids = list(dict.fromkeys(ids))
        return self.model_copy(update={"selected": None if set(ids) == set(self.included) else ids})

    @model_validator(mode="before")
    @classmethod
    def _has_options(cls, data: Any) -> Any:
        if isinstance(data, dict) and "available" not in data and not data.get("available_from"):
            raise ValueError("a selectable field has available or available_from")
        return data


class Settable(BaseModel):
    """Spec §3.2: the seller's bounds in `allowed`, as a list or as a range with `min`/`max`."""

    model_config = ConfigDict(extra="allow")
    allowed: Any
    default: Any = None


class Interval(Model):
    """Spec §2.4: includes its start, excludes its end."""

    start: datetime | None = None
    end: datetime | None = None

    @model_validator(mode="after")
    def _order(self) -> Interval:
        if self.start and self.end and self.end <= self.start:
            raise ValueError("end must be after start")
        return self


class Party(Model):
    """Spec §2.4. `domain` identifies the company; a store saved before 1.0 may not have one yet."""

    domain: str | None = None
    legal_name: str
    registry_id: str | None = None


class TaxonomyRef(Model):
    """Spec §2.4: a category in a named taxonomy."""

    taxonomy: str = Field(min_length=1)
    version: str = Field(min_length=1)
    id: str = Field(min_length=1)


class Pricing(Model):
    """Spec §5.5.1 PriceEntry. The entries are alternatives; the first is the default."""

    pricing_id: str = Field(default="", description="Unique within the line item. Default: the cost method.")
    cost_method: CostMethod = "CPM"
    gross_rate: float = Field(ge=0, description="Before agency commission. 0 for a bonus add-on.")
    currency: str = "USD"
    agency_commission: float | None = Field(default=None, ge=0, lt=1)
    agreed_rate: float | None = None  # derived
    min_rate: float | None = Field(
        default=None, ge=0, description="The floor. Seller-side unless the store shares it (§5.5.1)."
    )
    price_valid_until: datetime | None = None
    cost_parameters: dict[str, Any] | None = None

    @model_validator(mode="after")
    def _id(self) -> Pricing:
        if not self.pricing_id:
            self.pricing_id = self.cost_method.lower()
        return self

    @property
    def net_rate(self) -> float | None:
        if self.agency_commission is None:
            return None
        return money(self.gross_rate * (1 - self.agency_commission))


class Bound(Model):
    """Spec §5.5.2 Bound: the envelope a commitment must fit."""

    unit: str = Field(description="`spend`, or a cost method's unit such as impressions.")
    min: float | None = None
    max: float | None = None
    step: float | None = Field(default=None, gt=0)
    per: Literal["flight", "week", "insertion"] = "flight"
    pricing_id: str | None = None


class CommitmentTerms(Model):
    """The seller's part of `commitment` (§5.5.2). The buyer's part is on the booking."""

    bounds: list[Bound] = Field(default_factory=list)


class Flight(Model):
    """Spec §5.5.3: when the line can run. Not the offer window."""

    allowed: Interval


_TIME = r"T(\d+H(\d+M)?|\d+M)"
DURATION = rf"^P((\d+W|(\d+W)?\d+D)({_TIME})?|{_TIME})$"  # P7D, P2W, PT48H, P1DT12H


class HoldTerms(Model):
    """Spec §5.5.4. The seller declares whether and how long; the store runs the hold."""

    available: bool
    duration: str | None = Field(default=None, pattern=DURATION)
    extendable: bool | None = None
    max_total: str | None = Field(default=None, pattern=DURATION)
    renewal_right: bool | None = None


class Metric(Model):
    """Spec §5.5.5: a level the seller promises."""

    metric: str
    level: float
    direction: Literal["at_least", "at_most"] = "at_least"
    audience: str | None = None
    measurement: str | None = Field(default=None, description="The measurement option that settles it.")
    pricing_id: str | None = None


class Makegood(Model):
    window: str = Field(pattern=DURATION)
    type: Literal["same_unit", "comparable_unit", "added_time"]


class Guarantee(Model):
    """Spec §5.5.5: the seller's promise, and what the buyer gets if it is missed."""

    delivery_type: Literal["guaranteed", "share_of_voice", "non_guaranteed"]
    metrics: list[Metric] = Field(default_factory=list)
    evaluation_period: Literal["flight", "invoice_period"] | None = None
    makegood: Makegood | None = None


class FormatSpec(Model):
    """Spec §5.4.2: seller limits stricter than the format's registry entry."""

    format: str
    registry_version: str = FORMAT_REGISTRY
    tighten: dict[str, Any] = Field(default_factory=dict)


class Due(Model):
    before: Literal["flight_start", "first_air", "issue_date", "posting_date"]
    by: str = Field(pattern=DURATION)
    business_days: bool | None = None


class AdPolicy(Model):
    """Spec §5.2.1: the outlet's standing rules on what ads may run there."""

    prohibited_categories: list[TaxonomyRef] = Field(default_factory=list)
    prohibited_advertisers: list[str] = Field(default_factory=list)
    except_advertisers: list[str] = Field(default_factory=list)
    prohibited_attributes: list[int] = Field(default_factory=list)
    requires: list[str] = Field(default_factory=list)
    units: list[str] = Field(default_factory=list)
    notes: str | None = None


class Review(Model):
    sla: str = Field(pattern=DURATION)
    revisions_allowed: int | None = None
    standards: str | None = None
    rules: AdPolicy | None = None


class CreativeDelivery(Model):
    """Spec §5.4.3: how and when creative reaches the seller. `due` is requestable."""

    method: Literal["tag", "upload", "platform", "traffic", "print_file", "physical"]
    destination: str | None = None
    secure_required: bool | None = None
    due: datetime | Due | None = None
    review: Review | None = None


class ContentScope(Model):
    """Spec §5.2.2: the content the ads may run in, when narrower than the property."""

    genres: list[TaxonomyRef] = Field(default_factory=list)
    rating_ceiling: dict[str, str] | None = None
    excludes: list[TaxonomyRef] = Field(default_factory=list)
    sections: list[str] = Field(default_factory=list)


class Preemption(Model):
    """Spec §5.5.9."""

    reasons: list[Literal["exclusivity", "higher_rate", "programming"]] = Field(min_length=1)
    notice_duration: str | None = Field(default=None, pattern=DURATION)


class Billing(Model):
    """Spec §5.6.4. Absent: the seller invoices by month, never above the commitment."""

    invoicing_party: Party | None = None
    invoice_period: Literal["month", "broadcast_month", "cycle"] = "month"
    over_delivery: Literal["not_billable", "billable"] = "not_billable"


class ServiceTerms(Model):
    """Spec §5.1.2: what a `service` line delivers."""

    type: Literal[
        "brand_lift",
        "sales_lift",
        "footfall",
        "attention",
        "audience_insights",
        "creative_testing",
        "creative_build",
        "custom_unit",
        "print_production",
        "installation",
        "other",
    ]
    provider: dict[str, str] = Field(description="{domain, name}: a third party or the seller.")
    methodology_ref: str | None = None
    deliverable: Literal["report", "dashboard", "data_feed"]
    delivered_by: str = Field(
        description="A date-time, or a duration after the flights it applies to have ended."
    )
    conditions: str | None = None
    applies_to: list[str] = Field(min_length=1)


class MetricLimit(Model):
    best: float = Field(description="The best level the seller will commit to.")


class RequestableLimits(Model):
    """Seller-side only: how far the seller will go on `requestable` fields (spec §3).

    A buyer may ask outside the declared value; asks inside these limits are agreed by
    rule, asks beyond them are countered at the limit. A field with no limit stays put.
    """

    committed_metrics: dict[str, MetricLimit] = Field(default_factory=dict)
    materials_due_latest: date | None = None


SelectableOrValue = Selectable | list[Any] | dict[str, Any] | str
SettableOrValue = Settable | list[Any] | dict[str, Any] | str | int | float


class Profile(BaseModel):
    """Spec §5.7: the keys a channel adds to the line item, under the channel's name.

    The shared keys (§5.7.1) are typed here; each channel's own (`placement`, `slots_per_loop`) are
    kept as written, and `check_line_items` checks the ones 1.0 requires."""

    model_config = ConfigDict(extra="allow")
    environments: SelectableOrValue | None = None
    device: SettableOrValue | None = None
    frequency_cap: Settable | None = None
    addressable_scale: int | None = None
    activation_route: SelectableOrValue | None = None
    buyer_supplied: dict[str, Any] | None = None
    third_party_tags: dict[str, Any] | None = None
    serving_mode: Literal["client_side", "ssai", "dai", "embedded", "scheduled"] | None = None
    break_position: SelectableOrValue | None = None
    placement: dict[str, Any] | None = None

    def get(self, key: str) -> Any:
        return getattr(self, key, None)


# Spec §5.1.1: the media a channel defines. A line item in one of these channels names its medium.
MEDIA: dict[str, tuple[str, ...]] = {
    "audio": ("streaming", "podcast", "broadcast"),
    "ooh": ("static", "digital", "both"),
    "linear_tv": ("traditional", "addressable"),
    "print": ("newspaper", "magazine"),
}
# Spec §5.2.1: the property id types each channel's properties must carry at least one of.
PROPERTY_ID_TYPES: dict[str, tuple[str, ...]] = {
    "display": ("domain", "app"),
    "video": ("domain", "app"),
    "native": ("domain", "app"),
    "ctv": ("domain", "app"),
    "linear_tv": ("network", "call_sign"),
    "ooh": ("frame", "venue"),
    "print": ("publication",),
}


class PropertyId(Model):
    """Spec §5.2.1 PropertyId: a typed identifier for an outlet."""

    type: Literal["domain", "app", "network", "call_sign", "frame", "venue", "publication"]
    value: str = Field(min_length=1)
    registry: str | None = Field(default=None, description="Who issued it, such as geopath for a venue.")
    store: str | None = Field(default=None, description="The app store, with type app only.")

    @model_validator(mode="after")
    def _store_with_app(self) -> PropertyId:
        if self.store is not None and self.type != "app":
            raise ValueError("store goes with an app id only")
        return self


class Property(Model):
    """Spec §5.2.1: an outlet (site, app, network, station, publication, show, venue or creator channel).
    One shape on every channel; what is sold on it is on the line item."""

    id: str = Field(min_length=1, description="Seller-assigned, unique within the line item.")
    name: str = Field(min_length=1)
    seller_relationship: Literal["owner", "direct", "reseller"]
    child_audience: Literal["general", "mixed", "directed"]
    ids: list[PropertyId] = Field(min_length=1)
    content_languages: list[str] = Field(default_factory=list, description="BCP 47 language tags.")
    content_categories: list[str | TaxonomyRef] = Field(
        default_factory=list, description="A string is an IAB Content Taxonomy id."
    )
    location: dict[str, Any] | None = Field(default=None, description="AdCOM Geo, for an outlet in a place.")
    units: int | None = Field(default=None, ge=1, description="Faces, screens or frames, when sold as a set.")
    ad_policy: AdPolicy | None = None
    source: AvailableFrom | None = Field(
        default=None, description="The collection it was picked from (§2.2)."
    )


class AudienceOption(BaseModel):
    """Spec §5.3.1 Audience."""

    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1)
    name: str = Field(min_length=1)
    taxonomy_ref: TaxonomyRef | None = None
    provenance: str | None = None


class ReportingOption(Model):
    """Spec §5.6.2."""

    id: str
    report_type: Literal[
        "log_level", "aggregate", "close_out", "as_run", "proof_of_performance", "proof_of_publication"
    ]
    cadence: str | None = None
    delivery_method: Literal["api", "s3"] | None = None
    provided_metrics: list[str] = Field(default_factory=list)
    latency: str | None = None
    source: str | None = None
    evidence: list[str] = Field(default_factory=list)


class MeasurementOption(Model):
    """Spec §5.5.6."""

    id: str
    measured_by: str
    qualifier: str | None = None
    final_after: str | None = None
    discrepancy_threshold: float | None = None


class CancellationOption(Model):
    """Spec §5.5.7."""

    id: str
    notice_duration: str
    max_share: float = Field(ge=0, le=1)
    fees: list[dict[str, Any]] = Field(default_factory=list)
    notice_reference: Literal["flight", "period_start"] | None = None
    dated_shares: list[dict[str, Any]] = Field(default_factory=list)


class ExclusivityOption(Model):
    """Spec §5.5.8."""

    id: str
    scope: Literal["category", "sole"]
    categories: list[TaxonomyRef] = Field(default_factory=list)
    competitors: list[str] = Field(default_factory=list)
    separation: Literal["inventory", "page", "pod", "stream", "episode", "loop", "location", "paid_zone"]
    window: Interval | None = None


# The shape each selectable field's inline options take. Formats and mechanisms are plain ids.
OPTION_SHAPES: dict[str, type[BaseModel]] = {
    "properties": Property,
    "audiences": AudienceOption,
    "reporting": ReportingOption,
    "measurement": MeasurementOption,
    "cancellation_policy": CancellationOption,
    "exclusivity": ExclusivityOption,
}


def fixed_terms(value: Any) -> list[ExclusivityOption]:
    """Exclusivity a seller sets with no choice (§3.1): one term or a list of them."""
    return [ExclusivityOption.model_validate(o) for o in (value if isinstance(value, list) else [value])]


def check_line_items(lines: list[LineItem]) -> list[str]:
    """What 1.0 requires of a line item, checked when a seller writes a template. Records saved
    before 1.0 still load; they are checked again only when revised."""
    ids = {li.line_item_id for li in lines}
    problems: list[str] = []
    for li in lines:
        found = [*_medium_problems(li), *_option_problems(li), *_term_problems(li)]
        found += _service_problems(li, ids) if li.channel == "service" else _profile_problems(li)
        problems += [f"{li.line_item_id}: {p}" for p in found]
    return problems


def _medium_problems(li: LineItem) -> list[str]:
    media = MEDIA.get(li.channel)
    if media and li.medium is None:
        return [f"{li.channel} lines name their medium, one of {', '.join(media)}"]
    if li.medium is not None and (not media or li.medium not in media):
        allowed = f"one of {', '.join(media)}" if media else f"none on {li.channel}"
        return [f"medium {li.medium!r} is not allowed; {allowed}"]
    return []


def _option_problems(li: LineItem) -> list[str]:
    """§3.1 and each option's own shape."""
    problems: list[str] = []
    if li.properties is not None and li.selectable("properties") is None:
        problems.append("properties is a selectable list of Property (§5.2.1)")
    if li.exclusivity and li.selectable("exclusivity") is None:
        try:
            fixed_terms(li.exclusivity)
        except ValidationError as exc:
            problems += [f"exclusivity: {e['msg']}" for e in exc.errors()]
    for key in SELECTABLE_FIELDS:
        sel = li.selectable(key)
        if sel is None:
            continue
        seen: set[str] = set()
        shape = OPTION_SHAPES.get(key)
        for i, raw in enumerate(sel.available):
            where = f"{key}.available[{i}]"
            option: Any = raw
            if shape is not None:
                try:
                    option = shape.model_validate(raw)
                except ValidationError as exc:
                    problems += [
                        ".".join([where, *(str(p) for p in e["loc"])]) + f": {e['msg']}" for e in exc.errors()
                    ]
                    continue
            oid = str(getattr(option, "id", None) or (raw.get("id") if isinstance(raw, dict) else raw))
            if oid in seen:
                problems.append(f"{where}: id {oid!r} is used twice on this line")
            seen.add(oid)
            if isinstance(option, Property):
                problems += [f"{where}: {p}" for p in _outlet_problems(li, option)]
        if sel.available_from is None:
            unknown = [x for x in [*sel.included, *sel.pricing] if x not in seen]
            if unknown and shape is None:
                problems.append(f"{key} names {', '.join(dict.fromkeys(unknown))}, not in available")
    return problems


def _outlet_problems(li: LineItem, prop: Property) -> list[str]:
    problems = []
    wanted = PROPERTY_ID_TYPES.get(li.channel)
    if li.channel == "audio" and li.medium == "streaming":
        wanted = ("domain", "app")
    if wanted and not any(x.type in wanted for x in prop.ids):
        problems.append(f"{li.channel} properties carry a {' or '.join(wanted)} id")
    if li.channel == "ooh":
        venue = [
            c for c in prop.content_categories if isinstance(c, TaxonomyRef) and c.taxonomy == "dooh-venue"
        ]
        if len(prop.content_categories) != 1 or not venue:
            problems.append("ooh properties carry exactly one dooh-venue content category (§5.7.6)")
    return problems


def _term_problems(li: LineItem) -> list[str]:
    problems = []
    delivery = li.guarantee.delivery_type if li.guarantee else "guaranteed"
    mechanism = li.selectable("transaction_mechanism")
    for m in mechanism.available if mechanism else []:
        allowed = MECHANISM_DELIVERY.get(m)
        if allowed is None:
            problems.append(f"{m!r} is not a transaction mechanism; one of {', '.join(MECHANISM_DELIVERY)}")
        elif delivery not in allowed:
            problems.append(
                f"{m} cannot carry delivery_type {delivery}; sell the same inventory as two lines (§5.6.1)"
            )
    prices = {p.pricing_id for p in li.pricing}
    for b in li.commitment.bounds if li.commitment else []:
        if b.pricing_id and b.pricing_id not in prices:
            problems.append(f"commitment bound names price {b.pricing_id!r}, not on this line")
        if b.min is not None and b.max is not None and b.max < b.min:
            problems.append(f"commitment bound on {b.unit} has a max below its min")
    measured = li.selectable("measurement")
    options = {o.get("id") for o in measured.available if isinstance(o, dict)} if measured else set()
    invoiced = (measured.model_extra or {}).get("invoiced_on") if measured else None
    if measured and invoiced not in options:
        problems.append("measurement.invoiced_on names the option whose count is invoiced (§5.5.6)")
    for m in li.guarantee.metrics if li.guarantee else []:
        if m.measurement and m.measurement not in options:
            problems.append(f"guarantee metric {m.metric} names measurement {m.measurement!r}, not an option")
    if li.hold_terms and li.hold_terms.available and not li.hold_terms.duration:
        problems.append("hold_terms.duration is required when holds are available (§5.5.4)")
    if li.channel != "service" and li.geo is not None:
        for e in (li.geo.allowed if isinstance(li.geo, Settable) else None) or []:
            if not isinstance(e, dict) or e.get("type") not in GEO_TYPES or not e.get("values"):
                problems.append(f"geo.allowed takes {{type, values}} with type one of {', '.join(GEO_TYPES)}")
                break
    return problems


GEO_TYPES = ("country", "region", "metro", "postal", "point_radius")


def _profile_problems(li: LineItem) -> list[str]:
    """§5.7: what each channel's profile requires and rules out."""
    profile = li.profile
    get = profile.get if profile else (lambda key: None)
    place = get("placement") or {}
    problems = []

    def not_used(keys: tuple[str, ...], where: str) -> None:
        used = [k for k in keys if get(k) is not None]
        if used:
            problems.append(f"{', '.join(used)} not used on {where} (§5.7)")

    others = [c for c in CHANNELS if c != li.channel and getattr(li, c, None) is not None]
    if others:
        problems.append(f"a {li.channel} line does not carry {', '.join(others)} keys")
    if li.channel == "video" and place.get("plcmt") is None:
        problems.append("video.placement.plcmt is required: the AdCOM video placement subtype (§5.7.3)")
    if li.channel == "audio":
        if place.get("feed") is None:
            problems.append("audio.placement.feed is required: the AdCOM feed type (§5.7.5)")
        if li.medium == "podcast":
            if get("episodes") not in ("new", "catalog", "all"):
                problems.append("audio.episodes is required on podcast: new, catalog or all (§5.7.5)")
            if li.daypart is not None:
                problems.append("daypart is not used on podcast audio (§5.3.3)")
        if li.medium != "streaming":
            not_used(("environments", "device", "frequency_cap"), f"{li.medium} audio")
    if li.channel == "ooh":
        not_used(("environments", "device", "frequency_cap", "addressable_scale"), "ooh")
        if li.medium in ("digital", "both") and get("delivery_counting") is None:
            problems.append("ooh.delivery_counting is required on digital screens (§5.7.6)")
        if get("sov_share") is not None and get("sov_basis") is None:
            problems.append("ooh.sov_basis is required with ooh.sov_share (§5.7.6)")
    return problems


def _service_problems(li: LineItem, line_ids: set[str]) -> list[str]:
    """§5.1.2: a service has terms and what it applies to, and none of the media fields."""
    if li.service is None:
        return ["service is required on a service line (§5.1.2)"]
    problems = []
    media = [
        k
        for k in (
            "properties",
            "content_scope",
            "audiences",
            "geo",
            "daypart",
            "formats",
            "creative_delivery",
        )
        if getattr(li, k) is not None
    ]
    if media or li.specs:
        problems.append(f"a service line carries no {', '.join(media or ['specs'])} (§5.1.2)")
    unknown = [x for x in li.service.applies_to if x not in line_ids]
    if unknown:
        problems.append(f"service.applies_to names {', '.join(unknown)}, not in this proposal")
    return problems


class LineItem(Model):
    """Spec §5: one self-contained buyable unit in exactly one channel."""

    # 5.1 identity
    line_item_id: str
    name: str = ""
    channel: Channel
    medium: str | None = Field(default=None, description="Required where the channel defines media (§5.1.1).")
    service: ServiceTerms | None = None
    # 5.2 inventory
    properties: SelectableOrValue | None = None
    content_scope: ContentScope | None = None
    # 5.3 targeting
    audiences: SelectableOrValue | None = None
    geo: SettableOrValue | None = None
    daypart: SettableOrValue | None = None
    # 5.4 creative
    formats: SelectableOrValue | None = None
    specs: list[FormatSpec] = Field(default_factory=list)
    creative_delivery: CreativeDelivery | None = None
    # 5.5 terms
    pricing: list[Pricing] = Field(min_length=1)
    commitment: CommitmentTerms | None = None
    flight: Flight | None = None
    hold_terms: HoldTerms | None = None
    guarantee: Guarantee | None = None
    measurement: Selectable | None = None
    cancellation_policy: SelectableOrValue | None = None
    exclusivity: SelectableOrValue | None = None
    preemption: Preemption | None = None
    # 5.6 handoff
    transaction_mechanism: Selectable | None = Field(default=None, description="Absent: direct_io.")
    reporting: SelectableOrValue | None = None
    billing: Billing | None = None
    # 5.7 channel profiles
    display: Profile | None = None
    video: Profile | None = None
    ctv: Profile | None = None
    audio: Profile | None = None
    native: Profile | None = None
    ooh: Profile | None = None
    linear_tv: Profile | None = None
    print: Profile | None = None
    # What the spec leaves to extensions.
    ext: dict[str, Any] = Field(default_factory=dict)
    # Seller-side only.
    inventory_refs: list[str] = Field(default_factory=list)
    # The ad server connection this line books in. None: the connection that books its channel.
    execution_connection: str | None = None
    capacity_units: int | None = None
    # Seller-only: the line item whose stock this one sells from, when two sell the same ad-server
    # inventory, such as a duplicate or a promoted custom proposal.
    capacity_pool: str | None = None
    requestable_limits: RequestableLimits | None = None

    @model_validator(mode="before")
    @classmethod
    def _shape(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        data = upgrade.line(data)
        if not data.get("name"):
            data["name"] = data.get("line_item_id", "")
        return data

    @model_validator(mode="after")
    def _check(self) -> LineItem:
        ids = [p.pricing_id for p in self.pricing]
        if len(ids) != len(set(ids)):
            raise ValueError(f"{self.line_item_id}: pricing[] has the same pricing_id or cost_method twice")
        return self

    def run_dates(self) -> tuple[date | None, date | None]:
        """§5.5.3: the first and last day it can run, in the seller's own offset. None: any date."""
        allowed = self.flight.allowed if self.flight else None
        if allowed is None:
            return None, None
        last = (allowed.end - timedelta(microseconds=1)).date() if allowed.end else None
        return allowed.start.date() if allowed.start else None, last

    def runs(self, start: date, end: date) -> bool:
        first, last = self.run_dates()
        return not ((first and start < first) or (last and end > last))

    def price(self, key: str | None = None) -> Pricing:
        """The pricing[] entry with this pricing_id or cost method; the first entry is the default."""
        if key is None:
            return self.pricing[0]
        for p in self.pricing:
            if key in (p.pricing_id, p.cost_method):
                return p
        from .errors import Invalid

        raise Invalid(f"{self.line_item_id} is not priced by {key}")

    @property
    def profile(self) -> Profile | None:
        """The channel's own keys (§5.7). None on a service line, or when it sets none."""
        return None if self.channel == "service" else getattr(self, self.channel)

    def get(self, field: str) -> Any:
        """A field by name, on the line or in its channel profile."""
        if field in (*PROFILE_SELECTABLE, *PROFILE_SETTABLE):
            return self.profile.get(field) if self.profile else None
        return getattr(self, field, None)

    def selectable(self, field: str) -> Selectable | None:
        value = self.get(field)
        return value if isinstance(value, Selectable) else None

    def with_field(self, field: str, value: Any) -> LineItem:
        """A copy with one field replaced, wherever it lives."""
        if field in (*PROFILE_SELECTABLE, *PROFILE_SETTABLE):
            profile = (self.profile or Profile()).model_copy(update={field: value})
            return self.model_copy(update={self.channel: profile})
        return self.model_copy(update={field: value})

    @property
    def spend_bound(self) -> Bound | None:
        """What a commitment in money must fit, when the seller set one."""
        bounds = self.commitment.bounds if self.commitment else []
        return next((b for b in bounds if b.unit == "spend" and b.per == "flight"), None)

    @property
    def addressable_scale(self) -> int | None:
        return self.profile.addressable_scale if self.profile else None

    @property
    def prohibited_categories(self) -> set[str]:
        """Ad Product Taxonomy ids no property on this line takes (§5.2.1 ad_policy)."""
        sel = self.selectable("properties")
        found: list[set[str]] = []
        for p in sel.available if sel else []:
            policy = (p.get("ad_policy") or {}) if isinstance(p, dict) else {}
            found.append({c["id"] for c in policy.get("prohibited_categories", []) if "id" in c})
        return set.intersection(*found) if found else set()


# --- Templates and issued proposals ----------------------------------------


def seller_declared(line: Any) -> Any:
    """Keep what a seller declares on a template line; drop what is derived or written by the buyer.

    The spec's examples are fully worked records, so they carry `status`, `selected`, `value`,
    `commitment.amount` and the like. A template takes them as input and drops those.
    """
    if not isinstance(line, dict):
        return line
    data = {k: v for k, v in upgrade.line(line).items() if k not in DERIVED_LINE_FIELDS}
    if isinstance(data.get("pricing"), list):
        data["pricing"] = [{k: v for k, v in p.items() if k != "agreed_rate"} for p in data["pricing"]]
    places = [data, data.get(data.get("channel"))]
    for place in places:
        if not isinstance(place, dict):
            continue
        for key, value in list(place.items()):
            if isinstance(value, dict) and (upgrade.selectable(value) or "allowed" in value):
                buyers = ("selected", "value", "groups", "excluded")
                place[key] = {k: v for k, v in value.items() if k not in buyers}
        if isinstance(place.get("buyer_supplied"), dict):  # the buyer's data arrives after commitment
            kept = {k: v for k, v in place["buyer_supplied"].items() if k not in BUYER_DATA}
            place["buyer_supplied"] = kept
    return data


BUYER_DATA = ("segments", "suppression_list")


class Money(Model):
    amount: float = Field(gt=0)
    currency: str = "USD"


class Amount(Model):
    """Exactly one of spend, units or lines (spec §4.1.7 `minimum`)."""

    spend: Money | None = None
    units: int | None = Field(default=None, gt=0)
    lines: int | None = Field(default=None, gt=0, description="Line items committed, at least.")

    @model_validator(mode="before")
    @classmethod
    def _bare_spend(cls, data: Any) -> Any:
        if isinstance(data, dict) and isinstance(data.get("spend"), (int, float)):  # before 1.0
            data = {**data, "spend": {"amount": data["spend"]}}
        return data

    @model_validator(mode="after")
    def _exactly_one(self) -> Amount:
        if sum(v is not None for v in self._values()) != 1:
            raise ValueError(f"give exactly one of {', '.join(self._keys())}")
        return self

    def _keys(self) -> list[str]:
        return ["spend", "units", "lines"]

    def _values(self) -> list[Any]:
        return [getattr(self, k) for k in self._keys()]


class Threshold(Amount):
    """What a commitment must reach for an unlock (spec §4.1.7): spend, units, lines, or all."""

    all: Literal[True] | None = Field(default=None, description="Every line the unlock counts.")

    def _keys(self) -> list[str]:
        return ["spend", "units", "lines", "all"]


class Unlock(Model):
    """Spec §4.1.7 Unlock: what reaching a threshold within one commitment makes available."""

    id: str = Field(min_length=1)
    threshold: Threshold
    applies_to: list[str] = Field(
        default_factory=list, description="The line items the threshold counts. Default: every core line."
    )
    add_ons: list[str] = Field(default_factory=list, description="Line items this unlock makes available.")
    price_entries: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _names_something(self) -> Unlock:
        if not self.add_ons and not self.price_entries:
            raise ValueError(f"unlock {self.id} must name add_ons or price_entries")
        return self


class SoldAs(Model):
    """Spec §4.1.7 `sold_as` (1.0 draft): how the line items are bought together.

    whole: a commitment includes every core line. separately: core lines may be committed one by one.
    A line named in any unlock's `add_ons` is an add-on; every other line is core."""

    mode: Literal["whole", "separately"] = "whole"
    minimum: Amount | None = Field(default=None, description="Floor for any commitment.")
    price: dict[str, Any] | None = Field(
        default=None, description="One price for the whole bundle (whole only)."
    )
    unlocks: list[Unlock] = Field(default_factory=list)

    @model_validator(mode="after")
    def _shape(self) -> SoldAs:
        if self.price is not None and self.mode != "whole":
            raise ValueError("sold_as.price is for mode whole only")
        ids = [u.id for u in self.unlocks]
        if len(ids) != len(set(ids)):
            raise ValueError("unlock ids must be unique within the proposal")
        return self

    def add_ons(self) -> set[str]:
        return {lid for u in self.unlocks for lid in u.add_ons}

    def limited_to(self, line_ids: set[str]) -> SoldAs:
        """The same terms over fewer lines (a promotion that keeps some lines); unlocks left empty go."""
        unlocks = [
            u.model_copy(
                update={
                    "applies_to": [x for x in u.applies_to if x in line_ids],
                    "add_ons": [x for x in u.add_ons if x in line_ids],
                }
            )
            for u in self.unlocks
        ]
        return self.model_copy(update={"unlocks": [u for u in unlocks if u.add_ons or u.price_entries]})


class CaseStudy(Model):
    """Spec §4.2.1: evidence of past performance. Advisory, not part of what is agreed."""

    id: str = Field(min_length=1)
    title: str = Field(min_length=1, max_length=120)
    category: TaxonomyRef
    content_categories: list[TaxonomyRef] = Field(default_factory=list)
    audiences: list[TaxonomyRef] = Field(default_factory=list)
    dts_label_ref: str | None = None
    advertiser: Party | None = None
    objective: Literal[
        "awareness", "consideration", "traffic", "conversions", "brand_lift", "sales_lift", "other"
    ]
    results: list[dict[str, Any]] = Field(min_length=1)
    period: Interval
    channels: list[str] = Field(min_length=1)
    summary: str | None = Field(default=None, max_length=2000)
    verification: dict[str, Any] = Field(description="{level, verifier?, method_ref?, attestation?}")
    line_item_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _verified(self) -> CaseStudy:
        level = self.verification.get("level")
        if level not in ("self_reported", "third_party_measured", "third_party_attested"):
            raise ValueError(
                "verification.level is self_reported, third_party_measured or third_party_attested"
            )
        if level != "self_reported" and not self.verification.get("verifier"):
            raise ValueError("verification.verifier names who measured or attested it")
        return self


SELLER_MEASURED = {
    "available": [{"id": "seller", "measured_by": "seller"}],
    "included": ["seller"],
    "invoiced_on": "seller",
}


PriceAccess = Literal["open", "unlock", "ask"]


class TemplateInput(Model):
    name: str = Field(max_length=120)
    description: str = Field(
        max_length=10_000,
        description="The pitch a buying agent reads. Markdown: headings, lists, bold, tables.",
    )
    line_items: list[LineItem] = Field(min_length=1)
    sold_as: SoldAs = Field(default_factory=SoldAs)
    offer_window: Interval = Field(description="When the offer can be accepted. Not the flight (§4.1.6).")
    case_studies: list[CaseStudy] = Field(default_factory=list, max_length=10)
    approval_required: bool = False
    price_access: PriceAccess = Field(
        default="open",
        description="When a buyer sees the price. open: at once. unlock: when it gives its dates and budget. "
        "ask: when the seller says yes.",
    )

    @model_validator(mode="before")
    @classmethod
    def _seller_declared(cls, data: Any) -> Any:
        """Upgrades older input, and writes out the defaults 1.0 says must be explicit."""
        if not isinstance(data, dict):
            return data
        data = upgrade.description(upgrade.window(data))
        window = data.get("offer_window")
        lines = []
        for raw in data.get("line_items") or []:
            li = seller_declared(raw)
            if isinstance(li, dict) and cls is TemplateInput:
                if window and not li.get("flight"):
                    li["flight"] = {"allowed": window}
                if not li.get("measurement"):
                    li["measurement"] = SELLER_MEASURED
            lines.append(li)
        if isinstance(data.get("line_items"), list):
            data["line_items"] = lines
        return data

    @model_validator(mode="after")
    def _window(self) -> TemplateInput:
        if self.offer_window.start is None or self.offer_window.end is None:
            raise ValueError("offer_window needs a start and an end")
        ids = [li.line_item_id for li in self.line_items]
        if len(ids) != len(set(ids)):
            raise ValueError("line_item_id values must be unique within a template")
        check_sold_as(self.sold_as, set(ids))
        return self

    @property
    def valid_from(self) -> datetime:
        return self.offer_window.start  # type: ignore[return-value]

    @property
    def valid_until(self) -> datetime:
        return self.offer_window.end  # type: ignore[return-value]


def check_sold_as(sold_as: SoldAs, line_ids: set[str]) -> None:
    """The rules of spec §4.1.7 that a template can break on its own."""
    for u in sold_as.unlocks:
        unknown = sorted(set(u.applies_to + u.add_ons) - line_ids)
        if unknown:
            raise ValueError(f"unlock {u.id} names lines not in this template: {', '.join(unknown)}")
    if not line_ids - sold_as.add_ons():
        raise ValueError("a proposal needs at least one core line item; add-ons are bought with them")
    # Bundle prices and unlockable price entries need 1.0 pricing (`pricing_id`), which the store doesn't
    # have yet; refuse them rather than store terms the gateway would not apply.
    if sold_as.price is not None or any(u.price_entries for u in sold_as.unlocks):
        raise ValueError("sold_as.price and unlocks[].price_entries are not supported yet")


class Template(TemplateInput):
    template_id: str
    version: int = 1
    retired: bool = False
    source_proposal_id: str | None = None  # set when a custom proposal was promoted to this template
    request_id: str | None = None  # set when it was made to answer one request: never listed or sent on
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)

    @model_validator(mode="before")
    @classmethod
    def _saved_before_packages(cls, data: Any) -> Any:
        """Templates saved before sold_as let a buyer pick any lines, so they read as sold separately."""
        if isinstance(data, dict) and "sold_as" not in data:
            data = {**data, "sold_as": {"mode": "separately"}}
        return data


class Promotion(Model):
    """How to turn a custom proposal into a shelf template. Anything left out comes from the proposal."""

    name: str | None = None
    description: str | None = None
    line_item_ids: list[str] | None = None
    pricing: Literal["agreed", "shelf"] = Field(
        default="agreed",
        description="agreed: the negotiated rate becomes the list rate. shelf: keep the issued list rate.",
    )
    valid_from: datetime | None = None
    valid_until: datetime | None = None


class AudienceKind(StrEnum):
    BUYER = "buyer"
    ROUTE = "route"


class Audience(Model):
    kind: AudienceKind
    id: str


class IssueTo(Audience):
    """Who to issue a copy to, and for a buyer, which of its advertisers the copy is for."""

    advertiser: str | None = Field(
        default=None, description="One of the buyer's `advertisers`. Sent as issued_to.advertiser."
    )


class HistoryPath(Model):
    line_item_id: str
    pointer: str = Field(description="JSON Pointer within the line item.")


class HistoryEntry(Model):
    """Spec §4.1.8. Commitment and acceptance are in `assent[]` only."""

    version: int
    actor: Literal["buyer", "seller"]
    action: Literal["published", "requested", "granted", "countered", "declined", "withdrawn"]
    paths: list[HistoryPath] = Field(default_factory=list)
    at: datetime = Field(default_factory=now)
    reason_code: str | None = None
    message: str | None = None


class AssentEntry(Model):
    """Spec §4.1.5. A line is agreed when a commitment and an acceptance carry the same digest."""

    role: Literal["commitment", "acceptance", "withdrawal", "decline"]
    version: int
    line_item_ids: list[str]
    record_digest: str
    at: datetime


class Stage(StrEnum):
    """Where an issued proposal is in the store's lifecycle. Derived from events."""

    OPEN = "open"
    NEGOTIATING = "negotiating"
    APPROVAL = "approval"
    BOOKED = "booked"
    LIVE = "live"
    FAILED = "failed"
    CANCELLED = "cancelled"
    DECLINED = "declined"
    WITHDRAWN = "withdrawn"
    EXPIRED = "expired"


# Spec §4.1 status for each stage.
STATUS_FOR_STAGE: dict[Stage, str] = {
    Stage.OPEN: "published",
    Stage.NEGOTIATING: "under_review",
    Stage.APPROVAL: "under_review",
    Stage.BOOKED: "agreed",
    Stage.LIVE: "agreed",
    Stage.FAILED: "under_review",
    Stage.CANCELLED: "agreed",  # cancelling uses a right the agreement gives (§5.5.7)
    Stage.DECLINED: "withdrawn",
    Stage.WITHDRAWN: "withdrawn",
    Stage.EXPIRED: "expired",
}


class Proposal(Model):
    """One issued copy of a template, for exactly one buyer or route."""

    proposal_id: str
    template_id: str  # seller-side only
    audience: Audience  # seller-side only; the buyer reads issued_to
    issued_to: dict[str, Any] | None = (
        None  # §4.1.4, as it was when the proposal was issued. It never changes.
    )
    advertiser: str | None = None  # seller-side only: the buyer's advertiser issued_to names
    request_id: str | None = None  # seller-side only; the request records proposal_id for the buyer
    version: int = 1
    seller: Party
    name: str
    description: str
    offer_window: Interval
    case_studies: list[CaseStudy] = Field(default_factory=list)
    line_items: list[LineItem]
    # Copied from the template at issue. Proposals saved before sold_as read as separately.
    sold_as: SoldAs = Field(default_factory=lambda: SoldAs(mode="separately"))
    negotiation_history: list[HistoryEntry] = Field(default_factory=list)
    assent: list[AssentEntry] = Field(default_factory=list)  # derived: who agreed to what, and when
    withdrawn_lines: list[str] = Field(default_factory=list)  # lines the seller took off this copy
    stage: Stage = Stage.OPEN
    rounds: int = 0
    booking_id: str | None = None
    route_ref: str | None = None  # seller-side only
    via: str | None = None  # seller-side only: the route whose listing this buyer opened with its passport
    listed_as: dict[str, str] | None = None  # seller-side only: the route's price and buyers when listed
    promoted_to: list[str] = Field(default_factory=list)  # seller-side only: templates made from it
    # Seller-side only: what it was sent from, to tell whether that has changed since.
    template_version: int | None = None
    line_versions: dict[str, int] = Field(default_factory=dict)
    sent_rates: dict[str, float] = Field(default_factory=dict)  # no longer written; older records have it
    left_out: list[str] = Field(default_factory=list)  # template lines this copy was sent without
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)

    @model_validator(mode="before")
    @classmethod
    def _saved_before_1_0(cls, data: Any) -> Any:
        return upgrade.proposal(data) if isinstance(data, dict) else data

    @property
    def valid_from(self) -> datetime:
        return self.offer_window.start or self.created_at

    @property
    def valid_until(self) -> datetime:
        return self.offer_window.end or datetime.max.replace(tzinfo=UTC)

    @property
    def status(self) -> str:
        return STATUS_FOR_STAGE[self.stage]

    def line(self, line_item_id: str) -> LineItem:
        for li in self.line_items:
            if li.line_item_id == line_item_id:
                return li
        from .errors import NotFound

        raise NotFound(f"line item {line_item_id} is not on proposal {self.proposal_id}")


# --- Buyer decisions -------------------------------------------------------


class Commitment(Model):
    """Spec §5.6.1. One commitment per accept; `line_item_ids` picks a subset (spec §2)."""

    basis: Literal["spend", "units"] = "spend"
    amount: float = Field(gt=0)
    currency: str = "USD"
    flight_start: date
    flight_end: date
    idempotency_key: str = Field(min_length=8, max_length=200)
    version: int | None = Field(
        default=None,
        description="The proposal version the buyer read. The store requires it to accept, and "
        "refuses the commit as stale_version if it is no longer current (spec §4.1.2).",
    )
    record_digest: str | None = Field(
        default=None,
        description="The buyer's own digest of what it is committing to (spec §4.1.5). If given and it does "
        "not match the store's, the commit is refused as record_mismatch.",
    )
    line_item_ids: list[str] | None = None
    allocation: dict[str, float] | None = Field(
        default=None, description="Spend or units per line item. Defaults to an even split."
    )
    category: str | None = Field(
        default=None, description="Advertiser category, checked against market policy."
    )
    selections: dict[str, dict[str, list[str]]] = Field(
        default_factory=dict,
        description="Per line, the options picked for each selectable field (spec §3.1). Unset: included.",
    )
    settings: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description="Per line, values for settable fields within their bounds (spec §3.2). Unset: default.",
    )
    cost_methods: dict[str, str] = Field(
        default_factory=dict,
        description="Per line, the price to buy on: its pricing_id or cost method. Default: the first.",
    )

    @model_validator(mode="after")
    def _flight(self) -> Commitment:
        if self.flight_end < self.flight_start:
            raise ValueError("flight_end must not be before flight_start")
        return self


class QuoteRequest(Model):
    """Price a composition without committing (spec §3: it resolves without a round trip)."""

    line_item_ids: list[str] | None = None
    selections: dict[str, dict[str, list[str]]] = Field(default_factory=dict)
    settings: dict[str, dict[str, Any]] = Field(default_factory=dict)
    cost_methods: dict[str, str] = Field(default_factory=dict)
    basis: Literal["spend", "units"] = "spend"
    amount: float | None = Field(default=None, gt=0)
    allocation: dict[str, float] | None = None


class CounterAsk(Model):
    line_item_id: str
    gross_rate: float = Field(gt=0)
    cost_method: str | None = None


class MetricAsk(Model):
    """Ask for a committed metric beyond what the line declares (requestable, spec §5.5.5)."""

    line_item_id: str
    metric: str
    value: float


class MaterialsAsk(Model):
    """Ask for a later creative deadline (requestable, spec §5.4.3)."""

    line_item_id: str
    materials_due: date


class Counter(Model):
    asks: list[CounterAsk] = Field(default_factory=list)
    metrics: list[MetricAsk] = Field(default_factory=list)
    materials_due: list[MaterialsAsk] = Field(default_factory=list)
    note: str | None = None

    @model_validator(mode="after")
    def _something(self) -> Counter:
        if not (self.asks or self.metrics or self.materials_due):
            raise ValueError("ask for at least one rate, metric or materials date")
        return self


class Decline(Model):
    reason: str | None = None


# --- Bookings --------------------------------------------------------------


class BookingState(StrEnum):
    BOOKING = "booking"
    PENDING_APPROVAL = "pending_approval"
    BOOKED = "booked"
    FAILED = "failed"
    REJECTED = "rejected"
    CANCELLED = "cancelled"


class Asset(Model):
    """Spec §5.4 `assets[]`: creative the buyer delivers. The seller reviews each one."""

    asset_id: str
    format_ref: str
    url_or_tag: str
    submitted_at: datetime
    approval_status: Literal["pending", "approved", "rejected"] = "pending"
    review_note: str | None = None
    revision: int = 1  # a replaced asset is a new revision and is reviewed again
    late: bool = False  # submitted after creative_delivery.due
    trafficked_at: datetime | None = None
    ad_server_ref: str | None = None
    attributes: dict[str, Any] = Field(
        default_factory=dict, description="mime_type, width, height, duration_s..."
    )
    spec_checked: bool = False


class Segment(BaseModel):
    """A buyer audience segment (spec §5.3 `buyer_supplied.segments[]`)."""

    model_config = ConfigDict(extra="allow")
    id: str = Field(min_length=1)
    name: str | None = None
    size: int | None = None


class AssetIn(Model):
    asset_id: str | None = Field(
        default=None, description="Reuse an id to replace a pending or rejected asset."
    )
    format_ref: str
    url_or_tag: str | None = Field(
        default=None, min_length=1, description="Leave out to reuse an asset you sent this seller before."
    )
    mime_type: str | None = None
    width: int | None = None
    height: int | None = None
    duration_s: float | None = None
    file_size_kb: float | None = None
    vast_version: str | None = None
    landing_domain: str | None = None
    category: str | None = None

    def attributes(self) -> dict[str, Any]:
        return self.model_dump(exclude={"asset_id", "format_ref", "url_or_tag"}, exclude_none=True)


class SupplyLine(Model):
    assets: list[AssetIn] = Field(default_factory=list)
    segments: list[Segment] | None = None
    suppression_list: dict[str, Any] | None = None


class SupplyRequest(Model):
    """What a buyer supplies after accepting: creative and first-party audience data, per line."""

    lines: dict[str, SupplyLine] = Field(min_length=1)


class BookedLine(Model):
    line_item_id: str
    amount: float
    units: int
    agreed_rate: float
    cost_method: str = "CPM"
    pricing_id: str | None = None
    fees: float = 0.0
    bonus_units: int = Field(default=0, description="Units among `units` given at no charge (a makegood).")
    selections: dict[str, list[str]] = Field(default_factory=dict)
    settings: dict[str, Any] = Field(default_factory=dict)
    addressable_scale: int | None = None
    deal_id: str = ""  # empty on a service line: no ad server or route carries it
    external_references: list[dict[str, str]] = Field(default_factory=list)
    connection_id: str | None = Field(default=None, description="The ad server connection that booked it.")
    booked_in: str | None = Field(default=None, description="That system's name when it was booked.")
    delivered_units: int = 0
    assets: list[Asset] = Field(default_factory=list)
    segments: list[Segment] = Field(default_factory=list)
    suppression_list: dict[str, Any] | None = None
    activations: list[dict[str, Any]] = Field(
        default_factory=list, description="How each audience on this line activates (Audiences module)."
    )

    @model_validator(mode="before")
    @classmethod
    def _saved_before_1_0(cls, data: Any) -> Any:
        if isinstance(data, dict) and data.get("selections"):
            data = {**data, "selections": upgrade.selections(data["selections"])}
        if isinstance(data, dict) and (data.get("settings") or {}).get("frequency_cap"):
            cap = upgrade.cap_count(data["settings"]["frequency_cap"])
            data = {**data, "settings": {**data["settings"], "frequency_cap": cap}}
        return data


class BookingStep(Model):
    """One step of the seller's workflow, as this booking went through it (core/workflow.py)."""

    step_id: str
    kind: Literal["approval", "system"]
    name: str
    connection_id: str | None = None
    every_order: bool = Field(default=False, description="Keeps a record of the order; books no lines.")
    state: Literal["waiting", "done", "failed"] = "waiting"
    hours: int | None = Field(default=None, description="An approval's time limit.")
    due: datetime | None = Field(default=None, description="When an approval runs out.")
    at: datetime | None = None
    by: str | None = None
    error: str | None = None
    external_references: list[dict[str, str]] = Field(default_factory=list)


class LineChange(Model):
    """What to change on one booked line. Leave out what stays as it is."""

    units: int | None = Field(default=None, ge=1, description="The line's new total units.")
    agreed_rate: float | None = Field(default=None, gt=0, description="The line's new rate.")
    extra_units: int | None = Field(
        default=None, ge=1, description="A makegood: units added at no charge, for under-delivery."
    )


class ChangeRequest(Model):
    """Ask to change an order that is booked: its dates, a line's units or rate, a makegood, or to cancel
    what has not delivered. One side asks and the other answers. Free units from the seller apply at once,
    and a seller cannot ask for a change that costs the buyer more."""

    cancel: bool = Field(default=False, description="Cancel the order. What has delivered is still owed.")
    flight_start: date | None = None
    flight_end: date | None = None
    lines: dict[str, LineChange] = Field(default_factory=dict)
    reason: str | None = Field(default=None, max_length=500)
    idempotency_key: str | None = Field(
        default=None, min_length=8, description="Send the same key again to get the same change back."
    )


class SystemChange(Model):
    """One system a change goes to. `by_hand`: it takes no changes from the store, so a person makes it."""

    connection_id: str | None = None
    name: str
    every_order: bool = False
    state: Literal["waiting", "done", "failed", "by_hand"] = "waiting"
    error: str | None = None


class OrderTerms(Model):
    """The part of an order a change can touch, as it stood before or after."""

    flight_start: date
    flight_end: date
    total: float
    lines: dict[str, dict[str, float]]  # line -> units, agreed_rate, amount


class CancellationLine(Model):
    """What one line's agreed terms say about cancelling it on the day the buyer asked."""

    option_id: str | None = None
    cancelled_share: float = Field(default=0.0, description="Of what the line costs.")
    fee: float = 0.0
    within_terms: bool = True
    why: str | None = Field(default=None, description="What the terms do not allow.")


class CancellationNotice(Model):
    """A buyer's notice that it cancels, against the agreed terms (spec §5.5.7)."""

    notice_received_at: datetime
    within_terms: bool = Field(description="False: the buyer has no right to it, but the seller may agree.")
    fee: float = Field(default=0.0, description="Owed on top of what has delivered.")
    why: str | None = None
    lines: dict[str, CancellationLine] = Field(default_factory=dict)


class OrderChange(Model):
    change_id: str
    request: ChangeRequest
    state: Literal["waiting", "applied", "declined"]
    asked_by: str
    asked_at: datetime
    decided_by: str | None = None
    decided_at: datetime | None = None
    note: str | None = None  # why the seller said no
    before: OrderTerms
    after: OrderTerms
    version: int | None = Field(
        default=None, description="The proposal version this change made. A cancellation makes none."
    )
    cancellation: CancellationNotice | None = Field(
        default=None, description="When the buyer cancels: whether the terms allow it, and the fee."
    )
    systems: list[SystemChange] = Field(default_factory=list)

    @property
    def unfinished(self) -> bool:
        """A system still has the old order: it refused the change, or never answered."""
        return self.state == "applied" and any(s.state in ("failed", "waiting") for s in self.systems)

    @property
    def by_hand(self) -> bool:
        return self.state == "applied" and any(s.state == "by_hand" for s in self.systems)


class Unfinished(Model):
    """The last step of an order a system is not ready for yet, such as Google approving it. The store
    tries again by itself."""

    connection_id: str | None = None
    name: str
    waiting_for: str
    since: datetime
    next_try: datetime
    error: str | None = Field(default=None, description="Set when it is refused, not only slow.")


class IssueReport(Model):
    """A problem the buyer sees on its order."""

    severity: Literal["critical", "warning"] = "warning"
    category: Literal["malicious_creative", "wrong_creative", "brand_safety", "tracking", "delivery", "other"]
    description: str = Field(min_length=1, max_length=4000)
    line_item_id: str | None = Field(default=None, description="The line it is on, if it is one line.")
    idempotency_key: str | None = Field(
        default=None, min_length=8, max_length=255, description="Send the same key to repeat safely."
    )


class Issue(Model):
    issue_id: str
    report: IssueReport
    state: Literal["open", "seen", "resolved"] = "open"
    reported_by: str
    reported_at: datetime
    seen_at: datetime | None = None
    resolved_at: datetime | None = None
    note: str | None = None  # what the seller says to the buyer


class Booking(Model):
    booking_id: str
    proposal_id: str
    template_id: str
    buyer_id: str
    acting_for: str | None = None
    idempotency_key: str
    state: BookingState
    commitment: Commitment
    lines: list[BookedLine]
    total: float
    correlation_id: str
    record_digest: str | None = Field(default=None, description="What the buyer assented to (spec §4.1.5).")
    issued_to: dict[str, Any] | None = Field(
        default=None, description="As it stood when the buyer committed."
    )
    error: str | None = None
    approved_by: str | None = None
    booked_in: str | None = Field(
        default=None, description="The system the booking was placed in, as named when it was booked."
    )
    steps: list[BookingStep] = Field(
        default_factory=list, description="The seller's workflow as it stood when the buyer committed."
    )
    unsure: list[SystemChange] = Field(
        default_factory=list, description="Systems that failed while booking it, and may have part of it."
    )
    unfinished: list[Unfinished] = Field(default_factory=list)
    changes: list[OrderChange] = Field(default_factory=list, description="Changes since it was booked.")
    issues: list[Issue] = Field(default_factory=list, description="Problems the buyer reported.")
    created_at: datetime = Field(default_factory=now)
    updated_at: datetime = Field(default_factory=now)

    def approval(self) -> BookingStep | None:
        """The approval the booking is waiting for."""
        return next((s for s in self.steps if s.kind == "approval" and s.state == "waiting"), None)

    def unrecorded(self) -> list[BookingStep]:
        """Systems that keep a record of orders and could not be given this one."""
        return [s for s in self.steps if s.every_order and s.state == "failed"]

    def placed(self) -> bool:
        """Whether an ad server or OMS has any of its lines and has not given them back."""
        if any(c.request.cancel and c.state == "applied" for c in self.changes):
            return self.leaving()
        return bool(self.unsure) or any(bl.booked_in for bl in self.lines)

    def leaving(self) -> bool:
        """Whether it was cancelled here and a system that booked it still has it."""
        return any(
            c.request.cancel
            and c.state == "applied"
            and any(not s.every_order and s.state != "done" for s in c.systems)
            for c in self.changes
        )

    def reserves_inventory(self) -> bool:
        """A failed or rejected order keeps its inventory while a system still has any of it: that system
        would deliver it, so it cannot be sold again."""
        if self.state in (BookingState.FAILED, BookingState.REJECTED):
            return self.placed()
        return self.state in (BookingState.BOOKING, BookingState.PENDING_APPROVAL, BookingState.BOOKED)

    def trafficked(self) -> Booking:
        """The booking as an ad server knows it: without the service lines it was never sent."""
        return self.model_copy(update={"lines": [bl for bl in self.lines if bl.deal_id]})


# --- Holds (spec §5.6.2) ------------------------------------------------------


class HoldState(StrEnum):
    REQUESTED = "requested"
    HELD = "held"
    EXPIRED = "expired"
    RELEASED = "released"
    CONVERTED = "converted"


class SelectRequest(Model):
    """Picks to write out in the proposal's next version, before committing to it (spec §2.2)."""

    selections: dict[str, dict[str, list[str]]] = Field(
        min_length=1, description="Per line, the options picked for each selectable field."
    )


class HoldRequest(QuoteRequest):
    """Hold inventory for a composition while the buyer decides. Same fields as a quote. With the
    flight, the hold's record_digest is the one a commitment on the same composition carries."""

    amount: float = Field(gt=0)
    flight_start: date | None = None
    flight_end: date | None = None


class Hold(Model):
    hold_id: str
    proposal_id: str
    template_id: str
    buyer_id: str
    scope: Literal["line_item", "proposal"] = "line_item"
    state: HoldState
    lines: dict[str, int] = Field(description="Units held per line item.")
    requested_at: datetime
    hold_expires_at: datetime | None = None
    closed_at: datetime | None = None
    reason: str | None = None
    version: int = Field(default=1, description="The proposal version it was requested on.")
    record_digest: str | None = Field(default=None, description="The composition it pins (§5.1.3).")

    def active(self, at: datetime) -> bool:
        return self.state == HoldState.HELD and (self.hold_expires_at is None or at <= self.hold_expires_at)


# --- Counterparties --------------------------------------------------------


class BuyerKind(StrEnum):
    AGENCY = "agency"
    ADVERTISER = "advertiser"
    AGENT = "agent"
    DSP = "dsp"


class RegistryLink(Model):
    """What the Agent Registry said about a buyer's agent, and when the store last checked."""

    agent_id: int
    agent_name: str
    legal_name: str | None = None
    primary_domain: str
    category: str | None = None
    endpoint_url: str | None = None
    domain_verified: bool = False
    gpp_id: int | None = None
    gpp_verified: bool = False
    iab_member: bool = False
    certifications: list[str] = Field(default_factory=list)
    checked_at: datetime
    checked_with: str = Field(description="sandbox, temporary, permanent or temporary (fallback).")
    found: bool = Field(default=True, description="False: the last check found no such entry.")


class Seat(Model):
    """A buyer's seat on a DSP or ad system (spec §4.1.4 `issued_to.buyer.seats[]`)."""

    platform: str = Field(description="The DSP or ad system's domain.")
    seat_id: str


class Advertiser(Model):
    """A client a buyer acts for, as a Party (spec §4.1.4 `issued_to.advertiser`)."""

    domain: str = Field(min_length=1, description="The advertiser's registrable domain.")
    legal_name: str = Field(min_length=1)
    registry_id: str | None = None
    categories: list[TaxonomyRef] = Field(
        default_factory=list, description="What it sells, from the IAB Tech Lab Ad Product Taxonomy."
    )


class Buyer(Model):
    buyer_id: str
    name: str = Field(description="Sent to the buyer as issued_to.buyer.legal_name.")
    kind: BuyerKind = BuyerKind.AGENCY
    domain: str | None = Field(
        default=None,
        description="Registrable domain; issued_to.buyer.domain. Needed before anything is issued to it.",
    )
    seats: list[Seat] = Field(default_factory=list)
    discount: float = Field(default=0, ge=0, lt=100, description="Percent off the rate card.")
    client_discounts: dict[str, float] = Field(
        default_factory=dict,
        description="Per id in `advertisers`: percent off when buying for it, in place of `discount`.",
    )
    advertisers: list[str] = Field(default_factory=list)
    advertiser_parties: dict[str, Advertiser] = Field(
        default_factory=dict,
        description="Per id in `advertisers`: the company it is, for issued_to.advertiser.",
    )
    account_ref: str | None = None
    status: Literal["active", "pending", "suspended"] = "active"
    sees: Literal["picked", "all"] = Field(
        default="picked",
        description="picked: the proposals the seller sends it. all: everything on sale, new ones included. "
        "Set with PUT …/sees.",
    )
    can_ask: bool = Field(default=True, description="Whether it may send custom requests.")
    price_limit: int = Field(
        default=10,
        ge=0,
        description="How many proposals' prices it can unlock in any 30 days, for all its clients together. "
        "After that the seller decides, as for a price set to ask.",
    )
    registry: RegistryLink | None = Field(
        default=None, description="Set by the store when the buyer is linked to an Agent Registry entry."
    )
    created_at: datetime = Field(default_factory=now)

    @model_validator(mode="before")
    @classmethod
    def _saved_with_a_key(cls, data: Any) -> Any:
        """Buyers saved before they needed a passport also held a signing key. It is dropped."""
        return {k: v for k, v in data.items() if k != "public_key"} if isinstance(data, dict) else data

    @model_validator(mode="after")
    def _discounts(self) -> Buyer:
        for client, off in self.client_discounts.items():
            if not 0 <= off < 100:
                raise ValueError(f"the discount for {client} must be from 0 to under 100")
        return self

    def discount_for(self, client: str | None) -> float:
        return self.client_discounts.get(client, self.discount) if client else self.discount


class RouteNode(Model):
    """A company on a route that takes custody of the bid request (spec §4.1.4 Node), seller side first.

    A company that only packages inventory, technology or data is not a node; it is named in `curation`.
    """

    domain: str = Field(description="The node's registrable domain.")
    role: Literal["reseller", "manager", "inventory_partner"] = Field(
        description="The ads.txt relationship: RESELLER, MANAGERDOMAIN or INVENTORYPARTNERDOMAIN."
    )
    name: str | None = None
    hp: bool | None = Field(default=None, description="In the payment flow, as OpenRTB SupplyChainNode.hp.")
    asi: str | None = None
    sid: str | None = None

    @model_validator(mode="after")
    def _asi_with_sid(self) -> RouteNode:
        if (self.asi is None) != (self.sid is None):
            raise ValueError("asi and sid go together")
        return self


class Route(Model):
    route_id: str
    name: str
    adapter: str
    config: dict[str, Any] = Field(default_factory=dict)
    discount: float = Field(default=0, ge=0, lt=100, description="Percent off the rate card.")
    active: bool = True
    nodes: list[RouteNode] = Field(
        default_factory=list, description="Sent as issued_to.route.nodes[], in order from seller to buyer."
    )
    allowed_seats: list[Seat] = Field(
        default_factory=list,
        description="Sent as issued_to.route.allowed_seats[]: seats that may buy a routed deal (deal.wseat).",
    )
    price: Literal["shown", "on_request"] = Field(
        default="shown", description="on_request: listed without prices; a buyer sees its own in the store."
    )
    buyers: Literal["anyone", "passport"] = Field(
        default="anyone", description="passport: only a buyer that shows its Buyer Passport here can buy."
    )

    @property
    def needs_passport(self) -> bool:
        """Nobody can agree a price the marketplace was never given."""
        return self.buyers == "passport" or self.price == "on_request"


class OfferLine(Model):
    """One line item in a custom proposal."""

    line_item_id: str
    rate: float | None = Field(default=None, gt=0, description="For this buyer only. None: its own rate.")
    audiences: list[str] | None = Field(
        default=None, description="The audiences the buyer may pick from. None: all the line offers."
    )


class Offer(Model):
    """What a custom proposal holds: line items from anywhere in the book, for one buyer's request."""

    lines: list[OfferLine] = Field(min_length=1)
    based_on: str | None = Field(
        default=None, description="A proposal in the book whose name, pitch and terms this starts from."
    )
    name: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=10_000)
    sold_as: SoldAs | None = Field(default=None, description="None: as `based_on` is sold, or else whole.")
    valid_until: AwareDatetime | None = Field(default=None, description="The last moment to accept it.")
    flight_start: date | None = Field(
        default=None, description="The first day it can run. None: as each line item can."
    )
    flight_end: date | None = Field(default=None, description="The last day it can run.")
    note: str | None = Field(default=None, max_length=5000, description="Goes to the buyer with it.")
    advertiser: str | None = Field(
        default=None, description="Which of the buyer's clients this is for, when the request does not say."
    )
    replaces: int | None = Field(
        default=None, description="The version the buyer has now. None: this is the first."
    )

    @model_validator(mode="after")
    def _once(self) -> Offer:
        ids = [li.line_item_id for li in self.lines]
        if len(ids) != len(set(ids)):
            raise ValueError("a line item can be in a proposal once")
        if self.flight_start and self.flight_end and self.flight_end < self.flight_start:
            raise ValueError("the last day is before the first")
        return self


class AgentSuggestion(Model):
    """An agent's draft for a custom request, already run through the gateway's checks."""

    agent: str
    name: str | None = Field(default=None, description="What to call this option beside the others.")
    template_id: str | None = None
    line_item_ids: list[str] | None = None
    rates: dict[str, float] | None = None
    rationale: str | None = None
    offer: Offer | None = Field(default=None, description="The draft by line item id, ready to send.")
    problems: list[str] = Field(default_factory=list, description="Empty means it may be issued.")
    at: datetime = Field(default_factory=now)


class RequestMessage(Model):
    """One entry in the conversation about a request."""

    by: Literal["buyer", "seller"]
    kind: Literal["brief", "question", "reply", "change", "proposal", "price", "declined", "withdrawn"]
    text: str | None = None
    agent: bool = Field(default=False, description="Written by the seller's agent, with no person involved.")
    actor: str  # seller-side only
    key: str | None = Field(default=None, description="The buyer's own, to send it again safely.")
    proposal_id: str | None = None
    version: int | None = Field(default=None, description="Of the proposal this entry sent.")
    at: datetime = Field(default_factory=now)


class PriceAsk(Model):
    """What a buyer is planning, to see a price the seller holds back."""

    flight_start: date
    flight_end: date
    budget: float = Field(gt=0, allow_inf_nan=False, description="In the proposal's currency.")
    note: str | None = Field(default=None, max_length=2000, description="Anything the seller should know.")

    @model_validator(mode="after")
    def _dates(self) -> PriceAsk:
        if self.flight_end < self.flight_start:
            raise ValueError("flight_end is before flight_start")
        return self


class PriceFor(Model):
    """The proposal whose price a request asks for."""

    proposal_id: str
    template_id: str  # seller-side only
    name: str
    over_limit: bool = False  # seller-side only: it would have unlocked, but the buyer reached its limit


class CustomRequest(Model):
    request_id: str
    buyer_id: str
    acting_for: str | None = None
    proof_level: Level | None = Field(default=None, description="Of the Buyer Passport it came with.")
    client_domain: str | None = Field(default=None, description="The client that passport names.")
    message: str
    context: dict[str, Any] = Field(default_factory=dict)
    status: Literal["open", "drafted", "closed"] = "open"
    waiting_on: Literal["buyer", "seller"] | None = "seller"
    messages: list[RequestMessage] = Field(default_factory=list)
    proposal_id: str | None = None
    price_for: PriceFor | None = None  # it asks to see this price, and not for a proposal of its own
    template_id: str | None = None  # seller-side only: where the custom proposal is kept
    offer: Offer | None = None  # seller-side only: what the latest version was made from
    suggestion: AgentSuggestion | None = None
    alternatives: list[AgentSuggestion] = Field(
        default_factory=list, description="The agent's other options. `suggestion` is the one it recommends."
    )
    created_at: datetime = Field(default_factory=now)

    @model_validator(mode="before")
    @classmethod
    def _saved_before_messages(cls, data: Any) -> Any:
        """A request saved before it had a conversation starts one with its brief."""
        if not isinstance(data, dict) or data.get("messages") or "message" not in data:
            return data
        at = data.get("created_at") or now()
        brief = {"by": "buyer", "kind": "brief", "text": data["message"], "at": at}
        turn = {"drafted": "buyer", "closed": None}.get(data.get("status", "open"), "seller")
        return {"waiting_on": turn, **data, "messages": [{**brief, "actor": f"buyer:{data['buyer_id']}"}]}


class PolicyRule(Model):
    """Market policy, e.g. no alcohol in one state. Checked before issue and before booking."""

    rule_id: str
    market: str = Field(description="Geo code prefix (US-UT) or * for every market.")
    blocked_categories: list[str]
    note: str | None = None


class Event(Model):
    seq: int = 0
    event_id: str
    subject: str
    kind: str
    actor: str
    data: dict[str, Any] = Field(default_factory=dict)
    at: datetime = Field(default_factory=now)


class Principal(Model):
    """Who is calling, after the Distribution Engine has verified them."""

    kind: Literal["operator", "buyer", "route"]
    id: str
    acting_for: str | None = None
    passport: Passport | None = Field(default=None, description="The proof it sent, once checked.")

    @property
    def audience(self) -> Audience | None:
        if self.kind == "buyer":
            return Audience(kind=AudienceKind.BUYER, id=self.id)
        if self.kind == "route":
            return Audience(kind=AudienceKind.ROUTE, id=self.id)
        return None


# --- What demand routes send back (decisions, win/loss and creative) ---------------------------


class WinLoss(Model):
    """How one deal fared in the auction over one period, as the route that carries it reports."""

    deal_id: str
    period_start: date
    period_end: date
    bid_requests: int | None = Field(default=None, ge=0)
    bids: int = Field(ge=0)
    wins: int = Field(ge=0)
    impressions: int | None = Field(default=None, ge=0)
    spend: float | None = Field(default=None, ge=0)
    currency: str | None = None
    loss_reasons: dict[str, int] = Field(
        default_factory=dict, description="Lost auctions by reason, e.g. {'below_floor': 120, 'outbid': 40}."
    )

    @model_validator(mode="after")
    def _consistent(self) -> WinLoss:
        if self.period_end < self.period_start:
            raise ValueError("period_end must not be before period_start")
        if self.wins > self.bids:
            raise ValueError("wins cannot exceed bids")
        if any(n < 0 for n in self.loss_reasons.values()):
            raise ValueError("loss_reasons counts must not be negative")
        return self


class DecisionReport(Model):
    """A buyer on the route accepted or declined a proposal published there."""

    type: Literal["decision"]
    proposal_ref: str = Field(description="The route's reference from publish, or the proposal_id.")
    decision: Literal["accepted", "declined"]
    reason: str | None = None
    commitment: Commitment | None = Field(default=None, description="Required when accepted.")


class CreativeReport(Model):
    """Creative (and audience data) a buyer sent through the route for a booked proposal."""

    type: Literal["creative"]
    proposal_ref: str
    supply: SupplyRequest


class WinLossReport(WinLoss):
    type: Literal["win_loss"]


RouteReport = Annotated[DecisionReport | CreativeReport | WinLossReport, Field(discriminator="type")]
ROUTE_REPORT: TypeAdapter[DecisionReport | CreativeReport | WinLossReport] = TypeAdapter(RouteReport)
