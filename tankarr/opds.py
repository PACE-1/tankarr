"""The library as a read-only catalogue for reader apps: ``/opds``.

OPDS 1.2 with the page streaming extension (PSE) 1.2 and OpenSearch: the page
streaming of comic readers is an extension of 1.2, not of OPDS 2.0.

* An app signs in with HTTP Basic and an app key for reading as the password
  (``ApiKeyStore.principal``).
* ``AccessMiddleware`` checks the content limit of every path with a series or
  book; the list of series filters with ``visible_series``.
* Files and pages are opened by the built-in reader's own functions.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from urllib.parse import quote, urlencode
from xml.etree import ElementTree

from fastapi import FastAPI, HTTPException, Query, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import FileResponse, Response

from tankarr.access import CurrentUser
from tankarr.auth import OPDS_PATH
from tankarr.content_limit import visible_series
from tankarr.database import ADOPTED_PROVIDER, Database
from tankarr.native_reader import BookAccess, _book_label, _readable_releases
from tankarr.reader_page_cache import JpegPageCache
from tankarr.readonly_libraries import READER_FORMATS

if TYPE_CHECKING:
    from tankarr.config import Settings
    from tankarr.metadata.service import MetadataService

ATOM = "http://www.w3.org/2005/Atom"
DC = "http://purl.org/dc/terms/"
PSE = "http://vaemendis.net/opds-pse/ns"
OPENSEARCH = "http://a9.com/-/spec/opensearch/1.1/"
# Some readers look for plain `feed` and `entry`, so Atom gets no prefix.
ElementTree.register_namespace("", ATOM)
ElementTree.register_namespace("dc", DC)
ElementTree.register_namespace("pse", PSE)
ElementTree.register_namespace("opensearch", OPENSEARCH)

_ATOM_TYPE = "application/atom+xml;profile=opds-catalog"
NAVIGATION = f"{_ATOM_TYPE};kind=navigation"
ACQUISITION = f"{_ATOM_TYPE};kind=acquisition"
SEARCH = "application/opensearchdescription+xml"
CBZ = "application/vnd.comicbook+zip"

SERIES_PER_PAGE = 50
# Each book on a page is opened to count its pages.
BOOKS_PER_PAGE = 25
COVER_WIDTH = 320
_COVER_BYTES = 32 * 1024 * 1024
#: What the page streaming extension lets a server send.
_STREAMED = {"image/jpeg", "image/png", "image/gif"}
_PRIVATE = {"Cache-Control": "private, no-cache", "Vary": "Authorization, Cookie"}

# What XML 1.0 cannot hold in any form.
_NOT_XML = re.compile("[^\t\n\r -퟿-�\U00010000-\U0010ffff]")


def _clean(value: object) -> str:
    return _NOT_XML.sub("", str(value or ""))


def _element(parent: ElementTree.Element, name: str, text: object) -> None:
    ElementTree.SubElement(parent, name).text = _clean(text)


def _link(parent: ElementTree.Element, rel: str, media_type: str, href: str, **more):
    attributes = {"rel": rel, "type": media_type, "href": href, **more}
    ElementTree.SubElement(parent, f"{{{ATOM}}}link", attributes)


def _date(value: object) -> str:
    """An Atom date; a missing or odd one becomes the oldest."""

    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        parsed = datetime.fromtimestamp(0, UTC)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _xml(root: ElementTree.Element, media_type: str) -> Response:
    ElementTree.indent(root)
    body = ElementTree.tostring(root, encoding="utf-8", xml_declaration=True)
    return Response(body, media_type=media_type, headers=_PRIVATE)


@dataclass(frozen=True, slots=True)
class CatalogueSeries:
    id: str
    title: str
    added_at: str
    books: int


def readable_series(database: Database) -> list[CatalogueSeries]:
    """Every series with a book that the built-in reader opens, by title."""

    formats = ",".join("?" for _ in READER_FORMATS)
    with database.connect() as connection:
        rows = connection.execute(
            f"""
            SELECT m.id, COALESCE(NULLIF(trim(m.title_override), ''),
                                  NULLIF(trim(m.metadata_title), ''),
                                  m.title) AS title,
                   MAX(c.library_added_at) AS added_at, COUNT(*) AS books
            FROM chapter_release c JOIN manga m ON m.id = c.manga_id
            LEFT JOIN adopted_file a ON a.chapter_id = c.id
            WHERE c.downloaded = 1
              AND CASE WHEN c.provider = ? THEN a.format IN ({formats})
                       ELSE lower(c.library_path) LIKE '%.cbz' END
            GROUP BY m.id
            """,
            (ADOPTED_PROVIDER, *sorted(READER_FORMATS)),
        ).fetchall()
    return sorted(
        (CatalogueSeries(**dict(row)) for row in rows),
        key=lambda series: (series.title.casefold(), series.id),
    )


class OpenBookResponse(FileResponse):
    """Send a file that is already open: a rename or another file at its path
    cannot change what the app receives."""

    def __init__(self, handle: BinaryIO, filename: str) -> None:
        self._handle = handle
        super().__init__(
            f"/dev/fd/{handle.fileno()}",
            filename=filename,
            media_type=CBZ,
            # A compressed copy would lose its length and with it the ranges.
            headers={**_PRIVATE, "Content-Encoding": "identity"},
            stat_result=os.fstat(handle.fileno()),
        )

    async def __call__(self, scope, receive, send) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            self._handle.close()


def register_opds_routes(
    app: FastAPI,
    settings: Settings,
    database: Database,
    metadata: MetadataService,
    access: BookAccess,
) -> None:
    copies = JpegPageCache(settings.data_dir / "cache" / "opds-images", settings)

    def address(*parts: object, **query: object) -> str:
        path = "/".join(quote(str(part), safe="") for part in parts)
        base = f"{settings.url_base}{OPDS_PATH}" + (f"/{path}" if path else "")
        return f"{base}?{urlencode(query)}" if query else base

    def feed(
        kind: str,
        name: str,
        title: str,
        here: tuple[str, ...],
        query: dict[str, object],
        *,
        page: int,
        page_size: int,
        total: int,
    ) -> ElementTree.Element:
        """An empty page of a feed with its links."""

        root = ElementTree.Element(f"{{{ATOM}}}feed")
        _element(root, f"{{{ATOM}}}id", f"urn:tankarr:{name}")
        _element(root, f"{{{ATOM}}}title", title)
        _element(root, f"{{{ATOM}}}updated", _date(datetime.now(UTC).isoformat()))
        author = ElementTree.SubElement(root, f"{{{ATOM}}}author")
        _element(author, f"{{{ATOM}}}name", "Tankarr")
        _link(root, "start", NAVIGATION, address())
        _link(root, "search", SEARCH, address("search.xml"))
        if here or query:
            _link(root, "up", NAVIGATION, address())
        last = max(1, math.ceil(total / page_size))
        for rel, number in (
            ("self", page),
            ("first", 1),
            ("previous", page - 1),
            ("next", page + 1),
            ("last", last),
        ):
            if rel == "self" or 1 <= number <= last:
                _link(root, rel, kind, address(*here, **query, page=number))
        _element(root, f"{{{OPENSEARCH}}}totalResults", total)
        _element(root, f"{{{OPENSEARCH}}}itemsPerPage", page_size)
        return root

    def images(entry: ElementTree.Element, *where: str) -> None:
        for rel in ("image", "image/thumbnail"):
            href = address(*where, "cover")
            _link(entry, f"http://opds-spec.org/{rel}", "image/jpeg", href)

    @app.get(OPDS_PATH, include_in_schema=False)
    def series_feed(
        user: CurrentUser,
        q: str = Query(default="", max_length=200),
        page: int = Query(default=1, ge=1, le=1_000_000),
    ):
        """All series with something to read, or those with ``q`` in the title."""

        visible = visible_series(database, user)
        words = q.casefold().split()
        found = [
            series
            for series in readable_series(database)
            if (visible is None or series.id in visible)
            and all(word in series.title.casefold() for word in words)
        ]
        root = feed(
            NAVIGATION,
            "search" if words else "series",
            f"Search: {q}" if words else "Tankarr",
            (),
            {"q": q} if words else {},
            page=page,
            page_size=SERIES_PER_PAGE,
            total=len(found),
        )
        start = (page - 1) * SERIES_PER_PAGE
        for series in found[start : start + SERIES_PER_PAGE]:
            entry = ElementTree.SubElement(root, f"{{{ATOM}}}entry")
            _element(entry, f"{{{ATOM}}}title", series.title)
            name = f"urn:tankarr:series:{quote(series.id, safe='')}"
            _element(entry, f"{{{ATOM}}}id", name)
            _element(entry, f"{{{ATOM}}}updated", _date(series.added_at))
            content = ElementTree.SubElement(
                entry, f"{{{ATOM}}}content", {"type": "text"}
            )
            content.text = "1 book" if series.books == 1 else f"{series.books} books"
            _link(entry, "subsection", ACQUISITION, address("series", series.id))
            images(entry, "series", series.id)
        return _xml(root, NAVIGATION)

    @app.get(f"{OPDS_PATH}/search.xml", include_in_schema=False)
    def search_description():
        root = ElementTree.Element("OpenSearchDescription", {"xmlns": OPENSEARCH})
        _element(root, "ShortName", "Tankarr")
        _element(root, "Description", "Search the library by title")
        _element(root, "InputEncoding", "UTF-8")
        # The specification's example has this kind and apps look for it,
        # although the answer lists series.
        template = f"{address()}?q={{searchTerms}}"
        ElementTree.SubElement(root, "Url", type=ACQUISITION, template=template)
        return _xml(root, SEARCH)

    def book_entry(
        root: ElementTree.Element, series: dict[str, Any], release_id: str
    ) -> None:
        try:
            release, path, pages = access.settled(
                release_id, lambda: access.book(release_id)
            )
            folder = path.is_dir()
            size = path.stat().st_size
        except (HTTPException, OSError):
            # Not readable now: an app could do nothing with it.
            return
        entry = ElementTree.SubElement(root, f"{{{ATOM}}}entry")
        label = f"{series['title']} - {_book_label(release)}"
        _element(entry, f"{{{ATOM}}}title", label)
        name = f"urn:tankarr:book:{quote(release_id, safe='')}"
        _element(entry, f"{{{ATOM}}}id", name)
        updated = release.get("library_added_at") or release.get("updated_at")
        _element(entry, f"{{{ATOM}}}updated", _date(updated))
        for person in _names(series.get("authors")):
            author = ElementTree.SubElement(entry, f"{{{ATOM}}}author")
            _element(author, f"{{{ATOM}}}name", person)
        if release.get("language"):
            _element(entry, f"{{{DC}}}language", release["language"])
        images(entry, "books", release_id)
        if not folder:
            _link(
                entry,
                "http://opds-spec.org/acquisition",
                CBZ,
                address("books", release_id, "file", f"{_file_name(label)}.cbz"),
                length=str(size),
            )
        first = Path(pages[0]).suffix.casefold()
        streamed = {".png": "image/png", ".gif": "image/gif"}.get(first, "image/jpeg")
        _link(
            entry,
            "http://vaemendis.net/opds-pse/stream",
            streamed,
            f"{address('books', release_id, 'pages')}/{{pageNumber}}",
            **{f"{{{PSE}}}count": str(len(pages))},
        )

    @app.get(f"{OPDS_PATH}/series/{{manga_id}}", include_in_schema=False)
    def books_feed(manga_id: str, page: int = Query(default=1, ge=1, le=1_000_000)):
        try:
            series = database.get_manga(manga_id, include_logical_counts=False)
        except KeyError as exc:
            raise HTTPException(404, "Series not found") from exc
        books = _readable_releases(database, manga_id)
        root = feed(
            ACQUISITION,
            f"series:{quote(manga_id, safe='')}",
            series["title"],
            ("series", manga_id),
            {},
            page=page,
            page_size=BOOKS_PER_PAGE,
            total=len(books),
        )
        start = (page - 1) * BOOKS_PER_PAGE
        for book in books[start : start + BOOKS_PER_PAGE]:
            book_entry(root, series, str(book["id"]))
        return _xml(root, ACQUISITION)

    async def read_page(release_id: str, page_index: int):
        """One page as it is in the book."""

        async with access.page_reads:
            read, close, etag, media_type = await run_in_threadpool(
                access.settled,
                release_id,
                lambda: access.open_page(release_id, page_index),
                lambda page: page[1](),
            )
            try:
                return await run_in_threadpool(read), etag, media_type
            except Exception as exc:
                raise HTTPException(422, "The book cannot be read") from exc
            finally:
                close()

    async def picture(
        request: Request, content: bytes, media_type: str, key: str | None, width: int
    ) -> Response:
        """A JPEG copy; the picture itself when that is not possible now."""

        headers = {**_PRIVATE, "Cache-Control": "private, max-age=86400"}
        if key:
            headers["ETag"] = f'"{key}"'
            if request.headers.get("if-none-match") == headers["ETag"]:
                return Response(status_code=304, headers=headers)
            copy = await run_in_threadpool(copies.find, key)
            copy = copy or await copies.convert(key, content, width)
            if copy:
                return Response(copy, media_type="image/jpeg", headers=headers)
        return Response(content, media_type=media_type, headers=_PRIVATE)

    async def book_cover(request: Request, release_id: str) -> Response:
        content, etag, media_type = await read_page(release_id, 0)
        width = min(COVER_WIDTH, copies.max_width)
        key = copies.key(release_id, 0, etag, width)
        return await picture(request, content, media_type, key, width)

    @app.get(
        f"{OPDS_PATH}/books/{{release_id}}/pages/{{page_index}}",
        include_in_schema=False,
    )
    async def streamed_page(release_id: str, page_index: int, request: Request):
        content, etag, media_type = await read_page(release_id, page_index)
        if media_type not in _STREAMED:
            width = copies.max_width
            key = copies.key(release_id, page_index, etag, width)
            return await picture(request, content, media_type, key, width)
        headers = {**_PRIVATE, "Cache-Control": "private, max-age=86400", "ETag": etag}
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
        return Response(content, media_type=media_type, headers=headers)

    @app.get(f"{OPDS_PATH}/books/{{release_id}}/cover", include_in_schema=False)
    async def first_page_as_cover(release_id: str, request: Request):
        return await book_cover(request, release_id)

    @app.get(f"{OPDS_PATH}/series/{{manga_id}}/cover", include_in_schema=False)
    async def series_cover(manga_id: str, request: Request):
        def artwork() -> tuple[bytes, str, str]:
            path, media_type, digest = metadata.artwork_response(manga_id)
            if path.stat().st_size > _COVER_BYTES:
                raise FileNotFoundError(path)
            content = path.read_bytes()
            return content, media_type, digest or hashlib.sha256(content).hexdigest()

        try:
            content, media_type, digest = await run_in_threadpool(artwork)
        except (KeyError, OSError):
            # A series that only exists as files: its first book has a cover.
            books = await run_in_threadpool(_readable_releases, database, manga_id)
            if not books:
                raise HTTPException(404, "Cover not found") from None
            return await book_cover(request, str(books[0]["id"]))
        width = min(COVER_WIDTH, copies.max_width)
        key = copies.key(manga_id, 0, digest, width)
        return await picture(request, content, media_type, key, width)

    # Some apps ask for the size first.
    @app.api_route(
        f"{OPDS_PATH}/books/{{release_id}}/file/{{filename}}",
        methods=["GET", "HEAD"],
        include_in_schema=False,
    )
    def book_file(release_id: str, filename: str):
        """The book as one file, whole or in ranges. ``filename`` is for the app."""

        def open_book() -> tuple[dict[str, Any], BinaryIO]:
            release, path, _pages = access.book(release_id)
            if path.is_dir():
                raise HTTPException(404, "This book is a folder of pages")
            handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb")
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                handle.close()
                raise HTTPException(404, "The library file is unavailable")
            return release, handle

        try:
            release, handle = access.settled(
                release_id, open_book, lambda opened: opened[1].close()
            )
        except OSError as exc:
            raise HTTPException(404, "The library file is unavailable") from exc
        try:
            series = database.get_manga(
                str(release["manga_id"]), include_logical_counts=False
            )
            label = f"{series['title']} - {_book_label(release)}"
            return OpenBookResponse(handle, f"{_file_name(label)}.cbz")
        except BaseException:
            handle.close()
            raise


def _names(authors: object) -> Iterable[str]:
    for author in authors if isinstance(authors, list) else ():
        name = author.get("name") if isinstance(author, dict) else author
        if _clean(name).strip():
            yield str(name)


def _file_name(label: str) -> str:
    """A name every file system takes; the library's own path stays private."""

    return " ".join(re.sub(r'[\\/:*?"<>|\x00-\x1f\x7f]', " ", label).split())[:120]
