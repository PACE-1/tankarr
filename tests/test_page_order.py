import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image, ImageDraw

from tankarr.importer import LibraryImporter
from tankarr.page_order import restore_cover_first


def _pages(root: Path, *, reversed_scan: bool) -> tuple[list[Path], Path]:
    cover = root / "cover.png"
    Image.new("RGB", (40, 60), (180, 20, 35)).save(cover)
    pages = []
    for number in range(1, 26):
        path = root / f"{number:04d}.png"
        is_cover = (number == 25) if reversed_scan else (number == 1)
        color = (180, 20, 35) if is_cover else (245, 245, 245)
        Image.new("RGB", (40, 60), color).save(path)
        pages.append(path)
    return pages, cover


def test_reversed_scan_restores_cover_first(tmp_path: Path):
    pages, cover = _pages(tmp_path, reversed_scan=True)

    assert restore_cover_first(pages, cover)
    assert pages[0].name == "0001.png"
    assert pages[-1].name == "0025.png"
    with Image.open(pages[0]) as first:
        assert first.getpixel((0, 0)) == (180, 20, 35)


def test_normal_scan_remains_unchanged(tmp_path: Path):
    pages, cover = _pages(tmp_path, reversed_scan=False)

    assert not restore_cover_first(pages, cover)
    assert pages[0] == tmp_path / "0001.png"
    assert not (tmp_path / ".cover-first").exists()


def test_volume_import_packages_corrected_page_order(tmp_path: Path):
    pages, _cover = _pages(tmp_path, reversed_scan=True)
    importer = SimpleNamespace(
        settings=SimpleNamespace(data_dir=tmp_path),
        database=SimpleNamespace(
            list_volume_metadata=lambda _manga_id: [
                {
                    "volume_key": "1",
                    "artwork_path": "cover.png",
                    "data": {
                        "artwork_source": "catalogue",
                        "artwork_source_url": "https://covers.example.invalid/book.jpg",
                    },
                }
            ]
        ),
    )

    LibraryImporter._package_local_import(
        importer,
        tmp_path / "book.cbz",
        pages,
        {"id": "example", "title": "Example", "authors": []},
        {"volume": "1", "chapter": None, "language": "en", "provider": "manual"},
    )

    with zipfile.ZipFile(tmp_path / "book.cbz") as archive:
        with Image.open(archive.open("0001.png")) as first:
            assert first.getpixel((0, 0)) == (180, 20, 35)


@pytest.mark.parametrize(
    "artwork",
    [
        None,
        {},
        {"artwork_source": "local", "artwork_source_url": "local-volume:book:hash"},
        {
            "artwork_source": "local",
            "artwork_source_url": "https://covers.example.invalid/book.jpg",
        },
        {"artwork_source": "catalogue", "artwork_source_url": "file:///cover.png"},
        {"artwork_source": "catalogue", "artwork_source_url": "https://[invalid"},
    ],
)
def test_import_keeps_order_when_artwork_is_library_derived_or_unproven(
    tmp_path: Path, artwork
):
    # A matching final illustration is not evidence of a reversed book when
    # the reference itself was selected from the book, or has no provenance.
    pages, _cover = _pages(tmp_path, reversed_scan=True)
    expected = [page.read_bytes() for page in pages]
    importer = SimpleNamespace(
        settings=SimpleNamespace(data_dir=tmp_path),
        database=SimpleNamespace(
            list_volume_metadata=lambda _manga_id: [
                {"volume_key": "1", "artwork_path": "cover.png", "data": artwork}
            ]
        ),
    )

    LibraryImporter._package_local_import(
        importer,
        tmp_path / "book.cbz",
        pages,
        {"id": "example", "title": "Example", "authors": []},
        {"volume": "1", "chapter": None, "language": "en", "provider": "manual"},
    )

    assert not (tmp_path / ".cover-first").exists()
    with zipfile.ZipFile(tmp_path / "book.cbz") as archive:
        actual = [
            archive.read(name)
            for name in sorted(archive.namelist())
            if name.endswith(".png")
        ]
    assert actual == expected


def _picture(path: Path, *, offset: int = 0, paper: int = 235) -> None:
    """A pale cover: some line art and a title on light paper."""

    image = Image.new("RGB", (400, 600), (paper, paper, paper - 5))
    draw = ImageDraw.Draw(image)
    draw.rectangle((60 + offset, 40, 340 + offset, 110), fill=(150, 40, 40))
    draw.ellipse((120 + offset, 220, 300 + offset, 520), fill=(90, 100, 140))
    image.save(path)


def _pale_volume(root: Path) -> tuple[list[Path], Path]:
    cover = root / "cover.png"
    _picture(cover)
    pages = []
    for number in range(1, 26):
        path = root / f"{number:04d}.png"
        shade = 0 if number == 1 else 255
        Image.new("RGB", (400, 600), (shade, shade, shade)).save(path)
        pages.append(path)
    return pages, cover


@pytest.mark.parametrize("plain_cover", [False, True])
def test_a_blank_last_page_is_no_evidence_of_a_reversed_book(
    tmp_path: Path, plain_cover: bool
):
    pages, cover = _pale_volume(tmp_path)
    if plain_cover:
        Image.new("RGB", (400, 600), (250, 248, 240)).save(cover)

    assert not restore_cover_first(pages, cover)
    assert pages[0] == tmp_path / "0001.png"


def test_a_different_picture_on_the_last_page_is_no_evidence(tmp_path: Path):
    pages, cover = _pale_volume(tmp_path)
    image = Image.new("RGB", (400, 600), (240, 240, 240))
    ImageDraw.Draw(image).rectangle((20, 400, 380, 580), fill=(60, 60, 60))
    image.save(pages[-1])

    assert not restore_cover_first(pages, cover)


def test_a_reversed_book_with_a_pale_cover_is_restored(tmp_path: Path):
    pages, cover = _pale_volume(tmp_path)
    # The scan is a little off centre and darker than the catalogue image.
    _picture(pages[-1], offset=12, paper=215)

    assert restore_cover_first(pages, cover)
