"""Restartable chapter discovery, separate from library acquisition and monitoring."""

import asyncio
import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree

from fastapi import HTTPException
from PIL import Image, ImageOps

from tankarr.assembly_provenance import proven_assembly
from tankarr.reader_index import indexes, navigation

logger = logging.getLogger(__name__)
_writer = threading.Lock()
# How long a book whose file cannot be reached waits for its next scan.
UNAVAILABLE_RETRY_SECONDS = 600
MAX_INDEX_BYTES = 16 * 1024 * 1024
# Entries of files that are gone are dropped only from an index this large, and
# only when they stay unknown this long: a rewrite saves the entry of the new
# file before the database names it.
PRUNE_INDEX_BYTES = MAX_INDEX_BYTES // 2
PRUNE_AFTER_SECONDS = 6 * 3600
_heading = re.compile(
    r"^\s*(?:chapter|chap\.?|ch\.?|capitolo|cap\.?|section|sec\.?|sezione|episode|ep\.?|episodio)\s*[:#.-]?\s*(\d{1,5}(?:\.\d{1,3})?)(?![\d.])",
    re.I,
)


def persist(directory, row, proposal, *, manual=False, expected_review=None):
    """Replace one revision atomically. An automatic scan never wins over an edit."""
    with _writer:
        target = directory / "reader-scans.json"
        records = json.loads(target.read_bytes()) if target.exists() else {}
        digest = row["library_sha256"]
        if expected_review is not None:
            if (
                records.get(digest) != expected_review
                or expected_review.get("source") != "review"
            ):
                return False
        elif not manual and digest in records:
            return False
        records[digest] = {**proposal, "release_id": row["id"], "pages": row["pages"]}
        raw = json.dumps(records, separators=(",", ":")).encode()
        if len(raw) > MAX_INDEX_BYTES:
            raise ValueError("Chapter index size limit exceeded")
        _replace(target, raw)
        return True


def _replace(target, raw):
    with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
        name = Path(out.name)
        try:
            out.write(raw)
            out.flush()
            os.fsync(out.fileno())
            os.replace(name, target)
        finally:
            name.unlink(missing_ok=True)


def prune(directory, database, unknown_since):
    """Drop the entries of files the library no longer has from a large index.

    ``unknown_since`` remembers between calls when a digest was first missing.
    What a person corrected by hand stays.
    """
    target = directory / "reader-scans.json"
    try:
        if target.stat().st_size < PRUNE_INDEX_BYTES:
            unknown_since.clear()
            return 0
    except FileNotFoundError:
        return 0
    with _writer:
        records = json.loads(target.read_bytes())
        with database.connect() as conn:
            known = {
                row[0]
                for row in conn.execute(
                    "SELECT library_sha256 FROM chapter_release "
                    "WHERE library_sha256 IS NOT NULL"
                )
            }
        now = time.monotonic()
        unknown = {
            digest
            for digest, entry in records.items()
            if digest not in known
            and not (
                isinstance(entry, dict)
                and "manual" in (entry.get("source"), entry.get("worker"))
            )
        }
        for digest in unknown_since.keys() - unknown:
            del unknown_since[digest]
        gone = {
            digest
            for digest in unknown
            if now - unknown_since.setdefault(digest, now) >= PRUNE_AFTER_SECONDS
        }
        if gone:
            kept = {key: value for key, value in records.items() if key not in gone}
            _replace(target, json.dumps(kept, separators=(",", ":")).encode())
            for digest in gone:
                del unknown_since[digest]
        return len(gone)


def metadata_index_hook(directory, row):
    """Carry a verified index only across an exact ComicInfo-only rewrite."""
    digest = row.get("library_sha256")
    if row.get("release_unit") != "volume" or not row.get("downloaded") or not digest:
        return None
    entries = indexes(directory)
    entry = entries.get(digest)
    if not isinstance(entry, dict) or entry.get("source") == "review":
        return None
    if entry.get("release_id", row["id"]) != row["id"]:
        return None
    if entry.get("source") not in ("single", "excluded") and not navigation(
        row, entries, entry.get("pages")
    ):
        return None

    def carry(previous, revision, pages):
        if (
            previous != digest
            or entry.get("pages") != pages
            or row.get("pages") not in (None, -1, 0, pages)
        ):
            return
        current = indexes(directory)
        if revision in current or current.get(digest) != entry:
            return
        persist(directory, {**row, "library_sha256": revision, "pages": pages}, entry)

    return carry


def inventory(database, manga_id=None):
    """Downloaded books with a library hash, newest first; one series when
    ``manga_id`` is given."""
    series = "" if manga_id is None else "AND c.manga_id=? "
    with database.connect() as conn:
        return [
            dict(row)
            for row in conn.execute(
                f"""SELECT c.id,c.manga_id,c.volume,c.provider,c.language,c.library_sha256,c.pages,
            c.assembled_from,c.release_unit,c.downloaded,coalesce(m.title_override,m.title) series
            FROM chapter_release c JOIN manga m ON m.id=c.manga_id
            WHERE c.downloaded=1 AND c.release_unit='volume' AND c.library_path IS NOT NULL
            AND length(c.library_sha256)=64 {series}ORDER BY c.library_added_at DESC,c.id""",
                () if manga_id is None else (manga_id,),
            )
        ]


def assignments(database, row):
    proof = proven_assembly(row)
    if not proof or len(proof["chapters"]) != len(proof["chapter_ids"]):
        return []
    sources = database.chapters_by_ids(proof["chapter_ids"])
    result = []
    start = 0
    for identifier, label in zip(proof["chapter_ids"], proof["chapters"], strict=True):
        source = sources.get(identifier)
        if (
            not source
            or source.get("manga_id") != row["manga_id"]
            or label not in (source.get("canonical_chapter"), source.get("chapter"))
            or (source.get("pages") or 0) <= 0
        ):
            return []
        result.append([label, start])
        start += source["pages"]
    return result if start == row["pages"] and ordered(result) else []


def ordered(items):
    return (
        bool(items)
        and all(re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,5})?", n) for n, _ in items)
        and all(
            float(b) > float(a) and q > p for (a, p), (b, q) in zip(items, items[1:])
        )
    )


def bookmarks(archive):
    for item in archive.infolist():
        if item.filename.lower() != "comicinfo.xml" or item.file_size > 256000:
            continue
        raw = archive.read(item)
        if b"<!DOCTYPE" in raw.upper():
            return []
        try:
            pages = ElementTree.fromstring(raw).findall("./Pages/Page")
            result = []
            for page in pages:
                mark = page.get("Bookmark", "").strip()
                if not mark:
                    continue
                match = _heading.match(mark)
                if not match:
                    return []
                result.append([match[1], int(page.attrib["Image"])])
            return result if ordered(result) else []
        except (ElementTree.ParseError, ValueError, KeyError):
            return []
    return []


def ocr(archive, name, language):
    item = archive.getinfo(name)
    if item.file_size > 16 * 1024 * 1024:
        return ""
    with Image.open(BytesIO(archive.read(item))) as image:
        if image.width * image.height > 24000000:
            return ""
        image.thumbnail((1450, 1900))
        buffer = BytesIO()
        ImageOps.grayscale(image).save(buffer, "PNG")
    command = [
        "tesseract",
        "stdin",
        "stdout",
        "-l",
        "ita" if language == "it" else "eng",
        "--psm",
        "6",
    ]
    if shutil.which("nice"):
        command = ["nice", "-n", "15", *command]
    result = subprocess.run(
        command,
        input=buffer.getvalue(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=12,
        env={**os.environ, "OMP_THREAD_LIMIT": "1"},
    )
    if result.returncode:
        raise ValueError("OCR failed")
    return result.stdout[:24000].decode("utf-8", "replace")


def read_contents(text):
    pairs = []
    for line in text.splitlines():
        match = _heading.match(line)
        if not match:
            continue
        end = re.search(r"(?<!\d)(\d{1,4})\s*$", line[match.end() :])
        if not end or int(end[1]) < 1:
            return []
        pairs.append([match[1], int(end[1]) - 1])
    return pairs if 2 <= len(pairs) <= 35 and ordered(pairs) else []


def discover(count, read):
    """Never use a printed page number as the chapter number or blindly assume a fixed offset."""
    cache = {}

    def text(p):
        if p not in cache:
            cache[p] = read(p)
        return cache[p]

    for i in range(min(count, 8)):
        printed = read_contents(text(i))
        if not printed:
            continue
        offset = 0
        proposed = []
        missing = []
        for num, p in printed:
            found = None
            for delta in (0, 1, -1, 2, -2, 3, -3, 4, -4):
                candidate = p + offset + delta
                if (
                    candidate <= i
                    or candidate >= count
                    or (candidate not in cache and len(cache) >= 42)
                ):
                    continue
                labels = [
                    m[1]
                    for line in text(candidate).splitlines()
                    if (m := _heading.match(line))
                ]
                if labels == [num]:
                    found = candidate
                    offset = found - p
                    break
            if found is None:
                missing.append(len(proposed))
            proposed.append([num, found if found is not None else p + offset])
        if ordered(proposed) and all(0 <= p < count for _, p in proposed):
            continuous = all(
                float(b) - float(a) == 1
                for (a, _), (b, _) in zip(proposed, proposed[1:])
            )
            if not missing and continuous:
                return {"sections": proposed, "source": "ocr"}
            review = {"suggested": proposed, "source": "review"}
            # Only a single blank between two independently located headings
            # can be confirmed by a full second pass. Never repair a conflict.
            if (
                continuous
                and len(missing) == 1
                and 0 < missing[0] < len(proposed) - 1
                and proposed[0][1] > i
                and len({a[1] - b[1] for a, b in zip(proposed, printed)}) == 1
            ):
                page = proposed[missing[0]][1]
                if page in cache and not any(
                    _heading.match(line) for line in cache[page].splitlines()
                ):
                    review["confirm_page"] = page
            return review
    return {"source": "review"}


def scan(settings, database, row):
    from tankarr.native_reader import _book_path, archive_page_names

    current = database.get_chapter(row["id"])
    digest = row["library_sha256"]
    if digest != current.get("library_sha256") or not current.get("downloaded"):
        return
    path = _book_path(settings, current, database)
    with zipfile.ZipFile(path) as archive:
        names = archive_page_names(archive)
        if row["pages"] and row["pages"] > 0 and len(names) != row["pages"]:
            raise ValueError("Page count changed")
        row["pages"] = current["pages"] = len(names)
        parts = assignments(database, current) or bookmarks(archive)
        if parts and navigation(
            current, {digest: {"sections": parts, "pages": len(names)}}
        ):
            proposal = {"source": "metadata", "sections": parts}
        elif shutil.which("tesseract"):

            def read(i):
                if not settings.reader_auto_index:
                    raise InterruptedError
                return ocr(archive, names[i], current.get("language"))

            proposal = discover(len(names), read)
        else:
            proposal = {"source": "review"}
    if (
        settings.reader_auto_index
        and database.get_chapter(row["id"]).get("library_sha256") == digest
    ):
        persist(settings.data_dir, row, proposal)


def pending(settings, database):
    records = indexes(settings.data_dir)
    return [
        r
        for r in inventory(database)
        if r["library_sha256"] not in records and not navigation(r, records)
    ]


def file_unavailable(exc):
    """A missing or unreadable file, for example a dropped mount, not a damaged one."""
    if isinstance(exc, HTTPException):
        return exc.status_code in {404, 503}
    # Pillow reports damaged images as OSError too, but without an errno.
    return isinstance(exc, OSError) and exc.errno is not None


async def run_indexer(settings, database, initialization):
    await asyncio.shield(initialization)
    retry_at = {}
    unknown_since = {}
    prune_at = 0.0
    while True:
        await asyncio.sleep(30)
        if time.monotonic() >= prune_at:
            # Also without automatic indexing: manual and vision entries grow too.
            prune_at = time.monotonic() + PRUNE_AFTER_SECONDS / 6
            try:
                await asyncio.to_thread(
                    prune, settings.data_dir, database, unknown_since
                )
            except Exception:
                logger.warning("Chapter index not pruned", exc_info=True)
        if not settings.reader_auto_index:
            continue
        try:
            rows = await asyncio.to_thread(pending, settings, database)
            now = time.monotonic()
            rows = [row for row in rows if retry_at.get(row["id"], now) <= now]
            for row in rows[:40]:
                if not settings.reader_auto_index:
                    break
                try:
                    await asyncio.to_thread(scan, settings, database, row)
                except InterruptedError:
                    break
                except Exception as exc:  # noqa: BLE001 - individual damaged archives must not block later books
                    logger.warning("Chapter scan unavailable for %s", row["id"])
                    if file_unavailable(exc):
                        retry_at[row["id"]] = (
                            time.monotonic() + UNAVAILABLE_RETRY_SECONDS
                        )
                    else:
                        await asyncio.to_thread(
                            persist, settings.data_dir, row, {"source": "review"}
                        )
                await asyncio.sleep(2)
        except Exception:
            logger.warning("Chapter indexing deferred", exc_info=True)
