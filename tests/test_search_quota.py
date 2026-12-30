"""Indexers with short pages (#356) and small daily limits (#360)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
import respx
from httpx import Response

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.prowlarr import ProwlarrClient, ProwlarrError
from tankarr.search_quota import STATE_SETTING, SearchQuota, searching_by_hand
from tankarr.wanted_recovery import ERROR
from tests.test_acquisition_defects import monitor as monitor  # noqa: F401
from tests.test_prowlarr import BASE_URL, torrent
from tests.test_torrents import _seeded_manager


class Prowlarr:
    """Two indexers behind a mocked Prowlarr: 10 "Small" and 12 "Large"."""

    def __init__(self, limits: dict[int, dict] | None = None) -> None:
        self.rows = {10: 0, 12: 0}
        self.queries: list[dict] = []
        self.stats_asked: list[dict] = []
        self.asked = 0
        names = {10: "Small", 12: "Large"}
        respx.get(f"{BASE_URL}/api/v1/indexer").mock(
            return_value=Response(
                200,
                json=[
                    {
                        "id": key,
                        "name": name,
                        "enable": True,
                        "priority": 25,
                        "fields": [
                            {"name": f"baseSettings.{field}", "value": value}
                            for field, value in (limits or {}).get(key, {}).items()
                        ],
                    }
                    for key, name in names.items()
                ],
            )
        )
        respx.get(f"{BASE_URL}/api/v1/indexerstatus").mock(
            return_value=Response(200, json=[])
        )
        respx.get(f"{BASE_URL}/api/v1/search").mock(side_effect=self._search)
        respx.get(f"{BASE_URL}/api/v1/indexerstats").mock(side_effect=self._stats)
        self.settings = Settings(
            prowlarr_enabled=True,
            prowlarr_url=BASE_URL,
            prowlarr_api_key="secret-api-key",
        )
        self.client = ProwlarrClient(self.settings)

    def _search(self, request: httpx.Request) -> Response:
        self.asked += 1
        [indexer] = request.url.params.get_list("indexerIds")
        count = self.rows[int(indexer)]
        return Response(
            200, json=[torrent(n, indexerId=int(indexer)) for n in range(count)]
        )

    def _stats(self, request: httpx.Request) -> Response:
        self.stats_asked.append(dict(request.url.params))
        return Response(200, json={"indexers": self.queries})

    async def complete(self, small: int, large: int = 0, limit: int = 75) -> bool:
        self.rows = {10: small, 12: large}
        return (await self.client.search("Example", limit=limit)).complete


@pytest.mark.asyncio
@respx.mock
async def test_the_page_of_each_indexer_tells_whether_an_answer_is_complete():
    prowlarr = Prowlarr()
    assert await prowlarr.complete(0)
    assert await prowlarr.complete(9, 9)
    # As long as nothing longer was seen this may be a whole page.
    assert not await prowlarr.complete(20)
    assert not await prowlarr.complete(0, 30)
    # Prowlarr leaves out rows of other categories: 15 of 25 is a page too.
    assert not await prowlarr.complete(25)
    assert not await prowlarr.complete(15)
    assert await prowlarr.complete(12)
    # The long pages of one indexer say nothing about the other.
    assert not await prowlarr.complete(0, 75)
    assert await prowlarr.complete(0, 30)
    assert not await prowlarr.complete(20, 30)
    # Fewer rows were asked for than a page has.
    assert not await prowlarr.complete(0, 30, limit=40)


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize(("unit", "hours"), [(0, 24), (1, 1), (None, 24)])
async def test_a_spent_query_limit_is_not_an_empty_answer(unit, hours):
    prowlarr = Prowlarr({10: {"queryLimit": 100, "limitsUnit": unit}})
    prowlarr.queries = [
        {"indexerId": 10, "numberOfQueries": 60, "numberOfRssQueries": 40},
        {"indexerId": 12, "numberOfQueries": 5000},
    ]
    found = await prowlarr.client.search("Example")
    assert found.unavailable == ["Small (query limit reached)"]
    [asked] = prowlarr.stats_asked
    assert asked["indexers"] == "10"
    since = datetime.fromisoformat(asked["startDate"])
    age = datetime.now(UTC) - since
    assert timedelta(hours=hours) <= age < timedelta(hours=hours, minutes=1)

    # Room left: nobody has it.
    prowlarr.queries[0]["numberOfRssQueries"] = 39
    assert (await prowlarr.client.search("Example")).unavailable == []


@pytest.mark.asyncio
@respx.mock
async def test_the_statistics_are_only_read_when_they_can_matter():
    # No limit is set, or the limited indexer did answer.
    prowlarr = Prowlarr()
    await prowlarr.client.search("Example")
    limited = Prowlarr({10: {"queryLimit": 100}, 12: {"queryLimit": None}})
    limited.queries = [{"indexerId": 10, "numberOfQueries": 100}]
    limited.rows = {10: 1, 12: 0}
    assert (await limited.client.search("Example")).unavailable == []
    assert prowlarr.stats_asked == limited.stats_asked == []


@pytest.mark.asyncio
@respx.mock
async def test_every_limit_spent_is_a_failed_search():
    prowlarr = Prowlarr({10: {"queryLimit": 5}, 12: {"queryLimit": 5}})
    prowlarr.queries = [
        {"indexerId": key, "numberOfQueries": 5} for key in prowlarr.rows
    ]
    with pytest.raises(ProwlarrError, match="query limit reached"):
        await prowlarr.client.search("Example")


@pytest.mark.asyncio
@respx.mock
async def test_statistics_that_cannot_be_read_change_nothing():
    prowlarr = Prowlarr({10: {"queryLimit": 5}})
    respx.get(f"{BASE_URL}/api/v1/indexerstats").mock(return_value=Response(500))
    assert (await prowlarr.client.search("Example")).unavailable == []


@pytest.mark.asyncio
@respx.mock
async def test_automatic_searches_wait_at_the_daily_limit(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    prowlarr = Prowlarr()
    prowlarr.settings.prowlarr_daily_searches = 2
    prowlarr.client.quota = SearchQuota(database, prowlarr.settings)
    await prowlarr.client.search("Example")
    with searching_by_hand():
        await prowlarr.client.search("Example")
    asked = prowlarr.asked
    with pytest.raises(ProwlarrError, match="limit of 2 indexer searches"):
        await prowlarr.client.search("Example")
    assert prowlarr.asked == asked
    # A person is not refused, and a restart does not forget the count.
    with searching_by_hand():
        await prowlarr.client.search("Example")
    assert not SearchQuota(database, prowlarr.settings).take()
    # The next day.
    [(hour, count)] = json.loads(
        database.get_setting_overrides()[STATE_SETTING]
    ).items()
    assert count == 3
    past = (datetime.fromisoformat(hour) - timedelta(hours=26)).isoformat()
    database.save_setting(STATE_SETTING, json.dumps({past: 3}))
    assert SearchQuota(database, prowlarr.settings).take()


def test_without_a_limit_nothing_is_counted():
    quota = SearchQuota(None, SimpleNamespace(prowlarr_daily_searches=0))
    assert all(quota.take() for _ in range(5))


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("limited_by", ["tankarr", "prowlarr"])
async def test_a_spent_limit_leaves_the_slot_open(monitor, tmp_path, limited_by):  # noqa: F811
    """It counted as "nobody has it", and was not asked again for seven days."""

    prowlarr = Prowlarr({10: {"queryLimit": 100}})
    if limited_by == "tankarr":
        prowlarr.settings.prowlarr_daily_searches = 1
        quota = SearchQuota(monitor.database, prowlarr.settings)
        assert quota.take()
        prowlarr.client.quota = quota
    else:
        prowlarr.queries = [{"indexerId": 10, "numberOfQueries": 100}]
    _database, _qbit, manager, _job = _seeded_manager(tmp_path / "torrents", "seed")
    manager.database = monitor.database
    manager.prowlarr = prowlarr.client
    monitor.torrents = manager
    monitor.database.update_manga("m", {"category_override": "comic"})
    manga = {**monitor.database.get_manga("m"), "title": "Harbor (2016)", "year": 2016}
    row = {"id": "x", "chapter": "1"}
    assert await monitor._recover_one_chapter(manga, row) == {"grabbed": 0}
    attempts = monitor.database.wanted_attempts("m")["chapter:1"]
    [attempt] = [item for item in attempts if item["channel"] == "indexer_chapter"]
    assert attempt["outcome"] == ERROR and "limit" in attempt["detail"]
