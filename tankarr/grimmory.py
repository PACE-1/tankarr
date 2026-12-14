"""Grimmory as a managed library reader.

Grimmory watches the same directory Tankarr writes to, but it only learns
about new, renamed or removed files when a library rescan runs (unless its own
folder watcher is on). This client gives Tankarr the same handle it has on
Komga and Stump, kept deliberately small: a scan refreshes every Grimmory
library whose folder covers Tankarr's library path, and the reports count how
many tracked books Grimmory indexes. Grimmory has no API keys: Tankarr logs in
with a username and password and uses the returned bearer token.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from time import monotonic
from typing import Any

import httpx

from tankarr.config import Settings
from tankarr.http import async_client

# Grimmory access tokens are short-lived JWTs; log in again well before expiry.
TOKEN_MAX_AGE_SECONDS = 600.0


def grimmory_book_path(book: dict[str, Any]) -> str:
    """Absolute path of a Grimmory book's primary file, as Grimmory sees it."""

    primary = book.get("primaryFile")
    if not isinstance(primary, dict):
        return ""
    path = str(primary.get("filePath") or "").replace("\\", "/")
    if path:
        return path
    # Older or trimmed payloads: rebuild it from the library-relative parts.
    library_path = book.get("libraryPath")
    root = str(library_path.get("path") or "") if isinstance(library_path, dict) else ""
    name = str(primary.get("fileName") or "")
    if not root or not name:
        return ""
    parts = [root.rstrip("/"), str(primary.get("fileSubPath") or "").strip("/"), name]
    return "/".join(part for part in parts if part)


def grimmory_file_paths(book: dict[str, Any]) -> list[str]:
    """Every file Grimmory holds for a book: the primary file first, then the
    files it attached as alternative formats of the same book."""

    paths = [grimmory_book_path(book)]
    for alternative in book.get("alternativeFormats") or []:
        if isinstance(alternative, dict):
            paths.append(grimmory_book_path({"primaryFile": alternative}))
    return [path for path in paths if path]


def _covers(library_root: str, wanted: str) -> bool:
    root = library_root.rstrip("/") or "/"
    if root == "/":
        return wanted.startswith("/")
    return wanted == root or wanted.startswith(root + "/")


class GrimmoryLibraryClient:
    """Drop-in for :class:`tankarr.komga.KomgaClient` when the reader is Grimmory."""

    standalone = False
    label = "Grimmory"
    kind = "grimmory"
    # Grimmory indexes the library for reading only; a lagging index never
    # blocks Tankarr's own readiness.
    gates_readiness = False
    supports_catalogue_metadata = False
    supports_catalogue_artwork = False

    def __init__(self, settings: Settings):
        self.settings = settings
        self._operation_lock = asyncio.Lock()
        self._token: str | None = None
        self._token_acquired_at = 0.0
        self.last_probe: dict[str, Any] | None = None

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.reader_url
            and self.settings.reader_username
            and self.settings.reader_password
        )

    # -- transport --------------------------------------------------------

    def _client(self) -> httpx.AsyncClient:
        base = (self.settings.reader_api_url or self.settings.reader_url or "").rstrip(
            "/"
        )
        read_timeout = max(
            30.0,
            min(float(self.settings.komga_reconcile_timeout_seconds), 120.0),
        )
        return async_client(
            base_url=base,
            timeout=httpx.Timeout(read_timeout, connect=10.0),
        )

    async def _login(self, client: httpx.AsyncClient) -> str:
        response = await client.post(
            "/api/v1/auth/login",
            json={
                "username": self.settings.reader_username,
                "password": self.settings.reader_password,
            },
        )
        if response.status_code in {401, 403}:
            raise ValueError("Grimmory rejected the username or password")
        response.raise_for_status()
        payload = response.json() or {}
        token = (
            str(payload.get("accessToken") or "") if isinstance(payload, dict) else ""
        )
        if not token:
            raise ValueError("Grimmory did not return an access token")
        self._token = token
        self._token_acquired_at = monotonic()
        return token

    async def _request(
        self, client: httpx.AsyncClient, method: str, path: str, **kwargs: Any
    ) -> httpx.Response:
        if (
            self._token is None
            or monotonic() - self._token_acquired_at > TOKEN_MAX_AGE_SECONDS
        ):
            await self._login(client)
        response: httpx.Response | None = None
        for attempt in range(2):
            response = await client.request(
                method,
                path,
                headers={"Authorization": f"Bearer {self._token}"},
                **kwargs,
            )
            if response.status_code == 401 and attempt == 0:
                await self._login(client)
                continue
            break
        assert response is not None
        response.raise_for_status()
        return response

    # -- queries ----------------------------------------------------------

    def _wanted_root(self) -> str:
        return str(self.settings.reader_library_path or "").rstrip("/") or "/"

    async def _libraries(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """Grimmory libraries whose folder contains Tankarr's library path."""

        response = await self._request(client, "GET", "/api/v1/libraries")
        payload = response.json() or []
        if not isinstance(payload, list):
            raise ValueError("Grimmory returned an invalid library list")
        wanted = self._wanted_root()
        matched: list[dict[str, Any]] = []
        for library in payload:
            if not isinstance(library, dict) or library.get("id") is None:
                continue
            roots = [
                str(item.get("path") or "")
                for item in library.get("paths") or []
                if isinstance(item, dict) and item.get("path")
            ]
            if any(_covers(root, wanted) for root in roots):
                matched.append(
                    {
                        "id": str(library["id"]),
                        "name": library.get("name"),
                        "paths": roots,
                    }
                )
        if not matched:
            raise ValueError(
                f"Grimmory has no library covering {wanted}; "
                "set Settings → Reader → Library path"
            )
        return matched

    async def _books(
        self, client: httpx.AsyncClient, libraries: list[dict[str, Any]]
    ) -> dict[str, dict[str, Any]]:
        """Indexed books under Tankarr's library path, keyed by absolute path."""

        prefix = self._wanted_root().rstrip("/") + "/"
        found: dict[str, dict[str, Any]] = {}
        for library in libraries:
            response = await self._request(
                client, "GET", f"/api/v1/libraries/{library['id']}/book"
            )
            payload = response.json() or []
            if not isinstance(payload, list):
                raise ValueError("Grimmory returned an invalid book list")
            for book in payload:
                if not isinstance(book, dict):
                    continue
                # A library in "one book per folder" mode attaches every
                # other CBZ of a series folder to one book as an alternative
                # format. Those files are indexed; counting them as missing
                # would refresh the library after every import.
                for path in grimmory_file_paths(book):
                    if path.startswith(prefix):
                        found[path] = book
        return found

    async def _refresh(
        self, client: httpx.AsyncClient, libraries: list[dict[str, Any]]
    ) -> list[str]:
        # Grimmory queues the rescan in the background and answers 204; a
        # rescan already queued for the same library is coalesced server-side.
        refreshed: list[str] = []
        for library in libraries:
            await self._request(
                client, "PUT", f"/api/v1/libraries/{library['id']}/refresh"
            )
            refreshed.append(library["id"])
        return refreshed

    def _target_paths(self, expected: Iterable[str]) -> set[str]:
        prefix = self._wanted_root().rstrip("/")
        return {f"{prefix}/{str(path).lstrip('/')}" for path in expected}

    def _report(
        self,
        libraries: list[dict[str, Any]],
        targets: set[str],
        active: dict[str, dict[str, Any]],
        *,
        triggered: bool,
    ) -> dict[str, Any]:
        matched = targets & active.keys()
        missing = sorted(targets - active.keys())
        stale = sorted(path for path in active if path not in targets)
        grouped = sum(1 for path in matched if grimmory_book_path(active[path]) != path)
        warnings = (
            [
                f"Grimmory groups {grouped} tracked files into other books; set "
                "its library to one book per file"
            ]
            if grouped
            else []
        )
        return {
            "warnings": warnings,
            "configured": True,
            "reader": self.kind,
            "reader_label": self.label,
            "triggered": triggered,
            "library_id": libraries[0]["id"],
            "library_ids": [library["id"] for library in libraries],
            "active_books": len(active),
            "expected_books": len(targets),
            "matched_expected_books": len(matched),
            "missing_books": len(missing),
            "missing_sample": missing[:5],
            "stale_books": len(stale),
            "stale_sample": stale[:5],
            # Grimmory exposes no scan job to wait for; a refresh it accepted
            # runs in the background and the counts above predate it.
            "scan_running": triggered,
            "scan_deferred": False,
            "retry_in_seconds": 0,
        }

    # -- managed-reader contract -----------------------------------------

    async def scan(self, expected_relative_paths: Iterable[str] = ()) -> dict[str, Any]:
        """Refresh the matching Grimmory libraries and report alignment."""

        async with self._operation_lock:
            if not self.configured:
                return {"configured": False, "triggered": False}
            targets = self._target_paths(
                dict.fromkeys(str(p) for p in expected_relative_paths)
            )
            async with self._client() as client:
                libraries = await self._libraries(client)
                await self._refresh(client, libraries)
                active = await self._books(client, libraries)
            return self._report(libraries, targets, active, triggered=True)

    async def force_scan(
        self, expected_relative_paths: Iterable[str] = ()
    ) -> dict[str, Any]:
        """A refresh is always immediate in Grimmory; same as :meth:`scan`."""

        return await self.scan(expected_relative_paths)

    async def ensure_present(
        self, expected_relative_paths: Iterable[str]
    ) -> dict[str, Any]:
        """Audit tracked books and refresh only when Grimmory is missing one."""

        async with self._operation_lock:
            if not self.configured:
                return {
                    "configured": False,
                    "ready": True,
                    "triggered": False,
                    "expected_books": 0,
                }
            targets = self._target_paths(
                dict.fromkeys(str(p) for p in expected_relative_paths)
            )
            async with self._client() as client:
                libraries = await self._libraries(client)
                active = await self._books(client, libraries)
                triggered = bool(targets - active.keys())
                if triggered:
                    await self._refresh(client, libraries)
            report = self._report(libraries, targets, active, triggered=triggered)
            # Files Grimmory cannot index are reported, never blocking: the
            # library itself is complete on disk.
            report["ready"] = True
            return report

    async def sync_imported_path(self, relative_path: str) -> dict[str, Any]:
        """Refresh the covering libraries unless the new book is already indexed."""

        async with self._operation_lock:
            if not self.configured:
                return {"configured": False, "triggered": False, "sync_pending": True}
            relative = PurePosixPath(str(relative_path))
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise ValueError(f"Unsafe Grimmory library path: {relative_path}")
            target = f"{self._wanted_root().rstrip('/')}/{relative.as_posix()}"
            async with self._client() as client:
                libraries = await self._libraries(client)
                active = await self._books(client, libraries)
                present = target in active
                if not present:
                    await self._refresh(client, libraries)
            return {
                "configured": True,
                "reader": self.kind,
                "reader_label": self.label,
                "triggered": not present,
                "sync_pending": not present,
                "scan_scope": "library",
                "scan_running": not present,
                "path": target,
            }

    async def probe(self) -> dict[str, Any]:
        """Cheap status for System: matching libraries and their book count."""

        if not self.configured:
            return {"configured": False}
        async with self._client() as client:
            libraries = await self._libraries(client)
            active = await self._books(client, libraries)
        series = {
            str((book.get("metadata") or {}).get("seriesName") or "")
            for book in active.values()
            if isinstance(book.get("metadata"), dict)
        }
        series.discard("")
        result = {
            "configured": True,
            "reader": self.kind,
            "reader_label": self.label,
            "library_id": libraries[0]["id"],
            "library_name": libraries[0].get("name"),
            "book_count": len(active),
            "series_count": len(series),
            "scan_running": False,
            "running_job": None,
            "last_scan": None,
            "probed_at": datetime.now(UTC).isoformat(),
        }
        self.last_probe = result
        return result

    async def purge_stale_trash(
        self,
        expected_relative_paths: Iterable[str],
        *,
        path_exists: Callable[[str], bool],
    ) -> dict[str, Any]:
        """Nothing to empty: a Grimmory rescan deletes records of missing files."""

        return {
            "configured": self.configured,
            "triggered": False,
            "purged": False,
            "removed_books": 0,
            "stale_series": 0,
            "renamed_books": 0,
        }

    async def prepare_for_moves(self) -> dict[str, Any]:
        # Grimmory keeps no state Tankarr depends on across renames.
        return {"configured": self.configured, "ready": True, "triggered": False}

    async def reconcile_deleted(
        self,
        relative_paths: Iterable[str],
        *,
        safety_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        """Let Grimmory drop records for files Tankarr removed: a rescan does it.

        The rescan runs in the background, so the caller's receipt is kept
        (``sync_pending``) until a later call finds the records gone.
        """

        if safety_check is not None:
            safety_check()
        paths = tuple(relative_paths)
        if not paths or not self.configured:
            return {
                "configured": self.configured,
                "requested": bool(paths),
                "triggered": False,
                "purged": False,
                "paths": len(paths),
            }
        async with self._operation_lock:
            targets = self._target_paths(paths)
            async with self._client() as client:
                libraries = await self._libraries(client)
                active = await self._books(client, libraries)
                remaining = targets & active.keys()
                if remaining:
                    if safety_check is not None:
                        safety_check()
                    await self._refresh(client, libraries)
        return {
            "configured": True,
            "reader": self.kind,
            "reader_label": self.label,
            "requested": True,
            "triggered": bool(remaining),
            "scan_running": bool(remaining),
            "purged": not remaining,
            "sync_pending": bool(remaining),
            "paths": len(paths),
        }


__all__ = ["GrimmoryLibraryClient", "grimmory_book_path"]
