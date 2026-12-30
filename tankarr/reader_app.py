"""The API of the Tankarr Reader app for iPhone and iPad, under ``/v1``.

The app connects to the address of this server with the Tankarr login. These
routes give it a small and stable view of the library: only the fields it
shows, never paths, settings or source addresses. The app can read, and save
the one bookmark a series has, which it shares with the built-in reader.

An added account sees what it sees elsewhere: the series within its content
limit, with the fields of ``requester_view``. Paths name their series
``manga_id`` and their book ``release_id``, so that ``AccessMiddleware`` checks
the limit before a route runs.

The field names are a contract with released versions of the app: add
optional ones, never rename or remove them.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from tankarr import fastjson
from tankarr.access import CurrentUser, Principal
from tankarr.config import Settings
from tankarr.content_limit import visible_series
from tankarr.database import Database
from tankarr.native_reader import (
    NativeReaderRoutes,
    book_label,
    readable_releases,
)
from tankarr.reader_index import chapter_suffix, chapter_summary, indexes
from tankarr.requester_view import requester_series

# The identifiers the app accepts in a path.
_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,159}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_COVER_WIDTH = 640
_PRIVATE = {"Cache-Control": "private, no-store"}

# Public catalogue pages the app may open, and the only addresses it is given.
CATALOGUES = {
    "mangabaka": ("MangaBaka", r"https://mangabaka\.org/[0-9]+"),
    "myanimelist": (
        "MyAnimeList",
        r"https://(?:www\.)?myanimelist\.net/manga/[0-9]+",
    ),
    "anilist": ("AniList", r"https://anilist\.co/manga/[0-9]+"),
    "mangaupdates": (
        "MangaUpdates",
        r"https://(?:www\.)?mangaupdates\.com/series/[0-9a-z]+",
    ),
    "kitsu": ("Kitsu", r"https://kitsu\.(?:app|io)/manga/[0-9]+"),
    "animeplanet": (
        "Anime-Planet",
        r"https://(?:www\.)?anime-planet\.com/manga/[0-9a-z-]+",
    ),
    "anime_news_network": (
        "Anime News Network",
        r"https://(?:www\.)?animenewsnetwork\.com/encyclopedia/manga\.php\?id=[0-9]+",
    ),
}


class ReaderBookmark(BaseModel):
    """A page of a book, counted from zero."""

    model_config = ConfigDict(extra="forbid", strict=True)

    book_id: str = Field(pattern=f"^{_IDENTIFIER.pattern}$")
    page_index: int = Field(ge=0, lt=100_000)


def _is_identifier(value: object) -> bool:
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _revision(value: object) -> str | None:
    return value if isinstance(value, str) and _SHA256.fullmatch(value) else None


def _micros(value: object) -> int | None:
    """Microseconds since 1970 of a stored timestamp, for sorting in the app."""

    try:
        instant = datetime.fromisoformat(str(value or ""))
    except ValueError:
        return None
    if instant.tzinfo is None:
        return None
    return (instant - _EPOCH) // timedelta(microseconds=1)


def _year(value: object) -> int | None:
    return value if type(value) is int and 1000 <= value <= 9999 else None


def catalogue_links(*candidate_lists: object) -> list[dict[str, str]]:
    """One link per known catalogue; the first list that has it decides."""

    links: dict[str, dict[str, str]] = {}
    for candidates in candidate_lists:
        for candidate in candidates if isinstance(candidates, list) else []:
            source, url = _dict(candidate).get("source"), _dict(candidate).get("url")
            if source not in CATALOGUES or source in links or not isinstance(url, str):
                continue
            label, pattern = CATALOGUES[source]
            if re.fullmatch(pattern, url):
                links[source] = {"source": source, "label": label, "url": url}
    return [links[source] for source in CATALOGUES if source in links]


def publication_status(series: dict[str, Any]) -> str:
    """ongoing, completed, hiatus, cancelled or unknown."""

    publication = _dict(series.get("publication"))
    override = str(series.get("status_override") or "").strip().casefold()
    raw = (
        {override}
        if override
        else {
            str(value or "").strip().casefold()
            for value in (publication.get("raw_status"), series.get("status"))
        }
    )
    if raw & {"abandoned", "cancelled", "canceled", "discontinued"}:
        return "cancelled"
    if (not override and publication.get("paused")) or raw & {
        "hiatus",
        "on_hiatus",
        "paused",
    }:
        return "hiatus"
    state = override or str(publication.get("status") or "").strip().casefold()
    if state in {"ended", "completed", "finished"}:
        return "completed"
    if state in {"continuing", "ongoing", "releasing", "publishing"}:
        return "ongoing"
    return "unknown"


def _aliases(series: dict[str, Any]) -> list[str]:
    """Romanized, native and other titles, which the app only searches."""

    metadata = _dict(series.get("metadata"))
    seen = {str(series.get("title") or "").strip().casefold()}
    aliases = []
    for value in (
        metadata.get("display_title"),
        metadata.get("title"),
        *(metadata.get("alternate_titles") or []),
    ):
        alias = value.strip() if isinstance(value, str) else ""
        if alias and alias.casefold() not in seen:
            seen.add(alias.casefold())
            aliases.append(alias)
    return aliases[:40]


def _sort_year(series: dict[str, Any]) -> int | None:
    """The year of the work, else of its first edition in the chosen language."""

    metadata = _dict(series.get("metadata"))
    original = _year(metadata.get("year")) or _year(series.get("year"))
    if original:
        return original
    language = str(series.get("preferred_language") or "").casefold()
    same_language, unlabelled = [], []
    for edition in metadata.get("editions") or []:
        year = _year(_dict(edition).get("publication_year"))
        code = str(_dict(edition).get("language") or "").casefold()
        if year and code == language:
            same_language.append(year)
        elif year and not code:
            unlabelled.append(year)
    return min(same_language or unlabelled, default=None)


def _sort_author(series: dict[str, Any]) -> str | None:
    authors = _dict(series.get("metadata")).get("authors") or series.get("authors")
    return next(
        (
            name.strip()
            for name in authors or []
            if isinstance(name, str) and name.strip()
        ),
        None,
    )


def _gaps(series: dict[str, Any]) -> dict[str, Any]:
    """Books still expected, and owned books without a chapter index."""

    counts = _dict(series.get("library_count"))
    up_to_date = series.get("library_status_override") == "up_to_date"
    # A series that waits for its ending has no gaps yet.
    settled = up_to_date or series.get("monitor_mode") == "on_completion"
    gaps: dict[str, Any] = {
        "missing_count": 0
        if settled
        else max(0, int(counts.get("missing_count") or 0)),
        "missing_unit": "chapter" if counts.get("unit") == "chapter" else "volume",
    }
    status = _dict(series.get("library_status"))
    if "missing_indexing_volumes" in status and not up_to_date:
        gaps["missing_indexing_volumes"] = status["missing_indexing_volumes"]
    return gaps


def library_item(series: dict[str, Any]) -> dict[str, Any] | None:
    """What the app shows of a series; None when there is nothing to show."""

    if not _is_identifier(series.get("id")):
        return None
    owned = int(series.get("downloaded_count") or 0)
    mode = series.get("monitor_mode")
    gaps = _gaps(series)
    # A followed series may have no books yet: Tankarr waits for its ending or
    # is still looking for them. The app shows it, marked as such.
    waiting = mode == "on_completion"
    wanted = mode in {"all", "future", "existing"} and gaps["missing_count"]
    if not owned and not waiting and not wanted:
        return None
    revision = _revision(series.get("artwork_sha256"))
    return {
        "id": series["id"],
        "title": str(series.get("title") or ""),
        "description": str(series.get("description") or ""),
        "authors": [
            name for name in series.get("authors") or [] if isinstance(name, str)
        ],
        "language": str(series.get("preferred_language") or ""),
        "books_count": owned,
        "cover_path": f"/v1/series/{series['id']}/cover",
        **({"cover_revision": revision} if revision else {}),
        "status": publication_status(series),
        "category": series.get("category") or "unknown",
        "awaiting_completion": waiting,
        **gaps,
        "aliases": _aliases(series),
        "added_at_micros": _micros(series.get("created_at")),
        "sort_year": _sort_year(series),
        "sort_author": _sort_author(series),
        "last_update_micros": _micros(series.get("last_library_update")),
        "last_update_estimated": bool(series.get("last_library_update_estimated")),
        "catalogue_links": catalogue_links(
            series.get("external_correlations"),
            [{"source": "mangabaka", "url": series.get("source_url")}],
        ),
    }


def library_items(payload: bytes, *, admin: bool = True) -> list[dict[str, Any]]:
    """The series of a library snapshot; without ``admin``, as a requester sees
    them: only those with books, and nothing about what Tankarr follows."""

    items = [
        library_item(series if admin else requester_series(series))
        for series in json.loads(payload)
    ]
    return sorted(
        (item for item in items if item is not None),
        key=lambda item: item["title"].casefold(),
    )


def book_item(
    release: dict[str, Any], index: dict[str, Any], *, admin: bool = True
) -> dict[str, Any] | None:
    """A readable book of a series, as the app lists it.

    A release title may quote a download, so only an administrator gets it.
    """

    if not _is_identifier(release.get("id")):
        return None
    label = book_label(release)
    title = str(release.get("title") or "").strip() if admin else ""
    if title.casefold() in {label.casefold(), "uploaded source archive"}:
        title = ""
    label += chapter_suffix(index)
    revision = _revision(release.get("library_sha256"))
    return {
        "id": release["id"],
        "label": label,
        "title": title,
        "volume": str(release.get("volume") or ""),
        "chapter": str(release.get("chapter") or ""),
        "unit": str(release.get("release_unit") or "chapter"),
        "language": str(release.get("language") or ""),
        "library_added_at_micros": _micros(release.get("library_added_at")),
        "library_added_estimated": bool(release.get("library_added_estimated")),
        **({"content_revision": revision} if revision else {}),
    }


def open_book(book: dict[str, Any], revision: str | None) -> dict[str, Any]:
    """The built-in reader's manifest under the names the app expects."""

    markers = book.get("chapter_markers")
    return {
        "id": book["release_id"],
        "series_id": book["manga_id"],
        "series_title": str(book.get("series_title") or ""),
        "title": book["book_title"],
        "page_count": book["page_count"],
        "page_index": book["page_index"],
        "bookmarked": book["bookmarked"],
        "bookmark_page_index": book["bookmark_page_index"],
        "direction": book["reading_direction"],
        "mode": book["display_mode"],
        "previous_id": book["previous_release_id"],
        "next_id": book["next_release_id"],
        **({"chapter_markers": markers} if markers else {}),
        **({"content_revision": revision} if revision else {}),
    }


def bookmark_item(bookmark: dict[str, Any]) -> dict[str, Any]:
    return {
        "series_id": bookmark["manga_id"],
        "series_title": str(bookmark.get("manga_title") or ""),
        "book_id": bookmark["chapter_id"],
        "label": str(bookmark.get("label") or ""),
        "page_index": bookmark["page_index"],
        "updated_at": str(bookmark.get("updated_at") or ""),
    }


def instance_id(settings: Settings) -> str:
    """A name for this library that survives a restore, a move or a new login.

    The app keeps downloads and unsent bookmarks per server and refuses
    another one that answers at the same address.
    """

    try:
        identity = (settings.data_dir / ".tankarr-library-id").read_text("ascii")
    except (OSError, ValueError):
        identity = ""
    if not identity.strip():
        raise HTTPException(status_code=503, detail="The library is not ready yet")
    return hashlib.sha256(f"tankarr-reader:{identity.strip()}".encode()).hexdigest()[
        :32
    ]


def register_reader_app_routes(
    app: FastAPI,
    settings: Settings,
    database: Database,
    reader: NativeReaderRoutes,
    *,
    library_snapshot: Callable[[bool], Awaitable[bytes]],
    series_metadata: Callable[[str], dict[str, Any]],
    cover: Callable[..., Awaitable[Response]],
) -> None:
    # The snapshot changes only with the library: convert each one once for
    # administrators and once for requesters.
    converted: dict[bool, tuple[bytes, list[dict[str, Any]], bytes]] = {}

    def render(items: list[dict[str, Any]]) -> bytes:
        return fastjson.dumps({"items": items, "read_only": True})

    async def library(
        user: Principal, refresh: bool = False
    ) -> tuple[list[dict[str, Any]], bytes]:
        payload = await library_snapshot(refresh)
        current = converted.get(user.is_admin)
        if current is None or current[0] is not payload:
            items = await run_in_threadpool(library_items, payload, admin=user.is_admin)
            current = converted[user.is_admin] = (payload, items, render(items))
        # Asked every time: a new rating counts before the next snapshot.
        visible = await run_in_threadpool(visible_series, database, user)
        if visible is None:
            return current[1], current[2]
        items = [item for item in current[1] if item["id"] in visible]
        return items, render(items)

    def private(payload: object) -> Response:
        body = payload if isinstance(payload, bytes) else fastjson.dumps(payload)
        return Response(body, media_type="application/json", headers=_PRIVATE)

    @app.get("/v1/status")
    def status():
        # read_only describes the library: bookmarks can be written.
        return private(
            {
                "name": "Tankarr Reader",
                "api_version": 1,
                "instance_id": instance_id(settings),
                "read_only": True,
                "reading_state_writable": not settings.restored_safe_mode,
                "following_writable": False,
                "push_notifications_available": False,
            }
        )

    @app.get("/v1/library")
    async def list_library(request: Request, user: CurrentUser):
        # The app asks for exact counts when it connects or is pulled to refresh.
        refresh = request.headers.get("cache-control") == "no-cache"
        _items, body = await library(user, refresh)
        return private(body)

    @app.get("/v1/series/{manga_id}")
    def list_books(manga_id: str, user: CurrentUser):
        try:
            database.get_manga(manga_id, include_logical_counts=False)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Series not found") from exc
        entries = indexes(settings.data_dir)
        books = [
            book_item(release, chapter_summary(release, entries), admin=user.is_admin)
            for release in readable_releases(database, manga_id)
        ]
        return private({"books": [book for book in books if book is not None]})

    @app.get("/v1/series/{manga_id}/cover")
    async def series_cover(manga_id: str, request: Request):
        return await cover(manga_id, _COVER_WIDTH, request, None)

    @app.get("/v1/series/{manga_id}/catalogues")
    async def series_catalogues(manga_id: str, user: CurrentUser):
        items, _body = await library(user)
        item = next((item for item in items if item["id"] == manga_id), None)
        if item is None:
            raise HTTPException(status_code=404, detail="Series not found")
        if not user.is_admin:
            # The sources of a series are an administrator's, as in the browser.
            return private({"items": item["catalogue_links"]})
        metadata = await run_in_threadpool(series_metadata, manga_id)
        data = _dict(_dict(metadata.get("series")).get("data"))
        return private(
            {
                "items": catalogue_links(
                    data.get("external_sources"), item["catalogue_links"]
                )
            }
        )

    @app.get("/v1/books/{release_id}")
    async def get_book(release_id: str, user: CurrentUser):
        book = await run_in_threadpool(reader.read_book, release_id, user)
        release = await run_in_threadpool(database.get_chapter, release_id)
        return private(open_book(book, _revision(release.get("library_sha256"))))

    app.add_api_route(
        "/v1/books/{release_id}/pages/{page_index}", reader.read_page, methods=["GET"]
    )

    @app.get("/v1/bookmarks")
    def list_bookmarks(user: CurrentUser):
        items = reader.list_bookmarks(user)
        return private({"items": [bookmark_item(item) for item in items]})

    @app.put("/v1/series/{manga_id}/bookmark")
    async def save_bookmark(manga_id: str, bookmark: ReaderBookmark, user: CurrentUser):
        await run_in_threadpool(
            reader.save_bookmark,
            manga_id,
            {"release_id": bookmark.book_id, "page_index": bookmark.page_index},
            user,
        )
        saved = await run_in_threadpool(reader.list_bookmarks, user)
        kept = next((each for each in saved if each["manga_id"] == manga_id), None)
        if kept is None:
            raise HTTPException(
                status_code=409, detail="The bookmark was removed at the same time"
            )
        return private(bookmark_item(kept))

    @app.delete("/v1/series/{series_id}/bookmark")
    def delete_bookmark(series_id: str, user: CurrentUser):
        # Not ``manga_id``: the content limit must not refuse this one, or the
        # app would repeat it for ever. It removes only the user's own bookmark
        # and answers the same for a hidden, a missing and a visible series.
        try:
            reader.delete_bookmark(series_id, user)
        except HTTPException as exc:
            # The app repeats a removal until it succeeds and sends nothing else
            # before that. A series that is gone has no bookmark either.
            if exc.status_code != 404:
                raise
        return private({"removed": True, "series_id": series_id})

    @app.get("/v1/{path:path}", include_in_schema=False)
    def unknown(path: str):
        # Not the web interface, which answers every other unknown address.
        raise HTTPException(status_code=404, detail="Not found")
