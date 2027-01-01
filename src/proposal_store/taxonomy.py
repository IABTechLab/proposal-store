"""The top tier of the IAB Tech Lab Ad Product Taxonomy 2.0, so a buyer can name its category in words.

Spec 1.0 writes every category as a taxonomy id. The store's buyer API and market policies take a
word such as "alcohol"; `category_id` turns it into the id that `property.ad_policy` uses.
"""

from __future__ import annotations

from collections.abc import Iterable

from .models import LineItem

AD_PRODUCT = {
    "ad_safety_risk": "1000",
    "adult": "1001",
    "alcohol": "1002",
    "business": "1010",
    "cannabis": "1049",
    "clothing": "1058",
    "software": "1082",
    "consumer_electronics": "1097",
    "consumer_packaged_goods": "1123",
    "dating": "1259",
    "social_issue": "1262",
    "durable_goods": "1263",
    "education": "1295",
    "events": "1315",
    "family": "1328",
    "finance": "1335",
    "food_and_beverage": "1355",
    "gambling": "1361",
    "health": "1378",
    "legal_services": "1416",
    "media": "1419",
    "gaming": "1425",
    "cryptocurrency": "1448",
    "telecom": "1467",
    "pharmaceuticals": "1473",
    "politics": "1474",
    "political": "1474",
    "real_estate": "1482",
    "religion": "1487",
    "retail": "1494",
    "sporting_goods": "1524",
    "travel": "1529",
    "tobacco": "1544",
    "automotive": "1551",
    "vehicles": "1551",
    "weapons": "1576",
}


def category_id(category: str) -> str:
    """The taxonomy id for a word; an id, or a word the table does not have, comes back as it is."""
    return AD_PRODUCT.get(category.strip().lower().replace(" ", "_"), category)


def prohibited(lines: Iterable[LineItem]) -> list[str]:
    """Ad product ids that no media line of an offer takes."""
    media = [li.prohibited_categories for li in lines if li.channel != "service"]
    return sorted(set.intersection(*media)) if media else []
