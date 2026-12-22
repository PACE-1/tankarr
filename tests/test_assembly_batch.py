from __future__ import annotations

import zipfile
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.archive import sha256
from tankarr.assemble import AssemblyConflict
from tankarr.assembly_batch import BookAssemblyBatch, register_assembly_batch_routes
from tankarr.chapter_map import MapEntry
from tankarr.config import Settings
from tankarr.service import LibraryUnavailable
from tests.test_assemble import complete_book as complete_book
from tests.test_deletion import chapter, manga, provision_library_identity


@pytest.mark.asyncio
async def test_batch_requires_preview_and_returns_completed_books(complete_book):
    database, service, assembler, _paths = complete_book
    batch = BookAssemblyBatch(assembler)
    with pytest.raises(AssemblyConflict, match="Preview"):
        await batch.assemble("manga-1", None)
    preview = batch.preview("manga-1")
    assert [book["volume"] for book in preview["books"]] == ["12"]
    result = await batch.assemble("manga-1", preview["confirmation_snapshot"])
    assert len(result["assembled"]) == 1
    assert result["errors"] == []
    assert result["remaining"] == []
    assert not database.get_chapter("chapter-55")["downloaded"]


@pytest.mark.asyncio
async def test_batch_reports_partial_failure_without_claiming_success(
    complete_book, monkeypatch
):
    _database, service, assembler, _paths = complete_book
    batch = BookAssemblyBatch(assembler)
    preview = batch.preview("manga-1")
    monkeypatch.setattr(
        assembler, "assemble", AsyncMock(side_effect=AssemblyConflict("file changed"))
    )
    result = await batch.assemble("manga-1", preview["confirmation_snapshot"])
    assert result == {
        "assembled": [],
        "errors": [{"volume": "12", "message": "file changed"}],
        "remaining": ["12"],
    }


@pytest.mark.asyncio
async def test_automatic_assembly_is_opt_in_and_defers_when_busy(complete_book):
    database, service, assembler, paths = complete_book
    batch = BookAssemblyBatch(assembler)
    assert await batch.run_automatic() == {"assembled": 0, "errors": []}
    assert all(path.exists() for path in paths)
    service.settings.assemble_books_automatically = True
    batch.busy = lambda: True
    assert await batch.run_automatic() == {"assembled": 0, "errors": []}
    batch.busy = lambda: False
    assert await batch.run_automatic() == {"assembled": 1, "errors": []}
    assert all(not path.exists() for path in paths)


@pytest.mark.asyncio
async def test_automatic_assembly_respects_safe_mode(complete_book):
    database, service, assembler, paths = complete_book
    service.settings.assemble_books_automatically = True
    service.settings.restored_safe_mode = True
    assert await BookAssemblyBatch(assembler).run_automatic() == {
        "assembled": 0,
        "errors": [],
    }
    assert all(path.exists() for path in paths)


def test_api_persists_automatic_opt_in_without_starting_downloads(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data", library_dir=tmp_path / "library", reader_kind="none"
    )
    provision_library_identity(settings)
    app = create_app(settings)
    database = app.state.database
    database.upsert_manga(manga(), "en", "none")
    client = TestClient(app)
    try:
        for enabled in (True, False):
            response = client.patch(
                "/api/manga/manga-1", json={"assemble_books_automatically": enabled}
            )
            assert response.status_code == 422, response.text
            changed = client.put(
                "/api/settings", json={"assemble_books_automatically": enabled}
            )
            assert changed.status_code == 200, changed.text
            assert app.state.service.settings.assemble_books_automatically is enabled
        assert (
            client.post("/api/manga/manga-1/assemble?dry_run=true").status_code == 409
        )
        assert (
            client.post(
                "/api/manga/manga-1/volumes/1/assemble?dry_run=true"
            ).status_code
            == 409
        )
    finally:
        client.close()


@pytest.mark.asyncio
async def test_one_batch_confirmation_assembles_two_books(complete_book):
    database, service, assembler, _paths = complete_book
    add_second_book(database, service)
    batch = BookAssemblyBatch(assembler)
    preview = batch.preview("manga-1")
    assert [book["volume"] for book in preview["books"]] == ["12", "13"]
    result = await batch.assemble("manga-1", preview["confirmation_snapshot"])
    assert [book["volume"] for book in result["assembled"]] == ["12", "13"]
    assert result["errors"] == []
    assert result["remaining"] == []


def offer_books(monkeypatch, service, database, books):
    """Offer ready books per series; the assembler itself is replaced."""

    service.settings.assemble_books_automatically = True
    database.update_manga("manga-1", {"monitored": True})
    for manga_id in books.keys() - {"manga-1"}:
        database.upsert_manga(manga(manga_id), "en", "all")
        row = chapter(f"{manga_id}-1", "1")
        database.upsert_chapters(manga_id, [row])
        database.mark_chapter_downloaded(
            row["id"], service.settings.library_dir / f"{manga_id}.cbz"
        )
    monkeypatch.setattr(
        "tankarr.assembly_batch.load_series_units",
        lambda _database, manga_id: {
            "form": "volumes",
            "books": [
                {"volume": volume, "can_assemble": True} for volume in books[manga_id]
            ],
        },
    )


@pytest.mark.asyncio
async def test_failed_books_back_off_and_leave_the_limit_to_other_series(
    complete_book, monkeypatch
):
    database, service, assembler, _paths = complete_book
    books = {"manga-1": list("12345"), "manga-2": list("123456")}
    offer_books(monkeypatch, service, database, books)
    now = [1000.0]
    monkeypatch.setattr("tankarr.assembly_batch.monotonic", lambda: now[0])
    tried = []

    def preview(manga_id, volume):
        tried.append((manga_id, volume))
        if manga_id == "manga-1":
            raise AssemblyConflict("file changed")
        return {"confirmation_snapshot": "0" * 64}

    async def assemble(manga_id, volume, _snapshot):
        books[manga_id].remove(volume)

    monkeypatch.setattr(assembler, "preview", preview)
    monkeypatch.setattr(assembler, "assemble", assemble)
    batch = BookAssemblyBatch(assembler)

    first = await batch.run_automatic()
    assert [error["volume"] for error in first["errors"]] == list("12345")
    assert first["assembled"] == 4  # The limit still bounds the finished books.
    tried.clear()
    assert await batch.run_automatic() == {"assembled": 2, "errors": []}
    assert tried == [("manga-2", "5"), ("manga-2", "6")]

    # One hour, then two: each failure doubles the wait.
    now[0] += 3600
    assert len((await batch.run_automatic())["errors"]) == 5
    now[0] += 3600
    assert (await batch.run_automatic())["errors"] == []
    now[0] += 3600
    # A due retry waits for books that never failed.
    books["manga-2"] = ["7"]
    tried.clear()
    assert (await batch.run_automatic())["assembled"] == 1
    assert tried[0] == ("manga-2", "7")
    assert len(tried) == 6


@pytest.mark.asyncio
async def test_automatic_assembly_bounds_failures_without_starving_the_rest(
    complete_book, monkeypatch
):
    database, service, assembler, _paths = complete_book
    offer_books(
        monkeypatch, service, database, {"manga-1": [str(n) for n in range(1, 31)]}
    )
    preview = Mock(side_effect=AssemblyConflict("file changed"))
    monkeypatch.setattr(assembler, "preview", preview)
    batch = BookAssemblyBatch(assembler)
    assert len((await batch.run_automatic())["errors"]) == 20
    assert len((await batch.run_automatic())["errors"]) == 10
    assert len({call.args for call in preview.call_args_list}) == 30


@pytest.mark.asyncio
async def test_an_unavailable_library_ends_the_pass_without_blaming_books(
    complete_book, monkeypatch
):
    database, service, assembler, _paths = complete_book
    offer_books(monkeypatch, service, database, {"manga-1": ["1", "2"]})
    preview = Mock(side_effect=LibraryUnavailable("not mounted"))
    monkeypatch.setattr(assembler, "preview", preview)
    batch = BookAssemblyBatch(assembler)
    for attempts in (1, 2):
        assert len((await batch.run_automatic())["errors"]) == 1
        assert preview.call_count == attempts
        preview.assert_called_with("manga-1", "1")


def add_second_book(database, service):
    row = chapter("chapter-60", "60")
    database.upsert_chapters("manga-1", [row])
    path = service.settings.library_dir / "chapters" / "60.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("1.jpg", b"chapter60-first")
        archive.writestr("2.jpg", b"chapter60-last")
    database.mark_chapter_downloaded("chapter-60", path, sha256(path))
    database.replace_chapter_map(
        "manga-1",
        "operator",
        [
            *database.chapter_map("manga-1"),
            MapEntry(("13",), ("60",), True, source="operator"),
        ],
    )


def occupy_destination(service, assembler, volume):
    """Another book's file already sits where this one would be published."""

    plan = assembler._plan("manga-1", volume)
    path = Path(plan["destination"])
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("1.jpg", b"somebody else's page")
    return path


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicting, built", [("12", "13"), ("13", "12")])
async def test_a_file_conflict_stays_with_its_own_book(
    complete_book, conflicting, built
):
    database, service, assembler, _paths = complete_book
    add_second_book(database, service)
    foreign = occupy_destination(service, assembler, conflicting)
    before = foreign.read_bytes()
    app = FastAPI()
    register_assembly_batch_routes(app, BookAssemblyBatch(assembler))
    with TestClient(app) as client:
        url = "/api/manga/manga-1/assemble"
        preview = client.post(url, params={"dry_run": "true"}).json()
        response = client.post(
            url, params={"confirmation_snapshot": preview["confirmation_snapshot"]}
        )
    assert response.status_code == 200, response.text
    result = response.json()
    assert [book["volume"] for book in result["assembled"]] == [built]
    assert [error["volume"] for error in result["errors"]] == [conflicting]
    assert result["errors"][0]["message"]
    assert result["remaining"] == [conflicting]
    assert foreign.read_bytes() == before


@pytest.mark.asyncio
async def test_automatic_assembly_builds_the_book_after_a_file_conflict(complete_book):
    database, service, assembler, _paths = complete_book
    service.settings.assemble_books_automatically = True
    add_second_book(database, service)
    occupy_destination(service, assembler, "12")
    result = await BookAssemblyBatch(assembler).run_automatic()
    assert result["assembled"] == 1
    assert [error["volume"] for error in result["errors"]] == ["12"]


@pytest.mark.asyncio
async def test_legacy_series_flag_never_enables_automatic_assembly(complete_book):
    database, service, assembler, paths = complete_book
    database.update_manga("manga-1", {"assemble_books_automatically": True})
    assert not service.settings.assemble_books_automatically
    assert await BookAssemblyBatch(assembler).run_automatic() == {
        "assembled": 0,
        "errors": [],
    }
    assert all(path.exists() for path in paths)


@pytest.mark.asyncio
async def test_global_assembly_skips_explicit_chapter_series(complete_book):
    database, service, assembler, paths = complete_book
    service.settings.assemble_books_automatically = True
    database.update_manga("manga-1", {"series_unit_override": "chapters"})
    assert await BookAssemblyBatch(assembler).run_automatic() == {
        "assembled": 0,
        "errors": [],
    }
    assert all(path.exists() for path in paths)


@pytest.mark.asyncio
async def test_ready_chapters_prevent_late_whole_book_download(complete_book):
    database, service, assembler, paths = complete_book
    service.settings.assemble_books_automatically = True
    database.upsert_chapters(
        "manga-1",
        [
            {
                **chapter("late-book", "", volume="12"),
                "chapter": None,
                "release_unit": "volume",
            }
        ],
    )
    assert await service.create_missing_download_jobs("manga-1") == []
    assert await BookAssemblyBatch(assembler).run_automatic() == {
        "assembled": 1,
        "errors": [],
    }
