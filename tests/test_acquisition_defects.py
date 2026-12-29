"""Wrong, duplicate, missed and delayed grabs of one Wanted pass."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.monitor import ReleaseMonitor
from tankarr.prowlarr import SearchResults
from tankarr.search_cadence import SearchState
from tankarr.search_memo import MAX_QUERIES_PER_SERIES, current_memo, remembers_searches
from tankarr.torrents import TorrentManager
from tankarr.volume_hunt import MAX_VOLUME_QUERIES_PER_PASS
from tests.test_monitor import FakeService, RecordingWorker, chapter, seed_orphan
from tests.test_torrents import (
    FakeMetadata,
    FakeProwlarr,
    FakeQBitTorrent,
    FakeSAB,
    SuccessfulImporter,
    seed,
)
from tests.test_torrents import FakeService as TorrentService
from tests.test_torrents import release as nyaa_release


def release(info_hash: str = "d" * 40) -> dict:
    magnet = f"magnet:?xt=urn:btih:{info_hash}"
    return {
        **nyaa_release(info_hash=info_hash),
        "id": f"10-{info_hash}",
        "provider": "prowlarr",
        "download_ref": magnet,
    }


def offer(title: str, ident: str) -> dict:
    return {
        "id": ident,
        "provider": "prowlarr",
        "protocol": "usenet",
        "title": title,
        "size_bytes": 200 * 1024 * 1024,
        "seeders": 0,
        "match_score": 100,
    }


class Indexers:
    """Answers per query, and records what was asked and grabbed."""

    direct_available = False
    prowlarr = SimpleNamespace(enabled=True, configured=True)

    def __init__(self, answers=lambda query: [], received: int | None = None):
        self.answers = answers
        self.received = received
        self.queries: list[str] = []
        self.grabbed: list[str] = []

    async def search(self, manga_id: str, query: str, **_kwargs) -> dict:
        self.queries.append(query)
        results = self.answers(query)
        received = self.received if self.received is not None else len(results)
        return {"results": results, "errors": [], "received": received}

    async def grab(self, manga_id: str, provider: str, release_id: str) -> dict:
        self.grabbed.append(release_id)
        return {"id": len(self.grabbed)}


@pytest.fixture
def monitor(tmp_path: Path, monkeypatch) -> ReleaseMonitor:
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed_orphan(database, "m")
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    service = FakeService(database, [])
    service.settings = settings  # type: ignore[attr-defined]
    result = ReleaseMonitor(
        settings,
        database,
        service,  # type: ignore[arg-type]
        RecordingWorker(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        result, "_hunt_titles", lambda _manga: ["Dominion", "Dominion Tank Police"]
    )
    return result


@pytest.mark.asyncio
async def test_a_pack_found_by_one_title_is_not_grabbed_again_by_the_next(monitor):
    def answers(query: str) -> list[dict]:
        if "Tank" in query:
            return [
                offer(f"Dominion Tank Police v{n:02d} (Digital)", f"single-{n}")
                for n in range(1, 7)
            ]
        return [offer("Dominion v01-05 (Digital) (Shirow)", "pack")]

    monitor.torrents = Indexers(answers)
    monitor._creators_for = lambda _manga_id: ("Masamune Shirow",)
    monitor._volume_count_for = lambda _manga_id: 6
    hunted = await monitor._hunt_books(
        {"id": "m", "title": "Dominion"}, {}, [1, 2, 3, 4, 5, 6]
    )
    assert monitor.torrents.grabbed == ["pack", "single-6"]
    assert [book["volumes"] for book in hunted["grabbed"]] == [[1, 2, 3, 4, 5], [6]]


@pytest.mark.asyncio
async def test_an_empty_hunt_asks_each_title_once_not_every_book(monitor):
    monitor.torrents = Indexers()
    await monitor._hunt_books(
        {"id": "m", "title": "Dominion"},
        {"publisher": "Dark Horse"},
        list(range(1, 11)),
    )
    assert monitor.torrents.queries == [
        "Dominion Dark Horse",
        "Dominion",
        "Dominion Tank Police Dark Horse",
        "Dominion Tank Police",
    ]


@pytest.mark.asyncio
async def test_a_buried_hunt_spreads_a_bounded_number_of_book_queries(
    monitor, monkeypatch
):
    monkeypatch.setattr("tankarr.volume_hunt.randrange", lambda _count: 6)
    # The indexers answer the title, but nothing usable is in the answer.
    monitor.torrents = Indexers(received=75)
    await monitor._hunt_books({"id": "m", "title": "Dominion"}, {}, list(range(1, 11)))
    queries = monitor.torrents.queries
    assert len(queries) == 2 + MAX_VOLUME_QUERIES_PER_PASS
    # It starts at a different book each time, so the last ones get a turn.
    assert "Dominion v07" in queries and "Dominion Tank Police v10" in queries
    assert "Dominion Vol 1" in queries and "Dominion v01" not in queries


class Prowlarr:
    enabled = True
    configured = True

    def __init__(self, results=(), **evidence):
        self.results = list(results)
        self.evidence = {"discarded": {}, "unavailable": [], "received": 0} | evidence
        self.queries: list[str] = []

    async def search(self, query, language, limit=50):
        self.queries.append(query)
        return SearchResults([dict(item) for item in self.results], **self.evidence)

    async def resolve_download(self, download_ref, _expected_hash):
        return "magnet", download_ref


def torrent_manager(tmp_path: Path, prowlarr, qbit=None, sab=None) -> TorrentManager:
    database = Database(tmp_path / "torrents.sqlite3")
    database.initialize()
    seed(database)
    content = tmp_path / "download"
    content.mkdir(exist_ok=True)
    return TorrentManager(
        database,
        TorrentService(tmp_path),
        SuccessfulImporter(),
        FakeMetadata(),
        prowlarr,
        qbit or FakeQBitTorrent(content),
        sabnzbd=sab,
    )


@pytest.mark.asyncio
async def test_a_pass_repeats_no_question_until_a_grab_changes_the_answer(tmp_path):
    prowlarr = Prowlarr([release()], received=1)
    manager = torrent_manager(tmp_path, prowlarr)

    @remembers_searches
    async def wanted_pass():
        first = await manager.search("kamui", "Kamui VIZ", limit=75)
        first["results"][0]["_review"] = "a picker's note"
        again = await manager.search("kamui", "kamui viz", limit=75)
        assert "_review" not in again["results"][0]
        assert len(prowlarr.queries) == 1 and current_memo().queries == 1
        await manager.grab("kamui", "prowlarr", release()["id"])
        after = await manager.search("kamui", "Kamui VIZ", limit=75)
        assert after["results"][0]["download"] is not None

    await wanted_pass()
    assert len(prowlarr.queries) == 2
    # Outside a pass, a person's search always goes to the indexers.
    await manager.search("kamui", "Kamui VIZ", limit=75)
    await manager.search("kamui", "Kamui VIZ", limit=75)
    assert len(prowlarr.queries) == 4


@pytest.mark.asyncio
async def test_an_outage_is_reported_and_never_remembered(tmp_path):
    prowlarr = Prowlarr(unavailable=["Nyaa.si"], discarded={"not in English": 3})
    manager = torrent_manager(tmp_path, prowlarr)

    @remembers_searches
    async def wanted_pass():
        result = await manager.search("kamui", "Kamui")
        assert "Nyaa.si is unavailable" in result["errors"][0]["error"]
        assert result["discarded"] == {"not in English": 3}
        assert current_memo().failed
        await manager.search("kamui", "Kamui")

    await wanted_pass()
    assert len(prowlarr.queries) == 2


@pytest.mark.asyncio
async def test_the_combined_search_keeps_usenet_beside_seeded_torrents(tmp_path):
    torrents = [
        {**release(info_hash=f"{n:040x}"), "id": f"t{n}", "seeders": 90}
        for n in range(1, 9)
    ]
    nzb = {
        **release(info_hash="f" * 40),
        "id": "nzb",
        "protocol": "usenet",
        "seeders": 0,
    }
    manager = torrent_manager(tmp_path, Prowlarr([*torrents, nzb], received=9))
    result = await manager.search("kamui", "Kamui", limit=5)
    assert [item["id"] for item in result["results"]].count("nzb") == 1
    assert len(result["results"]) == 6
    assert result["discarded"] == {"over the result limit": 3}


@pytest.mark.asyncio
async def test_usenet_imports_while_qbittorrent_is_unreachable(tmp_path):
    sab = FakeSAB(tmp_path / "download")
    qbit = FakeQBitTorrent(tmp_path / "download")
    asked: list[str] = []

    async def refused(info_hash):
        asked.append(info_hash)
        raise httpx.ConnectError("refused")

    qbit.torrent_info = refused
    manager = torrent_manager(tmp_path, FakeProwlarr(), qbit, sab)
    database = manager.database
    nzb = database.create_torrent_download("kamui", release(info_hash="a" * 40))
    database.set_torrent_download_protocol(nzb["id"], "usenet")
    database.update_torrent_download(nzb["id"], status="queued", client_id="nzo")
    for digit in "bc":  # newer jobs are polled first
        database.create_torrent_download("kamui", release(info_hash=digit * 40))
    sab.state = {
        "where": "history",
        "status": "Completed",
        "cat": "tankarr",
        "storage": "/data/downloads/usenet/tankarr/Kamui v01",
    }

    with pytest.raises(httpx.ConnectError):
        await manager.poll_once()
    assert database.get_torrent_download(nzb["id"])["status"] == "imported"
    assert len(asked) == 1  # one timeout, not one per torrent


@pytest.mark.asyncio
async def test_a_chapter_found_before_a_refresh_timeout_is_queued(tmp_path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(
        {"id": "slow", "title": "Slow", "status": "ongoing", "provider": "mangadex"},
        "en",
        "future",
    )
    service = FakeService(
        database,
        [[chapter("c1", "1")], [chapter("c1", "1"), chapter("c2", "2")]],
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
    ).model_copy(update={"monitor_series_timeout_seconds": 0.1})
    worker = RecordingWorker()
    monitor = ReleaseMonitor(settings, database, service, worker)  # type: ignore[arg-type]
    await monitor.refresh_one("slow")
    assert worker.enqueued == []  # the baseline is not downloaded

    class SlowSources:
        async def refresh_mappings(self, manga_id, *, stored_new, **_kwargs):
            stored = database.upsert_chapters(
                manga_id,
                [chapter("c1", "1"), chapter("c2", "2"), chapter("c3", "3")],
            )
            stored_new.extend(stored["new_chapter_ids"])
            await asyncio.sleep(5)

    monitor.release_sources = SlowSources()  # type: ignore[assignment]
    item = {
        "id": "slow",
        "hot": True,
        "monitor_mode": "future",
        "monitor_initialized": True,
    }
    result = await monitor._refresh_budget([item])
    assert "TimeoutError" in result["errors"][0]["error"]
    assert result["queued"] == 2
    assert {job["chapter_id"] for job in database.list_jobs()} == {"c2", "c3"}
    assert monitor._unqueued_new == {}


def test_a_slot_no_pass_has_seen_wakes_a_resting_series(monitor):
    database = monitor.database
    states = {
        "m": SearchState("m", next_search_at=datetime.now(UTC) + timedelta(days=30))
    }
    entry = {"manga": {"id": "m"}, "chapters": [{"id": "x", "volume": "7"}]}
    assert monitor._new_wanted_slots([entry], states) == {"m": ["volume:7"]}
    assert monitor._new_wanted_slots([entry], {}) == {}
    database.record_wanted_attempt(
        "m", "volume:7", channel="sources", outcome="not_offered"
    )
    assert monitor._new_wanted_slots([entry], states) == {}


@pytest.mark.asyncio
async def test_a_series_that_always_fails_still_backs_off(monitor, monkeypatch):
    database = monitor.database
    entry = {
        "manga": database.get_manga("m"),
        "chapters": [{"id": "x", "volume": "7", "chapter": None}],
    }
    monitor.service.list_wanted = lambda: [entry]
    database.save_wanted_search_state(
        SearchState("m", next_search_at=datetime.now(UTC) + timedelta(days=30))
    )

    async def broken(*_args, **_kwargs):
        raise RuntimeError("broken series")

    monkeypatch.setattr(monitor, "queue_missing", broken)
    first = await monitor._search_wanted_holding(trigger="scheduled")
    assert first["series"] == 1
    assert "broken series" in first["errors"][0]["error"]
    second = await monitor._search_wanted_holding(trigger="scheduled")
    assert second["series"] == 0


@pytest.mark.asyncio
async def test_a_backlog_stops_at_the_series_query_budget(monitor):
    asked: list[str] = []

    async def one_chapter(_manga, row):
        asked.append(str(row["chapter"]))
        current_memo().queries += 2
        return {"grabbed": 0}

    monitor.torrents = Indexers()
    monitor._recover_one_chapter = one_chapter
    rows = [
        {"id": f"e{n}", "chapter": str(n), "volume": None, "expected": True}
        for n in range(1, 61)
    ]
    entry = {"manga": {"id": "m"}, "chapters": rows}
    await remembers_searches(monitor.recover_wanted_slots)(entry)
    assert len(asked) == MAX_QUERIES_PER_SERIES // 2
    assert asked[0] == "60"


def test_a_failed_upgrade_grabbed_again_by_hand_replaces_nothing(tmp_path):
    manager = torrent_manager(tmp_path, FakeProwlarr(), FakeQBitTorrent(tmp_path))
    database = manager.database
    first = database.create_torrent_download("kamui", release())
    database.update_torrent_download(
        first["id"],
        status="failed",
        client_id="old-client",
        content_path=tmp_path / "old",
        replaces={"kamui-v01": "/library/Kamui v01.cbz"},
    )
    assert database.get_torrent_download(first["id"])["replaces"]
    again = database.create_torrent_download("kamui", release())
    assert again["id"] == first["id"]
    reused = database.get_torrent_download(first["id"])
    # The earlier attempt's promise to replace an owned book is gone.
    assert reused["replaces"] is None
    assert reused["client_id"] is None
    assert reused["content_path"] is None
