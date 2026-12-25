"""Which owned files an indexer release may replace.

See ``docs/design-quality-profiles.md``. This only chooses; the importer puts
the new file in place, and the old one goes to the recycle bin in the same
step.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from tankarr.chapter_mapping import canonical_number
from tankarr.quality_profile import QualityProfile, indexer_kind
from tankarr.release_decision import Decision, SeriesWanted, decide_for_series
from tankarr.release_kind import classify_release


@dataclass(frozen=True)
class Held:
    """An owned file, and the release it was imported from."""

    chapter_id: str
    #: Of the pages, so new metadata in the file does not make it another one.
    content_sha256: str
    kind: str
    title: str
    volume: int | None = None
    chapter: str | None = None


def held_files(chapters: Iterable[dict[str, Any]]) -> list[Held]:
    """The owned files whose release Tankarr knows; any other file is final."""

    held: list[Held] = []
    for row in chapters:
        acquired = row.get("acquired")
        if not (row["downloaded"] and acquired and row.get("local_import_sha256")):
            continue
        volume = canonical_number(row.get("volume"))
        chapter = canonical_number(row.get("chapter"))
        if chapter is None and not (volume and volume.isdigit()):
            continue
        held.append(
            Held(
                chapter_id=str(row["id"]),
                content_sha256=str(row["local_import_sha256"]),
                kind=str(acquired["kind"]),
                title=str(acquired["title"]),
                volume=int(volume) if chapter is None and volume else None,
                chapter=chapter,
            )
        )
    return held


def upgradable(held: Iterable[Held], profile: QualityProfile | None) -> list[Held]:
    if profile is None or not profile.upgrades:
        return []
    return [item for item in held if not profile.is_final(item.kind, item.title)]


def decide_upgrade(
    release: dict[str, Any],
    series: SeriesWanted,
    held: Iterable[Held],
    *,
    corroborated: frozenset[str] = frozenset(),
) -> tuple[Decision, Held | None]:
    """May this release replace one of these files of the series?

    The shared rules first decide what the release is, as if the files were
    missing; then it has to be strictly better than the one it would replace.
    """

    files = list(held)
    decision, books, chapter = decide_for_series(
        release,
        replace(
            series,
            volumes=frozenset(item.volume for item in files if item.volume is not None),
            chapters=frozenset(item.chapter for item in files if item.chapter),
        ),
        corroborated=corroborated,
    )
    if not decision.accepted:
        return decision, None
    title = str(release.get("title") or "")
    if (
        chapter is None
        and classify_release(title=title, size_bytes=release.get("size_bytes")).kind
        == "pack"
    ):
        return Decision(False, ("a pack does not replace a single book",)), None
    owned = next(
        item
        for item in files
        if (item.chapter == chapter if chapter else item.volume in books)
    )
    profile = series.profile
    if profile is None or profile.quality(
        indexer_kind(release), title
    ) <= profile.quality(owned.kind, owned.title):
        return Decision(False, ("the owned file is as good or better",)), None
    return decision, owned
