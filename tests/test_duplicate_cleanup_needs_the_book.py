import zipfile
from pathlib import Path
from types import SimpleNamespace

from tankarr.service import TankarrService


def book(volume, path):
    return {
        "downloaded": True,
        "library_path": str(path),
        "release_unit": "volume",
        "volume": volume,
    }


def test_only_books_that_open_let_their_chapters_go(tmp_path: Path):
    good = tmp_path / "v1.cbz"
    with zipfile.ZipFile(good, "w") as archive:
        archive.writestr("001.jpg", b"page")
    truncated = tmp_path / "v2.cbz"
    truncated.write_bytes(good.read_bytes()[:20])
    releases = [book("1", good), book("2", truncated), book("3", tmp_path / "gone.cbz")]
    service = SimpleNamespace(
        database=SimpleNamespace(list_chapters=lambda *_: releases),
        _series_root=lambda manga: tmp_path,
        _recorded_library_path=lambda path, root: Path(path),
    )
    service._book_opens = TankarrService._book_opens.__get__(service)
    readable = TankarrService._volumes_with_readable_book(
        service, {"id": "m", "preferred_language": "en"}
    )
    assert readable == {"1"}
