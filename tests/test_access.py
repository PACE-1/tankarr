from __future__ import annotations

import asyncio
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_native_reader import seed_reader

from tankarr.access import Access, Policy, Principal, Role, route_key
from tankarr.app import create_app
from tankarr.auth import CALENDAR_FEED_PATH, RELEASE_PUSH_PATH
from tankarr.config import Settings
from tankarr.content_limit import rating_allowed
from tankarr.library_move import LibraryMoves
from tankarr.reader_page_cache import ReaderPageCache
from tankarr.route_policies import ROUTE_POLICIES

LOGIN = ("owner", "fixture-password")


def route_keys(app) -> set[str]:
    return {
        route_key(route, method)
        for route in app.router.routes
        for method in getattr(route, "methods", None) or ("WEBSOCKET",)
    }


def build(tmp_path: Path, **overrides):
    dist = tmp_path / "dist"
    (dist / "assets").mkdir(parents=True)
    (dist / "index.html").write_text("page")
    return create_app(
        Settings(
            data_dir=tmp_path / "data",
            library_dir=tmp_path / "library",
            frontend_dir=dist,
            monitor_enabled=False,
            metadata_enabled=False,
            suwayomi_enabled=False,
            **overrides,
        )
    )


def as_user(app, content_limit: str | None = None) -> Principal:
    """Every request comes from a new requester, whatever it presents."""

    settings = app.state.settings
    settings.auth_username, settings.auth_password = LOGIN
    users = app.state.users
    user = users.create_local(
        f"reader-{len(users.list())}", "fixture-password", content_limit=content_limit
    ).principal()
    app.state.authentication.signed_in_user = lambda _scope: user
    return user


def test_every_route_has_a_policy_and_every_policy_a_route(tmp_path: Path):
    assert route_keys(build(tmp_path)) == set(ROUTE_POLICIES)


def test_a_route_without_a_policy_is_refused_even_for_an_administrator(tmp_path: Path):
    app = build(tmp_path)

    @app.get("/api/forgotten")
    def forgotten():
        return {"secret": True}

    # Ahead of the page's catch-all route, like every other API route.
    app.router.routes.insert(0, app.router.routes.pop())
    assert TestClient(app).get("/api/forgotten").status_code == 403


def test_the_matrix_holds_for_every_route(tmp_path: Path):
    app = build(tmp_path)
    as_user(app)
    signed_in = TestClient(app, raise_server_exceptions=False)
    allowed = set()
    for key in ROUTE_POLICIES:
        method, path = key.split(" ")
        if method == "MOUNT" or ROUTE_POLICIES[key].access is Access.PUBLIC:
            continue
        address = re.sub(r"\{[^}]+\}", "1", path)
        if signed_in.request(method, address).status_code == 403:
            assert ROUTE_POLICIES[key].access in {Access.ADMIN, Access.OWNER}, key
        else:
            allowed.add(key)
    assert allowed == {
        key
        for key, policy in ROUTE_POLICIES.items()
        if policy.access is Access.REQUESTER
    }
    # What only the first administrator may do is as visible in review.
    assert {
        key for key, policy in ROUTE_POLICIES.items() if policy.access is Access.OWNER
    } == {
        "GET /api/auth/api-key",
        "POST /api/auth/api-key/regenerate",
        "GET /api/system/backups/{name}/download",
    }
    # Whoever adds a route for requesters should see it in review.
    assert len(allowed) == 66

    app.state.authentication.signed_in_user = lambda _scope: None
    for key, policy in ROUTE_POLICIES.items():
        method, path = key.split(" ")
        if policy.access is not Access.PUBLIC:
            address = re.sub(r"\{[^}]+\}", "1", path)
            assert signed_in.request(method, address).status_code == 401, key


def test_a_limited_key_narrows_its_user_and_never_widens():
    requester = Principal(2, "reader", Role.REQUESTER, scopes=frozenset({"reading"}))
    admin = Principal(1, "owner", Role.ADMIN, scopes=frozenset({"reading"}))
    reading = Policy(Access.REQUESTER, scope="reading")
    assert reading.allows(requester) and reading.allows(admin)
    assert not Policy(Access.REQUESTER).allows(admin)
    assert not Policy(Access.REQUESTER, scope="requests").allows(admin)
    assert not Policy(Access.ADMIN, scope="reading").allows(requester)
    assert not admin.is_admin


def test_the_installation_keys_open_exactly_one_route(tmp_path: Path):
    app = build(tmp_path, auth_username=LOGIN[0], auth_password=LOGIN[1])
    client = TestClient(app, raise_server_exceptions=False)
    push = client.post("/api/auth/release-push-key", auth=LOGIN).json()["api_key"]
    calendar = client.post("/api/calendar/feed", auth=LOGIN).json()["key"]
    manager = app.state.authentication

    class Unlimited:
        retry_after = begin = staticmethod(lambda *_: 0)
        failed = succeeded = finish = staticmethod(lambda *_, **_options: None)

    manager.throttle = manager.calendar_throttle = Unlimited()
    opened: dict[str, set[str]] = {"push": set(), "calendar": set()}
    for key, policy in ROUTE_POLICIES.items():
        method, path = key.split(" ")
        if method == "MOUNT" or policy.access is Access.PUBLIC:
            continue
        address = re.sub(r"\{[^}]+\}", "1", path)
        for name, answer in (
            ("push", client.request(method, address, headers={"X-Api-Key": push})),
            ("calendar", client.request(method, address, params={"key": calendar})),
        ):
            if answer.status_code != 401:
                opened[name].add(key)
    assert opened == {
        "push": {f"POST {RELEASE_PUSH_PATH}"},
        "calendar": {f"GET {CALENDAR_FEED_PATH}"},
    }


@pytest.fixture
def library(tmp_path: Path):
    app, _database = seed_reader(tmp_path)
    app.state.settings.reader_kind = "komga"
    return app


def test_a_requester_reads_the_library_without_paths_or_operational_data(library):
    client = TestClient(library)
    admin = client.get("/api/manga?fresh=true")
    page = client.get("/api/manga/series-1?compact=true")
    assert "library_path" in page.text

    as_user(library)
    answers = [
        client.get("/api/manga?fresh=true"),
        client.get("/api/manga/series-1"),
        client.get("/api/manga/series-1/reader-link"),
        client.get("/api/reader/books/book-1"),
        client.put(
            "/api/reader/series/series-1/bookmark",
            json={"release_id": "book-1", "page_index": 1},
        ),
        client.get("/api/reader/bookmarks"),
    ]
    assert [answer.status_code for answer in answers] == [200] * len(answers)
    link = answers[2].json()
    # The catalogue does not know this series: there is nothing to ask for.
    assert link["title_id"] is None
    assert {"unit", "volume"} <= set(link["books"][0])
    hidden = ("library_path", "last_check", "source_", "provider", "sha256", "monitor")
    root = str(library.state.settings.library_dir)
    for answer in answers:
        assert root not in answer.text
        for word in hidden:
            assert f'"{word}' not in answer.text.replace("artwork_sha256", ""), word
    assert answers[0].json()[0]["title"] == "Reader Example"
    books = answers[2].json()["books"]
    assert [book["label"] for book in books] == ["Volume 1", "Volume 2"]
    picture = client.get("/api/reader/books/book-1/pages/0")
    assert picture.headers["content-type"] == "image/jpeg"

    # A browser that an administrator used before gets the requester's page.
    for path, earlier in (("/api/manga", admin), ("/api/manga/series-1", page)):
        etag = {"If-None-Match": earlier.headers["etag"]}
        assert client.get(path, headers=etag).status_code == 200


def test_a_requester_keeps_reading_while_the_series_moves(library, monkeypatch):
    service = library.state.service
    comics = service.settings.data_dir.parent / "comics-disk"
    comics.mkdir()
    root_id = service.roots.add(str(comics), label="Comics disk")["id"]
    moves = LibraryMoves(service)
    as_user(library)
    client = TestClient(library)
    seen = []

    def read() -> None:
        for path in (
            "/api/manga?fresh=true",
            "/api/manga/series-1",
            "/api/manga/series-1/reader-link",
            "/api/reader/books/book-1",
            "/api/reader/books/book-1/pages/0",
            "/api/reader/books/book-1/pages/1",
            "/api/reader/bookmarks",
        ):
            answer = client.get(path)
            assert answer.status_code == 200, (path, answer.text)
            if "image" not in answer.headers["content-type"]:
                for private in (root_id, "comics-disk", "Comics disk", "library_root"):
                    assert private not in answer.text, path
            seen.append(answer.content)
        page = {"release_id": "book-1", "page_index": len(seen) % 2}
        saved = client.put("/api/reader/series/series-1/bookmark", json=page)
        assert saved.status_code == 200, saved.text

    # Before and after the copy, the new names, the new records, the clean-up.
    for name in ("_copy_files", "_publish", "_commit", "_clean"):
        step = getattr(moves, name)

        def watched(*arguments, _step=step, **options):
            read()
            result = _step(*arguments, **options)
            read()
            return result

        monkeypatch.setattr(moves, name, watched)
    book = Path(library.state.database.get_chapter("book-1")["library_path"])
    moves.request("series-1", root_id)
    asyncio.run(moves.run_pending())
    assert moves.listing() == []
    assert not book.exists()
    moved = library.state.database.get_chapter("book-1")["library_path"]
    assert Path(moved).is_relative_to(comics)
    assert len(seen) == 8 * 7
    # The same page all the way through.
    assert len(set(seen[4::7])) == 1

    for method, path in (
        ("GET", "/api/jobs"),
        ("GET", "/api/library/moves"),
        ("DELETE", "/api/library/moves/1"),
        ("GET", "/api/library/roots"),
        ("POST", "/api/manga/series-1/move"),
        ("GET", "/api/system/status"),
        ("GET", "/api/history"),
    ):
        assert client.request(method, path, json={}).status_code == 403


def rate(app, manga_id: str, source: str, rating: str | None) -> None:
    app.state.database.save_metadata_source_record(
        manga_id=manga_id,
        entity_type="work",
        entity_key="",
        source=source,
        external_id="1",
        match_confidence=1.0,
        match_reason="",
        data={"title": "Reader Example", "content_rating": rating},
        raw={},
    )


def test_a_content_limit_hides_a_series_everywhere(library):
    client = TestClient(library)
    as_user(library, content_limit="suggestive")
    paths = [
        "/api/manga/series-1",
        "/api/manga/series-1/reader-link",
        "/api/metadata/artwork/series-1/series",
        "/api/metadata/artwork/series-1/volumes/1/thumbnail/320",
        "/api/covers/local/series-1/cover.jpg",
        "/api/reader/books/book-1",
        "/api/reader/books/book-1/pages/0",
        "/api/manga/no-such-series",
    ]

    def seen() -> list[int]:
        library_list = client.get("/api/manga?fresh=true").json()
        return [len(library_list), *(client.get(path).status_code for path in paths)]

    # Nobody rated it, so nobody can say that it is within the limit.
    assert seen() == [0] + [404] * len(paths)
    hidden = {client.get(path).text for path in paths}
    assert len(hidden) == 1

    rate(library, "series-1", "mangabaka", "suggestive")
    assert seen()[:3] == [1, 200, 200]
    assert client.get("/api/reader/books/book-1/pages/0").status_code == 200
    bookmark = "/api/reader/series/series-1/bookmark"
    saved = client.put(bookmark, json={"release_id": "book-1", "page_index": 1})
    assert saved.status_code == 200
    assert len(client.get("/api/reader/bookmarks").json()) == 1

    # The strictest catalogue decides.
    rate(library, "series-1", "anilist", "nsfw")
    assert seen() == [0] + [404] * len(paths)
    assert client.get("/api/reader/bookmarks").json() == []
    assert client.delete(bookmark).status_code == 404


def test_a_converted_page_passes_the_same_check(library, monkeypatch):
    rate(library, "series-1", "mangabaka", "erotica")
    found = []

    async def convert(_cache, key, _content, _width):
        return b"small"

    monkeypatch.setattr(ReaderPageCache, "convert", convert)
    monkeypatch.setattr(
        ReaderPageCache, "find", lambda _cache, key: found.append(key) or b"small"
    )
    library.state.settings.reader_page_max_width = 600
    client = TestClient(library)
    page = "/api/reader/books/book-1/pages/0"
    as_user(library, content_limit="erotica")
    answer = client.get(page)
    assert (answer.content, len(found)) == (b"small", 1)
    as_user(library, content_limit="safe")
    known = {"If-None-Match": answer.headers["ETag"]}
    assert client.get(page).status_code == 404
    assert client.get(page, headers=known).status_code == 404
    assert len(found) == 1


def test_catalogue_search_follows_the_content_limit(library, monkeypatch):
    class Catalogue:
        name = "mangabaka"

        async def search_series(self, _query, limit):
            return [
                {"external_id": str(index), "title": rating, "content_rating": rating}
                for index, rating in enumerate(("safe", "erotica", None))
            ]

    monkeypatch.setattr(library.state.metadata, "sources", [Catalogue()])
    client = TestClient(library)
    for limit, titles in ((None, 3), ("safe", 1), ("erotica", 2)):
        as_user(library, content_limit=limit)
        answer = client.get("/api/search", params={"q": "example"})
        assert len(answer.json()["results"]) == titles, answer.text


def test_discovery_follows_the_content_limit(library, monkeypatch):
    rate(library, "series-1", "mangabaka", "erotica")
    titles = {
        # A catalogue that rates the work milder than the library's own record.
        "mb:1": {"id": "mb:1", "content_rating": "safe", "library_manga_id": "series-1"}
        | {"in_library": True},
        "mb:2": {"id": "mb:2", "content_rating": "erotica", "in_library": False},
        "mb:3": {"id": "mb:3", "content_rating": None, "in_library": False},
    }

    async def answer(*_arguments):
        return {"results": list(titles.values()), "unavailable": []}

    async def title_card(identifier):
        return titles[identifier]

    async def title(identifier):
        return {**titles[identifier], "relations": [titles["mb:2"], titles["mb:1"]]}

    library.state.settings.discovery_enabled = True
    monkeypatch.setattr(library.state.discovery, "title", title)
    for name in ("row", "genre", "similar"):
        monkeypatch.setattr(library.state.discovery, name, answer)
    monkeypatch.setattr(library.state.discovery, "title_card", title_card)
    client = TestClient(library)
    paths = ("trending", "genres/action", "titles/mb:1/similar")

    as_user(library)
    for path in paths:
        assert client.get(f"/api/discover/{path}").json() == {
            "results": [
                {**title, "title_state": "available" if title["in_library"] else None}
                for title in titles.values()
            ],
            "unavailable": [],
        }
    as_user(library, content_limit="safe")
    for path in paths:
        assert client.get(f"/api/discover/{path}").json()["results"] == [
            {**titles["mb:1"], "in_library": False, "library_manga_id": None}
            | {"title_state": None}
        ]
    page = client.get("/api/discover/titles/mb:1").json()
    assert page["library_manga_id"] is None
    assert [work["id"] for work in page["relations"]] == ["mb:1"]
    for hidden in ("mb:2", "mb:3"):
        address = f"/api/discover/titles/{hidden}"
        assert client.get(address).status_code == 404
        assert client.get(f"{address}/similar").status_code == 404


@pytest.mark.parametrize(
    ("limit", "ratings", "allowed"),
    [
        (None, [], True),
        ("safe", ["safe"], True),
        ("safe", ["safe", "suggestive"], False),
        ("erotica", ["Erotica", None], True),
        ("erotica", ["pornographic"], False),
        ("erotica", ["something new"], False),
        ("erotica", [None, ""], False),
    ],
)
def test_rating_allowed(limit, ratings, allowed):
    assert rating_allowed(limit, ratings) is allowed
