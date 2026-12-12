from xml.etree import ElementTree as ET
from zipfile import ZipFile

import pytest

from tankarr.archive import package_cbz
from tankarr.comicinfo import build_comic_info
from tankarr.metadata.base import creator_roles


def test_cbz_exports_distinct_creator_roles_and_preserves_series_name(tmp_path):
    page = tmp_path / "page.jpg"
    page.write_bytes(b"fixture")
    book = tmp_path / "volume.cbz"
    creators = [
        {"role": role, "name": name}
        for role, name in [
            ("writer", "Writer One"),
            ("artist", "Artist One"),
            ("inker", "Ink & Co."),
            ("Colorist", "Red"),
            ("colourist", "Blue"),
            ("colorist", "Red"),
            ("letterer", "Text"),
            ("cover", "Cover One"),
            ("cover artist", "Cover Two"),
            ("editor", "Editor One"),
            ("translator", "Translator One"),
            ("other", "Unknown"),
        ]
    ]
    package_cbz(
        book,
        [page],
        {
            "title": "Series",
            "metadata": {"creators": [{"name": "Other", "role": "inker"}]},
        },
        {
            "provider": "fixture",
            "language": "en",
            "volume": "1",
            "metadata": {"creators": creators},
        },
    )
    with ZipFile(book) as archive:
        root = ET.fromstring(archive.read("ComicInfo.xml"))
    assert root.findtext("Series") == "Series"
    assert root.findtext("Writer") == "Writer One"
    assert root.findtext("Penciller") == "Artist One"
    assert root.findtext("Inker") == "Ink & Co."
    assert root.findtext("Colorist") == "Red, Blue"
    assert root.findtext("Letterer") == "Text"
    assert root.findtext("CoverArtist") == "Cover One, Cover Two"
    assert root.findtext("Editor") == "Editor One"
    assert root.findtext("Translator") == "Translator One"
    assert "Unknown" not in list(root.itertext())


def test_chapter_uses_series_credits_without_volume_only_roles():
    xml = build_comic_info(
        {
            "title": "Series",
            "authors": ["Author"],
            "metadata": {
                "creators": [
                    {"name": "Series Ink", "role": "inker"},
                    {"name": " ", "role": "letterer"},
                ]
            },
        },
        {
            "provider": "fixture",
            "language": "it",
            "chapter": "2",
            "metadata": {"creators": [{"name": "Volume Cover", "role": "cover"}]},
        },
        1,
    )
    root = ET.fromstring(xml)
    assert root.findtext("Writer") == "Author"
    assert root.findtext("Inker") == "Series Ink"
    assert root.find("Letterer") is None
    assert root.find("CoverArtist") is None


@pytest.mark.parametrize("role", ["Cover Artist", "Cover Art", "CoverArtist"])
def test_cover_credit_does_not_turn_into_interior_art(role):
    assert creator_roles(role) == ("cover",)
