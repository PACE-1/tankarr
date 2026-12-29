"""Choose the managed format before acquisition.

An explicit series choice wins. Works that have not finished (running, paused
or of unknown status) are followed in chapters. Finished works with a reliable
volume edition follow books independently of current offers; Japanese scrolling
publications can have such an edition too. Other webtoons remain chapters. For
finished works without that settled target, the source-coverage strategy can
still identify a complete book-only edition. Translation determines eligible sources, never
whether a missing volume can be declared owned.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from tankarr.catalogue_consensus import count_is_reliable, managed_volume_count
from tankarr.series_form import _is_webtoon
from tankarr.series_summary import publication_summary
from tankarr.series_unit import is_volume_release, normalize_series_unit

_LANGUAGE_TAG = r"(?:vf|vostfr|vo|va|vus|fr|en|eng|es|esp|it|ita|raw|hd)"
_WHOLE_BOOK = re.compile(
    rf"^\s*(?:vol(?:ume)?\.?|tome|book)\s*0*(\d+)"
    rf"(?:\s*[\[(]?\s*{_LANGUAGE_TAG}\s*[\])]?)?"
    rf"\s*(?:[:\-\u2013\u2014|].*)?$",
    re.IGNORECASE,
)
_CJK_VOLUME = re.compile(
    r"^\s*[【\[（(]?\s*第\s*0*(\d{1,4})\s*[卷巻]\s*[】\]）)]?"
    r"(?:\s*[\[(（【][^)\]】]{0,16}[\]）】)])?"
    r"\s*(?:[:：\-—–|].*)?$"
)
_KO_VOLUME = re.compile(
    r"^\s*(?:제\s*)?0*(\d{1,4})\s*권"
    r"(?:\s*[\[(（【][^)\]】]{0,16}[\]）】)])?"
    r"\s*(?:[:：\-—–|].*)?$"
)
_CHAPTER_MARKER = re.compile(
    r"(?i)\b(?:chapter|chap\.?|ch\.?|episode|ep\.?)\s*\d"
    r"|第\s*\d+\s*[话話章]"
    r"|\d+\s*화"
)


def whole_book_number(title: object) -> int | None:
    """The book number when a title is only a volume, not a chapter.

    ``第3卷`` and ``Volume 3 VF`` are books. ``第3话``, ``第3章`` and
    ``Volume 3 Chapter 12`` stay chapters.
    """

    name = " ".join(str(title or "").split())
    if not name or _CHAPTER_MARKER.search(name):
        return None
    for pattern in (_WHOLE_BOOK, _CJK_VOLUME, _KO_VOLUME):
        match = pattern.match(name)
        if match is None:
            continue
        number = int(match.group(1))
        if 1 <= number <= 5000:
            return number
    return None


def whole_book_reclassifications(
    releases: list[dict[str, Any]],
) -> list[tuple[str, str]]:
    """Releases stored as chapters whose titles name a single book."""

    found: list[tuple[str, str]] = []
    for release in releases:
        if str(release.get("release_unit") or "chapter") == "volume":
            continue
        number = whole_book_number(release.get("title"))
        if number is None or not release.get("id"):
            continue
        found.append((str(release["id"]), str(number)))
    return found


def strategy_record(manga: dict[str, Any]) -> dict[str, Any]:
    raw = manga.get("series_unit_strategy")
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def operator_chose_unit(manga: dict[str, Any]) -> bool:
    """True when the stored unit is an operator's choice, not this strategy."""

    if normalize_series_unit(manga.get("series_unit_override")) is None:
        return False
    record = strategy_record(manga)
    if record.get("operator") is True:
        return True
    if record.get("operator") is False:
        return False
    return True


def strategy_unit_reason(manga: dict[str, Any], unit: str, fallback: str) -> str:
    record = strategy_record(manga)
    reason = record.get("reason")
    if record.get("operator") is False and record.get("unit") == unit and reason:
        return str(reason)
    return fallback


@dataclass(frozen=True)
class UnitStrategyDecision:
    action: str  # "stay" | "switch" | "maintain"
    unit: str
    reason: str
    translation_used: bool = False
    languages: tuple[str, ...] = ()
    volumes: tuple[int, ...] = ()
    volume_expected: int | None = None
    chapter_expected: int | None = None

    def record(self) -> dict[str, Any]:
        return {
            "operator": False,
            "unit": "volumes",
            "reason": self.reason,
            "translation_used": self.translation_used,
            "languages": list(self.languages),
            "volumes": list(self.volumes),
            "volume_expected": self.volume_expected,
            "chapter_expected": self.chapter_expected,
        }


def decide_unit_strategy(
    *,
    manga: dict[str, Any],
    metadata: dict[str, Any] | None,
    releases: list[dict[str, Any]],
    translation_enabled: bool,
    auto_unit_strategy: bool,
) -> UnitStrategyDecision:
    metadata = metadata or {}
    if operator_chose_unit(manga):
        unit = normalize_series_unit(manga.get("series_unit_override")) or "chapters"
        return UnitStrategyDecision(
            "stay", unit, "the series unit was chosen for this series"
        )
    record = strategy_record(manga)
    if (
        normalize_series_unit(manga.get("series_unit_override")) == "volumes"
        and record.get("operator") is False
    ):
        return UnitStrategyDecision(
            "maintain",
            "volumes",
            str(record.get("reason") or "already following volumes"),
            translation_used=bool(record.get("translation_used")),
            languages=tuple(record.get("languages") or ()),
            volumes=tuple(int(n) for n in record.get("volumes") or ()),
            volume_expected=_positive(record.get("volume_expected")),
            chapter_expected=_positive(record.get("chapter_expected")),
        )
    if not auto_unit_strategy:
        return UnitStrategyDecision(
            "stay", "chapters", "automatic unit strategy is off"
        )
    from tankarr.series_form import series_form

    expected_books = _expected_volumes(manga, metadata)
    form, form_reason = series_form(manga, metadata, expected_books)
    if _is_webtoon(metadata) and form != "volumes":
        return UnitStrategyDecision(
            "stay", "chapters", "a webtoon is followed in episodes"
        )

    preferred = str(manga.get("preferred_language") or "").strip().casefold()
    volume_expected = _expected_volumes(manga, metadata)
    chapter_expected = _expected_chapters(manga, metadata)
    preferred_volumes: set[int] = set()
    foreign_volumes: set[int] = set()
    on_disk: set[int] = set()
    preferred_chapters: set[int] = set()
    foreign_chapters: set[int] = set()
    volume_languages: set[str] = set()
    for release in releases:
        if str(release.get("provider") or "") == "expected":
            continue
        language = str(release.get("language") or "").strip().casefold()
        volume = _volume_number(release)
        chapter = None if volume is not None else _chapter_number(release)
        if volume is not None:
            if language == preferred:
                preferred_volumes.add(volume)
                if _downloaded(release):
                    on_disk.add(volume)
            elif language:
                foreign_volumes.add(volume)
                volume_languages.add(language)
        elif chapter is not None:
            if language == preferred:
                preferred_chapters.add(chapter)
            elif language:
                foreign_chapters.add(chapter)

    chapters_complete = _chapters_cover(
        preferred_chapters,
        foreign_chapters,
        chapter_expected,
        translation_enabled=translation_enabled,
    )
    preferred_complete = _covers(preferred_volumes, volume_expected)
    foreign_complete = _covers(preferred_volumes | foreign_volumes, volume_expected)
    translation_used = (
        not preferred_complete and foreign_complete and translation_enabled
    )
    volumes_complete = preferred_complete or translation_used
    languages = (preferred,) if preferred_complete and preferred else ()
    if translation_used:
        languages = tuple(sorted(volume_languages))
    chosen_volumes = (
        preferred_volumes if preferred_complete else preferred_volumes | foreign_volumes
    )

    publication = publication_summary(manga, metadata)
    if (
        form == "volumes"
        and expected_books
        and publication["status"] == "ended"
        and not publication["paused"]
    ):
        return UnitStrategyDecision(
            "switch",
            "volumes",
            form_reason,
            translation_used=translation_used,
            languages=languages,
            volumes=tuple(sorted(chosen_volumes)) if volumes_complete else (),
            volume_expected=expected_books,
            chapter_expected=chapter_expected,
        )

    publication = publication_summary(manga, metadata)
    ended = publication["status"] == "ended" and not publication["paused"]
    if not ended:
        # A work that is still running (or paused, or of unknown status) is
        # followed in chapters even when a full set of books is on offer;
        # books are the target only once the work has finished.
        return UnitStrategyDecision(
            "stay",
            "chapters",
            "a series that has not finished is followed in chapters",
            volume_expected=volume_expected,
            chapter_expected=chapter_expected,
        )

    if volumes_complete and not chapters_complete:
        where = (
            f" in {', '.join(languages)} with translation" if translation_used else ""
        )
        return UnitStrategyDecision(
            "switch",
            "volumes",
            (
                f"volumes 1-{volume_expected} are available{where}"
                " and chapters do not cover the edition"
            ),
            translation_used=translation_used,
            languages=languages,
            volumes=tuple(sorted(chosen_volumes)),
            volume_expected=volume_expected,
            chapter_expected=chapter_expected,
        )

    if _covers(on_disk, volume_expected):
        return UnitStrategyDecision(
            "switch",
            "volumes",
            f"volumes 1-{volume_expected} are already in the library",
            languages=(preferred,) if preferred else (),
            volumes=tuple(sorted(on_disk)),
            volume_expected=volume_expected,
            chapter_expected=chapter_expected,
        )

    if chapters_complete and chapter_expected is None:
        reason = "chapter releases exist and the chapter total is unknown"
    elif chapters_complete:
        reason = "chapters already cover the edition"
    elif volume_expected is None:
        reason = "no reliable volume count"
    elif not translation_enabled and not preferred_complete and foreign_complete:
        reason = "foreign-language volumes cover the edition, but translation is off"
    else:
        reason = "volumes do not cover the edition"
    return UnitStrategyDecision(
        "stay",
        "chapters",
        reason,
        volume_expected=volume_expected,
        chapter_expected=chapter_expected,
    )


def _expected_volumes(manga: dict[str, Any], metadata: dict[str, Any]) -> int | None:
    unit = str(manga.get("expected_count_unit_override") or "").casefold()
    if unit in {"volume", "book", "issue"}:
        count = _positive(manga.get("expected_count_override"))
        if count:
            return count
    edition = _positive(manga.get("edition_book_count"))
    if edition:
        return edition
    managed = managed_volume_count(metadata, manga.get("preferred_language"))
    if managed:
        return managed
    if count_is_reliable(metadata, "volume"):
        return _positive(metadata.get("volume_count"))
    return None


def _expected_chapters(manga: dict[str, Any], metadata: dict[str, Any]) -> int | None:
    unit = str(manga.get("expected_count_unit_override") or "").casefold()
    if unit == "chapter":
        count = _positive(manga.get("expected_count_override"))
        if count:
            return count
    if count_is_reliable(metadata, "chapter"):
        return _positive(metadata.get("chapter_count"))
    return None


def _chapters_cover(
    preferred: set[int],
    foreign: set[int],
    expected: int | None,
    *,
    translation_enabled: bool,
) -> bool:
    """Whether chapter releases can finish the edition.

    An unknown chapter total plus any real chapter is not evidence that
    chapters fall short, so the series stays on chapters. A known total is
    covered only when every number from 1 through that total is offered.
    """

    if expected is None:
        if preferred:
            return True
        return bool(translation_enabled and foreign)
    if _covers(preferred, expected):
        return True
    return bool(translation_enabled and _covers(preferred | foreign, expected))


def _covers(numbers: set[int], expected: int | None) -> bool:
    if not expected:
        return False
    return all(number in numbers for number in range(1, expected + 1))


def _volume_number(release: dict[str, Any]) -> int | None:
    titled = whole_book_number(release.get("title"))
    if titled is not None:
        return titled
    if is_volume_release(release):
        return _positive(release.get("volume"))
    return None


def _chapter_number(release: dict[str, Any]) -> int | None:
    if is_volume_release(release):
        return None
    return _positive(release.get("chapter"))


def _downloaded(release: dict[str, Any]) -> bool:
    return bool(release.get("downloaded"))


def _positive(value: object) -> int | None:
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        return None
    if number <= 0 or number != number.to_integral_value():
        return None
    return int(number)


__all__ = [
    "UnitStrategyDecision",
    "decide_unit_strategy",
    "operator_chose_unit",
    "strategy_record",
    "strategy_unit_reason",
    "whole_book_number",
    "whole_book_reclassifications",
]
