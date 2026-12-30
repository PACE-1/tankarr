"""Releases that follow other conventions than a monthly American comic.

Albums, slow series, unusual sizes and other ways to write an issue number are
taken or asked about, and what the stricter rules kept out stays out.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

import pytest

from tankarr.config import Settings
from tankarr.release_decision import (
    SeriesWanted,
    decide_for_series,
    explain_results,
    issue_number_in_name,
)
from tankarr.wanted_recovery import pick_chapter_release
from tests.test_acquisition_defects import Indexers
from tests.test_acquisition_defects import monitor as monitor  # noqa: F401
from tests.test_comic_issue_search import MIB, offer
from tests.test_import_pack_decisions import archive
from tests.test_import_pack_decisions import context as context  # noqa: F401
from tests.test_torrents import _seeded_manager
from tests.test_torrents import release as torrent_release


def judge(title, issue, releases, dates=None, **more):
    """("taken" | "asked" | "refused", reason) for the first of the releases.

    The others are what the same search found. Both paths of the automatic
    search have to agree.
    """

    found = [
        offer(name, size_bytes=int(size * MIB))
        for name, size in (
            item if isinstance(item, tuple) else (item, 60) for item in releases
        )
    ]
    run = {
        "comic": True,
        "year": int(title[-5:-1]),
        "issue_dates": {Decimal(str(key)): day for key, day in (dates or {}).items()},
        **more,
    }
    chosen, _reason = pick_chapter_release(found, title=title, chapter=issue, **run)
    series = SeriesWanted(
        manga_id="m", titles=(title,), chapters=frozenset({issue}), **run
    )
    decision = decide_for_series(found[0], series, clues=series.clues(found))[0]
    assert found[0].get("_review") == decision.review
    if decision.accepted:
        assert chosen is not None
        return "taken", ""
    return "asked" if decision.review else "refused", decision.reasons[0]


ASTERIX = "Asterix (2004)"
ALBUMS = {1: "2004-04-01", 2: "2004-10-01", 3: "2005-06-01", 4: "2006-02-01"}
ONE_DAY = {number: "2004-04-15" for number in range(1, 25)}
MONTHLY = {number: f"2016-{number:02d}-15" for number in range(1, 13)}


@pytest.mark.parametrize(
    ("title", "name", "dates", "others"),
    [
        (ASTERIX, "Asterix v01 - Asterix the Gaul (2004) (Digital)", ALBUMS, ()),
        # A new edition of the whole line, dated on one day.
        (ASTERIX, "Asterix v01 - Asterix the Gaul", ONE_DAY, ()),
        ("Blake & Mortimer (2007)", "Blake & Mortimer v01", {1: "2007", 2: "2009", 3: "2011"}, ()),
        # Without dates the search itself shows a line of books.
        (ASTERIX, "Asterix v01 (2004)", {}, ("Asterix v02 (2004)", "Asterix 001 (2004) HC")),
        # A hardcover of that number.
        (ASTERIX, "Asterix 001 (2004) HC", {}, ()),
        (ASTERIX, "Asterix 001 (2004) (Hardcover)", ALBUMS, ()),
    ],
)  # fmt: skip
def test_an_album_is_asked_about(title, name, dates, others):
    answer, reason = judge(title, "1", [name, *others], dates)
    assert answer == "asked", reason


@pytest.mark.parametrize(
    ("title", "issue", "name", "dates", "others"),
    [
        # The first book of a monthly collects six issues.
        ("Batman (2016)", "1", "Batman v01 - I Am Gotham (2017) (Digital)", MONTHLY, ()),
        ("Batman (2016)", "1", "Batman v01 (2016) (Digital)", {}, ()),
        ("Batman (2016)", "1", "Batman v01 (2016)", {}, ("Batman v02 (2017)", "Batman 005 (2016)")),
        # Another number, another run, a collection, or several albums.
        (ASTERIX, "2", "Asterix v01 (2004)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix v01 (1999)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix (1999) v01", ALBUMS, ()),
        (ASTERIX, "1", "Asterix Omnibus v01 (2011)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix v01-05 (2004)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix v01 TPB (2004)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix 001 (2004) TPB", ALBUMS, ()),
        (ASTERIX, "1", "Asterix v01 (2004) (French)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix and Friends v01 (2004)", ALBUMS, ()),
        (ASTERIX, "1", "Asterix 001 (1999) HC", ALBUMS, ()),
        # Issue 1 of the second run is no second album.
        (ASTERIX, "2", "Asterix v2 001 (2004)", ALBUMS, ()),
    ],
)  # fmt: skip
def test_a_collection_is_still_not_an_issue(title, issue, name, dates, others):
    answer, reason = judge(title, issue, [name, *others], dates)
    assert answer == "refused", reason


def test_a_run_of_collections_still_takes_its_books():
    title = "Absolute Batman (2025)"
    name = "Absolute Batman v02 (2025) (Digital)"
    assert judge(title, "2", [(name, 300)], collected=True)[0] == "taken"


@pytest.mark.parametrize(
    ("title", "issue", "name", "date"),
    [
        ("2000 AD (1977)", "2100", "2000 AD prog 2100 (2018) (digital)", "2018-09-26"),
        ("2000 AD (1977)", "2011", "2000 AD Prog 2011 (2016)", "2016-12-07"),
        ("Diabolik (2020)", "5", "Diabolik n.5 (2020)", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik n. 005 (2020)", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik.nr.5.2020.Digital", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik Nr 5 (2020)", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik n°5 (2020)", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik nº 5 (2020)", "2020-05-01"),
        ("Diabolik (2020)", "5", "Diabolik No.5 (2020)", "2020-05-01"),
    ],
)
def test_an_issue_number_is_read_in_every_style(title, issue, name, date):
    assert judge(title, issue, [name], {issue: date}) == ("taken", "")
    # The import reads the same number.
    assert issue_number_in_name([title], None, name) == issue


@pytest.mark.parametrize(
    "name",
    [
        "Diabolik n.5-8 (2020)",
        "Diabolik nr 6 (2020)",
        "Diabolik Nova 5 (2020)",
        "Diabolik Program 5 (2020)",
        "Diabolik n 5 (2020)",
        "Diabolik nr 5 (2010)",
    ],
)
def test_other_words_are_no_number_style(name):
    assert judge("Diabolik (2020)", "5", [name], {5: "2020-05-01"})[0] == "refused"


@pytest.mark.parametrize(
    ("name", "size", "answer"),
    [
        ("Harbor 001 (2015) (digital) (webp)", 2.5, "asked"),
        ("Harbor 001 (2015) (c2c) (raw scan)", 420, "asked"),
        ("Harbor 001 (2015) (c2c)", 390, "taken"),
        ("Harbor 001 (2015) (c2c)", 5, "taken"),
        # Nothing holds an issue in this, and posts of covers say so.
        ("Harbor 001 (2015) (digital)", 0.3, "refused"),
        ("Harbor 001 (2015) (15 covers) (digital)", 2.5, "refused"),
        ("Harbor 001 (2015) (Paul Pope Variant) (digital)", 2.5, "refused"),
        # Another doubt on top of the size.
        ("Harbor 001 (digital)", 2.5, "refused"),
        ("Harbor 001 (2026)", 900, "refused"),
        ("Harbor 002 (2015)", 420, "refused"),
        ("Harbor 001 (2011)", 420, "refused"),
        ("Harbor Omnibus 001 (2015)", 900, "refused"),
        ("Harbor 001 (2015) (Absolute Edition)", 900, "refused"),
    ],
)
def test_an_unusual_size_is_a_question_when_the_rest_fits(name, size, answer):
    assert judge("Harbor (2015)", "1", [(name, size)], {1: "2015-04-01"})[0] == answer


OPTIC_NERVE = "Optic Nerve (1995)"
OPTIC_NERVE_YEARS = {
    1: 1995, 2: 1995, 3: 1996, 4: 1997, 5: 1998, 6: 1999, 7: 2000,
    8: 2001, 9: 2004, 10: 2005, 11: 2007,
}  # fmt: skip


def run_of(title, years):
    return [f"{title} {number:03d} ({year})" for number, year in years.items()]


def test_a_slow_series_is_taken_when_its_earlier_issues_show_the_pace():
    last = "Optic Nerve 012 (2011) (digital)"
    others = run_of("Optic Nerve", OPTIC_NERVE_YEARS)
    assert judge(OPTIC_NERVE, "12", [last, *others]) == ("taken", "")
    # The catalogue can say so as well, up to the issue it does not date yet.
    dates = {number: f"{year}-06-01" for number, year in OPTIC_NERVE_YEARS.items()}
    assert judge(OPTIC_NERVE, "12", [last], dates) == ("taken", "")
    # Nothing shows the pace: a person decides.
    answer, reason = judge(OPTIC_NERVE, "12", [last])
    assert answer == "asked" and "long after" in reason


@pytest.mark.parametrize(
    ("years", "issue", "dated"),
    [
        # A monthly that ended, and number 9 of the relaunch.
        ({n: 2015 for n in range(1, 9)}, 9, 2021),
        ({1: 2015, 2: 2015, 3: 2016, 4: 2016, 5: 2017, 6: 2018}, 7, 2024),
        # Four monthly years, then the relaunch.
        ({n: 2015 + n // 12 for n in range(1, 45)}, 45, 2024),
        # The relaunch is seen to begin again.
        ({1: 2015, 2: 2016, 3: 2017, 4: 2018, 5: 2019, 6: 2022}, 3, 2022),
        # Most of the run is not there, or it does not start with the run.
        ({1: 2015, 9: 2018, 10: 2019, 11: 2020}, 12, 2021),
        ({n: 2015 + n for n in range(4, 9)}, 9, 2024),
    ],
)
def test_a_later_run_is_not_taken_for_a_slow_one(years, issue, dated):
    name = f"Harbor {issue:03d} ({dated})"
    answer, reason = judge(
        "Harbor (2015)", str(issue), [name, *run_of("Harbor", years)]
    )
    assert answer == "asked", reason


def test_a_later_issue_with_a_date_still_bounds_a_slow_run():
    dates = {number: f"{year}-06-01" for number, year in OPTIC_NERVE_YEARS.items()}
    del dates[10]
    name = "Optic Nerve 010 (2009)"
    assert judge(OPTIC_NERVE, "10", [name], dates)[0] == "asked"


@pytest.mark.asyncio
async def test_a_queued_album_remembers_its_issue(monitor):  # noqa: F811
    monitor.database.update_manga("m", {"category_override": "comic"})
    monitor.database.save_issue_listing(
        "m",
        source="comicvine",
        external_id="7",
        issue_count=4,
        dates={str(key): day for key, day in ALBUMS.items()},
    )
    manga = {**monitor.database.get_manga("m"), "title": ASTERIX, "year": 2004}
    monitor.torrents = Indexers(lambda query: [offer("Asterix v01 (2004)")])
    row = {"id": "x", "chapter": "1"}
    assert await monitor._recover_one_chapter(manga, row) == {"grabbed": 0}
    (review,) = monitor.database.list_match_reviews(open_only=False)
    assert review["payload"]["issue"] == "1"


@pytest.mark.asyncio
@pytest.mark.parametrize("way", ["slot", "series", "review"])
async def test_a_confirmed_album_is_downloaded_as_the_issue(tmp_path: Path, way):
    database, _qbit, manager, _job = _seeded_manager(tmp_path, "seed")
    item = {
        **torrent_release(info_hash="c" * 40),
        "id": "album",
        "provider": "prowlarr",
        "title": "Asterix v01 (2004)",
        "volume": "1",
        "chapter": None,
    }
    now = asyncio.get_running_loop().time()
    manager._release_cache[("kamui", "prowlarr", "album")] = (now, item)
    series = SeriesWanted(
        manga_id="kamui",
        titles=(ASTERIX,),
        chapters=frozenset({"1"}),
        comic=True,
        year=2004,
        issue_dates={Decimal(key): day for key, day in ALBUMS.items()},
    )
    slot = {"chapter": "1"} if way == "slot" else {}
    shown = [dict(item)]
    explain_results(shown, series, Settings(), **slot)
    assert not shown[0]["decision"]["accepted"]
    if way == "review":
        payload = {**item, "issue": "1", "download": {"retryable": True}}
        job = await manager.grab_known_release("kamui", payload)
    else:
        manager.remember_decisions("kamui", shown)
        job = await manager.grab_by_hand("kamui", "prowlarr", "album", **slot)
    assert (job["chapter_hint"], job["volume_hint"]) == ("1", None)
    assert database.pending_chapters("kamui") == {"1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("hints", "slot"),
    [
        ({"chapter_hint": "1", "volume_hint": None}, ("1", None)),
        # A book of a series followed in issues stays a book.
        ({"chapter_hint": None, "volume_hint": "1"}, (None, "1")),
    ],
)
async def test_a_confirmed_album_is_imported_as_the_issue(context, hints, slot):  # noqa: F811
    database, _service, importer, content, job, published, _calls = context
    database.update_manga("manga-1", {"category_override": "comic"})
    archive(context, "Example v01.cbz")
    job = {**job, "title": "Example v01 (2004)", **hints}
    await importer.import_torrent_download(job, content, automatic_decision=True)
    (book,) = published
    assert (book["chapter"], book["volume"]) == slot
