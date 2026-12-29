"""Feed sync: what one cycle reads, grabs and makes up for."""

from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import respx

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.feed_sync import MAX_GRABS_PER_CYCLE, MAX_PAGES, FeedSync, WantedIndex
from tankarr.prowlarr import FEED_PAGE_SIZE, ProwlarrClient, ProwlarrError
from tankarr.release_decision import SeriesWanted

URL = "http://prowlarr.test:9696"


def item(indexer: int, name: str) -> dict[str, Any]:
    return {
        "title": name,
        "guid": f"{indexer}:{name}",
        "protocol": "torrent",
        "indexerId": indexer,
        "indexer": f"Indexer {indexer}",
        "infoHash": hashlib.sha1(name.encode(), usedforsecurity=False).hexdigest(),
        "downloadUrl": f"{URL}/{indexer}/download?link=x",
        "size": 30_000_000,
        "seeders": 5,
        "categories": [{"id": 7030, "name": "Comics"}],
    }


class Installation:
    """The feed with a real database and Prowlarr client; the rest recorded."""

    def __init__(self, tmp_path, *wanted: SeriesWanted, indexers: int = 1):
        self.database = Database(tmp_path / "db.sqlite3")
        self.database.initialize()
        self.settings = Settings(
            data_dir=tmp_path,
            library_dir=tmp_path,
            prowlarr_enabled=True,
            prowlarr_url=URL,
            prowlarr_api_key="fixture-key",
            feed_sync_enabled=True,
        )
        self.wanted = {series.manga_id: series for series in wanted}
        #: Newest first, per indexer, as a real one lists them.
        self.feeds: dict[int, list[dict]] = {n + 1: [] for n in range(indexers)}
        self.suspended: set[int] = set()
        self.pages = True
        self.down = False
        self.requests: list[httpx.QueryParams] = []
        self.grabs: list[str] = []
        self.searches: list[str] = []
        self.history: dict[str, dict] = {}
        self.pass_running = False
        self.restart()

    def restart(self) -> None:
        async def search_wanted_series(manga_id, *, trigger, asked_since):
            assert trigger == "feed_gap" and asked_since.tzinfo
            self.searches.append(manga_id)

        async def grab(manga_id, provider, release_id):
            self.grabs.append(self.titles[release_id])
            return {"id": 1}

        def prepare(manga_id, releases):
            for release in releases:
                self.titles[release["id"]] = release["title"]
                release["download"] = self.history.get(release["title"])
                release["blocklisted"] = None
            return releases

        self.titles: dict[str, str] = {}
        entries = [
            {"manga": {"id": key, "title": key, "preferred_language": "en"}}
            for key in self.wanted
        ]
        owner = self

        class Monitor:
            settings = self.settings
            hunting: set[str] = set()
            service = SimpleNamespace(
                assert_mutations_allowed=lambda: None, list_wanted=lambda: entries
            )

            @property
            def wanted_search_running(self):
                return owner.pass_running

            def _hunt_titles(self, manga):
                return owner.wanted[manga["id"]].titles

            def series_wanted(self, manga_id, entry):
                return owner.wanted[manga_id]

            def _queue_indexer_reviews(self, manga_id, releases):
                pass

            def replaceable_series(self):
                return {}

        monitor = Monitor()
        monitor.search_wanted_series = search_wanted_series
        database = SimpleNamespace(
            **{
                name: getattr(self.database, name)
                for name in (
                    "get_setting_overrides",
                    "save_setting",
                    "feed_indexers",
                    "known_feed_keys",
                    "record_feed_releases",
                    "list_indexer_offers",
                    "profile_for",
                    "connect",
                )
            },
            update_torrent_download=lambda *_args, **_values: None,
            record_wanted_attempt=lambda *_args, **_values: None,
        )
        self.feed = FeedSync(
            database,
            monitor,
            SimpleNamespace(grab=grab, prepare=prepare),
            ProwlarrClient(self.settings),
        )

    def answer(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/indexer":
            return httpx.Response(
                200,
                json=[
                    {"id": n, "name": f"Indexer {n}", "enable": True}
                    for n in self.feeds
                ],
            )
        if path == "/api/v1/indexerstatus":
            return httpx.Response(
                200,
                json=[
                    {"indexerId": n, "disabledTill": "2999-01-01T00:00:00Z"}
                    for n in self.suspended
                ],
            )
        assert path == "/api/v1/search"
        self.requests.append(request.url.params)
        if self.down:
            return httpx.Response(429)
        offset = int(request.url.params["offset"]) if self.pages else 0
        return httpx.Response(
            200,
            json=[
                row
                for n in map(int, request.url.params.get_list("indexerIds"))
                if n not in self.suspended
                for row in self.feeds[n][offset : offset + FEED_PAGE_SIZE]
            ],
        )

    def post(self, *names: str, indexer: int = 1) -> None:
        for name in names:
            self.feeds[indexer].insert(0, item(indexer, name))

    def post_others(self, count: int, *, indexer: int = 1) -> None:
        start = len(self.feeds[indexer])
        self.post(
            *(f"Unrelated {start + n} v01" for n in range(count)), indexer=indexer
        )

    def cycle(self) -> dict[str, Any]:
        with respx.mock() as router:
            router.route(url__startswith=URL).mock(side_effect=self.answer)
            return asyncio.run(self.feed.run_once())


def series(name: str, *volumes: int, **extra) -> SeriesWanted:
    return SeriesWanted(
        manga_id=name, titles=(name,), volumes=frozenset(volumes), **extra
    )


def test_a_wanted_book_is_grabbed_once_and_the_rest_left_alone(tmp_path):
    home = Installation(tmp_path, series("River Birds", 2, 3))
    home.post_others(3)
    assert home.cycle()["grabbed"] == []
    home.post(
        "River Birds v01 (Digital)",
        "River Birds v03 (Digital) (GroupA)",
        "River Birds v03 (Digital) (GroupB)",
    )
    result = home.cycle()
    # Two posts of the same book are a choice, not two downloads.
    assert len(result["grabbed"]) == 1 and home.grabs[0].startswith("River Birds v03")
    assert (result["requests"], result["new"], result["gaps"]) == (1, 3, [])


def test_a_release_two_wanted_series_could_claim_is_not_taken(tmp_path):
    first, second = series("River Birds", 1), series("Other", 1)
    second = SeriesWanted(**{**vars(second), "titles": ("River Birds",)})
    home = Installation(tmp_path, first, second)
    home.post("River Birds v01 (Digital)")
    assert home.cycle()["grabbed"] == []


def test_what_exceeds_the_grabs_of_one_read_is_searched_for(tmp_path):
    names = [f"Work Number{n}x" for n in range(MAX_GRABS_PER_CYCLE + 5)]
    home = Installation(
        tmp_path, *(series(name, 1) for name in names), series("River Birds", 1)
    )
    home.post_others(10)
    home.cycle()
    home.post(*(f"{name} v01 (Digital)" for name in names))
    home.post_others(FEED_PAGE_SIZE + 10)  # the wanted ones are on page 2
    home.cycle()
    assert len(home.grabs) == MAX_GRABS_PER_CYCLE
    taken = {title.removesuffix(" v01 (Digital)") for title in home.grabs}
    for _ in range(3):
        home.restart()  # what is still to be searched for survives this
        home.cycle()
    # Only those, and each once.
    assert sorted(home.searches) == sorted(set(names) - taken)
    assert len(home.grabs) == MAX_GRABS_PER_CYCLE


def test_a_release_that_was_tried_before_is_left_to_the_wanted_search(tmp_path):
    home = Installation(tmp_path, series("River Birds", 1))
    home.post("River Birds v01 (Digital)")
    home.history = {"River Birds v01 (Digital)": {"retryable": True}}
    assert home.cycle()["grabbed"] == []


def test_older_pages_are_read_back_to_the_last_known_release(tmp_path):
    home = Installation(tmp_path, series("River Birds", 1), indexers=2)
    for indexer in (1, 2):
        home.post_others(120, indexer=indexer)
    assert home.cycle()["requests"] == 1  # a first read starts here
    home.restart()  # what was seen survives
    home.post("River Birds v01 (Digital)")
    home.post_others(150)
    home.requests.clear()
    result = home.cycle()
    assert home.grabs == ["River Birds v01 (Digital)"]
    assert result["gaps"] == [] and home.searches == []
    # Only the indexer that was behind is asked for its older page.
    assert [r["indexerIds"] for r in home.requests] == ["1", "2", "1"]


@pytest.mark.parametrize("pages", [True, False])
def test_a_gap_is_made_up_for_by_searching_a_few_series_per_cycle(tmp_path, pages):
    names = [f"Work {letter}" for letter in "ABCDE"]
    home = Installation(tmp_path, *(series(name, 1) for name in names))
    home.pages = pages  # some indexers have no older page
    home.post_others(10)
    home.cycle()
    home.post_others(FEED_PAGE_SIZE * (MAX_PAGES + 1))
    home.pass_running = True
    home.requests.clear()
    result = home.cycle()
    assert result["gaps"] == ["Indexer 1"]
    assert len(home.requests) == (MAX_PAGES if pages else 2)
    # A Wanted pass asks already; its searches are not doubled.
    assert home.searches == []
    home.pass_running = False
    home.restart()
    home.cycle()
    assert home.searches == names[:3]
    home.cycle()
    home.cycle()
    assert home.searches == names  # each once, then the gap is closed


def test_a_gap_at_every_read_still_reaches_every_series(tmp_path):
    """Each read had a gap: the list restarted and later series were never
    asked. They are asked in turn, then the earlier ones once more."""

    names = [f"Work {letter}" for letter in "ABCDE"]
    home = Installation(tmp_path, *(series(name, 1) for name in names))
    home.post_others(10)
    home.cycle()
    for _ in range(2):
        home.post_others(FEED_PAGE_SIZE * (MAX_PAGES + 1))
        assert home.cycle()["gaps"] == ["Indexer 1"]
    assert home.searches == names
    home.cycle()  # the list is done; the later gap starts it once more
    home.cycle()
    assert home.searches[len(names) :] == names[:3]


def test_a_suspended_indexer_is_named_and_its_absence_is_a_gap_later(tmp_path):
    home = Installation(tmp_path, series("Work A", 1), indexers=2)
    for indexer in (1, 2):
        home.post_others(5, indexer=indexer)
    home.cycle()
    home.suspended = {2}
    home.pages = False
    result = home.cycle()
    assert result["unavailable"] == ["Indexer 2"] and result["gaps"] == []
    assert "Indexer 2" in home.feed.status()["last_error"]
    home.suspended = set()
    home.post_others(FEED_PAGE_SIZE, indexer=2)
    assert home.cycle()["gaps"] == ["Indexer 2"]
    assert home.searches == ["Work A"]
    assert home.feed.status()["last_error"] is None


def test_a_failure_is_shown_and_lengthens_the_pause(tmp_path):
    home = Installation(tmp_path, series("Work A", 1))
    home.down = True
    pauses = []
    for _ in range(2):
        with pytest.raises(ProwlarrError):
            home.cycle()
        pauses.append(home.feed._seconds_until_due())
    assert home.feed.status()["last_error"]
    assert "fixture-key" not in home.feed.status()["last_error"]
    assert 1700 < pauses[0] < 1801 and 3500 < pauses[1] < 3601
    home.down = False
    home.cycle()
    assert home.feed.status()["last_error"] is None
    assert home.feed._seconds_until_due() < 901


def test_the_cost_of_a_cycle_does_not_depend_on_the_library(tmp_path):
    home = Installation(tmp_path, *(series(f"Work {n}", 1) for n in range(300)))
    home.post_others(20)
    home.cycle()
    home.post_others(20)
    home.requests.clear()
    home.cycle()
    assert len(home.requests) == 1


def test_the_index_finds_a_title_anywhere_in_a_release_name():
    index = WantedIndex(
        {"a": ["The River Birds"], "b": ["River"], "c": ["Birds v2"], "d": ["鳥"]}
    )
    assert index.lookup("[Group] River.Birds.v03") == {"a", "b"}
    assert index.lookup("The River Birds v03") == {"a", "b"}
    assert index.lookup("Riverbirds v03") == set()


def test_the_feed_is_off_by_default(tmp_path):
    settings = Settings(data_dir=tmp_path, library_dir=tmp_path)
    assert settings.feed_sync_enabled is False


def test_an_older_database_gains_the_table_and_keeps_its_data(tmp_path):
    database = Database(tmp_path / "db.sqlite3")
    database.initialize()
    database.save_setting("kept", "yes")
    with database.connect() as connection:
        connection.execute("DROP TABLE seen_release")
        connection.execute("PRAGMA user_version=16")
    database.initialize()
    database.record_feed_releases({7: ["a"]})
    assert database.known_feed_keys({7: ["a", "b"], 8: ["a"]}) == {(7, "a")}
    assert database.get_setting_overrides()["kept"] == "yes"
