"""A comic run consists of the issues its catalogue lists (#316)."""

from decimal import Decimal

import pytest

from tankarr.chapter_mapping import build_chapter_index
from tankarr.issue_numbers import expected_issues
from tankarr.release_decision import run_clues
from tankarr.source_ranking import completed_chapter_limit


def run(numbers, **metadata):
    return {
        "issue_numbers": [str(number) for number in numbers],
        "chapter_count": len(list(numbers)),
        "content_kind": "comic",
        "status": "completed",
        **metadata,
    }


@pytest.mark.parametrize(
    ("numbers", "count", "expected"),
    [
        (range(9), 9, list(range(9))),
        (range(9), None, list(range(9))),
        # Set by hand: fewer issues, or one the catalogue does not list yet.
        (range(9), 5, [0, 1, 2, 3, 4]),
        (range(789, 802), 14, list(range(789, 803))),
        (["1", "1.MU", "2"], 3, [1, 2]),
        (["1", "1.MU", "2"], 4, [1, 2, 3]),
        (["1", "1000000"], 2, [1]),
        (["½"], 1, None),
        ([], 4, None),
    ],
)
def test_expected_issues(numbers, count, expected):
    assert expected_issues(run(numbers), count) == expected


def series(count):
    return {
        "id": "m",
        "title": "Civil War II (2016)",
        "provider": "local",
        "preferred_language": "en",
        "series_unit_override": "chapters",
        "category_override": "comic",
        "expected_count_override": count,
        "expected_count_unit_override": "chapter",
        "monitor_mode": "all",
    }


def owned(number):
    return {
        "id": f"file-{number}",
        "chapter": str(number),
        "volume": None,
        "language": "en",
        "provider": "prowlarr",
        "downloaded": True,
        "library_path": f"/library/{number}.cbz",
        "pages": 24,
        "monitored": True,
    }


def test_an_owned_issue_zero_is_on_the_shelf():
    index = build_chapter_index(series(9), run(range(9)), [owned(0), owned(3)])
    slots = {slot["chapter"]: slot["downloaded"] for slot in index["slots"]}
    assert slots == {str(n): n in (0, 3) for n in range(9)}
    assert (index["expected_count"], index["raw_missing_count"]) == (9, 7)


def test_a_run_from_one_still_ignores_an_unlisted_zero():
    index = build_chapter_index(series(3), run(range(1, 4)), [owned(1)])
    assert [slot["chapter"] for slot in index["slots"]] == ["1", "2", "3"]


def test_a_run_without_a_list_counts_from_one():
    metadata = {"chapter_count": 3, "content_kind": "comic"}
    index = build_chapter_index(series(3), metadata, [])
    assert [slot["chapter"] for slot in index["slots"]] == ["1", "2", "3"]


def test_the_last_number_and_not_the_count_ends_a_finished_run():
    metadata = run(range(789, 802))
    limit = completed_chapter_limit(
        metadata=metadata, status="completed", chapter_total=13
    )
    assert limit == Decimal(801)
    index = build_chapter_index(
        {**series(13), "status_override": "ended"}, metadata, [owned(790)]
    )
    assert sum(slot["expected"] for slot in index["slots"]) == 13


def test_issue_zero_of_a_short_series_may_be_slow():
    assert Decimal(0) in run_clues([], ["Harbor (2016)"], 2016, 5).slow
