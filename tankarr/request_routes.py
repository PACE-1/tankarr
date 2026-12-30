"""``/api/requests``: asking for titles, and the administrator's queue."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool

from tankarr.access import CurrentUser, Principal, Role
from tankarr.catalogue import catalogue_id
from tankarr.config import Settings
from tankarr.content_limit import title_allowed, visible_series
from tankarr.models import MonitorMode
from tankarr.request_rules import Rule
from tankarr.requests import (
    AlreadyDecided,
    Decision,
    RequestError,
    Requests,
    Scope,
    TitleHidden,
    Wish,
    asked_for,
    shown_state,
)
from tankarr.service import RecoveryBlocked
from tankarr.users import UserStore, clean_text

logger = logging.getLogger(__name__)

NOTE_LENGTH = 500
#: What the lists show of requests that were answered.
HISTORY = 200

Volumes = Annotated[
    list[Annotated[int, Field(ge=1, le=9999, strict=True)]], Field(max_length=500)
]
RequestIds = Annotated[
    list[Annotated[int, Field(ge=1, le=2**62)]], Field(min_length=1, max_length=1000)
]


class NewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title_id: str = Field(min_length=1, max_length=32)
    scope: Scope = "all"
    volumes: Volumes = Field(default_factory=list)
    language: str | None = Field(default=None, min_length=2, max_length=16)
    note: str = Field(default="", max_length=NOTE_LENGTH)
    # A comic marked as adult is only found, and only requested, on purpose.
    adult: bool = False

    @model_validator(mode="after")
    def volumes_fit_the_scope(self) -> NewRequest:
        if (self.scope == "volumes") != bool(self.volumes):
            raise ValueError("Name the volumes, or ask for the series")
        return self


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_ids: RequestIds
    language: str | None = Field(default=None, min_length=2, max_length=16)
    # Null follows what was asked for.
    monitor_mode: MonitorMode | None = None
    volumes: Volumes | None = None
    series_unit: Literal["automatic", "chapters", "volumes"] = "automatic"
    quality_profile_id: int | None = Field(default=None, ge=1, le=2**62)
    library_root: str | None = Field(default=None, max_length=32)


class Refusal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_ids: RequestIds
    reason: str = Field(default="", max_length=NOTE_LENGTH)


@dataclass(frozen=True, slots=True)
class OwnRequests:
    """What a user does with their own requests; ``/api/v1`` offers the same."""

    #: ``list(user)`` gives the open requests and the latest answered ones;
    #: ``list(user, None)`` all of them, for a paged list.
    list: Callable[..., list[dict[str, Any]]]
    create: Callable[[NewRequest, Principal], Awaitable[dict[str, Any]]]
    withdraw: Callable[[int, Principal], None]


class RequestRule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Null is no limit; 0 allows no requests.
    quota: int | None = Field(default=None, ge=0, le=100_000, strict=True)
    quota_unit: Literal["titles", "volumes"] = "titles"
    quota_days: int = Field(default=30, ge=1, le=365, strict=True)
    auto_approve: bool = False


def _public(row: Mapping[str, Any]) -> dict[str, Any]:
    """A request as its own user sees it."""

    work = row["work"]
    return {
        "id": row["id"],
        "title_id": catalogue_id(row["external_id"]),
        "title": row["series_title"] or work["title"],
        "cover_url": work.get("cover_url"),
        "authors": work.get("authors") or [],
        "work_type": work.get("work_type"),
        "year": work.get("year"),
        "scope": row["scope"],
        "volumes": row["volumes"],
        "language": row["language"],
        "note": row["note"],
        "state": shown_state(row),
        # Approved once, and the series is no longer in the library.
        "removed": row["state"] == "approved" and row["manga_id"] is None,
        "open": row["state"] in {"pending", "failed"},
        "reason": row["reason"],
        "library_manga_id": row["manga_id"] if row["state"] == "approved" else None,
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def register_request_routes(
    app: FastAPI,
    settings: Settings,
    requests: Requests,
    users: UserStore,
    enabled_language: Callable[[str | None], str],
) -> OwnRequests:
    store = requests.store

    def refused(exc: Exception, user: Principal) -> HTTPException:
        if isinstance(exc, HTTPException):
            if exc.status_code == 404:
                # The catalogue has no such title: the same answer as for a
                # hidden one.
                return HTTPException(404, "Title not found")
            # The catalogue did not answer; its error text is for administrators.
            if user.is_admin or exc.status_code < 500:
                return exc
            return HTTPException(exc.status_code, "The catalogue did not answer")
        if isinstance(exc, TitleHidden):
            return HTTPException(404, "Title not found")
        if isinstance(exc, RecoveryBlocked):
            detail = str(exc) if user.is_admin else "Try again in a moment"
            return HTTPException(503, detail)
        return HTTPException(409, str(exc))

    def wished_language(raw: str | None, user: Principal) -> str:
        try:
            return enabled_language(raw)
        except HTTPException as exc:
            if user.is_admin:
                raise
            # The full text points to settings that only administrators have.
            raise HTTPException(
                exc.status_code, "Requests in this language are not possible"
            ) from exc

    def own(user: Principal, history: int | None = HISTORY) -> list[dict[str, Any]]:
        """The user's requests, newest first: every open one, which can still
        be withdrawn, and the latest ``history`` (all with ``None``)."""

        if history is None:
            rows = store.rows(
                "request.user_id=? ORDER BY request.id DESC", (user.user_id,)
            )
        else:
            rows = store.rows(
                "request.user_id=? AND (request.state IN ('pending', 'failed') "
                "OR request.id IN (SELECT id FROM title_request WHERE user_id=? "
                "ORDER BY id DESC LIMIT ?)) ORDER BY request.id DESC",
                (user.user_id, user.user_id, history),
            )
        visible = visible_series(requests.database, user)
        shown = []
        for row in rows:
            # A limit set after the request hides the title again.
            if not title_allowed(
                user.content_limit,
                row["external_id"],
                row["work"].get("content_rating"),
            ):
                continue
            request = _public(row)
            if visible is not None and request["library_manga_id"] not in visible:
                request["library_manga_id"] = None
                request["title"] = row["work"]["title"]
            shown.append(request)
        return shown

    @app.get("/api/requests")
    def my_requests(user: CurrentUser):
        return {"requests": own(user)}

    @app.get("/api/requests/options")
    def request_options(user: CurrentUser):
        return {
            "quota": None if user.is_admin else store.rules.left(user.user_id),
            "languages": list(settings.search_language_codes),
            "default_language": settings.default_language,
            "discovery_enabled": settings.discovery_enabled,
            "comics": requests.comics.offered(user),
        }

    @app.post("/api/requests", status_code=201)
    async def request_title(body: NewRequest, user: CurrentUser):
        wish = Wish(
            scope=body.scope,
            volumes=tuple(sorted(set(body.volumes))),
            language=wished_language(body.language, user),
            note=clean_text(body.note, NOTE_LENGTH),
        )
        try:
            request_id = await requests.create(
                user, body.title_id, wish, adult=body.adult
            )
        except (HTTPException, TitleHidden, RequestError) as exc:
            raise refused(exc, user) from exc
        [row] = await run_in_threadpool(store.rows, "request.id=?", (request_id,))
        return _public(row)

    @app.delete("/api/requests/{request_id}", status_code=204)
    def withdraw_request(request_id: int, user: CurrentUser):
        # Somebody else's request does not exist either.
        if not store.withdraw(user.user_id, request_id):
            raise HTTPException(404, "There is no such open request")

    @app.get("/api/requests/rules")
    def request_rules(_admin: CurrentUser):
        """The rule of each requester, by the id of the user."""

        rules = store.rules.all()
        return {
            "rules": {
                user.id: asdict(rules.get(user.id, Rule()))
                for user in users.list()
                if user.role is Role.REQUESTER
            }
        }

    @app.put("/api/requests/rules/{user_id}")
    def set_request_rule(user_id: int, body: RequestRule, admin: CurrentUser):
        user = users.get(user_id)
        if user is None or user.role is not Role.REQUESTER:
            raise HTTPException(404, "There is no such requester")
        rule = Rule(**body.model_dump())
        try:
            store.rules.set(user_id, rule)
        except sqlite3.IntegrityError as exc:
            raise HTTPException(404, "There is no such requester") from exc
        logger.info("Request rule of %r changed by %r", user.username, admin.username)
        return asdict(rule)

    @app.get("/api/requests/queue")
    def request_queue(_admin: CurrentUser):
        def person(row: Mapping[str, Any]) -> str:
            if row["user_kind"] == "owner":
                return settings.auth_username or ""
            return row["username"]

        def library(external_id: str) -> dict[str, str] | None:
            """The series that holds this title, in whatever language. A request
            in another language than the series does not name it itself."""

            manga_id = owners.get(external_id)
            language = manga_id and requests.language_of(manga_id)
            return {"manga_id": manga_id, "language": language} if language else None

        owners = requests.owners()
        comics = requests.comics.library()

        def namesake(row: Mapping[str, Any]) -> bool:
            """A comic whose name and year another run in the library has."""

            comic = row["work"].get("comic")
            if not comic:
                return False
            title, manga_id = comics.place(comic)
            return manga_id is None and title != comic["title"]

        groups: dict[str, dict[str, Any]] = {}
        for row in store.open():
            group = groups.setdefault(
                row["external_id"],
                {
                    "title_id": catalogue_id(row["external_id"]),
                    "external_id": row["external_id"],
                    **{key: row["work"][key] for key in row["work"] if key != "comic"},
                    "library_manga_id": row["manga_id"],
                    "namesake": namesake(row),
                    "library": library(row["external_id"]),
                    "requests": [],
                },
            )
            group["requests"].append({**_public(row), "username": person(row)})
        for group in groups.values():
            mode, volumes = asked_for(group["requests"])
            if group["namesake"]:
                mode = "none"
            group.update(monitor_mode=mode, volumes=list(volumes))
        answered = store.rows(
            "request.state IN ('approved', 'declined') "
            "ORDER BY request.decided_at DESC, request.id DESC LIMIT ?",
            (HISTORY,),
        )
        return {
            "open": list(groups.values()),
            "answered": [{**_public(row), "username": person(row)} for row in answered],
        }

    @app.post("/api/requests/queue/{external_id}/approve")
    async def approve_requests(external_id: str, body: Approval, admin: CurrentUser):
        try:
            manga_id = await requests.approve(
                external_id,
                body.request_ids,
                Decision(
                    language=enabled_language(body.language) if body.language else None,
                    monitor_mode=body.monitor_mode,
                    volumes=None
                    if body.volumes is None
                    else tuple(sorted(set(body.volumes))),
                    series_unit=body.series_unit,
                    quality_profile_id=body.quality_profile_id,
                    library_root=body.library_root,
                ),
                admin.user_id,
            )
        except (HTTPException, RecoveryBlocked, ValueError) as exc:
            raise refused(exc, admin) from exc
        logger.info(
            "Request for %s approved by %r", catalogue_id(external_id), admin.username
        )
        return {"library_manga_id": manga_id}

    @app.post("/api/requests/queue/{external_id}/decline")
    def decline_requests(external_id: str, body: Refusal, admin: CurrentUser):
        try:
            declined = store.decline(
                external_id,
                body.request_ids,
                admin.user_id,
                clean_text(body.reason, NOTE_LENGTH),
            )
        except AlreadyDecided as exc:
            raise refused(exc, admin) from exc
        logger.info(
            "Request for %s declined by %r", catalogue_id(external_id), admin.username
        )
        return {"declined": len(declined)}

    return OwnRequests(own, request_title, withdraw_request)
