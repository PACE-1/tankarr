"""Check the files the Reader and the book rows can actually use."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image

from tankarr.chapter_map import canonical_label


@lru_cache(maxsize=16384)
def _image_header(path: Path, size: int, modified: int, changed: int) -> bool:
    # Only read headers on the library-wide pass. Never populate thumbnail
    # caches, scan archives, or fetch remote URLs inside an audit.
    try:
        with Image.open(path) as image:
            return min(image.size) > 0
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return False


def usable_artwork(root: Path, value: str | None) -> bool:
    if not value:
        return False
    try:
        source = root / value
        if source.is_symlink():
            return False
        path = source.resolve(strict=True)
        if root.resolve() not in path.parents or not path.is_file():
            return False
        info = path.stat()
        return info.st_size > 0 and _image_header(
            path, info.st_size, info.st_mtime_ns, info.st_ctime_ns
        )
    except (OSError, RuntimeError, ValueError):
        return False


def cover_findings(database: Any, manga_id: str | None = None) -> dict[str, list[dict]]:
    root = database.path.parent.resolve()
    result: dict[str, list[dict]] = defaultdict(list)
    owned: dict[str, dict[str, str]] = defaultdict(dict)
    args = () if manga_id is None else (manga_id,)
    where = "" if manga_id is None else " WHERE manga_id=?"
    with database.connect() as conn:
        series = conn.execute(
            "SELECT m.id,s.artwork_path FROM manga m LEFT JOIN series_metadata s ON m.id=s.manga_id"
            + (" WHERE m.id=?" if args else ""),
            args,
        ).fetchall()
        volumes = conn.execute(
            "SELECT manga_id,volume_key,artwork_path FROM volume_metadata" + where, args
        ).fetchall()
        books = conn.execute(
            """SELECT DISTINCT manga_id,volume FROM chapter_release
               WHERE downloaded=1 AND release_unit='volume' AND COALESCE(volume,'')<>''
            """
            + (" AND manga_id=?" if args else "")
            + " ORDER BY CAST(volume AS REAL),volume",
            args,
        ).fetchall()
    for mid, raw in books:
        owned[mid].setdefault(canonical_label(raw) or raw, raw)
    for mid, path in series:
        if not usable_artwork(root, path):
            result[mid].append(
                {
                    "code": "missing_series_artwork",
                    "label": "Series cover unavailable to the Reader",
                }
            )
    for mid, raw, path in volumes:
        key = canonical_label(raw) or raw
        if key in owned.get(mid, {}) and usable_artwork(root, path):
            del owned[mid][key]
    for mid, missing in owned.items():
        if missing:
            numbers = list(missing.values())
            result[mid].append(
                {
                    "code": "missing_volume_artwork",
                    "label": "Missing book covers: " + ", ".join(numbers),
                    "book_numbers": numbers,
                }
            )
    return dict(result)
