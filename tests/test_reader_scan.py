"""Automatic chapter indexing of books whose file cannot be read."""

from __future__ import annotations

import asyncio
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from tankarr import reader_scan
from tankarr.reader_index import indexes


def _comic(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for index in range(1, 5):
            archive.writestr(f"{index:04d}.png", b"page")
        archive.writestr(
            "ComicInfo.xml",
            '<ComicInfo><Pages><Page Image="0" Bookmark="Chapter 1"/>'
            '<Page Image="2" Bookmark="Chapter 2"/></Pages></ComicInfo>',
        )


async def _index(monkeypatch, tmp_path: Path, row: dict, *passes) -> dict:
    """Run one indexer pass after each step; steps change the files."""

    settings = SimpleNamespace(
        data_dir=tmp_path, library_dir=tmp_path / "library", reader_auto_index=True
    )
    steps = iter(passes)

    async def sleep(seconds):
        if seconds != 30:
            return
        step = next(steps, None)
        if step is None:
            raise asyncio.CancelledError
        step()

    monkeypatch.setattr(reader_scan, "UNAVAILABLE_RETRY_SECONDS", 0, raising=False)
    monkeypatch.setattr(reader_scan, "inventory", lambda _database: [dict(row)])
    monkeypatch.setattr(reader_scan.asyncio, "sleep", sleep)
    initialization = asyncio.get_running_loop().create_future()
    initialization.set_result(None)
    database = SimpleNamespace(get_chapter=lambda _identifier: dict(row))
    with pytest.raises(asyncio.CancelledError):
        await reader_scan.run_indexer(settings, database, initialization)
    return indexes(tmp_path)


def _row(path: Path) -> dict:
    return {
        "id": "book",
        "manga_id": "series",
        "provider": "local",
        "language": "en",
        "library_path": str(path),
        "library_sha256": "a" * 64,
        "release_unit": "volume",
        "downloaded": 1,
        "pages": 4,
        "assembled_from": None,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "read error"])
async def test_a_dropped_mount_does_not_mark_a_book_for_review(
    monkeypatch, tmp_path: Path, failure: str
):
    book = tmp_path / "library" / "Saga" / "Saga v01.cbz"
    seen = []
    opened = reader_scan.zipfile.ZipFile

    def drop():
        if failure == "read error":
            _comic(book)

            def fail(*_args, **_kwargs):
                raise OSError(5, "Input/output error")

            monkeypatch.setattr(reader_scan.zipfile, "ZipFile", fail)

    def restore():
        seen.append(indexes(tmp_path))
        monkeypatch.setattr(reader_scan.zipfile, "ZipFile", opened)
        _comic(book)

    result = await _index(monkeypatch, tmp_path, _row(book), drop, restore)

    assert seen == [{}]
    assert result["a" * 64]["sections"] == [["1", 0], ["2", 2]]


@pytest.mark.asyncio
async def test_a_damaged_book_is_still_marked_for_review(monkeypatch, tmp_path: Path):
    book = tmp_path / "library" / "Saga v01.cbz"
    book.parent.mkdir()
    book.write_bytes(b"not a comic")

    result = await _index(monkeypatch, tmp_path, _row(book), lambda: None)

    assert result["a" * 64]["source"] == "review"
