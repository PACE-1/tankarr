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


def test_parse_viz_chapters_html_mujina_decimal_volumes_and_uncollected():
    from tankarr.metadata.book_boundaries import parse_viz_chapters_html

    html = """
    <section>
      <div id="chpt_rows">
        <div class="o_sortable"><a id="ch-910" name="9.1" class="o_chapter-container">Ch. 9.1</a></div>
        <div class="o_sortable"><a id="ch-840" name="8.4" class="o_chapter-container">Ch. 8.4</a></div>
        <div class="o_sortable"><a id="ch-720" name="7.2" class="o_chapter-container">Ch. 7.2</a></div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 4">Buy</a>
          <div>Ch. 7.1</div><div>Ch. 6.1</div><div>Ch. 5.6</div><div>Ch. 5.5</div><div>Ch. 5.4</div><div>Ch. 5.3</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 3">Buy</a>
          <div>Ch. 5.2</div><div>Ch. 5.1</div><div>Ch. 4.2</div><div>Ch. 4.1</div><div>Ch. 3.4</div><div>Ch. 3.3</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 2">Buy</a>
          <div>Ch. 3.2</div><div>Ch. 3.1</div><div>Ch. 2.1</div><div>Ch. 1.7</div><div>Ch. 1.6</div><div>Ch. 1.5</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 1">Buy</a>
          <div>Ch. 1.4</div><div>Ch. 1.3</div><div>Ch. 1.2</div><div>Ch. 1.1</div><div>Ch. 0.2</div><div>Ch. 0.1</div>
        </div>
      </div>
    </section>
    """
    parsed = parse_viz_chapters_html(html)
    assert parsed["volume_count"] == 4
    assert parsed["latest_chapter"] == "9.1"
    assert parsed["uncollected_chapters"] == ["7.2", "8.4", "9.1"]
    assert parsed["volumes"][1] == ["0.1", "0.2", "1.1", "1.2", "1.3", "1.4"]
    assert parsed["volumes"][4] == ["5.3", "5.4", "5.5", "5.6", "6.1", "7.1"]


@pytest.mark.asyncio
async def test_book_boundary_fetcher_viz_fallback_and_metadata_tracking(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=tmp_path / "import",
    )
    settings.ensure_directories()
    db = Database(settings.database_path)
    db.initialize()
    manga_id = "mujina-test"
    db.upsert_manga(
        {
            "id": manga_id,
            "provider": "catalogue",
            "external_id": "mujina-1",
            "title": "Mujina into the Deep",
            "status": "hiatus",
            "last_volume": "6",
        },
        "en",
    )

    viz_html = """
    <section>
      <div id="chpt_rows">
        <div class="o_sortable"><a id="ch-910" name="9.1" class="o_chapter-container">Ch. 9.1</a></div>
        <div class="o_sortable"><a id="ch-840" name="8.4" class="o_chapter-container">Ch. 8.4</a></div>
        <div class="o_sortable"><a id="ch-720" name="7.2" class="o_chapter-container">Ch. 7.2</a></div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 4">Buy</a>
          <div>Ch. 7.1</div><div>Ch. 6.1</div><div>Ch. 5.6</div><div>Ch. 5.5</div><div>Ch. 5.4</div><div>Ch. 5.3</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 3">Buy</a>
          <div>Ch. 5.2</div><div>Ch. 5.1</div><div>Ch. 4.2</div><div>Ch. 4.1</div><div>Ch. 3.4</div><div>Ch. 3.3</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 2">Buy</a>
          <div>Ch. 3.2</div><div>Ch. 3.1</div><div>Ch. 2.1</div><div>Ch. 1.7</div><div>Ch. 1.6</div><div>Ch. 1.5</div>
        </div>
        <div class="flex o_chapter-vol-container">
          <a aria-label="Buy Mujina into the Deep, Vol. 1">Buy</a>
          <div>Ch. 1.4</div><div>Ch. 1.3</div><div>Ch. 1.2</div><div>Ch. 1.1</div><div>Ch. 0.2</div><div>Ch. 0.1</div>
        </div>
      </div>
    </section>
    """

    wiki_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"query": {"search": []}})
    )
    md_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, json={"data": []})
    )
    viz_transport = httpx.MockTransport(
        lambda request: httpx.Response(200, text=viz_html)
    )

    class _StubSource:
        name = "mangabaka"
        label = "MangaBaka"

        async def lookup(self, *_args, **_kwargs):
            return {
                "source": "mangabaka",
                "title": "Mujina into the Deep",
                "status": "hiatus",
                "volume_count": 6,
                "latest_release_chapter": 36,
                "official_links": [
                    {
                        "name": "VIZ",
                        "url": "https://www.viz.com/vizmanga/chapters/mujina-into-the-deep",
                        "language": "en",
                        "type": "publisher",
                    }
                ],
            }

    async with (
        httpx.AsyncClient(transport=wiki_transport) as wiki_client,
        httpx.AsyncClient(transport=md_transport) as md_client,
        httpx.AsyncClient(transport=viz_transport) as viz_client,
    ):
        fetcher = BookBoundaryFetcher(
            settings,
            wikipedia_client=wiki_client,
            mangadex_client=md_client,
            viz_client=viz_client,
            viz_min_interval=0.0,
        )
        source, entries, tracker = await fetcher.fetch_with_tracker(
            {
                "title": "Mujina into the Deep",
                "status": "hiatus",
                "volume_count": 6,
                "official_links": [
                    {
                        "name": "VIZ",
                        "url": "https://www.viz.com/vizmanga/chapters/mujina-into-the-deep",
                        "language": "en",
                    }
                ],
            }
        )
        assert source == "viz"
        assert len(entries) == 4
        assert entries[0].chapters == ("0.1", "0.2", "1.1", "1.2", "1.3", "1.4")
        assert entries[3].chapters == ("5.3", "5.4", "5.5", "5.6", "6.1", "7.1")
        assert tracker is not None
        assert tracker["volume_count"] == 4
        assert tracker["latest_chapter"] == "9.1"
        assert tracker["uncollected_chapters"] == ["7.2", "8.4", "9.1"]


def test_mujina_decimal_chapters_and_catalogue_books_stay_exact():
    from tankarr.series_form import apply_series_form
    from tankarr.series_units import build_series_units

    manga = {
        "id": "mujina",
        "title": "Mujina into the Deep",
        "status": "hiatus",
        "preferred_language": "en",
        "monitor_mode": "all",
    }
    metadata = {
        "status": "hiatus",
        "volume_count": 6,
        "latest_release_chapter": 36,
        "english_volume_count": 4,
        "official_latest_chapter": "9.1",
        "official_uncollected_chapters": [
            "7.2",
            "7.3",
            "7.4",
            "7.5",
            "7.6",
            "8.1",
            "8.2",
            "8.3",
            "8.4",
            "8.5",
            "8.6",
            "9.1",
        ],
    }
    viz_map = [
        MapEntry(("1",), ("0.1", "0.2", "1.1", "1.2", "1.3", "1.4"), True, "viz"),
        MapEntry(("2",), ("1.5", "1.6", "1.7", "2.1", "3.1", "3.2"), True, "viz"),
        MapEntry(("3",), ("3.3", "3.4", "4.1", "4.2", "5.1", "5.2"), True, "viz"),
        MapEntry(("4",), ("5.3", "5.4", "5.5", "5.6", "6.1", "7.1"), True, "viz"),
    ]
    releases = [
        *[
            {
                "id": f"vol-{v}",
                "volume": str(v),
                "chapter": None,
                "release_unit": "volume",
                "provider": "adopted",
                "language": "en",
                "title": f"Vol. {v}",
                "downloaded": True,
                "monitored": True,
                "pages": 192,
                "library_path": f"/library/Mujina v0{v}.cbz",
            }
            for v in (1, 2, 3)
        ],
        *[
            {
                "id": f"ch-{ch}",
                "volume": None,
                "chapter": ch,
                "release_unit": "chapter",
                "provider": "adopted",
                "language": "en",
                "title": f"Ch. {ch}",
                "downloaded": True,
                "monitored": True,
                "pages": 24,
                "library_path": f"/library/Mujina c{ch}.cbz",
            }
            for ch in (
                "5.3",
                "5.4",
                "5.5",
                "5.6",
                "6.1",
                "7.1",
                "7.2",
                "7.3",
                "7.4",
                "7.5",
                "7.6",
                "8.1",
                "8.2",
                "8.3",
            )
        ],
    ]
    units = build_series_units(manga, metadata, releases, viz_map)
    rendered = apply_series_form(
        units, manga, metadata, exact_sources=units.get("exact_sources")
    )

    assert rendered["form"] == "volumes"
    assert rendered["map_confidence"]["level"] == "exact"
    assert rendered["english_volume_count"] == 4
    assert rendered["official_latest_chapter"] == "9.1"

    books_by_vol = {b["volume"]: b for b in rendered["books"]}
    assert set(books_by_vol) == {"1", "2", "3", "4", "5", "6"}
    assert books_by_vol["4"]["exact"] is True
    assert books_by_vol["4"]["covered_by_chapters"] is True
    assert books_by_vol["4"]["can_assemble"] is True
    assert books_by_vol["5"]["catalogue_only"] is True
    assert books_by_vol["5"]["estimated"] is False
    assert books_by_vol["6"]["catalogue_only"] is True

    unassigned = {s["chapter"]: s for s in rendered["unassigned_chapters"]}
    assert "7.2" in unassigned and unassigned["7.2"]["downloaded"] is True
    assert "8.3" in unassigned and unassigned["8.3"]["downloaded"] is True
    # Published by VIZ and in no file: missing chapters, not suggestions.
    for label in ("8.4", "8.5", "8.6", "9.1"):
        assert unassigned[label]["evidence"] == "official_tracker"
        assert unassigned[label]["missing"] is True
        assert not unassigned[label].get("catalogue_only")
    assert unassigned["9.1"]["searchable"] is True

    # VIZ's English chapters are not rows of an Italian shelf.
    italian = build_series_units(
        {**manga, "preferred_language": "it"}, metadata, releases, viz_map
    )
    labels = {s["chapter"] for s in italian["unassigned_chapters"]}
    assert not labels & {"8.4", "8.5", "8.6", "9.1"}


def test_one_piece_ongoing_tracks_chapters_beyond_exact_map_up_to_1202():
    from tankarr.series_form import apply_series_form
    from tankarr.series_units import build_series_units

    manga = {
        "id": "one-piece",
        "title": "ONE PIECE",
        "status": "ongoing",
        "preferred_language": "en",
        "monitor_mode": "all",
    }
    metadata = {
        "status": "ongoing",
        "volume_count": 116,
        "latest_release_chapter": 1202,
        "english_volume_count": 113,
        "official_latest_chapter": "1202",
        "official_uncollected_chapters": [str(n) for n in range(1156, 1203)],
    }
    wiki_map = [
        MapEntry(("113",), tuple(str(n) for n in range(1145, 1156)), True, "wikipedia"),
        MapEntry(("116",), tuple(str(n) for n in range(1180, 1191)), True, "wikipedia"),
    ]
    releases = [
        {
            "id": f"ch-{n}",
            "volume": None,
            "chapter": str(n),
            "release_unit": "chapter",
            "provider": "adopted",
            "language": "en",
            "title": f"Ch. {n}",
            "downloaded": True,
            "monitored": True,
            "pages": 19,
            "library_path": f"/library/OP c{n}.cbz",
        }
        for n in range(1191, 1197)
    ]
    units = build_series_units(manga, metadata, releases, wiki_map)
    rendered = apply_series_form(
        units, manga, metadata, exact_sources=units.get("exact_sources")
    )

    assert rendered["form"] == "chapters"
    assert rendered["english_volume_count"] == 113
    assert rendered["official_latest_chapter"] == "1202"
    unassigned = {s["chapter"]: s for s in rendered["unassigned_chapters"]}
    for missing_ch in ("1197", "1198", "1199", "1200", "1201", "1202"):
        assert missing_ch in unassigned
        assert unassigned[missing_ch]["missing"] is True
        assert not unassigned[missing_ch].get("catalogue_only")
        assert unassigned[missing_ch]["searchable"] is True
