"""Which owned files an indexer release may replace.

See ``docs/design-quality-profiles.md``. This only chooses; the importer puts
the new file in place, and the old one goes to the recycle bin in the same
step.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from tankarr.chapter_mapping import canonical_number
from tankarr.quality_profile import indexer_kind
from tankarr.release_decision import Decision, RunClues, SeriesWanted, decide_for_series
from tankarr.release_kind import classify_release
from tankarr.torrent_sources import TORRENT_IMPORT_PROVIDERS
from tankarr.torrent_utils import REVISION_PATTERN

_BRACKETED = re.compile(r"[\[(]v[2-9][\])]", re.I)
_REDONE = re.compile(r"(?<![a-z0-9])(?:repack|proper|rerip)(?![a-z0-9])", re.I)
_TAG = re.compile(r"\[([^\]]+)\]|\(([^)]+)\)")
_NOT_A_GROUP = re.compile(
    r"(?:19|20)\d{2}(?:-\d{2,4})?|v\d+|f\d?|c2c|\d+p?|ongoing|complete|english|eng|en"
    r"|.*\b(?:digital|repack|proper|rerip|fixed|web ?rip|scan|hd|edition|omnibus)\b.*"
)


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


def slot_owner(
    chapters: Iterable[dict[str, Any]], *, chapter: str | None, volume: str | None
) -> tuple[bool, Held | None]:
    """Whether the library has this chapter or book, and the file to replace.

    A person asked for the replacement, so where the owned release came from
    does not have to be known, as ``held_files`` asks. ``None`` beside True is
    a file that no import can replace: one from a source, or added by hand.
    An assembled book gives way to any import and does not count as owned.
    """

    wanted = canonical_number(chapter if chapter is not None else volume)
    owned: Held | None = None
    for row in chapters:
        if not row.get("downloaded") or row.get("provider") == "assembled":
            continue
        number = canonical_number(row.get("chapter"))
        is_book = row.get("release_unit") == "volume" or number is None
        if is_book:
            number = canonical_number(row.get("volume"))
        if number is None or number != wanted or is_book != (chapter is None):
            continue
        digest = str(row.get("local_import_sha256") or "")
        if row.get("provider") not in TORRENT_IMPORT_PROVIDERS or not digest:
            return True, None
        acquired = row.get("acquired") or {}
        owned = Held(
            chapter_id=str(row["id"]),
            content_sha256=digest,
            kind=str(acquired.get("kind") or ""),
            title=str(acquired.get("title") or ""),
            volume=int(number) if is_book and number.isdigit() else None,
            chapter=None if is_book else number,
        )
    return owned is not None, owned


def release_revision(title: str) -> int:
    """1 for a first release; "v2", "(v3)" and "repack" say it was redone."""

    if marker := REVISION_PATTERN.search(title) or _BRACKETED.search(title):
        return int(marker.group(0).rstrip("])")[-1])
    return 2 if _REDONE.search(title) else 1


def release_group(title: str) -> str | None:
    """The group that signed a release: "[Group] Work v01" or "Work v01 (Group)"."""

    tags = [
        " ".join((first or second).casefold().split())
        for first, second in _TAG.findall(title)
    ]
    names = [tag for tag in tags if not _NOT_A_GROUP.fullmatch(tag)]
    if not names:
        return None
    return names[0] if title.lstrip().startswith("[") else names[-1]


def decide_upgrade(
    release: dict[str, Any],
    series: SeriesWanted,
    held: Iterable[Held],
    *,
    revisions: bool = False,
    corroborated: frozenset[str] = frozenset(),
    clues: RunClues | None = None,
) -> tuple[Decision, Held | None]:
    """May this release replace one of these files of the series?

    The shared rules first decide what the release is, as if the files were
    missing. Then it has to be strictly better by the profile, or with
    ``revisions`` a later version from the group that made the owned file.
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
        clues=clues,
    )
    if not decision.accepted:
        return decision, None
    title = str(release.get("title") or "")
    kind = indexer_kind(release)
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
    if (
        revisions
        and release_revision(title) > release_revision(owned.title)
        and (group := release_group(title)) is not None
        and group == release_group(owned.title)
        and (profile is None or profile.tier(kind) >= profile.tier(owned.kind))
    ):
        return decision, owned
    if (
        profile is None
        or not profile.upgrades
        or profile.is_final(owned.kind, owned.title)
        or profile.quality(kind, title) <= profile.quality(owned.kind, owned.title)
    ):
        return Decision(False, ("the owned file is as good or better",)), None
    return decision, owned
