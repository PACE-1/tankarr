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


class TitlePage(BaseModel):
    items: list[Title]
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
            Title.model_validate({**card, "series_id": card["library_manga_id"]})
            for card in found
        ]
        return TitlePage(items=titles, page=1, page_size=len(titles), total=len(titles))
