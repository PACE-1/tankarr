"""Requests: what a user asks for, and what became of it.

One row per user and title. The administrator's queue groups the rows of a
title, so two people who ask for the same work are answered together and end in
one series. A title is always known by its MangaBaka id, or as a comic by its
Comic Vine id (``cv:<id>``), never by its name.

``state`` stores what people decided: ``pending``, ``approved``, ``declined``
or ``failed`` (an approval that could not be carried out; it stays open). What
a user sees on top of that follows the files: ``progress`` is written by
``Requests.sync`` from the library's own counts. An approved request whose
series is gone reads as failed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from fastapi import HTTPException

from tankarr.access import Principal
from tankarr.catalogue import catalogue_card, parse_catalogue_id, parse_comic_id
from tankarr.comic_runs import ComicRuns, request_facts
from tankarr.content_limit import series_visible, title_allowed
from tankarr.languages import SUPPORTED_LANGUAGES
from tankarr.monitoring import FUTURE_MONITOR_MODES
from tankarr.request_rules import QuotaReached, RequestRules, wish_size

if TYPE_CHECKING:
    from tankarr.catalogue_add import CatalogueAdds
    from tankarr.database import Database
    from tankarr.request_notices import RequestNotices

logger = logging.getLogger(__name__)

Scope = Literal["all", "volumes", "future"]
#: How many titles one user can have waiting; more is no use to anybody.
MAX_OPEN = 100
#: How many requests for one title a user can have that the library covers.
MAX_COVERED = 10
#: How soon a request shows that its files arrived.
SYNC_SECONDS = 30.0

REQUEST_TABLES = """
CREATE TABLE IF NOT EXISTS title_request (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',
    scope TEXT NOT NULL,
    volumes TEXT NOT NULL DEFAULT '[]',
    language TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    -- The catalogue's title, cover, rating and counts when it was requested.
    work TEXT NOT NULL,
    -- The series that answers it. On an open request: the series it extends.
    manga_id TEXT REFERENCES manga(id) ON DELETE SET NULL,
    progress TEXT NOT NULL DEFAULT 'none',
    -- The volumes it counts for in the user's limit; 0 when nothing had to be
    -- fetched for it.
    size INTEGER NOT NULL DEFAULT 0,
    -- Approved without asking an administrator.
    automatic INTEGER NOT NULL DEFAULT 0,
    -- The best progress the user heard of: 1 part, 2 complete.
    told INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    decided_at TEXT,
    decided_by INTEGER REFERENCES user_account(id) ON DELETE SET NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_title_request_open
    ON title_request(user_id, external_id) WHERE state IN ('pending', 'failed');
CREATE INDEX IF NOT EXISTS idx_title_request_title ON title_request(external_id);
CREATE INDEX IF NOT EXISTS idx_title_request_series ON title_request(manga_id);
"""

#: Columns the first version of the table did not have.
REQUEST_COLUMNS = ("size", "automatic", "told")
_PROGRESS = ("none", "part", "complete")

_WORK_FIELDS = (
    "title",
    "native_title",
    "cover_url",
    "authors",
    "work_type",
    "year",
    "status",
    "volume_count",
    "chapter_count",
)


class RequestError(ValueError):
    """The request cannot be made or answered; the message is for the user."""


class RequestLimit(RequestError):
    """Not now: the user's limit, or too many requests that wait."""


class RequestTooLarge(RequestLimit):
    """The limit has room, only not for a title this large."""


class AlreadyDecided(RequestError):
    """Another administrator answered first, or the request was withdrawn."""

    def __init__(self) -> None:
        super().__init__("These requests were already answered")


class TitleHidden(LookupError):
    """No such title, or none that this user may ask for: one answer for both."""


@dataclass(frozen=True, slots=True)
class Wish:
    """What somebody wants of a title."""

    scope: Scope = "all"
    volumes: tuple[int, ...] = ()
    language: str = "en"
    note: str = ""


@dataclass(frozen=True, slots=True)
class Decision:
    """How an administrator carries an approval out. ``None`` follows what was
    asked for."""

    language: str | None = None
    monitor_mode: str | None = None
    volumes: tuple[int, ...] | None = None
    series_unit: str = "automatic"
    quality_profile_id: int | None = None
    library_root: str | None = None


@dataclass(slots=True)
class LibraryState:
    """How much of each series is on disk: ``none``, ``part`` or ``complete``."""

    payload: bytes | None = None
    series: dict[str, str] = field(default_factory=dict)


def series_progress(card: Mapping[str, Any]) -> str:
    """The same reading of the counts as the library page's own badge."""

    counts = card.get("library_count") or {}
    if not card.get("downloaded_count") and not counts.get("downloaded_count"):
        return "none"
    if card.get("library_status_override") == "up_to_date":
        return "complete"
    short = counts.get("missing_count") or counts.get("short_of_books")
    return "part" if short or not counts.get("total_count") else "complete"


def asked_for(requests: Iterable[Mapping[str, Any]]) -> tuple[str, tuple[int, ...]]:
    """Monitor mode and single volumes that give every requester their wish."""

    requests = list(requests)
    scopes = {request["scope"] for request in requests}
    if "all" in scopes:
        return "all", ()
    volumes = {volume for request in requests for volume in request["volumes"]}
    return "future" if "future" in scopes else "none", tuple(sorted(volumes))


def _repeats(wish: Wish, earlier: Iterable[Mapping[str, Any]]) -> bool:
    """Whether approved requests for the title already ask for all of this."""

    earlier = [row for row in earlier if row["language"] == wish.language]
    scopes = {row["scope"] for row in earlier}
    if "all" in scopes:
        return True
    if wish.scope != "volumes":
        return wish.scope in scopes
    return set(wish.volumes) <= {volume for row in earlier for volume in row["volumes"]}


def _joined_mode(current: str, wanted: str) -> str:
    """The mode of a series that has to serve one more wish."""

    if wanted == "none" or current == wanted or current == "all":
        return current
    if wanted == "all" or current == "existing":
        return "all"
    return "future"


class RequestStore:
    """The ``title_request`` table. Every write is one transaction, and joins
    the transaction of ``Database.write_snapshot`` when one is open."""

    def __init__(self, database: Database) -> None:
        self.database = database
        self.rules = RequestRules(database)
        #: Set by the application; without it nobody is told.
        self.notices: RequestNotices | None = None

    def rows(self, where: str, values: Iterable[Any] = ()) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            return [
                _decode(row)
                for row in connection.execute(
                    "SELECT request.*, account.username, account.kind AS user_kind, "
                    "account.content_limit, account.disabled AS user_disabled, "
                    "(SELECT COALESCE(NULLIF(trim(title_override), ''), "
                    "NULLIF(trim(metadata_title), ''), title) FROM manga "
                    "WHERE id=request.manga_id) AS series_title "
                    "FROM title_request AS request "
                    "JOIN user_account AS account ON account.id=request.user_id "
                    f"WHERE {where}",
                    tuple(values),
                )
            ]

    def open(self, external_id: str | None = None) -> list[dict[str, Any]]:
        where = "request.state IN ('pending', 'failed')"
        if external_id is None:
            return self.rows(f"{where} ORDER BY request.id")
        return self.rows(
            f"{where} AND request.external_id=? ORDER BY request.id", (external_id,)
        )

    def create(
        self,
        user: Principal,
        external_id: str,
        wish: Wish,
        work: Mapping[str, Any],
        *,
        manga_id: str | None,
        covered: bool,
        progress: str,
        announce: bool = True,
        trusted: bool = True,
    ) -> int:
        """Store a request. ``covered``: the library already looks for all of
        it, so there is nothing to approve or to count. ``progress``: what of
        it is there already. ``trusted``: whether the user's right to approve
        automatically applies."""

        from tankarr.database import utc_now

        now = utc_now()
        user_id = user.user_id
        size = 0 if covered else wish_size(wish.scope, wish.volumes, work)
        with self.database.write_snapshot(), self.database.connect() as connection:
            waiting, again = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(external_id=?), 0) FROM title_request "
                "WHERE user_id=? AND state IN ('pending', 'failed')",
                (external_id, user_id),
            ).fetchone()
            if again:
                raise RequestError("You already requested this title")
            if waiting >= MAX_OPEN:
                raise RequestLimit("Too many of your requests are still waiting")
            if covered:
                # It needs no approval and counts for no limit, so nothing else
                # stops somebody from asking for it again and again.
                earlier = self.rows(
                    "request.user_id=? AND request.external_id=? "
                    "AND request.manga_id=? AND request.state='approved'",
                    (user_id, external_id, manga_id),
                )
                if len(earlier) >= MAX_COVERED or _repeats(wish, earlier):
                    raise RequestError("You already requested this title")
            automatic = False
            if not covered and not user.is_admin:
                try:
                    self.rules.check(user_id, size)
                except QuotaReached as exc:
                    if exc.left > 0:
                        raise RequestTooLarge(str(exc)) from exc
                    raise RequestLimit(str(exc)) from exc
                automatic = trusted and self.rules.get(user_id).auto_approve
            try:
                cursor = connection.execute(
                    "INSERT INTO title_request (user_id, external_id, state, scope, "
                    "volumes, language, note, work, manga_id, progress, size, "
                    "automatic, told, created_at, decided_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        user_id,
                        external_id,
                        "approved" if covered else "pending",
                        wish.scope,
                        json.dumps(wish.volumes),
                        wish.language,
                        wish.note,
                        json.dumps(dict(work), ensure_ascii=False),
                        manga_id,
                        progress,
                        size,
                        automatic,
                        _PROGRESS.index(progress),
                        now,
                        now if covered else None,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                # The account or the series was deleted a moment ago.
                raise RequestError("The request could not be saved") from exc
            request_id = int(cursor.lastrowid or 0)
            if announce and not covered:
                self._tell_administrators(request_id)
            return request_id

    def _tell_administrators(self, request_id: int) -> None:
        if self.notices is not None:
            for row in self.rows("request.id=?", (request_id,)):
                self.notices.administrators(row)

    def fail(self, request_id: int) -> None:
        """An automatic approval did not work: an administrator decides."""

        with self.database.write_snapshot(), self.database.connect() as connection:
            if connection.execute(
                "UPDATE title_request SET state='failed', automatic=0 "
                "WHERE id=? AND state='pending' AND automatic=1",
                (request_id,),
            ).rowcount:
                self._tell_administrators(request_id)

    def withdraw(self, user_id: int, request_id: int) -> bool:
        with self.database.connect() as connection:
            return (
                connection.execute(
                    "DELETE FROM title_request WHERE id=? AND user_id=? "
                    "AND state IN ('pending', 'failed')",
                    (request_id, user_id),
                ).rowcount
                == 1
            )

    def settle(
        self,
        manga_id: str,
        *external_ids: str,
        request_ids: Iterable[int] | None = None,
        decided_by: int | None = None,
    ) -> list[int]:
        """Approve the open requests for a title: the given ones, or all.

        The others now ask for more of an existing series and stay open.
        Raises ``AlreadyDecided`` when none of the given ones is open any more,
        which undoes the transaction around it.
        """

        waiting = [
            row for external_id in set(external_ids) for row in self.open(external_id)
        ]
        chosen = None if request_ids is None else set(request_ids)
        settled = [
            row["id"] for row in waiting if chosen is None or row["id"] in chosen
        ]
        if chosen is not None and not settled:
            raise AlreadyDecided
        self._decide(settled, "approved", manga_id=manga_id, decided_by=decided_by)
        with self.database.connect() as connection:
            connection.executemany(
                "UPDATE title_request SET manga_id=? WHERE id=?",
                [(manga_id, row["id"]) for row in waiting if row["id"] not in settled],
            )
        return settled

    def decline(
        self, external_id: str, request_ids: Iterable[int], decided_by: int, reason: str
    ) -> list[int]:
        chosen = set(request_ids)
        with self.database.write_snapshot():
            found = [row["id"] for row in self.open(external_id) if row["id"] in chosen]
            if not found:
                raise AlreadyDecided
            self._decide(found, "declined", reason=reason, decided_by=decided_by)
        return found

    def _decide(
        self,
        request_ids: list[int],
        state: str,
        *,
        reason: str = "",
        manga_id: str | None = None,
        decided_by: int | None = None,
    ) -> None:
        from tankarr.database import utc_now

        now = utc_now()
        with self.database.connect() as connection:
            connection.executemany(
                "UPDATE title_request SET state=?, reason=?, decided_by=?, "
                "decided_at=?, manga_id=COALESCE(?, manga_id) WHERE id=?",
                [
                    (state, reason, decided_by, now, manga_id, request_id)
                    for request_id in request_ids
                ],
            )
            if self.notices is not None:
                for request_id in request_ids:
                    for row in self.rows("request.id=?", (request_id,)):
                        self.notices.requester(row, state)

    def set_progress(self, request_id: int, progress: str) -> None:
        """Also tells the user, once when something arrived and once when
        everything did."""

        level = _PROGRESS.index(progress)
        with self.database.write_snapshot(), self.database.connect() as connection:
            for row in self.rows(
                "request.id=? AND request.state='approved'", (request_id,)
            ):
                connection.execute(
                    "UPDATE title_request SET progress=?, told=MAX(told, ?) WHERE id=?",
                    (progress, level, request_id),
                )
                if level > row["told"] and self.notices is not None:
                    self.notices.requester(row, progress)

    def link_added(self, owners: Mapping[str, str]) -> None:
        """Answer requests whose title joined the library some other way, for
        example by linking existing files to the catalogue."""

        for row in self.open():
            manga_id = owners.get(row["external_id"])
            if manga_id is None or row["manga_id"] is not None:
                continue
            try:
                language = self.database.get_manga(
                    manga_id, include_logical_counts=False
                )["preferred_language"]
            except KeyError:
                continue
            if language != row["language"]:
                # In the library in another language: still a question for
                # an administrator, not answered by the series there.
                continue
            try:
                with self.database.write_snapshot():
                    self.settle(manga_id, row["external_id"], request_ids=[row["id"]])
            except (sqlite3.IntegrityError, AlreadyDecided):
                pass  # deleted or answered again just now


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    decoded = dict(row)
    decoded["volumes"] = json.loads(decoded["volumes"])
    decoded["work"] = json.loads(decoded["work"])
    return decoded


def language_label(code: str | None) -> str:
    """ "English" for "en"; the code itself when it is not listed."""

    return dict(SUPPORTED_LANGUAGES).get(str(code or ""), str(code or ""))


def shown_state(row: Mapping[str, Any]) -> str:
    """The one state a request is shown with."""

    if row["state"] != "approved":
        return str(row["state"])
    if row["manga_id"] is None:
        return "failed"
    if row["scope"] == "future":
        # New releases have no end: the series follows them for this user.
        return "following"
    return {"part": "partly_available", "complete": "available"}.get(
        row["progress"], "approved"
    )


class Requests:
    """Make, answer and follow requests."""

    def __init__(
        self,
        database: Database,
        store: RequestStore,
        adds: CatalogueAdds,
        *,
        catalogue_record: Callable[[str], Awaitable[dict[str, Any]]],
        library_payload: Callable[[], Awaitable[bytes]],
        comics: ComicRuns,
    ) -> None:
        self.database = database
        self.store = store
        self.adds = adds
        self.catalogue_record = catalogue_record
        self.library_payload = library_payload
        self.comics = comics
        self._library = LibraryState()
        self._volumes: dict[int, tuple[Any, str]] = {}

    def status(self) -> dict[str, Any]:
        """For the administrator's menu: with one account there is nobody to
        ask, and nothing about requests is shown."""

        with self.database.connect() as connection:
            [used, waiting] = connection.execute(
                "SELECT EXISTS (SELECT 1 FROM user_account WHERE role='requester') "
                "OR EXISTS (SELECT 1 FROM title_request), "
                "(SELECT COUNT(DISTINCT external_id) FROM title_request "
                "WHERE state IN ('pending', 'failed'))"
            ).fetchone()
        return {"used": bool(used), "open": waiting}

    # ------------------------------------------------------------- asking

    async def create(
        self,
        user: Principal,
        title: str,
        wish: Wish,
        *,
        announce: bool = True,
        trusted: bool = True,
        adult: bool = False,
    ) -> int:
        """Ask for a title. The catalogue's own record decides what it is and
        whether this user may have it; nothing about it is taken from them.
        ``adult``: they asked for comics that are marked as adult."""

        comic = parse_comic_id(title) is not None
        requested = str(title).strip() if comic else parse_catalogue_id(title)
        # Refused before the catalogue is asked: a limit leaves no comics.
        if requested is None or (
            comic and not title_allowed(user.content_limit, requested, None)
        ):
            raise TitleHidden(title)
        if comic:
            record = await self.comics.record(requested, user)
            external_id = requested
        else:
            record = await self.catalogue_record(requested)
            external_id = str(record["external_id"])
        rating = record.get("content_rating")
        manga_id = await self._owner(external_id, record)
        # A run that is marked as adult is only there for who asks for such.
        unasked = comic and rating and manga_id is None and not user.is_admin
        if (
            (unasked and not adult)
            or not title_allowed(user.content_limit, external_id, rating)
            or manga_id is not None
            and not await asyncio.to_thread(
                series_visible, self.database, user, manga_id
            )
        ):
            raise TitleHidden(title)
        if comic and wish.scope != "all":
            raise RequestError("A comic can only be requested as a whole run")
        if comic and not record["chapter_count"]:
            raise RequestError("Comic Vine lists no issues of this run yet")
        covered = False
        progress = "none"
        if manga_id is not None and await asyncio.to_thread(
            self.language_of, manga_id
        ) not in {None, wish.language}:
            # The library has the title in another language: none of it is
            # what this user asked for, and only an administrator can say
            # whether the series changes language.
            manga_id = None
        if manga_id is not None:
            if wish.scope != "future":
                progress = await self._progress(
                    {"id": 0, "manga_id": manga_id, "decided_at": "", **_wish_row(wish)}
                )
            if progress == "complete":
                raise RequestError("This title is already in the library")
            covered = await asyncio.to_thread(self._covered, manga_id, wish)
        card = catalogue_card(record)
        work = {
            **{name: card.get(name) for name in _WORK_FIELDS},
            "content_rating": rating,
        }
        if comic:
            work["publisher"] = record["publisher"]
            work["comic"] = request_facts(record)
            if record["collected"]:
                # Each item is a whole book, for the limit as well.
                work["volume_count"] = work.pop("chapter_count")
        request_id = await asyncio.to_thread(
            self.store.create,
            user,
            external_id,
            wish,
            work,
            manga_id=manga_id,
            covered=covered,
            progress=progress,
            announce=announce,
            trusted=trusted,
        )
        await self.approve_automatic(request_id)
        return request_id

    def language_of(self, manga_id: str) -> str | None:
        try:
            return str(
                self.database.get_manga(manga_id, include_logical_counts=False)[
                    "preferred_language"
                ]
            )
        except KeyError:
            return None

    def _covered(self, manga_id: str, wish: Wish) -> bool:
        """Whether the series is already set to bring all of this."""

        try:
            manga = self.database.get_manga(manga_id)
        except KeyError:
            return False
        if manga["preferred_language"] != wish.language:
            return False
        mode = manga["monitor_mode"]
        if wish.scope == "future":
            return mode in FUTURE_MONITOR_MODES
        states = {
            row["volume_key"]: row["state"]
            for row in self.database.list_volume_monitor_overrides(manga_id)
        }
        if wish.scope == "all":
            return mode == "all" and "ignored" not in states.values()
        followed = "monitored" if mode in {"all", "existing"} else "automatic"
        return all(
            states.get(str(volume), followed) == "monitored" for volume in wish.volumes
        )

    # ---------------------------------------------------------- answering

    async def approve(
        self,
        external_id: str,
        request_ids: Iterable[int],
        decision: Decision,
        decided_by: int | None,
    ) -> str:
        """Carry out open requests for one title; the id of its series.

        The requests are settled in the transaction that adds or changes the
        series. Whoever comes second, another administrator or a start after a
        crash, therefore finds either nothing done or nothing left to do.
        """

        chosen = set(request_ids)
        waiting = await asyncio.to_thread(self.store.open, external_id)
        waiting = [row for row in waiting if row["id"] in chosen]
        if not waiting:
            raise AlreadyDecided
        mode, volumes = asked_for(waiting)
        if decision.volumes is not None:
            volumes = decision.volumes
        language = decision.language or waiting[0]["language"]

        def settle(manga_id: str) -> None:
            self.store.settle(
                manga_id, external_id, request_ids=chosen, decided_by=decided_by
            )

        from tankarr.service import AlreadyInLibrary

        comic = waiting[-1]["work"].get("comic")
        if comic and (
            decision.volumes
            or decision.monitor_mode not in {None, "all", "none"}
            or decision.series_unit != "automatic"
        ):
            raise RequestError("A comic is followed as a whole run or not at all")
        manga_id = await self._owner(external_id, comic)
        if manga_id is not None:
            current = await asyncio.to_thread(self.language_of, manga_id)
            if current not in {None, language}:
                raise RequestError(
                    f"The library keeps this title in {language_label(current)}; "
                    f"nothing in {language_label(language)} would be searched. "
                    "Change the series' language first, or decline the request"
                )
        if manga_id is None and comic:
            title, _ = (await asyncio.to_thread(self.comics.library)).place(comic)
            namesake = title != comic["title"]
            if namesake and decided_by is None:
                raise RequestError(
                    "The library has another run of this name and year; "
                    "an administrator decides whether to follow this one"
                )
            try:
                manga = await self.adds.add_comic(
                    comic,
                    title,
                    language,
                    # Release names do not tell two such runs apart.
                    decision.monitor_mode or ("none" if namesake else mode),
                    library_root=decision.library_root,
                    quality_profile_id=decision.quality_profile_id,
                    settle=settle,
                )
                return str(manga["id"])
            except AlreadyInLibrary as exc:
                manga_id = await self._owner(external_id, comic)
                if manga_id is None:
                    # Its title was just given to another run.
                    raise RequestError("The library just changed; try again") from exc
        elif manga_id is None:
            record = await self.catalogue_record(external_id)
            try:
                manga = await self.adds.add(
                    record,
                    language,
                    decision.monitor_mode or mode,
                    series_unit=decision.series_unit,
                    search_now=True,
                    library_root=decision.library_root,
                    quality_profile_id=decision.quality_profile_id,
                    volumes=volumes,
                    settle=settle,
                )
                return str(manga["id"])
            except AlreadyInLibrary as exc:
                # Added meanwhile, or the catalogue merged two of its records.
                manga_id = exc.manga_id
        await asyncio.to_thread(self._extend, manga_id, decision, mode, volumes, settle)
        self.adds.start([manga_id])
        return manga_id

    async def approve_automatic(self, request_id: int | None = None) -> None:
        """Approve what needs no administrator: the given request, or all that
        wait. One the catalogue or the library cannot take now stays pending
        for the next pass."""

        from tankarr.service import RecoveryBlocked

        rows = await asyncio.to_thread(
            self.store.rows,
            "request.automatic=1 AND request.state='pending' AND account.disabled=0 "
            "AND request.id=COALESCE(?, request.id) ORDER BY request.id",
            (request_id,),
        )
        for row in rows:
            if not title_allowed(
                row["content_limit"],
                row["external_id"],
                row["work"].get("content_rating"),
            ):
                # The limit is newer than the request.
                await asyncio.to_thread(self.store.fail, row["id"])
                continue
            try:
                await self.approve(row["external_id"], [row["id"]], Decision(), None)
            except (AlreadyDecided, RecoveryBlocked):
                continue
            except Exception as exc:  # noqa: BLE001 - the request itself is stored
                logger.warning(
                    "Request %s was not approved automatically (%s)",
                    row["id"],
                    type(exc).__name__,
                )
                if isinstance(exc, ValueError) or (
                    isinstance(exc, HTTPException) and exc.status_code < 500
                ):
                    await asyncio.to_thread(self.store.fail, row["id"])

    def owners(self) -> dict[str, str]:
        """Every title in the library, comics too, and its series."""

        return {**self.database.catalogue_identity_owners(), **self.comics.owners()}

    async def _owner(
        self, external_id: str, record: Mapping[str, Any] | None
    ) -> str | None:
        """The series of a title. A comic without a pin is known by its name,
        which ``record`` has."""

        if parse_comic_id(external_id) is None:
            owners = await asyncio.to_thread(self.database.catalogue_identity_owners)
            return owners.get(external_id)
        library = await asyncio.to_thread(self.comics.library)
        return None if record is None else library.place(record)[1]

    def _extend(
        self,
        manga_id: str,
        decision: Decision,
        mode: str,
        volumes: tuple[int, ...],
        settle: Callable[[str], None],
    ) -> None:
        """Let a series in the library also bring what these requests ask."""

        self.adds.service.assert_mutations_allowed(db_only=True)
        try:
            with self.database.write_snapshot():
                current = self.database.get_manga(manga_id)["monitor_mode"]
                mode = decision.monitor_mode or _joined_mode(current, mode)
                if mode != current:
                    self.database.configure_monitor_mode(manga_id, mode)
                if decision.quality_profile_id is not None:
                    self.database.update_manga(
                        manga_id, {"quality_profile_id": decision.quality_profile_id}
                    )
                self.adds.follow(manga_id, volumes)
                self.adds.note_setup(
                    manga_id,
                    monitor_new=mode in {"all", "existing"},
                    search=bool(volumes) or mode in {"all", "existing"},
                )
                settle(manga_id)
        except KeyError as exc:
            raise RequestError("The series was just deleted; try again") from exc

    # ---------------------------------------------------------- following

    async def run(self) -> None:
        while True:
            await asyncio.sleep(SYNC_SECONDS)
            try:
                await self.sync()
            except Exception:  # noqa: BLE001 - the next pass repeats it
                logger.warning("Following the requests failed", exc_info=True)

    async def sync(self) -> None:
        """Bring the requests in line with the library and its files."""

        await self.approve_automatic()
        waiting = await asyncio.to_thread(self.store.open)
        if any(row["manga_id"] is None for row in waiting):
            owners = await asyncio.to_thread(self.owners)
            await asyncio.to_thread(self.store.link_added, owners)
        rows = await asyncio.to_thread(
            self.store.rows,
            "request.state='approved' AND request.manga_id IS NOT NULL",
        )
        for row in rows:
            progress = await self._progress(row)
            if progress != row["progress"]:
                await asyncio.to_thread(self.store.set_progress, row["id"], progress)
        self._volumes = {
            row["id"]: self._volumes[row["id"]]
            for row in rows
            if row["id"] in self._volumes
        }

    async def library_state(self) -> dict[str, str]:
        """Series id to ``none``, ``part`` or ``complete``."""

        payload = await self.library_payload()
        if payload is not self._library.payload:
            cards = await asyncio.to_thread(json.loads, payload)
            self._library = LibraryState(
                payload, {str(card["id"]): series_progress(card) for card in cards}
            )
        return self._library.series

    async def _progress(self, row: Mapping[str, Any]) -> str:
        if await asyncio.to_thread(self.language_of, row["manga_id"]) not in {
            None,
            row["language"],
        }:
            return "none"
        if row["scope"] == "all":
            return (await self.library_state()).get(row["manga_id"], "none")
        return await asyncio.to_thread(self._partial_progress, row)

    def _partial_progress(self, row: Mapping[str, Any]) -> str:
        with self.database.connect() as connection:
            files = tuple(
                connection.execute(
                    "SELECT COUNT(*), MAX(updated_at), "
                    "COALESCE(SUM(library_added_at > ?), 0) "
                    "FROM chapter_release WHERE manga_id=? AND downloaded=1",
                    (row["decided_at"] or "", row["manga_id"]),
                ).fetchone()
            )
        if row["scope"] == "future":
            # Told once when the first new book or chapter arrives; a request
            # for what comes out next is never complete.
            return "part" if self._newer_since(row) else "none"
        if not files[0]:
            return "none"
        known = self._volumes.get(row["id"])
        if known is not None and known[0] == files:
            return known[1]
        from tankarr.series_units import load_series_units

        try:
            books = load_series_units(self.database, row["manga_id"])["books"]
        except KeyError:
            return "none"
        owned = {
            str(book["volume"])
            for book in books
            if book["status"] in {"owned", "covered_by_chapters"}
        }
        found = sum(str(volume) in owned for volume in row["volumes"])
        progress = (
            "complete" if found == len(row["volumes"]) else "part" if found else "none"
        )
        if row["id"]:
            self._volumes[row["id"]] = files, progress
        return progress

    def _newer_since(self, row: Mapping[str, Any]) -> bool:
        """Whether a book or chapter past the newest one owned at the
        approval arrived since; an old volume filled in later is not new."""

        decided = row["decided_at"] or ""
        with self.database.connect() as connection:
            return bool(
                connection.execute(
                    "SELECT EXISTS (SELECT 1 FROM chapter_release AS r "
                    "WHERE r.manga_id=:m AND r.downloaded=1 "
                    "AND r.library_added_at > :d AND ("
                    "(r.release_unit='volume' AND CAST(r.volume AS REAL) > "
                    "COALESCE((SELECT MAX(CAST(volume AS REAL)) FROM chapter_release "
                    "WHERE manga_id=:m AND downloaded=1 AND release_unit='volume' "
                    "AND COALESCE(library_added_at, '') <= :d), 0)) OR "
                    "(r.release_unit<>'volume' AND CAST(r.chapter AS REAL) > "
                    "COALESCE((SELECT MAX(CAST(chapter AS REAL)) FROM chapter_release "
                    "WHERE manga_id=:m AND downloaded=1 AND release_unit<>'volume' "
                    "AND COALESCE(library_added_at, '') <= :d), 0))))",
                    {"m": row["manga_id"], "d": decided},
                ).fetchone()[0]
            )

    async def mark(
        self, user: Principal, titles: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Give each title its one state for this user, in ``title_state``.

        After ``visible_titles``: a series the user may not see is no longer
        on the title by then. Only the user's own requests are looked at. An
        administrator adds titles and needs no state.
        """

        if user.is_admin:
            return titles
        library = (
            await self.library_state()
            if any(title.get("library_manga_id") for title in titles)
            else {}
        )
        waiting = {
            row["external_id"]
            for row in await asyncio.to_thread(
                self.store.rows,
                "request.user_id=? AND request.state IN ('pending', 'failed')",
                (user.user_id,),
            )
        }
        for title in titles:
            manga_id = title.get("library_manga_id")
            if str(title.get("external_id") or "") in waiting:
                state = "pending"
            elif manga_id:
                state = {"part": "partly_available", "complete": "available"}.get(
                    library.get(manga_id, "none"), "approved"
                )
            else:
                state = None
            title["title_state"] = state
        return titles


def _wish_row(wish: Wish) -> dict[str, Any]:
    return {"scope": wish.scope, "volumes": wish.volumes, "language": wish.language}
