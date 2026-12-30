"""What a requester sees of the library: allow-lists over the admin's payloads.

A new field in a library or series payload stays invisible here until someone
adds its name. Never add file paths, sources, download state, error texts or
settings.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from tankarr import fastjson
from tankarr.access import Principal
from tankarr.content_limit import visible_series
from tankarr.database import Database

_METADATA_FIELDS = frozenset(
    {
        "alternate_titles",
        "authors",
        "collected",
        "content_kind",
        "cover_url",
        "description",
        "display_title",
        "editions",
        "genres",
        "publisher",
        "status",
        "title",
        "year",
    }
)
_SERIES_FIELDS = frozenset(
    {
        "id",
        "title",
        "description",
        "authors",
        "artwork_url",
        "artwork_sha256",
        "cover_url",
        "book_total_count",
        "category",
        "chapter_count",
        "chapter_total_count",
        "created_at",
        "downloaded_count",
        "effective_series_unit",
        "last_library_update",
        "last_library_update_estimated",
        "library_count",
        "library_status_override",
        "numbered_chapter_count",
        "numbered_volume_count",
        "original_language",
        "preferred_language",
        "publication",
        "status",
        "status_override",
        "year",
    }
)


def requester_series(series: Mapping[str, Any]) -> dict[str, Any]:
    """One series card or page without anything operational."""

    shown = {key: value for key, value in series.items() if key in _SERIES_FIELDS}
    metadata = series.get("metadata")
    if isinstance(metadata, Mapping):
        shown["metadata"] = {
            key: value for key, value in metadata.items() if key in _METADATA_FIELDS
        }
    return shown


def requester_series_payload(payload: bytes) -> bytes:
    return fastjson.dumps(requester_series(json.loads(payload)))


class RequesterLibrary:
    """The library list per content limit, rendered again when the list changes."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self._rendered: dict[str | None, tuple[bytes, bytes]] = {}

    def render(self, payload: bytes, principal: Principal) -> bytes:
        previous = self._rendered.get(principal.content_limit)
        if previous is not None and previous[0] is payload:
            return previous[1]
        visible = visible_series(self.database, principal)
        shown = fastjson.dumps(
            [
                requester_series(series)
                for series in json.loads(payload)
                if visible is None or str(series["id"]) in visible
            ]
        )
        self._rendered[principal.content_limit] = payload, shown
        return shown


def requester_reader_link(
    link: Mapping[str, Any], title_id: str | None
) -> dict[str, Any]:
    """``title_id``: the catalogue title of the series, to ask for more of it."""

    shown = {key: link.get(key) for key in ("reader", "available", "books", "bookmark")}
    return {**shown, "title_id": title_id}


def requester_book(book: Mapping[str, Any]) -> dict[str, Any]:
    """A book as the reader shows it, without the tools that edit its index."""

    return {
        key: value
        for key, value in book.items()
        if key not in {"index_revision", "index_suggestions"}
    }
