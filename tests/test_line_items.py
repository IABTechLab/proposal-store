"""1.0 (§5): a line item names its `medium` where its channel defines media
(§5.1.1), and its properties take the one Property shape with typed ids (§5.2.1). Checked when a seller
writes a template; templates saved before 1.0 still load."""

from __future__ import annotations

import pytest
from conftest import template_input, to

from proposal_store.core.book import TEMPLATES
from proposal_store.core.convert import convert
from proposal_store.errors import Invalid

WEB = {
    "id": "hs-web",
    "name": "Harbor Street",
    "seller_relationship": "owner",
    "child_audience": "general",
    "ids": [{"type": "domain", "value": "harborstreet.example"}],
}


# What a channel's profile requires beyond the core fields (§5.7).
PROFILE = {
    "audio": {"placement": {"feed": 3}, "episodes": "new"},
    "video": {"placement": {"plcmt": 1}},
    "ooh": {"delivery_counting": {"play_tolerance_ms": 500}},
}


def line(channel: str, **kw) -> dict:
    if channel in PROFILE and channel not in kw:
        kw[channel] = PROFILE[channel]
    return {"line_item_id": "l1", "name": "Line", "channel": channel, "pricing": {"gross_rate": 20.0}, **kw}


def props(*available, included=None) -> dict:
    return {"available": list(available), "included": included or [available[0]["id"]] if available else []}


async def shelve(store, *lines):
    return await store.book.shelve(template_input(line_items=list(lines)), "operator:test")


async def refused(store, *lines) -> list[str]:
    with pytest.raises(Invalid, match="spec §5") as err:
        await shelve(store, *lines)
    return err.value.details["problems"]


@pytest.mark.parametrize(
    "channel,medium",
    [("audio", "podcast"), ("ooh", "static"), ("linear_tv", "addressable"), ("print", "magazine")],
)
async def test_a_channel_with_media_names_its_medium(store, channel, medium):
    [problem] = await refused(store, line(channel))
    assert problem.startswith(f"l1: {channel} lines name their medium")
    t = await shelve(store, line(channel, medium=medium))
    assert t.line_items[0].medium == medium


async def test_a_medium_must_be_one_its_channel_allows(store):
    assert await refused(store, line("audio", medium="digital")) == [
        "l1: medium 'digital' is not allowed; one of streaming, podcast, broadcast"
    ]
    assert await refused(store, line("display", medium="web")) == [
        "l1: medium 'web' is not allowed; none on display"
    ]


async def test_the_buyer_reads_the_medium(store):
    t = await shelve(store, line("audio", medium="podcast"))
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    assert store.distribution.render(p)["line_items"][0]["medium"] == "podcast"


async def test_a_property_takes_the_one_shape(store):
    t = await shelve(store, line("display", properties=props(WEB)))
    [p] = await store.distribution.issue(t.template_id, [to("buyer", "alpha")], "operator:test")
    sent = store.distribution.render(p)["line_items"][0]["properties"]["available"][0]
    assert sent["ids"] == [{"type": "domain", "value": "harborstreet.example"}]
    assert store.distribution.render(p, summary=True)["line_items"][0]["properties"] == {
        "names": ["Harbor Street"]
    }


async def test_a_property_missing_required_keys_is_refused(store):
    problems = await refused(
        store, line("display", properties=props({"id": "hs-web", "name": "harborstreet.example"}))
    )
    assert {p.rsplit(": ", 1)[0] for p in problems} == {
        "l1: properties.available[0].seller_relationship",
        "l1: properties.available[0].child_audience",
        "l1: properties.available[0].ids",
    }


@pytest.mark.parametrize(
    "channel,medium,good,bad",
    [
        ("display", None, "domain", "venue"),
        ("ctv", None, "app", "network"),
        ("linear_tv", "traditional", "call_sign", "domain"),
        ("ooh", "digital", "venue", "domain"),
        ("print", "newspaper", "publication", "domain"),
        ("audio", "streaming", "app", "call_sign"),
    ],
)
async def test_each_channel_says_which_id_its_properties_carry(store, channel, medium, good, bad):
    venue = {"taxonomy": "dooh-venue", "version": "1.2", "id": "303"}
    kind_of_place = {"content_categories": [venue]} if channel == "ooh" else {}

    def with_id(kind):
        site = {**WEB, **kind_of_place, "ids": [{"type": kind, "value": "x-1"}]}
        return line(channel, medium=medium, properties=props(site))

    [problem] = await refused(store, with_id(bad))
    assert problem.endswith(f"{channel} properties carry a {' or '.join(_wanted(channel))} id")
    await shelve(store, with_id(good))


def _wanted(channel):
    return {
        "display": ("domain", "app"),
        "ctv": ("domain", "app"),
        "audio": ("domain", "app"),
        "linear_tv": ("network", "call_sign"),
        "ooh": ("frame", "venue"),
        "print": ("publication",),
    }[channel]


async def test_a_podcast_property_has_no_id_rule(store):
    await shelve(
        store,
        line(
            "audio", medium="podcast", properties=props({**WEB, "ids": [{"type": "network", "value": "n"}]})
        ),
    )


async def test_store_goes_with_an_app_id_only(store):
    bad = {**WEB, "ids": [{"type": "domain", "value": "harborstreet.example", "store": "apple"}]}
    [problem] = await refused(store, line("display", properties=props(bad)))
    assert "store goes with an app id only" in problem


async def test_property_ids_are_unique_within_a_line(store):
    [problem] = await refused(store, line("display", properties=props(WEB, WEB)))
    assert problem == "l1: properties.available[1]: id 'hs-web' is used twice on this line"


async def test_a_bare_property_list_is_refused(store):
    assert await refused(store, line("display", properties=["harborstreet.example"])) == [
        "l1: properties is a selectable list of Property (§5.2.1)"
    ]


async def test_a_template_saved_before_1_0_still_loads_and_is_checked_when_revised(store):
    t = await shelve(store, line("display", properties=props(WEB)))
    old = store.book.storage.get(TEMPLATES, t.template_id)
    old["line_items"] = [t.line_items[0].model_dump(mode="json")]
    old["line_items"][0]["properties"] = {"available": [{"id": "hs-web", "name": "harborstreet.example"}]}
    store.book.storage.put(TEMPLATES, t.template_id, old)
    for name in ("line_items", "rates"):
        store.book.storage.delete(name, "l1")
    convert(store.storage, store.clock)
    loaded = store.book.template(t.template_id)
    assert loaded.line_items[0].properties.available == [{"id": "hs-web", "name": "harborstreet.example"}]
    with pytest.raises(Invalid, match="spec §5"):
        await store.book.revise_template(
            t.template_id, template_input(line_items=[old["line_items"][0]]), "operator:test"
        )
