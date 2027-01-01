"""Creatives module: creative specs and approvals per line item.

At the `supply` hook, for every asset the buyer sends:

* Reuse. An asset sent without `url_or_tag` is looked up among the assets this buyer
  sent this seller before. If an earlier copy with the same content was approved, the
  new one is approved by rule: the buyer submits creative once.
* Specs. Its attributes (mime type, size, duration, weight, VAST version) are checked
  against the spec for its format: the line's own `specs` first, then the publisher's
  overrides, then the built-in defaults. Attributes the buyer leaves out are not checked.
* Policy. `ad_policy` on the line's properties can block categories; `ext.creative_policy` blocks
  categories and landing domains.
* Approval. Assets that pass every check from a buyer the publisher trusts are approved
  by rule; the rest wait for a person. The gateway traffics approved creative.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field

from ..core.hooks import HookContext, Module, SupplyDraft
from ..models import Asset, LineItem
from ..storage import SqliteStorage
from ..taxonomy import category_id

SPECS, RULES = "creative_specs", "creative_rules"

# Starting points close to common IAB guidelines. Publishers override per format.
DEFAULT_SPECS: dict[str, dict[str, Any]] = {
    "display/300x250": {
        "width": 300,
        "height": 250,
        "mime_types": ["text/html", "image/png", "image/jpeg", "image/gif"],
        "max_file_kb": 150,
    },
    "display/728x90": {
        "width": 728,
        "height": 90,
        "mime_types": ["text/html", "image/png", "image/jpeg", "image/gif"],
        "max_file_kb": 150,
    },
    "display/970x250": {
        "width": 970,
        "height": 250,
        "mime_types": ["text/html", "image/png", "image/jpeg"],
        "max_file_kb": 200,
    },
    "video/15s": {
        "duration_s": 15,
        "mime_types": ["application/xml", "video/mp4"],
        "vast_versions": ["4.0", "4.1", "4.2"],
    },
    "video/30s": {
        "duration_s": 30,
        "mime_types": ["application/xml", "video/mp4"],
        "vast_versions": ["4.0", "4.1", "4.2"],
    },
    "ctv/15s": {
        "duration_s": 15,
        "mime_types": ["application/xml", "video/mp4"],
        "vast_versions": ["4.1", "4.2"],
    },
    "ctv/30s": {
        "duration_s": 30,
        "mime_types": ["application/xml", "video/mp4"],
        "vast_versions": ["4.1", "4.2"],
    },
    "audio/30s": {"duration_s": 30, "mime_types": ["audio/mpeg", "audio/aac", "application/xml"]},
    "audio/host-read-60s": {"duration_s": 60, "mime_types": ["text/plain"]},
    "dooh/9x16-15s": {
        "width": 1080,
        "height": 1920,
        "mime_types": ["image/png", "image/jpeg", "video/mp4"],
        "duration_s": 15,
    },
}


class CreativeRules(BaseModel):
    trusted_buyers: list[str] = Field(
        default_factory=list, description="Buyers whose passing creative is approved by rule."
    )


class CreativesModule(Module):
    name = "creatives"

    def __init__(self, storage: SqliteStorage) -> None:
        self.storage = storage

    # --- configuration ---------------------------------------------------------

    def specs(self) -> dict[str, dict[str, Any]]:
        out = {k: dict(v) for k, v in DEFAULT_SPECS.items()}
        for row in self.storage.list(SPECS):
            out[row["format_ref"]] = row["spec"]
        return out

    def set_spec(self, format_ref: str, spec: dict[str, Any]) -> dict[str, Any]:
        self.storage.put(SPECS, format_ref, {"format_ref": format_ref, "spec": spec})
        return spec

    def rules(self) -> CreativeRules:
        return CreativeRules.model_validate(self.storage.get(RULES, "rules") or {})

    def set_rules(self, rules: CreativeRules) -> CreativeRules:
        self.storage.put(RULES, "rules", rules.model_dump())
        return rules

    # --- supply ----------------------------------------------------------------

    def on_supply(self, draft: SupplyDraft, ctx: HookContext) -> SupplyDraft:
        specs = self.specs()
        trusted = draft.buyer_id in self.rules().trusted_buyers
        earlier = self._earlier_assets(draft.buyer_id)
        for d in draft.lines:
            checked: list[Asset] = []
            for asset in d.assets:
                before = earlier.get(asset.asset_id)
                if not asset.url_or_tag and before is not None:  # reuse: take the earlier content
                    asset = asset.model_copy(
                        update={
                            "url_or_tag": before.url_or_tag,
                            "attributes": {**before.attributes, **asset.attributes},
                        }
                    )
                problems = _check(asset, _spec_for(d.line, asset.format_ref, specs)) + _policy(asset, d.line)
                draft.problems += [f"{d.line_item_id}: {asset.asset_id}: {p}" for p in problems]
                same = (
                    before is not None
                    and before.approval_status == "approved"
                    and before.url_or_tag == asset.url_or_tag
                )
                asset = asset.model_copy(update={"spec_checked": True})
                if not problems and (same or trusted):
                    why = "approved before" if same else "trusted buyer, passed spec checks"
                    asset = asset.model_copy(
                        update={"approval_status": "approved", "review_note": f"approved by rule: {why}"}
                    )
                    draft.notes.append(
                        (
                            "asset.approved",
                            {
                                "line_item_id": d.line_item_id,
                                "asset_id": asset.asset_id,
                                "by": "rule",
                                "why": why,
                            },
                        )
                    )
                checked.append(asset)
            d.assets = checked
        return draft

    def _earlier_assets(self, buyer_id: str) -> dict[str, Asset]:
        """The buyer's latest copy of each asset id across their bookings with this seller."""
        latest: dict[str, Asset] = {}
        for body in self.storage.list("bookings", buyer_id=buyer_id):
            for line in body.get("lines", []):
                for raw in line.get("assets", []):
                    a = Asset.model_validate(raw)
                    kept = latest.get(a.asset_id)
                    if kept is None or a.approval_status == "approved" or a.submitted_at >= kept.submitted_at:
                        latest[a.asset_id] = a
        return latest


def _spec_for(line: LineItem, format_ref: str, specs: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """The format's spec with the line's own limits over it (spec §5.4.2)."""
    own = next((s.tighten for s in line.specs if s.format == format_ref), {})
    return {**specs.get(format_ref, {}), **own}


def _check(asset: Asset, spec: dict[str, Any]) -> list[str]:
    a, problems = asset.attributes, []
    if spec.get("mime_types") and a.get("mime_type") and a["mime_type"] not in spec["mime_types"]:
        problems.append(
            f"{a['mime_type']} is not accepted for {asset.format_ref} ({', '.join(spec['mime_types'])})"
        )
    for dim in ("width", "height"):
        if spec.get(dim) is not None and a.get(dim) is not None and a[dim] != spec[dim]:
            problems.append(f"{dim} {a[dim]} should be {spec[dim]}")
    if (
        spec.get("duration_s") is not None
        and a.get("duration_s") is not None
        and abs(a["duration_s"] - spec["duration_s"]) > 0.5
    ):
        problems.append(f"runs {a['duration_s']}s; {asset.format_ref} is {spec['duration_s']}s")
    if (
        spec.get("max_file_kb") is not None
        and a.get("file_size_kb") is not None
        and a["file_size_kb"] > spec["max_file_kb"]
    ):
        problems.append(f"{a['file_size_kb']}KB is over the {spec['max_file_kb']}KB limit")
    if spec.get("vast_versions") and a.get("vast_version") and a["vast_version"] not in spec["vast_versions"]:
        problems.append(f"VAST {a['vast_version']} is not accepted ({', '.join(spec['vast_versions'])})")
    return problems


def _policy(asset: Asset, line: LineItem) -> list[str]:
    """Blocked categories and landing domains: every property's `ad_policy` (spec §4.1.7), and the
    store's own `ext.creative_policy` for lines from before 1.0."""
    policy, a, problems = line.ext.get("creative_policy") or {}, asset.attributes, []
    if a.get("category") and category_id(a["category"]) in line.prohibited_categories:
        problems.append(f"{a['category']} creative is not accepted by the properties on this line")
    if a.get("category") and a["category"] in policy.get("blocked_categories", []):
        problems.append(f"{a['category']} creative is not accepted on this line")
    domain = a.get("landing_domain")
    if domain and any(domain == d or domain.endswith("." + d) for d in policy.get("blocked_domains", [])):
        problems.append(f"landing pages on {domain} are not accepted on this line")
    return problems
