"""An unreachable MyAnimeList is skipped for a while, not waited for again."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tankarr.metadata import myanimelist
from tankarr.metadata.myanimelist import MyAnimeListMetadataSource
from tankarr.providers.base import ProviderUnavailableError


def source():
    return MyAnimeListMetadataSource(SimpleNamespace(request_timeout_seconds=30))


def test_connect_timeout_is_short():
    client = source().api._client
    assert client.timeout.connect == myanimelist.CONNECT_TIMEOUT_SECONDS
    assert client.timeout.read == 30


@pytest.mark.asyncio
async def test_one_failure_pauses_the_source_for_every_series(monkeypatch):
    mal = source()
    mal.api.request = AsyncMock(side_effect=ProviderUnavailableError("down"))
    with pytest.raises(ProviderUnavailableError):
        await mal.get_series("145")
    assert mal.unavailable_reason and "skipped for 10 more minutes" in (
        mal.unavailable_reason
    )
    assert mal.status()["unavailable_reason"] == mal.unavailable_reason
    with pytest.raises(ProviderUnavailableError):
        await mal.get_series("146")
    assert mal.api.request.await_count == 1

    # Once the pause is over the source is asked again.
    clock = myanimelist.time.monotonic() + myanimelist.PAUSE_SECONDS + 1
    monkeypatch.setattr(myanimelist.time, "monotonic", lambda: clock)
    assert mal.unavailable_reason is None
    mal.api.request = AsyncMock(
        return_value=SimpleNamespace(json=lambda: {"data": {"mal_id": 145}})
    )
    await mal.get_series("145")
    assert mal.paused_until == 0.0
