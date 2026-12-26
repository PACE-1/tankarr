from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from test_end_to_end_chain import TITLE, Chain, catalogue_work
from test_native_reader import seed_reader
from test_users import SCHEMA_16

from tankarr import catalogue_add
from tankarr.catalogue_add import CatalogueAdds
from tankarr.database import SCHEMA_VERSION, Database
from tankarr.failures import SourceUnreachable
from tankarr.providers.base import ProviderHTTP

RECORD = {"external_id": "1", "title": "Work 1", "status": "releasing"}


@pytest.fixture
def adds(tmp_path: Path) -> CatalogueAdds:
    """No lifespan runs, so nothing searches; a finished set-up is counted."""

    app, _database = seed_reader(tmp_path)
    service = app.state.service
    service.last_deletion_recovery = {"recovery_blocked": False}
    service.last_library_organization = {"organization_blocked": False}
    return app.state.catalogue_adds


def added(adds: CatalogueAdds) -> list[str]:
    return [
        item["source_id"]
        for item in adds.database.list_manga()
        if item["provider"] == "catalogue" and item["source_id"]
    ]


async def add(adds: CatalogueAdds) -> None:
    await adds.add(RECORD, "en", "all", search_now=True)
    await asyncio.gather(*adds.tasks, return_exceptions=True)


def test_a_crash_leaves_the_series_and_its_first_search_or_nothing(adds, monkeypatch):
    finished: list[dict] = []
    note = CatalogueAdds.note_setup

    def crash(self, *arguments, **values):
        note(self, *arguments, **values)
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as patch:
        patch.setattr(CatalogueAdds, "note_setup", crash)
        with pytest.raises(sqlite3.OperationalError):
            asyncio.run(add(adds))
    assert added(adds) == []

    # Tankarr stops after the series is there, before its search is done.
    async def stopped(_row: dict) -> None:
        raise asyncio.CancelledError

    async def finish(row: dict) -> None:
        finished.append(row)

    adds.set_up = stopped
    asyncio.run(add(adds))
    assert (added(adds), finished) == (["1"], [])

    async def restart() -> None:
        adds.set_up = finish
        for _ in range(2):  # the second start finds nothing left
            adds.start()
            await asyncio.gather(*adds.tasks)

    asyncio.run(restart())
    [row] = finished
    assert (row["catalogue_id"], row["monitor_new"], row["search"]) == ("1", 1, 1)
    assert added(adds) == ["1"]


def test_the_first_search_waits_for_the_catalogue(adds, monkeypatch):
    """Also after a restart, and it runs once."""

    monkeypatch.setattr(catalogue_add, "RETRY_SECONDS", (0.0,))
    tries, finished = [], []

    async def set_up(row: dict) -> None:
        tries.append(row["manga_id"])
        if len(tries) == 1:
            raise asyncio.CancelledError  # Tankarr stops
        if len(tries) < 5:
            raise SourceUnreachable("down")
        finished.append(row)

    adds.set_up = set_up
    asyncio.run(add(adds))

    async def restart() -> None:
        adds.start()
        adds.start()
        await asyncio.gather(*adds.tasks)

    asyncio.run(restart())
    assert (len(tries), len(finished)) == (5, 1)


def test_an_outage_after_the_add_only_delays_the_search(tmp_path: Path, monkeypatch):
    """The catalogue goes down before the identity is pinned, and Tankarr
    restarts during the outage."""

    monkeypatch.setattr(catalogue_add, "RETRY_SECONDS", (0.1,))
    monkeypatch.setattr(ProviderHTTP, "_retry_delay", lambda *_: 0.0)
    release = f"{TITLE} v02 (2021) (Digital)"
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.settings = {"wanted_search_enabled": False}
    chain.network.release(release, seeders=5)
    catalogue, refused, searches = chain.network.catalogue, [], []

    def down(request: httpx.Request) -> httpx.Response:
        refused.append(request)
        return httpx.Response(503)

    def waits() -> bool:
        with chain.database.connect() as connection:
            [left] = connection.execute("SELECT COUNT(*) FROM series_setup").fetchone()
        return bool(left)

    with chain.running():
        adds = chain.client.app.state.catalogue_adds
        start, adds.start = adds.start, lambda _ids: None
        chain.manga_id = chain.client.post(
            "/api/manga",
            json={
                "manga_id": "mb:377",
                "provider": "catalogue",
                "language": "en",
                "monitor_mode": "all",
                "series_unit": "volumes",
                "search_now": True,
            },
        ).json()["id"]
        chain.network.catalogue = down
        chain.client.portal.call(start, [chain.manga_id])
        chain.wait("a refused look-up", lambda: len(refused) > 8)
        assert waits()
    with chain.running():
        monitor = chain.client.app.state.monitor
        search = monitor.search_wanted_series

        async def counted(*arguments, **values):
            searches.append(arguments)
            return await search(*arguments, **values)

        monitor.search_wanted_series = counted
        before = len(refused)
        chain.wait("another look-up", lambda: len(refused) > before + 8)
        assert waits() and not searches
        chain.network.catalogue = catalogue
        chain.wait("the end of the set-up", lambda: not waits())
        chain.wait_for_status(release, "imported")
    assert (len(searches), chain.network.grabs) == (1, [release])


def test_the_upgrade_adds_an_empty_table(tmp_path: Path):
    path = tmp_path / "tankarr.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_16.read_text())
    database = Database(path)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert not connection.execute("SELECT 1 FROM series_setup").fetchall()
