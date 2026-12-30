from __future__ import annotations

import json
import re
import threading
import time
from io import BytesIO
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_native_reader import image_bytes, seed_reader, wait_for_library

from tankarr.access import OWNER_ID, Access
from tankarr.reader_app import (
    catalogue_links,
    library_item,
    library_items,
    publication_status,
)
from tankarr.route_policies import ROUTE_POLICIES

LOGIN = ("reader", "fixture-password")


@pytest.fixture
def reader(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    app.state.settings.auth_username, app.state.settings.auth_password = LOGIN
    with TestClient(app) as client:
        client.auth = LOGIN
        wait_for_library(client)
        yield client, database, app


@pytest.mark.parametrize(
    "path",
    [
        "/v1/status",
        "/v1/library",
        "/v1/bookmarks",
        "/v1/series/series-1",
        "/v1/series/series-1/cover",
        "/v1/books/book-1",
        "/v1/books/book-1/pages/0",
    ],
)
def test_every_route_needs_the_tankarr_login(reader, path):
    client, _database, _app = reader
    client.auth = None
    assert client.get(path).status_code == 401
    assert client.get(path, auth=("reader", "wrong")).status_code == 401


def test_a_proxy_that_signs_users_in_does_not_vouch_for_the_app(reader):
    # The proxy lets /v1 through without its login, so everybody reaches it.
    client, _database, app = reader
    settings = app.state.settings
    settings.auth_method = "external"
    settings.auth_trusted_proxies = "172.18.0.2"
    settings.auth_required_for_local = False
    proxied = TestClient(app, client=("172.18.0.2", 40000))
    forwarded = {"X-Forwarded-For": "203.0.113.9"}
    bookmark = {"book_id": "book-1", "page_index": 0}
    for headers in (forwarded, {}):
        assert proxied.get("/api/manga", headers=headers).status_code == 200
        assert proxied.get("/v1/library", headers=headers).status_code == 401
        page = proxied.get("/v1/books/book-1/pages/0", headers=headers)
        assert page.status_code == 401
        assert (
            proxied.put(
                "/v1/series/series-1/bookmark", json=bookmark, headers=headers
            ).status_code
            == 401
        )
    assert proxied.get("/v1/library", auth=("reader", "wrong")).status_code == 401
    assert proxied.get("/v1/library", auth=LOGIN).status_code == 200


REQUESTER = ("requester", "fixture-password")
APP_PATHS = (
    "/v1/series/series-1",
    "/v1/series/series-1/cover",
    "/v1/series/series-1/catalogues",
    "/v1/books/book-1",
    "/v1/books/book-1/pages/0",
)


def rate(database, rating: str) -> None:
    database.save_metadata_source_record(
        manga_id="series-1",
        entity_type="work",
        entity_key="",
        source="mangabaka",
        external_id="42",
        match_confidence=1.0,
        match_reason="",
        data={"title": "Reader Example", "content_rating": rating},
        raw={},
    )


def listed(client, login) -> list[str]:
    answer = client.get("/v1/library", auth=login)
    assert answer.status_code == 200
    return [item["id"] for item in answer.json()["items"]]


def test_an_added_account_reads_and_keeps_its_own_bookmark(reader):
    client, database, app = reader
    user = app.state.users.create_local(*REQUESTER)
    assert client.get("/v1/status", auth=REQUESTER).status_code == 200
    assert listed(client, REQUESTER) == ["series-1"]
    books = client.get("/v1/series/series-1", auth=REQUESTER).json()["books"]
    assert [book["label"] for book in books] == ["Volume 1", "Volume 2"]
    page = client.get("/v1/books/book-1/pages/0", auth=REQUESTER)
    assert page.content == image_bytes((800, 1200), "red")

    place = "/v1/series/series-1/bookmark"
    own = {"book_id": "book-2", "page_index": 1}
    assert client.put(place, json=own, auth=REQUESTER).status_code == 200
    # Neither account sees or removes the other's reading position.
    assert client.get("/v1/bookmarks").json() == {"items": []}
    assert client.get("/v1/books/book-2").json()["bookmarked"] is False
    assert client.delete(place).status_code == 200
    assert database.reader_bookmark("series-1", user_id=OWNER_ID) is None
    kept = database.reader_bookmark("series-1", user_id=user.id)
    assert (kept["chapter_id"], kept["page_index"]) == ("book-2", 1)


def test_an_added_account_gets_nothing_operational(reader):
    client, database, app = reader
    app.state.users.create_local(*REQUESTER)
    database.update_manga("series-1", {"monitor_mode": "on_completion"})
    with database.connect() as connection:
        connection.execute("UPDATE chapter_release SET title='Release by Uploader'")
        connection.execute(
            "UPDATE manga SET source_url='https://mangabaka.org/42' WHERE id='series-1'"
        )
    fresh = {"Cache-Control": "no-cache"}
    [admin] = client.get("/v1/library", headers=fresh).json()["items"]
    assert admin["awaiting_completion"] is True
    assert admin["catalogue_links"]
    [shown] = client.get("/v1/library", auth=REQUESTER).json()["items"]
    assert shown["awaiting_completion"] is False
    assert shown["catalogue_links"] == []
    assert "missing_indexing_volumes" not in shown
    # The contract with the app: the same fields, whoever asks.
    assert shown.keys() == admin.keys() - {"missing_indexing_volumes"}
    links = client.get("/v1/series/series-1/catalogues", auth=REQUESTER)
    assert (links.status_code, links.json()) == (200, {"items": []})
    assert "Uploader" in client.get("/v1/series/series-1").text
    root = str(app.state.settings.library_dir)
    for path in ("/v1/library", "/v1/bookmarks", *APP_PATHS):
        answer = client.get(path, auth=REQUESTER)
        assert b"Uploader" not in answer.content, path
        assert root.encode() not in answer.content, path


def test_a_content_limit_holds_in_every_address_of_the_app(reader):
    client, database, app = reader
    source = BytesIO()
    Image.new("RGB", (60, 90), "green").save(source, format="JPEG")
    client.post(
        "/api/manga/series-1/artwork-upload",
        content=source.getvalue(),
        headers={"Content-Type": "image/jpeg"},
    )
    user = app.state.users.create_local(*REQUESTER, content_limit="suggestive")
    place = "/v1/series/series-1/bookmark"
    bookmark = {"book_id": "book-1", "page_index": 1}

    def refused() -> None:
        assert listed(client, REQUESTER) == []
        hidden = [client.get(path, auth=REQUESTER) for path in APP_PATHS]
        hidden.append(client.put(place, json=bookmark, auth=REQUESTER))
        # Not to be told from a series that does not exist.
        hidden.append(client.get("/v1/series/missing", auth=REQUESTER))
        assert {(each.status_code, each.text) for each in hidden} == {
            (404, '{"detail":"Not found"}')
        }
        assert client.get("/v1/bookmarks", auth=REQUESTER).json() == {"items": []}

    # Nobody rated it, so nobody can say that it is within the limit.
    refused()
    assert database.reader_bookmark("series-1", user_id=user.id) is None

    rate(database, "suggestive")
    assert listed(client, REQUESTER) == ["series-1"]
    for path in APP_PATHS:
        assert client.get(path, auth=REQUESTER).status_code == 200, path
    assert client.put(place, json=bookmark, auth=REQUESTER).status_code == 200

    # The rating changes while the library snapshot stays the same.
    rate(database, "erotica")
    refused()
    assert listed(client, LOGIN) == ["series-1"]
    # The app repeats a removal until it succeeds. The answer tells nothing.
    for series in ("series-1", "missing"):
        gone = client.delete(f"/v1/series/{series}/bookmark", auth=REQUESTER)
        assert gone.json() == {"removed": True, "series_id": series}
    assert database.reader_bookmark("series-1", user_id=user.id) is None


def test_the_login_of_the_app_opens_no_administrator_route(reader):
    client, _database, app = reader
    app.state.users.create_local(*REQUESTER)
    refused = 0
    for key, policy in ROUTE_POLICIES.items():
        if policy.access not in {Access.ADMIN, Access.OWNER}:
            continue
        method, path = key.split(" ")
        address = re.sub(r"\{[^}]+\}", "1", path)
        answer = client.request(method, address, auth=REQUESTER)
        assert answer.status_code == 403, key
        refused += 1
    assert refused > 100


def test_a_limited_key_does_not_open_the_app(reader):
    client, _database, app = reader
    app.state.users.create_local(*REQUESTER)
    created = client.post(
        "/api/auth/keys",
        json={"name": "Comic app", "scopes": ["reading"]},
        auth=REQUESTER,
    )
    assert created.status_code == 201, created.text
    client.auth = None
    key = {"X-Api-Key": created.json()["key"]}
    assert client.get("/opds", headers=key).status_code == 200
    for path in ("/v1/status", "/v1/library", "/v1/bookmarks", *APP_PATHS):
        assert client.get(path, headers=key).status_code == 403, path


def test_a_refused_login_is_not_let_in_by_its_local_address(reader):
    # It would see the library of the first administrator, without a limit.
    client, _database, app = reader
    app.state.settings.auth_required_for_local = False
    app.state.users.create_local(*REQUESTER, content_limit="safe")
    client.auth = None
    home = TestClient(app, client=("172.18.0.9", 40000))
    assert home.get("/api/manga").status_code == 200
    assert home.get("/v1/library", auth=("requester", "wrong")).status_code == 401
    assert listed(home, REQUESTER) == []
    assert listed(home, LOGIN) == ["series-1"]


def test_status_is_what_the_app_checks_before_it_connects(reader):
    client, _database, app = reader
    status = client.get("/v1/status").json()
    assert status["name"] == "Tankarr Reader"
    assert status["api_version"] == 1
    assert status["read_only"] is True
    assert status["reading_state_writable"] is True
    # Following needs a push service, which this server does not have.
    assert status["following_writable"] is False
    assert status["push_notifications_available"] is False
    identity = (app.state.settings.data_dir / ".tankarr-library-id").read_text()
    assert len(status["instance_id"]) == 32
    assert identity.strip() not in json.dumps(status)
    app.state.settings.restored_safe_mode = True
    assert client.get("/v1/status").json()["reading_state_writable"] is False


def test_a_slow_rebuild_does_not_keep_the_app_waiting(reader, monkeypatch):
    client, database, _app = reader
    before = client.get("/v1/library").json()
    release = threading.Event()

    def slow(*_args):
        release.wait(10)
        return {}

    monkeypatch.setattr("tankarr.app.READER_APP_REFRESH_SECONDS", 0.1)
    monkeypatch.setattr("tankarr.app.index_findings", slow)
    database.update_manga("series-1", {"category_override": "manhwa"})
    try:
        started = time.monotonic()
        fresh = client.get("/v1/library", headers={"Cache-Control": "no-cache"})
        assert time.monotonic() - started < 5
        assert fresh.json() == before
    finally:
        release.set()
    monkeypatch.setattr("tankarr.app.READER_APP_REFRESH_SECONDS", 10)
    exact = client.get("/v1/library", headers={"Cache-Control": "no-cache"}).json()
    assert before["items"][0]["category"] != exact["items"][0]["category"] == "manhwa"


def test_library_lists_books_without_private_fields(reader):
    client, _database, app = reader
    response = client.get("/v1/library", headers={"Cache-Control": "no-cache"})
    assert response.headers["cache-control"] == "private, no-store"
    [series] = response.json()["items"]
    assert series["id"] == "series-1"
    assert series["books_count"] == 2
    assert series["cover_path"] == "/v1/series/series-1/cover"
    assert client.get("/v1/library").json() == response.json()

    books = client.get("/v1/series/series-1")
    assert [(book["id"], book["label"]) for book in books.json()["books"]] == [
        ("book-1", "Volume 1"),
        ("book-2", "Volume 2"),
    ]
    assert all(len(book["content_revision"]) == 64 for book in books.json()["books"])
    assert str(app.state.settings.library_dir) not in response.text + books.text


def test_book_pages_and_neighbours(reader):
    client, database, _app = reader
    book = client.get("/v1/books/book-1").json()
    assert (book["previous_id"], book["next_id"]) == (None, "book-2")
    assert (book["page_count"], book["direction"], book["mode"]) == (2, "rtl", "manga")
    assert book["content_revision"] == database.get_chapter("book-1")["library_sha256"]
    page = client.get("/v1/books/book-1/pages/0")
    assert page.content == image_bytes((800, 1200), "red")
    assert client.get("/v1/books/book-1/pages/2").status_code == 404


def test_bookmark_is_the_one_of_the_built_in_reader(reader):
    client, database, _app = reader
    saved = client.put(
        "/v1/series/series-1/bookmark", json={"book_id": "book-2", "page_index": 1}
    )
    assert saved.status_code == 200
    assert saved.json()["book_id"] == "book-2"
    assert saved.json()["label"] == "Volume 2"
    assert saved.json()["series_title"] == "Reader Example"
    assert database.reader_bookmark("series-1", user_id=OWNER_ID)["page_index"] == 1
    assert client.get("/v1/bookmarks").json()["items"] == [saved.json()]
    assert client.get("/v1/books/book-2").json()["bookmark_page_index"] == 1

    removed = client.delete("/v1/series/series-1/bookmark")
    assert removed.json() == {"removed": True, "series_id": "series-1"}
    assert client.get("/v1/bookmarks").json() == {"items": []}
    # The app repeats a removal until it succeeds, also when the series is gone.
    gone = client.delete("/v1/series/gone/bookmark")
    assert (gone.status_code, gone.json()["removed"]) == (200, True)


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"book_id": "book-1", "page_index": 2}, 404),
        ({"book_id": "missing", "page_index": 0}, 404),
        ({"book_id": "book-1", "page_index": -1}, 422),
        ({"book_id": "book-1", "page_index": "1"}, 422),
        ({"book_id": "book-1", "page_index": True}, 422),
        ({"book_id": "../book-1", "page_index": 0}, 422),
        ({"book_id": "book-1", "page_index": 0, "admin": True}, 422),
        ({"book_id": "book-1"}, 422),
    ],
)
def test_invalid_bookmarks_are_refused(reader, body, status):
    client, database, _app = reader
    response = client.put("/v1/series/series-1/bookmark", json=body)
    assert response.status_code == status
    assert database.reader_bookmark("series-1", user_id=OWNER_ID) is None


def test_another_site_cannot_change_a_bookmark(reader):
    client, database, _app = reader
    response = client.put(
        "/v1/series/series-1/bookmark",
        json={"book_id": "book-1", "page_index": 0},
        headers={"Origin": "https://other.example"},
    )
    assert response.status_code == 403
    assert database.reader_bookmark("series-1", user_id=OWNER_ID) is None


@pytest.mark.parametrize(
    "path",
    [
        "/v1/follows",
        "/v1/settings",
        "/v1/series/missing",
        "/v1/series/missing/cover",
        "/v1/series/missing/catalogues",
        "/v1/books/missing",
    ],
)
def test_unknown_addresses_are_not_found(reader, path):
    client, _database, _app = reader
    response = client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"


def test_cover_is_a_thumbnail(reader):
    client, _database, app = reader
    source = BytesIO()
    Image.new("RGB", (1200, 1800), "green").save(source, format="JPEG")
    uploaded = client.post(
        "/api/manga/series-1/artwork-upload",
        content=source.getvalue(),
        headers={"Content-Type": "image/jpeg"},
    )
    assert uploaded.status_code == 200, uploaded.text
    cover = client.get("/v1/series/series-1/cover")
    assert cover.headers["content-type"] == "image/webp"
    with Image.open(BytesIO(cover.content)) as image:
        assert image.width == 640


def test_catalogue_links_are_known_public_pages_only():
    assert catalogue_links(
        [
            {"source": "myanimelist", "url": "https://myanimelist.net/manga/123"},
            {"source": "myanimelist", "url": "https://myanimelist.net/manga/456"},
            {"source": "kitsu", "url": "https://kitsu.app/manga/12?token=private"},
            {"source": "anilist", "url": "https://anilist.co.example.com/manga/5"},
            {"source": "elsewhere", "url": "https://example.com/44"},
            None,
        ],
        [{"source": "mangabaka", "url": "https://mangabaka.org/42"}],
        None,
    ) == [
        {
            "source": "mangabaka",
            "label": "MangaBaka",
            "url": "https://mangabaka.org/42",
        },
        {
            "source": "myanimelist",
            "label": "MyAnimeList",
            "url": "https://myanimelist.net/manga/123",
        },
    ]


@pytest.mark.parametrize(
    ("series", "expected"),
    [
        ({"publication": {"status": "ended"}}, "completed"),
        ({"publication": {"status": "continuing"}}, "ongoing"),
        ({"publication": {"status": "continuing", "paused": True}}, "hiatus"),
        ({"publication": {"status": "ended", "raw_status": "abandoned"}}, "cancelled"),
        ({"status": "hiatus", "publication": {"status": "continuing"}}, "hiatus"),
        (
            {
                "status_override": "ended",
                "publication": {"status": "ended", "paused": True},
            },
            "completed",
        ),
        ({}, "unknown"),
    ],
)
def test_publication_status(series, expected):
    assert publication_status(series) == expected


def series(**fields):
    return {
        "id": "work",
        "title": "Work",
        "downloaded_count": 1,
        "monitor_mode": "all",
        "library_count": {"missing_count": 0, "unit": "volume"},
        **fields,
    }


def test_series_without_books_are_listed_only_when_followed():
    missing = {"missing_count": 5, "unit": "chapter"}
    assert library_item(series(downloaded_count=0)) is None
    assert (
        library_item(
            series(downloaded_count=0, monitor_mode="none", library_count=missing)
        )
        is None
    )
    wanted = library_item(series(downloaded_count=0, library_count=missing))
    assert (wanted["missing_count"], wanted["missing_unit"]) == (5, "chapter")
    waiting = library_item(
        series(downloaded_count=0, monitor_mode="on_completion", library_count=missing)
    )
    assert waiting["awaiting_completion"] is True
    assert waiting["missing_count"] == 0
    assert library_item(series(id="not/an/id")) is None


def test_a_series_marked_up_to_date_has_no_gaps():
    fields = {
        "library_count": {"missing_count": 4, "unit": "volume"},
        "library_status": {"missing_indexing_volumes": ["3"]},
    }
    assert library_item(series(**fields))["missing_indexing_volumes"] == ["3"]
    settled = library_item(series(**fields, library_status_override="up_to_date"))
    assert settled["missing_count"] == 0
    assert "missing_indexing_volumes" not in settled


def test_sort_fields_and_aliases():
    item = library_item(
        series(
            created_at="1970-01-01T01:00:00.123456+01:00",
            last_library_update="1970-01-01T00:00:05Z",
            authors=["Other"],
            preferred_language="it",
            metadata={
                "title": "Romanized",
                "display_title": "Work",
                "alternate_titles": ["Native", "romanized", "", None],
                "authors": [" ", " Writer "],
                "editions": [
                    {"language": "en", "publication_year": 1996},
                    {"language": "it", "publication_year": 2001},
                    {"language": "IT", "publication_year": 2000},
                ],
            },
        )
    )
    assert item["added_at_micros"] == 123456
    assert item["last_update_micros"] == 5_000_000
    assert item["sort_author"] == "Writer" and item["authors"] == ["Other"]
    assert item["sort_year"] == 2000
    assert item["aliases"] == ["Romanized", "Native"]
    assert library_item(series(created_at="unknown"))["added_at_micros"] is None


def test_library_is_sorted_by_title():
    rows = [series(id="b", title="beta"), series(id="a", title="Alpha")]
    assert [item["id"] for item in library_items(json.dumps(rows).encode())] == [
        "a",
        "b",
    ]
