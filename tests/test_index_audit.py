"""The chapter-index audit: only real gaps, in the series being indexed."""

from __future__ import annotations

import json
from pathlib import Path

from tankarr.database import Database
from tankarr.index_audit import index_findings


def book(database: Database, manga_id: str, volume: str, language: str = "en"):
    release_id = f"{manga_id}-{volume}-{language}"
    database.upsert_chapters(
        manga_id,
        [
            {
                "id": release_id,
                "manga_id": manga_id,
                "volume": volume,
                "chapter": None,
                "title": "",
                "language": language,
                "provider": "local",
                "groups": [],
                "source_url": "",
                "release_unit": "volume",
            }
        ],
    )
    digest = f"{abs(hash(release_id)):064d}"[-64:]
    with database.connect() as connection:
        connection.execute(
            "UPDATE chapter_release SET downloaded=1, library_path=?, "
            "library_sha256=?, release_unit='volume' WHERE id=?",
            (f"/library/{release_id}.cbz", digest, release_id),
        )
    return release_id, digest


def series(database: Database, manga_id: str, **changes) -> None:
    database.upsert_manga(
        {"id": manga_id, "provider": "local", "title": manga_id}, "en", "all"
    )
    if changes:
        database.update_manga(manga_id, changes)


def test_only_gaps_in_series_being_indexed_and_in_their_language(tmp_path: Path):
    database = Database(tmp_path / "tankarr.db")
    database.initialize()
    series(database, "indexed")
    series(database, "untouched")
    series(database, "comic", category_override="comic")
    first, digest = book(database, "indexed", "1")
    book(database, "indexed", "2")
    book(database, "indexed", "3")
    book(database, "indexed", "3", "it")  # a translated copy of book 3
    book(database, "untouched", "1")
    comic, comic_digest = book(database, "comic", "1")
    book(database, "comic", "2")
    (tmp_path / "reader-index.json").write_text(
        json.dumps(
            {
                digest: {"release_id": first, "source": "excluded"},
                comic_digest: {"release_id": comic, "source": "excluded"},
            }
        )
    )
    findings = index_findings(database)
    assert list(findings) == ["indexed"]
    assert findings["indexed"][0]["book_numbers"] == ["2", "3"]
