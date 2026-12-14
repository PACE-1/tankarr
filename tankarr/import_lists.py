"""Import lists: add the works of an external reading list to the library.

One provider for now: an AniList user's manga list. The list is read through
AniList's public GraphQL API (no account, no key: the list must be public),
each entry is mapped to its MangaBaka work by AniList id, never by title, and
a work not yet in the library is added the way Add New adds it.

Every entry handled is remembered in ``import_list_item``. A work the
operator later removes from Tankarr is therefore not added again; only an
entry whose last attempt hit a transient error is tried on the next run.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import httpx

from tankarr import USER_AGENT
from tankarr.config import Settings, normalize_anilist_statuses
from tankarr.database import Database
from tankarr.http import async_client
from tankarr.redaction import redact_secrets

logger = logging.getLogger(__name__)

PROVIDER = "anilist"

# Item states persisted in import_list_item.
ADDED = "added"
IN_LIBRARY = "in_library"
SKIPPED = "skipped"
ERROR = "error"  # transient: the only state tried again

# AniList allows ~90 requests per minute; the list arrives in chunks of 500.
LIST_QUERY = (
    "query ($u: String, $s: [MediaListStatus], $chunk: Int) {"
    " MediaListCollection(userName: $u, type: MANGA, status_in: $s,"
    " chunk: $chunk, perChunk: 500) {"
    " hasNextChunk lists { entries { media { id title { romaji english } } } } } }"
)
MAX_CHUNKS = 20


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


class AniListImportList:
    """Sync an AniList user's manga list into the library."""

    def __init__(
        self,
        settings: Settings,
        database: Database,
        *,
        add_work: Callable[[str], Awaitable[str]],
        transport: httpx.AsyncBaseTransport | None = None,
        lookup_interval_seconds: float = 0.5,
    ):
        self.settings = settings
        self.database = database
        # catalogue id → new series id; raises ImportListSkip for a verdict.
        self.add_work = add_work
        self.transport = transport
        self.lookup_interval_seconds = lookup_interval_seconds
        self._lock = asyncio.Lock()
        self.last_run_at: str | None = None
        self.last_error: str | None = None
        self.last_result: dict[str, Any] | None = None

    @property
    def username(self) -> str:
        return str(self.settings.import_list_anilist_username or "").strip()

    @property
    def enabled(self) -> bool:
        return bool(self.username)

    @property
    def running(self) -> bool:
        return self._lock.locked()

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "running": self.running,
            "username": self.username,
            "statuses": self.settings.import_list_anilist_statuses,
            "monitor_mode": self.settings.import_list_monitor_mode,
            "interval_hours": self.settings.import_list_interval_hours,
            "last_run_at": self.last_run_at,
            "last_error": self.last_error,
            "last_result": self.last_result,
        }

    def items(self) -> list[dict[str, Any]]:
        return self.database.import_list_items(PROVIDER)

    def _client(self) -> httpx.AsyncClient:
        return async_client(
            timeout=httpx.Timeout(float(self.settings.request_timeout_seconds)),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
            transport=self.transport,
        )

    async def fetch_list(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        statuses = normalize_anilist_statuses(
            self.settings.import_list_anilist_statuses
        ).split(",")
        entries: list[dict[str, Any]] = []
        seen: set[int] = set()
        for chunk in range(1, MAX_CHUNKS + 1):
            try:
                response = await client.post(
                    self.settings.anilist_api_url,
                    json={
                        "query": LIST_QUERY,
                        "variables": {
                            "u": self.username,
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
                    f"The AniList list of {self.username!r} is private; "
                    "make it public to import it"
                )
            if response.status_code in {403, 404} or (
                message and "not found" in message.casefold()
            ):
                raise ImportListError(
                    f"AniList user {self.username!r} not found or the list is "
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

    async def resolve(self, client: httpx.AsyncClient, anilist_id: int) -> str:
        """AniList id → MangaBaka id; ImportListSkip or a transient error."""

        base = self.settings.mangabaka_api_url.rstrip("/")
        response = await client.get(f"{base}/source/anilist/{int(anilist_id)}")
        if response.status_code == 404:
            raise ImportListSkip("MangaBaka does not know this AniList id")
        response.raise_for_status()
        catalogue_id, reason = select_catalogue_id(response.json())
        if catalogue_id is None:
            raise ImportListSkip(reason)
        return catalogue_id

    async def sync(self) -> dict[str, Any]:
        summary: dict[str, Any] = {
            "enabled": self.enabled,
            "fetched": 0,
            "added": 0,
            "already_in_library": 0,
            "previously_processed": 0,
            "skipped": [],
            "errors": [],
        }
        if not self.enabled:
            return summary
        if self._lock.locked():
            raise ImportListBusy("The AniList import list is already syncing")
        async with self._lock:
            self.last_run_at = datetime.now(UTC).isoformat(timespec="seconds")
            try:
                await self._sync(summary)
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

    async def _sync(self, summary: dict[str, Any]) -> None:
        async with self._client() as client:
            entries = await self.fetch_list(client)
            summary["fetched"] = len(entries)
            handled = {
                str(item["external_id"]): str(item["status"])
                for item in self.database.import_list_items(PROVIDER)
            }
            owners = dict(self.database.catalogue_identity_owners())
            looked_up = False
            for entry in entries:
                external_id = str(entry["anilist_id"])
                title = entry["title"]
                if handled.get(external_id, ERROR) != ERROR:
                    summary["previously_processed"] += 1
                    continue
                if looked_up and self.lookup_interval_seconds > 0:
                    await asyncio.sleep(self.lookup_interval_seconds)
                looked_up = True
                catalogue_id: str | None = None
                try:
                    catalogue_id = await self.resolve(client, entry["anilist_id"])
                    owner = owners.get(catalogue_id)
                    if owner is not None:
                        self.database.record_import_list_item(
                            PROVIDER,
                            external_id,
                            status=IN_LIBRARY,
                            title=title,
                            catalogue_id=catalogue_id,
                            manga_id=owner,
                        )
                        summary["already_in_library"] += 1
                        continue
                    manga_id = await self.add_work(catalogue_id)
                except ImportListSkip as skip:
                    reason = str(skip)
                    self.database.record_import_list_item(
                        PROVIDER,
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
                    reason = redact_secrets(f"{type(exc).__name__}: {exc}")[:300]
                    logger.warning(
                        "AniList import of %s failed: %s", external_id, reason
                    )
                    self.database.record_import_list_item(
                        PROVIDER,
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
                self.database.record_import_list_item(
                    PROVIDER,
                    external_id,
                    status=ADDED,
                    title=title,
                    catalogue_id=catalogue_id,
                    manga_id=manga_id,
                )
                summary["added"] += 1
