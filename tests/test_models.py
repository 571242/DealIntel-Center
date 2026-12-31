from __future__ import annotations

from collectors.models import CollectorResult, Item


def test_item_trims_fields_and_serializes() -> None:
    item = Item(
        title="  astral-sh/uv  ",
        url="  https://github.com/astral-sh/uv  ",
        source=" github_trending ",
        category_hint=" 开源项目 ",
        published_at="  ",
        raw={"stars": 45120},
    )

    assert item.title == "astral-sh/uv"
    assert item.url == "https://github.com/astral-sh/uv"
    assert item.source == "github_trending"
    assert item.category_hint == "开源项目"
    assert item.published_at is None
    assert item.to_dict() == {
        "title": "astral-sh/uv",
        "url": "https://github.com/astral-sh/uv",
        "source": "github_trending",
        "category_hint": "开源项目",
        "published_at": None,
        "raw": {"stars": 45120},
    }


def test_collector_result_ok_property() -> None:
    ok_res = CollectorResult(source_name="github_trending", items=[])
    err_res = CollectorResult(source_name="rss_bad", error="timeout")
    assert ok_res.ok is True
    assert err_res.ok is False
