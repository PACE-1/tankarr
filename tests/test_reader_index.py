import pytest

from tankarr.reader_index import navigation, without_chapters


@pytest.mark.parametrize(
    ("labels", "span"),
    [
        (["Intro", "8", "9.5", "Bonus", "Afterword"], "8–9.5"),
        (["Intro", "4", "Bonus"], "4"),
        (["0", "1", "Day 0"], "0–1"),
        (["One", "Two"], "One–Two"),
        (["Epilogue"], "Epilogue"),
        (["20", "Special", "21"], "20–21"),
    ],
)
def test_span_uses_numbered_chapters_without_losing_named_jumps(labels, span):
    digest = "a" * 64
    release = dict(
        release_unit="volume", downloaded=True, library_sha256=digest, pages=50
    )
    sections = [[label, i * 2] for i, label in enumerate(labels)]
    result = navigation(release, {digest: dict(pages=50, sections=sections)})
    assert result["chapter_span"] == span
    assert result["chapter_markers"] == [
        dict(number=label, page_index=page) for label, page in sections
    ]


def _release(digest):
    return dict(
        id="rel-1",
        release_unit="volume",
        downloaded=True,
        library_sha256=digest,
        pages=120,
    )


def test_bare_single_mark_does_not_close_the_book():
    digest = "b" * 64
    entries = {digest: dict(pages=120, release_id="rel-1", source="single")}
    assert without_chapters(_release(digest), entries) is False


def test_worker_single_mark_closes_the_book():
    digest = "c" * 64
    entries = {
        digest: dict(
            pages=120,
            release_id="rel-1",
            source="single",
            worker="text",
            estimated=True,
            text_reads=3,
        )
    }
    assert without_chapters(_release(digest), entries) is True


def test_manual_single_mark_closes_the_book():
    digest = "d" * 64
    entries = {
        digest: dict(pages=120, release_id="rel-1", source="single", worker="manual")
    }
    assert without_chapters(_release(digest), entries) is True


def test_excluded_mark_closes_the_book_without_a_read():
    digest = "e" * 64
    entries = {digest: dict(pages=120, release_id="rel-1", source="excluded")}
    assert without_chapters(_release(digest), entries) is True


def test_single_mark_for_another_release_does_not_close_the_book():
    digest = "f" * 64
    entries = {
        digest: dict(
            pages=120,
            release_id="rel-2",
            source="single",
            worker="text",
            estimated=True,
            text_reads=3,
        )
    }
    assert without_chapters(_release(digest), entries) is False
