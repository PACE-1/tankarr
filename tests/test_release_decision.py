"""The one decision path: same choices as the pickers it replaced, with reasons."""

import copy
import itertools
import random
from dataclasses import replace
from types import SimpleNamespace

import pytest

from tankarr import release_decision
from tankarr.release_decision import (
    SeriesWanted,
    Wanted,
    decide,
    decide_for_series,
    explain_results,
)
from tankarr.volume_hunt import pick_release
from tankarr.wanted_recovery import pick_chapter_release
from tests import legacy_release_pickers as legacy

NAMES = [
    "Mars v01 (2019) (Digital)",
    "Mars v02 [2019] [Digital]",
    "Mars v03 (Kodansha Comics USA) (Digital)",
    "Mars v04",
    "Mars Attacks v03 (Digital)",
    "Warlord of Mars v03",
    "Mars v01-05 (Digital)",
    "Mars v03-20 (Digital)",
    "Mars v03 (2020) (Seven Seas Press)",
    "Mars Omnibus Edition v03",
    "Mars v03 [French]",
    "Mars c003",
    "Mars Chapter 3",
    "Mars c003.5 (Kodansha)",
    "Mars v01 c003",
    "Mars (2019) (Digital)",
    "Mars by Fuyumi Soryo v03",
    "Mars",
    "River Birds v03 (Digital)",
    "River Birds c003",
    "The Song of River Birds v03",
    "The Song of River Birds c003",
    "River Birds v01-03",
    "River Birds (2020) (Digital)",
]


def _corpus() -> list[dict]:
    rows = []
    for name, (protocol, seeders), size in itertools.product(
        NAMES,
        [("usenet", 0), ("torrent", 0), ("torrent", 7), ("http", 0)],
        [0, 300_000_000],
    ):
        rows.append(
            {
                "id": f"r{len(rows)}",
                "title": name,
                "protocol": protocol,
                "seeders": seeders,
                "size_bytes": size,
                "indexer_priority": 25 + len(rows) % 3,
            }
        )
    for extra in (
        {"blocklisted": {"reason": "bad"}},
        {"download": {"retryable": False}},
        {"download": {"retryable": True}},
        {"_preferred_terms": 2},
        {"volume": "3"},
        {"chapter": "3"},
        {"pages": 20},
        {"pages": 200},
    ):
        rows.extend(
            {**row, **extra, "id": f"{row['id']}-{next(iter(extra))}"}
            for row in rows[::5]
            if not extra.keys() & {"download"} or "download" not in row
        )
    return rows


VOLUME_CASES = [
    {
        "title": title,
        "volume": volume,
        "publisher": publisher,
        "single_volume": single,
        "volume_count": count,
        "wanted_volumes": wanted,
        "creators": creators,
        "family_corroborated": family,
    }
    for title, volume, publisher, (single, count), wanted, creators, family in (
        itertools.product(
            ["Mars", "River Birds", "The River Birds", ""],
            [1, 3],
            [None, "Kodansha", ["Kodansha USA", "Seven Seas"]],
            [(False, None), (False, 5), (True, 1)],
            [None, {3}, {1, 2, 3, 4}],
            [(), ("Fuyumi Soryo",)],
            [None, True, False],
        )
    )
]


def test_volume_choice_and_review_notes_are_those_of_the_old_picker():
    """Each release alone, and shuffled pools: same pick, same side notes."""

    corpus = _corpus()
    shuffle = random.Random(73)
    picked = noted = 0
    for case in VOLUME_CASES:
        pools = [[row] for row in shuffle.sample(corpus, 12)]
        pools.append(shuffle.sample(corpus, 40))
        for pool in pools:
            before, after = copy.deepcopy(pool), copy.deepcopy(pool)
            old = legacy.pick_release(before, **case)
            assert pick_release(after, **case) == old, (case, pool)
            assert after == before, (case, pool)
            picked += old is not None
            noted += any("_review" in row for row in after)
    # The comparison means something only if both outcomes are common.
    assert picked > 200 and noted > 200


def test_chapter_choice_and_answer_are_those_of_the_old_picker():
    corpus = _corpus()
    shuffle = random.Random(37)
    picked = noted = 0
    for title, chapter, publisher in itertools.product(
        ["Mars", "River Birds", ""],
        ["3", "003", "3.5", "9", "", "x"],
        [None, "Kodansha", ["Kodansha USA", "Seven Seas"]],
    ):
        case = {"title": title, "chapter": chapter, "publisher": publisher}
        pools = [[row] for row in corpus]
        pools += [shuffle.sample(corpus, 40) for _ in range(5)]
        for pool in pools:
            before, after = copy.deepcopy(pool), copy.deepcopy(pool)
            old = legacy.pick_chapter_release(before, **case)
            assert pick_chapter_release(after, **case) == old, (case, pool)
            assert after == before, (case, pool)
            picked += old[0] is not None
            noted += any("_review" in row for row in after)
    assert picked > 50 and noted > 50


@pytest.mark.parametrize(
    ("release", "reason"),
    [
        ({"title": "River Birds v04"}, "volume 4, not volume 3"),
        ({"title": "River Birds v05-06"}, "volumes 5-6, not volume 3"),
        ({"title": "River Birds v03 [French]"}, "non-English tag in the name"),
        ({"title": "River Birds v03", "seeders": 0}, "no seeders"),
        (
            {"title": "River Birds v03", "blocklisted": {"reason": "x"}},
            "blocklisted after an earlier failure",
        ),
        (
            {"title": "River Birds v03", "download": {"retryable": False}},
            "already grabbed or being grabbed",
        ),
        ({"title": "River Birds c003"}, "not a book: looks like a chapter"),
        ({"title": "River Birds"}, "names no volume number"),
    ],
)
def test_every_refusal_says_why_and_changes_nothing(release, reason):
    release = {"protocol": "torrent", "seeders": 5, **release}
    before = copy.deepcopy(release)
    decision = decide(release, Wanted(title="River Birds", volume=3))
    assert not decision.accepted
    assert decision.reasons[0].startswith(reason)
    assert release == before


def _usenet(title: str, **extra) -> dict:
    return {"title": title, "protocol": "usenet", "provider": "prowlarr", **extra}


SERIES = SeriesWanted(
    manga_id="m1",
    titles=("River Birds", "Kawa no Tori"),
    volumes=frozenset({2, 3}),
    chapters=frozenset({"40"}),
    volume_count=5,
)


def test_a_release_is_matched_to_whatever_the_series_misses():
    def answer(title):
        decision, books, chapter = decide_for_series(_usenet(title), SERIES)
        return decision.accepted, books, chapter

    assert answer("River Birds v03 (Digital)") == (True, (3,), None)
    assert answer("Kawa no Tori v02 (Digital)") == (True, (2,), None)
    assert answer("River Birds v02-03 (Digital)") == (True, (2, 3), None)
    assert answer("River Birds c040") == (True, (), "40")
    assert answer("River Birds v01 (Digital)") == (False, (), None)
    assert answer("River Birds c041") == (False, (), None)


def test_interactive_results_carry_the_decision_for_the_slot_asked():
    settings = SimpleNamespace(
        prowlarr_required_terms="",
        prowlarr_blocked_terms="scan",
        prowlarr_preferred_terms="",
    )
    results = [
        _usenet("River Birds v01 (Digital)"),
        _usenet("River Birds v01 (Scan)"),
        _usenet("River Birds v03 (Digital)"),
    ]
    # Volume 1 is owned: looking for another copy is what the search is for.
    explain_results(results, SERIES, settings, volume="1")
    assert [row["decision"] for row in results] == [
        {"accepted": True, "reasons": ["matches volume 1"]},
        {"accepted": False, "reasons": ["the name contains a blocked term"]},
        {"accepted": False, "reasons": ["volume 3, not volume 1"]},
    ]
    explain_results(results, SERIES, settings)
    assert [row["decision"]["accepted"] for row in results] == [False, False, True]


def test_complete_volumes_only_refuses_a_chapter_by_that_name():
    from dataclasses import replace

    decision, _books, chapter = decide_for_series(
        _usenet("River Birds c040"), replace(SERIES, volumes_only=True)
    )
    assert not decision.accepted and chapter is None
    assert decision.reasons == ("only complete volumes are downloaded",)


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Übel Blatt", "Ubel Blatt v03 (Digital)"),
        ("JoJo's Bizarre Adventure", "JoJos Bizarre Adventure v03 (Digital)"),
        ("Spice and Wolf", "Spice & Wolf v03 (Digital)"),
        ("Spy×Family", "Spy x Family v03 (Digital)"),
        ("River Birds", "BOOM.Studios-River.Birds.Vol.03"),
        ("The Japanese Garden", "The Japanese Garden v03 (Digital)"),
    ],
)
def test_spelling_variants_and_publisher_prefixes_name_the_same_work(title, name):
    series = SeriesWanted(
        manga_id="m1", titles=(title,), volumes=frozenset({3}), volume_count=5
    )
    decision, books, _chapter = decide_for_series(_usenet(name), series)
    assert decision.accepted, decision.reasons
    assert books == (3,)


@pytest.mark.parametrize(
    "name",
    [
        "River Birds Volumes 02-03 (Digital)",
        "River Birds Vols 2-3",
        "River Birds TPB 2-3",
        "River Birds (Volumes 2-3 + Overture)",
    ],
)
def test_a_book_range_with_a_spelled_out_marker_is_a_pack_of_this_work(name):
    # The range word follows the title; it is not the rest of another title.
    decision, books, _chapter = decide_for_series(_usenet(name), SERIES)
    assert decision.accepted, decision.reasons
    assert books == (2, 3)


def test_a_pack_of_issues_is_not_a_book_or_one_chapter():
    for name in ("River Birds 001-040", "River Birds #1-72"):
        decision, books, chapter = decide_for_series(_usenet(name), SERIES)
        assert not decision.accepted
        assert "pack of issues" in decision.reasons[0]
        assert (books, chapter) == ((), None)


def test_a_light_novel_is_not_the_manga():
    decision, _books, _chapter = decide_for_series(
        _usenet("River Birds v03 (Light Novel)"), SERIES
    )
    assert not decision.accepted and "light novel" in decision.reasons[0]


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("Blade of the Immortal", "Blade of the Immortal Deluxe Volume 01"),
        ("Rurouni Kenshin", "Rurouni Kenshin v01 (VIZBIG Edition)"),
        ("Rurouni Kenshin", "Rurouni Kenshin VIZ Big v01 (Digital)"),
        ("Rurouni Kenshin", "Rurouni Kenshin Kanzenban v01"),
        ("River Birds", "River Birds Library Edition v01"),
        ("Spider-Man", "Spider-Man 2099 v01"),
        ("Spider-Man", "Spider-Man 2099 Vol. 1 (Digital)"),
        ("Spider-Man", "Spider-Man 2099 v01-03"),
        ("River Birds", "River Birds 2 v01"),
    ],
)
def test_another_edition_or_title_is_not_the_wanted_book(title, name):
    wanted = Wanted(
        title=title,
        volume=1,
        publishers=("Marvel", "VIZ Media"),
        wanted_volumes=frozenset({1, 2, 3}),
    )
    assert not decide(_usenet(name), wanted).accepted


@pytest.mark.parametrize(
    ("title", "name"),
    [
        ("River Birds", "River Birds 2019 v01 (Digital)"),
        ("River Birds", "River Birds (2019) Vol. 1"),
        ("River Birds", "River Birds v01 (2019) (Digital)"),
        ("Spider-Man 2099", "Spider-Man 2099 v01"),
        ("Deluxe Birds", "Deluxe Birds v01"),
    ],
)
def test_a_year_or_a_word_of_the_title_does_not_refuse_the_book(title, name):
    assert decide(_usenet(name), Wanted(title=title, volume=1)).accepted


@pytest.mark.parametrize(
    ("issue", "name", "taken"),
    [
        ("100", "Batman 100-Page Giant 001 (2018)", False),
        ("100", "Batman 100 Page Giant 001 (2018)", False),
        ("12", "Batman 012 & 013 (2016)", False),
        ("12", "Batman 012 and 013 (2016)", False),
        ("12", "Batman.012.and.013.(2016)", False),
        ("100", "Batman 100 (2020) (Digital)", True),
        ("12", "Batman 012 (2016)", True),
    ],
)
def test_page_counts_and_joined_issues_are_not_one_issue(issue, name, taken):
    wanted = Wanted(title="Batman", chapter=issue, comic=True, year=2016)
    assert decide(_usenet(name), wanted).accepted is taken


_LONG_RUN = SeriesWanted(
    manga_id="long",
    titles=("Batman (2016)", "Batman"),
    chapters=frozenset([*map(str, range(1, 1101)), "12.5", "Alpha"]),
    comic=True,
    year=2016,
)
_LONG_RUN_RELEASES = [
    "Batman 012 (2016) (Digital) (Zone-Empire)",
    "Batman 012.5 (2017) (Digital)",
    "Batman 012",
    "Batman 1200 (2030) (Digital)",
    "Batman 012 (1942)",
    "Batman v03 (2017) (Digital)",
    "Batman 001-020 (2016)",
    "Batman - The Killing Joke (2008)",
    "Superman 012 (2016)",
]


@pytest.mark.parametrize("collected", [False, True])
@pytest.mark.parametrize("one_shot", [False, True])
def test_a_long_run_is_judged_by_the_issues_a_name_can_mean(
    monkeypatch, collected, one_shot
):
    series = replace(_LONG_RUN, collected=collected, one_shot=one_shot)
    releases = [
        {"title": title, "size_bytes": 60_000_000, "protocol": "usenet"}
        for title in _LONG_RUN_RELEASES
    ]
    asked = []
    real = release_decision.decide_slot

    def counted(*args, **kwargs):
        asked.append(kwargs.get("chapter"))
        return real(*args, **kwargs)

    monkeypatch.setattr(release_decision, "decide_slot", counted)
    quick = [decide_for_series(dict(item), series) for item in releases]
    # Every missing issue for every result held the whole application up.
    assert len(asked) <= 8 * len(releases)
    monkeypatch.setattr(
        release_decision,
        "_chapters_to_judge",
        lambda _release, wanted: list(wanted.chapters),
    )
    assert quick == [decide_for_series(dict(item), series) for item in releases]
    if not collected:
        assert quick[0][2] == "12"
        assert quick[1][2] == "12.5"
