"""Optional second pass. Workers can only suggest positions for a leased review."""

import secrets
import threading
import time

from fastapi import HTTPException

from tankarr.reader_index import indexes
from tankarr.reader_scan import inventory, ordered, persist
from tankarr.reader_text import valid
from tankarr.reader_text_index import text_pending

LEASE_SECONDS = 600


class ReviewQueue:
    def __init__(self, settings, database):
        self.settings = settings
        self.database = database
        self.lock = threading.Lock()
        self.leases = {}
        self.backoff = {}
        self.last_claim = {}
        # The pass that reads pages on this host, so both never take the same volume.
        self.local = None

    def seen(self, engine, seconds):
        """Whether a worker asked for this kind of job recently."""
        asked = self.last_claim.get(engine)
        return (
            self.enabled() and asked is not None and time.monotonic() - asked < seconds
        )

    def holds(self, digest):
        with self.lock:
            lease = self.leases.get(digest)
            return bool(lease and lease[0] > time.monotonic())

    def enabled(self):
        return (
            not self.settings.restored_safe_mode
            and self.settings.reader_auto_index
            and self.settings.reader_index_workers
        )

    def check(self):
        if not self.enabled():
            self.leases.clear()
            raise HTTPException(409, "Reader workers disabled")
        now = time.monotonic()
        self.leases = {k: v for k, v in self.leases.items() if v[0] > now}
        self.backoff = {k: v for k, v in self.backoff.items() if v > now}

    @staticmethod
    def eligible(item, engine):
        if engine == "text":
            return text_pending(item)
        # A local vision worker can pick up an OCR miss exactly once.
        return not item.get("worker") or (
            item["worker"] == "ocr" and not item.get("suggested") and engine == "vision"
        )

    def claim(self, engine):
        with self.lock:
            self.check()
            if engine not in ("ocr", "vision", "text"):
                raise HTTPException(422, "Unknown engine")
            self.last_claim[engine] = time.monotonic()
            if len(self.leases) >= 8:
                return None
            entries = indexes(self.settings.data_dir)
            for row in inventory(self.database):
                digest = row["library_sha256"]
                item = entries.get(digest)
                if (
                    not isinstance(item, dict)
                    or item.get("source") != "review"
                    or item.get("release_id") != row["id"]
                    or not item.get("pages")
                    or not self.eligible(item, engine)
                    or digest in self.leases
                    or digest in self.backoff
                    or (self.local and self.local.reading == digest)
                ):
                    continue
                token = secrets.token_urlsafe(32)
                self.leases[digest] = (
                    time.monotonic() + LEASE_SECONDS,
                    token,
                    row["id"],
                    engine,
                )
                return {
                    "lease": token,
                    "revision": digest,
                    "id": row["id"],
                    "pages": item["pages"],
                    "language": row.get("language"),
                    "ttl": LEASE_SECONDS,
                }
            return None

    def update(self, payload):
        with self.lock:
            self.check()
            digest = payload.get("revision")
            lease = self.leases.get(digest) if isinstance(digest, str) else None
            if not lease or lease[1] != payload.get("lease"):
                raise HTTPException(409, "Unknown or expired review")
            _, token, identifier, engine = lease
            if payload.get("failed") is True:
                del self.leases[digest]
                self.backoff[digest] = time.monotonic() + 900
                return {"released": True}
            item = indexes(self.settings.data_dir).get(digest)
            try:
                row = self.database.get_chapter(identifier)
            except KeyError:
                row = {}
            if (
                not isinstance(item, dict)
                or item.get("source") != "review"
                or item.get("release_id") != identifier
                or not self.eligible(item, engine)
                or row.get("library_sha256") != digest
                or not row.get("downloaded")
                or row.get("release_unit") != "volume"
                or ((row.get("pages") or 0) > 0 and row["pages"] != item["pages"])
            ):
                del self.leases[digest]
                raise HTTPException(409, "Review changed")
            if payload.get("heartbeat") is True:
                self.leases[digest] = (
                    time.monotonic() + LEASE_SECONDS,
                    token,
                    identifier,
                    engine,
                )
                return {"ttl": LEASE_SECONDS}
            if engine == "text":
                return self._save_text(row, item, payload)
            sections = payload.get("sections")
            if (
                not isinstance(sections, list)
                or len(sections) > min(item["pages"], 1000)
                or not all(
                    isinstance(pair, list)
                    and len(pair) == 2
                    and isinstance(pair[0], str)
                    and type(pair[1]) is int
                    and 0 <= pair[1] < item["pages"]
                    for pair in sections
                )
                or (sections and not ordered(sections))
            ):
                raise HTTPException(422, "Invalid proposed chapters")
            proposal = {**item, "worker": engine}
            if (
                engine == "ocr"
                and self.settings.reader_confirm_ocr
                and payload.get("complete_ocr") is True
                and not item.get("worker")
                and len(sections) >= 3
                and sections == item.get("suggested")
                and item.get("confirm_page") in [p for _, p in sections[1:-1]]
                and all(
                    a.isdecimal() and b.isdecimal() and int(b) == int(a) + 1
                    for (a, _), (b, _) in zip(sections, sections[1:])
                )
            ):
                proposal = {"source": "ocr", "sections": sections, "worker": engine}
            elif sections:
                proposal["suggested"] = sections
            row["pages"] = item["pages"]
            if not persist(self.settings.data_dir, row, proposal, expected_review=item):
                raise HTTPException(409, "Review changed")
            del self.leases[digest]
            return {
                "review": proposal["source"] == "review",
                "suggested": bool(proposal.get("suggested")),
            }

    def _save_text(self, row, item, payload):
        from tankarr.reader_text_index import save

        pages, enlarged = payload.get("pages"), payload.get("enlarged", {})
        if not valid(pages, enlarged, item["pages"]):
            raise HTTPException(422, "Invalid page text")
        manga = self.database.get_manga(row["manga_id"])
        row = {**row, "series": manga.get("title_override") or manga.get("title")}
        outcome = save(self.settings, self.database, row, pages, enlarged)
        if outcome is None:
            raise HTTPException(409, "Review changed")
        del self.leases[row["library_sha256"]]
        language = next(
            (
                {
                    "manga_id": check["manga_id"],
                    "series": row["series"],
                    "number": check["number"],
                    **{
                        key: check[key]
                        for key in ("expected", "detected", "confidence", "verdict")
                    },
                }
                for check in self.database.language_checks(row["manga_id"])
                if check["chapter_id"] == row["id"]
            ),
            None,
        )
        return {
            "review": outcome != "certain",
            "suggested": outcome == "estimated",
            "language": language,
        }
