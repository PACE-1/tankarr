from __future__ import annotations

import httpx
import pytest
import respx
from httpx import Response

from tankarr.config import Settings
from tankarr.qbittorrent import QBitTorrentClient, QBitTorrentError

BASE_URL = "http://qbittorrent.test"
INFO_HASH = "d83a5fd49f4a638c93f4e90b085b1415cc7212fd"
MAGNET = f"magnet:?xt=urn:btih:{INFO_HASH}&dn=Example"


def settings() -> Settings:
    return Settings(
        qbittorrent_url=BASE_URL,
        qbittorrent_username="tankarr",
        qbittorrent_password="test-password",
        qbittorrent_category="tankarr",
        qbittorrent_save_path="/data/downloads/tankarr",
    )


def mock_session() -> None:
    respx.post(f"{BASE_URL}/api/v2/auth/login").mock(
        return_value=Response(200, text="Ok.")
    )
    respx.get(f"{BASE_URL}/api/v2/torrents/categories").mock(
        return_value=Response(
            200,
            json={"tankarr": {"savePath": "/data/downloads/tankarr"}},
        )
    )


@pytest.mark.asyncio
@respx.mock
async def test_add_magnet_accepts_qbittorrent_json_success_response():
    mock_session()
    added = respx.post(f"{BASE_URL}/api/v2/torrents/add").mock(
        return_value=Response(
            200,
            json={
                "added_torrent_ids": [INFO_HASH],
                "failure_count": 0,
                "pending_count": 0,
                "success_count": 1,
            },
        )
    )

    await QBitTorrentClient(settings()).add_magnet(
        MAGNET,
        release_id=f"10-{INFO_HASH}",
        expected_hash=INFO_HASH,
        paused=True,
    )

    assert added.called
    assert b"stopped=true" in added.calls[0].request.content


@pytest.mark.asyncio
@respx.mock
async def test_add_magnet_rejects_json_success_for_a_different_hash():
    mock_session()
    respx.post(f"{BASE_URL}/api/v2/torrents/add").mock(
        return_value=Response(
            200,
            json={
                "added_torrent_ids": ["a" * 40],
                "failure_count": 0,
                "success_count": 1,
            },
        )
    )

    with pytest.raises(QBitTorrentError, match="rejected the magnet"):
        await QBitTorrentClient(settings()).add_magnet(
            MAGNET,
            release_id=f"10-{INFO_HASH}",
            expected_hash=INFO_HASH,
            paused=True,
        )


@pytest.mark.asyncio
@respx.mock
async def test_one_login_serves_many_calls_and_a_403_logs_in_again():
    login = respx.post(f"{BASE_URL}/api/v2/auth/login").mock(
        return_value=Response(200, text="Ok.")
    )
    info = respx.get(f"{BASE_URL}/api/v2/torrents/info").mock(
        return_value=Response(200, json=[])
    )
    client = QBitTorrentClient(settings())
    assert await client.list_category_torrents() == []
    assert await client.list_category_torrents() == []
    assert login.call_count == 1
    # The SID expired: the failing call is reported, the next one logs in again.
    info.mock(return_value=Response(403, text="Forbidden"))
    with pytest.raises(httpx.HTTPStatusError):
        await client.list_category_torrents()
    info.mock(return_value=Response(200, json=[]))
    assert await client.list_category_torrents() == []
    assert login.call_count == 2
    await client.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_torrents_info_asks_for_many_hashes_in_few_requests(monkeypatch):
    import tankarr.qbittorrent as qbittorrent

    monkeypatch.setattr(qbittorrent, "TORRENTS_INFO_BATCH", 2)
    mock_session()
    hashes = [f"{index:040x}" for index in range(1, 4)]
    asked: list[str] = []

    def answer(request):
        requested = request.url.params["hashes"].split("|")
        asked.append(request.url.params["hashes"])
        return Response(
            200,
            json=[
                # qBittorrent may answer in upper case; other hashes are ignored.
                {"hash": value.upper(), "category": "other", "state": "uploading"}
                for value in requested
                if value != hashes[1]
            ]
            + [{"hash": "f" * 40, "category": "tankarr"}, "not a torrent"],
        )

    respx.get(f"{BASE_URL}/api/v2/torrents/info").mock(side_effect=answer)
    found = await QBitTorrentClient(settings()).torrents_info(
        [hashes[0].upper(), *hashes, hashes[0]]
    )
    assert asked == [f"{hashes[0]}|{hashes[1]}", hashes[2]]
    assert set(found) == {hashes[0], hashes[2]}
    assert found[hashes[0]] == [
        {"hash": hashes[0].upper(), "category": "other", "state": "uploading"}
    ]


@pytest.mark.asyncio
@respx.mock
async def test_torrents_info_rejects_an_invalid_answer():
    mock_session()
    respx.get(f"{BASE_URL}/api/v2/torrents/info").mock(
        return_value=Response(200, json={"error": "no"})
    )
    with pytest.raises(QBitTorrentError, match="invalid torrent list"):
        await QBitTorrentClient(settings()).torrents_info([INFO_HASH])
