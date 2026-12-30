"""The whole pickup chain in one running app: add, monitor, grab, import, read.

Every step has tests of its own. These cross all of them: the real scheduler
finds the missing release, the real clients talk to a fake Prowlarr and a fake
qBittorrent over HTTP, the real importer files the book, and the built-in
reader serves its pages. Only the network is fake.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Request, Response
from PIL import Image, ImageDraw

from tankarr import failed_retry
from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.maintenance import MaintenanceWorker
from tankarr.slot_history import release_failures
from tankarr.torrents import REMOVED_EXTERNALLY

CATALOGUE = "https://mb.test"
PROWLARR = "http://prowlarr.test:9696"
QBITTORRENT = "http://qbittorrent.test:8080"
REMOTE_DOWNLOADS = "/downloads/tankarr"
TITLE = "Harbor Lantern"
PAGES = 4
STEP_TIMEOUT = 45.0


@pytest.fixture(autouse=True)
def no_nightly_run(monkeypatch):
    """The nightly pass starts by wall clock; these tests must not."""

    async def run(self):
        return None

    monkeypatch.setattr(MaintenanceWorker, "run", run)


def english_pages(pages: list[Any], **_options: Any) -> dict[str, Any]:
    """The drawn pages hold no text, and a host may have no Tesseract."""

    return {"verdict": "confirmed", "successful_samples": len(pages)}


def page_image(number: int) -> bytes:
    image = Image.new("RGB", (800, 1200), "white")
    draw = ImageDraw.Draw(image)
    draw.rectangle((40, 40, 760, 1160), outline="black", width=6)
    draw.ellipse((100 * number, 300, 100 * number + 200, 500), fill="gray")
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def book(folder: Path, name: str) -> None:
    folder.mkdir(parents=True)
    with zipfile.ZipFile(folder / f"{name}.cbz", "w") as archive:
        for number in range(1, PAGES + 1):
            archive.writestr(f"{number:03d}.png", page_image(number))


def not_a_book(folder: Path, name: str) -> None:
    folder.mkdir(parents=True)
    (folder / f"{name}.txt").write_text("Visit our site", encoding="utf-8")


class FakeNetwork:
    """A catalogue, an indexer and a download client, with state."""

    def __init__(self, downloads: Path, work: dict[str, Any]):
        self.downloads = downloads
        self.work = work
        self.releases: list[dict[str, Any]] = []
        self.torrents: dict[str, dict[str, Any]] = {}
        self.queries: list[str] = []
        self.grabs: list[str] = []
        self.unexpected: list[str] = []
        self.finish_downloads = True

    def release(
        self, name: str, *, seeders: int, content: Callable[[Path, str], None] = book
    ) -> None:
        """Publish one torrent on the indexer."""

        info = f"d4:name{len(name)}:{name}e".encode()
        self.releases.append(
            {
                "name": name,
                "seeders": seeders,
                "content": content,
                "payload": b"d4:info" + info + b"e",
                "hash": hashlib.sha1(info, usedforsecurity=False).hexdigest(),
            }
        )

    def catalogue(self, request: Request) -> Response:
        if request.url.path == "/series/377":
            return Response(200, json={"data": self.work})
        if request.url.path == "/series/search":
            return Response(200, json={"data": [self.work]})
        return Response(404)

    def prowlarr(self, request: Request) -> Response:
        path = request.url.path
        if path == "/api/v1/search":
            query = request.url.params["query"]
            self.queries.append(query)
            words = query.casefold().split()
            return Response(
                200,
                json=[
                    {
                        "title": item["name"],
                        "protocol": "torrent",
                        "indexerId": 1,
                        "indexer": "Fixture Indexer",
                        "infoHash": item["hash"],
                        "downloadUrl": f"{PROWLARR}/1/download?link={item['hash']}",
                        "size": 30_000_000,
                        "seeders": item["seeders"],
                        "categories": [{"id": 7030, "name": "Comics"}],
                    }
                    for item in self.releases
                    # Indexers match whole words, whatever Tankarr asks.
                    if set(words) <= set(item["name"].casefold().split())
                ],
            )
        if path == "/api/v1/indexer":
            return Response(
                200, json=[{"id": 1, "name": "Fixture Indexer", "enable": True}]
            )
        if path == "/api/v1/indexerstatus":
            return Response(200, json=[])
        if path == "/1/download":
            wanted = request.url.params["link"]
            for item in self.releases:
                if item["hash"] == wanted:
                    return Response(200, content=item["payload"])
        return Response(404)

    def qbittorrent(self, request: Request) -> Response:
        path = request.url.path.removeprefix("/api/v2")
        if path == "/auth/login":
            return Response(200, text="Ok.")
        if path == "/torrents/categories":
            return Response(200, json={"tankarr": {"savePath": REMOTE_DOWNLOADS}})
        if path == "/torrents/add":
            body = request.read()
            item = next(item for item in self.releases if item["payload"] in body)
            self.grabs.append(item["name"])
            item["content"](self.downloads / item["name"], item["name"])
            self.torrents[item["hash"]] = item
            return Response(200, text="Ok.")
        if path == "/torrents/info":
            # qBittorrent takes several hashes separated by "|".
            hashes = request.url.params.get("hashes")
            wanted = None if hashes is None else hashes.split("|")
            return Response(
                200,
                json=[
                    {
                        "hash": item["hash"],
                        "name": item["name"],
                        "category": "tankarr",
                        "content_path": f"{REMOTE_DOWNLOADS}/{item['name']}",
                        "progress": 1 if self.finish_downloads else 0.4,
                        "state": "stalledUP"
                        if self.finish_downloads
                        else "downloading",
                    }
                    for item in self.torrents.values()
                    if wanted is None or item["hash"] in wanted
                ],
            )
        if path == "/torrents/delete":
            self.torrents.pop(request.url.params.get("hashes", ""), None)
            return Response(200)
        return Response(404)

    def refuse(self, request: Request) -> Response:
        self.unexpected.append(str(request.url))
        return Response(503)


class Chain:
    """One installation. ``running`` can be entered again, like a restart."""

    def __init__(self, root: Path, work: dict[str, Any]):
        self.root = root
        for name in ("data", "library", "downloads"):
            (root / name).mkdir()
        for name in ("data", "library"):
            (root / name / ".tankarr-library-id").write_text(
                "0123456789abcdef0123456789abcdef\n", encoding="utf-8"
            )
        self.network = FakeNetwork(root / "downloads", work)
        #: Settings of this installation that differ from the ones below.
        self.settings: dict[str, Any] = {}
        self.client: TestClient
        self.database: Database
        self.manga_id = ""

    @contextmanager
    def running(self) -> Iterator[None]:
        settings = Settings(
            data_dir=self.root / "data",
            library_dir=self.root / "library",
            frontend_dir=self.root / "no-frontend",
            mangabaka_api_url=CATALOGUE,
            metadata_enabled=False,
            update_check_enabled=False,
            internet_archive_enabled=False,
            suwayomi_enabled=False,
            monitor_enabled=True,
            prowlarr_enabled=True,
            prowlarr_url=PROWLARR,
            prowlarr_api_key="fixture-key",
            qbittorrent_url=QBITTORRENT,
            qbittorrent_username="fixture-user",
            qbittorrent_password="fixture-password",
            qbittorrent_save_path=REMOTE_DOWNLOADS,
            torrent_download_dir=self.root / "downloads",
        )
        # Below the limits an operator can set, so the real loops run at once.
        settings.wanted_search_interval_seconds = 1
        settings.torrent_poll_interval_seconds = 0.2
        for name, value in self.settings.items():
            setattr(settings, name, value)
        app = create_app(settings)
        self.database = app.state.database
        with (
            respx.mock(assert_all_called=False) as router,
            patch("tankarr.importer.audit_english_pages", english_pages),
        ):
            router.route(url__startswith=CATALOGUE).mock(
                side_effect=lambda request: self.network.catalogue(request)
            )
            router.route(url__startswith=PROWLARR).mock(
                side_effect=self.network.prowlarr
            )
            router.route(url__startswith=QBITTORRENT).mock(
                side_effect=self.network.qbittorrent
            )
            router.route().mock(side_effect=self.network.refuse)
            with TestClient(app) as client:
                self.client = client
                self.wait("startup", lambda: self.get("/api/ready", check=False))
                yield

    def get(self, path: str, *, check: bool = True) -> Any:
        response = self.client.get(path)
        if not check and response.status_code != 200:
            return None
        assert response.status_code == 200, response.text
        return response.json()

    def wait(self, what: str, probe: Callable[[], Any]) -> Any:
        deadline = time.monotonic() + STEP_TIMEOUT
        while not (found := probe()):
            if time.monotonic() > deadline:
                pytest.fail(f"{what} did not happen in time: {self.state()}")
            time.sleep(0.05)
        return found

    def state(self) -> str:
        return json.dumps(
            {
                "queries": self.network.queries,
                "grabs": self.network.grabs,
                "unexpected": self.network.unexpected,
                "downloads": self.get("/api/torrents"),
                "wanted": self.get("/api/wanted?fresh=true"),
            },
            indent=1,
        )

    def add(self, *, chapters: int = 0, category: str | None = None) -> None:
        """Add the work as a person does; ``chapters`` follows it by chapter."""

        response = self.client.post(
            "/api/manga",
            json={
                "manga_id": "mb:377",
                "provider": "catalogue",
                "language": "en",
                "monitor_mode": "all",
                "series_unit": "chapters" if chapters else "volumes",
                # Leave the search to the scheduler.
                "search_now": False,
            },
        )
        assert response.status_code == 201, response.text
        self.manga_id = response.json()["id"]
        changes: dict[str, Any] = {}
        if chapters:
            changes["expected_count_override"] = chapters
        if category:
            changes["category_override"] = category
        if changes:
            response = self.client.patch(f"/api/manga/{self.manga_id}", json=changes)
            assert response.status_code == 200, response.text

    def downloads(self) -> dict[str, dict[str, Any]]:
        return {item["title"]: item for item in self.get("/api/torrents")}

    def wait_for_status(self, title: str, status: str) -> dict[str, Any]:
        def reached() -> dict[str, Any] | None:
            item = self.downloads().get(title)
            return item if item and item["status"] == status else None

        return self.wait(f"{title}: {status}", reached)

    def wanted(self) -> set[tuple[str | None, str | None]]:
        """The missing (volume, chapter) slots of the series."""

        return {
            (row["volume"], row["chapter"])
            for entry in self.get("/api/wanted?fresh=true")
            for row in entry["chapters"]
        }

    def wait_until_wanted(self, *slots: tuple[str | None, str | None]) -> None:
        self.wait(f"Wanted {slots}", lambda: self.wanted() == set(slots))

    def let_a_week_pass(self) -> None:
        """Age what the last searches found, so their waits are over."""

        long_ago = "2000-01-01T00:00:00+00:00"
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE wanted_search_state SET next_search_at=?", (long_ago,)
            )
            connection.execute("UPDATE wanted_attempt SET attempted_at=?", (long_ago,))

    def wait_for_a_later_search(self, title: str, status: str) -> None:
        """Let time pass until the scheduler's searches bring this release."""

        def reached() -> bool:
            item = self.downloads().get(title)
            if item is None:
                # Again on each look: a search under way starts a new wait.
                self.let_a_week_pass()
            return item is not None and item["status"] == status

        self.wait(f"{title}: {status}", reached)

    def read_only_book(self) -> dict[str, Any]:
        """The one book in the library, opened page by page in the reader."""

        chapters = self.get(f"/api/manga/{self.manga_id}")["chapters"]
        (owned,) = [item for item in chapters if item["downloaded"]]
        opened = self.get(f"/api/reader/books/{owned['id']}")
        assert opened["page_count"] == PAGES
        for number in range(PAGES):
            page = self.client.get(f"/api/reader/books/{owned['id']}/pages/{number}")
            assert page.status_code == 200, page.text
            assert page.content == page_image(number + 1)
        return owned


def catalogue_work(**changes: Any) -> dict[str, Any]:
    return {
        "id": 377,
        "title": TITLE,
        "type": "manga",
        "status": "completed",
        "year": 2021,
        "authors": ["Test Author"],
        "description": "A test work.",
        **changes,
    }


@pytest.mark.parametrize(
    ("work", "added_as", "release", "slot", "missing"),
    [
        pytest.param(
            {"final_volume": 2},
            {},
            f"{TITLE} v02 (2021) (Digital)",
            ("2", None),
            ("1", None),
            id="manga-volume",
        ),
        pytest.param(
            {"status": "releasing"},
            {"chapters": 2},
            f"{TITLE} c002 (2021) (Digital)",
            (None, "2"),
            (None, "1"),
            id="manga-chapter",
        ),
        pytest.param(
            {"status": "releasing"},
            {"chapters": 2, "category": "comic"},
            f"{TITLE} 002 (2021) (Digital)",
            (None, "2"),
            (None, "1"),
            id="comic-issue",
        ),
        pytest.param(
            {"status": "releasing"},
            {"chapters": 2, "category": "comic"},
            f"{TITLE} 02 (of 05) (2021) (Digital)",
            (None, "2"),
            (None, "1"),
            id="comic-limited-series-issue",
        ),
        pytest.param(
            {"title": f"{TITLE} Annual", "status": "releasing"},
            {"chapters": 2, "category": "comic"},
            f"{TITLE} Annual 002 (2022) (Digital)",
            (None, "2"),
            (None, "1"),
            id="comic-annual",
        ),
    ],
)
def test_a_new_release_travels_from_the_indexer_to_the_reader(
    tmp_path: Path, work, added_as, release, slot, missing
):
    chain = Chain(tmp_path, catalogue_work(**work))
    with chain.running():
        chain.add(**added_as)
        chain.wait_until_wanted(slot, missing)
        chain.wait("a search without results", lambda: chain.network.queries)
        # Published only now. Nobody asks for a search: the scheduler does.
        chain.network.release(release, seeders=5)
        chain.wait_for_a_later_search(release, "imported")

        owned = chain.read_only_book()
        assert (owned["volume"], owned["chapter"]) == slot
        chain.wait_until_wanted(missing)
        assert chain.network.grabs == [release]


def test_a_failed_grab_is_followed_by_the_next_candidate(tmp_path: Path):
    favourite = f"{TITLE} v01 (2021) (Digital) (Broken)"
    runner_up = f"{TITLE} v01 (2021) (Digital) (Good)"
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.network.release(favourite, seeders=50, content=not_a_book)
    chain.network.release(runner_up, seeders=5)
    with chain.running():
        chain.add()
        chain.wait_for_status(favourite, "failed")
        chain.wait_until_wanted(("1", None))

        chain.wait_for_a_later_search(runner_up, "imported")

        chain.read_only_book()
        chain.wait_until_wanted()
        assert chain.network.grabs == [favourite, runner_up]
        assert chain.downloads()[favourite]["status"] == "failed"
        history = chain.get(f"/api/manga/{chain.manga_id}/slot-history?volume=1")
        told = [(item["event"], item["release_title"]) for item in history["events"]]
        assert told[0][0] == "imported"
        assert [
            item for item in reversed(told) if item[0] in ("grabbed", "failed")
        ] == [
            ("grabbed", favourite),
            ("failed", favourite),
            ("grabbed", runner_up),
        ]
        assert ("found", runner_up) in told


def test_a_restart_during_a_download_loses_and_repeats_nothing(tmp_path: Path):
    release = f"{TITLE} v01 (2021) (Digital)"
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.network.release(release, seeders=5)
    chain.network.finish_downloads = False
    with chain.running():
        chain.add()
        chain.wait_for_status(release, "downloading")

    # The download finishes while Tankarr is not running.
    chain.network.finish_downloads = True
    with chain.running():
        chain.wait_for_status(release, "imported")

        chain.read_only_book()
        chain.wait_until_wanted()
        assert chain.network.grabs == [release]
        assert len(chain.downloads()) == 1


def test_interactive_search_says_why_each_release_was_rejected(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    dead = f"{TITLE} Volume 1 (2021) (Digital)"
    other = f"{TITLE} v02 (2021) (Digital)"
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None), ("2", None))
        chain.wait("a search without results", lambda: chain.network.queries)
        # Nothing the scheduler could take, so its loop cannot interfere.
        for name in (dead, other):
            chain.network.release(name, seeders=0)
        slot = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search", json={"volume": "1"}
        ).json()["torrent"]["results"]
        series = chain.get(f"/api/manga/{chain.manga_id}/torrent-search")["results"]

    def reasons(results) -> dict[str, list[str]]:
        assert not any(item["decision"]["accepted"] for item in results)
        return {item["title"]: item["decision"]["reasons"] for item in results}

    assert reasons(slot)[dead] == ["no seeders"]
    assert reasons(series)[dead] == reasons(series)[other] == ["no seeders"]


@pytest.mark.parametrize(
    ("title", "release", "asked"),
    [
        ("Harbor Lantern", "Harbor Lantern v01 (Digital)", 1),
        # Neither "v01" nor "volume 1" is in the name: the bare title finds it.
        ("Harbor Lantern", "Harbor.Lantern Vol.01 (Digital) Harbor Lantern", 2),
        ("Harbor×Lantern", "Harbor x Lantern v01 (Digital)", 1),
    ],
)
def test_an_interactive_search_finds_a_book_however_it_is_named(
    tmp_path: Path, title: str, release: str, asked: int
):
    chain = Chain(tmp_path, catalogue_work(title=title, final_volume=2))
    chain.settings = {"wanted_search_enabled": False}
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None), ("2", None))
        # Neither a longer title before nor one after it ends the search.
        for name in (release, f"The Other {title} v01", f"{title} Returns v01"):
            chain.network.release(name, seeders=5)
        chain.network.queries.clear()
        found = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search", json={"volume": "1"}
        ).json()["torrent"]
        queries = list(chain.network.queries)
    assert release in [item["title"] for item in found["results"]]
    assert len(queries) == asked and not any("×" in query for query in queries)


def test_a_dead_release_does_not_end_an_interactive_search(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.settings = {"wanted_search_enabled": False}
    dead, pack = f"{TITLE} v01 (Digital)", f"{TITLE} v01-02 (Digital)"
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None), ("2", None))
        chain.network.release(dead, seeders=0)
        chain.network.release(pack, seeders=5)
        found = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search", json={"volume": "1"}
        ).json()["torrent"]
    # Only the bare title finds the pack, whose name does not say "v01".
    assert [
        (item["title"], item["decision"]["accepted"]) for item in found["results"]
    ] == [(pack, True), (dead, False)]


def test_the_feed_brings_a_wanted_volume_without_a_search_for_it(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.settings = {
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
    }
    release = f"{TITLE} v02 (2021) (Digital)"
    chain.network.release("Another Work v02 (2021) (Digital)", seeders=5)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None), ("2", None))
        chain.wait("a read of the feed", lambda: chain.network.queries)
        chain.network.release(release, seeders=5)
        chain.wait_for_status(release, "imported")
        chain.wait_until_wanted(("1", None))
        assert chain.network.grabs == [release]
        # One question for the whole library, never one about this series.
        assert set(chain.network.queries) == {""}
        task = next(
            item
            for item in chain.get("/api/system/tasks")["tasks"]
            if item["id"] == "feed_sync"
        )
        assert task["enabled"] and task["last_error"] is None


def test_a_chapter_still_downloading_is_not_grabbed_from_another_group(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(status="releasing"))
    chain.settings = {"feed_sync_enabled": True, "feed_sync_interval_seconds": 1}
    chain.network.finish_downloads = False
    first, second = (f"{TITLE} c002 (2021) (Digital) ({name})" for name in "AB")
    with chain.running():
        chain.add(chapters=2)
        chain.wait_until_wanted((None, "1"), (None, "2"))
        chain.network.release(first, seeders=5)
        chain.wait("the first copy", lambda: chain.network.grabs)
        chain.network.release(second, seeders=50)
        # Both the feed and the Wanted search look again while it downloads.
        for channel in ("", f"{TITLE} chapter 1"):
            chain.network.queries.clear()
            chain.let_a_week_pass()
            chain.wait(channel, lambda want=channel: want in chain.network.queries)
        chain.network.queries.clear()
        chain.wait("a later read", lambda: chain.network.queries.count("") > 1)
        assert chain.network.grabs == [first]


def test_failed_releases_are_replaced_at_once_but_not_without_end(
    tmp_path: Path, monkeypatch
):
    monkeypatch.setattr(failed_retry, "CHECK_SECONDS", 0.1)
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.settings = {"failed_download_retry_enabled": True}
    bad = [f"{TITLE} v01 (2021) (Digital) (Bad {n})" for n in range(4)]
    for seeders, name in enumerate(bad):
        chain.network.release(name, seeders=50 - seeders, content=not_a_book)
    broken, good = (f"{TITLE} v02 (2021) (Digital) ({n})" for n in ("Broken", "Good"))
    chain.network.release(broken, seeders=50, content=not_a_book)
    chain.network.release(good, seeders=5)
    with chain.running():
        chain.add()
        # Nobody lets time pass here: no later Wanted search takes part.
        chain.wait_for_status(good, "imported")
        chain.wait_for_status(bad[2], "failed")
        chain.wait_until_wanted(("1", None))
        time.sleep(1)
        assert bad[3] not in chain.network.grabs
        assert sorted(chain.network.grabs) == sorted([*bad[:3], broken, good])


@pytest.mark.asyncio
async def test_a_locked_database_at_start_does_not_end_the_retries(monkeypatch):
    settings = SimpleNamespace(failed_download_retry_enabled=True, monitor_enabled=True)
    retry = failed_retry.FailedRetry(None, SimpleNamespace(settings=settings))
    monkeypatch.setattr(failed_retry, "CHECK_SECONDS", 0)
    monkeypatch.setattr(failed_retry, "latest_event", lambda _database: 7)
    monkeypatch.setattr(retry, "_state", dict)
    saved, ran = [], asyncio.Event()

    def save(state):
        saved.append(state)
        if len(saved) == 1:
            raise sqlite3.OperationalError("database is locked")

    async def run_once():
        ran.set()

    monkeypatch.setattr(retry, "_save", save)
    monkeypatch.setattr(retry, "run_once", run_once)
    await retry.start()
    await asyncio.wait_for(ran.wait(), 5)
    await retry.stop()
    assert saved[:2] == [{"last": 7}] * 2


def test_a_failure_of_this_host_starts_no_search(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.network.release(f"{TITLE} v01 (2021) (Digital)", seeders=5)
    chain.network.finish_downloads = False
    with chain.running():
        chain.add()
        job = chain.wait("a grab", lambda: list(chain.downloads().values()))[0]
        update = chain.database.update_torrent_download
        update(job["id"], status="failed", message="disk", failure_scope="local")
        assert release_failures(chain.database) == []
        update(job["id"], status="queued")
        update(job["id"], status="failed", message=REMOVED_EXTERNALLY)
        assert release_failures(chain.database) == []
        update(job["id"], status="queued")
        update(
            job["id"],
            status="failed",
            message=REMOVED_EXTERNALLY.replace("qBittorrent", "SABnzbd"),
        )
        assert release_failures(chain.database) == []
        update(job["id"], status="queued")
        update(job["id"], status="failed", message="No peers")
        (failure,) = release_failures(chain.database, volume="1")
        assert failure["release_title"] == job["title"]
        assert release_failures(chain.database, volume="2") == []
        assert release_failures(chain.database, after=failure["id"]) == []


def test_a_comic_lives_in_its_own_folder_and_survives_a_missing_disk(tmp_path):
    """Routed on add, imported and read there, left alone while it is away."""

    release = f"{TITLE} 002 (2021) (Digital)"
    chain = Chain(tmp_path, catalogue_work(type="comic", status="releasing"))
    chain.network.release(release, seeders=20)
    comics = tmp_path / "comics"
    comics.mkdir()
    with chain.running():
        response = chain.client.post(
            "/api/library/roots",
            json={"path": str(comics), "label": "Comics", "categories": ["comic"]},
        )
        assert response.status_code == 201, response.text
        folder = response.json()["id"]
        chain.add(chapters=2)
        series = chain.get(f"/api/manga/{chain.manga_id}")
        assert series["library_root_id"] == folder
        chain.wait_for_status(release, "imported")
        chain.wait_until_wanted((None, "1"))
        owned = chain.read_only_book()
        stored = Path(chain.database.get_chapter(owned["id"])["library_path"])
        assert stored.is_file() and stored.is_relative_to(comics)
        assert not list((tmp_path / "library").rglob("*.cbz"))

    away = tmp_path / "comics-away"
    comics.rename(away)
    comics.mkdir()
    with chain.running():
        # The empty mount point is not a deleted book.
        chain.wait_until_wanted((None, "1"))
        chapters = chain.get(f"/api/manga/{chain.manga_id}")["chapters"]
        assert [item["id"] for item in chapters if item["downloaded"]] == [owned["id"]]
        listed = chain.get("/api/library/roots")["roots"]
        assert [item["available"] for item in listed] == [True, False]
        assert list(comics.iterdir()) == []

    comics.rmdir()
    away.rename(comics)
    with chain.running():
        assert chain.read_only_book()["id"] == owned["id"]
        # Off to the main library, by the real worker, and still readable.
        response = chain.client.post(
            f"/api/manga/{chain.manga_id}/move", json={"library_root": "default"}
        )
        assert response.status_code == 202, response.text
        chain.wait("the move", lambda: not chain.get("/api/library/moves")["moves"])
        assert chain.read_only_book()["id"] == owned["id"]
        moved = Path(chain.database.get_chapter(owned["id"])["library_path"])
        assert moved.is_relative_to(tmp_path / "library")
        assert moved.relative_to(tmp_path / "library") == stored.relative_to(comics)
        assert not list(comics.rglob("*.cbz"))
        chain.wait_until_wanted((None, "1"))
        assert chain.client.delete(f"/api/library/roots/{folder}").status_code == 200


def test_an_issue_is_searched_on_internet_archive_without_prowlarr(
    tmp_path: Path, monkeypatch
):
    """A comic with Prowlarr off: the issue dialog lists the archive's books (#239)."""
    from tankarr.internet_archive import PROVIDER_NAME, InternetArchiveClient

    name = f"{TITLE} 002 (2021)"
    asked: list[str] = []

    async def archive(_client, title, language, limit=50):
        asked.append(title)
        return [
            {
                "id": "b" * 40,
                "provider": PROVIDER_NAME,
                "protocol": "http",
                "indexer": "Internet Archive",
                "title": name,
                "language": "en",
                "category": "Internet Archive",
                "size_bytes": 30_000_000,
                "seeders": 0,
                "leechers": 0,
                "downloads": 3,
                "info_hash": "b" * 40,
                "publish_at": None,
                "source_url": "https://archive.org/details/fixture",
                "download_ref": "https://archive.org/download/fixture/issue.cbz",
                "volume": None,
                "chapter": "2",
                "match_score": 100,
            }
        ]

    monkeypatch.setattr(InternetArchiveClient, "search", archive)
    chain = Chain(tmp_path, catalogue_work(status="releasing"))
    chain.settings = {
        "wanted_search_enabled": False,
        "prowlarr_enabled": False,
        "internet_archive_enabled": True,
    }
    with chain.running():
        chain.add(chapters=2, category="comic")
        found = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search", json={"chapter": "2"}
        ).json()["torrent"]
        automatic = chain.client.post(
            f"/api/manga/{chain.manga_id}/chapters/search/automatic",
            json={"chapter": "2"},
        ).json()
        grabbed = [item["title"] for item in chain.get("/api/torrents")]

    assert automatic["state"] == "queued", automatic
    assert grabbed == [name]
    assert asked == [TITLE]
    assert found["providers"] == {PROVIDER_NAME: 1}
    assert [item["title"] for item in found["results"]] == [name]
    assert chain.network.queries == []
