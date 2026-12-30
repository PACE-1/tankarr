"""Delays, the releases that wait for them, and v2 or repack replacements."""

from __future__ import annotations

import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from httpx import Response

from tankarr import feed_sync, pending_releases
from tankarr.chapter_map import MapEntry
from tankarr.database import Database
from tankarr.feed_sync import FeedSync
from tankarr.release_decision import SeriesWanted
from tankarr.release_upgrade import (
    Held,
    decide_upgrade,
    release_group,
    release_revision,
)
from tests.test_deletion import manga
from tests.test_end_to_end_chain import PAGES, TITLE, Chain, catalogue_work
from tests.test_quality_upgrades import other_book

FIRST = f"{TITLE} v01 (2021) (Group)"
BETTER = f"{TITLE} v01 (2021) (Digital) (Group)"


@pytest.fixture(autouse=True)
def look_often(monkeypatch):
    monkeypatch.setattr(pending_releases, "CHECK_SECONDS", 0.2)


def delayed(tmp_path: Path) -> Chain:
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {
        "torrent_delay_minutes": 60,
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
    }
    return chain


def waiting(chain: Chain) -> list[str]:
    return sorted(item["title"] for item in chain.get("/api/pending-releases"))


def an_hour_passes(chain: Chain, title: str) -> None:
    """For this release only: found one hour earlier than it was."""

    with chain.database.connect() as connection:
        connection.execute(
            "UPDATE pending_release SET release_json=json_set(release_json, "
            "'$.found_at', '2000-01-01T00:00:00+00:00') "
            "WHERE json_extract(release_json, '$.title')=?",
            (title,),
        )


def later_reads(chain: Chain) -> None:
    asked = len(chain.network.queries)
    chain.wait("later reads", lambda: len(chain.network.queries) > asked + 2)


def wait_for_a_search_to_find(chain: Chain, title: str) -> None:
    def found() -> bool:
        chain.let_a_week_pass()
        return waiting(chain) == [title]

    chain.wait(f"a search that finds {title}", found)


def test_the_best_waiting_release_is_taken_when_the_first_is_due(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("the first release", lambda: waiting(chain) == [FIRST])
        listed = chain.client.get("/api/pending-releases")
        assert listed.json()[0]["volumes"] == [1]
        # The reference that downloads it stays on the server.
        assert "download?link" not in listed.text and "magnet" not in listed.text
        chain.wait_until_wanted(("1", None))

    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.wait("both", lambda: waiting(chain) == sorted([FIRST, BETTER]))
        assert chain.network.grabs == []
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(BETTER, "imported")
        chain.wait("an empty list", lambda: not waiting(chain))
        assert chain.network.grabs == [BETTER]


def test_a_waiting_release_can_be_dropped_or_grabbed_by_hand(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain))
        rows = {
            item["title"]: item["id"] for item in chain.get("/api/pending-releases")
        }
        # Only the best of one search waits, not everything it found.
        assert list(rows) == [BETTER]
        path = f"/api/pending-releases/{rows[BETTER]}"
        assert chain.client.delete(path).status_code == 204
        assert chain.client.delete(path).status_code == 404
        assert chain.client.post(f"{path}/grab").status_code == 404

        # Later reads of the feed still find it. The next best waits instead.
        chain.wait("the other one", lambda: waiting(chain) == [FIRST])
        later_reads(chain)
        assert waiting(chain) == [FIRST] and chain.network.grabs == []

        (row,) = chain.get("/api/pending-releases")
        grabbed = chain.client.post(f"/api/pending-releases/{row['id']}/grab")
        assert grabbed.status_code == 200, grabbed.text
        chain.wait_for_status(FIRST, "imported")
        assert waiting(chain) == []


@pytest.mark.parametrize("delay", [60, 0])
def test_the_wanted_search_goes_on_after_a_drop(tmp_path: Path, delay: int):
    """Also when the delay has been turned off since."""

    chain = delayed(tmp_path)
    chain.settings |= {"feed_sync_enabled": False, "wanted_search_enabled": True}
    chain.network.release(FIRST, seeders=5)
    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [BETTER])
        (row,) = chain.get("/api/pending-releases")
        chain.client.delete(f"/api/pending-releases/{row['id']}")
    chain.settings["torrent_delay_minutes"] = delay
    with chain.running():
        if delay:
            wait_for_a_search_to_find(chain, FIRST)
        else:
            chain.wait_for_a_later_search(FIRST, "imported")
        assert BETTER not in chain.network.grabs


@pytest.mark.parametrize("change", ["ignored", "future", "source"])
def test_a_book_nobody_waits_for_any_more_is_not_grabbed(tmp_path: Path, change: str):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [FIRST])
        series = f"/api/manga/{chain.manga_id}"
        if change == "ignored":
            answer = chain.client.patch(
                f"{series}/volumes/1/monitoring", json={"state": "ignored"}
            )
            assert answer.status_code == 200, answer.text
        elif change == "future":
            answer = chain.client.patch(series, json={"monitor_mode": "future"})
            assert answer.status_code == 200, answer.text
        else:
            a_source_downloads_the_book(chain)
            # Not by hand either, while it is on its way.
            (row,) = chain.get("/api/pending-releases")
            path = f"/api/pending-releases/{row['id']}"
            assert chain.client.post(f"{path}/grab").status_code == 409
        an_hour_passes(chain, FIRST)
        chain.wait("a decision", lambda: not waiting(chain))
        later_reads(chain)
        assert chain.network.grabs == [] and waiting(chain) == []


def a_source_downloads_the_book(chain: Chain) -> None:
    now = "2026-01-01T00:00:00+00:00"
    with chain.database.connect() as connection:
        connection.execute(
            "INSERT INTO chapter_release (id, manga_id, volume, release_unit, "
            "language, monitored, first_seen_at, updated_at, provider, source_url) "
            "VALUES ('source-1', ?, '1', 'volume', 'en', 1, ?, ?, 'archive', '')",
            (chain.manga_id, now, now),
        )
        connection.execute(
            "INSERT INTO download_job (manga_id, chapter_id, requested_language, "
            "status, created_at, updated_at) "
            "VALUES (?, 'source-1', 'en', 'downloading', ?, ?)",
            (chain.manga_id, now, now),
        )


def test_a_waiting_book_that_holds_a_missing_chapter_is_still_wanted(tmp_path: Path):
    """The Wanted list names the chapters; only a search asks for their book."""

    chain = Chain(tmp_path, catalogue_work(status="releasing", final_volume=1))
    chain.settings = {"torrent_delay_minutes": 60, "wanted_search_enabled": True}
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add(chapters=2)
        chain.database.replace_chapter_map(
            chain.manga_id, "official", [MapEntry(("1",), ("1", "2"), True, "official")]
        )
        wait_for_a_search_to_find(chain, FIRST)
        monitor = chain.client.app.state.torrents.pending.monitor
        assert monitor.series_wanted(chain.manga_id).volumes == frozenset()
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(FIRST, "imported")


def test_a_client_that_is_down_does_not_use_up_what_waits(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    answer, down = chain.network.qbittorrent, [False]
    chain.network.qbittorrent = lambda r: Response(503) if down[0] else answer(r)
    with chain.running():
        chain.add()
        chain.wait("the first release", lambda: waiting(chain) == [FIRST])
    chain.network.release(BETTER, seeders=5)
    with chain.running():
        both = sorted([FIRST, BETTER])
        chain.wait("both", lambda: waiting(chain) == both)
        down[0] = True
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(BETTER, "failed")
        chain.wait_for_status(FIRST, "failed")
        later_reads(chain)
        assert waiting(chain) == both
        down[0] = False
        with chain.database.connect() as connection:  # an hour later
            connection.execute(
                "UPDATE torrent_download SET updated_at='2000-01-01T00:00:00+00:00'"
            )
        chain.wait_for_status(BETTER, "imported")
        chain.wait("an empty list", lambda: not waiting(chain))
        assert chain.network.grabs == [BETTER]


def test_a_feed_release_waits_for_a_client_that_is_down(tmp_path: Path):
    """Without any delay: the feed shows it once and would not try it again."""

    chain = delayed(tmp_path)
    chain.settings["torrent_delay_minutes"] = 0
    answer, down = chain.network.qbittorrent, [True]
    chain.network.qbittorrent = lambda r: Response(503) if down[0] else answer(r)
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("the release", lambda: waiting(chain) == [FIRST])
        chain.wait_for_status(FIRST, "failed")
        later_reads(chain)
        assert waiting(chain) == [FIRST]
        down[0] = False
        with chain.database.connect() as connection:  # an hour later
            connection.execute(
                "UPDATE torrent_download SET updated_at='2000-01-01T00:00:00+00:00'"
            )
        chain.wait_for_status(FIRST, "imported")
        later_reads(chain)
        assert chain.network.grabs == [FIRST] and waiting(chain) == []


def test_no_lock_is_held_while_the_client_is_asked(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    answer, locked = chain.network.qbittorrent, []

    def watched(request):
        # Only the hand-over: the regular look at the downloads may well meet
        # another task that holds the lock.
        if request.url.path.endswith("/torrents/add"):
            pending = chain.client.app.state.torrents.pending
            locked.append(pending.series_lock(chain.manga_id).locked())
        return answer(request)

    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [FIRST])
    chain.settings["feed_sync_enabled"] = False  # it would take the lock meanwhile
    chain.network.qbittorrent = watched
    with chain.running():
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(FIRST, "imported")
        assert locked == [False]


def settled_between_judgement_and_grab(monkeypatch) -> list[str]:
    """The waiting releases are settled after the feed judged what it read."""

    monkeypatch.setattr(pending_releases, "CHECK_SECONDS", 3600)
    real, met = FeedSync.take, []

    async def take(self, manga_id, release, *args, **kwargs):
        pending = self.torrents.pending
        if any(pending.due_at(row["release"]).year == 2000 for row in pending._rows()):
            met.append(release["title"])
            await pending.run_once()
        return await real(self, manga_id, release, *args, **kwargs)

    monkeypatch.setattr(FeedSync, "take", take)
    return met


def test_a_taken_release_does_not_wait_again(tmp_path: Path, monkeypatch):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    chain.network.release(BETTER, seeders=5)
    met = settled_between_judgement_and_grab(monkeypatch)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [BETTER])
        an_hour_passes(chain, BETTER)
        chain.wait("the overlap", lambda: met)
        chain.wait_for_status(BETTER, "imported")
        assert chain.network.grabs == [BETTER] and waiting(chain) == []


def test_a_second_release_of_a_taken_book_is_not_grabbed(tmp_path: Path, monkeypatch):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    met = settled_between_judgement_and_grab(monkeypatch)
    answer = chain.network.prowlarr

    def dated(request):
        """The better one was posted long ago, so its delay is over when found."""

        response = answer(request)
        if request.url.path != "/api/v1/search":
            return response
        rows = response.json()
        for row in rows:
            if row["title"] == BETTER:
                row["publishDate"] = "2020-01-01T00:00:00Z"
        return Response(200, json=rows)

    chain.network.prowlarr = dated
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [FIRST])
        an_hour_passes(chain, FIRST)
        chain.network.release(BETTER, seeders=5)
        chain.wait("the overlap", lambda: met)
        chain.wait("a grab", lambda: chain.network.grabs)
        later_reads(chain)
        assert len(chain.network.grabs) == 1


def test_a_slow_read_of_the_feed_leaves_nothing_waiting(tmp_path: Path, monkeypatch):
    """The overlap without forcing it: only a busy disk while the feed judges."""

    real = feed_sync.record_judgements

    def slow(*args, **kwargs):
        time.sleep(0.5)
        return real(*args, **kwargs)

    monkeypatch.setattr(feed_sync, "record_judgements", slow)
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain) == [BETTER])
        asked = len(chain.network.queries)
        chain.wait("a read", lambda: len(chain.network.queries) > asked)
        time.sleep(0.15)  # it is judging now
        an_hour_passes(chain, BETTER)
        chain.wait_for_status(BETTER, "imported")
        later_reads(chain)
        assert chain.network.grabs == [BETTER] and waiting(chain) == []


def test_a_book_ignored_while_it_is_searched_is_not_grabbed(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.settings |= {
        "torrent_delay_minutes": 0,
        "feed_sync_enabled": False,
        "wanted_search_enabled": True,
    }
    chain.network.release(FIRST, seeders=5)
    answer, ignored = chain.network.prowlarr, []

    def ignores(request):
        if request.url.path == "/api/v1/search" and not ignored:
            # The operator sets the book to Ignored while the indexer answers.
            chain.database.set_volume_monitor_override(chain.manga_id, "1", "ignored")
            ignored.append(True)
        return answer(request)

    chain.network.prowlarr = ignores
    with chain.running():
        chain.add()
        chain.wait("a search", lambda: ignored)
        time.sleep(1)
        assert chain.network.grabs == []
        # Asked for by hand, the same book is taken.
        found = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search/automatic",
            json={"volume": "1"},
        )
        assert found.status_code == 200, found.text
        assert found.json()["state"] == "queued"
        assert chain.network.grabs == [FIRST]


def test_a_release_older_than_the_delay_does_not_wait(tmp_path: Path):
    chain = delayed(tmp_path)
    with chain.running():
        pending = chain.client.app.state.torrents.pending
        now = "2026-01-01T12:00:00+00:00"
        old = {"found_at": now, "publish_at": "2026-01-01T08:00:00Z"}
        new = {"found_at": now, "publish_at": "2026-01-01T11:30:00Z"}
        wrong_clock = {"found_at": now, "publish_at": "2027-01-01T00:00:00Z"}

        def due(release: dict, protocol: str = "torrent") -> str:
            return pending.due_at({**release, "protocol": protocol}).isoformat()

        assert due(old) == "2026-01-01T09:00:00+00:00"
        assert due(new) == "2026-01-01T12:30:00+00:00"
        assert due(wrong_clock) == "2026-01-01T13:00:00+00:00"
        assert due(new, "usenet") == "2026-01-01T11:30:00+00:00"


@pytest.mark.parametrize(
    ("title", "revision", "group"),
    [
        ("Harbor Lantern v02 (2021) (Digital) (Group)", 1, "group"),
        ("Harbor Lantern v03 (2021) (Digital) (Group) (v2)", 2, "group"),
        ("Harbor Lantern v03 (2021) (Digital-Repack) (Group)", 2, "group"),
        ("[Group] Harbor Lantern c012v2 [1080p]", 2, "group"),
        ("Harbor Lantern c012 (v3) (Group)", 3, "group"),
        ("Harbor Lantern v2", 1, None),
        ("Harbor Lantern v03 (2021) (Digital)", 1, None),
    ],
)
def test_revision_and_group_are_read_from_the_name(title, revision, group):
    assert (release_revision(title), release_group(title)) == (revision, group)


def test_only_a_later_version_of_the_same_group_replaces():
    owned = f"{TITLE} v01 (2021) (Digital) (Group)"

    def replaces(title: str, held: str = owned, **values) -> bool:
        decision, found = decide_upgrade(
            {"title": title, "provider": "prowlarr", "seeders": 5},
            SeriesWanted("m", (TITLE,), volume_count=2),
            [Held("c", "0" * 64, "torrent", held, volume=1)],
            **{"revisions": True, **values},
        )
        assert decision.accepted == (found is not None)
        return decision.accepted

    second = f"{owned} (v2)"
    assert replaces(second)
    assert not replaces(second, revisions=False)
    assert not replaces(second, held=second)
    assert not replaces(owned, held=second)
    assert not replaces(f"{TITLE} v01 (2021) (Digital) (Rival) (v2)")
    assert not replaces(f"{TITLE} v01 (2021) (Digital) (v2)")
    assert not replaces(f"{TITLE} v02 (2021) (Digital) (Group) (v2)")


def test_a_repack_replaces_the_owned_book(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
        "release_revision_upgrades_enabled": True,
    }
    repack = f"{TITLE} v01 (2021) (Repack) (Group)"
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait_for_status(FIRST, "imported")
        before = chain.read_only_book()
        chain.network.release(
            f"{TITLE} v01 (2021) (Repack) (Rival)", seeders=50, content=other_book
        )
        chain.network.release(repack, seeders=1, content=other_book)
        chain.wait_for_status(repack, "imported")
        opened = chain.get(f"/api/reader/books/{before['id']}")
        assert opened["page_count"] == PAGES + 1
        assert chain.network.grabs == [FIRST, repack]


def test_a_late_issue_of_a_mini_series_is_found_waits_and_is_grabbed(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.settings |= {"feed_sync_enabled": False, "wanted_search_enabled": True}
    late = "Harbor Lantern 005 (2022) (Digital)"
    chain.network.release(late, seeders=5)
    with chain.running():
        added = chain.client.post(
            "/api/manga/manual",
            json={
                "title": "Harbor Lantern",
                "authors": ["Someone"],
                "original_language": "en",
                "year": 2020,
                "expected_book_count": 5,
                "expected_unit": "issues",
                "status": "ended",
                "work_type": "comic",
                "monitor_mode": "all",
            },
        )
        assert added.status_code in {200, 201}, added.text
        chain.wait("the issue", lambda: waiting(chain) == [late])
        # Judged once more when its delay is over.
        an_hour_passes(chain, late)
        chain.wait("a grab", lambda: chain.network.grabs == [late])


@pytest.mark.parametrize("change", ["none", "removed", "book"])
def test_a_running_search_stops_when_monitoring_is_turned_off(
    tmp_path: Path, change: str
):
    """Two dozen issues came in the minute after monitoring was set to None (#341)."""

    chain = delayed(tmp_path)
    chain.settings |= {
        "torrent_delay_minutes": 0,
        "feed_sync_enabled": False,
        "wanted_search_enabled": True,
    }
    books = change == "book"
    names = (
        [FIRST]
        if books
        else [f"Harbor Lantern 00{n} (2020) (Digital)" for n in range(1, 5)]
    )
    for name in names:
        chain.network.release(name, seeders=5)
    answer, stopped = chain.network.prowlarr, []

    def stops(request):
        if request.url.path == "/api/v1/search" and not stopped:
            # The operator acts while the indexer answers.
            stopped.append(chain.database.list_manga()[0]["id"])
            if change == "removed":
                with chain.database.connect() as connection:
                    connection.execute("DELETE FROM manga")
            else:
                chain.database.configure_monitor_mode(stopped[0], "none")
        return answer(request)

    chain.network.prowlarr = stops
    with chain.running():
        if books:
            chain.add()
        else:
            added = chain.client.post(
                "/api/manga/manual",
                json={
                    "title": "Harbor Lantern",
                    "authors": ["Someone"],
                    "original_language": "en",
                    "year": 2020,
                    "expected_book_count": 4,
                    "expected_unit": "issues",
                    "status": "ended",
                    "work_type": "comic",
                    "monitor_mode": "all",
                },
            )
            assert added.status_code in {200, 201}, added.text
        chain.wait("a search", lambda: stopped)
        time.sleep(1.5)
        assert chain.network.grabs == []
        asked = len(chain.network.queries)
        time.sleep(1)
        assert len(chain.network.queries) == asked
        if change == "none":
            # The issues after the one being searched were not asked for.
            numbers = {
                int(found[0])
                for query in chain.network.queries
                if (found := re.findall(r"\d+$", query))
            }
            assert len(numbers) == 1
            # A person can still ask for an issue that is not monitored.
            found = chain.client.post(
                f"/api/manga/{stopped[0]}/chapters/search/automatic",
                json={"chapter": "2"},
            )
            assert found.json()["state"] == "queued", found.text
            assert chain.network.grabs == [names[1]]


def test_a_chapter_unmonitored_while_it_is_searched_is_not_grabbed(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(manga(), "en", "all")
    rows = [{"chapter": "1"}]
    service = SimpleNamespace(
        list_wanted=lambda: [{"manga": {"id": "manga-1"}, "chapters": rows}]
    )
    pending = pending_releases.PendingReleases(
        database, SimpleNamespace(service=service), SimpleNamespace()
    )
    assert pending._stopped("manga-1", [], "01") is None
    rows.clear()
    assert pending._stopped("manga-1", [], "1") == "no longer monitored"
    assert pending._stopped("gone", [], "1") == "the series was removed"


def test_a_book_searched_for_by_hand_does_not_wait_for_the_delay(tmp_path: Path):
    """Asked for by hand, an ignored book waited behind the delay, the reply
    said it was sent to the client, and the waiting release was then dropped
    without a word. A search by hand is the operator's choice: it is taken."""

    chain = delayed(tmp_path)
    chain.settings |= {"feed_sync_enabled": False}
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.database.set_volume_monitor_override(chain.manga_id, "1", "ignored")
        found = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search/automatic",
            json={"volume": "1"},
        )
        assert found.status_code == 200, found.text
        assert found.json()["state"] == "queued"
        assert chain.network.grabs == [FIRST]
        assert waiting(chain) == []


def test_a_release_whose_client_failed_every_time_stops_waiting(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    answer, down = chain.network.qbittorrent, [True]
    chain.network.qbittorrent = lambda r: Response(503) if down[0] else answer(r)
    with chain.running():
        chain.add()
        chain.wait("the first release", lambda: waiting(chain) == [FIRST])
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(FIRST, "failed")
        assert waiting(chain) == [FIRST]
        # The same fault of this host came back every time: no automatic
        # retry will come, so it would wait with a due time in the past.
        with chain.database.connect() as connection:
            connection.execute(
                "UPDATE torrent_download SET failure_scope='local', failure_count=3"
            )
        chain.wait("an empty list", lambda: not waiting(chain))
        (job,) = chain.database.list_torrent_downloads(manga_id=chain.manga_id)
        assert "no longer waiting" in job["message"]


@pytest.mark.parametrize("path", ["torrents", "torrents/discovered"])
def test_a_release_of_another_series_is_not_grabbed_without_a_yes(
    tmp_path: Path, path: str
):
    """Venom: Space Knight 011 was filed as issue 11 of Civil War II (#342)."""

    chain = delayed(tmp_path)
    chain.settings |= {"feed_sync_enabled": False}
    other = "Harbor Lantern - Choosing Sides 003 (2020) (Digital)"
    chain.network.release(other, seeders=5)
    with chain.running():
        added = chain.client.post(
            "/api/manga/manual",
            json={
                "title": "Harbor Lantern",
                "authors": ["Someone"],
                "original_language": "en",
                "year": 2020,
                "expected_book_count": 4,
                "expected_unit": "issues",
                "status": "ended",
                "work_type": "comic",
                "monitor_mode": "all",
            },
        )
        manga_id = added.json()["id"]
        torrents = chain.client.app.state.torrents
        if path == "torrents":
            found = chain.client.post(
                f"/api/manga/{manga_id}/chapters/search", json={"chapter": "3"}
            ).json()["torrent"]["results"]
        else:
            found = chain.client.portal.call(torrents.discover, "Harbor Lantern", "en")
            found = found["results"]
        (release,) = found
        pick = {"provider": release["provider"], "release_id": release["id"]}
        url = f"/api/manga/{manga_id}/{path}"

        refused = chain.client.post(url, json=pick)

        assert refused.status_code == 409, refused.text
        assert other in refused.json()["detail"]
        assert "does not name one issue of this work" in refused.json()["detail"]
        assert chain.network.grabs == []
        grabbed = chain.client.post(url, json={**pick, "confirm_rejected": True})
        assert grabbed.status_code == 202, grabbed.text
