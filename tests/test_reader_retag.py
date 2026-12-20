import zipfile

import pytest

from tankarr.archive import replace_comic_info, sha256
from tankarr.reader_index import indexes
from tankarr.reader_scan import metadata_index_hook, persist


@pytest.mark.parametrize(
    "case",
    [
        "manual",
        "single",
        "review",
        "stale",
        "different",
        "count",
        "existing",
        "chapter",
    ],
)
def test_retag_requires_the_same_archive_and_verified_decision(tmp_path, case):
    path = tmp_path / "book.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("ComicInfo.xml", b"before")
        archive.writestr("1.jpg", b"one")
        archive.writestr("2.jpg", b"two")
    old = sha256(path)
    row = {
        "id": "v1",
        "pages": 2,
        "release_unit": "volume",
        "library_sha256": old,
        "downloaded": True,
    }
    entry = {"source": "manual", "sections": [["1", 0], ["2", 1]]}
    if case in ("review", "single"):
        entry = {"source": case}
    if case == "count":
        row["pages"] = 3
    if case == "chapter":
        row["release_unit"] = "chapter"
    persist(tmp_path, row, entry)
    if case == "different":
        row["id"] = "v2"
    if case == "stale":
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr("ComicInfo.xml", b"before")
            archive.writestr("1.jpg", b"two")
            archive.writestr("2.jpg", b"one")
    hook = metadata_index_hook(tmp_path, row)
    if case == "existing":
        persist(tmp_path, {**row, "library_sha256": "a" * 64}, {"source": "single"})
        hook(old, "a" * 64, 2)
        assert indexes(tmp_path)["a" * 64]["source"] == "single"
        return
    replace_comic_info(path, b"after", before_replace=hook)
    new = sha256(path)
    assert new != old
    saved = indexes(tmp_path)
    if case in ("manual", "single"):
        assert saved[new] == saved[old]
    else:
        assert new not in saved
