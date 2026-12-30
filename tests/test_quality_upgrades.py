"""Better releases replace owned files, and only when a profile asks for it."""

from __future__ import annotations

import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tankarr import feed_sync
from tankarr.archive import sha256
from tankarr.database import Database
from tankarr.monitor import ReleaseMonitor
from tankarr.quality_profile import QualityProfile
from tankarr.release_decision import SeriesWanted
from tankarr.release_upgrade import Held, decide_upgrade, slot_owner
from tankarr.source_ranking import SourceRanking
from tankarr.source_upgrade import preferred_source_upgrades
from tests.test_deletion import manga
from tests.test_end_to_end_chain import (
    PAGES,
    TITLE,
    Chain,
    catalogue_work,
    not_a_book,
    page_image,
)

PLAIN = f"{TITLE} v01 (2021) (Digital)"
BETTER = f"{TITLE} v01 (2021) (Digital) (Better)"
RIVAL = f"{TITLE} v01 (2021) (Digital) (Better) (Other)"


def profile(**values) -> QualityProfile:
    return QualityProfile(
        **{
            "name": "Fixture",
            "sources": [{"kind": "usenet"}, {"kind": "torrent", "temporary": True}],
            "terms": [{"term": "better", "score": 10}],
            "upgrades": True,
            "cutoff": 10,
            **values,
        }
    )


def held(kind: str, title: str) -> Held:
    return Held("c", "0" * 64, kind, title, volume=1)


def verdict(owned: Held, protocol: str, title: str, **values) -> str:
    chosen = profile(**values)
    decision, replaced = decide_upgrade(
        {
            "title": title,
            "protocol": protocol,
            "provider": "prowlarr",
            "seeders": 5,
        },
        SeriesWanted("m", (TITLE,), volume_count=3, profile=chosen),
        [owned],
    )
    assert decision.accepted == (replaced is not None)
    return decision.reasons[0]


def test_only_a_strictly_better_release_of_the_same_book_replaces_a_file():
    owned = held("torrent", PLAIN)
    same = "the owned file is as good or better"
    assert verdict(owned, "usenet", PLAIN) == "matches volume 1"
    assert verdict(owned, "torrent", BETTER) == "matches volume 1"
    assert verdict(owned, "torrent", PLAIN) == same
    assert verdict(held("usenet", PLAIN), "torrent", BETTER) == same
    assert verdict(held("usenet", BETTER), "usenet", RIVAL) == same
    assert "holds no missing" in verdict(owned, "usenet", BETTER.replace("v01", "v02"))
    assert "pack of" in verdict(owned, "usenet", BETTER.replace("v01", "v01-03"))


def test_a_file_is_final_from_the_cutoff_and_when_upgrades_are_off():
    same = "the owned file is as good or better"
    owned = held("usenet", PLAIN)
    assert verdict(owned, "usenet", BETTER) == "matches volume 1"
    assert verdict(owned, "usenet", BETTER, cutoff=0) == same
    assert verdict(owned, "usenet", BETTER, upgrades=False) == same


def test_pages_are_replaced_by_a_better_tier_only():
    chosen = profile(
        sources=[
            {"kind": "scan_hq"},
            {"kind": "origin"},
            {"kind": "aggregator", "temporary": True},
        ]
    )
    ranking = SourceRanking(profile=chosen)

    def release(source: str, **values) -> dict:
        return {
            "id": source,
            "chapter": "1",
            "language": "en",
            "provider": "suwayomi",
            "source_key": f"suwayomi:{source}",
            **values,
        }

    aggregator = release("mangafire", downloaded=True)
    curated = release("weebcentral")
    assert preferred_source_upgrades([aggregator, curated], ranking) == [curated]
    owned = release("asurascans", downloaded=True)
    assert preferred_source_upgrades([owned, curated], ranking) == []
    own_file = release("x", provider="prowlarr", source_key=None, downloaded=True)
    assert preferred_source_upgrades([own_file, curated], ranking) == []


def other_book(folder: Path, name: str) -> None:
    """The same book with one page more."""

    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / f"{name}.cbz", "w") as archive:
        for number in range(1, PAGES + 2):
            archive.writestr(f"{number:03d}.png", page_image(number))


@pytest.mark.parametrize(
    ("content", "pages"),
    [(other_book, PAGES + 1), (not_a_book, PAGES)],
    ids=["good", "bad"],
)
def test_the_owned_book_goes_only_when_the_better_one_is_ready(
    tmp_path: Path, content: Callable[[Path, str], None], pages: int
):
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
    }
    chain.network.release("Another Work v01 (2021) (Digital)", seeders=5)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        chain.wait("a read of the feed", lambda: chain.network.queries)
        chain.network.release(PLAIN, seeders=5)
        chain.wait_for_status(PLAIN, "imported")
        before = chain.read_only_book()
        assert before["acquired"] == {"title": PLAIN, "kind": "torrent"}

        created = chain.client.post(
            "/api/quality-profiles",
            json=profile(sources=[{"kind": "torrent"}]).model_dump(),
        )
        chain.client.patch(
            f"/api/manga/{chain.manga_id}",
            json={"quality_profile_id": created.json()["id"]},
        )
        chain.network.release(BETTER, seeders=5, content=content)
        chain.wait_for_status(BETTER, "imported" if pages > PAGES else "failed")

        path = f"/api/manga/{chain.manga_id}"
        # Not from the series page, whose cache may be a moment behind.
        owned = chain.database.get_chapter(before["id"])
        assert owned["acquired"]["title"] == (BETTER if pages > PAGES else PLAIN)
        assert Path(owned["library_path"]).exists()
        opened = chain.get(f"/api/reader/books/{owned['id']}")
        assert opened["page_count"] == pages
        library = sorted(
            item.name
            for item in (tmp_path / "library").rglob("*.cbz")
            if ".tankarr" not in str(item.relative_to(tmp_path))
        )
        # Replaced means moved to the recycle bin, not deleted.
        assert before["library_sha256"] in {
            sha256(item) for item in tmp_path.rglob("*") if item.is_file()
        }
        assert library == [Path(owned["library_path"]).name]
        events = chain.get(f"{path}/slot-history?volume=1")["events"]
        upgraded = [
            item["release_title"] for item in events if item["event"] == "upgraded"
        ]
        assert upgraded == ([BETTER] if pages > PAGES else [])

        if pages > PAGES:
            # As good as the owned one now: never fetched.
            chain.network.release(RIVAL, seeders=50)
            asked = len(chain.network.queries)
            chain.wait("later reads", lambda: len(chain.network.queries) > asked + 2)
            assert chain.network.grabs == [PLAIN, BETTER]


@pytest.mark.parametrize(
    ("content", "replaced"),
    [(other_book, True), (not_a_book, False)],
    ids=["good", "bad"],
)
def test_an_owned_book_is_replaced_from_interactive_search(
    tmp_path: Path, content: Callable[[Path, str], None], replaced: bool
):
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.network.release(PLAIN, seeders=5)
    with chain.running():
        chain.add()
        chain.wait_for_status(PLAIN, "imported")
        before = chain.read_only_book()
        chain.network.release(BETTER, seeders=5, content=content)

        path = f"/api/manga/{chain.manga_id}"
        found = chain.client.post(f"{path}/chapters/search", json={"volume": "1"})
        assert (found.json()["owned"], found.json()["replaceable"]) == (True, True)
        (release,) = [
            item
            for item in found.json()["torrent"]["results"]
            if item["title"] == BETTER
        ]
        pick = {"provider": release["provider"], "release_id": release["id"]}

        # Not as a replacement: said before the download, not after it.
        refused = chain.client.post(f"{path}/torrents", json=pick)
        assert refused.status_code == 409
        assert "already has" in refused.json()["detail"]
        assert chain.network.grabs == [PLAIN]

        grabbed = chain.client.post(f"{path}/torrents", json={**pick, "volume": "1"})
        assert grabbed.status_code == 202, grabbed.text
        chain.wait_for_status(BETTER, "imported" if replaced else "failed")
        owned = chain.database.get_chapter(before["id"])
        assert owned["acquired"]["title"] == (BETTER if replaced else PLAIN)
        assert Path(owned["library_path"]).exists()
        # The old file is in the recycle bin, or still in its place.
        assert before["library_sha256"] in {
            sha256(item) for item in tmp_path.rglob("*") if item.is_file()
        }


def library_row(**values) -> dict:
    return {
        "id": "row",
        "downloaded": True,
        "provider": "prowlarr",
        "local_import_sha256": "a" * 64,
        "volume": None,
        "chapter": None,
        **values,
    }


@pytest.mark.parametrize(
    ("row", "slot", "expected"),
    [
        ({"chapter": "3"}, ("3", None), (True, True)),
        ({"chapter": "003"}, ("3", None), (True, True)),
        ({"volume": "2"}, (None, "2"), (True, True)),
        # Book 3 and chapter 3 are two things, and so is the book of a chapter.
        ({"volume": "3"}, ("3", None), (False, False)),
        ({"chapter": "3", "volume": "1"}, (None, "1"), (False, False)),
        ({"chapter": "4"}, ("3", None), (False, False)),
        ({"chapter": "3", "downloaded": False}, ("3", None), (False, False)),
        # Any import takes the place of an assembled book by itself.
        ({"volume": "2", "provider": "assembled"}, (None, "2"), (False, False)),
        # From a source, or put there by hand: no import can replace it.
        (
            {"chapter": "3", "provider": "suwayomi", "local_import_sha256": None},
            ("3", None),
            (True, False),
        ),
        ({"volume": "2", "provider": "manual"}, (None, "2"), (True, False)),
    ],
)
def test_which_owned_file_a_picked_release_replaces(row, slot, expected):
    owned, held_file = slot_owner([library_row(**row)], chapter=slot[0], volume=slot[1])
    assert (owned, held_file is not None) == expected


async def test_the_feed_replaces_nothing_once_monitoring_is_off(tmp_path, monkeypatch):
    """The list of series is read before the releases are judged (#341)."""

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    database.upsert_manga(manga(), "en", "all")
    owned = SimpleNamespace(chapter_id="owned")

    def judged(*_args, **_kwargs):
        database.configure_monitor_mode("manga-1", "none")
        return SimpleNamespace(score=1), owned

    monkeypatch.setattr(feed_sync, "decide_upgrade", judged)
    monkeypatch.setattr(feed_sync, "corroborated_titles", lambda *_a: frozenset())
    series = SimpleNamespace(profile=None, clues=lambda _found: None)
    monitor = ReleaseMonitor.__new__(ReleaseMonitor)
    monitor.database, monitor.hunting = database, set()
    monitor.settings = SimpleNamespace(release_revision_upgrades_enabled=True)
    monitor.replaceable_series = lambda: {"manga-1": database.get_manga("manga-1")}
    monitor.replaceable_files = lambda _manga: (series, [owned])
    grab = AsyncMock()
    feed = feed_sync.FeedSync.__new__(feed_sync.FeedSync)
    feed.monitor, feed.database = monitor, database
    feed.torrents = SimpleNamespace(prepare=lambda _id, found: found, grab=grab)
    feed.index = lambda _entries: SimpleNamespace(lookup=lambda _t: ["manga-1"])
    rules = SimpleNamespace(apply=dict, refusal=lambda _release: None)
    monkeypatch.setattr(feed_sync.TitleRules, "from_settings", lambda *_args: rules)
    release = {
        "info_hash": "a" * 40,
        "title": "Example v01",
        "download": None,
        "provider": "prowlarr",
        "id": "1",
    }

    assert await feed._grab_upgrades([release], set(), 5) == []
    grab.assert_not_awaited()
