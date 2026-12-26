"""One-way reading progress: from Tankarr to each user's own AniList list.

Off until a user connects their own account and starts it. Tankarr sends a
finished chapter or book of a title that is already on the user's list, found
by its stored AniList ID, and nothing else:

* progress is only ever raised; the list status is sent back unchanged;
* titles that are not on the list, private entries and finished titles stay
  as they are;
* the first part of a split chapter waits for the last one.

A finished book only writes a row to ``anilist_progress``. The loop sends it a
few minutes later, so reading never waits for AniList and several books in a
row are one update. Tokens are in a file of their own, readable by the owner
only (:class:`TokenFile`): never in the database, and so not in a backup.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
import sqlite3
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict
from starlette.concurrency import run_in_threadpool

from tankarr import USER_AGENT
from tankarr.access import CurrentUser, Principal
from tankarr.auth import LoginThrottle, _read_secret, _write_secret
from tankarr.config import ANILIST_LIST_STATUSES
from tankarr.content_limit import visible_series
from tankarr.http import async_client
from tankarr.users import confirmed_since

if TYPE_CHECKING:
    from tankarr.config import Settings
    from tankarr.database import Database
    from tankarr.metadata.anilist import AniListMetadataSource
    from tankarr.users import UserStore

logger = logging.getLogger(__name__)

ANILIST_TABLES = """
CREATE TABLE IF NOT EXISTS anilist_account (
    user_id INTEGER PRIMARY KEY REFERENCES user_account(id) ON DELETE CASCADE,
    token_key TEXT NOT NULL,
    anilist_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    rejected INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT NOT NULL,
    last_sent_at TEXT
);
CREATE TABLE IF NOT EXISTS anilist_progress (
    user_id INTEGER NOT NULL REFERENCES anilist_account(user_id) ON DELETE CASCADE,
    manga_id TEXT NOT NULL REFERENCES manga(id) ON DELETE CASCADE,
    chapters INTEGER,
    volumes INTEGER,
    due_at REAL,
    attempts INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, manga_id)
);
"""

# https://docs.anilist.co/guide/auth/ : the "auth pin" page shows the code to
# the user, so an installation needs no address that AniList can redirect to.
AUTHORIZE_URL = "https://anilist.co/api/v2/oauth/authorize"
TOKEN_URL = "https://anilist.co/api/v2/oauth/token"
PIN_URL = "https://anilist.co/api/v2/oauth/pin"
TOKEN_LIFETIME = timedelta(days=365)

SEND_DELAY = 300.0
RETRY_BASE = 300.0
RETRY_CAP = 6 * 3600.0
MAX_ATTEMPTS = 10
BATCH = 50
# Behind everything else that asks AniList; a person waiting goes first.
BACKGROUND, INTERACTIVE = 60, 10
# Every list status except COMPLETED.
RAISED_STATUSES = frozenset(ANILIST_LIST_STATUSES) - {"COMPLETED"}
# A label like 20240131 is a date, and progress cannot be taken back.
MAX_NUMBER = 9_999

ENTRIES_QUERY = """
query ($ids: [Int]) {
  Viewer { id }
  Page(perPage: 50) {
    media(id_in: $ids, type: MANGA) {
      id chapters volumes
      mediaListEntry { id status progress progressVolumes private }
    }
  }
}
"""
SAVE_MUTATION = """
mutation ($id: Int, $status: MediaListStatus, $progress: Int, $progressVolumes: Int) {
  SaveMediaListEntry(id: $id, status: $status, progress: $progress,
                     progressVolumes: $progressVolumes) { id }
}
"""


class AniListError(RuntimeError):
    """AniList did not do it; the message is safe to show and to log."""


class TokenRejected(AniListError):
    """The token expired or the user withdrew it."""


class RateLimited(AniListError):
    """AniList asked for a pause."""


class TokenFile:
    """The users' tokens, by the random key their account row names.

    The key, not the user's number, joins the two: a database from an older
    backup may count users again, and must not find another user's token.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, str]:
        try:
            stored = json.loads(_read_secret(self.path, 1) or b"{}")
        except ValueError:
            logger.warning("The file with the AniList tokens is damaged")
            return {}
        return stored if isinstance(stored, dict) else {}

    def get(self, key: str) -> str | None:
        return self._read().get(key)

    def add(self, key: str, token: str) -> None:
        with self._lock:
            _write_secret(self.path, json.dumps({**self._read(), key: token}).encode())

    def keep(self, keys: Callable[[], Iterable[str]]) -> None:
        """Remove every token whose key is not among ``keys()``."""

        with self._lock:
            stored = self._read()
            if stored:
                known = set(keys())
                kept = {key: token for key, token in stored.items() if key in known}
                if kept != stored:
                    _write_secret(self.path, json.dumps(kept).encode())


def reading_unit(
    release: dict[str, Any], labels: Iterable[object]
) -> tuple[str, int] | None:
    """What finishing this book means on AniList: ``("chapters", 12)``.

    ``labels`` are the chapter numbers known for the series. None: the book
    has no whole number, or is a part of a chapter that is not complete yet.
    """

    if release.get("release_unit") == "volume":
        number = _number(release.get("volume"))
        return ("volumes", int(number)) if number and number.is_integer() else None
    if (release.get("numbering_status") or "mapped") != "mapped":
        return None
    number = _number(release.get("canonical_chapter") or release.get("chapter"))
    if number is None:
        return None
    if number.is_integer():
        return "chapters", int(number)
    # 12.1, 12.2, ... without a chapter 12 are parts of it. Finishing the last
    # one finishes the chapter, and a later chapter shows that it is the last.
    # Any other decimal is an extra, which AniList does not count.
    whole = int(number)
    known = {value for value in map(_number, labels) if value is not None}
    parts = sorted(value for value in known if int(value) == whole)
    split = [round(whole + part / 10, 1) for part in range(1, len(parts) + 1)]
    if whole and len(parts) > 1 and parts == split and number == parts[-1]:
        if any(value >= whole + 1 for value in known):
            return "chapters", whole
    return None


def _number(value: object) -> float | None:
    try:
        number = float(str(value))
    except ValueError:
        return None
    return number if 0 < number <= MAX_NUMBER else None


def compare(
    media: dict[str, Any] | None, target: dict[str, Any]
) -> tuple[str, dict[str, int]]:
    """What may be sent for one title: an outcome, and the units to raise."""

    if media is None:
        return "unknown", {}
    entry = media.get("mediaListEntry")
    if not entry:
        return "not_listed", {}
    if entry.get("private"):
        return "private", {}
    if entry.get("status") not in RAISED_STATUSES:
        return "finished", {}
    raised: dict[str, int] = {}
    outcome = "up_to_date"
    for unit, field in (("chapters", "progress"), ("volumes", "progressVolumes")):
        wanted, total = target.get(unit), media.get(unit)
        if not wanted or wanted <= (entry.get(field) or 0):
            continue
        if total and wanted > total:
            # Another edition or numbering; the number means something else.
            outcome = "numbering"
        else:
            raised[unit] = wanted
    return ("raise", raised) if raised else (outcome, {})


@dataclass(frozen=True, slots=True)
class Account:
    user_id: int
    token_key: str
    anilist_id: int
    name: str
    enabled: bool
    rejected: bool
    expires_at: str
    last_sent_at: str | None

    @property
    def stopped(self) -> bool:
        """The user has to connect again."""

        return self.rejected or datetime.now(UTC) >= datetime.fromisoformat(
            self.expires_at
        )


def account_of(database: Database, user_id: int) -> Account | None:
    with database.connect() as connection:
        row = connection.execute(
            "SELECT * FROM anilist_account WHERE user_id=?", (user_id,)
        ).fetchone()
    if row is None:
        return None
    flags = {name: bool(row[name]) for name in ("enabled", "rejected")}
    return Account(**{**dict(row), **flags})


def reader_state(database: Database, user_id: int) -> str | None:
    """For the reader: ``on``, ``stopped`` (connect again) or None (off)."""

    account = account_of(database, user_id)
    if account is None or not account.enabled:
        return None
    return "stopped" if account.stopped else "on"


def anilist_ids(database: Database, manga_ids: Iterable[str]) -> dict[str, int]:
    """The AniList ID stored for each series: the one an administrator chose,
    then the one its source or its MangaBaka record names. Never a title match."""

    wanted = set(manga_ids)
    found: dict[str, int] = {}
    with database.connect() as connection:
        rows = connection.execute(
            """
            SELECT manga_id, external_id, 0 AS rank FROM metadata_manual_correlation
            WHERE source='anilist'
            UNION ALL
            SELECT manga_id, external_id, 1 FROM metadata_provider_correlation
            WHERE source='anilist'
            UNION ALL
            SELECT manga_id, json_extract(data_json, '$.external_ids.anilist'), 2
            FROM metadata_source_record
            WHERE source='mangabaka' AND entity_type IN ('series', 'work')
              AND entity_key=''
            ORDER BY rank
            """
        ).fetchall()
    for row in rows:
        text = str(row["external_id"] or "")
        if row["manga_id"] in wanted and text.isdecimal():
            if 0 < int(text) < 2**31:  # what AniList accepts
                found.setdefault(row["manga_id"], int(text))
    return found


class AniListProgress:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        users: UserStore,
        source: AniListMetadataSource,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.settings = settings
        self.database = database
        self.users = users
        self.source = source
        self.transport = transport
        self.tokens = TokenFile(settings.data_dir / "anilist-tokens.json")
        self._paused_until = 0.0
        # Connecting, disconnecting and removing a user change row and file.
        self._changes = threading.Lock()

    @property
    def configured(self) -> bool:
        return bool(
            self.settings.anilist_client_id and self.settings.anilist_client_secret
        )

    # -- AniList ---------------------------------------------------------------

    async def _post(
        self, url: str, body: dict[str, Any], *, token: str | None, priority: int
    ) -> dict[str, Any]:
        """One request in the pace shared with the AniList catalogue client.

        No retry here: the caller decides, and a pause AniList asks for holds
        for every user. Errors never quote the answer, which may repeat a code
        or a token.
        """

        if time.monotonic() < self._paused_until:
            raise RateLimited("AniList asked Tankarr to wait. Try again later.")
        await self.source.api.limiter.acquire(priority)
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with async_client(
                timeout=self.settings.request_timeout_seconds,
                follow_redirects=False,
                **({"transport": self.transport} if self.transport else {}),
            ) as client:
                response = await client.post(url, json=body, headers=headers)
        except httpx.HTTPError as exc:
            raise AniListError(
                f"AniList is unreachable ({type(exc).__name__})"
            ) from None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        payload = payload if isinstance(payload, dict) else {}
        errors = [e for e in payload.get("errors") or [] if isinstance(e, dict)]
        statuses = {response.status_code, *(error.get("status") for error in errors)}
        if 429 in statuses:
            try:
                wait = float(response.headers.get("Retry-After", ""))
            except ValueError:
                wait = 0.0
            # The documented timeout is a minute.
            wait = min(max(wait, 60.0), 3600.0)
            self._paused_until = time.monotonic() + wait
            raise RateLimited("AniList asked Tankarr to wait. Try again later.")
        if token and (
            401 in statuses
            or any(
                str(error.get("message")).casefold() == "invalid token"
                for error in errors
            )
        ):
            raise TokenRejected("AniList no longer accepts this connection")
        if response.status_code != 200 or errors:
            raise AniListError(
                f"AniList answered with an error (HTTP {response.status_code})"
            )
        return payload

    async def _graphql(
        self, token: str, query: str, variables: dict[str, Any], priority: int
    ) -> dict[str, Any]:
        payload = await self._post(
            self.settings.anilist_api_url,
            {"query": query, "variables": variables},
            token=token,
            priority=priority,
        )
        data = payload.get("data")
        if not isinstance(data, dict):
            raise AniListError("AniList sent an unexpected answer")
        return data

    async def _entries(
        self, token: str, ids: Iterable[int], priority: int
    ) -> dict[int, dict[str, Any]]:
        """The user's own entries for these titles, 50 titles per request."""

        wanted = sorted(set(ids))
        found: dict[int, dict[str, Any]] = {}
        for start in range(0, len(wanted), BATCH):
            data = await self._graphql(
                token, ENTRIES_QUERY, {"ids": wanted[start : start + BATCH]}, priority
            )
            if not data.get("Viewer"):
                raise TokenRejected("AniList no longer accepts this connection")
            media = (data.get("Page") or {}).get("media")
            if not isinstance(media, list):
                raise AniListError("AniList sent an unexpected answer")
            found |= {item["id"]: item for item in media if item}
        return found

    # -- Accounts --------------------------------------------------------------

    def authorize_url(self) -> str:
        return f"{AUTHORIZE_URL}?" + urlencode(
            {
                "client_id": self.settings.anilist_client_id,
                "redirect_uri": PIN_URL,
                "response_type": "code",
            }
        )

    async def connect(self, user_id: int, code: str) -> None:
        answer = await self._post(
            TOKEN_URL,
            {
                "grant_type": "authorization_code",
                "client_id": self.settings.anilist_client_id,
                "client_secret": self.settings.anilist_client_secret,
                "redirect_uri": PIN_URL,
                "code": code,
            },
            token=None,
            priority=INTERACTIVE,
        )
        token = answer.get("access_token")
        if not isinstance(token, str) or not token.isascii() or not token.isprintable():
            raise AniListError("AniList sent an unexpected answer")
        seconds = answer.get("expires_in")
        lifetime = TOKEN_LIFETIME
        if isinstance(seconds, int) and 0 < seconds < lifetime.total_seconds():
            lifetime = timedelta(seconds=seconds)
        viewer = (
            await self._graphql(token, "{ Viewer { id name } }", {}, INTERACTIVE)
        ).get("Viewer")
        if not isinstance(viewer, dict) or not isinstance(viewer.get("id"), int):
            raise AniListError("AniList sent an unexpected answer")
        await run_in_threadpool(
            self._save, user_id, token, viewer, datetime.now(UTC) + lifetime
        )

    def _save(
        self, user_id: int, token: str, viewer: dict[str, Any], expires: datetime
    ) -> None:
        with self._changes:
            key = secrets.token_urlsafe(18)
            before = account_of(self.database, user_id)
            self.tokens.add(key, token)
            try:
                self._save_account(user_id, key, before, viewer, expires)
            except sqlite3.IntegrityError:
                # The user was deleted while AniList was asked.
                raise AniListError("This account no longer exists") from None
            finally:
                self._prune()

    def _save_account(
        self,
        user_id: int,
        key: str,
        before: Account | None,
        viewer: dict[str, Any],
        expires: datetime,
    ) -> None:
        with self.database.connect() as connection:
            if before is not None and before.anilist_id != viewer["id"]:
                # Another list: ask again, with its own preview.
                connection.execute(
                    "DELETE FROM anilist_account WHERE user_id=?", (user_id,)
                )
            connection.execute(
                """
                INSERT INTO anilist_account
                    (user_id, token_key, anilist_id, name, expires_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET
                    token_key=excluded.token_key, name=excluded.name,
                    expires_at=excluded.expires_at, rejected=0
                """,
                (
                    user_id,
                    key,
                    viewer["id"],
                    str(viewer.get("name") or "")[:100],
                    expires.isoformat(),
                ),
            )

    def disconnect(self, user_id: int) -> None:
        with self._changes:
            with self.database.connect() as connection:
                connection.execute(
                    "DELETE FROM anilist_account WHERE user_id=?", (user_id,)
                )
            self._prune()

    def forget_removed(self) -> None:
        """Delete the tokens of users who are gone."""

        with self._changes:
            self._prune()

    def _prune(self) -> None:
        def keys() -> list[str]:
            with self.database.connect() as connection:
                rows = connection.execute("SELECT token_key FROM anilist_account")
                return [row["token_key"] for row in rows]

        self.tokens.keep(keys)

    def _token(self, account: Account) -> str:
        token = None if account.stopped else self.tokens.get(account.token_key)
        if token is None:
            self._reject(account)
            raise TokenRejected("Connect to AniList again")
        return token

    def _reject(self, account: Account) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE anilist_account SET rejected=1 WHERE user_id=? AND token_key=?",
                (account.user_id, account.token_key),
            )

    def status(self, user_id: int) -> dict[str, Any]:
        account = account_of(self.database, user_id)
        answer: dict[str, Any] = {
            "available": self.configured,
            "authorize_url": self.authorize_url() if self.configured else None,
            "connected": account is not None,
        }
        if account is not None:
            with self.database.connect() as connection:
                [waiting, failed] = connection.execute(
                    "SELECT COUNT(due_at), COUNT(*) - COUNT(due_at) "
                    "FROM anilist_progress WHERE user_id=?",
                    (user_id,),
                ).fetchone()
            answer |= {
                "name": account.name,
                "enabled": account.enabled,
                "stopped": account.stopped,
                "expires_at": account.expires_at,
                "last_sent_at": account.last_sent_at,
                "waiting": waiting,
                "failed": failed,
            }
        return answer

    # -- What was read ---------------------------------------------------------

    def finished(self, user_id: int, release_id: str) -> None:
        """The user reached the last page of a book. Only the database is used."""

        if reader_state(self.database, user_id) is None:
            return
        with self.database.connect() as connection:
            release = connection.execute(
                "SELECT * FROM chapter_release WHERE id=? AND downloaded=1",
                (release_id,),
            ).fetchone()
            if release is None:
                raise KeyError(release_id)
            unit = reading_unit(
                dict(release), self._labels(connection, release["manga_id"])
            )
        if unit is not None:
            self._queue(user_id, release["manga_id"], dict([unit]), SEND_DELAY)

    @staticmethod
    def _labels(connection: Any, manga_id: str) -> list[object]:
        rows = connection.execute(
            "SELECT DISTINCT COALESCE(NULLIF(canonical_chapter, ''), chapter) "
            "FROM chapter_release "
            "WHERE manga_id=? AND release_unit<>'volume'",
            (manga_id,),
        )
        return [row[0] for row in rows]

    def _queue(
        self, user_id: int, manga_id: str, target: dict[str, int], delay: float
    ) -> None:
        """Remember the highest number; books finished meanwhile join in."""

        with self.database.connect() as connection:
            connection.execute(
                """
                INSERT INTO anilist_progress (user_id, manga_id, chapters, volumes, due_at)
                SELECT user_id, :manga, :chapters, :volumes, :due
                FROM anilist_account WHERE user_id=:user AND enabled=1
                ON CONFLICT(user_id, manga_id) DO UPDATE SET
                    chapters=NULLIF(MAX(COALESCE(chapters, 0),
                                        COALESCE(excluded.chapters, 0)), 0),
                    volumes=NULLIF(MAX(COALESCE(volumes, 0),
                                       COALESCE(excluded.volumes, 0)), 0),
                    due_at=COALESCE(due_at, excluded.due_at),
                    attempts=CASE WHEN due_at IS NULL THEN 0 ELSE attempts END
                """,
                {
                    "user": user_id,
                    "manga": manga_id,
                    "chapters": target.get("chapters"),
                    "volumes": target.get("volumes"),
                    "due": time.time() + delay,
                },
            )

    def bookmarked(self, user: Principal) -> dict[str, dict[str, Any]]:
        """The first sync: the books before each bookmark count as read, and
        the bookmarked one if the bookmark is on its last page."""

        from tankarr.native_reader import _readable_releases

        visible = visible_series(self.database, user)
        targets: dict[str, dict[str, Any]] = {}
        for mark in self.database.list_reader_bookmarks(user_id=user.user_id):
            manga_id = str(mark["manga_id"])
            if visible is not None and manga_id not in visible:
                continue
            read: list[dict[str, Any]] = []
            for release in _readable_releases(self.database, manga_id):
                if release["id"] == mark["chapter_id"]:
                    pages = release.get("pages") or 0
                    if pages and mark["page_index"] >= pages - 1:
                        read.append(release)
                    break
                read.append(release)
            else:
                continue  # The bookmarked book is not in the reading order.
            with self.database.connect() as connection:
                labels = self._labels(connection, manga_id)
            target: dict[str, Any] = {}
            for release in read:
                if (unit := reading_unit(release, labels)) is not None:
                    target[unit[0]] = max(unit[1], target.get(unit[0], 0))
            if target:
                targets[manga_id] = {"title": mark["manga_title"], **target}
        return targets

    async def preview(self, user: Principal) -> dict[str, Any]:
        """What starting the sync would change now. Nothing is sent."""

        account = await run_in_threadpool(account_of, self.database, user.user_id)
        if account is None:
            raise AniListError("Connect to AniList first")
        token = await run_in_threadpool(self._token, account)
        targets = await run_in_threadpool(self.bookmarked, user)
        ids = await run_in_threadpool(anilist_ids, self.database, targets)
        try:
            entries = await self._entries(token, ids.values(), INTERACTIVE)
        except TokenRejected:
            await run_in_threadpool(self._reject, account)
            raise
        changes, unchanged = [], []
        for manga_id, target in targets.items():
            row = {"manga_id": manga_id, "title": target["title"]}
            media = entries.get(ids.get(manga_id, 0))
            outcome, raised = compare(media, target)
            if manga_id not in ids:
                outcome = "no_id"
            for unit, field in (
                ("chapters", "progress"),
                ("volumes", "progressVolumes"),
            ):
                if unit in raised:
                    before = media["mediaListEntry"].get(field) or 0
                    changes.append(
                        {**row, "unit": unit, "before": before, "after": raised[unit]}
                    )
            if not raised:
                unchanged.append({**row, "reason": outcome})
        return {"changes": changes, "unchanged": unchanged}

    def start(self, user: Principal) -> None:
        account = account_of(self.database, user.user_id)
        if account is None:
            raise AniListError("Connect to AniList first")
        self._token(account)
        if account.enabled:
            return
        targets = self.bookmarked(user)
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE anilist_account SET enabled=1 WHERE user_id=?", (user.user_id,)
            )
        for manga_id, target in targets.items():
            self._queue(user.user_id, manga_id, target, 0)

    def stop(self, user_id: int) -> None:
        """Off, with nothing left to send: the next start has its own preview."""

        with self.database.connect() as connection:
            connection.execute(
                "UPDATE anilist_account SET enabled=0 WHERE user_id=?", (user_id,)
            )
            connection.execute(
                "DELETE FROM anilist_progress WHERE user_id=?", (user_id,)
            )

    # -- Sending ---------------------------------------------------------------

    async def run(self) -> None:
        while True:
            try:
                await run_in_threadpool(self.forget_removed)
                await self.send_due()
            except Exception as exc:  # noqa: BLE001 - the next pass tries again
                # Not the traceback: it could show a request.
                logger.warning("AniList progress failed (%s)", type(exc).__name__)
            await asyncio.sleep(60)

    async def send_due(self) -> None:
        if not self.configured:
            return
        for user_id in await run_in_threadpool(self._users_due):
            if time.monotonic() < self._paused_until:
                return
            await self._send_user(user_id)

    def _users_due(self) -> list[int]:
        with self.database.connect() as connection:
            rows = connection.execute(
                """
                SELECT DISTINCT account.user_id FROM anilist_account AS account
                JOIN anilist_progress AS progress USING (user_id)
                JOIN user_account AS user ON user.id=account.user_id
                WHERE account.enabled=1 AND account.rejected=0 AND user.disabled=0
                  AND (user.kind<>'oidc' OR user.last_login_at>=?)
                  AND progress.due_at<=?
                """,
                (confirmed_since(), time.time()),
            ).fetchall()
        return [row["user_id"] for row in rows]

    def _due(self, user_id: int) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT * FROM anilist_progress WHERE user_id=? AND due_at<=? "
                "ORDER BY due_at LIMIT ?",
                (user_id, time.time(), BATCH),
            ).fetchall()
        return [dict(row) for row in rows]

    async def _send_user(self, user_id: int) -> None:
        account = await run_in_threadpool(account_of, self.database, user_id)
        if account is None or not account.enabled:
            return
        waiting = await run_in_threadpool(self._due, user_id)
        try:
            token = await run_in_threadpool(self._token, account)
            ids = await run_in_threadpool(
                anilist_ids, self.database, [row["manga_id"] for row in waiting]
            )
            entries = await self._entries(token, ids.values(), BACKGROUND)
            failures = 0
            for row in waiting:
                media = entries.get(ids.get(row["manga_id"], 0))
                _outcome, raised = compare(media, row)
                if raised:
                    try:
                        # The first answer may be minutes old by now, and the
                        # user may have changed the entry on AniList.
                        media_id = media["id"]
                        media = (
                            await self._entries(token, [media_id], BACKGROUND)
                        ).get(media_id)
                        _outcome, raised = compare(media, row)
                        if raised:
                            if not await run_in_threadpool(self._still_on, account):
                                return
                            await self._raise(token, media["mediaListEntry"], raised)
                    except TokenRejected:
                        raise
                    except AniListError as exc:
                        # One title may be refused for ever: go on with the
                        # others, but not when AniList itself is in trouble.
                        logger.warning("AniList progress of user %d: %s", user_id, exc)
                        await run_in_threadpool(self._retry, [row])
                        failures += 1
                        if failures == 3 or isinstance(exc, RateLimited):
                            return
                        continue
                await run_in_threadpool(self._done, account, row, sent=bool(raised))
        except TokenRejected:
            await run_in_threadpool(self._reject, account)
            logger.warning(
                "AniList progress of user %d stopped: sign-in expired", user_id
            )
        except AniListError as exc:
            logger.warning("AniList progress of user %d: %s", user_id, exc)
            await run_in_threadpool(self._retry, waiting)

    def _still_on(self, account: Account) -> bool:
        """Not turned off, disconnected or connected anew since the pass began."""

        now = account_of(self.database, account.user_id)
        return now is not None and now.enabled and now.token_key == account.token_key

    async def _raise(
        self, token: str, entry: dict[str, Any], raised: dict[str, int]
    ) -> None:
        # By the entry's own ID, so that an entry deleted meanwhile is not
        # created again. A unit that is not raised is not mentioned.
        variables: dict[str, Any] = {"id": entry["id"], "status": entry["status"]}
        if "chapters" in raised:
            variables["progress"] = raised["chapters"]
        if "volumes" in raised:
            variables["progressVolumes"] = raised["volumes"]
        await self._graphql(token, SAVE_MUTATION, variables, BACKGROUND)

    def _done(self, account: Account, row: dict[str, Any], *, sent: bool) -> None:
        with self.database.connect() as connection:
            # A book finished while this was sent has raised the row; keep it.
            connection.execute(
                "DELETE FROM anilist_progress WHERE user_id=:user_id "
                "AND manga_id=:manga_id AND chapters IS :chapters "
                "AND volumes IS :volumes",
                row,
            )
            if sent:
                connection.execute(
                    "UPDATE anilist_account SET last_sent_at=? "
                    "WHERE user_id=? AND token_key=?",
                    (
                        datetime.now(UTC).isoformat(),
                        account.user_id,
                        account.token_key,
                    ),
                )

    def _retry(self, rows: list[dict[str, Any]]) -> None:
        """Later each time; after the last attempt only a newly finished book
        of the series tries again."""

        with self.database.connect() as connection:
            for row in rows:
                attempts = row["attempts"] + 1
                delay = min(RETRY_BASE * 2 ** (attempts - 1), RETRY_CAP)
                due = None if attempts >= MAX_ATTEMPTS else time.time() + delay
                connection.execute(
                    "UPDATE anilist_progress SET attempts=?, due_at=? "
                    "WHERE user_id=? AND manga_id=?",
                    (attempts, due, row["user_id"], row["manga_id"]),
                )


class Connection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str


class Switch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool


def register_anilist_progress_routes(
    app: FastAPI,
    settings: Settings,
    database: Database,
    users: UserStore,
    sources: list[Any],
) -> AniListProgress:
    progress = AniListProgress(
        settings,
        database,
        users,
        next(source for source in sources if source.name == "anilist"),
    )
    users.on_delete.append(progress.forget_removed)
    # AniList sets one pace for the whole installation, and these requests go
    # ahead of the catalogue's: one at a time for each user.
    asking: set[int] = set()
    wrong_codes = LoginThrottle()

    @contextmanager
    def one_at_a_time(user: Principal) -> Iterator[None]:
        if user.user_id in asking:
            raise HTTPException(429, "Wait for the answer to the last request")
        asking.add(user.user_id)
        try:
            yield
        finally:
            asking.discard(user.user_id)

    def require_configured() -> None:
        if not progress.configured:
            raise HTTPException(404, "AniList progress is not set up")

    @app.get("/api/anilist-progress")
    def anilist_status(user: CurrentUser):
        return progress.status(user.user_id)

    @app.post("/api/anilist-progress/connection")
    async def anilist_connect(request: Connection, user: CurrentUser):
        require_configured()
        code = request.code.strip()
        if not 0 < len(code) <= 4096:
            raise HTTPException(400, "Paste the code AniList shows")
        wait = wrong_codes.retry_after(str(user.user_id))
        if wait > 0:
            raise HTTPException(
                429,
                "Too many codes did not work; try again in a minute",
                headers={"Retry-After": str(int(wait) + 1)},
            )
        try:
            with one_at_a_time(user):
                await progress.connect(user.user_id, code)
        except RateLimited as exc:
            raise HTTPException(503, str(exc)) from None
        except AniListError as exc:
            wrong_codes.failed(str(user.user_id))
            logger.info("Connecting user %d to AniList failed: %s", user.user_id, exc)
            raise HTTPException(
                502, f"{exc}. A code works once: get a new one and try again."
            ) from None
        return await run_in_threadpool(progress.status, user.user_id)

    @app.delete("/api/anilist-progress/connection")
    def anilist_disconnect(user: CurrentUser):
        progress.disconnect(user.user_id)
        return progress.status(user.user_id)

    @app.post("/api/anilist-progress/preview")
    async def anilist_preview(user: CurrentUser):
        require_configured()
        try:
            with one_at_a_time(user):
                return await progress.preview(user)
        except TokenRejected as exc:
            raise HTTPException(409, str(exc)) from None
        except AniListError as exc:
            raise HTTPException(503, str(exc)) from None

    @app.put("/api/anilist-progress")
    def anilist_switch(request: Switch, user: CurrentUser):
        if not request.enabled:
            progress.stop(user.user_id)
            return progress.status(user.user_id)
        require_configured()
        try:
            progress.start(user)
        except AniListError as exc:
            raise HTTPException(409, str(exc)) from None
        return progress.status(user.user_id)

    @app.put("/api/reader/books/{release_id}/finished", status_code=204)
    def book_finished(release_id: str, user: CurrentUser):
        try:
            progress.finished(user.user_id, release_id)
        except KeyError as exc:
            raise HTTPException(404, "Book not found") from exc

    return progress
