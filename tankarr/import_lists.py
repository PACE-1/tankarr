"""Import lists: add the works of an external reading list to the library.

One provider for now: an AniList user's manga list. The list is read through
AniList's public GraphQL API (no account, no key: the list must be public),
each entry is mapped to its MangaBaka work by AniList id, never by title, and
a work not yet in the library is added the way Add New adds it.

Every entry handled is remembered in ``import_list_item``, per AniList
account (the case-folded user name): changing the user name starts a new,
empty history, and switching back finds the old one intact. Within one
account a work the operator later removes from Tankarr reads as ``removed``
and is not added again. An entry that could not be matched is ``skipped``
until the operator asks for a retry (after a catalogue correction); an entry
whose last attempt hit a transient error is tried on the next run.

A user's own list (``reading_lists.py``) runs through the same class with a
``ledger`` of its own; its works become requests instead.

``preview`` runs the same matching without writing anything, so the first
sync can be checked before it adds works.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx

from tankarr import USER_AGENT
from tankarr.config import Settings, normalize_anilist_statuses
from tankarr.error_text import failure_text
from tankarr.http import async_client
from tankarr.redaction import redact_secrets

if TYPE_CHECKING:
    from tankarr.database import Database

logger = logging.getLogger(__name__)

PROVIDER = "anilist"

# Item states persisted in import_list_item.
ADDED = "added"
IN_LIBRARY = "in_library"
SKIPPED = "skipped"  # unresolved match: kept until the operator retries
REMOVED = "removed"  # derived: added, then deleted from the library
RETRY = "retry"  # a skipped entry the operator queued again
ERROR = "error"  # transient: tried again on the next run
# The states a sync looks at again; every other state is final.
PENDING = frozenset({ERROR, RETRY})

# AniList allows ~90 requests per minute; the list arrives in chunks of 500.
LIST_QUERY = (
    "query ($u: String, $s: [MediaListStatus], $chunk: Int) {"
    " MediaListCollection(userName: $u, type: MANGA, status_in: $s,"
    " chunk: $chunk, perChunk: 500) {"
    " hasNextChunk lists { entries { media { id title { romaji english } } } } } }"
)
MAX_CHUNKS = 20
# When this many entries have to wait, the others would too.
MAX_PAUSED = 5


class ImportListError(RuntimeError):
    """The list itself cannot be read (unknown or private user, outage)."""


class ImportListBusy(RuntimeError):
    """A sync is already running."""


class ImportListSkip(Exception):  # noqa: N818 - a verdict, not a failure
    """This entry is not added, for good; ``str(exc)`` says why."""


def _title(media: dict[str, Any]) -> str:
    titles = media.get("title") or {}
    return str(titles.get("english") or titles.get("romaji") or "").strip()


def parse_list_collection(payload: dict[str, Any]) -> tuple[list[dict], bool]:
    """``MediaListCollection`` → ([{anilist_id, title}], has_next_chunk)."""

    collection = (payload.get("data") or {}).get("MediaListCollection") or {}
    entries: list[dict[str, Any]] = []
    for media_list in collection.get("lists") or []:
        for entry in (media_list or {}).get("entries") or []:
            media = (entry or {}).get("media") or {}
            try:
                anilist_id = int(media.get("id"))
            except (TypeError, ValueError):
                continue
            if anilist_id > 0:
                entries.append({"anilist_id": anilist_id, "title": _title(media)})
    return entries, bool(collection.get("hasNextChunk"))


def _graphql_error(payload: object) -> str | None:
    if not isinstance(payload, dict):
        return None
    errors = payload.get("errors")
    if not errors:
        return None
    first = errors[0] if isinstance(errors, list) and errors else {}
    return str((first or {}).get("message") or "GraphQL error")


def select_catalogue_id(payload: dict[str, Any]) -> tuple[str | None, str]:
    """Pick the MangaBaka work for one AniList id: (id, why not if None).

    An active series counts as itself, a merged one as the series it was
    merged into; anything else (deleted, unknown state) is ignored.
    """

    candidates: list[str] = []
    for series in (payload.get("data") or {}).get("series") or []:
        if not isinstance(series, dict):
            continue
        merged = series.get("merged_with")
        if merged:
            candidate = str(merged)
        elif str(series.get("state") or "").casefold() == "active":
            candidate = str(series.get("id") or "")
        else:
            continue
        if candidate and candidate not in candidates:
            candidates.append(candidate)
    if len(candidates) == 1:
        return candidates[0], ""
    if not candidates:
        return None, "MangaBaka has no active series for this AniList id"
    return None, (
        "MangaBaka maps this AniList id to several series ("
        + ", ".join(f"mb:{item}" for item in candidates)
        + "); add the right one by hand"
    )


class ImportListPause(Exception):  # noqa: N818 - a verdict, not a failure
    """This entry has to wait; it is not recorded and comes up again."""


class ImportListTooLarge(ImportListPause):
    """This entry waits, but a smaller one after it may still fit: it does
    not count towards the pauses that stop a run."""


class AniListImportList:
    """Sync an AniList user's manga list into the library."""

    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        add_work: Callable[[str, str, str], Awaitable[str]],
        transport: httpx.AsyncBaseTransport | None = None,
        lookup_interval_seconds: float = 0.5,
        ledger: str | None = None,
        lookup_limit: int | None = None,
    ):
        self.settings = settings
        self.database = database
        # catalogue id → new series id; raises ImportListSkip for a verdict.
        self.add_work = add_work
        self.transport = transport
        self.lookup_interval_seconds = lookup_interval_seconds
        # Whose history ``import_list_item`` keeps, if not the account's own.
        self.ledger = ledger
        # New entries looked at in one run; the rest wait for the next.
        self.lookup_limit = lookup_limit
        self._lock = asyncio.Lock()
        self.last_run_account: str | None = None
        self.last_run_at: str | None = None
        self.last_error: str | None = None
        self.last_result: dict[str, Any] | None = None

    @property
    def username(self) -> str:
        return str(self.settings.import_list_anilist_username or "").strip()

    @property
    def account(self) -> str:
        """The ledger key: AniList user names are case-insensitive."""

        return self.ledger or self.username.casefold()

    @property
    def enabled(self) -> bool:
        return bool(self.username)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def status(self) -> dict[str, Any]:
        current = self.last_run_account == self.account
        return {
            "enabled": self.enabled,
            "running": self.running,
            "username": self.username,
            "statuses": self.settings.import_list_anilist_statuses,
            "monitor_mode": self.settings.import_list_monitor_mode,
            "interval_hours": self.settings.import_list_interval_hours,
            "last_run_at": self.last_run_at if current else None,
            "last_error": self.last_error if current else None,
            "last_result": self.last_result if current else None,
        }

    def items(self) -> list[dict[str, Any]]:
        return self.database.import_list_items(PROVIDER, self.account)

    def retry_skipped(self, external_ids: list[str] | None = None) -> int:
        """Queue skipped entries (all, or the given AniList ids) for the next
        sync. Removed works are the operator's choice and stay removed."""

        return self.database.requeue_import_list_items(
            PROVIDER,
            self.account,
            from_status=SKIPPED,
            to_status=RETRY,
            reason="Retry requested",
            external_ids=external_ids,
        )

    def _client(self) -> httpx.AsyncClient:
        return async_client(
            timeout=httpx.Timeout(float(self.settings.request_timeout_seconds)),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
            transport=self.transport,
        )

    async def fetch_list(
        self, client: httpx.AsyncClient, settings: Settings
    ) -> list[dict[str, Any]]:
        username = settings.import_list_anilist_username.strip()
        statuses = normalize_anilist_statuses(
            settings.import_list_anilist_statuses
        ).split(",")
        entries: list[dict[str, Any]] = []
        seen: set[int] = set()
        for chunk in range(1, MAX_CHUNKS + 1):
            try:
                response = await client.post(
                    settings.anilist_api_url,
                    json={
                        "query": LIST_QUERY,
                        "variables": {
                            "u": username,
                            "s": statuses,
                            "chunk": chunk,
                        },
                    },
                )
            except httpx.HTTPError as exc:
                raise ImportListError(
                    f"AniList is unreachable ({type(exc).__name__})"
                ) from exc
            try:
                payload = response.json()
            except ValueError:
                payload = None
            message = _graphql_error(payload)
            if message and "private" in message.casefold():
                raise ImportListError(
                    f"The AniList list of {username!r} is private; "
                    "make it public to import it"
                )
            if response.status_code in {403, 404} or (
                message and "not found" in message.casefold()
            ):
                raise ImportListError(
                    f"AniList user {username!r} not found or the list is "
                    f"private ({message or response.status_code}); the list "
                    "must be public"
                )
            if response.status_code >= 400 or message or not isinstance(payload, dict):
                raise ImportListError(
                    f"AniList answered {response.status_code}"
                    + (f": {message}" if message else "")
                )
            page, has_next = parse_list_collection(payload)
            for entry in page:
                if entry["anilist_id"] not in seen:
                    seen.add(entry["anilist_id"])
                    entries.append(entry)
            if not has_next:
                break
        return entries

    async def resolve(
        self, client: httpx.AsyncClient, anilist_id: int, settings: Settings
    ) -> str:
        """AniList id → MangaBaka id; ImportListSkip or a transient error."""

        base = settings.mangabaka_api_url.rstrip("/")
        response = await client.get(f"{base}/source/anilist/{int(anilist_id)}")
        if response.status_code == 404:
            raise ImportListSkip("MangaBaka does not know this AniList id")
        response.raise_for_status()
        catalogue_id, reason = select_catalogue_id(response.json())
        if catalogue_id is None:
            raise ImportListSkip(reason)
        return catalogue_id

    @staticmethod
    def _empty_summary(enabled: bool) -> dict[str, Any]:
        return {
            "enabled": enabled,
            "fetched": 0,
            "added": 0,
            "already_in_library": 0,
            "previously_processed": 0,
            "skipped": [],
            "errors": [],
        }

    async def sync(self) -> dict[str, Any]:
        summary = self._empty_summary(self.enabled)
        if not self.enabled:
            return summary
        if self._lock.locked():
            raise ImportListBusy("The AniList import list is already syncing")
        async with self._lock:
            self.last_run_account = self.account
            self.last_error = self.last_result = None
            self.last_run_at = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                await self._sync(summary, dry_run=False)
            except Exception as exc:
                self.last_error = redact_secrets(f"{exc}")[:300]
                raise
            self.last_error = (
                f"{len(summary['errors'])} entries failed; retried next run"
                if summary["errors"]
                else None
            )
            self.last_result = {
                key: len(value) if isinstance(value, list) else value
                for key, value in summary.items()
            }
            return summary

    async def preview(self) -> dict[str, Any]:
        """What the next sync would do, without adding or recording anything.

        ``would_add`` lists the works that are not in the library yet. A work
        Add New refuses later (a finished work under ``future``) still shows
        here: that verdict needs the full catalogue record.
        """

        summary = {**self._empty_summary(self.enabled), "would_add": []}
        if not self.enabled:
            return summary
        if self._lock.locked():
            raise ImportListBusy("The AniList import list is already syncing")
        async with self._lock:
            await self._sync(summary, dry_run=True)
        return summary

    async def _sync(self, summary: dict[str, Any], *, dry_run: bool) -> None:
        # Settings can change while a request is in flight. Pin the account
        # and import policy before the first await, including for previews.
        settings = self.settings.model_copy()
        account = self.account

        def record(external_id: str, **fields: Any) -> None:
            if not dry_run:
                self.database.record_import_list_item(
                    PROVIDER, account, external_id, **fields
                )

        async with self._client() as client:
            entries = await self.fetch_list(client, settings)
            summary["fetched"] = len(entries)
            handled = {
                str(item["external_id"]): str(item["status"])
                for item in self.database.import_list_items(PROVIDER, account)
            }
            owners = dict(self.database.catalogue_identity_owners())
            looked_up = 0
            paused = 0
            for entry in entries:
                external_id = str(entry["anilist_id"])
                title = entry["title"]
                if handled.get(external_id, ERROR) not in PENDING:
                    summary["previously_processed"] += 1
                    continue
                if paused >= MAX_PAUSED or looked_up == self.lookup_limit:
                    summary["waiting"] = summary.get("waiting", 0) + 1
                    continue
                if looked_up and self.lookup_interval_seconds > 0:
                    await asyncio.sleep(self.lookup_interval_seconds)
                looked_up += 1
                catalogue_id: str | None = None
                try:
                    catalogue_id = await self.resolve(
                        client, entry["anilist_id"], settings
                    )
                    # Two AniList ids can name one work: the second finds the
                    # work the first added (or would add) and adds nothing.
                    owner = owners.get(catalogue_id)
                    if owner is not None:
                        record(
                            external_id,
                            status=IN_LIBRARY,
                            title=title,
                            catalogue_id=catalogue_id,
                            manga_id=owner or None,
                        )
                        summary["already_in_library"] += 1
                        continue
                    if dry_run:
                        owners[catalogue_id] = ""
                        summary["would_add"].append(
                            {
                                "anilist_id": entry["anilist_id"],
                                "title": title,
                                "catalogue_id": catalogue_id,
                            }
                        )
                        continue
                    manga_id = await self.add_work(
                        catalogue_id,
                        settings.default_language,
                        settings.import_list_monitor_mode,
                    )
                except ImportListPause as pause:
                    if not isinstance(pause, ImportListTooLarge):
                        paused += 1
                    summary["waiting"] = summary.get("waiting", 0) + 1
                    continue
                except ImportListSkip as skip:
                    reason = str(skip)
                    record(
                        external_id,
                        status=SKIPPED,
                        title=title,
                        catalogue_id=catalogue_id,
                        reason=reason,
                    )
                    summary["skipped"].append(
                        {
                            "anilist_id": entry["anilist_id"],
                            "title": title,
                            "reason": reason,
                        }
                    )
                    continue
                except Exception as exc:  # noqa: BLE001 - recorded, retried next run
                    reason = redact_secrets(failure_text(exc))[:300]
                    logger.warning(
                        "AniList import of %s failed: %s", external_id, reason
                    )
                    record(
                        external_id,
                        status=ERROR,
                        title=title,
                        catalogue_id=catalogue_id,
                        reason=reason,
                    )
                    summary["errors"].append(
                        {
                            "anilist_id": entry["anilist_id"],
                            "title": title,
                            "reason": reason,
                        }
                    )
                    continue
                owners[catalogue_id] = manga_id
                record(
                    external_id,
                    status=ADDED,
                    title=title,
                    catalogue_id=catalogue_id,
                    manga_id=manga_id,
                )
                summary["added"] += 1
