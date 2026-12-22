import pytest

from tankarr.reader_index import navigation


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
