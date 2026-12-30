from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path
from threading import Event, Lock
from time import monotonic, sleep
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tankarr.app import create_app
from tankarr.config import Settings


def image_bytes(size: tuple[int, int], color: str) -> bytes:
    output = BytesIO()
    Image.new("RGB", size, color=color).save(output, format="JPEG")
    return output.getvalue()


def wait_for_library(client: TestClient) -> None:
    deadline = monotonic() + 10
    while monotonic() < deadline:
        if client.get("/api/ready").status_code == 200:
            return
        sleep(0.05)
    pytest.fail("Tankarr did not become ready for library mutations")


def seed_reader(
    tmp_path: Path,
    *,
    sizes=((800, 1200), (800, 1200)),
    original_language: str | None = None,
):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        reader_kind="tankarr",
        monitor_enabled=False,
        metadata_enabled=False,
        suwayomi_enabled=False,
    )
    identity = "0123456789abcdef0123456789abcdef"
    settings.data_dir.mkdir(parents=True)
    settings.library_dir.mkdir(parents=True)
    (settings.data_dir / ".tankarr-library-id").write_text(identity + "\n")
    (settings.library_dir / ".tankarr-library-id").write_text(identity + "\n")
    app = create_app(settings)
    database = app.state.database
    database.upsert_manga(
        {
            "id": "series-1",
            "provider": "local",
            "title": "Reader Example",
            "description": "",
            "authors": [],
            "original_language": original_language,
            "available_languages": ["en"],
        },
        "en",
        "none",
    )
    chapters = []
    for number in (1, 2):
        chapters.append(
            {
                "id": f"book-{number}",
                "manga_id": "series-1",
                "volume": str(number),
                "chapter": None,
                "release_unit": "volume",
                "title": "",
                "language": "en",
                "provider": "local",
                "groups": [],
                "publish_at": f"2026-01-0{number}T00:00:00+00:00",
                "source_url": "",
                "pages": len(sizes),
                "version": 1,
            }
        )
    database.upsert_chapters("series-1", chapters)
    for number in (1, 2):
        path = (
            settings.library_dir / "Reader Example" / f"Reader Example - v{number}.cbz"
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(path, "w") as archive:
            # Deliberately lexical-hostile names prove natural page ordering.
            archive.writestr("page-10.jpg", image_bytes(sizes[1], "blue"))
            archive.writestr("page-2.jpg", image_bytes(sizes[0], "red"))
            archive.writestr("ComicInfo.xml", "<ComicInfo />")
        database.mark_chapter_downloaded(f"book-{number}", path)
    return app, database


def test_native_reader_serves_cbz_without_saving_implicit_progress(
    tmp_path: Path, monkeypatch
):
    app, database = seed_reader(tmp_path)
    with TestClient(app) as client:
        # Opening a local book must not decode its remote release inventory.
        monkeypatch.setattr(
            database,
            "list_all_chapters",
            Mock(side_effect=AssertionError("remote inventory read")),
        )
        link = client.get("/api/manga/series-1/reader-link").json()
        manifest = client.get("/api/reader/books/book-1").json()
        first = client.get("/api/reader/books/book-1/pages/0")
        cached = client.get(
            "/api/reader/books/book-1/pages/0",
            headers={"If-None-Match": first.headers["etag"]},
        )

    assert link["reader"] == "tankarr"
    assert link["url"] == "#/reader/book-1"
    assert [item["chapter_id"] for item in link["books"]] == ["book-1", "book-2"]
    assert manifest["page_index"] == 0
    assert (
        manifest["page_version"]
        == database.get_chapter("book-1")["library_sha256"][:16]
    )
    assert manifest["display_mode"] == "manga"
    assert manifest["reading_direction"] == "rtl"
    assert manifest["next_release_id"] == "book-2"
    assert first.status_code == 200
    assert first.content == image_bytes((800, 1200), "red")
    assert cached.status_code == 304
    assert database.reader_bookmark("series-1", user_id=1) is None


@pytest.mark.asyncio
async def test_reader_serves_pages_concurrently_without_unbounded_decompression(
    tmp_path: Path, monkeypatch
):
    import asyncio

    import httpx

    app, _database = seed_reader(tmp_path)
    original_read = zipfile.ZipFile.read
    guard = Lock()
    active = 0
    peak = 0

    def slow_read(self, *args, **kwargs):
        nonlocal active, peak
        with guard:
            active += 1
            peak = max(peak, active)
        try:
            sleep(0.05)
            return original_read(self, *args, **kwargs)
        finally:
            with guard:
                active -= 1

    monkeypatch.setattr(zipfile.ZipFile, "read", slow_read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = await asyncio.gather(
            *(
                client.get(f"/api/reader/books/book-{book}/pages/{page}")
                for book in (1, 2)
                for page in (0, 1)
            )
        )

    assert all(response.status_code == 200 for response in responses)
    assert peak == 2


@pytest.mark.asyncio
async def test_reader_finishes_an_open_page_when_the_book_moves(tmp_path, monkeypatch):
    import asyncio

    import httpx

    app, database = seed_reader(tmp_path)
    source = Path(database.get_chapter("book-1")["library_path"])
    destination = source.with_name("moved.cbz")
    entered = Event()
    resume = Event()
    original_read = zipfile.ZipFile.read

    def paused_read(self, *args, **kwargs):
        entered.set()
        if not resume.wait(timeout=5):
            raise TimeoutError("Page read was not resumed")
        return original_read(self, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "read", paused_read)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        request = asyncio.create_task(client.get("/api/reader/books/book-1/pages/0"))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            async with app.state.service._mutation_lock:
                source.rename(destination)
                database.mark_chapter_downloaded("book-1", destination)
        finally:
            resume.set()
        assert (await request).status_code == 200
        assert (await client.get("/api/reader/books/book-1/pages/0")).status_code == 200


def test_bookmark_is_the_only_resume_state_and_can_be_removed(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    with TestClient(app) as client:
        saved = client.put(
            "/api/reader/series/series-1/bookmark",
            json={"release_id": "book-2", "page_index": 1},
        )
        link = client.get("/api/manga/series-1/reader-link").json()
        manifest = client.get("/api/reader/books/book-2").json()
        removed = client.delete("/api/reader/series/series-1/bookmark")

    assert saved.status_code == 200
    assert link["url"] == "#/reader/book-2?page=2"
    assert link["bookmark"]["label"] == "Volume 2"
    assert manifest["page_index"] == 1
    assert manifest["bookmarked"] is True
    assert removed.status_code == 204
    assert database.reader_bookmark("series-1", user_id=1) is None


def test_bookmarks_list_collects_series_and_tracks_removed_books(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    database.upsert_manga(
        {
            "id": "series-2",
            "provider": "local",
            "title": "Another Series",
            "description": "",
            "authors": [],
            "available_languages": ["en"],
        },
        "en",
        "none",
    )
    database.upsert_chapters(
        "series-2",
        [
            {
                "id": "other-book",
                "manga_id": "series-2",
                "volume": "3",
                "chapter": None,
                "release_unit": "volume",
                "title": "",
                "language": "en",
                "provider": "local",
                "groups": [],
                "publish_at": "2026-01-03T00:00:00+00:00",
                "source_url": "",
                "pages": 2,
                "version": 1,
            }
        ],
    )
    database.mark_chapter_downloaded(
        "other-book", Path(database.get_chapter("book-1")["library_path"])
    )
    with TestClient(app) as client:
        assert client.get("/api/reader/bookmarks").json() == []
        assert (
            client.put(
                "/api/reader/series/series-1/bookmark",
                json={
                    "release_id": "book-2",
                    "page_index": 1,
                },
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/reader/series/series-2/bookmark",
                json={
                    "release_id": "other-book",
                    "page_index": 0,
                },
            ).status_code
            == 200
        )
        bookmarks = client.get("/api/reader/bookmarks").json()
        assert {item["manga_id"] for item in bookmarks} == {"series-1", "series-2"}
        by_series = {item["manga_id"]: item for item in bookmarks}
        assert by_series["series-1"]["label"] == "Volume 2"
        assert by_series["series-1"]["url"] == "#/reader/book-2?page=2"
        assert by_series["series-2"]["manga_title"] == "Another Series"
        assert by_series["series-2"]["url"] == "#/reader/other-book?page=1"
        assert all(item["updated_at"] for item in bookmarks)

        assert client.delete("/api/reader/series/series-1/bookmark").status_code == 204
        assert [
            item["manga_id"] for item in client.get("/api/reader/bookmarks").json()
        ] == ["series-2"]
        with database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET downloaded=0 WHERE id='other-book'"
            )
        assert client.get("/api/reader/bookmarks").json() == []


def test_reader_mode_uses_page_shape_global_and_series_precedence(tmp_path: Path):
    app, database = seed_reader(tmp_path, sizes=((600, 2400), (600, 2600)))
    with TestClient(app) as client:
        automatic = client.get("/api/reader/books/book-1").json()
        app.state.settings.reader_display_mode = "manga"
        global_choice = client.get("/api/reader/books/book-1").json()
        database.update_manga("series-1", {"reader_mode_override": "webtoon"})
        series_choice = client.get("/api/reader/books/book-1").json()

    assert (automatic["display_mode"], automatic["display_mode_source"]) == (
        "webtoon",
        "page_shape",
    )
    assert (global_choice["display_mode"], global_choice["display_mode_source"]) == (
        "manga",
        "global",
    )
    assert (series_choice["display_mode"], series_choice["display_mode_source"]) == (
        "webtoon",
        "series",
    )


def test_chinese_books_read_left_to_right_by_default(tmp_path: Path):
    app, _database = seed_reader(tmp_path, original_language="zh")
    with TestClient(app) as client:
        manifest = client.get("/api/reader/books/book-1").json()

    assert manifest["display_mode"] == "manga"
    assert manifest["reading_direction"] == "ltr"


@pytest.mark.parametrize(
    ("original_language", "expected"),
    [("en", "ltr"), ("it", "ltr"), ("pt-BR", "ltr"), ("ja", "rtl")],
)
def test_paged_direction_uses_original_language_of_local_import(
    tmp_path: Path, original_language: str, expected: str
):
    app, _ = seed_reader(tmp_path, original_language=original_language)
    with TestClient(app) as client:
        manifest = client.get("/api/reader/books/book-1").json()

    assert manifest["display_mode"] == "manga"
    assert manifest["reading_direction"] == expected


def test_series_can_override_paged_reading_direction_and_reset_it(tmp_path: Path):
    app, database = seed_reader(tmp_path, original_language="ja")
    with TestClient(app) as client:
        automatic = client.get("/api/reader/books/book-1").json()
        wait_for_library(client)
        updated = client.patch("/api/manga/series-1", json={"reader_direction": "ltr"})
        left_to_right = client.get("/api/reader/books/book-1").json()
        reset = client.patch(
            "/api/manga/series-1", json={"reader_direction": "automatic"}
        )
        restored = client.get("/api/reader/books/book-1").json()

    assert updated.status_code == reset.status_code == 200
    assert automatic["reading_direction"] == "rtl"
    assert left_to_right["reading_direction"] == "ltr"
    assert restored["reading_direction"] == "rtl"
    assert database.get_manga("series-1")["reader_direction_override"] is None


def test_manhua_catalogue_family_does_not_force_vertical_reader(tmp_path: Path):
    app, database = seed_reader(tmp_path, original_language="zh")
    database.save_series_metadata(
        "series-1",
        {
            "content_kind": "webtoon",
            "classification": {"kind": "webtoon", "subtype": "Manhua"},
            "reading_direction": "LEFT_TO_RIGHT",
        },
        artwork_path=None,
        artwork_sha256=None,
        artwork_media_type=None,
        source_status=[],
    )
    with TestClient(app) as client:
        paged = client.get("/api/reader/books/book-1").json()
        metadata = database.get_series_metadata("series-1") or {}
        explicit = dict(metadata.get("data") or {})
        explicit["official_links"] = [
            {"url": "https://www.webtoons.com/en/example/list"}
        ]
        database.save_series_metadata(
            "series-1",
            explicit,
            artwork_path=None,
            artwork_sha256=None,
            artwork_media_type=None,
            source_status=[],
        )
        vertical = client.get("/api/reader/books/book-1").json()

    assert (paged["display_mode"], paged["reading_direction"]) == ("manga", "ltr")
    assert (vertical["display_mode"], vertical["reading_direction"]) == (
        "webtoon",
        "ltr",
    )


def test_reader_modes_can_be_saved_globally_and_per_series(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        global_update = client.put(
            "/api/settings", json={"reader_display_mode": "webtoon"}
        )
        series_update = client.patch(
            "/api/manga/series-1", json={"reader_mode": "manga"}
        )

    assert global_update.status_code == 200
    assert app.state.settings.reader_display_mode == "webtoon"
    assert series_update.status_code == 200
    assert database.get_manga("series-1")["reader_mode_override"] == "manga"


def test_reader_rejects_paths_outside_the_managed_library(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    outside = tmp_path / "outside.cbz"
    with zipfile.ZipFile(outside, "w") as archive:
        archive.writestr("page.jpg", image_bytes((10, 10), "black"))
    database.mark_chapter_downloaded("book-1", outside)

    with TestClient(app) as client:
        response = client.get("/api/reader/books/book-1")

    assert response.status_code == 403
    assert response.json()["detail"] == "Unsafe library path"


@pytest.mark.asyncio
async def test_native_reader_reconciliation_does_not_inventory_the_library(
    tmp_path: Path,
):
    app, _database = seed_reader(tmp_path)
    inventory = Mock(side_effect=AssertionError("library inventory was requested"))
    app.state.service._tracked_library_relative_paths = inventory

    result = await app.state.service.reconcile_komga_library()

    assert result == {
        "configured": True,
        "reader_independent": True,
        "ready": True,
        "triggered": False,
    }
    inventory.assert_not_called()


def test_bookmark_survives_reading_and_moves_only_on_an_explicit_save(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    with TestClient(app) as client:
        assert (
            client.put(
                "/api/reader/series/series-1/bookmark",
                json={"release_id": "book-1", "page_index": 1},
            ).status_code
            == 200
        )
        saved = database.reader_bookmark("series-1", user_id=1)
        for book in ("book-1", "book-2"):
            assert client.get(f"/api/reader/books/{book}").status_code == 200
            assert client.get(f"/api/reader/books/{book}/pages/1").status_code == 200
        assert database.reader_bookmark("series-1", user_id=1) == saved
        assert (
            client.put(
                "/api/reader/series/series-1/bookmark",
                json={"release_id": "book-2", "page_index": 0},
            ).status_code
            == 200
        )
        assert client.get("/api/reader/books/book-1").json()["bookmarked"] is False
        link = client.get("/api/manga/series-1/reader-link").json()
        assert link["bookmark"] == {
            "chapter_id": "book-2",
            "page_index": 0,
            "label": "Volume 2",
            "url": "#/reader/book-2?page=1",
        }
        assert client.delete("/api/reader/series/series-1/bookmark").status_code == 204
        assert client.get("/api/manga/series-1/reader-link").json()["bookmark"] is None
        assert client.get("/api/reader/books/book-2").json()["page_index"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["manifest", "page", "bookmark"])
async def test_reader_follows_a_book_caught_in_the_middle_of_a_move(
    tmp_path, operation
):
    import asyncio

    import httpx

    app, database = seed_reader(tmp_path)
    original = Path(database.get_chapter("book-1")["library_path"])
    destination = original.with_name("organized.cbz")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        async with app.state.service._mutation_lock:
            original.rename(destination)
            if operation == "bookmark":
                request = client.put(
                    "/api/reader/series/series-1/bookmark",
                    json={"release_id": "book-1", "page_index": 1},
                )
            else:
                suffix = "/pages/0" if operation == "page" else ""
                request = client.get("/api/reader/books/book-1" + suffix)
            task = asyncio.create_task(request)
            await asyncio.sleep(0.03)
            assert not task.done()
            database.mark_chapter_downloaded("book-1", destination)
        response = await task
    assert response.status_code == 200
    if operation != "bookmark":
        assert database.reader_bookmark("series-1", user_id=1) is None


def test_partial_volume_tags_do_not_reorder_chapter_reader(tmp_path):
    from tankarr.native_reader import native_reader_link

    app, database = seed_reader(tmp_path)
    with database.connect() as connection:
        for number, chapter_number, volume in [(1, "1", None), (2, "15", "3")]:
            connection.execute(
                "UPDATE chapter_release SET release_unit='chapter', chapter=?, "
                "canonical_chapter=?, source_chapter=?, volume=? WHERE id=?",
                (
                    chapter_number,
                    chapter_number,
                    chapter_number,
                    volume,
                    f"book-{number}",
                ),
            )
    assert (
        native_reader_link(database, "series-1", user_id=1)["url"] == "#/reader/book-1"
    )
    with TestClient(app) as client:
        manifest = client.get("/api/reader/books/book-1").json()
    assert manifest["next_release_id"] == "book-2"


def test_reader_index_bound_to_archive_and_pages(tmp_path):
    import hashlib
    import json

    from tankarr.reader_index import navigation

    app, db = seed_reader(tmp_path)
    row = db.get_chapter("book-1")
    digest = hashlib.sha256(Path(row["library_path"]).read_bytes()).hexdigest()
    db.mark_chapter_downloaded("book-1", Path(row["library_path"]), digest)
    entry = {"release_id": "book-1", "pages": 2, "sections": [["3", 0], ["4.5", 1]]}
    (tmp_path / "data" / "reader-index.json").write_text(json.dumps({digest: entry}))
    with TestClient(app) as client:
        wait_for_library(client)
        manifest = client.get("/api/reader/books/book-1").json()
        assert manifest["book_title"] == "Volume 1 · Ch. 3–4.5"
        assert manifest["chapter_markers"][1] == {"number": "4.5", "page_index": 1}
        assert not db.reader_bookmark("series-1", user_id=1)
        assert "chapter_markers" not in client.get("/api/reader/books/book-2").json()
        assert (
            client.get("/api/manga/series-1/chapters").json()[0]["chapter_span"]
            == "3–4.5"
        )
        assert (
            client.get("/api/manga/series-1/units").json()["books"][0]["chapter_span"]
            == "3–4.5"
        )
    row = db.get_chapter("book-1")
    assert not navigation(row, {digest: entry}, 3)
    for invalid in [[["1", 2]], [["1", 0], ["2", 0]], [["1", True]], None]:
        assert not navigation(row, {digest: dict(entry, sections=invalid)})


def test_reader_owned_chapter_filter_preserves_language_and_excludes_candidates(
    tmp_path,
):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        with db.connect() as conn:
            conn.execute("UPDATE chapter_release SET downloaded=0 WHERE id='book-2'")
        path = "/api/manga/series-1/chapters"
        assert len(client.get(path).json()) == 2
        owned = client.get(path, params={"downloaded_only": True}).json()
        assert [row["id"] for row in owned] == ["book-1"]
        assert (
            client.get(path, params={"downloaded_only": True, "language": "fr"}).json()
            == []
        )


def test_reader_index_review_and_opt_in(tmp_path):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        assert not client.get("/api/settings").json()["reader_auto_index"]["value"]
        assert (
            client.put("/api/settings", json={"reader_auto_index": True}).status_code
            == 200
        )
        path = "/api/reader/books/book-1"
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'",
                ("a" * 64,),
            )
        assert client.get("/api/reader/index").json()["pending"] >= 1
        data = {"revision": "b" * 64, "sections": [["1", 0], ["2", 1]]}
        assert client.put(path + "/index", json=data).status_code == 409
        data["revision"] = client.get(path).json()["index_revision"]
        assert (
            client.put(
                path + "/index", json={**data, "sections": [["2", 2]]}
            ).status_code
            == 422
        )
        assert client.put(path + "/index", json=data).status_code == 200
        assert client.get(path).json()["chapter_span"] == "1–2"
        assert client.get("/api/reader/index").json()["indexed"] == 1
        assert (
            client.put("/api/settings", json={"reader_auto_index": False}).status_code
            == 200
        )
        assert client.get(path).json()["chapter_span"] == "1–2"
        assert not db.reader_bookmark("series-1", user_id=1)


def test_a_book_without_chapters_says_so_wherever_it_is_listed(tmp_path):
    import json

    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        for number in (1, 2):
            with db.connect() as conn:
                conn.execute(
                    "UPDATE chapter_release SET library_sha256=? WHERE id=?",
                    (str(number) * 64, f"book-{number}"),
                )
        body = {"revision": "1" * 64, "sections": [], "single": True}
        assert (
            client.put("/api/reader/books/book-1/index", json=body).status_code == 200
        )

        manifest = client.get("/api/reader/books/book-1").json()
        assert manifest["book_title"] == "Volume 1 · No chapters"
        assert manifest["no_chapters"] is True
        assert "chapter_span" not in manifest
        rows = client.get("/api/manga/series-1/chapters").json()
        assert [row.get("no_chapters") for row in rows] == [True, None]
        books = client.get("/api/manga/series-1/units").json()["books"]
        assert [book.get("no_chapters") for book in books] == [True, None]
        app_books = client.get("/v1/series/series-1").json()["books"]
        assert [book["label"] for book in app_books] == [
            "Volume 1 · No chapters",
            "Volume 2",
        ]

        # A mark that nobody checked, or a book left out for another reason,
        # does not say anything about the chapters.
        records = tmp_path / "data" / "reader-scans.json"
        scans = json.loads(records.read_text())
        for entry in ({"source": "single"}, {"source": "excluded", "worker": "manual"}):
            scans["2" * 64] = {"release_id": "book-2", "pages": 2, **entry}
            records.write_text(json.dumps(scans))
            title = client.get("/api/reader/books/book-2").json()["book_title"]
            assert title == "Volume 2"


def test_only_verified_duplicate_editions_are_omitted_from_sequence(tmp_path):
    import json

    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'",
                ("c" * 64,),
            )
            conn.execute(
                "UPDATE chapter_release SET library_sha256=?,release_unit='chapter',volume=NULL,chapter='22' WHERE id='book-2'",
                ("d" * 64,),
            )
        entry = {
            "pages": 2,
            "sections": [["19", 0]],
            "release_id": "book-1",
            "alternates": [{"release_id": "book-2", "sha256": "d" * 64}],
        }
        (tmp_path / "data" / "reader-index.json").write_text(
            json.dumps({"c" * 64: entry})
        )
        assert client.get("/api/reader/books/book-1").json()["next_release_id"] is None
        assert (
            len(client.get("/api/manga/series-1/chapters?downloaded_only=true").json())
            == 1
        )
        assert len(client.get("/api/manga/series-1/chapters").json()) == 2
        assert client.get("/api/reader/books/book-2").status_code == 200
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-2'",
                ("e" * 64,),
            )
        assert (
            client.get("/api/reader/books/book-1").json()["next_release_id"] == "book-2"
        )


def test_ocr_conflicts_require_review_and_offsets_are_corrected():
    from tankarr.reader_scan import discover

    pages = {
        1: "Chapter 3   Start    4\nChapter 4   Wedding    22",
        5: "Chapter 3",
        23: "Chapter 22",
    }
    proposal = discover(30, lambda i: pages.get(i, ""))
    assert proposal == {"source": "review", "suggested": [["3", 5], ["4", 23]]}
    pages[23] = "Chapter 4"
    assert discover(30, lambda i: pages.get(i, "")) == {
        "source": "ocr",
        "sections": [["3", 5], ["4", 23]],
    }
    assert discover(2, lambda i: "Chapter 183") == {"source": "review"}


def test_section_and_episode_headings_are_discovered():
    from tankarr.reader_scan import discover

    pages = {
        1: "Section 14   Pursuit    6\nSection 15   Proof    24",
        5: "Section 14",
        23: "Section 15",
    }
    assert discover(30, lambda i: pages.get(i, "")) == {
        "source": "ocr",
        "sections": [["14", 5], ["15", 23]],
    }
    pages = {
        1: "Episode 1   Start    6\nEpisode 2   Wedding    24",
        5: "Episode 1",
        23: "Episode 2",
    }
    assert discover(30, lambda i: pages.get(i, "")) == {
        "source": "ocr",
        "sections": [["1", 5], ["2", 23]],
    }


def setup_review(app, db, client):
    from tankarr.reader_scan import persist

    wait_for_library(client)
    with db.connect() as conn:
        conn.execute(
            "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'", ("a" * 64,)
        )
    row = db.get_chapter("book-1")
    persist(app.state.settings.data_dir, row, {"source": "review"})
    assert (
        client.put(
            "/api/settings",
            json={"reader_auto_index": True, "reader_index_workers": True},
        ).status_code
        == 200
    )


def test_review_worker_opt_in_lease_and_manual_priority(tmp_path):
    app, db = seed_reader(tmp_path)
    root = "/api/reader/index"
    with TestClient(app) as client:
        wait_for_library(client)
        assert not client.get("/api/settings").json()["reader_index_workers"]["value"]
        assert client.post(root + "/claim", json={"engine": "ocr"}).status_code == 409
        setup_review(app, db, client)
        job = client.post(root + "/claim", json={"engine": "ocr"}).json()
        assert job["pages"] == 2
        assert client.post(root + "/claim", json={"engine": "vision"}).json() is None
        assert (
            client.post(root + "/proposal", json={**job, "heartbeat": True}).status_code
            == 200
        )
        for bad in [[["1", 2]], [["2", 0], ["1", 1]], [["1", False]], [["abc", 0]]]:
            assert (
                client.post(
                    root + "/proposal", json={**job, "sections": bad}
                ).status_code
                == 422
            )
        assert (
            client.post(
                root + "/proposal", json={**job, "lease": "invalid", "sections": []}
            ).status_code
            == 409
        )
        path = "/api/reader/books/book-1"
        assert (
            client.put(
                path + "/index", json={**job, "sections": [["3", 0]]}
            ).status_code
            == 200
        )
        assert (
            client.post(
                root + "/proposal", json={**job, "sections": [["4", 0]]}
            ).status_code
            == 409
        )
        assert client.get(path).json()["chapter_span"] == "3"


def test_worker_vision_proposals_never_publish_or_move_progress(tmp_path, monkeypatch):
    import httpx

    from tankarr import index_worker

    app, db = seed_reader(tmp_path)
    labels = iter(["8", "9"])

    def ollama(url, **kwargs):
        assert url == "http://127.0.0.1:11434/api/chat"
        assert "headers" not in kwargs and kwargs["trust_env"] is False
        assert kwargs["json"]["messages"][0]["images"]
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"message": {"content": '{"chapter":"' + next(labels) + '"}'}},
        )

    monkeypatch.setattr(index_worker.httpx, "post", ollama)
    with TestClient(app) as client:
        setup_review(app, db, client)
        assert index_worker.run_one(client, "fixture-vision")
        assert not index_worker.run_one(client, "fixture-vision")
        book = client.get("/api/reader/books/book-1").json()
        assert book["index_suggestions"] == [["8", 0], ["9", 1]]
        assert not book.get("chapter_markers")
        assert not db.reader_bookmark("series-1", user_id=1)
        assert client.get("/api/reader/index").json()["review"][0]["worker"] == "vision"


def test_worker_stale_revision_and_disabled_queue(tmp_path):
    app, db = seed_reader(tmp_path)
    root = "/api/reader/index"
    with TestClient(app) as client:
        setup_review(app, db, client)
        job = client.post(root + "/claim", json={"engine": "ocr"}).json()
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'",
                ("b" * 64,),
            )
        assert (
            client.post(root + "/proposal", json={**job, "sections": []}).status_code
            == 409
        )
        assert (
            client.put("/api/settings", json={"reader_auto_index": False}).status_code
            == 200
        )
        assert client.post(root + "/claim", json={"engine": "ocr"}).status_code == 409


def test_worker_ocr_miss_can_be_reviewed_by_vision_once(tmp_path):
    app, db = seed_reader(tmp_path)
    root = "/api/reader/index"
    with TestClient(app) as client:
        setup_review(app, db, client)
        for engine in ("ocr", "vision"):
            job = client.post(root + "/claim", json={"engine": engine}).json()
            assert job["id"] == "book-1"
            assert (
                client.post(
                    root + "/proposal", json={**job, "sections": []}
                ).status_code
                == 200
            )
            assert client.post(root + "/claim", json={"engine": engine}).json() is None
        assert client.get(root).json()["single"] == 0
        assert client.get(root).json()["review"][0]["suggested"] is False


def test_worker_timeout_failure_backoff_and_retry(tmp_path, monkeypatch):
    from tankarr import reader_workers

    app, db = seed_reader(tmp_path)
    root = "/api/reader/index"
    clock = Mock()
    clock.monotonic.return_value = 1
    monkeypatch.setattr(reader_workers, "time", clock)
    with TestClient(app) as client:
        setup_review(app, db, client)

        def claim():
            return client.post(root + "/claim", json={"engine": "ocr"}).json()

        old = claim()
        clock.monotonic.return_value += 601
        job = claim()
        assert old["lease"] != job["lease"]
        assert (
            client.post(root + "/proposal", json={**old, "sections": []}).status_code
            == 409
        )
        assert (
            client.post(root + "/proposal", json={**job, "failed": True}).status_code
            == 200
        )
        assert claim() is None
        clock.monotonic.return_value += 901
        assert claim()["id"] == old["id"]


def test_only_interior_ocr_miss_with_stable_offsets_can_be_confirmed():
    from tankarr.reader_scan import discover

    pages = {
        0: "Chapter 1 A 4\nChapter 2 B 14\nChapter 3 C 24",
        4: "Chapter 1",
        24: "Chapter 3",
    }

    def scan():
        return discover(32, lambda p: pages.get(p, ""))

    assert scan() == {
        "source": "review",
        "suggested": [["1", 4], ["2", 14], ["3", 24]],
        "confirm_page": 14,
    }
    pages[14] = "Chapter 183"
    assert "confirm_page" not in scan()
    del pages[14]
    pages[25] = pages.pop(24)
    assert "confirm_page" not in scan()
    pages[14] = "Chapter 2"
    del pages[25]
    assert "confirm_page" not in scan()


@pytest.mark.parametrize(
    "engine,enabled,full,changed,publish",
    [
        ("ocr", True, True, False, True),
        ("vision", True, True, False, False),
        ("ocr", False, True, False, False),
        ("ocr", True, False, False, False),
        ("ocr", True, True, True, False),
    ],
)
def test_review_queue_confirms_only_complete_ocr(
    tmp_path, engine, enabled, full, changed, publish
):
    from tankarr.reader_index import indexes
    from tankarr.reader_scan import persist
    from tankarr.reader_workers import ReviewQueue

    settings = Mock(
        data_dir=tmp_path,
        restored_safe_mode=False,
        reader_auto_index=True,
        reader_index_workers=True,
        reader_confirm_ocr=enabled,
    )
    db = Mock()
    row = dict(
        id="book",
        library_sha256="b" * 64,
        downloaded=True,
        release_unit="volume",
        pages=34,
    )
    db.get_chapter.return_value = row
    expected = [["1", 4], ["2", 14], ["3", 24]]
    assert persist(
        tmp_path, row, {"source": "review", "suggested": expected, "confirm_page": 14}
    )
    queue = ReviewQueue(settings, db)
    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr("tankarr.reader_workers.inventory", lambda db: [row])
        job = queue.claim(engine)
    sections = [["1", 4], ["2", 15], ["3", 24]] if changed else expected
    result = queue.update({**job, "sections": sections, "complete_ocr": full})
    assert result["review"] is not publish
    entry = indexes(tmp_path)[row["library_sha256"]]
    if publish:
        assert entry["source"] == "ocr" and entry["sections"] == expected
    else:
        assert entry["source"] == "review" and "sections" not in entry


def test_worker_full_pass_confirms_server_contents_in_reader(tmp_path, monkeypatch):
    from tankarr import index_worker
    from tankarr.reader_scan import discover, persist

    app, db = seed_reader(tmp_path, sizes=((80, 120),) * 11)
    with zipfile.ZipFile(db.get_chapter("book-1")["library_path"], "a") as archive:
        for i in range(11, 20):
            archive.writestr(f"page-{i}.jpg", image_bytes((80, 120), "white"))
    first = {
        0: "Chapter 1 A 2\nChapter 2 B 6\nChapter 3 C 10",
        1: "Chapter 1",
        9: "Chapter 3",
    }
    with TestClient(app) as client:
        wait_for_library(client)
        assert not client.get("/api/settings").json()["reader_confirm_ocr"]["value"]
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'",
                ("c" * 64,),
            )
        row = db.get_chapter("book-1")
        assert persist(
            app.state.settings.data_dir, row, discover(11, lambda i: first.get(i, ""))
        )
        assert (
            client.put(
                "/api/settings",
                json={
                    "reader_auto_index": True,
                    "reader_index_workers": True,
                    "reader_confirm_ocr": True,
                },
            ).status_code
            == 200
        )
        path = "/api/reader/books/book-1"
        assert not client.get(path).json().get("chapter_markers")
        full = {**first, 5: "Chapter 2"}
        pages = iter(range(11))
        monkeypatch.setattr(
            index_worker.subprocess,
            "run",
            lambda *a, **kw: Mock(stdout=full.get(next(pages), "").encode()),
        )
        assert index_worker.run_one(client)
        assert client.get(path).json()["chapter_markers"] == [
            {"number": str(i + 1), "page_index": p} for i, p in enumerate([1, 5, 9])
        ]
        assert not db.reader_bookmark("series-1", user_id=1)
        assert not index_worker.run_one(client)


def test_decimal_chapter_folders_are_read_after_their_whole_chapter():
    import io

    from tankarr.native_reader import archive_page_names

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name in ("ch4.1/001.jpg", "ch004/002.jpg", "ch004/001.jpg", "ch5/001.jpg"):
            archive.writestr(name, b"x")
    with zipfile.ZipFile(buffer) as archive:
        assert archive_page_names(archive) == (
            "ch004/001.jpg",
            "ch004/002.jpg",
            "ch4.1/001.jpg",
            "ch5/001.jpg",
        )
