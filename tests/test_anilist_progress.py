"""Reading progress to AniList, against a simulated AniList: no test may ever
reach the real one."""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import stat
import time
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from test_native_reader import seed_reader
from test_users import LOGIN, READER, add_reader, before_accounts, old_database, sign_in

from tankarr import anilist_progress as module
from tankarr.anilist_progress import (
    MAX_ATTEMPTS,
    TOKEN_URL,
    account_of,
    anilist_ids,
    compare,
    reading_unit,
)
from tankarr.backups import ApplicationBackups, restore_bundle
from tankarr.database import SCHEMA_VERSION, Database, utc_now
from tankarr.providers.base import RateLimiter

PAGE = "/api/anilist-progress"
SECRET = "fixture-client-secret"


class FakeAniList:
    """The documented part of AniList: codes, tokens, lists, limits, errors."""

    def __init__(self) -> None:
        self.codes = {"code-owner": 1, "code-reader": 2, "code-other": 3}
        self.tokens: dict[str, int] = {}
        self.media = {101: {"id": 101, "chapters": None, "volumes": None}}
        self.entries: dict[tuple[int, int], dict] = {}
        self.saved: list[dict] = []
        self.requests: list[str] = []
        self.failures: list[httpx.Response | Exception] = []
        self.before_answer = lambda _query: None

    def entry(self, viewer: int, media: int = 101, **fields) -> dict:
        entry = {
            "id": len(self.entries) + 1,
            "status": "CURRENT",
            "progress": 0,
            "progressVolumes": 0,
            "private": False,
            **fields,
        }
        self.entries[viewer, media] = entry
        return entry

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if str(request.url) == TOKEN_URL:
            self.requests.append("token")
            assert body["client_secret"] == SECRET
            assert body["redirect_uri"] == "https://anilist.co/api/v2/oauth/pin"
            viewer = self.codes.pop(body["code"], None)
            if viewer is None:
                return httpx.Response(400, json={"error": "invalid_grant", **body})
            token = f"fixture-token-{viewer}-{len(self.tokens)}"
            self.tokens[token] = viewer
            return httpx.Response(
                200, json={"access_token": token, "expires_in": 31536000}
            )
        assert request.url.host == "graphql.anilist.co"
        query = body["query"]
        kind = next(
            name for name in ("SaveMediaListEntry", "Page", "Viewer") if name in query
        )
        self.requests.append(kind)
        if self.failures:
            failure = self.failures.pop(0)
            if isinstance(failure, Exception):
                raise failure
            return failure
        viewer = self.tokens.get(
            request.headers.get("Authorization", "").removeprefix("Bearer ")
        )
        if viewer is None:
            error = {"message": "Unauthorized.", "status": 401}
            return httpx.Response(401, json={"errors": [error], "data": None})
        variables = body.get("variables") or {}
        if kind == "Viewer":
            data = {"Viewer": {"id": viewer, "name": f"Viewer {viewer}"}}
        elif kind == "Page":
            assert len(variables["ids"]) <= 50
            media = [
                {
                    **self.media[number],
                    "mediaListEntry": self.entries.get((viewer, number)),
                }
                for number in variables["ids"]
                if number in self.media
            ]
            data = {"Viewer": {"id": viewer}, "Page": {"media": media}}
            data = json.loads(json.dumps(data))
        else:
            self.saved.append(variables)
            [entry] = [
                entry
                for (owner, _), entry in self.entries.items()
                if owner == viewer and entry["id"] == variables["id"]
            ]
            entry |= {key: value for key, value in variables.items() if key != "id"}
            data = {"SaveMediaListEntry": {"id": entry["id"]}}
        self.before_answer(kind)
        return httpx.Response(200, json={"data": data})


@pytest.fixture
def anilist() -> FakeAniList:
    return FakeAniList()


@pytest.fixture
def app(tmp_path: Path, anilist: FakeAniList):
    app, database = seed_reader(tmp_path)
    settings = app.state.settings
    settings.auth_username, settings.auth_password = LOGIN.values()
    settings.anilist_client_id = "12345"
    settings.anilist_client_secret = SECRET
    progress = app.state.anilist_progress
    progress.transport = httpx.MockTransport(anilist)
    progress.source.api.limiter = RateLimiter(1_000_000)
    identify(database, "101")
    return app


def identify(database: Database, anilist_id: str | None, manga_id="series-1") -> None:
    database.save_metadata_source_record(
        manga_id,
        entity_type="series",
        entity_key="",
        source="mangabaka",
        external_id="7",
        match_confidence=1.0,
        match_reason="fixture",
        data={"external_ids": {"anilist": anilist_id}, "content_rating": "safe"},
        raw={},
    )


def connect(client: TestClient, code: str = "code-owner", *, start: bool = True):
    answer = client.post(f"{PAGE}/connection", json={"code": code})
    assert answer.status_code == 200, answer.text
    if start:
        assert client.put(PAGE, json={"enabled": True}).status_code == 200


def finish(client: TestClient, book: str = "book-1") -> None:
    assert client.put(f"/api/reader/books/{book}/finished").status_code == 204


def send(app, *, later: float = module.SEND_DELAY + 1) -> None:
    """One pass of the loop, as if ``later`` seconds had gone by."""

    with app.state.database.connect() as connection:
        connection.execute("UPDATE anilist_progress SET due_at=due_at-?", (later,))
    asyncio.run(app.state.anilist_progress.send_due())


def rows(app) -> list[tuple]:
    with app.state.database.connect() as connection:
        return [
            tuple(row)
            for row in connection.execute(
                "SELECT user_id, chapters, volumes, attempts, due_at IS NOT NULL "
                "FROM anilist_progress"
            )
        ]


def test_nothing_happens_until_a_user_connects_and_starts(app, anilist):
    client = sign_in(app, LOGIN)
    assert client.get("/api/reader/books/book-1").json()["anilist_progress"] is None
    finish(client)
    assert rows(app) == []
    status = client.get(PAGE).json()
    assert status["connected"] is False
    assert status["authorize_url"] == (
        "https://anilist.co/api/v2/oauth/authorize?client_id=12345&redirect_uri="
        "https%3A%2F%2Fanilist.co%2Fapi%2Fv2%2Foauth%2Fpin&response_type=code"
    )
    connect(client, start=False)
    finish(client)
    send(app)
    assert rows(app) == [] and anilist.requests == ["token", "Viewer"]

    app.state.settings.anilist_client_id = None
    assert client.get(PAGE).json()["available"] is False
    assert client.put(PAGE, json={"enabled": True}).status_code == 404
    for path in ("connection", "preview"):
        assert client.post(f"{PAGE}/{path}", json={"code": "x"}).status_code == 404


def test_finished_books_become_one_update_that_only_raises(app, anilist):
    client = sign_in(app, LOGIN)
    entry = anilist.entry(1, status="PAUSED", progress=40, progressVolumes=1)
    connect(client)
    assert client.get("/api/reader/books/book-1").json()["anilist_progress"] == "on"
    finish(client, "book-2")
    finish(client, "book-1")
    finish(client, "book-2")
    assert rows(app) == [(1, None, 2, 0, 1)]
    send(app, later=0)
    assert anilist.saved == []
    send(app)
    # Chapters are not mentioned, and the status goes back as it was.
    assert anilist.saved == [
        {"id": entry["id"], "status": "PAUSED", "progressVolumes": 2}
    ]
    assert rows(app) == [] and client.get(PAGE).json()["last_sent_at"]

    finish(client, "book-1")
    send(app)
    assert len(anilist.saved) == 1 and rows(app) == []


@pytest.mark.parametrize(
    "entry",
    [
        None,
        {"status": "COMPLETED"},
        {"private": True},
        {"progressVolumes": 2},
        {"progressVolumes": 30},
    ],
)
def test_entries_that_are_left_alone(app, anilist, entry):
    client = sign_in(app, LOGIN)
    if entry is not None:
        anilist.entry(1, **entry)
    connect(client)
    finish(client, "book-2")
    send(app)
    assert anilist.saved == [] and rows(app) == []


def test_a_change_made_on_anilist_while_a_pass_runs_is_respected(app, anilist):
    client = sign_in(app, LOGIN)
    entry = anilist.entry(1)
    connect(client)
    finish(client, "book-2")
    # Raised by the user after the list was read, before the update is sent.
    anilist.before_answer = lambda kind: entry.update(progressVolumes=9)
    send(app)
    assert anilist.saved == [] and entry["progressVolumes"] == 9


@pytest.mark.parametrize("how", ["stop", "disconnect"])
def test_turning_it_off_while_a_pass_runs_sends_nothing_more(app, anilist, how):
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    connect(client)
    finish(client)
    progress = app.state.anilist_progress
    anilist.before_answer = lambda _kind: getattr(progress, how)(1)
    send(app)
    assert anilist.saved == [] and rows(app) == []


def test_a_book_finished_while_the_last_one_is_sent_is_not_lost(app, anilist):
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    connect(client)
    finish(client, "book-1")

    def meanwhile(kind: str) -> None:
        if kind == "SaveMediaListEntry":
            anilist.before_answer = lambda _kind: None
            app.state.anilist_progress.finished(1, "book-2")

    anilist.before_answer = meanwhile
    send(app)
    assert rows(app) == [(1, None, 2, 0, 1)]
    send(app)
    assert [item["progressVolumes"] for item in anilist.saved] == [1, 2]


def test_every_user_has_their_own_account(app, anilist):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    reader = sign_in(app, READER)
    mine, theirs = anilist.entry(1), anilist.entry(2)
    connect(admin)
    assert reader.get(PAGE).json()["connected"] is False
    connect(reader, "code-reader")
    assert reader.get(PAGE).json()["name"] == "Viewer 2"
    finish(reader, "book-2")
    send(app)
    assert (mine["progressVolumes"], theirs["progressVolumes"]) == (0, 2)

    # A blocked user sends nothing; a deleted one leaves nothing behind.
    finish(reader, "book-2")
    theirs["progressVolumes"] = 0
    admin.patch(account, json={"disabled": True})
    send(app)
    assert theirs["progressVolumes"] == 0
    path = app.state.anilist_progress.tokens.path
    assert "fixture-token-2" in path.read_text()
    assert admin.delete(account).status_code == 204
    assert "fixture-token-2" not in path.read_text()
    assert "fixture-token-1" in path.read_text()
    assert rows(app) == []


def test_a_content_limit_hides_titles_from_the_preview(app, anilist):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    reader = sign_in(app, READER)
    anilist.entry(2)
    reader.put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-2", "page_index": 1},
    )
    connect(reader, "code-reader", start=False)
    assert reader.post(f"{PAGE}/preview").json()["changes"]
    admin.patch(account, json={"content_limit": "safe"})
    assert reader.post(f"{PAGE}/preview").json()["changes"]
    app.state.database.save_metadata_source_record(
        "series-1",
        entity_type="series",
        entity_key="",
        source="mangadex",
        external_id="x",
        match_confidence=1.0,
        match_reason="fixture",
        data={"content_rating": "erotica"},
        raw={},
    )
    assert reader.post(f"{PAGE}/preview").json() == {"changes": [], "unchanged": []}
    assert reader.put("/api/reader/books/book-1/finished").status_code == 404


def test_the_preview_shows_what_the_first_sync_then_sends(app, anilist):
    client = sign_in(app, LOGIN)
    bookmark = "/api/reader/series/series-1/bookmark"
    connect(client, start=False)
    client.put(bookmark, json={"release_id": "book-2", "page_index": 0})
    unchanged = {"manga_id": "series-1", "title": "Reader Example"}
    preview = client.post(f"{PAGE}/preview").json()
    assert preview == {
        "changes": [],
        "unchanged": [{**unchanged, "reason": "not_listed"}],
    }

    anilist.entry(1)
    change = {**unchanged, "unit": "volumes", "before": 0}
    # The bookmark is in book 2: book 1 is read.
    assert client.post(f"{PAGE}/preview").json()["changes"] == [{**change, "after": 1}]
    client.put(bookmark, json={"release_id": "book-2", "page_index": 1})
    assert client.post(f"{PAGE}/preview").json()["changes"] == [{**change, "after": 2}]
    assert anilist.saved == [] and rows(app) == []

    client.put(PAGE, json={"enabled": True})
    send(app, later=0)
    assert [item["progressVolumes"] for item in anilist.saved] == [2]

    # Turning it off drops what waits; without an ID nothing can be sent.
    finish(client, "book-2")
    assert client.put(PAGE, json={"enabled": False}).json()["waiting"] == 0
    identify(app.state.database, None)
    [row] = client.post(f"{PAGE}/preview").json()["unchanged"]
    assert row["reason"] == "no_id"


def test_failures_retry_later_and_end(app, anilist):
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    connect(client)
    finish(client)
    disabled = {"errors": [{"message": "disabled", "status": 403}], "data": None}
    for attempt in range(1, MAX_ATTEMPTS + 1):
        anilist.failures = [
            httpx.ConnectError("down")
            if attempt % 2
            else httpx.Response(403, json=disabled)
        ]
        send(app, later=module.RETRY_CAP + 1)
        assert rows(app) == [(1, None, 1, attempt, int(attempt < MAX_ATTEMPTS))]
        before = len(anilist.requests)
        send(app, later=0)
        assert len(anilist.requests) == before, "waits before the next attempt"
    status = client.get(PAGE).json()
    assert (status["waiting"], status["failed"], status["stopped"]) == (0, 1, False)

    finish(client, "book-2")
    assert rows(app) == [(1, None, 2, 0, 1)]
    send(app)
    assert anilist.saved[-1]["progressVolumes"] == 2


def test_a_refused_title_does_not_hold_up_the_others(app, anilist):
    client = sign_in(app, LOGIN)
    database = app.state.database
    series = {"provider": "local", "description": "", "authors": []}
    for number in (2, 3):
        manga = f"series-{number}"
        database.upsert_manga(
            {**series, "id": manga, "title": manga, "available_languages": ["en"]},
            "en",
            "none",
        )
        identify(database, str(100 + number), manga)
        anilist.media[100 + number] = {"id": 100 + number}
        anilist.entry(1, 100 + number)
    connect(client)
    for number in (2, 3):
        app.state.anilist_progress._queue(1, f"series-{number}", {"chapters": 5}, 0)
    refused = httpx.Response(400, json={"errors": [{"message": "validation"}]})
    real = anilist.__call__

    def answer(request: httpx.Request) -> httpx.Response:
        variables = json.loads(request.content).get("variables") or {}
        refuse = variables.get("id") == anilist.entries[1, 102]["id"]
        return refused if refuse else real(request)

    app.state.anilist_progress.transport = httpx.MockTransport(answer)
    send(app, later=0)
    assert anilist.entries[1, 103]["progress"] == 5
    assert rows(app) == [(1, 5, None, 1, 1)]


def test_a_requested_pause_holds_for_everybody(app, anilist):
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    connect(client)
    finish(client)
    anilist.failures = [httpx.Response(429, headers={"Retry-After": "90"}, json={})]
    send(app)
    client.put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-2", "page_index": 1},
    )
    before = len(anilist.requests)
    send(app, later=module.RETRY_CAP)
    assert client.post(f"{PAGE}/preview").status_code == 503
    assert len(anilist.requests) == before
    progress = app.state.anilist_progress
    assert 80 < progress._paused_until - time.monotonic() <= 90
    progress._paused_until = time.monotonic()
    send(app, later=0)
    assert len(anilist.saved) == 1


@pytest.mark.parametrize("how", ["revoked", "expired", "restored"])
def test_an_ended_connection_stops_and_tells_the_user(app, anilist, how):
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    connect(client)
    finish(client)
    if how == "revoked":
        anilist.tokens.clear()
    elif how == "expired":
        past = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        with app.state.database.connect() as connection:
            connection.execute("UPDATE anilist_account SET expires_at=?", (past,))
    else:
        app.state.anilist_progress.tokens.path.unlink()
    send(app)
    before = len(anilist.requests)
    send(app, later=module.RETRY_CAP)
    assert len(anilist.requests) == before and anilist.saved == []
    assert client.get(PAGE).json()["stopped"] is True
    book = client.get("/api/reader/books/book-1").json()
    assert book["anilist_progress"] == "stopped"
    assert client.post(f"{PAGE}/preview").status_code == 409

    # Reading goes on, and connecting the same account again sends all of it.
    finish(client, "book-2")
    anilist.codes["again"] = 1
    connect(client, "again", start=False)
    assert client.get(PAGE).json()["enabled"] is True
    send(app)
    assert anilist.saved[-1]["progressVolumes"] == 2
    # Another AniList account starts from its own preview.
    connect(client, "code-other", start=False)
    status = client.get(PAGE).json()
    assert (status["name"], status["enabled"]) == ("Viewer 3", False)


def test_tokens_stay_in_their_own_file(app, anilist, tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    client = sign_in(app, LOGIN)
    anilist.entry(1)
    seen = []
    answer = client.post(f"{PAGE}/connection", json={"code": "wrong-code"})
    assert answer.status_code == 502
    seen.append(answer.text)
    connect(client)
    path = app.state.anilist_progress.tokens.path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    [token] = anilist.tokens
    assert token in path.read_text()

    finish(client)
    anilist.failures = [
        httpx.Response(500, text=f"Bearer {token}"),
        httpx.Response(200, json={"errors": [{"message": token, "status": 400}]}),
    ]
    for _pass in range(3):
        send(app, later=module.RETRY_CAP)
    assert len(anilist.saved) == 1
    for address in (PAGE, "/api/settings", "/api/users", "/api/reader/books/book-1"):
        seen.append(client.get(address).text)
    seen += [client.post(f"{PAGE}/preview").text, caplog.text]
    for text in seen:
        assert token not in text and SECRET not in text and "wrong-code" not in text

    settings = app.state.settings
    app.state.database.close()
    backups = ApplicationBackups(settings, tmp_path / "backups")
    bundle = backups.export_path(backups.create()["name"])
    with zipfile.ZipFile(bundle) as archive:
        for name in archive.namelist():
            assert token.encode() not in archive.read(name), name
    restored = tmp_path / "restored"
    restore_bundle(bundle, restored)
    assert not (restored / path.name).exists()

    assert client.delete(f"{PAGE}/connection").json()["connected"] is False
    assert token not in path.read_text()
    assert not list(path.parent.glob(f".{path.name}*"))


def test_reconnecting_replaces_the_token_and_a_deleted_user_gets_none(app, anilist):
    client = sign_in(app, LOGIN)
    connect(client)
    anilist.codes["again"] = 1
    connect(client, "again")
    progress = app.state.anilist_progress
    assert list(json.loads(progress.tokens.path.read_text()).values()) == [
        "fixture-token-1-1"
    ]
    with pytest.raises(module.AniListError):
        asyncio.run(progress.connect(99, "code-reader"))
    assert "fixture-token-2" not in progress.tokens.path.read_text()


def volume(number: str) -> dict:
    return {"release_unit": "volume", "volume": number}


def chapter(number: str | None, **fields) -> dict:
    return {"release_unit": "chapter", "chapter": number, **fields}


@pytest.mark.parametrize(
    ("release", "labels", "unit"),
    [
        (volume("3"), [], ("volumes", 3)),
        (volume("3.5"), [], None),
        (chapter("12"), ["12"], ("chapters", 12)),
        (chapter(None, volume="2"), [], None),
        (chapter("0"), ["0"], None),
        (chapter("20240131"), [], None),
        (chapter("12", numbering_status="unmapped"), [], None),
        (chapter("9", canonical_chapter="12"), [], ("chapters", 12)),
        # The parts of a split chapter wait for the last one.
        (chapter("12.1"), ["12.1", "12.2", "13"], None),
        (chapter("12.2"), ["12.1", "12.2", "13"], ("chapters", 12)),
        (chapter("12.2"), ["12.1", "12.2"], None),
        (chapter("12.6"), ["12.1", "12.6", "13"], None),
        (chapter("12.3"), ["12.1", "12.2", "12.3", "13"], ("chapters", 12)),
        # An extra is no part.
        (chapter("12.5"), ["12", "12.5", "13"], None),
        (chapter("0.2"), ["0.1", "0.2", "1"], None),
    ],
)
def test_what_a_finished_book_means(release, labels, unit):
    assert reading_unit(release, labels) == unit


def test_a_number_past_the_total_is_not_sent():
    entry = {"id": 1, "status": "CURRENT", "progress": 3, "progressVolumes": None}
    media = {"chapters": 100, "volumes": 10, "mediaListEntry": entry}
    assert compare(media, {"chapters": 101}) == ("numbering", {})
    assert compare(media, {"chapters": 100}) == ("raise", {"chapters": 100})
    assert compare(media, {"chapters": 101, "volumes": 2}) == ("raise", {"volumes": 2})
    assert compare(None, {"chapters": 1}) == ("unknown", {})


def test_the_stored_id_an_administrator_chose_comes_first(app):
    database = app.state.database
    assert anilist_ids(database, ["series-1"]) == {"series-1": 101}
    chosen = {"external_id": "202", "url": "https://anilist.co/manga/202"}
    database.replace_manual_metadata_correlations("series-1", {"anilist": chosen})
    assert anilist_ids(database, ["series-1"]) == {"series-1": 202}
    database.replace_manual_metadata_correlations("series-1", {"anilist": None})
    # A record found by its title is no stored ID.
    identify(database, None)
    database.save_metadata_source_record(
        "series-1",
        entity_type="series",
        entity_key="",
        source="anilist",
        external_id="303",
        match_confidence=0.9,
        match_reason="title",
        data={},
        raw={},
    )
    assert anilist_ids(database, ["series-1"]) == {}


@pytest.mark.parametrize("version", [16, 25, 29])
def test_an_upgrade_adds_the_tables_and_keeps_everything(tmp_path: Path, version: int):
    path = tmp_path / "tankarr.sqlite3"
    old_database(path)
    if version == 25:
        before_accounts(path)
    elif version == 29:
        database = Database(path)
        database.initialize()
        database.close()
        with sqlite3.connect(path) as connection:
            connection.executescript(
                "DROP TABLE anilist_progress; DROP TABLE anilist_account;"
                "PRAGMA user_version=29;"
            )
    for _start in range(2):
        database = Database(path)
        database.initialize()
        assert len(database.list_reader_bookmarks(user_id=1)) == 2
        assert account_of(database, 1) is None
        with database.connect() as connection:
            [found] = connection.execute("PRAGMA user_version").fetchone()
            assert found == SCHEMA_VERSION
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
        database.close()


def test_a_user_asks_anilist_one_thing_at_a_time(app, anilist):  # noqa: F811
    client = sign_in(app, LOGIN)
    connect(client, start=False)
    nested = []

    def ask_again(_kind):
        if not nested:
            nested.append(0)
            nested[0] = client.post(f"{PAGE}/preview").status_code

    identify(app.state.database, "101")
    app.state.anilist_progress.bookmarked = lambda _user: {
        "series-1": {"title": "x", "chapters": 1}
    }
    anilist.before_answer = ask_again
    assert client.post(f"{PAGE}/preview").status_code == 200
    assert nested == [429]
    assert client.post(f"{PAGE}/preview").status_code == 200


def test_codes_that_do_not_work_make_only_their_user_wait(app, anilist):  # noqa: F811
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    reader = sign_in(app, READER)
    codes = [
        reader.post(f"{PAGE}/connection", json={"code": "wrong"}).status_code
        for _ in range(6)
    ]
    assert codes == [502] * 5 + [429]
    connect(admin, start=False)


def test_nothing_is_sent_for_a_user_the_provider_no_longer_confirms(app, anilist):  # noqa: F811
    identify(app.state.database, "101")
    add_reader(sign_in(app, LOGIN))
    reader = sign_in(app, READER)
    connect(reader, "code-reader")
    finish(reader, "book-2")
    with app.state.database.connect() as connection:
        connection.execute(
            "UPDATE user_account SET kind='oidc', last_login_at=NULL WHERE id=2"
        )
    progress = app.state.anilist_progress
    with app.state.database.connect() as connection:
        connection.execute("UPDATE anilist_progress SET due_at=0")
    assert progress._users_due() == []
    with app.state.database.connect() as connection:
        connection.execute("UPDATE user_account SET last_login_at=?", (utc_now(),))
    assert progress._users_due() == [2]
