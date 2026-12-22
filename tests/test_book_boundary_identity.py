"""A scraped book map must belong to this work, be complete, and be replaceable."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tankarr.chapter_map import MapEntry
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.base import assess_series_match
from tankarr.metadata.book_boundaries import (
    BOUNDARY_POLICY_VERSION,
    ERROR,
    FOUND,
    HINT,
    NONE,
    BookBoundaryFetcher,
    page_identity,
    parse_wikipedia_graphic_novel_lists,
    select_series_section,
    validate_volume_chapter_map,
)
from tankarr.metadata.service import MetadataService
from tankarr.monitor import ReleaseMonitor
from tests.test_deletion import (
    _pages_cbz,
    add_downloaded_chapter,
    chapter,
    make_service,
    manga,
)

VIZ_LINK = {
    "name": "VIZ",
    "url": "https://www.viz.com/vizmanga/chapters/example",
    "language": "en",
}


def _book(volume: int, first: int, last: int) -> str:
    return (
        f"{{{{Graphic novel list\n| VolumeNumber = {volume}\n"
        f"| ChapterList = * Chapters {first}–{last}\n}}}}\n"
    )


PARENT = _book(1, 1, 9) + _book(2, 10, 19) + _book(3, 20, 29)
SEQUEL = _book(1, 1, 6) + _book(2, 7, 13)


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=tmp_path / "import",
    )


def _fetcher(tmp_path: Path, pages=None, *, wiki_status=200, viz=None, aggregate=None):
    pages = pages or {}

    def wiki(request: httpx.Request) -> httpx.Response:
        if wiki_status != 200:
            return httpx.Response(wiki_status)
        params = dict(request.url.params)
        if params.get("list") == "search":
            hits = [{"title": title} for title in pages]
            return httpx.Response(200, json={"query": {"search": hits}})
        title = params["titles"]
        body = pages.get(title)
        page = (
            {"title": title, "revisions": [{"slots": {"main": {"*": body}}}]}
            if body
            else {"missing": ""}
        )
        return httpx.Response(200, json={"query": {"pages": {"1": page}}})

    def mangadex(_request: httpx.Request) -> httpx.Response:
        if aggregate is None:
            return httpx.Response(404)
        volumes = {
            str(volume): {"chapters": {str(number): {} for number in numbers}}
            for volume, numbers in aggregate.items()
        }
        return httpx.Response(200, json={"volumes": volumes})

    def viz_page(_request: httpx.Request) -> httpx.Response:
        blocks = "".join(
            f'<div class="o_chapter-vol-container"><a>Vol. {volume}</a>'
            + "".join(f"<div>Ch. {number}</div>" for number in numbers)
            + "</div>"
            for volume, numbers in (viz or {}).items()
        )
        return httpx.Response(200, text=f'<div id="chpt_rows">{blocks}</div>')

    def client(handler):
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    return BookBoundaryFetcher(
        _settings(tmp_path),
        wikipedia_client=client(wiki),
        mangadex_client=client(mangadex),
        viz_client=client(viz_page),
        viz_min_interval=0.0,
    )


def _books(entries) -> dict[str, tuple[str, str]]:
    return {e.volumes[0]: (e.chapters[0], e.chapters[-1]) for e in entries}


@pytest.mark.parametrize(
    ("title", "identity"),
    [
        ("List of Bleach chapters (1–186)", "bleach"),
        ("List of One Piece chapters (1016–current)", "one piece"),
        ("List of Naruto chapters (Part II, volumes 28–48)", "naruto"),
        ("Lists of One Piece manga volumes", "one piece"),
        ("Bleach (manga)", "bleach"),
        ("''Tokyo Ghoul:re''", "tokyo ghoul re"),
        ("Bleach (TV series)", "bleach tv series"),
        ("List of Bleach characters", "bleach characters"),
    ],
)
def test_page_identity_keeps_only_the_name_of_the_work(title, identity):
    assert page_identity(title) == identity


def test_two_series_on_one_page_are_never_merged():
    page = f"== ''Tokyo Ghoul'' ==\n{PARENT}\n== ''Tokyo Ghoul:re'' ==\n{SEQUEL}"

    def volumes(name, **options):
        return parse_wikipedia_graphic_novel_lists(
            select_series_section(page, {name}, **options)
        )

    assert len(volumes("tokyo ghoul")) == 3
    assert volumes("tokyo ghoul re", require_section=True)[2][0] == "7"
    # Neither section carries this name and the numbers repeat: no guess.
    assert volumes("something else") == {}


@pytest.mark.asyncio
async def test_a_sequel_never_takes_its_parents_list(tmp_path: Path):
    canonical = {
        "title": "Tokyo Ghoul:re",
        # Catalogues do list the parent's name as an alias of the sequel.
        "alternate_titles": ["Tokyo Ghoul"],
        "status": "ongoing",
    }
    parent_only = _fetcher(
        tmp_path,
        {
            "List of Tokyo Ghoul chapters": f"== Volumes ==\n{PARENT}",
            "Tokyo Ghoul": "'''''Tokyo Ghoul''''' is a manga.",
        },
    )
    assert await parent_only.fetch(canonical) == (None, [])

    shared_page = _fetcher(
        tmp_path,
        {
            "List of Tokyo Ghoul chapters": (
                f"== ''Tokyo Ghoul'' ==\n{PARENT}\n== ''Tokyo Ghoul:re'' ==\n{SEQUEL}"
            )
        },
    )
    source, entries = await shared_page.fetch(canonical)
    assert source == "wikipedia"
    assert _books(entries) == {"1": ("1", "6"), "2": ("7", "13")}


@pytest.mark.asyncio
async def test_a_short_article_name_counts_when_the_article_opens_with_the_full_title(
    tmp_path: Path,
):
    fetcher = _fetcher(
        tmp_path,
        {
            "Frieren": (
                "'''''Frieren: Beyond Journey's End''''' is a manga.\n"
                "{{Main|List of Frieren chapters}}"
            ),
            "List of Frieren chapters": f"== Volumes ==\n{SEQUEL}",
        },
    )
    source, entries = await fetcher.fetch(
        {"title": "Frieren: Beyond Journey’s End", "status": "ongoing"}
    )
    assert source == "wikipedia"
    assert _books(entries) == {"1": ("1", "6"), "2": ("7", "13")}


def test_a_map_with_missing_chapters_is_a_hint():
    def exact(volumes):
        entries = validate_volume_chapter_map(volumes, source="mangadex_aggregate")
        assert len(entries) == len(volumes)
        return all(entry.exact for entry in entries)

    assert exact({1: ["1", "2"], 2: ["3", "4"]})
    assert not exact({1: ["1", "2"], 2: ["4", "5"]})
    assert not exact({1: ["1", "3"], 2: ["4", "5"]})
    assert not exact({1: ["5", "6"], 2: ["7", "8"]})
    # Works numbered in parts, and books of extras, miss nothing.
    assert exact({1: ["0.1", "1.1", "1.2"], 2: ["1.3", "2.1", "3.1"]})


@pytest.mark.asyncio
async def test_the_publisher_and_the_total_outrank_a_scraped_page(tmp_path: Path):
    pages = {"List of Example chapters": SEQUEL}
    canonical = {"title": "Example", "official_links": [VIZ_LINK]}

    conflicting = _fetcher(tmp_path, pages, viz={1: range(1, 6), 2: range(6, 14)})
    report = await conflicting.fetch_report(canonical)
    assert report.source == "viz"
    assert _books(report.entries) == {"1": ("1", "5"), "2": ("6", "13")}
    assert report.outcomes["wikipedia"] == HINT

    agreeing = _fetcher(tmp_path, pages, viz={1: range(1, 7), 2: range(7, 14)})
    report = await agreeing.fetch_report(canonical)
    assert report.source == "wikipedia"
    assert report.outcomes["wikipedia"] == report.outcomes["viz"] == FOUND

    too_short = await _fetcher(tmp_path, pages).fetch_report(
        {
            "title": "Example",
            "status": "completed",
            "volume_count": 2,
            "chapter_count": 60,
        }
    )
    assert too_short.outcomes["wikipedia"] == HINT
    assert not any(entry.exact for entry in too_short.entries)


@pytest.mark.asyncio
@pytest.mark.parametrize("last", [16, 40])
async def test_the_publishers_newest_book_may_hold_chapters_of_later_books(
    tmp_path: Path, last: int
):
    """VIZ keeps chapters without an English book under its newest one."""
    pages = {"List of Example chapters": SEQUEL + _book(3, 14, 20) + _book(4, 21, 40)}
    canonical = {"title": "Example", "official_links": [VIZ_LINK]}
    viz = {1: range(1, 7), 2: range(7, 14), 3: range(14, last + 1)}

    report = await _fetcher(tmp_path, pages, viz=viz).fetch_report(canonical)
    assert report.source == "wikipedia"
    assert _books(report.entries)["3"] == ("14", "20")

    alone = await _fetcher(tmp_path, viz=viz).fetch_report(canonical)
    assert alone.source == "viz"
    # A catch-all book is left out instead of claiming every later chapter.
    assert _books(alone.entries).get("3") == (("14", "16") if last == 16 else None)
    assert alone.tracker and alone.tracker["volume_count"] == 3


@pytest.mark.asyncio
async def test_a_failing_source_costs_nobody_elses_answer(tmp_path: Path):
    fetcher = _fetcher(tmp_path, wiki_status=503, viz={1: range(1, 6), 2: range(6, 14)})
    report = await fetcher.fetch_report(
        {"title": "Example", "official_links": [VIZ_LINK]}
    )
    assert report.source == "viz"
    assert report.tracker and report.tracker["volume_count"] == 2
    assert report.outcomes["wikipedia"] == ERROR
    assert report.failed

    silent = await _fetcher(tmp_path).fetch_report({"title": "Example"})
    assert silent.outcomes["wikipedia"] == NONE and not silent.failed


def _stored_map(tmp_path: Path, source: str):
    settings = _settings(tmp_path)
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga(manga(), "en", "none")
    wrong = [MapEntry(("1",), ("1", "2"), True), MapEntry(("2",), ("3", "4"), True)]
    database.replace_chapter_map("manga-1", source, wrong)
    database.replace_chapter_map(
        "manga-1", "operator", [MapEntry(("9",), ("90",), True, "operator")]
    )
    return settings, database


async def _refresh(settings, database, fetcher):
    service = MetadataService(
        settings, database, None, {}, [], boundary_fetcher=fetcher
    )
    data = {"title": "Example", "status": "completed"}
    await service._refresh_chapter_map("manga-1", [], canonical=data)
    stored: dict[str, dict] = {}
    for entry in database.chapter_map("manga-1", raw=True):
        stored.setdefault(entry.source, {})[entry.volumes[0]] = (
            entry.chapters[0],
            entry.chapters[-1],
        )
    assert stored.pop("operator") == {"9": ("90", "90")}
    return data["boundary_map"], stored


@pytest.mark.asyncio
async def test_an_old_automatic_map_is_rebuilt_even_for_a_completed_work(
    tmp_path: Path,
):
    settings, database = _stored_map(tmp_path, "mangadex_aggregate")
    fetcher = _fetcher(tmp_path, {"List of Example chapters": SEQUEL})
    record, stored = await _refresh(settings, database, fetcher)

    assert stored == {"wikipedia": {"1": ("1", "6"), "2": ("7", "13")}}
    assert record["policy"] == BOUNDARY_POLICY_VERSION
    assert record["outcomes"]["wikipedia"] == FOUND


@pytest.mark.asyncio
async def test_a_wrong_map_is_removed_but_an_outage_removes_nothing(tmp_path: Path):
    settings, database = _stored_map(tmp_path, "wikipedia")
    record, stored = await _refresh(
        settings, database, _fetcher(tmp_path, wiki_status=503)
    )
    assert set(stored) == {"wikipedia"}
    assert record["policy"] is None  # asked again at the next refresh

    record, stored = await _refresh(settings, database, _fetcher(tmp_path))
    assert stored == {}
    assert record["policy"] == BOUNDARY_POLICY_VERSION


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["wikipedia", "viz", "mangadex_aggregate"])
async def test_an_unconfirmed_map_removes_only_files_whose_pages_are_in_the_book(
    tmp_path: Path, source: str
):
    database, service, _komga = make_service(tmp_path)
    library = tmp_path / "library"
    database.upsert_manga(manga(), "en", "none")
    database.upsert_chapters(
        "manga-1", [{**chapter("vol-1", "1"), "provider": "mangapill", "volume": None}]
    )
    database.reclassify_provider_releases_as_volumes("manga-1", "mangapill")
    book = library / "Example (Unknown Author)" / "Example - v001 [en].cbz"
    _pages_cbz(book, list(range(1, 31)))
    database.mark_chapter_downloaded("vol-1", book)
    paths = {}
    for number in ("1", "2"):
        row = {**chapter(f"c{number}", number), "volume": None}
        paths[number], _ = add_downloaded_chapter(database, library, manga(), row)
    _pages_cbz(paths["1"], list(range(5, 13)))
    paths["2"].write_bytes(b"unreadable")
    database.replace_chapter_map(
        "manga-1", source, [MapEntry(("1",), ("1", "2"), True, source)]
    )
    assert len(service.duplicate_chapter_files("manga-1")) == 2

    monitor = SimpleNamespace(
        settings=Settings(data_dir=tmp_path / "data", library_dir=library),
        database=database,
        service=service,
    )
    outcome = await ReleaseMonitor.retire_duplicate_chapter_files(monitor)

    assert outcome["deleted"] == 1
    assert not paths["1"].exists()
    assert paths["2"].exists()


def test_a_parent_title_by_the_same_creator_goes_to_review():
    match = assess_series_match(
        {"title": "Tokyo Ghoul:re", "authors": ["Sui Ishida"], "year": 2014},
        {"title": "Tokyo Ghoul", "authors": ["Sui Ishida"], "year": 2014},
    )
    assert match.title_relation == "primary_subtitle_expands_candidate"
    assert 0.5 <= match.confidence < 0.86
