"""Read-only chapter navigation. Never used as evidence for acquisition."""

import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from tankarr.assembly_provenance import proven_assembly


@lru_cache(maxsize=2)
def _load(path: Path, revision: tuple[int, int, int]) -> dict:
    if revision[2] > 16 * 1024 * 1024:
        return {}
    try:
        data = json.loads(path.read_bytes())
    except (OSError, ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def indexes(directory: Path) -> dict:
    path = directory / "reader-index.json"
    try:
        stat = path.stat()
    except OSError:
        return {}
    return _load(path, (stat.st_ino, stat.st_mtime_ns, stat.st_size))


def navigation(
    release: dict[str, Any], entries: dict, pages: int | None = None
) -> dict:
    if release.get("release_unit") != "volume" or not release.get("downloaded"):
        return {}
    digest = release.get("library_sha256")
    if not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest):
        return {}
    count = release.get("pages") if pages is None else pages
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
    first, last = raw[0][0], raw[-1][0]
    return {
        "chapter_span": first if first == last else f"{first}–{last}",
        "chapter_markers": markers,
    }
