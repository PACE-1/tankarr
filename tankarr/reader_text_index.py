"""Chapter indexes worked out from the text of every page.

Covers the volumes the first scan leaves in review. Trusted workers read the pages when
one is around. Tankarr reads them itself otherwise, one volume at a time on one core.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
import time
import zipfile
from collections import Counter, defaultdict

from fastapi import HTTPException

from tankarr import reader_text
from tankarr.book_language import from_page_text
from tankarr.reader_index import indexes, navigation
from tankarr.reader_layout import Evidence, analyse
from tankarr.reader_scan import inventory, persist

logger = logging.getLogger(__name__)

WORKER_GRACE = 900
RETRY_SECONDS = 3600
PAGE_TIMEOUT = 180
# A review may be read again while the evidence around it can still grow:
# neighbouring volumes and catalogue chapter lists settle books that a
# first read could not. The reads are capped; when they run out, the best
# index there is gets published instead, so no book waits in review.
MAX_TEXT_READS = 3


def text_reads(item):
    """Completed page-text reads of a review, counting reads from before the counter."""
    reads = item.get("text_reads")
    if type(reads) is int and reads >= 0:
        return reads
    return 1 if item.get("text") == reader_text.METHOD else 0


def text_pending(item):
    """Whether another page-text read may still settle this review."""
    return item.get("text") != reader_text.METHOD or text_reads(item) < MAX_TEXT_READS


def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def waiting(row, item):
    """A review whose pages were not read yet with the current engine and rules."""
    return (
        isinstance(item, dict)
        and item.get("source") == "review"
        and item.get("release_id") == row["id"]
        and type(item.get("pages")) is int
        and item["pages"] > 1
        and text_pending(item)
    )


def gather(database, row, records) -> Evidence:
    """What the catalogue and the neighbouring volumes say about one volume."""
    volume = _number(row["volume"])
    evidence = Evidence(series=row["series"] or "", volume=row["volume"])
    lists, lengths, known = defaultdict(set), defaultdict(dict), set()
    for chapter in database.list_all_chapters(row["manga_id"]):
        label = chapter.get("canonical_chapter") or chapter.get("chapter")
        number = _number(label)
        if chapter.get("release_unit") == "volume" or number is None:
            continue
        known.add(number)
        origin = chapter.get("source_key") or chapter.get("source_name")
        source = (origin or chapter["provider"], chapter["language"])
        if (chapter.get("pages") or 0) > 0:
            lengths[source].setdefault(f"{number:g}", chapter["pages"])
        if volume is not None and _number(chapter.get("volume")) == volume:
            lists[source].add(number)
    evidence.lengths = list(lengths.values())
    ranked = Counter(tuple(sorted(numbers)) for numbers in lists.values())
    evidence.expected = [
        [f"{n:g}" for n in numbers] for numbers, _ in ranked.most_common(4)
    ]
    if volume is None:
        return evidence
    for other in inventory(database):
        beside = _number(other["volume"])
        if (
            other["manga_id"] != row["manga_id"]
            or beside is None
            or abs(beside - volume) not in (1, 2)
        ):
            continue
        markers = navigation(other, records).get("chapter_markers", [])
        labels = [m["number"] for m in markers]
        labels = [n for n in labels if _number(n) is not None] or labels
        if labels:
            evidence.neighbours[other["volume"]] = (labels[0], labels[-1])
    evidence.between = _between(volume, evidence.neighbours, known)
    return evidence


def _between(volume, neighbours, known):
    """Chapter lists that would exactly fill the hole left by the neighbours."""
    spans = {
        _number(name): (_number(first), _number(last))
        for name, (first, last) in neighbours.items()
    }
    before = spans.get(volume - 1, (None, None))[1]
    after = spans.get(volume + 1, (None, None))[0]
    lists = []
    if before is not None and after is not None:
        if 1 < after - before < 60:
            lists.append([f"{n:g}" for n in range(int(before) + 1, int(after))])
            lists.append([f"{n:g}" for n in sorted(known) if before < n < after])
    elif before is not None or after is not None:
        # One side is unknown: try the usual length of the volumes around it.
        usual = [
            int(b - a) + 1
            for a, b in spans.values()
            if a is not None and b is not None and b >= a
        ]
        for size in sorted({n + d for n in usual for d in (-1, 0, 1) if n + d > 1}):
            if before is not None:
                numbers = range(int(before) + 1, int(before) + 1 + size)
            else:
                numbers = range(int(after) - size, int(after))
            lists.append([f"{n:g}" for n in numbers])
    unique = []
    for labels in lists:
        if len(labels) > 1 and labels not in unique:
            unique.append(labels)
    return unique


def save(settings, database, row, pages, enlarged):
    """Publish a certain result, keep a proposal, or publish the best one
    there is when the reads run out: a review never waits for a person."""
    digest = row["library_sha256"]
    records = indexes(settings.data_dir)
    item = records.get(digest)
    # A changed file, a manual index or another worker makes this result late.
    if (
        not waiting(row, item)
        or len(pages) != item["pages"]
        or database.get_chapter(row["id"]).get("library_sha256") != digest
    ):
        return None
    result = analyse(pages, gather(database, row, records), enlarged)
    done = {"text": reader_text.METHOD, "text_reads": text_reads(item) + 1}
    proposal = {**item, **done}
    outcome = result.outcome
    if outcome == "certain" and not settings.reader_confirm_ocr:
        outcome = "estimated"
    if outcome == "certain":
        proposal = {
            "source": "ocr",
            "sections": result.sections,
            "worker": "text",
            **done,
        }
        if item.get("alternates"):
            proposal["alternates"] = item["alternates"]
    elif done["text_reads"] >= MAX_TEXT_READS:
        # The reads are used up: publish the best index there is instead of
        # parking the book in review. These carry the estimated flag so the
        # supervisor can find and correct them afterwards.
        best = max(
            (s for s in (result.sections, item.get("suggested")) if s),
            key=len,
            default=[],
        )
        if best:
            proposal = {
                "source": "ocr",
                "sections": best,
                "worker": "text",
                "estimated": True,
                **done,
            }
            if item.get("alternates"):
                proposal["alternates"] = item["alternates"]
        else:
            # Every pass found no chapter structure at all: one chapter.
            proposal = {
                "source": "single",
                "worker": "text",
                "estimated": True,
                **done,
            }
        outcome = "estimated"
    elif result.sections and (
        result.outcome == "certain"
        or len(result.sections) >= len(item.get("suggested") or [])
    ):
        proposal.update(worker="text", suggested=result.sections)
    saved = persist(
        settings.data_dir,
        {**row, "pages": item["pages"]},
        proposal,
        expected_review=item,
    )
    if not saved:
        return None
    manga = database.get_manga(row["manga_id"])
    database.record_language_check(
        row["id"],
        from_page_text(
            pages,
            expected=str(
                manga.get("preferred_language") or row.get("language") or "en"
            ),
            original=str(manga.get("original_language") or ""),
        ),
    )
    return outcome


class ReaderText:
    """Reads the pages of unresolved volumes when no worker does."""

    def __init__(self, settings, database):
        self.settings = settings
        self.database = database
        # Set by the routes: knows which volumes a worker holds.
        self.queue = None
        self.reading: str | None = None
        self.skipped: dict[str, float] = {}

    def enabled(self):
        return bool(
            not self.settings.restored_safe_mode
            and self.settings.reader_auto_index
            and self.settings.reader_page_ocr
        )

    def next_volume(self):
        records = indexes(self.settings.data_dir)
        now = time.monotonic()
        for row in inventory(self.database):
            digest = row["library_sha256"]
            if (
                waiting(row, records.get(digest))
                and self.skipped.get(digest, 0) < now
                and not (self.queue and self.queue.holds(digest))
            ):
                return {**row, "pages": records[digest]["pages"]}
        return None

    def _request(self, row):
        from tankarr.native_reader import _book_path, archive_page_names

        release = self.database.get_chapter(row["id"])
        path = _book_path(self.settings, release, self.database)
        with zipfile.ZipFile(path) as archive:
            names = archive_page_names(archive)
        if len(names) != row["pages"]:
            raise ValueError("Page count changed")
        return json.dumps({"path": str(path), "names": names}).encode()

    async def read(self, row):
        """Text of every page, or None when the pass was switched off meanwhile."""
        request = await asyncio.to_thread(self._request, row)
        command = [sys.executable, "-m", "tankarr.reader_text"]
        if shutil.which("nice"):
            command = ["nice", "-n", "19", *command]
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            limit=16 * 1024 * 1024,
            env={**os.environ, **dict.fromkeys(reader_text.THREADS, "1")},
        )
        try:
            process.stdin.write(request)
            await process.stdin.drain()
            process.stdin.close()
            pages = []
            while True:
                line = await asyncio.wait_for(process.stdout.readline(), PAGE_TIMEOUT)
                if not line:
                    raise ValueError("The page reader stopped early")
                answer = json.loads(line)
                if "enlarged" in answer:
                    if not reader_text.valid(pages, answer["enlarged"], row["pages"]):
                        raise ValueError("Unexpected page text")
                    return pages, answer["enlarged"]
                pages.append(answer)
                if not self.enabled():
                    return None
        finally:
            if process.returncode is None:
                process.kill()
            await process.wait()

    async def run(self, initialization):
        await asyncio.shield(initialization)
        while True:
            await asyncio.sleep(60)
            if not reader_text.installed():
                continue
            try:
                while (
                    self.enabled()
                    and not (self.queue and self.queue.seen("text", WORKER_GRACE))
                    and (row := await asyncio.to_thread(self.next_volume))
                ):
                    self.reading = row["library_sha256"]
                    try:
                        text = await self.read(row)
                        if text is None:
                            break
                        await asyncio.to_thread(
                            save, self.settings, self.database, row, *text
                        )
                    except (
                        HTTPException,
                        OSError,
                        KeyError,
                        ValueError,
                        TimeoutError,
                        zipfile.BadZipFile,
                    ):
                        # A damaged book must not hold back the ones after it.
                        logger.warning("Page text unavailable for %s", row["id"])
                        self.skipped[self.reading] = time.monotonic() + RETRY_SECONDS
                    finally:
                        self.reading = None
            except Exception:
                logger.warning("Page text indexing deferred", exc_info=True)
                await asyncio.sleep(240)
