"""Who a request is from, and whether a route is open to them.

Three small pieces, kept apart from how a login is checked (``auth.py``):

* :class:`Principal`: the user behind a request. ``AuthenticationMiddleware``
  puts one in the request scope; a route reads it with :func:`current_user`.
* :class:`Policy`: what a route asks for. Every route has one line in
  ``route_policies.py``; a route without one is refused for everybody.
* :class:`AccessMiddleware`: compares the two before the route runs.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any

from fastapi import Depends, HTTPException, Request
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Match, Mount
from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

_SCOPE_KEY = "tankarr.principal"
#: The first administrator: the login from Settings, the environment or the
#: generated one. It always exists, also when no login is required.
OWNER_ID = 1


class Role(StrEnum):
    REQUESTER = "requester"
    ADMIN = "admin"


class Access(StrEnum):
    """What a route asks for, from open to restricted."""

    PUBLIC = "public"
    REQUESTER = "requester"
    ADMIN = "admin"
    #: The first administrator alone: what would let another one replace them.
    OWNER = "owner"


@dataclass(frozen=True, slots=True)
class Principal:
    """The user behind one request.

    ``scopes`` is None for a sign-in and names what a limited key may do
    otherwise. A key can only narrow what its user may do, never widen it.
    """

    user_id: int
    username: str
    role: Role
    #: Highest content rating this user may see (see ``content_limit``).
    content_limit: str | None = None
    scopes: frozenset[str] | None = None

    @property
    def is_admin(self) -> bool:
        """An administrator who signed in, not a limited key of one."""

        return self.role is Role.ADMIN and self.scopes is None


@dataclass(frozen=True, slots=True)
class Policy:
    """``access``: the least a user must be. ``scope``: the limited key that
    may also use the route; without one, limited keys are refused."""

    access: Access
    scope: str | None = None

    def allows(self, principal: Principal | None) -> bool:
        if self.access is Access.PUBLIC:
            return True
        if principal is None:
            return False
        if principal.scopes is not None and self.scope not in principal.scopes:
            return False
        if self.access is Access.OWNER and principal.user_id != OWNER_ID:
            return False
        return self.access is Access.REQUESTER or principal.role is Role.ADMIN


def set_principal(scope: Scope, principal: Principal | None) -> None:
    scope[_SCOPE_KEY] = principal


def scope_principal(scope: Scope) -> Principal | None:
    return scope.get(_SCOPE_KEY)


def current_user(request: Request) -> Principal:
    """The user of this request; a route may also ask for ``user: CurrentUser``."""

    principal = scope_principal(request.scope)
    if principal is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return principal


#: Annotate a route parameter with this to receive the user of the request.
CurrentUser = Annotated[Principal, Depends(current_user)]


def route_key(route: Any, method: str) -> str:
    """How ``route_policies`` names a route: ``GET /api/manga/{manga_id}``."""

    if isinstance(route, Mount):
        return f"MOUNT {route.path}"
    # Starlette adds HEAD to a GET route that does not refuse it.
    return f"{'GET' if method == 'HEAD' else method} {route.path}"


class AccessMiddleware:
    """Refuse a request unless its route's policy admits its user.

    Runs inside ``AuthenticationMiddleware``. ``visible`` answers whether a
    user with a content limit may see a series (``manga_id``) or one of its
    books (``release_id``); it is asked for every route with such a parameter,
    so a new route cannot forget the limit.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        policies: Mapping[str, Policy],
        visible: Callable[[Principal, Mapping[str, Any]], bool],
    ) -> None:
        self.app = app
        self.policies = policies
        self.visible = visible

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in {"http", "websocket"}:
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "WEBSOCKET")
        for route in scope["app"].router.routes:
            match, child = route.matches(scope)
            if match is Match.FULL:
                break
        else:
            # No such route or method: the router answers 404, 405 or redirects.
            await self.app(scope, receive, send)
            return
        key = route_key(route, method)
        policy = self.policies.get(key)
        principal = scope_principal(scope)
        if policy is None:
            logger.error("Refused %s: the route has no access policy", key)
        if policy is None or not policy.allows(principal):
            await self._refuse(
                scope, receive, send, 403, "Your account may not do this"
            )
            return
        parameters = child.get("path_params") or {}
        if (
            principal is not None
            and principal.content_limit is not None
            and parameters
            and not await run_in_threadpool(self.visible, principal, parameters)
        ):
            # The same answer for a hidden series and one that does not exist.
            await self._refuse(scope, receive, send, 404, "Not found")
            return
        await self.app(scope, receive, send)

    @staticmethod
    async def _refuse(
        scope: Scope, receive: Receive, send: Send, status: int, detail: str
    ) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 1008})
            return
        await JSONResponse(
            {"detail": detail},
            status_code=status,
            headers={"Cache-Control": "no-store"},
        )(scope, receive, send)
