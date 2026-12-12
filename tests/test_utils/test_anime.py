"""Правила поиска и фильтрации постов без Discord и HTTP."""

import pytest

from config.settings import AnimeConfig
from utils.anime import AnimePost, danbooru_tags, parse_danbooru_posts, parse_safebooru_posts


@pytest.fixture
def config():
    return AnimeConfig(
        base_tags=["base"],
        extra_tags=["series"],
        extra_tag_chance=1,
        excluded_tags=["comic"],
        min_score=50,
    )


@pytest.mark.parametrize(
    ("tag", "use_extra", "chosen"),
    [("explicit", False, "explicit"), (None, True, "series"), (None, False, None)],
)
def test_danbooru_query_preserves_tag_budget(config, tag, use_extra, chosen):
    tags, require_girl = danbooru_tags(config, rating="s", tag=tag, use_extra=use_extra)
    if chosen:
        assert tags == [chosen, "order:random", "rating:s", "score:>=50"]
        assert require_girl
    else:
        assert tags == ["base", "order:rank", "rating:s"]
        assert not require_girl


def test_empty_tag_pools_keep_default_query(config):
    config.base_tags = []
    config.extra_tags = []
    tags, require_girl = danbooru_tags(config, rating="g", tag=None, use_extra=True)
    assert tags == ["1girl", "order:rank", "rating:g"]
    assert not require_girl


def _post(**changes):
    return {
        "id": 1,
        "file_ext": "jpg",
        "file_url": "https://cdn.donmai.us/a.jpg",
        "rating": "s",
        "score": 50,
        "tag_string": "base smile",
        "tag_string_artist": "artist_name another_artist",
        "tag_string_character": "char_name",
        "source": "https://example.com/1",
        **changes,
    }


def test_danbooru_post_keeps_tags_and_attachment_fallback(config):
    sample = "https://cdn.donmai.us/sample.jpg"
    row = _post(large_file_url=sample)
    result = parse_danbooru_posts([row], config, "s", require_girl=True)
    assert result == [
        AnimePost(
            row["file_url"],
            1,
            50,
            "s",
            row["source"],
            "artist name, another artist",
            "char name",
            sample,
        )
    ]
    assert result[0].post_url == "https://danbooru.donmai.us/posts/1"
    assert AnimePost(**result[0]._asdict()) == result[0]


@pytest.mark.parametrize(
    "row",
    [
        None,
        {},
        _post(id=None),
        _post(score=49),
        _post(tag_string="base comic"),
        _post(file_ext="mp4"),
        _post(rating="g"),
        _post(file_url=None),
    ],
)
def test_danbooru_drops_invalid_posts(config, row):
    assert not parse_danbooru_posts([row], config, "s", require_girl=False)


def test_danbooru_explicit_tag_bypasses_only_auto_filters(config):
    row = _post(tag_string="comic")
    assert not parse_danbooru_posts([_post(tag_string="other")], config, "s", require_girl=True)
    assert not parse_danbooru_posts([row], config, "s", require_girl=False)
    result = parse_danbooru_posts(
        [row, _post(score=1), _post(rating="g")],
        config,
        "s",
        require_girl=False,
        apply_excluded=False,
    )
    assert [post.post_id for post in result] == [1]


@pytest.mark.parametrize("rating", ["safe", "general"])
def test_safebooru_post_preserves_separate_ids_and_source(rating):
    row = {
        "file_url": "https://safebooru.org/test.JPG?x=6",
        "id": "42",
        "rating": rating,
        "score": "50",
        "tags": "base smile",
        "source": "origin",
        "sample_url": "https://safebooru.org/thumb.jpg",
    }
    rejected = [
        None,
        {},
        dict(row, id=0),
        dict(row, id="bad"),
        dict(row, score=49),
        dict(row, tags="base comic"),
        dict(row, tags="other"),
        dict(row, rating="g"),
        dict(row, file_url="http://safebooru.org/test.jpg"),
        dict(row, file_url="https://other.invalid/test.jpg"),
        dict(row, file_url="https://safebooru.org/test.mp4"),
    ]
    result = parse_safebooru_posts(
        [*rejected, row], search="base", min_score=50, excluded={"comic"}
    )
    assert result == [AnimePost(row["file_url"], -42, 50, "g", "origin", "", "", row["sample_url"])]
    assert result[0].post_url == "https://safebooru.org/index.php?page=post&s=view&id=42"
