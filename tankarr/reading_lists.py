"""A user's own AniList list: what they plan to read becomes requests.

The same reader as the administrator's import list (``import_lists.py``), with
two differences: only planned titles count, and each one goes through
``Requests.create``. The content limit, the user's limit and automatic
approval therefore hold as if they had asked by hand. A title that does not
fit in the limit now waits for a later run. Nothing is read before a user
names a list, and only a public list can be read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from tankarr.access import CurrentUser
from tankarr.import_lists import (
    AniListImportList,
    ImportListError,
    ImportListPause,
    ImportListSkip,
    ImportListTooLarge,
)
from tankarr.requests import (
    RequestError,
    RequestLimit,
    Requests,
    RequestTooLarge,
    TitleHidden,
    Wish,
)

if TYPE_CHECKING:
    from tankarr.config import Settings
    from tankarr.database import Database
    from tankarr.users import UserStore

logger = logging.getLogger(__name__)

READING_LIST_TABLE = """
CREATE TABLE IF NOT EXISTS user_reading_list (
    user_id INTEGER PRIMARY KEY REFERENCES user_account(id) ON DELETE CASCADE,
    username TEXT NOT NULL,
    last_run_at TEXT,
    error TEXT,
    requested INTEGER NOT NULL DEFAULT 0,
    waiting INTEGER NOT NULL DEFAULT 0
);
-- What was done with each entry belongs to the user as well.
CREATE TRIGGER IF NOT EXISTS forget_reading_list
AFTER DELETE ON user_account BEGIN
    DELETE FROM import_list_item WHERE account='user:' || OLD.id;
END;
"""

POLL_SECONDS = 60.0
#: One long list must not keep the others waiting.
ENTRIES_PER_RUN = 200
#: With automatic approval, so many a run; an administrator answers the rest.
AUTOMATIC_PER_RUN = 20
#: Linking a list again reads it at once, but not after a run that asked for
#: something: each run may bring many series.
MIN_PAUSE_SECONDS = 3600.0


class ReadingLists:
    def __init__(
        self,
        settings: Settings,
        database: Database,
        users: UserStore,
        requests: Requests,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        lookup_interval_seconds: float = 0.5,
    ) -> None:
        self.settings = settings
        self.database = database
        self.users = users
        self.requests = requests
        self.transport = transport
        self.lookup_interval_seconds = lookup_interval_seconds
        # Also after unlinking. A restart forgets it, which no user can cause.
        self._asked_at: dict[int, float] = {}

    def get(self, user_id: int) -> dict[str, Any] | None:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT username, last_run_at, error, requested, waiting "
                "FROM user_reading_list WHERE user_id=?",
                (user_id,),
            ).fetchone()
        return dict(row) if row else None

    def link(self, user_id: int, username: str) -> None:
        """Read this list soon, also when it is linked already. What
        was asked for once is not asked for again, whatever the list."""

        with self.database.connect() as connection:
            connection.execute(
                "INSERT INTO user_reading_list (user_id, username) VALUES (?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET username=excluded.username, "
                "last_run_at=NULL, error=NULL",
                (user_id, username),
            )

    def unlink(self, user_id: int) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "DELETE FROM user_reading_list WHERE user_id=?", (user_id,)
            )

    async def run(self, ready: Callable[[], bool]) -> None:
        """``ready``: whether the library may be changed yet."""

        while True:
            await asyncio.sleep(POLL_SECONDS)
            if not ready():
                continue
            for user_id in await asyncio.to_thread(self._due):
                try:
                    await self.sync(user_id)
                except Exception:  # noqa: BLE001 - the next interval repeats it
                    logger.warning("A reading list was not read", exc_info=True)

    def _due(self) -> list[int]:
        interval = timedelta(hours=self.settings.import_list_interval_hours)
        pause = time.monotonic() - MIN_PAUSE_SECONDS
        with self.database.connect() as connection:
            return [
                row["user_id"]
                for row in connection.execute(
                    "SELECT user_id FROM user_reading_list "
                    "WHERE last_run_at IS NULL OR last_run_at<=? ORDER BY last_run_at",
                    ((datetime.now(UTC) - interval).isoformat(),),
                )
                if self._asked_at.get(row["user_id"], pause) <= pause
            ]

    async def sync(self, user_id: int) -> None:
        linked = await asyncio.to_thread(self.get, user_id)
        user = self.users.get(user_id)
        if linked is None or user is None or not user.active:
            return
        asked = 0

        async def request(catalogue_id: str, language: str, _mode: str) -> str:
            nonlocal asked
            # A long run must notice a new limit, a block or a deletion.
            current = self.users.get(user_id)
            if current is None or not current.active:
                raise ImportListPause
            # Unlinked, or linked to another list, while this run was going:
            # nothing more is asked for in the name of the old list.
            still = await asyncio.to_thread(self.get, user_id)
            if still is None or still["username"] != linked["username"]:
                raise ImportListPause
            try:
                await self.requests.create(
                    current.principal(),
                    f"mb:{catalogue_id}",
                    Wish(language=language),
                    announce=False,
                    trusted=asked < AUTOMATIC_PER_RUN,
                )
            except RequestTooLarge as exc:
                # Larger than what the limit has left: the smaller titles
                # after it are asked for, not held back behind it.
                raise ImportListTooLarge from exc
            except RequestLimit as exc:
                raise ImportListPause from exc
            except (TitleHidden, RequestError) as exc:
                raise ImportListSkip("Not requested") from exc
            except HTTPException as exc:
                if exc.status_code < 500:
                    raise ImportListSkip("Not requested") from exc
                raise
            asked += 1
            self._asked_at[user_id] = time.monotonic()
            return ""

        reader = AniListImportList(
            self.settings.model_copy(
                update={
                    "import_list_anilist_username": linked["username"],
                    "import_list_anilist_statuses": "PLANNING",
                }
            ),
            self.database,
            add_work=request,
            transport=self.transport,
            lookup_interval_seconds=self.lookup_interval_seconds,
            ledger=f"user:{user_id}",
            lookup_limit=ENTRIES_PER_RUN,
        )
        requested = waiting = 0
        error = None
        try:
            result = await reader.sync()
            requested, waiting = result["added"], result.get("waiting", 0)
            waiting += len(result["errors"])
        except ImportListError as exc:
            error = str(exc)[:300]
        except Exception as exc:  # noqa: BLE001 - only its kind is for the user
            logger.warning("Reading list of user %s failed", user_id, exc_info=True)
            error = f"The list could not be read ({type(exc).__name__})"
        await asyncio.to_thread(
            self._finish, user_id, linked["username"], error, requested, waiting
        )
        notices = self.requests.store.notices
        if requested and notices is not None:
            name = user.username or self.settings.auth_username or "Administrator"
            await asyncio.to_thread(notices.reading_list, user_id, name, requested)

    def _finish(
        self,
        user_id: int,
        username: str,
        error: str | None,
        requested: int,
        waiting: int,
    ) -> None:
        with self.database.connect() as connection:
            # Not when another list was linked meanwhile: that one is due.
            connection.execute(
                "UPDATE user_reading_list SET last_run_at=?, error=?, "
                "requested=requested+?, waiting=? WHERE user_id=? AND username=?",
                (
                    datetime.now(UTC).isoformat(),
                    error,
                    requested,
                    waiting,
                    user_id,
                    username,
                ),
            )


class LinkedList(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(pattern=r"^[A-Za-z0-9_-]{2,50}$")


def register_reading_list_routes(app: FastAPI, lists: ReadingLists) -> None:
    @app.get("/api/reading-list")
    def reading_list(user: CurrentUser):
        return {"list": lists.get(user.user_id)}

    @app.put("/api/reading-list")
    def link_reading_list(body: LinkedList, user: CurrentUser):
        lists.link(user.user_id, body.username)
        return {"list": lists.get(user.user_id)}

    @app.delete("/api/reading-list", status_code=204)
    def unlink_reading_list(user: CurrentUser):
        lists.unlink(user.user_id)
