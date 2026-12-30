"""Kind of work shown in the Library: manga, manhwa, manhua, comic or novel.

A category chosen by hand (``category_override``) decides first; then the
catalogue subtype; otherwise the work family
(``content_kind``) together with the original language; otherwise the
original language alone. Comics from any western country share one
category, every prose work is a novel, and a webtoon goes by its origin.
"""

from __future__ import annotations

import re
from typing import Any, Literal, get_args

SeriesCategory = Literal[
    "manga",
    "manhwa",
    "manhua",
    "comic",
    "novel",
    "unknown",
]
SERIES_CATEGORIES: tuple[str, ...] = get_args(SeriesCategory)

# Categories of earlier releases, folded into the ones above.
LEGACY_CATEGORIES = {
    "fumetto": "comic",
    "bd": "comic",
    "webtoon": "comic",
    "light_novel": "novel",
    "book": "novel",
}

_OWN_SUBTYPES = {"manhwa", "manhua"}
_NOVEL_SUBTYPES = {"light_novel", "novel", "web_novel"}
_MANGA_SUBTYPES = {"manga", "one_shot", "doujinshi", "oel"}
_COMIC_SUBTYPES = {"comic", "comics", "graphic_novel"}
_BY_ORIGIN = {"ja": "manga", "ko": "manhwa", "zh": "manhua"}
_BY_LANGUAGE = {**_BY_ORIGIN, "it": "comic", "fr": "comic"}


def known_category(value: object) -> str | None:
    """A category name, or a legacy one mapped to it; ``None`` otherwise."""

    category = _text(value)
    category = LEGACY_CATEGORIES.get(category, category)
    return category if category in SERIES_CATEGORIES else None


def _text(value: object) -> str:
    return str(value or "").strip().casefold()


def is_comic(manga: dict[str, Any], metadata: dict[str, Any] | None = None) -> bool:
    """Whether the series is numbered by issue, as Western comics are."""

    return "comic" in {
        _text(manga.get("category_override")),
        _text((metadata or {}).get("content_kind")),
    }


def slot_label(
    manga: dict[str, Any], number: object, metadata: dict[str, Any] | None = None
) -> str:
    """What one numbered item is called: "Chapter 5", "Issue 5" or "Book 5".

    The items of a comic run that collects another one are books.
    """

    if metadata is None:
        metadata = manga.get("metadata") or {}
    if not is_comic(manga, metadata):
        return f"Chapter {number}"
    return f"Book {number}" if metadata.get("collected") else f"Issue {number}"


def series_category(
    manga: dict[str, Any], metadata: dict[str, Any] | None = None
) -> str:
    """Return one of ``SERIES_CATEGORIES`` for a series and its catalogue data."""

    override = known_category(manga.get("category_override"))
    if override:
        return override

    meta = metadata if isinstance(metadata, dict) else {}
    classification = meta.get("classification")
    classification = classification if isinstance(classification, dict) else {}
    kind = _text(
        classification.get("kind")
        or meta.get("content_kind")
        or manga.get("content_kind")
    )
    subtype = re.sub(
        r"[\s-]+",
        "_",
        _text(
            classification.get("subtype")
            or meta.get("work_type")
            or manga.get("work_type")
        ),
    )
    language = re.split(
        r"[-_]",
        _text(meta.get("original_language") or manga.get("original_language")),
    )[0]

    if subtype in _OWN_SUBTYPES:
        return subtype
    if subtype in _NOVEL_SUBTYPES:
        return "novel"
    if subtype in _MANGA_SUBTYPES:
        return "manga"
    if subtype in _COMIC_SUBTYPES:
        kind = "comic"
    if kind == "manga":
        return "manga"
    if kind in {"webtoon", "comic"}:
        return _BY_ORIGIN.get(language, "comic")
    if kind == "book":
        return "novel"
    return _BY_LANGUAGE.get(language, "unknown")
