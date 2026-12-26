"""Limited keys of a user: ``/api/auth/keys``.

A key opens the routes whose policy names one of its scopes, and only as far as
its user's present role and content limit allow. Only a digest is stored: the
key is shown once, when it is created. Keys are random, so a plain SHA-256
digest cannot be reversed by guessing.
"""

from __future__ import annotations

import hashlib
import logging
import re
import secrets
import threading
from base64 import b32encode
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import Scope as ASGIScope

from tankarr.access import OWNER_ID, CurrentUser, Principal, Role
from tankarr.auth import (
    API_KEY_HEADER,
    AuthenticationManager,
    RefusedCredential,
    basic_credentials,
    bearer_token,
    is_opds_path,
)
from tankarr.url_base import route_path
from tankarr.users import CONFIRMED_DAYS, USER_KEY_PREFIX, UserStore

if TYPE_CHECKING:
    from tankarr.database import Database

logger = logging.getLogger(__name__)

# Lower-case letters and digits without 0, 1, 8 and 9: it can be typed on an
# e-reader. 160 random bits.
_KEY_PATTERN = re.compile(rf"{USER_KEY_PREFIX}[a-z2-7]{{32}}")
_MAX_KEYS_PER_USER = 50


class KeyScope(StrEnum):
    READING = "reading"
    REQUESTS = "requests"
    METRICS = "metrics"
    RELEASE_PUSH = "release-push"


#: Their routes are for administrators, so a requester gets no such key.
ADMIN_SCOPES = frozenset({KeyScope.METRICS, KeyScope.RELEASE_PUSH})
#: Every key may ask what it is: ``GET /api/v1/status``.
STATUS_SCOPE = "status"


@dataclass(frozen=True, slots=True)
class ApiKey:
    id: int
    user_id: int
    name: str
    scopes: frozenset[str]
    created_at: str


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


class ApiKeyStore:
    """All keys, by digest. Read on every request, so they stay in memory."""

    def __init__(
        self,
        database: Database,
        users: UserStore,
        authentication: AuthenticationManager,
    ) -> None:
        self.database = database
        self.users = users
        self.authentication = authentication
        self._lock = threading.Lock()
        self._keys: dict[str, ApiKey] = {}
        self._load()

    def _load(self) -> None:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT * FROM api_key ORDER BY id").fetchall()
        self._keys = {
            row["digest"]: ApiKey(
                id=row["id"],
                user_id=row["user_id"],
                name=row["name"],
                scopes=frozenset(row["scopes"].split()),
                created_at=row["created_at"],
            )
            for row in rows
        }

    def principal(self, scope: ASGIScope) -> Principal | None:
        """The user of the key in a request, as the account is now."""

        headers = Headers(scope=scope)
        presented = headers.get(API_KEY_HEADER) or bearer_token(
            headers.get("authorization")
        )
        if presented:
            return self.identify(presented)
        if is_opds_path(route_path(scope)):
            credentials = basic_credentials(headers.get("authorization"))
            if credentials is not None:
                principal = self.identify(credentials[1])
                if principal is None:
                    # The password of an account does not belong in an app.
                    raise RefusedCredential(guess=True)
                return principal
        return None

    def identify(self, presented: str) -> Principal | None:
        """None for something that is no such key. A wrong or revoked key is
        refused: it must not fall back to being let in by address."""

        presented = presented.strip().casefold()
        if not presented.startswith(USER_KEY_PREFIX):
            return None
        key = (
            self._keys.get(_digest(presented))
            if _KEY_PATTERN.fullmatch(presented)
            else None
        )
        user = self.users.get(key.user_id) if key is not None else None
        if key is None or user is None or not user.active:
            raise RefusedCredential
        scopes = key.scopes | {STATUS_SCOPE}
        if user.id == OWNER_ID:
            return self.authentication.owner(scopes)
        return replace(user.principal(), scopes=scopes)

    def list(self, user_id: int | None = None) -> list[ApiKey]:
        """The keys of one user, or of everybody."""

        return [
            key
            for key in self._keys.values()
            if self.users.get(key.user_id) is not None
            and user_id in (None, key.user_id)
        ]

    def create(
        self, user_id: int, name: str, scopes: frozenset[str]
    ) -> tuple[ApiKey, str]:
        """A new key and its text, which nobody can read again later."""

        from tankarr.database import utc_now

        secret = USER_KEY_PREFIX + b32encode(secrets.token_bytes(20)).decode().lower()
        digest = _digest(secret)
        with self._lock:
            with self.database.connect() as connection:
                connection.execute(
                    "INSERT INTO api_key (user_id, name, scopes, digest, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (user_id, name, " ".join(sorted(scopes)), digest, utc_now()),
                )
            self._load()
            return self._keys[digest], secret

    def delete_all(self, user_id: int) -> int:
        """Revoke every key of a user; how many there were."""

        with self._lock:
            with self.database.connect() as connection:
                count = connection.execute(
                    "DELETE FROM api_key WHERE user_id=?", (user_id,)
                ).rowcount
            self._load()
        return count

    def delete(self, key_id: int) -> None:
        """Revoke a key; the next request with it is refused."""

        with self._lock:
            with self.database.connect() as connection:
                connection.execute("DELETE FROM api_key WHERE id=?", (key_id,))
            self._load()


class NewApiKey(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=100)
    scopes: frozenset[KeyScope] = Field(min_length=1)


def register_api_key_routes(app: FastAPI, keys: ApiKeyStore) -> None:
    def public(key: ApiKey, reader: Principal) -> dict[str, Any]:
        owner = keys.users.get(key.user_id)
        name = owner.username if owner is not None else ""
        if key.user_id == OWNER_ID:
            name = keys.authentication.owner().username
        return {
            "id": key.id,
            "name": key.name,
            "scopes": sorted(key.scopes),
            "created_at": key.created_at,
            "username": name,
            "own": key.user_id == reader.user_id,
        }

    def allowed_scopes(user: Principal) -> list[KeyScope]:
        return [
            scope
            for scope in KeyScope
            if user.role is Role.ADMIN or scope not in ADMIN_SCOPES
        ]

    @app.get("/api/auth/keys")
    def list_api_keys(user: CurrentUser):
        """Your own keys; an administrator sees, and can revoke, everybody's."""

        shown = keys.list(None if user.is_admin else user.user_id)
        account = keys.users.get(user.user_id)
        from_provider = account is not None and account.kind == "oidc"
        return {
            # How long own keys work without a new sign-in; None: no end.
            "sign_in_days": CONFIRMED_DAYS if from_provider else None,
            "keys": [public(key, user) for key in shown],
            "scopes": allowed_scopes(user),
        }

    @app.post("/api/auth/keys", status_code=201)
    def create_api_key(request: NewApiKey, user: CurrentUser):
        if not request.scopes <= set(allowed_scopes(user)):
            raise HTTPException(403, "Only an administrator can have such a key")
        if len(keys.list(user.user_id)) >= _MAX_KEYS_PER_USER:
            raise HTTPException(409, "Delete a key first: you have too many")
        key, secret = keys.create(user.user_id, request.name, request.scopes)
        logger.info(
            "Key %d (%s) created by %r",
            key.id,
            ", ".join(sorted(key.scopes)),
            user.username,
        )
        return JSONResponse(
            {**public(key, user), "key": secret},
            status_code=201,
            headers={"Cache-Control": "no-store"},
        )

    @app.delete("/api/auth/keys/{key_id}", status_code=204)
    def delete_api_key(key_id: int, user: CurrentUser):
        known = keys.list(None if user.is_admin else user.user_id)
        if key_id not in {key.id for key in known}:
            raise HTTPException(404, "Key not found")
        keys.delete(key_id)
        logger.info("Key %d deleted by %r", key_id, user.username)
