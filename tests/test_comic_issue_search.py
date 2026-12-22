from __future__ import annotations

from tankarr.torrent_utils import (
    build_slot_search_queries,
    release_match_score,
    release_number_hints,
)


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
    assert fallbacks == ["Marvel Zombies #3"]

    primary_ann, fallbacks_ann = build_slot_search_queries(
        "Batman (2016)", chapter="Annual 1", is_comic=True
    )
    assert primary_ann == "Batman Annual 001"
    assert fallbacks_ann == ["Batman Annual #1"]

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
