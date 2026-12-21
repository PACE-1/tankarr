from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from tankarr.chapter_map import (
    MapEntry,
    edition_entries,
    effective_entries,
)
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.book_boundaries import (
    BookBoundaryFetcher,
    parse_wikipedia_graphic_novel_lists,
    validate_volume_chapter_map,
)
from tankarr.metadata.service import MetadataService
from tankarr.series_form import apply_series_form, map_confidence
from tankarr.series_units import build_series_units


def test_parse_wikipedia_all_chapter_list_formats():
    wikitext = """
== Volumes ==
{{Graphic novel list
| VolumeNumber = 1
| ChapterList =
#{{Nihongo4|"First"|一|Ichi}}
#{{Nihongo4|"Second"|二|Ni}}
| ChapterListCol2 =
{{Numbered list|start=3
|{{Nihongo|"Third"|三|San}}
|{{Nihongo|"Fourth"|四|Yon}}
}}
}}
{{Graphic novel list
| VolumeNumber = 2
| ChapterList =
* 5. "Fifth"
* 6. "Sixth"
* 7. "Seventh"
}}
{{Graphic novel list
| VolumeNumber = 3
| ChapterList =
* Chapters 8–10
}}
{{Graphic novel list
| VolumeNumber = 4
| ChapterList =
<ol start="11"><li>Eleventh</li><li>Twelfth</li></ol>
}}
=== 3-in-1 Edition ===
{{Graphic novel list
| VolumeNumber = 1
| ChapterList = * Chapters 1–25
}}
"""
    parsed = parse_wikipedia_graphic_novel_lists(wikitext)
    assert parsed == {
        1: ["1", "2", "3", "4"],
        2: ["5", "6", "7"],
        3: ["8", "9", "10"],
        4: ["11", "12"],
    }


def test_parse_wikipedia_handles_mission_ranges_and_negative_flashback_volume():
    wikitext = """
{{Graphic novel list
| VolumeNumber = 35
| ChapterList =
* 314. "A"
* 315. "B"
}}
{{Graphic novel list
| VolumeNumber = 36
| ChapterList =
* -108. "Turn Back the Pendulum"
* -107. "Turn Back the Pendulum 2"
}}
{{Graphic novel list
| VolumeNumber = 37
| ChapterList =
* -99. "Turn Back the Pendulum 10"
* 316. "C"
* 317. "D"
}}
"""
    parsed = parse_wikipedia_graphic_novel_lists(wikitext)
    assert parsed == {35: ["314", "315"], 37: ["316", "317"]}

    spy_wikitext = """
{{Graphic novel list
| VolumeNumber = 1
| ChapterList = *Mission: 1–5
}}
{{Graphic novel list
| VolumeNumber = 2
| ChapterList = *Mission: 6–11
}}
"""
    assert parse_wikipedia_graphic_novel_lists(spy_wikitext) == {
        1: ["1", "2", "3", "4", "5"],
        2: ["6", "7", "8", "9", "10", "11"],
    }


def test_validate_volume_chapter_map_gates_and_deduplication():
    # DMCA stub (1 of 74 vols on a completed series) must be rejected
    assert (
        validate_volume_chapter_map(
            {1: ["1", "2", "3", "4", "5"]},
            source="mangadex_aggregate",
            expected_volumes=74,
            completed=True,
        )
        == []
    )
    # Out-of-order volumes rejected
    assert (
        validate_volume_chapter_map(
            {1: ["10", "11"], 2: ["1", "2"]},
            source="wikipedia",
        )
        == []
    )
    # Adjacent boundary duplicate deduplicated cleanly
    entries = validate_volume_chapter_map(
        {
            1: ["1", "2", "3", "4", "5", "6", "7"],
            2: ["7", "8", "9", "10", "11", "12"],
        },
        source="mangadex_aggregate",
        expected_volumes=2,
        completed=True,
    )
    assert [(e.volumes, e.chapters, e.source) for e in entries] == [
        (("1",), ("1", "2", "3", "4", "5", "6", "7"), "mangadex_aggregate"),
        (("2",), ("8", "9", "10", "11", "12"), "mangadex_aggregate"),
    ]
    # Bonus omake chapter (e.g. Bleach Vol 12 ch 0.8 before ch 99..107) must not trip monotonicity
    omake_entries = validate_volume_chapter_map(
        {
            1: ["1", "2", "3"],
            2: ["0.8", "4", "5", "6"],
        },
        source="wikipedia",
        expected_volumes=2,
        completed=True,
    )
    assert len(omake_entries) == 2
    assert omake_entries[1].volumes == ("2",)


def test_authority_precedence_and_bridged_flashback_confidence():
    entries = [
        MapEntry(("1",), ("1", "2"), True, source="mangaupdates"),
        MapEntry(("1",), ("1", "2", "3"), True, source="mangadex_aggregate"),
        MapEntry(("1",), ("1", "2", "3", "4"), True, source="wikipedia"),
        MapEntry(("2",), ("5", "6", "7"), True, source="wikipedia"),
        MapEntry(("2",), ("5", "6", "7", "8"), True, source="operator"),
    ]
    active = edition_entries(entries, None)
    assert all(entry.source != "mangaupdates" for entry in active)
    resolved = {(e.volumes[0], e.source): e.chapters for e in effective_entries(active)}
    assert resolved == {
        ("1", "wikipedia"): ("1", "2", "3", "4"),
        ("2", "operator"): ("5", "6", "7", "8"),
    }

    # Bridged flashback book (Bleach Vol 36 between Vol 35 ending at 315 and Vol 37 starting at 316)
    bridged_books = [
        {
            "volume": "35",
            "expected": True,
            "exact": True,
            "estimated": False,
            "chapter_range": {"first": "306", "last": "315"},
        },
        {
            "volume": "36",
            "expected": True,
            "exact": False,
            "estimated": False,
            "chapter_range": None,
        },
        {
            "volume": "37",
            "expected": True,
            "exact": True,
            "estimated": False,
            "chapter_range": {"first": "316", "last": "322"},
        },
    ]
    conf = map_confidence(bridged_books, [], ["wikipedia"])
    assert conf["level"] == "exact"
    assert conf["unknown_books"] == 0

    # Real unmapped gap (Vol 35 ends at 310, Vol 37 starts at 316) stays partial!
    gapped_books = [
        {**bridged_books[0], "chapter_range": {"first": "306", "last": "310"}},
        bridged_books[1],
        bridged_books[2],
    ]
    conf_gap = map_confidence(gapped_books, [], ["wikipedia"])
    assert conf_gap["level"] == "partial"
    assert conf_gap["unknown_books"] == 1


@pytest.mark.asyncio
async def test_fetcher_wikipedia_transclusions_and_mangadex_fallback(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=tmp_path / "import",
    )

    def wiki_handler(request: httpx.Request) -> httpx.Response:
        params = dict(request.url.params)
        if params.get("list") == "search":
            q = params.get("srsearch", "").lower()
            if "bleach" in q:
                return httpx.Response(
                    200,
                    json={"query": {"search": [{"title": "List of Bleach volumes"}]}},
                )
            return httpx.Response(200, json={"query": {"search": []}})
        title = params.get("titles", "")
        if title == "List of Bleach volumes":
            body = "== Volumes ==\n{{:List of Bleach chapters (1–16)}}"
        elif title == "List of Bleach chapters (1–16)":
            body = (
                "{{Graphic novel list\n| VolumeNumber = 1\n| ChapterList = * Chapters 1–7\n}}\n"
                "{{Graphic novel list\n| VolumeNumber = 2\n| ChapterList = * Chapters 8–16\n}}"
            )
        else:
            return httpx.Response(
                200, json={"query": {"pages": {"-1": {"missing": ""}}}}
            )
        return httpx.Response(
            200,
            json={
                "query": {
                    "pages": {
                        "1": {
                            "title": title,
                            "revisions": [{"slots": {"main": {"*": body}}}],
                        }
                    }
                }
            },
        )

    def md_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/manga":
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "md-uuid-123",
                            "attributes": {"links": {"al": "99999"}},
                        }
                    ]
                },
            )
        if request.url.path == "/manga/md-uuid-123/aggregate":
            return httpx.Response(
                200,
                json={
                    "volumes": {
                        "1": {"chapters": {"1": {}, "2": {}, "3": {}}},
                        "2": {"chapters": {"4": {}, "5": {}, "6": {}}},
                    }
                },
            )
        return httpx.Response(404, json={})

    fetcher = BookBoundaryFetcher(
        settings,
        wikipedia_client=httpx.AsyncClient(transport=httpx.MockTransport(wiki_handler)),
        mangadex_client=httpx.AsyncClient(transport=httpx.MockTransport(md_handler)),
    )
    try:
        src, entries = await fetcher.fetch(
            {
                "title": "BLEACH",
                "content_kind": "manga",
                "status": "completed",
                "volume_count": 2,
            }
        )
        assert src == "wikipedia"
        assert [(e.volumes, e.chapters) for e in entries] == [
            (("1",), ("1", "2", "3", "4", "5", "6", "7")),
            (("2",), ("8", "9", "10", "11", "12", "13", "14", "15", "16")),
        ]

        # Fallback to MangaDex with strict AniList ID match
        src2, entries2 = await fetcher.fetch(
            {
                "title": "Obscure Indie Manga",
                "content_kind": "manga",
                "status": "ongoing",
                "volume_count": 2,
                "external_ids": {"anilist": "99999"},
            }
        )
        assert src2 == "mangadex_aggregate"
        assert [(e.volumes, e.chapters) for e in entries2] == [
            (("1",), ("1", "2", "3")),
            (("2",), ("4", "5", "6")),
        ]

        # Comics are skipped
        assert await fetcher.fetch({"title": "Batman", "content_kind": "comic"}) == (
            None,
            [],
        )
    finally:
        await fetcher.aclose()


@pytest.mark.asyncio
async def test_metadata_refresh_automatically_sets_exact_boundaries(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=tmp_path / "import",
    )
    settings.ensure_directories()
    db = Database(settings.database_path)
    db.initialize()
    manga_id = "bleach-test"
    db.upsert_manga(
        {
            "id": manga_id,
            "provider": "catalogue",
            "external_id": "2410",
            "title": "BLEACH",
            "status": "completed",
            "last_volume": "2",
            "last_chapter": "16",
        },
        "en",
    )
    # Own Vol 1, missing Vol 2
    db.upsert_chapters(
        manga_id,
        [
            {
                "id": "bleach-v1",
                "manga_id": manga_id,
                "provider": "local",
                "external_id": "v1",
                "title": "Volume 1",
                "volume": "1",
                "chapter": None,
                "language": "en",
                "source_url": "",
                "pages": 190,
                "release_unit": "volume",
            }
        ],
    )
    db.mark_chapter_downloaded(
        "bleach-v1", settings.library_dir / "BLEACH" / "BLEACH - v01.cbz"
    )

    class _StubFetcher(BookBoundaryFetcher):
        async def fetch(self, canonical):
            return (
                "wikipedia",
                [
                    MapEntry(
                        ("1",), ("1", "2", "3", "4", "5", "6", "7"), True, "wikipedia"
                    ),
                    MapEntry(
                        ("2",),
                        ("8", "9", "10", "11", "12", "13", "14", "15", "16"),
                        True,
                        "wikipedia",
                    ),
                ],
            )

    service = MetadataService(
        settings,
        db,
        None,
        {},
        [],
        boundary_fetcher=_StubFetcher(settings),
    )
    await service.enrich_series(manga_id, force=True)

    stored = db.chapter_map(manga_id)
    assert len(stored) == 2
    assert stored[0].source == "wikipedia"

    manga = db.get_manga(manga_id)
    meta = (db.get_series_metadata(manga_id) or {}).get("data") or {}
    meta["volume_count"] = 2
    meta["chapter_count"] = 16
    meta["status"] = "completed"
    releases = db.list_chapters(manga_id, "en")
    units = build_series_units(manga, meta, releases, stored)
    units = apply_series_form(
        units,
        manga,
        meta,
        exact_sources=units.get("exact_sources") or [],
    )

    assert units["form"] == "volumes"
    assert units["map_confidence"]["level"] == "exact"
    assert units["map_confidence"]["sources"] == ["wikipedia"]
    assert units["warning"] is None
    book1, book2 = units["books"][0], units["books"][1]
    assert book1["owned"] is True
    assert book1["chapter_range"] == {"first": "1", "last": "7"}
    assert book1["missing_chapter_count"] == 0
    assert book2["owned"] is False
    assert book2["chapter_range"] == {"first": "8", "last": "16"}
    assert book2["missing_chapter_count"] == 9


def test_completed_74_volume_map_with_flashback_volume_reports_exact_missing_chapters():
    entries: list[MapEntry] = []
    ch = 1
    for vol in range(1, 75):
        if vol == 36:
            # Flashback-only volume (-108..-100) bridged between ch 315 and ch 316
            continue
        if vol < 74:
            chs = tuple(str(c) for c in range(ch, ch + 9))
            ch += 9
        else:
            chs = tuple(str(c) for c in range(ch, 687))
        entries.append(MapEntry((str(vol),), chs, True, "wikipedia"))

    manga = {
        "id": "bleach-74",
        "title": "BLEACH",
        "status": "completed",
        "preferred_language": "en",
        "last_volume": "74",
        "last_chapter": "706",
    }
    meta = {
        "volume_count": 74,
        "chapter_count": 706,
        "status": "completed",
        "content_kind": "manga",
    }
    # Own chapters 1..684, missing only chapters 685 & 686 in Vol 74
    releases = [
        {
            "id": f"c{c}",
            "volume": None,
            "chapter": str(c),
            "downloaded": True,
            "language": "en",
            "provider": "adopted",
            "external_id": f"c{c}",
            "library_path": f"BLEACH/c{c:03d}.cbz",
        }
        for c in range(1, 685)
    ]
    units = build_series_units(manga, meta, releases, entries)
    units = apply_series_form(
        units, manga, meta, exact_sources=units.get("exact_sources") or []
    )
    assert units["form"] == "volumes"
    assert units["map_confidence"]["level"] == "exact"
    assert units["map_confidence"]["unknown_books"] == 0
    assert units["warning"] is None
    assert len(units["books"]) == 74
    assert units["unassigned_chapters"] == []
    assert units["books"][73]["missing_chapter_count"] == 2
