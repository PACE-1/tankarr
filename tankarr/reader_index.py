"""Read-only chapter navigation. Never used as evidence for acquisition."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from tankarr.assembly_provenance import proven_assembly


@lru_cache(maxsize=6)
def _load(path: Path, revision: tuple[int, int, int]) -> dict:
    if revision[2] > 16 * 1024 * 1024:
        return {}
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _revision(path: Path) -> tuple[int, int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


@lru_cache(maxsize=6)
def _merged(
    first: Path,
    first_revision: tuple[int, int, int] | None,
    second: Path,
    second_revision: tuple[int, int, int] | None,
) -> dict:
    return {
        **(_load(first, first_revision) if first_revision else {}),
        **(_load(second, second_revision) if second_revision else {}),
    }


def indexes(directory: Path) -> dict:
    """Both index files merged, scans winning. The result is shared between
    callers until either file changes: read it, never modify it."""

    first = directory / "reader-index.json"
    second = directory / "reader-scans.json"
    return _merged(first, _revision(first), second, _revision(second))


def _read_single(entry: dict) -> bool:
    """Evidence a reader actually read the book before calling it one chapter.

    A text worker only writes ``single`` after its reads run out, and it
    always leaves the worker name, the estimated flag and the read count
    behind. A person marking the book in the reader leaves the worker name
    too. A bare mark with none of these was written in bulk without anyone
    reading the pages, so it proves nothing.
    """
    reads = entry.get("text_reads")
    return (
        entry.get("estimated") is True
        or (type(reads) is int and reads >= 1)
        or (isinstance(entry.get("worker"), str) and bool(entry.get("worker")))
    )


def without_chapters(release: dict[str, Any], entries: dict) -> bool:
    """A book verified as having no chapters, or left out on purpose.

    An unverified ``single`` mark does not close the book: it stays missing
    its chapter index until a reader actually reads it.
    """
    entry = entries.get(release.get("library_sha256"))
    if not (isinstance(entry, dict) and entry.get("release_id") == release["id"]):
        return False
    return entry.get("source") == "excluded" or _verified_single(entry)


def _verified_single(entry: dict) -> bool:
    return entry.get("source") == "single" and _read_single(entry)


def chapter_summary(
    release: dict[str, Any], entries: dict, pages: int | None = None
) -> dict:
    """The chapters of a book for lists and titles, or that it has none.

    A book left out of indexing for another reason says nothing: its chapters
    are unknown.
    """
    found = navigation(release, entries, pages)
    if found or not without_chapters(release, entries):
        return found
    entry = entries[release["library_sha256"]]
    return {"no_chapters": True} if _verified_single(entry) else {}


def chapter_suffix(summary: dict) -> str:
    """What follows the volume number in a title."""
    if summary.get("chapter_span"):
        return f" · Ch. {summary['chapter_span']}"
    return " · No chapters" if summary.get("no_chapters") else ""


def alternate_ids(releases, entries):
    owned = {
        r["id"]: r for r in releases if r.get("downloaded") and r.get("library_path")
    }
    hidden = set()
    for volume in owned.values():
        entry = entries.get(volume.get("library_sha256"))
        if (
            not isinstance(entry, dict)
            or not isinstance(entry.get("alternates"), list)
            or not navigation(volume, entries)
        ):
            continue
        for match in entry["alternates"]:
            if not isinstance(match, dict) or not isinstance(
                match.get("release_id"), str
            ):
                continue
            chapter = owned.get(match["release_id"])
            if (
                chapter
                and chapter.get("release_unit") == "chapter"
                and chapter.get("manga_id") == volume.get("manga_id")
                and chapter.get("language") == volume.get("language")
                and re.fullmatch("[a-f0-9]{64}", str(match.get("sha256")))
                and chapter.get("library_sha256") == match["sha256"]
            ):
                hidden.add(chapter["id"])
    return hidden


def navigation(
    release: dict[str, Any], entries: dict, pages: int | None = None
) -> dict:
    if release.get("release_unit") != "volume" or not release.get("downloaded"):
        return {}
    digest = release.get("library_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return {}
    count = release.get("pages") if pages is None else pages
    stored = entries.get(digest)
    if pages is None and type(count) is int and count <= 0 and isinstance(stored, dict):
        count = stored.get("pages")
    if type(count) is not int or count < 1:
        return {}
    entry = entries.get(digest)
    if entry is None:
        proof = proven_assembly(release)
        if not proof or not proof.get("sections"):
            return {}
        entry = {"pages": release.get("pages"), "sections": proof["sections"]}
    if (
        not isinstance(entry, dict)
        or entry.get("pages") != count
        or entry.get("release_id", release.get("id")) != release.get("id")
    ):
        return {}
    raw = entry.get("sections")
    if not isinstance(raw, list) or not 1 <= len(raw) <= min(count, 10000):
        return {}
    markers = []
    previous = -1
    for part in raw:
        if not isinstance(part, list) or len(part) != 2:
            return {}
        number, start = part
        if not isinstance(number, str) or not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,31}", number
        ):
            return {}
        if type(start) is not int or not previous < start < count:
            return {}
        previous = start
        markers.append({"number": number, "page_index": start})
    numbered = [
        label for label, _ in raw if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", label)
    ]
    first, last = (numbered[0], numbered[-1]) if numbered else (raw[0][0], raw[-1][0])
    return {
        "chapter_span": first if first == last else f"{first}–{last}",
        "chapter_markers": markers,
    }
