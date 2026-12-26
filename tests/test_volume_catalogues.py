from __future__ import annotations

from io import BytesIO
from pathlib import Path

import httpx
import pytest
import respx
from PIL import Image

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.metadata.mangadex import MangaDexMetadataSource
from tankarr.metadata.openlibrary import (
    OpenLibraryMetadataSource,
    normalize_openlibrary_volumes,
)
from tankarr.metadata.service import MetadataService
from tankarr.providers.base import ProviderUnavailableError


def _cover_jpeg(color: tuple[int, int, int] = (40, 120, 200)) -> bytes:
    buf = BytesIO()
    img = Image.new("RGB", (600, 900), color)
    for y in range(0, 900, 30):
        for x in range(0, 600, 30):
            if (x + y) % 60 == 0:
                img.putpixel((x, y), (240, 240, 240))
    img.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


class _FakeKomga:
    configured = False


@pytest.mark.asyncio
async def test_mangadex_resolves_by_exact_cross_id_and_selects_preferred_locale():
    settings = Settings()
    source = MangaDexMetadataSource(settings)
    manga_uuid = "a77742b1-befd-49a4-bff5-1ad4e6b0ef7b"

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://api.mangadex.org/manga").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "11111111-1111-1111-1111-111111111111",
                            "attributes": {"links": {"al": "999999"}},
                        },
                        {
                            "id": manga_uuid,
                            "attributes": {"links": {"al": "105778", "mu": "ylx5wzn"}},
                        },
                    ]
                },
            )
        )
        mock.get("https://api.mangadex.org/cover").mock(
            return_value=httpx.Response(
                200,
                json={
                    "total": 3,
                    "data": [
                        {
                            "id": "cov-1-ja",
                            "attributes": {
                                "volume": "01",
                                "locale": "ja",
                                "fileName": "v1-ja.jpg",
                            },
                        },
                        {
                            "id": "cov-1-en",
                            "attributes": {
                                "volume": "1",
                                "locale": "en",
                                "fileName": "v1-en.jpg",
                            },
                        },
                        {
                            "id": "cov-21-ja",
                            "attributes": {
                                "volume": "21",
                                "locale": "ja",
                                "fileName": "v21-ja.jpg",
                            },
                        },
                    ],
                },
            )
        )
        volumes = await source.list_volumes(
            {
                "title": "Chainsaw Man",
                "preferred_language": "en",
                "original_language": "ja",
                "external_ids": {"anilist": "105778"},
            }
        )
    await source.aclose()

    assert [v["volume_number"] for v in volumes] == ["1", "21"]
    assert volumes[0]["cover"]["url"].endswith(f"/{manga_uuid}/v1-en.jpg")
    assert volumes[1]["cover"]["url"].endswith(f"/{manga_uuid}/v21-ja.jpg")


@pytest.mark.asyncio
async def test_mangadex_matches_base36_mangaupdates_id():
    settings = Settings()
    source = MangaDexMetadataSource(settings)
    manga_uuid = "a77742b1-befd-49a4-bff5-1ad4e6b0ef7b"
    # Base-36 "ylx5wzn" == decimal 75336092483
    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://api.mangadex.org/manga").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": manga_uuid,
                            "attributes": {"links": {"mu": "ylx5wzn"}},
                        }
                    ]
                },
            )
        )
        mock.get("https://api.mangadex.org/cover").mock(
            return_value=httpx.Response(
                200,
                json={
                    "total": 1,
                    "data": [
                        {
                            "id": "cov-2",
                            "attributes": {
                                "volume": "2",
                                "locale": "ja",
                                "fileName": "v2.jpg",
                            },
                        }
                    ],
                },
            )
        )
        volumes = await source.list_volumes(
            {
                "title": "Chainsaw Man",
                "external_ids": {"mangaupdates": "75336092483"},
            }
        )
    await source.aclose()

    assert len(volumes) == 1
    assert volumes[0]["volume_number"] == "2"


@pytest.mark.asyncio
@respx.mock
async def test_openlibrary_is_asked_once_when_it_does_not_answer():
    # The first search of a new series waits for this answer.
    route = respx.get("https://openlibrary.org/search.json")
    route.side_effect = httpx.ReadTimeout("slow")
    source = OpenLibraryMetadataSource(Settings())
    try:
        with pytest.raises(ProviderUnavailableError):
            await source.list_volumes({"title": "Example", "authors": ["Author"]})
    finally:
        await source.aclose()
    assert route.call_count == 1


def test_openlibrary_filters_bundles_spinoffs_novels_and_wrong_authors():
    series = {
        "title": "Chainsaw Man",
        "authors": ["Tatsuki Fujimoto"],
        "work_type": "Manga",
    }
    docs = [
        {
            "key": "/works/OL1W",
            "title": "Chainsaw Man, Vol. 1",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 11432953,
            "isbn": ["1974709930", "9781974709939"],
            "first_publish_year": 2019,
            "publisher": ["Viz Media"],
            "number_of_pages_median": 192,
        },
        {
            "key": "/works/OL2W",
            "title": "Chainsaw Man 1",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 9999,
            "first_publish_year": 2019,
        },
        {
            "key": "/works/OL21W",
            "title": "Chainsaw Man, Vol. 21",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 15237014,
            "first_publish_year": 2026,
        },
        {
            "key": "/works/OLBOX",
            "title": "Chainsaw Man, Vol. 1 - 5 Box Set",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 555,
        },
        {
            "key": "/works/OLPACK",
            "title": "Chainsaw Man Pack T01 & T02",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 556,
        },
        {
            "key": "/works/OLSPIN",
            "title": "Tatsuki Fujimoto Before Chainsaw Man 1",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 557,
        },
        {
            "key": "/works/OLNOVEL",
            "title": "Chainsaw Man 1 (novel)",
            "author_name": ["Tatsuki Fujimoto"],
            "cover_i": 558,
        },
        {
            "key": "/works/OLWRONG",
            "title": "Chainsaw Man, Vol. 3",
            "author_name": ["Someone Else Completely"],
            "cover_i": 559,
        },
    ]

    volumes = normalize_openlibrary_volumes(docs, series)
    assert [v["volume_number"] for v in volumes] == ["1", "21"]
    assert volumes[0]["isbn"] == "9781974709939"
    assert volumes[0]["page_count"] == 192
    assert volumes[0]["publisher"] == "Viz Media"
    assert volumes[0]["release_date"] == "2019"
    assert volumes[0]["cover"]["url"] == (
        "https://covers.openlibrary.org/b/id/11432953-L.jpg?default=false"
    )


@pytest.mark.asyncio
async def test_enrich_volumes_merges_sources_populates_unowned_and_falls_back(
    tmp_path: Path,
):
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-csm",
            "provider": "local",
            "external_id": "csm",
            "title": "Chainsaw Man",
            "preferred_language": "en",
            "original_language": "ja",
        },
        "en",
    )
    database.upsert_chapters(
        "manga-csm",
        [
            {
                "id": "vol-1",
                "volume": "1",
                "chapter": None,
                "title": "Volume 1",
                "language": "en",
                "provider": "adopted",
                "groups": [],
                "source_url": "file:///readonly/v01.cbz",
            }
        ],
    )

    mangadex = MangaDexMetadataSource(settings)
    openlibrary = OpenLibraryMetadataSource(settings)
    service = MetadataService(
        settings,
        database,
        _FakeKomga(),  # type: ignore[arg-type]
        {},
        [mangadex, openlibrary],
    )
    canonical = {
        "title": "Chainsaw Man",
        "authors": ["Tatsuki Fujimoto"],
        "work_type": "Manga",
        "content_kind": "manga",
        "original_language": "ja",
        "volume_count": 21,
        "external_ids": {"anilist": "105778"},
    }
    cover_bytes = _cover_jpeg()

    with respx.mock(assert_all_called=False) as mock:
        # Simulate MangaDex unreachable (e.g. ISP DNS block) so Open Library fallback runs.
        mock.get("https://api.mangadex.org/manga").mock(
            side_effect=httpx.ConnectError("DNS blocked")
        )
        mock.get("https://openlibrary.org/search.json").mock(
            return_value=httpx.Response(
                200,
                json={
                    "docs": [
                        {
                            "key": "/works/OL1W",
                            "title": "Chainsaw Man, Vol. 1",
                            "author_name": ["Tatsuki Fujimoto"],
                            "cover_i": 11432953,
                            "isbn": ["9781974709939"],
                            "first_publish_year": 2019,
                            "publisher": ["Viz Media"],
                            "number_of_pages_median": 192,
                        },
                        {
                            "key": "/works/OL21W",
                            "title": "Chainsaw Man, Vol. 21",
                            "author_name": ["Tatsuki Fujimoto"],
                            "cover_i": 15237014,
                            "isbn": ["9781974750000"],
                            "first_publish_year": 2026,
                            "publisher": ["Viz Media"],
                            "number_of_pages_median": 192,
                        },
                    ]
                },
            )
        )
        mock.get(
            "https://covers.openlibrary.org/b/id/11432953-L.jpg?default=false"
        ).mock(return_value=httpx.Response(200, content=cover_bytes))
        mock.get(
            "https://covers.openlibrary.org/b/id/15237014-L.jpg?default=false"
        ).mock(return_value=httpx.Response(200, content=cover_bytes))

        try:
            volumes = await service._enrich_volumes(
                database.get_manga("manga-csm"), canonical, force=True
            )
        finally:
            await service.stop()

    by_key = {v["volume_key"]: v for v in volumes}
    assert set(by_key.keys()) == {"1", "21"}
    assert by_key["1"]["data"]["isbn"] == "9781974709939"
    assert by_key["1"]["data"]["page_count"] == 192
    assert by_key["1"]["data"]["artwork_source"] == "openlibrary"
    assert by_key["1"]["data"]["source_status"]["mangadex"]["state"] == "error"
    assert by_key["1"]["data"]["source_status"]["openlibrary"]["state"] == "matched"
    assert by_key["21"]["data"]["artwork_source"] == "openlibrary"
    assert (settings.data_dir / by_key["21"]["artwork_path"]).is_file()


@pytest.mark.asyncio
async def test_enrich_volumes_prefers_mangadex_cover_while_merging_openlibrary_metadata(
    tmp_path: Path,
):
    settings = Settings(data_dir=tmp_path / "data", library_dir=tmp_path / "library")
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga(
        {
            "id": "manga-csm-2",
            "provider": "local",
            "external_id": "csm-2",
            "title": "Chainsaw Man",
            "original_language": "ja",
        },
        "en",
    )
    database.upsert_chapters(
        "manga-csm-2",
        [
            {
                "id": "vol-1",
                "volume": "1",
                "chapter": None,
                "title": "Volume 1",
                "language": "en",
                "provider": "adopted",
                "groups": [],
                "source_url": "file:///readonly/v01.cbz",
            }
        ],
    )

    manga_uuid = "a77742b1-befd-49a4-bff5-1ad4e6b0ef7b"
    mangadex = MangaDexMetadataSource(settings)
    openlibrary = OpenLibraryMetadataSource(settings)
    service = MetadataService(
        settings,
        database,
        _FakeKomga(),  # type: ignore[arg-type]
        {},
        [mangadex, openlibrary],
    )
    canonical = {
        "title": "Chainsaw Man",
        "authors": ["Tatsuki Fujimoto"],
        "work_type": "Manga",
        "content_kind": "manga",
        "original_language": "ja",
        "volume_count": 2,
        "external_ids": {"anilist": "105778"},
    }
    cover_bytes = _cover_jpeg()

    with respx.mock(assert_all_called=False) as mock:
        mock.get("https://api.mangadex.org/manga").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": manga_uuid,
                            "attributes": {"links": {"al": "105778"}},
                        }
                    ]
                },
            )
        )
        mock.get("https://api.mangadex.org/cover").mock(
            return_value=httpx.Response(
                200,
                json={
                    "total": 1,
                    "data": [
                        {
                            "id": "cov-1-en",
                            "attributes": {
                                "volume": "1",
                                "locale": "en",
                                "fileName": "v1-en.jpg",
                            },
                        }
                    ],
                },
            )
        )
        mock.get(f"https://uploads.mangadex.org/covers/{manga_uuid}/v1-en.jpg").mock(
            return_value=httpx.Response(200, content=cover_bytes)
        )
        mock.get("https://openlibrary.org/search.json").mock(
            return_value=httpx.Response(
                200,
                json={
                    "docs": [
                        {
                            "key": "/works/OL1W",
                            "title": "Chainsaw Man, Vol. 1",
                            "author_name": ["Tatsuki Fujimoto"],
                            "cover_i": 11432953,
                            "isbn": ["9781974709939"],
                            "first_publish_year": 2019,
                            "publisher": ["Viz Media"],
                            "number_of_pages_median": 192,
                        }
                    ]
                },
            )
        )
        mock.get(
            "https://covers.openlibrary.org/b/id/11432953-L.jpg?default=false"
        ).mock(return_value=httpx.Response(200, content=cover_bytes))

        try:
            volumes = await service._enrich_volumes(
                database.get_manga("manga-csm-2"), canonical, force=True
            )
            # Second call with force=False reuses cached source records without new API calls.
            cached_volumes = await service._enrich_volumes(
                database.get_manga("manga-csm-2"), canonical, force=False
            )
        finally:
            await service.stop()

    assert len(volumes) == 1
    assert volumes[0]["data"]["artwork_source"] == "mangadex"
    assert volumes[0]["data"]["isbn"] == "9781974709939"
    assert volumes[0]["data"]["page_count"] == 192
    assert volumes[0]["data"]["publisher"] == "Viz Media"
    assert cached_volumes[0]["data"]["source_status"]["mangadex"]["state"] == "cached"
    assert (
        cached_volumes[0]["data"]["source_status"]["openlibrary"]["state"] == "cached"
    )


@pytest.mark.parametrize(
    ("title", "catalogued", "matches"),
    [
        ("Dragon Ball", "Dragon Ball Z, Vol. 1", False),
        ("Dragon Ball Z", "Dragon Ball, Vol. 1", False),
        ("Dragon Ball", "Dragon Ball, Vol. 1", True),
        # Spelling variants of the same title.
        ("SPY×FAMILY", "Spy x Family, Vol. 1", True),
        ("The Apothecary Diaries", "Apothecary diaries 1", True),
    ],
)
def test_openlibrary_takes_only_books_with_exactly_this_title(
    title, catalogued, matches
):
    volumes = normalize_openlibrary_volumes(
        [{"key": "/works/OL1W", "title": catalogued, "isbn": ["9781974709939"]}],
        {"title": title},
    )
    assert bool(volumes) is matches
