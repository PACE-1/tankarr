from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_end_to_end_chain import TITLE, Chain, catalogue_work
from test_native_reader import seed_reader
from test_users import LOGIN, READER, SCHEMA_16, add_reader, sign_in

from tankarr import catalogue_add, pending_releases
from tankarr.catalogue_add import CatalogueAdds
from tankarr.database import SCHEMA_VERSION, Database
from tankarr.failures import SourceUnreachable
from tankarr.providers.base import ProviderHTTP
from tankarr.quality_profile import QualityProfile
from tankarr.requests import MAX_COVERED, MAX_OPEN
from tankarr.service import TankarrService
from tankarr.users import clean_text

SECOND = {"username": "second", "password": "reader-password"}


class Catalogue:
    """MangaBaka, as far as asking for a title needs it."""

    name = "mangabaka"
    label = "MangaBaka"

    def __init__(self) -> None:
        self.down = False
        self.merged: dict[str, str] = {}
        self.ratings: dict[str, str | None] = {"66": "erotica", "67": None}

    async def get_series(self, external_id: str) -> dict:
        if self.down:
            raise RuntimeError("http://catalogue.internal/v1 is down")
        if external_id == "404":
            request = httpx.Request("GET", "http://catalogue.internal/v1/404")
            httpx.Response(404, request=request).raise_for_status()
        external_id = self.merged.get(external_id, external_id)
        return {
            "external_id": external_id,
            "title": f"Work {external_id}",
            "status": "releasing",
            "volume_count": 3,
            "content_rating": self.ratings.get(external_id, "safe"),
        }

    async def search_series(self, _query: str, limit: int) -> list[dict]:
        return [await self.get_series(number) for number in ("1", "66", "377")]


class Site:
    """An installation with an administrator and two requesters. No lifespan
    runs, so nothing searches; the set-up of a series is only counted."""

    def __init__(self, tmp_path: Path, monkeypatch):
        self.app, self.database = seed_reader(tmp_path)
        settings = self.app.state.settings
        settings.auth_username, settings.auth_password = LOGIN.values()
        self.service: TankarrService = self.app.state.service
        self.service.last_deletion_recovery = {"recovery_blocked": False}
        self.service.last_library_organization = {"organization_blocked": False}
        self.requests = self.app.state.requests
        self.catalogue = Catalogue()
        monkeypatch.setattr(self.app.state.metadata, "sources", [self.catalogue])
        self.set_up: list[dict] = []

        async def set_up(row: dict) -> None:
            self.set_up.append(row)

        self.requests.adds.set_up = set_up
        self.admin = sign_in(self.app, LOGIN)
        self.reader_path = add_reader(self.admin)
        self.admin.post("/api/users", json=SECOND)
        self.reader = sign_in(self.app, READER)
        self.second = sign_in(self.app, SECOND)

    def ask(self, client: TestClient, number: int | str = 1, status=201, **wish):
        answer = client.post("/api/requests", json={"title_id": f"mb:{number}", **wish})
        assert answer.status_code == status, answer.text
        return answer.json()

    def queue(self) -> list[dict]:
        return self.admin.get("/api/requests/queue").json()["open"]

    def answer(self, verb: str, number: int, *ids: int, status=200, **choice):
        reply = self.admin.post(
            f"/api/requests/queue/{number}/{verb}",
            json={"request_ids": list(ids), **choice},
        )
        assert reply.status_code == status, reply.text
        return reply.json()

    def states(self, client: TestClient) -> list[str]:
        rows = client.get("/api/requests").json()["requests"]
        return [row["state"] for row in rows]

    def series(self) -> list[dict]:
        return [
            item
            for item in self.database.list_manga()
            if item["provider"] == "catalogue" and item["source_id"]
        ]

    def sync(self) -> None:
        asyncio.run(self.requests.sync())

    def own(self, manga_id: str, volume: str) -> None:
        """A volume of the series arrives."""

        self.database.upsert_chapters(
            manga_id,
            [
                {
                    "id": f"{manga_id}-{volume}",
                    "manga_id": manga_id,
                    "volume": volume,
                    "chapter": None,
                    "title": "",
                    "language": "en",
                    "provider": "local",
                    "groups": [],
                    "source_url": "",
                    "release_unit": "volume",
                }
            ],
        )
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET downloaded=1, updated_at=?, "
                "library_path=? WHERE id=?",
                (f"2999-01-0{volume}", f"{volume}.cbz", f"{manga_id}-{volume}"),
            )
        self.sync()


@pytest.fixture
def site(tmp_path: Path, monkeypatch) -> Site:
    return Site(tmp_path, monkeypatch)


def test_two_people_and_one_series(site):
    first = site.ask(site.reader, scope="volumes", volumes=[2, 1, 2], note="please\n")
    assert (first["state"], first["volumes"], first["note"]) == (
        "pending",
        [1, 2],
        "please",
    )
    second = site.ask(site.second, scope="volumes", volumes=[3])
    [group] = site.queue()
    assert [row["username"] for row in group["requests"]] == ["reader", "second"]
    assert (group["monitor_mode"], group["volumes"]) == ("none", [1, 2, 3])

    done = site.answer("approve", 1, first["id"], second["id"], series_unit="volumes")
    [series] = site.series()
    assert series["id"] == done["library_manga_id"]
    assert (series["monitor_mode"], series["series_unit_override"]) == (
        "none",
        "volumes",
    )
    overrides = site.database.list_volume_monitor_overrides(series["id"])
    assert [row["volume_key"] for row in overrides] == ["1", "2", "3"]
    # A search for the chosen volumes starts, also without a monitored backlog.
    [row] = site.set_up
    assert (row["manga_id"], row["catalogue_id"], row["search"]) == (
        series["id"],
        "1",
        1,
    )
    assert site.states(site.reader) == site.states(site.second) == ["approved"]
    assert site.queue() == []

    site.own(series["id"], "1")
    assert site.states(site.reader) == ["partly_available"]
    assert site.states(site.second) == ["approved"]
    site.own(series["id"], "2")
    assert site.states(site.reader) == ["available"]
    # A file that goes away again shows as well.
    with site.database.connect() as connection:
        connection.execute("UPDATE chapter_release SET downloaded=0 WHERE volume='2'")
    site.sync()
    assert site.states(site.reader) == ["partly_available"]


def test_the_administrator_chooses_how_it_is_added(site):
    profile = site.database.save_quality_profile(
        QualityProfile(name="Books", sources=[{"kind": "usenet"}])
    )
    request = site.ask(site.reader)
    assert site.queue()[0]["monitor_mode"] == "all"
    site.answer("approve", 1, request["id"], quality_profile_id=999, status=409)
    assert site.series() == [] and len(site.queue()) == 1
    site.answer(
        "approve",
        1,
        request["id"],
        monitor_mode="future",
        quality_profile_id=profile,
    )
    [series] = site.series()
    assert series["monitor_mode"] == "future"
    assert series["quality_profile_id"] == profile
    answered = site.admin.get("/api/requests/queue").json()["answered"]
    assert [row["username"] for row in answered] == ["reader"]


def test_two_administrators_approve_at_the_same_moment(site):
    request = site.ask(site.reader)
    other = sign_in(site.app, LOGIN)
    body = {"request_ids": [request["id"]]}

    async def approve() -> list[int]:
        clients = [
            httpx.AsyncClient(
                transport=httpx.ASGITransport(site.app),
                base_url="http://testserver",
                cookies=dict(client.cookies),
            )
            for client in (site.admin, other)
        ]
        answers = await asyncio.gather(
            *(
                client.post("/api/requests/queue/1/approve", json=body)
                for client in clients
            )
        )
        await asyncio.gather(*site.requests.adds.tasks)
        return sorted(answer.status_code for answer in answers)

    codes = asyncio.run(approve())
    assert codes == [200, 409]
    assert len(site.series()) == len(site.set_up) == 1


def test_a_crash_leaves_all_of_an_approval_or_nothing(site, monkeypatch):
    request = site.ask(site.reader)
    note = CatalogueAdds.note_setup

    def crash(self, *arguments, **values):
        note(self, *arguments, **values)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(CatalogueAdds, "note_setup", crash)
    with pytest.raises(sqlite3.OperationalError):
        site.answer("approve", 1, request["id"])
    assert site.series() == []
    assert site.states(site.reader) == ["pending"]
    monkeypatch.undo()
    monkeypatch.setattr(site.app.state.metadata, "sources", [site.catalogue])

    # Tankarr stops after the series is there, before its search is done.
    async def stopped(_row: dict) -> None:
        raise asyncio.CancelledError

    finish, site.requests.adds.set_up = site.requests.adds.set_up, stopped
    site.answer("approve", 1, request["id"])
    assert (len(site.series()), site.set_up) == (1, [])

    async def restart() -> None:
        adds = site.requests.adds
        adds.set_up = finish
        for _ in range(2):  # the second start finds nothing left
            adds.start()
            await asyncio.gather(*adds.tasks)

    asyncio.run(restart())
    assert [row["search"] for row in site.set_up] == [1]
    assert len(site.series()) == 1


def test_the_first_search_waits_for_the_catalogue(site, monkeypatch):
    """Also after a restart, and it runs once."""

    monkeypatch.setattr(catalogue_add, "RETRY_SECONDS", (0.0,))
    adds = site.requests.adds
    finish, tries = adds.set_up, []

    async def set_up(row: dict) -> None:
        tries.append(row["manga_id"])
        if len(tries) == 1:
            raise asyncio.CancelledError  # Tankarr stops
        if len(tries) < 5:
            raise SourceUnreachable("down")
        await finish(row)

    adds.set_up = set_up
    request = site.ask(site.reader)
    site.answer("approve", 1, request["id"])

    async def restart() -> None:
        adds.start()
        adds.start()  # and somebody approves more of it meanwhile
        await asyncio.gather(*adds.tasks)

    asyncio.run(restart())
    assert (len(tries), len(site.set_up)) == (5, 1)


def test_the_library_covers_a_title_once_for_each_wish(site):
    first = site.ask(site.reader, scope="volumes", volumes=[1, 2])
    manga_id = site.answer("approve", 1, first["id"])["library_manga_id"]
    again = {"detail": "You already requested this title"}
    assert site.ask(site.reader, scope="volumes", volumes=[2], status=409) == again
    site.answer("approve", 1, site.ask(site.reader)["id"])
    assert site.ask(site.reader, status=409) == again
    assert site.ask(site.reader, scope="volumes", volumes=[3], status=409) == again

    site.own(manga_id, "1")
    # Somebody else's request is their first, and shows at once what is there.
    second = site.ask(site.second, scope="volumes", volumes=[1, 2])
    assert second["state"] == "partly_available"
    assert site.ask(site.second, scope="volumes", volumes=[1, 2], status=409) == again
    assert site.ask(site.second, scope="volumes", volumes=[3])["state"] == "approved"
    assert len(site.states(site.reader)) == len(site.states(site.second)) == 2


def test_requests_that_the_library_covers_have_an_end(site):
    site.answer("approve", 1, site.ask(site.reader)["id"])
    for volume in range(1, MAX_COVERED + 1):
        site.ask(site.second, scope="volumes", volumes=[volume])
    site.ask(site.second, scope="volumes", volumes=[MAX_COVERED + 1], status=409)


def test_an_unknown_title_is_not_an_outage(site):
    unknown = site.ask(site.reader, 404, status=404)
    # Nothing tells it apart from a title that is hidden from this user.
    assert unknown == site.ask(site.reader, "x", status=404)
    assert unknown == {"detail": "Title not found"}
    site.catalogue.down = True
    site.ask(site.reader, 404, status=502)


def test_a_language_that_is_off(site):
    detail = site.ask(site.reader, language="fr", status=400)["detail"]
    assert detail == "Requests in this language are not possible"
    assert "Settings" in site.ask(site.admin, language="fr", status=400)["detail"]


def test_a_request_for_a_series_in_the_library_extends_it(site):
    first = site.ask(site.reader, scope="volumes", volumes=[1])
    manga_id = site.answer("approve", 1, first["id"])["library_manga_id"]
    # It already looks for this volume, so there is nothing to approve.
    assert site.ask(site.second, scope="volumes", volumes=[1])["state"] == "approved"
    more = site.ask(site.reader)
    assert more["state"] == "pending"
    site.ask(site.reader, status=409)
    site.sync()  # an extension is not mistaken for a title added by hand
    [group] = site.queue()
    assert group["library_manga_id"] == manga_id
    assert site.answer("approve", 1, more["id"])["library_manga_id"] == manga_id
    [series] = site.series()
    assert series["monitor_mode"] == "all"
    assert [row["catalogue_id"] for row in site.set_up] == ["1", None]

    for volume in "123":
        site.own(manga_id, volume)
    assert site.states(site.reader) == ["available", "available"]
    detail = site.ask(site.second, scope="volumes", volumes=[3], status=409)
    assert detail == {"detail": "This title is already in the library"}


def test_only_the_requests_an_administrator_saw_are_answered(site):
    seen = site.ask(site.reader, scope="volumes", volumes=[1])
    later = site.ask(site.second)
    manga_id = site.answer("approve", 1, seen["id"])["library_manga_id"]
    [group] = site.queue()
    assert [row["id"] for row in group["requests"]] == [later["id"]]
    assert group["library_manga_id"] == manga_id
    assert site.states(site.second) == ["pending"]


def test_a_title_added_by_hand_answers_its_requests(site):
    site.ask(site.reader, 1)
    site.ask(site.reader, 2)
    added = site.admin.post("/api/manga", json={"manga_id": "mb:1", "language": "en"})
    assert added.status_code == 201, added.text
    assert site.states(site.reader) == ["pending", "approved"]
    # Files that somebody linked to the catalogue bring their series along.
    site.database.save_metadata_source_record(
        manga_id="series-1",
        entity_type="series",
        entity_key="",
        source="mangabaka",
        external_id="2",
        match_confidence=1.0,
        match_reason="",
        data={},
        raw={},
    )
    site.sync()
    assert site.states(site.reader) == ["available", "approved"]


def test_a_deleted_series_and_a_deleted_user(site):
    request = site.ask(site.reader)
    manga_id = site.answer("approve", 1, request["id"])["library_manga_id"]
    site.database.delete_manga_record(manga_id)
    [row] = site.reader.get("/api/requests").json()["requests"]
    assert (row["state"], row["removed"], row["library_manga_id"]) == (
        "failed",
        True,
        None,
    )
    assert site.queue() == []
    again = site.ask(site.reader)
    site.admin.delete(site.reader_path)
    assert site.queue() == []
    site.answer("approve", 1, again["id"], status=409)
    assert site.series() == []


def test_a_requester_sees_and_changes_only_their_own(site):
    mine = site.ask(site.reader, note="a secret wish")
    assert site.second.get("/api/requests").json() == {"requests": []}
    path = f"/api/requests/{mine['id']}"
    assert site.second.delete(path).status_code == 404
    assert site.second.get("/api/requests/queue").status_code == 403
    for verb in ("approve", "decline"):
        answer = site.reader.post(
            f"/api/requests/queue/1/{verb}", json={"request_ids": [mine["id"]]}
        )
        assert answer.status_code == 403
    found = site.second.get("/api/search?q=work").json()["results"]
    assert {title["title_state"] for title in found} == {None}
    found = site.reader.get("/api/search?q=work").json()["results"]
    assert [title["title_state"] for title in found] == ["pending", None, None]
    # The administrator's search is what it was before there were requests.
    found = site.admin.get("/api/search?q=work").json()["results"]
    assert "title_state" not in found[0]

    assert site.reader.delete(path).status_code == 204
    assert site.reader.delete(path).status_code == 404
    site.answer("decline", 1, mine["id"], status=409)


def test_a_refusal_gives_its_reason(site):
    request = site.ask(site.reader)
    site.answer("decline", 1, request["id"], reason="Not‮ now\x00 <b>sorry</b>")
    [row] = site.reader.get("/api/requests").json()["requests"]
    assert (row["state"], row["reason"]) == ("declined", "Not now <b>sorry</b>")
    assert "decided_by" not in row and "username" not in row
    site.answer("approve", 1, request["id"], status=409)
    assert site.ask(site.reader)["state"] == "pending"


def test_a_content_limit_also_holds_for_a_direct_request(site):
    site.admin.patch(site.reader_path, json={"content_limit": "suggestive"})
    hidden = [site.ask(site.reader, number, status=404) for number in (66, 67, "x")]
    assert hidden == [{"detail": "Title not found"}] * 3
    site.ask(site.second, 66)
    # The catalogue calls it safe, the library's own record does not.
    request = site.ask(site.second, 1)
    manga_id = site.answer("approve", 1, request["id"])["library_manga_id"]
    site.ask(site.reader, 1, status=404)

    site.ask(site.reader, 3)
    site.catalogue.ratings["3"] = "erotica"
    site.admin.patch(site.reader_path, json={"content_limit": "safe"})
    assert site.states(site.reader) == ["pending"]
    with site.database.connect() as connection:
        connection.execute(
            "UPDATE title_request SET work=json_set(work, '$.content_rating', "
            "'erotica') WHERE external_id='3'"
        )
    assert site.states(site.reader) == []
    assert manga_id


def test_merged_catalogue_records_end_in_one_series(site):
    old = site.ask(site.reader, 8)
    site.catalogue.merged["8"] = "9"
    new = site.ask(site.second, 8)
    assert new["title_id"] == "mb:9"
    manga_id = site.answer("approve", 9, new["id"])["library_manga_id"]
    assert site.answer("approve", 8, old["id"])["library_manga_id"] == manga_id
    assert len(site.series()) == 1


def test_a_request_is_checked_and_errors_stay_general(site):
    for wrong in (
        {"scope": "volumes"},
        {"volumes": [1]},
        {"scope": "volumes", "volumes": [0]},
        {"language": "en", "user_id": 1},
        {"note": "x" * 501},
    ):
        site.ask(site.reader, status=422, **wrong)
    site.ask(site.reader, language="xx", status=400)
    site.catalogue.down = True
    detail = site.ask(site.reader, status=502)
    assert detail == {"detail": "The catalogue did not answer"}
    with site.database.connect() as connection:
        connection.executemany(
            "INSERT INTO title_request (user_id, external_id, scope, language, work, "
            "created_at) VALUES (2, ?, 'all', 'en', '{}', '')",
            [(str(number),) for number in range(1000, 1000 + MAX_OPEN)],
        )
    site.catalogue.down = False
    site.ask(site.reader, status=409)


def test_clean_text():
    assert clean_text("a\r\n\tb​‮c\x07  d", 5) == "a bc "


def test_an_approved_volume_is_searched_downloaded_and_shown(tmp_path: Path):
    """The whole way, also with a restart before the first search."""

    release = f"{TITLE} v02 (2021) (Digital)"
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.network.release(release, seeders=5)
    with chain.running():
        wish = {"title_id": "mb:377", "scope": "volumes", "volumes": [2]}
        request = chain.client.post("/api/requests", json=wish).json()
        chain.client.app.state.requests.adds.start = lambda _ids=None: None
        answer = chain.client.post(
            "/api/requests/queue/377/approve",
            json={"request_ids": [request["id"]], "series_unit": "volumes"},
        )
        assert answer.status_code == 200, answer.text
        chain.manga_id = answer.json()["library_manga_id"]
    with chain.running():
        chain.wait_for_status(release, "imported")
        chain.client.portal.call(chain.client.app.state.requests.sync)
        [row] = chain.get("/api/requests")["requests"]
        assert row["state"] == "available"
        chain.read_only_book()

        def set_up() -> bool:
            with chain.database.connect() as connection:
                rows = connection.execute("SELECT 1 FROM series_setup").fetchall()
            return not rows

        chain.wait("the end of the set-up", set_up)
        assert chain.network.grabs == [release]


def test_an_outage_after_the_approval_only_delays_the_search(
    tmp_path: Path, monkeypatch
):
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
        adds = chain.client.app.state.requests.adds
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


def test_an_automatic_approval_does_not_wait_for_a_grab(tmp_path: Path, monkeypatch):
    """Releases of the same series may be waiting or on their way to a client."""

    monkeypatch.setattr(pending_releases, "CHECK_SECONDS", 0.2)
    first, second = (f"{TITLE} v0{number} (2021) (Digital)" for number in (1, 2))
    chain = Chain(tmp_path, catalogue_work(final_volume=2))
    chain.settings = {"torrent_delay_minutes": 60, "wanted_search_enabled": False}
    chain.network.release(first, seeders=5)
    chain.network.release(second, seeders=5)
    with chain.running():
        call = chain.client.portal.call
        requests = chain.client.app.state.requests

        def approve(volume: int) -> None:
            wish = {"title_id": "mb:377", "scope": "volumes", "volumes": [volume]}
            made = chain.client.post("/api/requests", json=wish)
            assert made.status_code == 201, made.text
            with chain.database.connect() as connection:
                connection.execute("UPDATE title_request SET automatic=1")
            call(asyncio.wait_for, requests.approve_automatic(), 10)
            [row] = [
                item
                for item in chain.get("/api/requests")["requests"]
                if item["id"] == made.json()["id"]
            ]
            assert row["state"] == "approved"

        def wait_for_waiting(*titles: str) -> None:
            chain.wait(
                f"waiting {titles}",
                lambda: (
                    {item["title"] for item in chain.get("/api/pending-releases")}
                    == set(titles)
                ),
            )

        approve(2)
        wait_for_waiting(second)
        [series_id] = {item["manga_id"] for item in chain.get("/api/pending-releases")}
        lock = chain.client.app.state.torrents.pending.series_lock(series_id)
        call(lock.acquire)
        approve(1)
        call(_release, lock)
        wait_for_waiting(first, second)
        assert chain.network.grabs == []

        with chain.database.connect() as connection:
            connection.execute(
                "UPDATE pending_release SET release_json=json_set(release_json, "
                "'$.found_at', '2000-01-01T00:00:00+00:00')"
            )
        chain.wait_for_status(first, "imported")
        chain.wait_for_status(second, "imported")
        wait_for_waiting()
        assert sorted(chain.network.grabs) == [first, second]


async def _release(lock: asyncio.Lock) -> None:
    lock.release()


def test_the_upgrade_adds_empty_tables(tmp_path: Path):
    path = tmp_path / "tankarr.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_16.read_text())
    database = Database(path)
    database.initialize()
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        for table in ("title_request", "series_setup"):
            assert not connection.execute(f"SELECT 1 FROM {table}").fetchall()


def test_another_language_of_a_title_in_the_library_is_not_called_available(site):
    """In the library in English, asked for in French: approving it searched
    nothing French and the user was later told everything was there."""

    site.app.state.settings.search_languages = "en,fr"
    first = site.ask(site.reader)
    manga_id = site.answer("approve", 1, first["id"])["library_manga_id"]
    for volume in "123":
        site.own(manga_id, volume)
    french = site.ask(site.second, language="fr")
    assert french["state"] == "pending"
    [group] = site.queue()
    assert group["library_manga_id"] is None
    assert group["library"] == {"manga_id": manga_id, "language": "en"}
    refused = site.answer("approve", 1, french["id"], status=409)["detail"]
    assert "English" in refused and "French" in refused
    site.sync()
    assert site.states(site.second) == ["pending"]


def test_the_page_of_a_series_names_the_title_to_ask_for(site):
    first = site.ask(site.reader)
    manga_id = site.answer("approve", 1, first["id"])["library_manga_id"]
    link = site.reader.get(f"/api/manga/{manga_id}/reader-link").json()
    assert link["title_id"] == "mb:1"


def test_new_releases_only_is_following_and_an_old_volume_is_not_news(site):
    first = site.ask(site.reader, scope="volumes", volumes=[2])
    manga_id = site.answer("approve", 1, first["id"])["library_manga_id"]
    site.own(manga_id, "2")
    future = site.ask(site.second, scope="future")
    site.answer("approve", 1, future["id"])
    assert site.states(site.second) == ["following"]
    with site.database.connect() as connection:
        connection.execute(
            "UPDATE title_request SET decided_at='2000-01-01' WHERE id=?",
            (future["id"],),
        )
        connection.execute(
            "UPDATE chapter_release SET library_added_at='1999-01-01' WHERE manga_id=?",
            (manga_id,),
        )
    site.own(manga_id, "1")  # filled in later, but older than volume 2
    with site.database.connect() as connection:
        progress = connection.execute(
            "SELECT progress FROM title_request WHERE id=?", (future["id"],)
        ).fetchone()[0]
    assert progress == "none"
    site.own(manga_id, "3")
    with site.database.connect() as connection:
        progress = connection.execute(
            "SELECT progress FROM title_request WHERE id=?", (future["id"],)
        ).fetchone()[0]
    assert progress == "part"
    assert site.states(site.second) == ["following"]


def test_open_requests_stay_listed_beyond_the_history(site, monkeypatch):
    from tankarr import request_routes

    monkeypatch.setattr(request_routes, "HISTORY", 2)
    oldest = site.ask(site.reader, 1)
    for number in (377, 66):
        site.answer("approve", number, site.ask(site.reader, number)["id"])
    rows = site.reader.get("/api/requests").json()["requests"]
    assert oldest["id"] in [row["id"] for row in rows]
