from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.grimmory import GrimmoryLibraryClient, grimmory_book_path
from tankarr.reader_discovery import discover_reader
from tankarr.readers import READER_KINDS, READER_LABELS, resolve_reader_link
from tests.test_deletion import provision_library_identity
from tests.test_readers import seed, seed_downloaded_book

BROWSER = "http://192.0.2.60:6060"
INTERNAL = "http://grimmory:6060"
ROOT = "/books/manga"
SERIES_FOLDER = "Blue Period (Tsubasa Yamaguchi)"


def grimmory_book(
    book_id: int,
    path: str,
    *,
    series: str | None = "Blue Period",
    library_id: int = 1,
) -> dict[str, Any]:
    """A book as Grimmory's book lists return it (v3.6 field names)."""

    folder, _, name = path.rpartition("/")
    return {
        "id": book_id,
        "libraryId": library_id,
        "libraryName": "Manga",
        "libraryPath": {"id": library_id},
        "primaryFile": {
            "id": book_id,
            "bookId": book_id,
            "bookType": "CBX",
            "extension": "cbz",
            "fileName": name,
            "filePath": path,
            "fileSubPath": folder.rsplit("/", 1)[-1],
        },
        "metadata": {"title": name, "seriesName": series, "seriesNumber": 1.0},
    }


class FakeGrimmory:
    """Just enough of Grimmory's REST API for the clients under test."""

    def __init__(self, books: list[dict[str, Any]] | None = None):
        self.books = list(books or [])
        self.libraries = [
            {
                "id": 1,
                "name": "Manga",
                "watch": False,
                "paths": [{"id": 1, "path": ROOT}],
            },
            {
                "id": 2,
                "name": "Novels",
                "watch": False,
                "paths": [{"id": 2, "path": "/books/novels"}],
            },
        ]
        self.password = "fixture-password"
        self.logins: list[dict[str, Any]] = []
        self.refreshed: list[str] = []
        self.requests: list[httpx.Request] = []
        self.hosts: set[str] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.hosts.add(request.url.host)
        path = request.url.path
        if path == "/api/v1/healthcheck":
            return httpx.Response(
                200,
                json={
                    "status": 200,
                    "message": "Pong",
                    "data": {"status": "UP", "version": "v3.6.0"},
                },
            )
        if path == "/api/v1/auth/login" and request.method == "POST":
            body = json.loads(request.content)
            self.logins.append(body)
            if body.get("password") != self.password:
                return httpx.Response(401, json={"message": "Bad credentials"})
            return httpx.Response(
                200, json={"accessToken": "jwt-1", "refreshToken": "refresh-1"}
            )
        if request.headers.get("authorization") != "Bearer jwt-1":
            return httpx.Response(401, json={"message": "Unauthorized"})
        if path == "/api/v1/libraries" and request.method == "GET":
            return httpx.Response(200, json=self.libraries)
        if path == "/api/v1/books" and request.method == "GET":
            return httpx.Response(200, json=self.books)
        parts = path.strip("/").split("/")
        if parts[:3] == ["api", "v1", "libraries"] and len(parts) == 5:
            library_id = parts[3]
            if parts[4] == "book" and request.method == "GET":
                return httpx.Response(
                    200,
                    json=[
                        book
                        for book in self.books
                        if str(book["libraryId"]) == library_id
                    ],
                )
            if parts[4] == "refresh" and request.method == "PUT":
                self.refreshed.append(library_id)
                return httpx.Response(204)
        return httpx.Response(404, json={"message": "not found"})


def grimmory_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "data_dir": tmp_path / "data",
        "library_dir": tmp_path / "library",
        "monitor_enabled": False,
        "metadata_enabled": False,
        "reader_kind": "grimmory",
        "reader_url": BROWSER,
        "reader_internal_url": INTERNAL,
        "reader_username": "fixture-user",
        "reader_password": "fixture-password",
        "reader_library_path": ROOT,
    }
    values.update(overrides)
    return Settings(**values)


def patch_transport(monkeypatch: pytest.MonkeyPatch, module: str, fake: FakeGrimmory):
    def factory(**kwargs: Any) -> httpx.AsyncClient:
        kwargs.pop("verify", None)
        return httpx.AsyncClient(transport=httpx.MockTransport(fake.handler), **kwargs)

    monkeypatch.setattr(f"{module}.async_client", factory)


def grimmory_reader_settings(tmp_path: Path):
    settings, database = seed(tmp_path)
    settings.reader_kind = "grimmory"
    settings.reader_url = BROWSER
    settings.reader_internal_url = INTERNAL
    settings.reader_username = "fixture-user"
    settings.reader_password = "fixture-password"
    settings.reader_library_path = ROOT
    return settings, database


# -- reader kind --------------------------------------------------------------


def test_grimmory_is_an_accepted_reader_kind(tmp_path: Path):
    assert "grimmory" in READER_KINDS
    assert READER_LABELS["grimmory"] == "Grimmory"
    assert grimmory_settings(tmp_path, reader_kind=" Grimmory ").reader_kind == (
        "grimmory"
    )
    with pytest.raises(ValueError, match="grimmory"):
        grimmory_settings(tmp_path, reader_kind="booklore")


def test_book_path_prefers_the_absolute_file_path_and_rebuilds_it_otherwise():
    book = grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/Blue Period - Chapter 1.cbz")
    assert grimmory_book_path(book) == (
        f"{ROOT}/{SERIES_FOLDER}/Blue Period - Chapter 1.cbz"
    )
    del book["primaryFile"]["filePath"]
    book["libraryPath"] = {"id": 1, "path": ROOT}
    assert grimmory_book_path(book) == (
        f"{ROOT}/{SERIES_FOLDER}/Blue Period - Chapter 1.cbz"
    )
    assert grimmory_book_path({"id": 2}) == ""


# -- series and book links ----------------------------------------------------


@pytest.mark.asyncio
async def test_series_link_uses_the_series_name_of_the_matched_books(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    path = seed_downloaded_book(settings, database)
    relative = path.relative_to(settings.library_dir).as_posix()
    fake = FakeGrimmory(
        [
            grimmory_book(7, f"{ROOT}/{relative}"),
            grimmory_book(8, "/books/manga/Other/Other - Chapter 1.cbz", series="X"),
        ]
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )

    assert link["reader"] == "grimmory"
    assert link["label"] == "Grimmory"
    assert link["configured"] is True and link["available"] is True
    assert link["url"] == f"{BROWSER}/series/Blue%20Period"
    assert link["title"] == "Blue Period"
    assert link["books"] == [
        {"chapter_id": "chapter-1", "book_id": "7", "url": f"{BROWSER}/book/7"}
    ]
    assert link["matched_books"] == 1
    # The API goes through the internal route; links use the browser route.
    assert fake.hosts == {"grimmory"}
    assert fake.logins == [{"username": "fixture-user", "password": "fixture-password"}]


@pytest.mark.asyncio
async def test_series_name_is_url_encoded_in_the_link(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    relative = (
        seed_downloaded_book(settings, database)
        .relative_to(settings.library_dir)
        .as_posix()
    )
    fake = FakeGrimmory(
        [grimmory_book(7, f"{ROOT}/{relative}", series="Blue Period / Ao #1?")]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )
    assert link["url"] == f"{BROWSER}/series/Blue%20Period%20%2F%20Ao%20%231%3F"


@pytest.mark.asyncio
async def test_unindexed_series_is_reported(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    seed_downloaded_book(settings, database)
    fake = FakeGrimmory([])
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )
    assert link["available"] is False
    assert link["reason"] == "Grimmory has not indexed this series yet"


@pytest.mark.asyncio
async def test_books_in_several_series_are_not_linked_arbitrarily(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    first = seed_downloaded_book(settings, database)
    second = first.with_name("Blue Period - Chapter 2.cbz")
    second.write_bytes(b"book")
    database.upsert_chapters(
        "m1",
        [
            {
                "id": "chapter-2",
                "manga_id": "m1",
                "volume": "1",
                "chapter": "2",
                "title": "",
                "language": "en",
                "provider": "test",
                "groups": [],
                "publish_at": "2026-01-02T00:00:00+00:00",
                "source_url": "https://example.test/chapter-2",
                "pages": 10,
                "version": 1,
            }
        ],
    )
    database.mark_chapter_downloaded("chapter-2", second)
    root = settings.library_dir
    fake = FakeGrimmory(
        [
            grimmory_book(7, f"{ROOT}/{first.relative_to(root).as_posix()}"),
            grimmory_book(
                8,
                f"{ROOT}/{second.relative_to(root).as_posix()}",
                series="Blue Period Extra",
            ),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )
    assert link["available"] is False
    assert link["matched_books"] == 2
    assert "multiple Grimmory series" in link["reason"]


@pytest.mark.asyncio
async def test_books_are_matched_by_the_full_relative_path_suffix(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    relative = (
        seed_downloaded_book(settings, database)
        .relative_to(settings.library_dir)
        .as_posix()
    )
    name = relative.rsplit("/", 1)[-1]
    fake = FakeGrimmory(
        [
            # Same file name in another series folder: never a match.
            grimmory_book(5, f"{ROOT}/Other Series/{name}", series="Other"),
            # A different mount prefix still matches by the complete suffix.
            grimmory_book(7, f"/srv/library/{relative}"),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )
    assert link["available"] is True
    assert [book["book_id"] for book in link["books"]] == ["7"]


@pytest.mark.asyncio
async def test_bad_credentials_are_reported_without_the_password(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    seed_downloaded_book(settings, database)
    fake = FakeGrimmory([])
    fake.password = "another-password"
    async with httpx.AsyncClient(transport=httpx.MockTransport(fake.handler)) as c:
        link = await resolve_reader_link(
            settings, database, None, "m1", kavita_client=c
        )
    assert link["configured"] is True and link["available"] is False
    assert "rejected the username or password" in link["reason"]
    assert "fixture-password" not in json.dumps(link)


@pytest.mark.asyncio
async def test_missing_credentials_need_configuration(tmp_path: Path):
    settings, database = grimmory_reader_settings(tmp_path)
    settings.reader_password = None
    link = await resolve_reader_link(settings, database, None, "m1")
    assert link["configured"] is False
    assert "Grimmory needs a URL, username and password" in link["reason"]


# -- managed library ------------------------------------------------------------


@pytest.mark.asyncio
async def test_scan_refreshes_only_the_library_covering_the_library_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory(
        [
            grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/a.cbz"),
            grimmory_book(2, f"{ROOT}/Old/stale.cbz"),
            grimmory_book(3, "/books/novels/Book/novel.epub", library_id=2),
        ]
    )
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))

    report = await client.scan([f"{SERIES_FOLDER}/a.cbz", f"{SERIES_FOLDER}/b.cbz"])

    assert fake.refreshed == ["1"]
    assert report["configured"] is True
    assert report["reader"] == "grimmory" and report["reader_label"] == "Grimmory"
    assert report["triggered"] is True
    assert report["library_ids"] == ["1"]
    assert report["active_books"] == 2
    assert report["expected_books"] == 2
    assert report["matched_expected_books"] == 1
    assert report["missing_sample"] == [f"{ROOT}/{SERIES_FOLDER}/b.cbz"]
    assert report["stale_sample"] == [f"{ROOT}/Old/stale.cbz"]
    assert client.gates_readiness is False
    assert client.standalone is False
    assert client.supports_catalogue_metadata is False
    assert client.supports_catalogue_artwork is False

    await client.force_scan()
    assert fake.refreshed == ["1", "1"]
    # The token is reused across operations.
    assert len(fake.logins) == 1


@pytest.mark.asyncio
async def test_a_parent_library_folder_covers_the_library_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory()
    fake.libraries[1]["paths"] = [{"id": 2, "path": "/books"}]
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    await GrimmoryLibraryClient(grimmory_settings(tmp_path)).scan()
    assert fake.refreshed == ["1", "2"]


@pytest.mark.asyncio
async def test_scan_without_a_covering_library_names_the_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory()
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(
        grimmory_settings(tmp_path, reader_library_path="/data/comics")
    )
    with pytest.raises(ValueError, match="Library path"):
        await client.scan()
    assert fake.refreshed == []


@pytest.mark.asyncio
async def test_scan_with_bad_credentials_fails_without_refreshing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory()
    fake.password = "another-password"
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))
    with pytest.raises(ValueError, match="rejected the username or password"):
        await client.scan()
    assert fake.refreshed == []


@pytest.mark.asyncio
async def test_expired_token_logs_in_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory()
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))
    client._token = "expired"
    client._token_acquired_at = float("inf")
    await client.scan()
    assert len(fake.logins) == 1
    assert fake.refreshed == ["1"]


@pytest.mark.asyncio
async def test_unconfigured_client_does_nothing(tmp_path: Path):
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path, reader_password=None))
    assert client.configured is False
    assert await client.scan() == {"configured": False, "triggered": False}
    assert (await client.ensure_present(["a.cbz"]))["ready"] is True
    assert await client.probe() == {"configured": False}


@pytest.mark.asyncio
async def test_ensure_present_refreshes_only_when_a_book_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory([grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/a.cbz")])
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))

    present = await client.ensure_present([f"{SERIES_FOLDER}/a.cbz"])
    assert present["ready"] is True and present["triggered"] is False
    assert fake.refreshed == []

    missing = await client.ensure_present(
        [f"{SERIES_FOLDER}/a.cbz", f"{SERIES_FOLDER}/b.cbz"]
    )
    assert missing["ready"] is True and missing["triggered"] is True
    assert missing["missing_books"] == 1
    assert fake.refreshed == ["1"]


@pytest.mark.asyncio
async def test_sync_imported_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake = FakeGrimmory([grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/a.cbz")])
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))

    indexed = await client.sync_imported_path(f"{SERIES_FOLDER}/a.cbz")
    assert indexed["triggered"] is False and indexed["sync_pending"] is False
    assert fake.refreshed == []

    new = await client.sync_imported_path(f"{SERIES_FOLDER}/b.cbz")
    assert new["triggered"] is True and new["sync_pending"] is True
    assert new["path"] == f"{ROOT}/{SERIES_FOLDER}/b.cbz"
    assert fake.refreshed == ["1"]

    with pytest.raises(ValueError, match="Unsafe"):
        await client.sync_imported_path("../outside.cbz")


@pytest.mark.asyncio
async def test_reconcile_deleted_keeps_the_receipt_until_grimmory_drops_the_book(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory([grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/a.cbz")])
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))
    checks: list[int] = []

    pending = await client.reconcile_deleted(
        [f"{SERIES_FOLDER}/a.cbz"], safety_check=lambda: checks.append(1)
    )
    assert pending["sync_pending"] is True and pending["purged"] is False
    assert fake.refreshed == ["1"]
    assert len(checks) == 2

    fake.books = []  # the background rescan deleted the record
    done = await client.reconcile_deleted([f"{SERIES_FOLDER}/a.cbz"])
    assert done["sync_pending"] is False and done["purged"] is True
    assert fake.refreshed == ["1"]

    def unsafe() -> None:
        raise RuntimeError("restored")

    with pytest.raises(RuntimeError):
        await client.reconcile_deleted(["a.cbz"], safety_check=unsafe)


@pytest.mark.asyncio
async def test_probe_and_no_op_operations(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    fake = FakeGrimmory(
        [
            grimmory_book(1, f"{ROOT}/{SERIES_FOLDER}/a.cbz"),
            grimmory_book(2, f"{ROOT}/{SERIES_FOLDER}/b.cbz"),
            grimmory_book(3, f"{ROOT}/Other/c.cbz", series="Other"),
        ]
    )
    patch_transport(monkeypatch, "tankarr.grimmory", fake)
    client = GrimmoryLibraryClient(grimmory_settings(tmp_path))

    probe = await client.probe()
    assert probe["library_id"] == "1" and probe["library_name"] == "Manga"
    assert probe["book_count"] == 3 and probe["series_count"] == 2
    assert client.last_probe == probe

    trash = await client.purge_stale_trash([], path_exists=lambda _: False)
    assert trash["purged"] is False and trash["triggered"] is False
    prepared = await client.prepare_for_moves()
    assert prepared == {"configured": True, "ready": True, "triggered": False}
    assert fake.refreshed == []


# -- app wiring ---------------------------------------------------------------


def test_app_manages_grimmory_and_tests_its_connection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    settings = grimmory_settings(tmp_path)
    provision_library_identity(settings)
    fake = FakeGrimmory()
    patch_transport(monkeypatch, "tankarr.app", fake)
    app = create_app(settings)
    assert isinstance(app.state.service.komga, GrimmoryLibraryClient)
    client = TestClient(app, raise_server_exceptions=True)
    try:
        ok = client.post("/api/settings/test/reader", json={})
        assert ok.status_code == 200
        assert ok.json() == {"ok": True, "detail": "Grimmory reachable · 2 libraries"}

        rejected = client.post(
            "/api/settings/test/reader", json={"reader_password": "wrong-password"}
        )
        assert rejected.json() == {
            "ok": False,
            "error": "Grimmory rejected the username or password",
        }
    finally:
        client.close()


@pytest.mark.asyncio
async def test_discovers_grimmory_and_verifies_saved_credentials(tmp_path: Path):
    settings = grimmory_settings(tmp_path, reader_internal_url=None)
    fake = FakeGrimmory()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host in {"grimmory", "192.0.2.60"}:
            return fake.handler(request)
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_reader(settings, client=client)

    assert result["selected"] == {
        "kind": "grimmory",
        "label": "Grimmory",
        "internal_url": INTERNAL,
        "browser_url": BROWSER,
        "browser_port": 6060,
        "credentials": "accepted",
        "detail": "Grimmory found; saved credentials accepted",
    }
    assert "fixture-password" not in json.dumps(result)


@pytest.mark.asyncio
async def test_discovers_grimmory_on_its_docker_service_name(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    fake = FakeGrimmory()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "grimmory" and request.url.port == 6060:
            return fake.handler(request)
        return httpx.Response(404, text="not found")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await discover_reader(settings, client=client)

    assert result["selected"]["kind"] == "grimmory"
    assert result["selected"]["internal_url"] == INTERNAL
    assert result["selected"]["credentials"] == "required"
    assert fake.logins == []


@pytest.mark.asyncio
async def test_files_grouped_into_one_book_count_as_indexed_and_warn(tmp_path: Path):
    grouped = {
        "id": 3,
        "libraryId": 1,
        "primaryFile": {"filePath": "/books/manga/Series (A)/Series - v001 [en].cbz"},
        "alternativeFormats": [
            {"filePath": "/books/manga/Series (A)/Series - v002 c008 [en].cbz"}
        ],
        "metadata": {"seriesName": "Series"},
    }
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"accessToken": "t"})
        if request.url.path == "/api/v1/libraries":
            return httpx.Response(
                200,
                json=[
                    {"id": 1, "name": "Manga", "paths": [{"id": 1, "path": "/books"}]}
                ],
            )
        if request.url.path == "/api/v1/libraries/1/book":
            return httpx.Response(200, json=[grouped])
        return httpx.Response(204)

    settings = grimmory_settings(tmp_path, reader_library_path="/books/manga")
    client = GrimmoryLibraryClient(settings)
    client._client = lambda: httpx.AsyncClient(
        base_url=INTERNAL, transport=httpx.MockTransport(handler)
    )
    report = await client.ensure_present(
        ["Series (A)/Series - v001 [en].cbz", "Series (A)/Series - v002 c008 [en].cbz"]
    )

    assert report["triggered"] is False
    assert report["matched_expected_books"] == 2
    assert ("PUT", "/api/v1/libraries/1/refresh") not in calls
    assert "one book per file" in report["warnings"][0]
