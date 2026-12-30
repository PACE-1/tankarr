from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import pytest

from tankarr.config import Settings
from tankarr.internet_archive import PROVIDER_NAME as DIRECT_PROVIDER
from tankarr.metadata.comicvine import ComicVineMetadataSource, normalize_volume
from tankarr.release_decision import (
    SeriesWanted,
    decide_for_series,
    explain_results,
)
from tankarr.release_kind import classify_release, title_matches_release
from tankarr.torrent_utils import (
    build_slot_search_queries,
    release_match_score,
    release_number_hints,
)
from tankarr.wanted_recovery import issue_queries, pick_chapter_release
from tests.test_acquisition_defects import Indexers
from tests.test_acquisition_defects import monitor as monitor  # noqa: F401


def test_release_number_hints_parses_comic_issues_and_annuals():
    assert release_number_hints("Marvel Zombies 003 (2006) (Digital).cbz") == (
        None,
        "3",
    )
    assert release_number_hints("Marvel Zombies #03 (2006)") == (None, "3")
    assert release_number_hints("Batman Issue 12 (2016)") == (None, "12")
    assert release_number_hints("Batman Annual #01 (2017)") == (None, "Annual 1")
    assert release_number_hints("Batman Annual 002 (2018)") == (None, "Annual 2")
    # Preserve existing manga volume/chapter behavior
    assert release_number_hints("Series v01-02 (c2c)") == ("1-2", None)
    assert release_number_hints("Kingdom.Vol.10.2026") == ("10", None)


def test_build_slot_search_queries_formats_comic_issues_annuals_and_tpbs():
    primary, fallbacks = build_slot_search_queries(
        "Marvel Zombies (2005)", chapter="3", is_comic=True
    )
    assert primary == "Marvel Zombies 003"
    assert fallbacks == ["Marvel Zombies 03", "Marvel Zombies #3"]

    primary_ann, fallbacks_ann = build_slot_search_queries(
        "Batman (2016)", chapter="Annual 1", is_comic=True
    )
    assert primary_ann == "Batman Annual 001"
    assert fallbacks_ann == ["Batman Annual 01", "Batman Annual #1"]

    primary_vol, fallbacks_vol = build_slot_search_queries(
        "Batman (2016)", volume="1", is_comic=True
    )
    assert primary_vol == "Batman Vol. 1"
    assert fallbacks_vol == ["Batman TPB 1"]

    # Non-comic queries stay unchanged
    manga_primary, manga_fallbacks = build_slot_search_queries(
        "Chainsaw Man", chapter="12", volume="2", is_comic=False
    )
    assert manga_primary == "Chainsaw Man chapter 12"
    assert manga_fallbacks == ["Chainsaw Man volume 2"]


def test_a_manga_book_is_asked_for_by_every_name_it_may_carry():
    primary, fallbacks = build_slot_search_queries(
        "SPY×FAMILY", volume="1", aliases=["Spy x Family", "Spy Family"]
    )
    assert primary == "SPY x FAMILY v01"
    assert fallbacks == [
        "SPY x FAMILY",
        "SPY x FAMILY Vol 1",
        "SPY x FAMILY volume 1",
        "Spy Family v01",
        "Spy Family",
    ]
    # Not a whole book: asked for as it was written.
    assert build_slot_search_queries("Example", volume="1.5") == (
        "Example volume 1.5",
        [],
    )


def test_the_multiplication_sign_is_an_x_when_names_are_compared():
    for name in ("Spy x Family v01 (2020)", "SPY×FAMILY v01"):
        assert title_matches_release("SPY×FAMILY", name)
        assert title_matches_release("Spy x Family", name)
    assert not title_matches_release("SPY×FAMILY", "Spy v01")


def test_release_match_score_normalizes_zero_padded_comic_issue_numbers():
    assert (
        release_match_score(
            "Marvel Zombies 003", "Marvel Zombies #3 (2006) (Digital).cbz"
        )
        == 100
    )
    assert (
        release_match_score(
            "Batman Annual 001", "Batman Annual #01 (2017) (Webrip).cbz"
        )
        == 100
    )


def test_issue_queries_use_comic_wording():
    assert issue_queries("Batman (2016)", "12") == [
        "Batman 012",
        "Batman #12",
        "Batman",
    ]
    assert issue_queries("Batman Annual (2016)", "1") == [
        "Batman Annual 001",
        "Batman Annual 01",
        "Batman Annual #1",
        "Batman Annual",
    ]


def offer(name: str, **changes) -> dict:
    return {
        "id": name,
        "provider": "prowlarr",
        "protocol": "torrent",
        "title": name,
        "size_bytes": 45_000_000,
        "seeders": 5,
        **changes,
    }


@pytest.mark.parametrize(
    ("title", "issue", "name"),
    [
        ("Batman", "12", "Batman 012 (2016) (Digital) (Group-Name)"),
        ("Batman (2016)", "12", "Batman #12 (2017)"),
        ("Batman", "12", "Batman (2016) 012 (Digital)"),
        ("Batman", "12", "Batman v3 012 (2016) (Digital)"),
        ("Batman", "12", "Batman.012.2017.Digital"),
        ("Batman", "3", "Batman 03 (of 08) (2016) (Digital)"),
        ("Batman", "3", "Batman 003 - The Long Night (2016)"),
        ("Batman", "1.5", "Batman 001.5 (2016)"),
        ("Batman Annual", "1", "Batman Annual 001 (2017)"),
        ("Batman Annual", "4", "Batman Annual #4 (2020)"),
        ("The Flash", "12", "Flash 012 (2017) (Digital)"),
        ("Spider-Man 2099", "1", "Spider-Man 2099 001 (2016)"),
    ],
)
def test_an_issue_or_annual_is_taken(title, issue, name):
    chosen, reason = pick_chapter_release(
        [offer(name)],
        title=title,
        chapter=issue,
        comic=True,
        year=2016,
        publisher=["DC Comics"],
    )
    assert chosen is not None, reason


@pytest.mark.parametrize(
    ("title", "issue", "name"),
    [
        # Another number, or an annual of the same number.
        ("Batman Annual", "1", "Batman 001 (2016)"),
        ("Batman", "12", "Batman 013 (2016)"),
        ("Batman", "1", "Batman Annual 001 (2017)"),
        # Another work.
        ("Batman", "12", "Absolute Batman 012 (2016)"),
        ("Batman", "12", "Batman Beyond 012 (2016)"),
        ("Batman", "12", "Batmans 012 (2016)"),
        ("Spider-Man", "1", "Spider-Man 2099 001 (2016)"),
        ("Spider-Man", "2099", "Spider-Man 2099 001 (2016)"),
        # Another run of the same title.
        ("Batman", "12", "Batman 012 (2012) (Digital)"),
        ("Batman", "12", "Batman (2011) 012 (2016)"),
        # More than one issue.
        ("Batman", "1", "Batman 001-050 (2016)"),
        ("Batman", "50", "Batman 001-050 (2016)"),
        ("Batman", "1", "Batman #1 - #6 (2016)"),
        ("Batman", "1", "Batman v01 (2016) (Digital)"),
        ("Batman", "1", "Batman 001 Omnibus (2016)"),
        # Not in English.
        ("Batman", "12", "Batman 012 (2016) (French)"),
    ],
)
def test_another_book_is_neither_taken_nor_asked_about(title, issue, name):
    release = offer(name)
    chosen, _reason = pick_chapter_release(
        [release],
        title=title,
        chapter=issue,
        comic=True,
        year=2016,
        publisher=["DC Comics"],
    )
    assert chosen is None
    assert "_review" not in release


def test_a_collected_size_is_not_an_issue_and_an_unclear_run_is_a_question():
    omnibus = offer("Batman 001 (2016)", size_bytes=900_000_000)
    assert pick_chapter_release(
        [omnibus], title="Batman", chapter="1", comic=True, year=2016
    )[0] is (None)
    for name, reason in (
        ("Batman 001 (Digital)", "which run"),
        # A later run, or a slow one: only a person can tell.
        ("Batman 001 (2026) (Digital)", "long after"),
    ):
        unclear = offer(name)
        chosen, _ = pick_chapter_release(
            [unclear], title="Batman", chapter="1", comic=True, year=2016
        )
        assert chosen is None
        assert reason in unclear["_review"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("title", "slot", "name", "asked"),
    [
        ("Harbor", "12", "Harbor 012 (2016) (Digital)", "Harbor 012"),
        ("Harbor Annual", "1", "Harbor Annual 001 (2017)", "Harbor Annual 001"),
    ],
)
async def test_the_wanted_ladder_finds_issues_and_annuals(
    monitor,  # noqa: F811
    title,
    slot,
    name,
    asked,
):
    database = monitor.database
    database.update_manga("m", {"category_override": "comic"})
    manga = {**database.get_manga("m"), "title": title, "year": 2016}
    monitor.torrents = Indexers(lambda query: [offer(name)] if query == asked else [])
    hints: list[str] = []
    database.update_torrent_download = lambda _id, chapter_hint: hints.append(
        chapter_hint
    )

    outcome = await monitor._recover_one_chapter(manga, {"id": "x", "chapter": slot})

    assert outcome == {"grabbed": 1}
    assert monitor.torrents.queries == [asked]
    assert monitor.torrents.grabbed == [name]
    assert hints == [slot]
    (attempt,) = database.wanted_attempts("m")[f"chapter:{slot}"]
    assert attempt["outcome"] == "grabbed"


def test_a_search_of_the_whole_series_judges_issues_by_the_same_rules():
    series = SeriesWanted(
        manga_id="m",
        titles=("Batman",),
        chapters=frozenset({"3", "4"}),
        comic=True,
        year=2016,
    )
    # "(of 08)" names look like an unnumbered book to the general rules.
    taken = decide_for_series(offer("Batman 03 (of 08) (2016)"), series)
    assert taken[0].accepted and taken[2] == "3"
    unclear = decide_for_series(offer("Batman 004 (Digital)"), series)
    assert unclear[2] is None and "which run" in unclear[0].reasons[0]
    owned = decide_for_series(offer("Batman 005 (2016)"), series)
    assert not owned[0].accepted


@pytest.mark.parametrize(
    ("issue_count", "issue", "names", "taken"),
    [
        # Five issues from 2020 to 2022: a finished mini-series may be slow.
        (5, "5", ["Harbor 005 (2022)"], "Harbor 005 (2022)"),
        (5, "5", ["Harbor 005 (2023)"], None),
        # Running, or long enough to have been restarted by then.
        (None, "5", ["Harbor 005 (2022)"], None),
        (12, "5", ["Harbor 005 (2022)"], None),
        # The number dated in time is there too: the later one is the next run.
        (5, "5", ["Harbor 005 (2022)", "Harbor 005 (2021)"], "Harbor 005 (2021)"),
        (5, "5", ["Harbor 005 (2022)", "Harbor 005 (2021) (dead)"], None),
    ],
)
def test_a_finished_mini_series_may_be_slow(issue_count, issue, names, taken):
    def offers():
        return [offer(name, seeders=0 if "dead" in name else 9) for name in names]

    chosen, _reason = pick_chapter_release(
        offers(),
        title="Harbor",
        chapter=issue,
        comic=True,
        year=2020,
        issue_count=issue_count,
    )
    assert (chosen and chosen["title"]) == taken
    # A search by hand says the same.
    series = SeriesWanted(
        manga_id="m",
        titles=("Harbor",),
        chapters=frozenset({issue}),
        comic=True,
        year=2020,
        issue_count=issue_count,
    )
    for slot in ({"chapter": issue}, {}):
        shown = offers()
        explain_results(shown, series, Settings(), **slot)
        accepted = [item["title"] for item in shown if item["decision"]["accepted"]]
        assert accepted == ([taken] if taken else [])


def test_only_a_finished_comic_counts_its_issues(monitor):  # noqa: F811
    manga = {
        "category_override": "comic",
        "year": 2020,
        "status_override": "ended",
        "expected_count_override": 5,
        "expected_count_unit_override": "chapter",
    }
    assert monitor._comic_run(manga, None) == (True, 2020, 5)
    books = {**manga, "expected_count_unit_override": "volume"}
    assert monitor._comic_run(books, None) == (True, 2020, None)
    assert monitor._comic_run(books, {"chapter_count": 6}) == (True, 2020, 6)
    running = {**manga, "status_override": "continuing"}
    assert monitor._comic_run(running, None) == (True, 2020, None)


class ArchiveOnly(Indexers):
    """Internet Archive on, Prowlarr off (#239)."""

    direct_available = True
    prowlarr = SimpleNamespace(enabled=False, configured=False)

    def __init__(self, answers=lambda query: []):
        super().__init__(answers)
        self.sources: list[tuple[str, ...] | None] = []

    async def search(self, manga_id: str, query: str, **kwargs) -> dict:
        self.sources.append(kwargs.get("sources"))
        return await super().search(manga_id, query, **kwargs)


@pytest.mark.asyncio
async def test_an_issue_is_asked_of_internet_archive_without_prowlarr(
    monitor,  # noqa: F811
):
    database = monitor.database
    database.update_manga("m", {"category_override": "comic", "year": 1938})
    name = "Orphan Work 082 (1938)"
    monitor.torrents = ArchiveOnly(
        lambda query: [offer(name, provider=DIRECT_PROVIDER)]
    )
    database.update_torrent_download = lambda *_args, **_kwargs: None

    outcome = await monitor.recover_wanted_slots(
        {
            "manga": {"id": "m"},
            "chapters": [{"id": "x", "chapter": "82", "expected": True}],
        },
        {},
    )

    assert outcome == {"grabbed": 1, "searched": 1}
    assert monitor.torrents.grabbed == [name]
    assert DIRECT_PROVIDER in (monitor.torrents.sources[0] or ())


@pytest.mark.asyncio
async def test_a_manga_chapter_still_needs_prowlarr(monitor):  # noqa: F811
    monitor.torrents = ArchiveOnly()

    outcome = await monitor.recover_wanted_slots(
        {
            "manga": {"id": "m"},
            "chapters": [{"id": "x", "chapter": "82", "expected": True}],
        },
        {},
    )

    assert outcome == {"grabbed": 0, "searched": 0}
    assert monitor.torrents.queries == []
    attempts = monitor.database.wanted_attempts("m")["chapter:82"]
    assert any(item["detail"] == "Prowlarr is not configured" for item in attempts)


def test_an_issue_below_ten_is_also_asked_for_with_two_digits():
    # "Infinity 05 (of 6) (2013)" is no result of "Infinity 005" on an indexer.
    assert issue_queries("Infinity (2013)", "5") == [
        "Infinity 005",
        "Infinity 05",
        "Infinity #5",
        "Infinity",
    ]
    assert issue_queries("Doomsday Clock (2017)", "12") == [
        "Doomsday Clock 012",
        "Doomsday Clock #12",
        "Doomsday Clock",
    ]


def issue_choice(title, year, issue, name, dates):
    release = offer(name)
    chosen, _reason = pick_chapter_release(
        [release],
        title=title,
        chapter=issue,
        comic=True,
        year=year,
        issue_dates={Decimal(number): date for number, date in dates.items()},
    )
    series = SeriesWanted(
        manga_id="m",
        titles=(title,),
        chapters=frozenset({issue}),
        comic=True,
        year=year,
        issue_dates={Decimal(number): date for number, date in dates.items()},
    )
    assert decide_for_series(release, series)[0].accepted == (chosen is not None)
    return chosen is not None, release.get("_review") or ""


@pytest.mark.parametrize(
    ("title", "year", "issue", "name", "dates"),
    [
        (
            "Doomsday Clock (2017)",
            2017,
            "9",
            "Doomsday Clock 09 (of 12) (2019) (Webrip)",
            {"9": "2019-03-06"},
        ),
        # Sold in December, dated the next year on the cover.
        (
            "Doomsday Clock (2017)",
            2017,
            "8",
            "Doomsday Clock 08 (of 12) (2019)",
            {"8": "2018-12-05"},
        ),
        (
            "Hawkeye (2012)",
            2012,
            "22",
            "Hawkeye 022 (2015) (Digital)",
            {"22": "2015-07-15"},
        ),
        # A catalogue that knows only the year.
        ("Hawkeye (2012)", 2012, "21", "Hawkeye 021 (2015)", {"21": "2015"}),
    ],
)
def test_a_slow_run_is_taken_at_the_date_the_catalogue_gives(
    title, year, issue, name, dates
):
    assert issue_choice(title, year, issue, name, dates) == (True, "")
    # Without the date it stays a question.
    taken, review = issue_choice(title, year, issue, name, {})
    assert not taken and "long after" in review


@pytest.mark.parametrize(
    ("name", "dates"),
    [
        # The next run of the title: later than this run's own issue.
        ("Harbor 005 (2023)", {"5": "2021-06-02"}),
        ("Harbor 005 (2023)", {"5": "2021-12-29"}),
        # The date of another issue says nothing about this one.
        ("Harbor 005 (2023)", {"6": "2023-01-04"}),
        ("Harbor 005 (2023)", {"5": "unknown"}),
        # Before the run began, whatever the catalogue says.
        ("Harbor 005 (2014)", {"5": "2021-06-02"}),
    ],
)
def test_a_catalogue_date_never_lets_another_run_in(name, dates):
    assert issue_choice("Harbor", 2020, "5", name, dates)[0] is False


HOWARD_2015 = {
    "1": "2015-03-11",
    "2": "2015-04-08",
    "3": "2015-05-13",
    "4": "2015-06-24",
    "5": "2015-08-12",
}
SPIDER_MAN_2014 = {"1": "2014-04-30", "11": "2014-12-10", "12": "2015-01-07"}


@pytest.mark.parametrize(
    ("title", "issue", "name", "dates", "taken"),
    [
        # The next run began within a year of this one (#308).
        *(
            ("Howard the Duck (2015)", number, name, HOWARD_2015, False)
            for number, name in (
                ("1", "Howard The Duck 001 (2016) (Digital) (BlackManta-Empire)"),
                ("3", "Howard The Duck 003 (2016) (digital) (Oroboros-DCP)"),
                ("5", "Howard.The.Duck.005.2016.Digital.BlackManta-Empire"),
            )
        ),
        (
            "The Amazing Spider-Man (2014)",
            "1",
            "The Amazing Spider-Man 001 (2015) (Digital) (Zone-Empire)",
            SPIDER_MAN_2014,
            False,
        ),
        # An issue without a date came out before the one after it.
        (
            "The Amazing Spider-Man (2014)",
            "2",
            "Amazing Spider-Man 002 (2015) (Digital) (Zone-Empire)",
            {"1": "2014-04-30", "3": "2014-06-25"},
            False,
        ),
        # An older run that reached this number while this one was young.
        (
            "X-Men (2013)",
            "25",
            "X-Men 025 (2013) (Digital)",
            {"25": "2015-03-18"},
            False,
        ),
        # What belongs to the run is still taken.
        (
            "Howard the Duck (2015)",
            "4",
            "Howard The Duck 004 (2015) (Digital) (BlackManta-Empire)",
            HOWARD_2015,
            True,
        ),
        (
            "The Amazing Spider-Man (2014)",
            "11",
            "Amazing Spider-Man 011 (2015) (Digital)",
            SPIDER_MAN_2014,
            True,
        ),
        (
            "The Amazing Spider-Man (2014)",
            "12",
            "Amazing Spider-Man 012 (2015) (Digital)",
            SPIDER_MAN_2014,
            True,
        ),
        (
            "Absolute Batman (2024)",
            "1",
            "Absolute Batman 001 (1st Print) (DC 2024) (c2c) (GD-Pmack)",
            {"1": "2024-10-09"},
            True,
        ),
        (
            "Hawkeye (2012)",
            "1",
            "Hawkeye Vol 4 No 1 Oct 2012 SCAN Comic eBook-iNTENSiTY",
            {"1": "2012-08-01"},
            True,
        ),
        # Only the cover date is known: sold in the last weeks of 2014.
        ("Harbor (2014)", "9", "Harbor 009 (2014)", {"9": "2015-01-31"}, True),
        ("Harbor (2014)", "9", "Harbor 009 (2015)", {"9": "2015-01-31"}, True),
    ],
)
def test_the_date_of_the_issue_tells_the_runs_apart(title, issue, name, dates, taken):
    year = int(title[-5:-1])
    chosen, review = issue_choice(title, year, issue, name, dates)
    assert chosen is taken, review
    assert bool(review) is not taken


def judged(series: SeriesWanted, names: list[str]) -> list[str]:
    results = [offer(name) for name in names]
    explain_results(results, series, Settings())
    return [item["title"] for item in results if item["decision"]["accepted"]]


def test_without_dates_the_search_itself_shows_a_restart():
    series = SeriesWanted(
        manga_id="m",
        titles=("Howard the Duck (2015)",),
        chapters=frozenset("12345"),
        comic=True,
        year=2015,
    )
    names = [
        "Howard the Duck 001 (2015) (digital) (Minutemen-PhD)",
        "Howard The Duck 002 (2015) (Digital) (BlackManta-Empire)",
        "Howard The Duck 001 (2016) (Digital) (BlackManta-Empire)",
        "Howard The Duck 005 (2016) (Digital) (BlackManta-Empire)",
    ]
    assert judged(series, names) == names[:2]
    # A run that only goes on into the next year is not restarted.
    names = ["Howard The Duck 002 (2015)", "Howard The Duck 005 (2016)"]
    assert judged(series, names) == names


def test_two_runs_of_one_name_and_year_are_a_question():
    def series(number, date, rival):
        return SeriesWanted(
            manga_id="m",
            titles=("Spider-Gwen (35 issues) (2015)",),
            chapters=frozenset({number}),
            comic=True,
            year=2015,
            issue_dates={Decimal(number): date},
            rival_dates={Decimal(number): (rival,)},
        )

    name = "Spider-Gwen 001 (2015) (Digital) (BlackManta-Empire)"
    release = offer(name)
    decision, _books, chapter = decide_for_series(
        release, series("1", "2015-10-14", "2015-02-25")
    )
    assert chapter is None and "two runs" in decision.review
    # The other run had this number a year earlier: the date settles it.
    name = "Spider-Gwen 005 (2016) (Digital)"
    assert judged(series("5", "2016-02-10", "2015-06-10"), [name]) == [name]


@pytest.mark.asyncio
async def test_the_catalogue_names_the_other_run_of_the_year(monkeypatch):
    def run(number, name, year, publisher="Marvel", issue="Most Wanted?", **more):
        return normalize_volume(
            {
                "id": number,
                "name": name,
                "start_year": year,
                "publisher": {"name": publisher},
                "count_of_issues": 5,
                "first_issue": {"issue_number": "1", "name": issue},
                "last_issue": {"issue_number": "5", "name": issue},
                **more,
            }
        )

    source = ComicVineMetadataSource(
        SimpleNamespace(comicvine_api_key="fixture-key", request_timeout_seconds=5)
    )
    own = run(1, "Spider-Gwen", 2015)

    async def get_series(_self, _id):
        return own

    async def search(_self, query, limit=10):
        assert query == "Spider-Gwen"
        return [
            own,
            run(2, "Spider-Gwen", 2015, issue="Greater Power"),
            run(3, "Spider-Gwen", 2017),
            run(4, "Spider-Gwen", 2015, "Panini Verlag"),
            run(5, "Spider-Gwen Annual", 2015),
            run(6, "Spider-Gwen", 2015, issue="Volume 1"),
        ]

    monkeypatch.setattr(ComicVineMetadataSource, "get_series", get_series)
    monkeypatch.setattr(ComicVineMetadataSource, "search_series", search)
    _run, rivals = await source.run_family({"external_ids": {"comicvine": "1"}})
    assert [item["external_id"] for item in rivals] == ["2"]
    await source.aclose()


@pytest.mark.parametrize(
    ("first", "last", "description", "collected"),
    [
        ("Vol. 1: The Zoo", "Vol. 3: Devil's Workshop", "", True),
        ("TPB", "TPB", "", True),
        ("HC/TPB", "HC/TPB", "", True),
        ("", "", "Collected editions of Absolute Batman.", True),
        ("", "", "Series of deluxe hardcovers.", True),
        ("", "", "Deluxe hardcover collecting Batman #1-11.", True),
        ("", "", "A trade paperback that collects the 3 issue mini-series", True),
        ("The Zoo, Part One", "The Straw Man", "Collected in Absolute Batman.", False),
        ("I Am Gotham Part One", "Chapter Six: Draw", "Volume 3", False),
        (
            "Infinity",
            "Amber",
            "Six issue mini-series. Collected Editions Infinity (hardcover "
            "collecting #1-6)",
            False,
        ),
        ("", "", "One shot Graphic novel by Alan Moore and Brian Bolland.", False),
    ],
)
def test_a_line_of_books_is_not_a_run_of_issues(first, last, description, collected):
    record = normalize_volume(
        {
            "id": 1,
            "name": "Harbor",
            "first_issue": {"name": first},
            "last_issue": {"name": last},
            "description": f"<p>{description}</p>",
        }
    )
    assert record["collected"] is collected


@pytest.mark.parametrize(
    ("name", "taken"),
    [
        ("Infinity 001 (2013) (Mark Brooks Deadpool Variant) (Cover ONLY)", False),
        ("Infinity.001.2013.Covers.Only", False),
        ("Infinity 001 (2013) (2 covers) (Digital)", True),
        ("Infinity 001 (2013) (Variant Cover) (Digital)", True),
    ],
)
def test_a_release_of_only_the_cover_is_not_the_issue(name, taken):
    chosen, _reason = pick_chapter_release(
        [offer(name)], title="Infinity", chapter="1", comic=True, year=2013
    )
    assert (chosen is not None) is taken


MIB = 1024 * 1024


def choice(title, issue, year, releases, **more):
    """The release an automatic search takes, from (name, size in MiB) pairs."""

    found = [offer(name, size_bytes=int(size * MIB)) for name, size in releases]
    chosen, _reason = pick_chapter_release(
        found, title=title, chapter=issue, comic=True, year=year, **more
    )
    return chosen and chosen["title"]


@pytest.mark.parametrize(
    ("title", "year", "issue", "whole", "covers"),
    [
        (
            "Howard the Duck (2015)",
            2015,
            "1",
            ("Howard the Duck 001 (2015) (digital) (Minutemen-PhD)", 34.1),
            [
                ("Howard the Duck 001 (2015) (Chip Zdarsky Variant) (digital)", 0.35),
                ("Howard.the.Duck.001.2015.Val.Mayerik.Variant.digital", 2.2),
                ("Howard the Duck 001 (2015) (Paul Pope Variant) (digital)", 1.3),
            ],
        ),
        (
            "Spider-Gwen (2015)",
            2015,
            "1",
            ("Spider-Gwen 001 (2015) (Digital) (BlackManta-Empire)", 38),
            [("Spider-Gwen 001 (2015) (Humberto Ramos Decomixado Variant)", 4.4)],
        ),
        (
            "Batman: Damned (2018)",
            2018,
            "3",
            ("Batman - Damned 03 (Of 03) (2019) (Webrip)", 60.1),
            [
                ("Batman - Damned 003 (2019) (VC - Jim Lee & Alex Sinclair)", 1.5),
                ("Batman - Damned 03 (of 03) (2019) (Jim Lee Variant Cover)", 1.5),
            ],
        ),
        (
            "Hawkeye (2012)",
            2012,
            "2",
            ("Hawkeye v4 002 (2012) (Team-DCP)", 22),
            [("Hawkeye Vol 4 No 2 Nov 2012 SCAN Comic eBook-iNTENSiTY", 0.11)],
        ),
        (
            "Absolute Batman (2024)",
            2024,
            "1",
            ("Absolute Batman 001 (2024) (Webrip) (The Last Kryptonian-DCP)", 53.5),
            [("Absolute Batman 001 (2024) (All In Access Preview Edition)", 15.4)],
        ),
    ],
)
def test_a_cover_or_a_preview_is_not_the_issue(title, year, issue, whole, covers):
    assert choice(title, issue, year, covers) is None
    assert choice(title, issue, year, [*covers, whole]) == whole[0]


@pytest.mark.parametrize(
    ("name", "size"),
    [
        # A whole issue with its variant covers, and a small old scan.
        ("Harbor 001 (2015) (Three Covers) (Team-DCP)", 21.7),
        ("Harbor 001 (2015) (Skottie Young Variant) (Digital)", 45),
        ("Harbor 001 (2015) (c2c)", 5),
        # An indexer that does not tell the size.
        ("Harbor 001 (2015) (Skottie Young Variant) (Digital)", 0),
    ],
)
def test_a_whole_issue_is_not_taken_for_a_cover(name, size):
    assert choice("Harbor (2015)", "1", 2015, [(name, size)]) == name


def test_another_version_of_the_issue_is_the_last_resort():
    cut = ("War of the Realms 001 - Director's Cut (2019) (Digital)", 90)
    plain = ("War of the Realms 001 (2019) (c2c)", 60)
    small = ("War of the Realms 001 (2019) (Digital)", 4)
    assert choice("War of the Realms", "1", 2019, [cut, small, plain]) == plain[0]
    assert choice("War of the Realms", "1", 2019, [cut]) == cut[0]


@pytest.mark.parametrize(
    ("title", "issue", "name", "size", "taken"),
    [
        ("Absolute Batman (2025)", "2", "Absolute Batman 002 (2025) (Webrip)", 33, False),
        ("Absolute Batman (2025)", "2", "Absolute.Batman.002.2025.digital", 28, False),
        ("Absolute Batman (2025)", "2", "Absolute Batman v02 (2025) (Digital)", 300, True),
        ("Absolute Batman (2025)", "2", "Absolute Batman Vol. 2 - Abomination (2025)", 300, True),
        ("Absolute Batman (2025)", "2", "Absolute Batman v01 - The Zoo (2025)", 300, False),
        ("Absolute Batman (2025)", "2", "Absolute Batman v01-02 (2025)", 600, False),
        # An issue of the second run of a title is not its second book.
        ("Absolute Batman (2025)", "2", "Absolute Batman v2 001 (2025)", 50, False),
        ("King In Black (1 issue) (2021)", "1", "King in Black TPB (2021)", 250, True),
        ("King In Black (1 issue) (2021)", "1", "King in Black (2021) (Digital)", 400, True),
        ("King In Black (1 issue) (2021)", "1", "King in Black 001 (2021)", 95, False),
        ("King In Black (1 issue) (2021)", "1", "King in Black (2021) (Digital)", 60, False),
    ],
)  # fmt: skip
def test_a_collected_edition_takes_books_and_no_issues(title, issue, name, size, taken):
    chosen = choice(
        title,
        issue,
        int(title[-5:-1]),
        [(name, size)],
        collected=True,
        one_shot="1 issue" in title,
    )
    assert (chosen == name) is taken
    # The monthly run beside it takes no book.
    if " v0" in name or "TPB" in name:
        assert choice(title, issue, int(title[-5:-1]), [(name, size)]) is None


def test_a_collected_edition_is_asked_for_by_book():
    assert issue_queries("Absolute Batman (2025)", "2", collected=True) == [
        "Absolute Batman v02",
        "Absolute Batman Vol 2",
        "Absolute Batman TPB",
        "Absolute Batman",
    ]


@pytest.mark.parametrize(
    ("title", "issue", "asked"),
    [
        ("The Immortal Hulk (2018)", "2", "Immortal Hulk 002"),
        ("Ms. Marvel (2014)", "13", "Ms Marvel 013"),
        ("Dark Nights: Metal (2017)", "1", "Dark Nights Metal 001"),
        ("War of the Realms (1 issue) (2019)", "1", "War of the Realms 001"),
        # Without its article this would be any flash; both are asked.
        ("The Flash (2016)", "12", "The Flash 012"),
        ("The Flash (2016)", "12", "Flash 012"),
        ("Civil War II (2016)", "0", "Civil War II 000"),
    ],
)
def test_an_issue_is_asked_for_in_the_words_of_releases(title, issue, asked):
    assert asked in issue_queries(title, issue)[:2]


LAST_RONIN = "TMNT: The Last Ronin (2020)"
LAST_RONIN_ALIASES = ("Teenage Mutant Ninja Turtles: The Last Ronin",)


def test_an_alias_of_the_catalogue_finds_the_releases():
    name = "Teenage Mutant Ninja Turtles - The Last Ronin 003 (2021) (Digital)"
    assert choice(LAST_RONIN, "3", 2020, [(name, 60)]) is None
    assert choice(LAST_RONIN, "3", 2020, [(name, 60)], aliases=LAST_RONIN_ALIASES) == (
        name
    )
    assert issue_queries(LAST_RONIN, "3", LAST_RONIN_ALIASES)[:2] == [
        "TMNT The Last Ronin 003",
        "Teenage Mutant Ninja Turtles The Last Ronin 003",
    ]
    for other in (
        "Old Man Logan Vol 03 - The Last Ronin (2017) (digital)",
        "Teenage Mutant Ninja Turtles - The Last Ronin - The Lost Years 003 (2023)",
        "Teenage Mutant Ninja Turtles 003 (2021) (Digital)",
    ):
        assert (
            choice(LAST_RONIN, "3", 2020, [(other, 60)], aliases=LAST_RONIN_ALIASES)
            is None
        )


@pytest.mark.parametrize(
    ("name", "taken"),
    [
        ("Batman The Killing Joke (1988) (Digital) (Zone-Empire)", True),
        ("Batman - The Killing Joke (1988) (DC) (c2c) (ONW)", True),
        ("Batman-The Killing Joke 1988", True),
        ("Batman - The Killing Joke 001 (1988) (scan)", True),
        # Without a year it can be any printing: a question.
        ("Batman - The Killing Joke (Digital)", False),
        ("Batman - The Killing Joke - The Deluxe Edition (2008) (digital)", False),
        ("Batman - The Killing Joke (Deluxe HC Edition) (2008)", False),
        ("Batman - The Killing Joke Special (1988)", False),
        ("Batman - The Killing Joke 002 (1988)", False),
        ("Absolute Batman - The Killing Joke (1988)", False),
    ],
)
def test_a_one_shot_needs_no_number(name, taken):
    title = "Batman: The Killing Joke (1988)"
    assert (choice(title, "1", 1988, [(name, 80)], one_shot=True) == name) is taken
    # A run of several issues still needs one.
    if " 00" not in name:
        assert choice(title, "1", 1988, [(name, 80)]) is None


def test_a_work_called_covers_only_is_still_found():
    assert (
        classify_release(title="Covers Only v01", work_title="Covers Only").kind
        == "volume"
    )


@pytest.mark.asyncio
async def test_the_wanted_search_reads_the_stored_issue_dates(monitor):  # noqa: F811
    database = monitor.database
    database.update_manga("m", {"category_override": "comic"})
    manga = {**database.get_manga("m"), "title": "Harbor (2012)", "year": 2012}
    monitor.torrents = Indexers(lambda query: [offer("Harbor 021 (2015)")])
    database.update_torrent_download = lambda _id, chapter_hint: None
    row = {"id": "x", "chapter": "21"}
    assert await monitor._recover_one_chapter(manga, row) == {"grabbed": 0}

    database.save_issue_listing(
        "m",
        source="comicvine",
        external_id="7",
        issue_count=22,
        dates={"21": "2015-02-04", "Annual 1": "2013-07-01"},
    )
    assert database.issue_dates("m") == {Decimal(21): "2015-02-04"}
    assert await monitor._recover_one_chapter(manga, row) == {"grabbed": 1}
