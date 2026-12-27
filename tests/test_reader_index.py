import json
import os

import pytest

from tankarr.reader_index import indexes, navigation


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


def test_merged_indexes_are_reused_until_a_file_changes(tmp_path):
    assert indexes(tmp_path) == {}
    (tmp_path / "reader-index.json").write_text(
        json.dumps({"a": {"source": "metadata"}, "b": {"source": "metadata"}})
    )
    scans = tmp_path / "reader-scans.json"
    scans.write_text(json.dumps({"b": {"source": "single"}}))
    first = indexes(tmp_path)
    assert first == {"a": {"source": "metadata"}, "b": {"source": "single"}}
    assert indexes(tmp_path) is first
    scans.write_text(json.dumps({"b": {"source": "excluded"}, "c": {}}))
    stat = scans.stat()
    os.utime(scans, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
    assert indexes(tmp_path) == {
        "a": {"source": "metadata"},
        "b": {"source": "excluded"},
        "c": {},
    }
    scans.unlink()
    assert indexes(tmp_path) == {
        "a": {"source": "metadata"},
        "b": {"source": "metadata"},
    }
