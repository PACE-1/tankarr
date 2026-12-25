"""Discovery: two sources, one list, matched by catalogue ID."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from tankarr import discovery as discovery_module
from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.discovery import Discovery
from tankarr.metadata.anilist import AniListMetadataSource
from tankarr.metadata.mangabaka import MangaBakaMetadataSource
from tests.test_published_works import work

BAKA = "https://api.mangabaka.org/v1"
ANILIST = "https://graphql.anilist.co"


def series(number: int, *, anilist: int | None = None, rating: str = "safe", **extra):
    return {
        "id": number,
        "state": "active",
        "title": f"Work {number}",
        "type": "manga",
        "content_rating": rating,
        "source": {"anilist": {"id": anilist}},
        **extra,
    }


def media(number: int, **extra):
    return {
        "id": number,
        # The same words as a MangaBaka title: a title never decides.
        "title": {"romaji": "Work 1"},
        "format": "MANGA",
        "countryOfOrigin": "JP",
        "isAdult": False,
        **extra,
    }


def page(*items):
    return httpx.Response(200, json={"data": {"Page": {"media": list(items)}}})


def data(*items):
    return httpx.Response(200, json={"data": list(items), "pagination": {}})


def no_wait(*sources) -> None:
    for source in sources:
        source.api.limiter.interval = 0
        source.api.max_attempts = 1


@pytest.fixture
def database(tmp_path: Path) -> Database:
    database = Database(tmp_path / "tankarr.db")
    database.initialize()
    return database


@pytest.fixture
def discovery(tmp_path: Path, database: Database) -> Discovery:
    settings = Settings(
        data_dir=tmp_path, library_dir=tmp_path / "library", discovery_enabled=True
    )
    sources = MangaBakaMetadataSource(settings), AniListMetadataSource(settings)
    no_wait(*sources)
    return Discovery(settings, database, *sources)


def ids(answer) -> list[str]:
    return [card["id"] for card in answer["results"]]


@respx.mock
async def test_both_sources_make_one_list_by_id_never_by_title(discovery):
    search = respx.get(f"{BAKA}/series/search").mock(
        return_value=data(series(1, anilist=101), series(2))
    )
    respx.post(ANILIST).mock(return_value=page(media(103), media(101), media(104)))
    match = respx.get(url__regex=rf"{BAKA}/source/anilist/\d+").mock(
        side_effect=lambda request: (
            httpx.Response(200, json={"data": {"series": [series(3, anilist=103)]}})
            if request.url.path.endswith("/103")
            else httpx.Response(404)
        )
    )

    answer = await discovery.row("trending")

    # 101 is Work 1 by its ID, 103 is Work 3 although both say "Work 1", and
    # MangaBaka does not know 104.
    assert ids(answer) == ["mb:3", "mb:1", "mb:2"]
    assert answer["unavailable"] == []
    assert match.call_count == 2
    assert search.calls[0].request.url.params.get_list("content_rating") == [
        "safe",
        "suggestive",
    ]

    assert ids(await discovery.row("trending")) == ids(answer)
    assert search.call_count == 1
    assert match.call_count == 2


@respx.mock
@pytest.mark.parametrize("down", ["mangabaka", "anilist"])
async def test_one_failed_source_leaves_the_titles_of_the_other(discovery, down):
    baka = respx.get(f"{BAKA}/series/search")
    match = respx.get(url__regex=rf"{BAKA}/source/anilist/\d+")
    anilist = respx.post(ANILIST)
    baka.mock(return_value=data(series(1)))
    anilist.mock(return_value=page(media(103), media(104, isAdult=True)))
    (baka if down == "mangabaka" else anilist).mock(return_value=httpx.Response(503))

    answer = await discovery.row("popular")

    if down == "mangabaka":
        # Nobody has rated 103 yet, so it is not shown as if it were allowed.
        assert ids(answer) == []
        assert answer["unavailable"] == ["MangaBaka"]
        assert answer["unrated"] == 1
        assert not match.called
    else:
        assert ids(answer) == ["mb:1"]
        assert answer["unavailable"] == ["AniList"]
    # A source that just failed is not asked again at once.
    calls = respx.calls.call_count
    await discovery.row("popular")
    assert respx.calls.call_count == calls


@respx.mock
async def test_an_outage_keeps_the_previous_titles(discovery, monkeypatch):
    baka = respx.get(f"{BAKA}/series/search").mock(return_value=data(series(1)))
    respx.post(ANILIST).mock(return_value=page())
    assert ids(await discovery.row("popular")) == ["mb:1"]

    baka.mock(return_value=httpx.Response(503))
    now = discovery_module.monotonic()
    monkeypatch.setattr(discovery_module, "monotonic", lambda: now + 7 * 3600)
    answer = await discovery.row("popular")
    assert ids(answer) == ["mb:1"]
    assert answer["unavailable"] == ["MangaBaka"]


@respx.mock
async def test_a_slow_source_does_not_hold_the_page(discovery, monkeypatch):
    released = asyncio.Event()

    async def slow(request):
        await released.wait()
        return page(media(101))

    respx.get(f"{BAKA}/series/search").mock(return_value=data(series(1), series(2)))
    respx.get(f"{BAKA}/source/anilist/101").mock(
        return_value=httpx.Response(200, json={"data": {"series": [series(3)]}})
    )
    anilist = respx.post(ANILIST).mock(side_effect=slow)
    monkeypatch.setattr(discovery_module, "LIST_WAIT", 0.05)
    answer = await discovery.row("popular")
    assert ids(answer) == ["mb:1", "mb:2"]
    assert answer["unavailable"] == ["AniList"]

    released.set()
    monkeypatch.setattr(discovery_module, "LIST_WAIT", 5)
    assert ids(await discovery.row("popular")) == ["mb:3", "mb:1", "mb:2"]
    assert anilist.call_count == 1


@respx.mock
async def test_the_age_rating_holds_for_every_source(discovery):
    respx.get(f"{BAKA}/series/search").mock(
        return_value=data(
            series(1),
            series(2, rating="suggestive"),
            series(3, rating="erotica"),
            series(4, rating=""),
            series(5, type="novel"),
        )
    )
    # AniList calls 106 suitable for everyone; MangaBaka knows better.
    asked = respx.post(ANILIST).mock(return_value=page(media(106)))
    respx.get(f"{BAKA}/source/anilist/106").mock(
        return_value=httpx.Response(
            200, json={"data": {"series": [series(6, rating="pornographic")]}}
        )
    )
    assert ids(await discovery.row("popular")) == ["mb:1", "mb:2"]
    assert json.loads(asked.calls[0].request.content)["variables"]["isAdult"] is False

    discovery.settings.discovery_max_rating = "safe"
    assert ids(await discovery.row("popular")) == ["mb:1"]
    discovery.settings.discovery_max_rating = "pornographic"
    assert ids(await discovery.row("popular")) == [
        "mb:6",
        "mb:1",
        "mb:2",
        "mb:3",
        "mb:4",
    ]
    assert "isAdult" not in json.loads(asked.calls[-1].request.content)["variables"]


@respx.mock
@pytest.mark.parametrize("highest", ["safe", "suggestive", "erotica"])
async def test_a_first_load_hides_titles_until_their_rating_is_known(
    discovery, monkeypatch, highest
):
    discovery.settings.discovery_max_rating = highest
    answered = asyncio.Event()

    async def slow(request):
        await answered.wait()
        number = int(request.url.path.rsplit("/", 1)[1])
        rating = "pornographic" if number == 103 else "safe"
        found = series(number - 100, anilist=number, rating=rating)
        return httpx.Response(200, json={"data": {"series": [found]}})

    respx.get(f"{BAKA}/series/search").mock(return_value=data(series(1)))
    respx.post(ANILIST).mock(return_value=page(media(103), media(104)))
    respx.get(url__regex=rf"{BAKA}/source/anilist/\d+").mock(side_effect=slow)
    monkeypatch.setattr(discovery_module, "MATCH_WAIT", 0.05)
    answer = await discovery.row("popular")
    assert ids(answer) == ["mb:1"]
    assert (answer["unrated"], answer["unavailable"]) == (2, [])
    with pytest.raises(discovery_module.SourceUnavailable):
        await discovery.title("al:103")

    answered.set()
    monkeypatch.setattr(discovery_module, "MATCH_WAIT", 5)
    answer = await discovery.row("popular")
    assert ids(answer) == ["mb:1", "mb:4"]
    assert answer["unrated"] == 0
    with pytest.raises(LookupError):
        await discovery.title("al:103")


@respx.mock
async def test_without_a_limit_unmatched_titles_are_listed(discovery):
    discovery.settings.discovery_max_rating = "pornographic"
    respx.get(f"{BAKA}/series/search").mock(return_value=httpx.Response(503))
    respx.post(ANILIST).mock(return_value=page(media(103), media(104, isAdult=True)))
    answer = await discovery.row("popular")
    assert ids(answer) == ["al:103", "al:104"]
    assert answer["unrated"] == 0
    # A limit applied later, per person, must see that 103 has no rating.
    assert [card["content_rating"] for card in answer["results"]] == [
        None,
        "pornographic",
    ]


@respx.mock
async def test_an_outage_keeps_titles_already_matched(discovery, monkeypatch):
    baka = respx.get(f"{BAKA}/series/search").mock(return_value=data())
    respx.post(ANILIST).mock(return_value=page(media(103), media(104)))
    respx.get(url__regex=rf"{BAKA}/source/anilist/\d+").mock(
        side_effect=lambda request: httpx.Response(
            200,
            json={
                "data": {
                    "series": [
                        series(3, anilist=103)
                        if request.url.path.endswith("103")
                        else series(4, anilist=104, rating="erotica")
                    ]
                }
            },
        )
    )
    assert ids(await discovery.row("popular")) == ["mb:3"]
    baka.mock(return_value=httpx.Response(503))
    now = discovery_module.monotonic()
    monkeypatch.setattr(discovery_module, "monotonic", lambda: now + 7 * 3600)
    answer = await discovery.row("popular")
    assert ids(answer) == ["mb:3"]
    assert (answer["unrated"], answer["unavailable"]) == (0, ["MangaBaka"])


@respx.mock
async def test_a_genre_is_asked_by_each_catalogues_own_name(discovery):
    search = respx.get(f"{BAKA}/series/search").mock(return_value=data(series(1)))
    anilist = respx.post(ANILIST).mock(return_value=page())
    assert ids(await discovery.genre("slice_of_life")) == ["mb:1"]
    assert search.calls[0].request.url.params["genre"] == "slice_of_life"
    variables = json.loads(anilist.calls[0].request.content)["variables"]
    assert variables["genre"] == "Slice of Life"


@respx.mock
async def test_upcoming_lists_dated_volumes_in_the_enabled_languages(discovery):
    discovery.settings.search_languages = "en"
    respx.get(f"{BAKA}/works/upcoming").mock(
        return_value=data(
            work("4", "2999-02-01", series=2),
            work("9", "2999-01-01", series=1),
            work("10", "2999-01-20", series=1),
            work("5", "2999-01-01", series=3, language="fr"),
            work("6", None, series=4),
        )
    )
    batch = respx.get(f"{BAKA}/series/batch").mock(
        return_value=data(series(2), series(1))
    )
    respx.post(ANILIST).mock(return_value=page())
    answer = await discovery.row("upcoming")
    assert batch.calls[0].request.url.params.get_list("id") == ["1", "2"]
    assert ids(answer) == ["mb:1", "mb:2"]
    assert answer["results"][0]["next_volume"] == {
        "number": "9",
        "language": "en",
        "release_date": "2999-01-01",
    }


@respx.mock
async def test_similar_titles_from_both_sources(discovery):
    respx.get(f"{BAKA}/series/1").mock(
        return_value=httpx.Response(200, json={"data": series(1, anilist=101)})
    )
    respx.get(f"{BAKA}/series/1/similar").mock(
        return_value=data({"series": series(2)}, {"series": series(3, anilist=103)})
    )
    respx.post(ANILIST).mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "Media": {
                        "recommendations": {
                            "nodes": [
                                {"rating": 9, "mediaRecommendation": media(103)},
                                {"rating": 0, "mediaRecommendation": media(105)},
                                {"rating": 5, "mediaRecommendation": None},
                            ]
                        }
                    }
                }
            },
        )
    )
    assert ids(await discovery.similar("mb:1")) == ["mb:3", "mb:2"]


@respx.mock
async def test_a_title_has_its_volumes_and_relations(discovery):
    discovery.settings.search_languages = "en"
    respx.get(f"{BAKA}/series/377").mock(
        return_value=httpx.Response(
            200, json={"data": series(377, authors=["Example Author"])}
        )
    )
    works = respx.get(f"{BAKA}/series/377/works").mock(
        return_value=data(
            work("10", "2005-01-01"),
            work("2", "2004-02-01", medium="digital"),
            work("2", "2004-01-01"),
            work("1", None),
            work("1", "2010-01-01", edition="Omnibus Edition"),
            work("1", "2001-01-01", language="fr"),
        )
    )
    related = respx.get(f"{BAKA}/series/377/relationships").mock(
        return_value=data(
            {"relation_type": "sequel", "series": series(8)},
            {"relation_type": "side_story", "series": series(9, rating="erotica")},
        )
    )
    title = await discovery.title("mb:377")
    assert title["creators"] == [{"name": "Example Author", "role": "writer"}]
    assert [
        (book["edition"], book["number"], book["release_date"])
        for book in title["volumes"]
    ] == [
        ("", "1", None),
        ("", "2", "2004-01-01"),
        ("", "10", "2005-01-01"),
        ("Omnibus Edition", "1", "2010-01-01"),
    ]
    assert [(work["id"], work["relation"]) for work in title["relations"]] == [
        ("mb:8", "sequel")
    ]
    assert title["in_library"] is False
    assert related.call_count == works.call_count == 1

    await discovery.title("mb:377")
    assert related.call_count == works.call_count == 1


@respx.mock
async def test_a_title_above_the_age_rating_does_not_exist(discovery):
    respx.get(f"{BAKA}/series/5").mock(
        return_value=httpx.Response(200, json={"data": series(5, rating="erotica")})
    )
    for ask in (discovery.title, discovery.similar):
        with pytest.raises(LookupError):
            await ask("mb:5")


@respx.mock
async def test_a_title_without_its_volumes_is_still_a_title(discovery):
    respx.get(f"{BAKA}/series/1").mock(
        return_value=httpx.Response(200, json={"data": series(1)})
    )
    respx.get(f"{BAKA}/series/1/works").mock(return_value=httpx.Response(503))
    respx.get(f"{BAKA}/series/1/relationships").mock(return_value=data())
    title = await discovery.title("mb:1")
    assert title["volumes"] is None
    assert title["relations"] == []


@respx.mock
async def test_a_title_found_on_anilist_opens_as_its_mangabaka_work(discovery):
    respx.get(f"{BAKA}/source/anilist/103").mock(
        return_value=httpx.Response(
            200, json={"data": {"series": [series(3, anilist=103)]}}
        )
    )
    respx.get(url__regex=rf"{BAKA}/series/3/.*").mock(return_value=data())
    assert (await discovery.title("al:103"))["id"] == "mb:3"


def test_the_page_offers_the_genres_the_server_knows():
    page = Path(__file__).parents[1] / "frontend/src/pages/DiscoverPage.tsx"
    table = page.read_text(encoding="utf-8").split("const GENRES")[1].split("];")[0]
    assert re.findall(r'"([a-z_-]+)"', table) == list(discovery_module.GENRES)


def test_switch_and_library_state(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        auth_required=False,
        monitor_enabled=False,
        metadata_enabled=False,
    )
    app = create_app(settings)
    client = TestClient(app)
    paths = (
        "/api/discover/trending",
        "/api/discover/genres/action",
        "/api/discover/titles/mb:1",
        "/api/discover/titles/mb:1/similar",
    )
    with respx.mock:  # Off: nothing may be asked.
        assert [client.get(path).status_code for path in paths] == [404] * 4

    settings.discovery_enabled = True
    no_wait(app.state.discovery.mangabaka, app.state.discovery.anilist)
    database = app.state.discovery.database
    for manga_id, source, external_id in (
        ("one", "mangabaka", "1"),
        ("three", "anilist", "103"),
    ):
        database.upsert_manga(
            {"id": manga_id, "provider": "local", "title": "Another name"}, "en", "none"
        )
        with database.connect() as connection:
            connection.execute(
                "INSERT INTO metadata_source_record (manga_id, entity_type, source, "
                "external_id, match_confidence, data_json, raw_json, fetched_at) "
                "VALUES (?, 'series', ?, ?, 1, '{}', '{}', '2026-01-01')",
                (manga_id, source, external_id),
            )
    with respx.mock:
        respx.get(f"{BAKA}/series/search").mock(
            return_value=data(series(1), series(2), series(3, anilist=103))
        )
        respx.post(ANILIST).mock(return_value=page())
        results = client.get("/api/discover/trending").json()["results"]
        assert [
            (card["id"], card["in_library"], card["library_manga_id"])
            for card in results
        ] == [("mb:1", True, "one"), ("mb:2", False, None), ("mb:3", True, "three")]
        assert client.get("/api/system/health").json()["discovery_enabled"] is True
        respx.get(f"{BAKA}/series/7").mock(return_value=httpx.Response(503))
        assert client.get("/api/discover/titles/mb:7").status_code == 502
        assert client.get("/api/discover/everything").status_code == 422
        assert client.get("/api/discover/genres/unknown").status_code == 404
        assert client.get("/api/discover/titles/work-1/similar").status_code == 404
