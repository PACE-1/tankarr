from __future__ import annotations

from pathlib import Path

import pytest
import respx
from httpx import Response

from tankarr.comicinfo import build_comic_info
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.anilist import AniListMetadataSource, staff_credits
from tankarr.metadata.service import MetadataService
from tests.test_metadata import FakeKomga, fake_record, seed
from tests.test_metadata_catalogues import ANILIST_BECK


def _edge(role: str, name: str) -> dict:
    return {"role": role, "node": {"name": {"full": name}}}


# Staff roles as AniList lists them for an English-licensed series.
STAFF = [
    _edge("Story & Art", "Jane Doe"),
    _edge("Assistant", "Assistant One"),
    _edge("Touch-up Art & Lettering (English)", "Letter Person"),
    _edge("Translator (English)", "Translator Person"),
    _edge("Editing (English)", "Editor Person"),
    _edge("Translator (French)", "French Translator"),
    _edge("Translator (Portuguese, MANGA Plus)", "Platform Translator"),
    _edge("Editing", "Original Editor"),
]


@pytest.mark.parametrize(
    ("role", "expected"),
    [
        ("Story & Art", (("writer", "artist"), None)),
        ("Touch-up Art & Lettering (English)", (("letterer",), "en")),
        ("Lettering (English)", (("letterer",), "en")),
        ("Translator (English)", (("translator",), "en")),
        ("Editing (English)", (("editor",), "en")),
        ("Translator (French)", (("translator",), "fr")),
        ("Translator (Portuguese, MANGA Plus)", (("translator",), "pt-br")),
        ("Touch-up Art", ((), None)),
        ("Assistant", ((), None)),
        ("Editing", ((), None)),
    ],
)
def test_staff_roles_split_series_authors_from_edition_staff(role, expected):
    assert staff_credits(role) == expected


@pytest.mark.asyncio
@respx.mock
async def test_touch_up_art_and_lettering_is_never_a_penciller():
    respx.post("https://graphql.anilist.co").mock(
        return_value=Response(
            200,
            json={"data": {"Media": {**ANILIST_BECK, "staff": {"edges": STAFF}}}},
        )
    )
    source = AniListMetadataSource(Settings())
    try:
        record = await source.get_series("30145")
    finally:
        await source.aclose()

    assert record["authors"] == ["Jane Doe"]
    letterer = [c for c in record["creators"] if c["name"] == "Letter Person"]
    assert letterer == [{"name": "Letter Person", "role": "letterer", "language": "en"}]
    assert {
        (c["name"], c.get("language")) for c in record["creators"] if c.get("language")
    } == {
        ("Letter Person", "en"),
        ("Translator Person", "en"),
        ("Editor Person", "en"),
        ("French Translator", "fr"),
        ("Platform Translator", "pt-br"),
    }
    assert not any(c["name"] == "Original Editor" for c in record["creators"])


def _service(tmp_path: Path):
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    service = MetadataService(settings, database, FakeKomga(), {}, [])  # type: ignore[arg-type]
    return service, database.get_manga("manga-1")


EDITION_STAFF = [
    {"name": "Jane Doe", "role": "writer"},
    {"name": "Letter Person", "role": "letterer", "language": "en"},
    {"name": "Translator Person", "role": "translator", "language": "en"},
    {"name": "Editor Person", "role": "editor", "language": "en"},
    {"name": "French Translator", "role": "translator", "language": "fr"},
]


def test_exact_catalogue_match_credits_edition_staff_without_making_authors(
    tmp_path: Path,
):
    service, manga = _service(tmp_path)

    canonical = service._merge_series(
        manga,
        [
            service._origin_record(manga),
            fake_record(source="anilist", creators=EDITION_STAFF, authors=["Doe Jane"]),
        ],
    )

    roles = {(c["name"], c["role"]) for c in canonical["creators"]}
    assert ("Letter Person", "letterer") in roles
    assert ("Translator Person", "translator") in roles
    assert ("Editor Person", "editor") in roles
    # Another language's edition is not this series' edition.
    assert not any(name == "French Translator" for name, _ in roles)
    # Supporting staff never become series authors or interior artists.
    assert all("Person" not in author for author in canonical["authors"])
    assert ("Letter Person", "penciller") not in roles

    info = build_comic_info(
        {**manga, "metadata": canonical},
        {
            "chapter": "1",
            "volume": None,
            "title": None,
            "language": "en",
            "provider": "local",
            "source_url": "",
        },
        10,
    ).decode()
    assert "<Letterer>Letter Person</Letterer>" in info
    assert "<Translator>Translator Person</Translator>" in info
    assert "<Editor>Editor Person</Editor>" in info
    assert "Letter Person" not in info.split("<Penciller>", 1)[-1].split("<", 1)[0]


def test_edition_staff_needs_an_exact_title_match(tmp_path: Path):
    service, manga = _service(tmp_path)

    canonical = service._merge_series(
        manga,
        [
            service._origin_record(manga),
            fake_record(
                source="anilist",
                title="Example Story Anthology",
                hit_title="Example Story Anthology",
                creators=EDITION_STAFF,
                authors=["Doe Jane"],
            ),
        ],
    )

    assert not any("Person" in c["name"] for c in canonical["creators"])
