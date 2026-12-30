"""What the parts of the service class share: errors, records and constants.

Import these from here inside a ``service_*`` module. ``tankarr.service``
imports those modules, so they cannot import from it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from tankarr.source_ranking import release_source_keys

#: The deletion guard's refusal when the reader's trash holds other records.
TRASH_DEBRIS_MARKER = "Refusing to empty Komga trash"


#: How often a deletion held back by such records asks for the library audit.
TRASH_DEBRIS_RETRY_SECONDS = 300.0


SUPERSEDED_FILE_CHANGED = (
    "The file to replace changed after its import; it was left in the library"
)


class FutureMonitoringUnavailable(ValueError):
    pass


class AlreadyInLibrary(ValueError):
    def __init__(self, manga: dict[str, Any]):
        super().__init__(f"{manga['title']} is already in the library")
        self.manga_id = str(manga["id"])


class StaleVolumeDeletionError(RuntimeError):
    pass


class StaleMangaDeletionError(RuntimeError):
    pass


class OrphanReviewStale(ValueError):
    """The untracked files are no longer the ones the operator reviewed."""


class RecoveryBlocked(RuntimeError):
    pass


class LocalImportConflict(RuntimeError):
    pass


def _chapter_int(release: dict[str, Any]) -> int | None:
    """The integer chapter a release or slot names, or None for specials."""

    raw = str(release.get("canonical_chapter") or release.get("chapter") or "").strip()
    if not raw:
        return None
    try:
        number = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None
    if number != number.to_integral_value():
        return None
    return int(number)


class ExternalImportConflict(RuntimeError):
    pass


class LibraryRenameError(RuntimeError):
    """A library-wide rename failed; its files were moved back."""


class SeriesRenameError(RuntimeError):
    pass


class DegradedPagesError(RuntimeError):
    """The source served far less page than this work's chapters carry.

    Raised before packaging, so nothing unreadable ever reaches the library.
    It is a failure of the *release*, not of the infrastructure, which is what
    puts the slot through the normal failover: the release is blocked and the
    next preferred source is queued for the same chapter.
    """


# The container mount is the one root every installation has recorded at some
# point; roots from an earlier layout of a specific installation come from
# TANKARR_LEGACY_LIBRARY_ROOTS, never from this file.
LEGACY_LIBRARY_ROOTS = (Path("/library"),)


READER_ARTWORK_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp"}


MANAGED_ARTWORK_SUFFIXES = {*READER_ARTWORK_SUFFIXES, ".tbn"}


@dataclass
class FileQuarantine:
    operation_id: str | None
    directory: Path | None
    manifest_path: Path | None
    moved: list[tuple[Path, Path]]
    missing: int
    source_parents: set[Path]
    disposition: str = "delete"
    retired_at: str | None = None
    # Whether its files were checked against the read-only libraries. Entries
    # from before that check may hold files of the operator.
    checked: bool = False


@dataclass
class LibraryRelocation:
    manga_id: str
    chapter_id: str
    recorded_library_path: str
    source: Path
    destination: Path
    digest: str
    job_path_updates: list[tuple[int, str, str]]
    adopt_existing: bool = False
    records_new_hash: bool = False


def _release_source_key(release: dict[str, Any]) -> str:
    """The key that names one release's source for failure accounting."""

    keys = release_source_keys(release)
    return keys[0] if keys else ""
