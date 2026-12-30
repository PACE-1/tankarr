"""``/api/v1``: the part of the API that other applications can rely on.

Its paths, parameters and answers only gain things; anything else needs a
``/api/v2``. ``tests/test_api_v1.py`` compares the published schema with
``tests/fixtures/api-v1.json``. The other ``/api`` routes serve Tankarr's own
pages and change with them.

* An error is always ``{"detail": "<message>"}``; the HTTP status says which.
* A list is always a page: ``items``, ``page`` (from 1), ``page_size``, ``total``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Query, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel
from starlette.responses import JSONResponse

from tankarr import __version__
from tankarr.access import CurrentUser, Principal, Role
from tankarr.api_keys import STATUS_SCOPE
from tankarr.request_routes import NewRequest, OwnRequests
from tankarr.requests import Scope
from tankarr.url_base import route_path

PREFIX = "/api/v1"


class ApiError(BaseModel):
    detail: str


class ApiStatus(BaseModel):
    version: str
    username: str
    role: Role
    #: What the key of this request may do; null for a login.
    scopes: list[str] | None


class Title(BaseModel):
    """A work in the catalogue, whether or not the library has it."""

    id: str
    title: str
    native_title: str | None
    description: str
    authors: list[str]
    year: int | None
    status: str | None
    original_language: str | None
    volume_count: int | None
    chapter_count: float | None
    content_rating: str | None
    cover_url: str | None
    in_library: bool
    series_id: str | None
    #: Of your own request or of the library: pending, approved,
    #: partly_available or available; null when neither knows the title. Not
    #: given to an administrator who signed in.
    state: str | None


class TitlePage(BaseModel):
    items: list[Title]
    page: int
    page_size: int
    total: int


class TitleRequest(BaseModel):
    id: int
    title_id: str
    title: str
    scope: Scope
    volumes: list[int]
    language: str
    note: str
    #: pending, approved, following (new releases only, once approved),
    #: declined, partly_available, available or failed.
    state: str
    #: Waiting for an answer, so it can still be withdrawn.
    open: bool
    reason: str
    series_id: str | None
    created_at: str
    decided_at: str | None


class TitleRequestPage(BaseModel):
    items: list[TitleRequest]
    page: int
    page_size: int
    total: int


ERRORS: dict[int | str, dict[str, Any]] = {
    status: {"model": ApiError} for status in (401, 403, 422, 429)
}


def register_api_v1_routes(
    app: FastAPI,
    *,
    search: Callable[[Principal, str], Awaitable[dict[str, Any]]],
    comics: Callable[..., Awaitable[dict[str, Any]]],
    requests: OwnRequests,
) -> None:
    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError):
        if not route_path(request.scope).startswith(f"{PREFIX}/"):
            return await request_validation_exception_handler(request, exc)
        # Never the refused value: it can be a secret in the wrong field.
        problems = [
            f"{'.'.join(str(part) for part in error['loc'][1:])}: {error['msg']}"
            for error in exc.errors()
        ]
        return JSONResponse({"detail": "; ".join(problems)}, status_code=422)

    @app.get(f"{PREFIX}/status", tags=["v1"], responses=ERRORS)
    def api_status(user: CurrentUser) -> ApiStatus:
        """Which Tankarr this is, and what the login or key of the request may do."""

        scopes = None if user.scopes is None else sorted(user.scopes - {STATUS_SCOPE})
        return ApiStatus(
            version=__version__, username=user.username, role=user.role, scopes=scopes
        )

    @app.get(
        f"{PREFIX}/search",
        tags=["v1"],
        responses={**ERRORS, 400: {"model": ApiError}, 502: {"model": ApiError}},
    )
    async def search_titles(
        user: CurrentUser, q: str = Query(min_length=2, max_length=2_000)
    ) -> TitlePage:
        """Find works by title in the catalogue. The catalogue's best answers
        come as one page."""

        found = (await search(user, q))["results"]
        titles = [
            Title.model_validate(
                {
                    **card,
                    "series_id": card["library_manga_id"],
                    "state": card.get("title_state"),
                }
            )
            for card in found
        ]
        return TitlePage(items=titles, page=1, page_size=len(titles), total=len(titles))

    @app.get(
        f"{PREFIX}/search/comics",
        tags=["v1"],
        responses={**ERRORS, 502: {"model": ApiError}},
    )
    async def search_comics(
        user: CurrentUser,
        q: str = Query(min_length=2, max_length=200),
        adult: bool = False,
    ) -> TitlePage:
        """Find comic runs by title, the likeliest first. Empty without a Comic
        Vine key, and for a user with a content limit: comics have no age
        rating. ``chapter_count`` is the number of issues. ``adult`` adds the
        runs whose text marks them as adult; a request for one needs it too.
        The number of searches an hour is limited (429)."""

        found = (await comics(user, q, adult=adult))["results"]
        titles = [
            Title.model_validate(
                {
                    **card,
                    "id": card["title_id"],
                    "native_title": None,
                    "authors": [],
                    "status": None,
                    "original_language": "en",
                    "volume_count": None,
                    "chapter_count": card["issue_count"],
                    "in_library": card["library_manga_id"] is not None,
                    "series_id": card["library_manga_id"],
                    "state": card.get("title_state"),
                }
            )
            for card in found
            if adult or not card["content_rating"]
        ]
        return TitlePage(items=titles, page=1, page_size=len(titles), total=len(titles))

    def own(request: dict[str, Any]) -> TitleRequest:
        return TitleRequest.model_validate(
            {**request, "series_id": request["library_manga_id"]}
        )

    @app.get(f"{PREFIX}/requests", tags=["v1"], responses=ERRORS)
    def list_requests(
        user: CurrentUser,
        page: int = Query(default=1, ge=1, le=1_000_000),
        page_size: int = Query(default=50, ge=1, le=200),
    ) -> TitleRequestPage:
        """Your own requests, the latest first."""

        found = requests.list(user, None)
        start = (page - 1) * page_size
        return TitleRequestPage(
            items=[own(request) for request in found[start : start + page_size]],
            page=page,
            page_size=page_size,
            total=len(found),
        )

    refusals = {status: {"model": ApiError} for status in (404, 409, 502, 503)}

    @app.post(
        f"{PREFIX}/requests",
        tags=["v1"],
        status_code=201,
        responses={**ERRORS, **refusals},
    )
    async def create_request(body: NewRequest, user: CurrentUser) -> TitleRequest:
        """Ask for a title by the ``id`` that the search gives."""

        return own(await requests.create(body, user))

    @app.delete(
        f"{PREFIX}/requests/{{request_id}}",
        tags=["v1"],
        status_code=204,
        responses={**ERRORS, 404: {"model": ApiError}},
    )
    def withdraw_request(request_id: int, user: CurrentUser) -> None:
        """Take back a request that nobody answered yet."""

        requests.withdraw(request_id, user)
