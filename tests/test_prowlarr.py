from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.prowlarr import ProwlarrClient, ProwlarrError

BASE_URL = "http://prowlarr.test"
INFO_HASH = "d83a5fd49f4a638c93f4e90b085b1415cc7212fd"
MAGNET = f"magnet:?xt=urn:btih:{INFO_HASH}&dn=Example"

INDEXERS = [
    {
        "id": 10,
        "name": "Nyaa.si",
        "enable": True,
        "protocol": "torrent",
        "priority": 15,
        "capabilities": {
            "categories": [
                {
                    "id": 7000,
                    "name": "Books",
                    "subCategories": [
                        {"id": 7020, "name": "Books/EBook", "subCategories": []},
                        {"id": 7030, "name": "Books/Comics", "subCategories": []},
                    ],
                },
                {
                    "id": 156719,
                    "name": "Literature - English-translated",
                    "subCategories": [],
                },
            ]
        },
    },
    {
        "id": 11,
        "name": "Movies only",
        "enable": True,
        "protocol": "torrent",
        "priority": 20,
        "capabilities": {
            "categories": [{"id": 2000, "name": "Movies", "subCategories": []}]
        },
    },
    {
        "id": 12,
        "name": "Disabled books",
        "enable": False,
        "protocol": "usenet",
        "priority": 10,
        "capabilities": {
            "categories": [{"id": 7030, "name": "Books/Comics", "subCategories": []}]
        },
    },
]


@pytest.mark.asyncio
@respx.mock
async def test_probe_discovers_only_book_and_comic_capabilities():
    status = respx.get(f"{BASE_URL}/api/v1/system/status").mock(
        return_value=Response(
            200, json={"version": "2.5.2", "instanceName": "Prowlarr"}
        )
    )
    indexers = respx.get(f"{BASE_URL}/api/v1/indexer").mock(
        return_value=Response(200, json=INDEXERS)
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="0123456789abcdef0123456789abcdef",
    )

    result = await ProwlarrClient(settings).probe()

    assert status.called and indexers.called
    assert status.calls[0].request.headers["x-api-key"] == settings.prowlarr_api_key
    assert result["version"] == "2.5.2"
    assert result["enabled_indexers"] == 2
    assert result["compatible_indexers"] == 1
    assert [item["name"] for item in result["indexers"]] == [
        "Nyaa.si",
        "Movies only",
        "Disabled books",
    ]
    assert [item["selected"] for item in result["indexers"]] == [True, False, False]
    assert {item["id"] for item in result["categories"]} == {
        7000,
        7020,
        7030,
        156719,
    }
    assert next(item for item in result["categories"] if item["id"] == 7030) == {
        "id": 7030,
        "name": "Comics",
        "indexer_ids": [10, 12],
        "selected": True,
    }


def mock_indexers(*indexers: dict, status: list[dict] | None = None):
    """What every search also reads: indexer priorities and outages."""

    respx.get(f"{BASE_URL}/api/v1/indexer").mock(
        return_value=Response(
            200,
            json=list(indexers)
            or [{"id": 10, "name": "Nyaa.si", "enable": True, "priority": 15}],
        )
    )
    respx.get(f"{BASE_URL}/api/v1/indexerstatus").mock(
        return_value=Response(200, json=status or [])
    )


@pytest.mark.asyncio
@respx.mock
async def test_probe_preserves_an_explicit_indexer_selection():
    respx.get(f"{BASE_URL}/api/v1/system/status").mock(
        return_value=Response(200, json={"version": "2.5.2"})
    )
    respx.get(f"{BASE_URL}/api/v1/indexer").mock(
        return_value=Response(200, json=INDEXERS)
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="0123456789abcdef0123456789abcdef",
        prowlarr_indexer_ids="12",
        prowlarr_categories="156719",
    )

    result = await ProwlarrClient(settings).probe()

    selected = [item["id"] for item in result["indexers"] if item["selected"]]
    assert selected == [12]
    selected_categories = [
        item["id"] for item in result["categories"] if item["selected"]
    ]
    assert selected_categories == [156719]


@pytest.mark.asyncio
@respx.mock
async def test_probe_reports_api_key_rejection_without_leaking_it():
    respx.get(f"{BASE_URL}/api/v1/system/status").mock(
        return_value=Response(401, json={"message": "Unauthorized"})
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="secret-api-key-value",
    )

    with pytest.raises(ProwlarrError, match="rejected the API key") as caught:
        await ProwlarrClient(settings).probe()

    assert settings.prowlarr_api_key not in str(caught.value)


@pytest.mark.asyncio
async def test_probe_requires_an_enabled_configuration():
    settings = Settings(prowlarr_enabled=False)

    with pytest.raises(ProwlarrError, match="disabled"):
        await ProwlarrClient(settings).probe()


@pytest.mark.parametrize(
    ("title", "categories", "expected"),
    [
        ("One Piece 1191 [JP]", ["Books/Comics"], True),
        ("[超RAW] ONE PIECE 第2巻", ["Books/Comics"], True),
        ("Example v01", ["Literature - Raw"], True),
        ("Example v01 [Digital]", ["Books/Comics"], False),
        ("Raw Hero v01 [Digital]", ["Books/Comics"], False),
    ],
)
def test_explicit_non_english_release_evidence_is_filtered_before_download(
    title: str, categories: list[str], expected: bool
):
    assert ProwlarrClient._clearly_non_english_release(title, categories) is expected


@pytest.mark.parametrize(
    "markers",
    [
        {"tags": ["raw"]},
        {"tags": [{"name": "Raw"}]},
        {"indexerFlags": ["raw"]},
        {"tags": ["trusted"]},
    ],
)
def test_indexer_raw_tags_are_used_as_language_evidence(markers):
    client = ProwlarrClient(Settings())
    raw = {
        "protocol": "torrent",
        "title": "Fixture v01 [Digital]",
        "indexerId": 10,
        "indexer": "Fixture indexer",
        "infoHash": INFO_HASH,
        "magnetUrl": MAGNET,
        "categories": [{"id": 7030, "name": "Books/Comics"}],
        **markers,
    }
    result = client._normalize_release(raw, "Fixture", "en")
    assert (result is None) == (markers != {"tags": ["trusted"]})


@pytest.mark.parametrize("title", ["Mr & Mrs X 001", "Mr &amp;amp; Mrs X 001"])
def test_an_escaped_name_is_read_as_it_was_written(title):
    raw = {
        "protocol": "torrent",
        "title": title,
        "indexerId": 10,
        "indexer": "Fixture indexer",
        "infoHash": INFO_HASH,
        "magnetUrl": MAGNET,
        "categories": [{"id": 7030, "name": "Books/Comics"}],
    }
    result = ProwlarrClient(Settings())._normalize_release(raw, "Mr Mrs X", "en")
    assert result["title"] == "Mr & Mrs X 001"


@respx.mock
def test_settings_endpoint_probes_unsaved_prowlarr_configuration(tmp_path):
    internal_url = "http://prowlarr"
    respx.get(f"{internal_url}/api/v1/system/status").mock(
        return_value=Response(200, json={"version": "2.5.2"})
    )
    respx.get(f"{internal_url}/api/v1/indexer").mock(
        return_value=Response(200, json=INDEXERS)
    )
    settings = Settings(
        host="127.0.0.1",
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
    )
    identity = "0123456789abcdef0123456789abcdef"
    settings.data_dir.mkdir(parents=True)
    settings.library_dir.mkdir(parents=True)
    (settings.data_dir / ".tankarr-library-id").write_text(
        f"{identity}\n", encoding="utf-8"
    )
    (settings.library_dir / ".tankarr-library-id").write_text(
        f"{identity}\n", encoding="utf-8"
    )

    with TestClient(create_app(settings)) as client:
        response = client.post(
            "/api/settings/test/prowlarr",
            json={
                "prowlarr_enabled": "true",
                "prowlarr_url": internal_url,
                "prowlarr_api_key": "0123456789abcdef0123456789abcdef",
                "prowlarr_indexer_ids": "10",
                "prowlarr_categories": "7000,7030",
            },
        )

    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert response.json()["compatible_indexers"] == 1
    assert settings.prowlarr_enabled is False
    assert settings.prowlarr_api_key is None


@pytest.mark.asyncio
@respx.mock
async def test_search_uses_selected_indexers_and_normalizes_torrent_results():
    mock_indexers()
    route = respx.get(f"{BASE_URL}/api/v1/search").mock(
        return_value=Response(
            200,
            json=[
                {
                    "guid": MAGNET,
                    "protocol": "torrent",
                    "infoHash": INFO_HASH,
                    "indexerId": 10,
                    "indexer": "Nyaa.si",
                    "title": "The Legend of Kamui v01-02",
                    "categories": [{"id": 7030, "name": "Books/Comics"}],
                    "size": 1024,
                    "seeders": 19,
                    "leechers": 2,
                    "grabs": 727,
                    "publishDate": "2025-12-13T18:15:00Z",
                    "infoUrl": "https://nyaa.si/view/2053711",
                    "indexerFlags": ["freeleech"],
                },
                {
                    "guid": "https://usenet.invalid/release",
                    "protocol": "usenet",
                    "infoHash": INFO_HASH,
                    "indexerId": 10,
                    "indexer": "Unsupported usenet",
                    "title": "Ignored",
                    "categories": [{"id": 7030, "name": "Books/Comics"}],
                },
            ],
        )
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="secret-api-key",
        prowlarr_indexer_ids="10",
        prowlarr_categories="7030",
    )

    result = await ProwlarrClient(settings).search("Legend of Kamui", limit=25)

    assert len(result) == 1
    assert result[0]["provider"] == "prowlarr"
    assert result[0]["indexer"] == "Nyaa.si"
    assert result[0]["indexer_priority"] == 15
    assert result[0]["id"] == f"10-{INFO_HASH}"
    assert result[0]["volume"] == "1-2"
    assert result[0]["download_ref"] == MAGNET
    assert "secret-api-key" not in json.dumps(result)
    parameters = route.calls[0].request.url.params
    assert parameters.get_list("indexerIds") == ["10"]
    assert parameters.get_list("categories") == ["7030"]
    assert parameters["type"] == "search"


@pytest.mark.asyncio
@respx.mock
async def test_search_strips_api_key_and_resolves_prowlarr_magnet_redirect():
    mock_indexers()
    proxy_url = f"{BASE_URL}/10/download?apikey=secret-api-key&link=opaque&file=Example"
    respx.get(f"{BASE_URL}/api/v1/search").mock(
        return_value=Response(
            200,
            json=[
                {
                    "guid": "https://tracker.invalid/details/1",
                    "magnetUrl": proxy_url,
                    "protocol": "torrent",
                    "infoHash": INFO_HASH,
                    "indexerId": 10,
                    "indexer": "Private tracker",
                    "title": "Example v01",
                    "categories": [{"id": 7030, "name": "Books/Comics"}],
                }
            ],
        )
    )
    download = respx.get(f"{BASE_URL}/10/download?link=opaque&file=Example").mock(
        return_value=Response(301, headers={"Location": MAGNET})
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="secret-api-key",
        prowlarr_indexer_ids="10",
        prowlarr_categories="7030",
    )
    client = ProwlarrClient(settings)

    result = await client.search("Example")
    kind, payload = await client.resolve_download(
        result[0]["download_ref"], result[0]["info_hash"]
    )

    assert "apikey" not in result[0]["download_ref"].casefold()
    assert kind == "magnet"
    assert payload == MAGNET
    assert download.called
    assert download.calls[0].request.headers["x-api-key"] == "secret-api-key"


def torrent(number: int, **extra) -> dict:
    return {
        "protocol": "torrent",
        "infoHash": f"{number:040x}",
        "magnetUrl": f"magnet:?xt=urn:btih:{number:040x}",
        "indexerId": 10,
        "indexer": "Nyaa.si",
        "title": f"Example v{number:02d}",
        "categories": [{"id": 7030, "name": "Books/Comics"}],
        "seeders": 50,
        **extra,
    }


def nzb(number: int, **extra) -> dict:
    return {
        "protocol": "usenet",
        "guid": f"https://usenet.invalid/{number}",
        "downloadUrl": f"{BASE_URL}/12/download?link={number}",
        "indexerId": 12,
        "indexer": "Usenet",
        "title": f"Example v{number:02d}",
        "categories": [{"id": 7030, "name": "Books/Comics"}],
        **extra,
    }


def searching(results: list[dict]) -> ProwlarrClient:
    respx.get(f"{BASE_URL}/api/v1/search").mock(
        return_value=Response(200, json=results)
    )
    return ProwlarrClient(
        Settings(
            prowlarr_enabled=True,
            prowlarr_url=BASE_URL,
            prowlarr_api_key="secret-api-key",
            prowlarr_categories="7030",
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_the_result_limit_does_not_cut_usenet_first():
    mock_indexers()
    client = searching(
        [torrent(n) for n in range(1, 81)] + [nzb(n) for n in range(1, 35)]
    )
    result = await client.search("Example", limit=75)
    protocols = [item["protocol"] for item in result]
    assert protocols.count("usenet") == 34
    assert protocols.count("torrent") == 75
    assert result.discarded == {"over the result limit": 5}


@pytest.mark.asyncio
@respx.mock
async def test_a_magnet_supplies_the_hash_and_every_refusal_is_counted():
    mock_indexers()
    link = {"magnetUrl": None, "downloadUrl": f"{BASE_URL}/10/download?link=x"}
    client = searching(
        [
            torrent(1, infoHash=None),
            torrent(2, infoHash=None, **link),
            torrent(3, title="Example v03 [JP]"),
            torrent(4, categories=[{"id": 7010, "name": "Magazines"}]),
            torrent(1),
            "not a release",
        ]
    )
    result = await client.search("Example")
    assert [item["info_hash"] for item in result] == [f"{1:040x}"]
    assert result.received == 6
    assert result.discarded == {
        "torrent without an info hash or magnet link": 1,
        "not in English": 1,
        "outside the selected categories": 1,
        "duplicate of another result": 1,
        "unreadable result": 1,
    }


@pytest.mark.asyncio
@respx.mock
async def test_indexer_priority_comes_from_the_indexer_list():
    mock_indexers(
        {"id": 10, "name": "Nyaa.si", "enable": True, "priority": 40},
        {"id": 12, "name": "Usenet", "enable": True, "priority": 5},
    )
    # Prowlarr sends no priority with a result; a field of that name is ignored.
    client = searching([torrent(1, indexerPriority=1), nzb(1)])
    result = await client.search("Example")
    assert [(item["protocol"], item["indexer_priority"]) for item in result] == [
        ("usenet", 5),
        ("torrent", 40),
    ]


@pytest.mark.asyncio
@respx.mock
async def test_an_indexer_outage_is_not_an_empty_answer():
    now = datetime.now(UTC)
    outage = {
        "indexerId": 10,
        "disabledTill": (now + timedelta(hours=1)).isoformat(),
        "mostRecentFailure": (now - timedelta(minutes=5)).isoformat(),
        "initialFailure": (now - timedelta(hours=2)).isoformat(),
    }
    both = (
        {"id": 10, "name": "Nyaa.si", "enable": True, "priority": 25},
        {"id": 12, "name": "Usenet", "enable": True, "priority": 25},
    )
    mock_indexers(*both, status=[outage])
    result = await searching([]).search("Example")
    assert result == [] and result.unavailable == ["Nyaa.si"]

    # An indexer that has been dead for weeks does not keep the answer open.
    old = {**outage, "initialFailure": (now - timedelta(days=30)).isoformat()}
    mock_indexers(*both, status=[old])
    assert (await searching([]).search("Example")).unavailable == []

    # Recovered: Prowlarr keeps the row, without a suspension.
    mock_indexers(*both, status=[{**outage, "disabledTill": None}])
    assert (await searching([]).search("Example")).unavailable == []

    mock_indexers(both[0], status=[old])
    with pytest.raises(ProwlarrError, match="No indexer could answer.*Nyaa.si"):
        await searching([]).search("Example")


def answering_apart(**answers) -> ProwlarrClient:
    """Two indexers, 10 and 12: each its results, or the error it ends in."""

    mock_indexers(
        {"id": 10, "name": "Quick", "enable": True, "priority": 40},
        {"id": 12, "name": "Slow", "enable": True, "priority": 5},
    )

    def answer(request):
        [indexer] = request.url.params.get_list("indexerIds")
        result = answers[f"on_{indexer}"]
        if isinstance(result, list):
            return Response(200, json=result)
        if isinstance(result, int):
            return Response(result)
        raise result

    respx.get(f"{BASE_URL}/api/v1/search").mock(side_effect=answer)
    return ProwlarrClient(
        Settings(
            prowlarr_enabled=True,
            prowlarr_url=BASE_URL,
            prowlarr_api_key="secret-api-key",
            prowlarr_categories="7030",
        )
    )


@pytest.mark.asyncio
@respx.mock
@pytest.mark.parametrize("failure", [httpx.ReadTimeout("slow"), 400, 500])
async def test_a_slow_indexer_costs_its_own_results_only(failure):
    client = answering_apart(on_10=[torrent(1)], on_12=failure)

    found = await client.search("Example")
    assert [item["title"] for item in found] == ["Example v01"]
    assert found.unavailable == ["Slow"]

    page = await client.latest()
    assert [item["title"] for item in page.releases] == ["Example v01"]
    assert page.unavailable == {12}


@pytest.mark.asyncio
@respx.mock
async def test_a_search_no_indexer_answers_is_an_error_with_its_cause():
    client = answering_apart(on_10=401, on_12=httpx.ReadTimeout("slow"))
    for ask in (lambda: client.search("Example"), client.latest):
        with pytest.raises(ProwlarrError, match="Slow.*Quick.*ReadTimeout.*API key"):
            await ask()


@pytest.mark.asyncio
@respx.mock
async def test_the_preferred_indexer_supplies_what_several_have():
    client = answering_apart(
        on_10=[torrent(1)], on_12=[torrent(1, indexerId=12, indexer="Slow")]
    )
    found = await client.search("Example")
    assert [item["indexer_id"] for item in found] == [12]
    assert found.discarded == {"duplicate of another result": 1}


@pytest.mark.asyncio
@respx.mock
async def test_an_indexer_refusal_is_not_called_a_rejected_api_key():
    mock_indexers()
    proxy_url = f"{BASE_URL}/10/download?apikey=secret-api-key&link=opaque&file=Example"
    respx.get(f"{BASE_URL}/api/v1/search").mock(
        return_value=Response(
            200,
            json=[
                {
                    "guid": "https://tracker.invalid/details/1",
                    "magnetUrl": proxy_url,
                    "protocol": "torrent",
                    "infoHash": INFO_HASH,
                    "indexerId": 10,
                    "indexer": "Private tracker",
                    "title": "Example v01",
                    "categories": [{"id": 7030, "name": "Books/Comics"}],
                }
            ],
        )
    )
    download = respx.get(f"{BASE_URL}/10/download?link=opaque&file=Example").mock(
        return_value=Response(403)
    )
    settings = Settings(
        prowlarr_enabled=True,
        prowlarr_url=BASE_URL,
        prowlarr_api_key="secret-api-key",
        prowlarr_indexer_ids="10",
        prowlarr_categories="7030",
    )
    client = ProwlarrClient(settings)

    result = await client.search("Example")
    with pytest.raises(ProwlarrError, match="indexer refused") as caught:
        await client.resolve_download(result[0]["download_ref"], result[0]["info_hash"])
    assert "API key" not in str(caught.value)
    assert download.called
