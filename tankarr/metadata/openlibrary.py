"""Open Library volume edition catalogue (covers, ISBNs, years, page counts).

Queries Open Library in one bulk search per series using canonical title and
author, then applies strict title, volume-token, format, and creator matching
so box sets, packs, spin-offs, and mismatched formats are excluded.
"""

from __future__ import annotations

import re
from typing import Any

from tankarr import USER_AGENT
from tankarr.config import Settings
from tankarr.metadata.base import (
    MetadataSource,
    _creator_overlap,
    clean_text,
    normalized_title,
)
from tankarr.providers.base import ProviderHTTP

SEARCH_URL = "https://openlibrary.org/search.json"
COVER_URL = "https://covers.openlibrary.org/b/id/{cover_id}-L.jpg?default=false"
SEARCH_FIELDS = (
    "key,title,author_name,isbn,cover_i,first_publish_year,publisher,"
    "number_of_pages_median"
)

# Reject multi-volume bundles, box sets, and omnibus editions.
BUNDLE_PATTERN = re.compile(
    r"\b(?:box\s*set|omnibus|3-in-1|2-in-1|pack|bundle|collection|complete\s+set"
    r"|vols?\.?\s*\d+\s*[-–&]\s*\d+|t\d+\s*[-–&]\s*t?\d+)\b",
    re.IGNORECASE,
)
NOVEL_HINT_PATTERN = re.compile(
    r"\((?:light\s+)?novel\)|\blight\s+novel\b", re.IGNORECASE
)

# Match an explicit volume suffix at the end of a title (with optional subtitle).
EXPLICIT_VOLUME_PATTERN = re.compile(
    r"^(?P<base>.+?)"
    r"(?:[,:\-\s]+)"
    r"(?:(?P<marker>vol(?:ume)?\.?|tome|band|bd\.?|t(?=\d)|v(?=\d)|#)\s*)"
    r"(?P<num>\d{1,3})(?:\s*(?:[:\-–]\s*.+|\([^)]*\)))?$",
    re.IGNORECASE,
)
# Match a bare trailing volume number like "Chainsaw Man 1" or "ONE PIECE 105".
TRAILING_NUMBER_PATTERN = re.compile(
    r"^(?P<base>.+?)\s+(?P<num>\d{1,3})(?:\s*\([^)]*\))?$"
)


def _positive_integer(value: object) -> int | None:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _extract_volume_info(title: str) -> tuple[str, str, bool] | None:
    """Return ``(base_title, volume_number, is_english_vol_marker)`` or ``None``."""

    cleaned = clean_text(title)
    if not cleaned or BUNDLE_PATTERN.search(cleaned):
        return None
    match = EXPLICIT_VOLUME_PATTERN.match(cleaned)
    if match:
        number = _positive_integer(match.group("num"))
        if number is None:
            return None
        marker = clean_text(match.group("marker")).casefold()
        is_english = marker.startswith("vol")
        return clean_text(match.group("base")), str(number), is_english
    trailing = TRAILING_NUMBER_PATTERN.match(cleaned)
    if trailing:
        number = _positive_integer(trailing.group("num"))
        if number is None:
            return None
        return clean_text(trailing.group("base")), str(number), False
    return None


def _title_key(title: str) -> str:
    """The title without its spelling variants: case, punctuation, spacing and
    a leading article. Two titles are one work only when these are equal:
    "Dragon Ball Z" is one letter away from "Dragon Ball" and another work."""

    # "SPY×FAMILY" is catalogued as "Spy x Family".
    words = normalized_title(title.replace("×", " x ")).split()
    if words[:1] == ["the"] and len(words) > 1:
        words = words[1:]
    return "".join(words)


def _pick_isbn(raw_isbns: object) -> str | None:
    if not isinstance(raw_isbns, list):
        return None
    cleaned = [
        re.sub(r"[^0-9Xx]", "", str(item)) for item in raw_isbns if clean_text(item)
    ]
    isbn13 = next(
        (code for code in cleaned if len(code) == 13 and code.isdigit()), None
    )
    if isbn13:
        return isbn13
    return next((code for code in cleaned if len(code) == 10), None)


def _pick_publisher(raw_publishers: object) -> str | None:
    if not isinstance(raw_publishers, list):
        return None
    for item in raw_publishers:
        text = clean_text(item)
        if text:
            return text
    return None


def normalize_openlibrary_volumes(
    docs: list[dict[str, Any]],
    series: dict[str, Any],
) -> list[dict[str, Any]]:
    """Filter and normalize Open Library search docs into single-volume records."""

    series_titles = [
        clean_text(t)
        for t in [
            series.get("title"),
            series.get("original_title"),
            *(series.get("alternate_titles") or []),
        ]
        if clean_text(t)
    ]
    series_keys = {key for title in series_titles if (key := _title_key(title))}
    if not series_keys:
        return []
    series_authors = [
        clean_text(a) for a in (series.get("authors") or []) if clean_text(a)
    ]
    work_type = clean_text(series.get("work_type")).casefold()
    allow_novels = work_type in {"novel", "light novel", "light_novel", "book"}

    best_by_volume: dict[str, tuple[tuple[int, int, int, int], dict[str, Any]]] = {}
    for doc in docs:
        if not isinstance(doc, dict):
            continue
        raw_title = clean_text(doc.get("title"))
        if not raw_title:
            continue
        if not allow_novels and NOVEL_HINT_PATTERN.search(raw_title):
            continue
        parsed = _extract_volume_info(raw_title)
        if parsed is None:
            continue
        base_title, volume_number, is_english_marker = parsed
        if _title_key(base_title) not in series_keys:
            continue
        doc_authors = [
            clean_text(a) for a in (doc.get("author_name") or []) if clean_text(a)
        ]
        if series_authors and doc_authors:
            if _creator_overlap(series_authors, doc_authors) < 0.45:
                continue

        cover_id = _positive_integer(doc.get("cover_i"))
        isbn = _pick_isbn(doc.get("isbn"))
        page_count = _positive_integer(doc.get("number_of_pages_median"))
        year = _positive_integer(doc.get("first_publish_year"))
        publisher = _pick_publisher(doc.get("publisher"))
        key = clean_text(doc.get("key"))
        if not key:
            continue

        record: dict[str, Any] = {
            "source": "openlibrary",
            "external_id": key,
            "volume_number": volume_number,
            "issue_number": volume_number,
            "issue_title": raw_title,
            "description": "",
            "publisher": publisher,
            "release_date": str(year) if year else None,
            "isbn": isbn,
            "page_count": page_count,
            "cover": (
                {"url": COVER_URL.format(cover_id=cover_id)} if cover_id else None
            ),
            "links": [
                {"label": "Open Library", "url": f"https://openlibrary.org{key}"}
            ],
            "work_type": series.get("work_type") or "Manga",
        }
        rank = (
            1 if cover_id else 0,
            1 if is_english_marker else 0,
            1 if isbn else 0,
            1 if page_count else 0,
        )
        current = best_by_volume.get(volume_number)
        if current is None or rank > current[0]:
            best_by_volume[volume_number] = (rank, record)

    return [
        entry[1]
        for _, entry in sorted(best_by_volume.items(), key=lambda pair: int(pair[0]))
    ]


class OpenLibraryMetadataSource(MetadataSource):
    name = "openlibrary"
    label = "Open Library"
    supports_series = False
    supports_volumes = True
    automatic_matching = False

    def __init__(self, settings: Settings):
        self.settings = settings
        self.api = ProviderHTTP(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout_seconds=min(settings.request_timeout_seconds, 15.0),
            requests_per_second=2.0,
        )

    @property
    def configured(self) -> bool:
        return True

    async def search_series(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        return []

    async def get_series(self, external_id: str) -> dict[str, Any]:
        raise NotImplementedError(
            "Open Library is configured as a volume-edition source only"
        )

    async def list_volumes(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        title = clean_text(series.get("title"))
        if not title:
            return []
        authors = [
            clean_text(a) for a in (series.get("authors") or []) if clean_text(a)
        ]
        params: dict[str, str] = {
            "title": title,
            "limit": "100",
            "fields": SEARCH_FIELDS,
        }
        if authors:
            params["author"] = authors[0]
        # The first search of a new series waits for this answer, so a server
        # that does not respond is asked once; the next refresh asks again.
        response = await self.api.request(
            "GET", SEARCH_URL, params=params, retry_timeouts=False
        )
        payload = response.json()
        docs = payload.get("docs") if isinstance(payload, dict) else None
        if not isinstance(docs, list):
            docs = []
        if not docs and "author" in params:
            # Retry once without author in case of romanization/kanji mismatch.
            fallback_params = {
                "title": title,
                "limit": "100",
                "fields": SEARCH_FIELDS,
            }
            response = await self.api.request(
                "GET", SEARCH_URL, params=fallback_params, retry_timeouts=False
            )
            payload = response.json()
            docs = payload.get("docs") if isinstance(payload, dict) else []
            if not isinstance(docs, list):
                docs = []
        return normalize_openlibrary_volumes(docs, series)

    async def aclose(self) -> None:
        await self.api.aclose()


__all__ = ["OpenLibraryMetadataSource", "normalize_openlibrary_volumes"]
