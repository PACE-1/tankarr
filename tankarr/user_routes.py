"""User management for administrators: ``/api/users``."""

from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool

from tankarr.access import CurrentUser, Role
from tankarr.api_keys import ApiKeyStore
from tankarr.config import Settings
from tankarr.content_limit import CONTENT_LIMITS
from tankarr.users import User, UserError, UserStore

logger = logging.getLogger(__name__)


class UserFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role = Role.REQUESTER
    content_limit: str | None = Field(default=None, max_length=32)


class NewUser(UserFields):
    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=8, max_length=300)


class UserChange(UserFields):
    disabled: bool = False
    password: str | None = Field(default=None, min_length=8, max_length=300)


def _only_takes_access_away(user: User, changes: dict[str, Any]) -> bool:
    def less(name: str, value: Any) -> bool:
        before = getattr(user, name)
        if name == "content_limit" and value in CONTENT_LIMITS:
            allowed = CONTENT_LIMITS.index(value)
            return before is None or allowed <= CONTENT_LIMITS.index(before)
        return value == before or (name, value) in {
            ("disabled", True),
            ("role", Role.REQUESTER),
        }

    # A new password replaces the one that the backup brought back.
    return all(less(*change) for change in changes.items() if change[0] != "password")


def register_user_routes(
    app: FastAPI, settings: Settings, users: UserStore, keys: ApiKeyStore
) -> None:
    def public(user: User) -> dict[str, Any]:
        return {
            "id": user.id,
            "kind": user.kind,
            "username": (
                (settings.auth_username or "")
                if user.kind == "owner"
                else user.username
            ),
            "role": user.role,
            # The provider's groups decide at every sign-in.
            "role_managed": user.kind == "oidc" and bool(settings.oidc_admin_groups),
            "content_limit": user.content_limit,
            "disabled": user.disabled,
            "created_at": user.created_at,
            "last_login_at": user.last_login_at,
        }

    def existing(user_id: int, admin: CurrentUser) -> User:
        user = users.get(user_id)
        if user is None:
            raise HTTPException(404, "User not found")
        if user.id == admin.user_id:
            # Nobody locks themselves out by accident.
            raise HTTPException(409, "You cannot change your own account here")
        return user

    @app.get("/api/users")
    def list_users(admin: CurrentUser):
        return {
            "current_user_id": admin.user_id,
            "users": [public(user) for user in users.list()],
            "content_limits": list(CONTENT_LIMITS),
            # Everybody let in this way is the first administrator.
            "login_skipped": not settings.auth_configured
            or settings.auth_method == "external"
            or not settings.auth_required_for_local,
        }

    @app.post("/api/users", status_code=201)
    def create_user(request: NewUser, admin: CurrentUser):
        if (
            request.username.strip().casefold()
            == (settings.auth_username or "").casefold()
        ):
            raise HTTPException(409, "Another user has this name")
        try:
            user = users.create_local(
                request.username,
                request.password,
                role=request.role,
                content_limit=request.content_limit,
            )
        except UserError as exc:
            raise HTTPException(409, str(exc)) from exc
        logger.info("User %r added by %r", user.username, admin.username)
        return public(user)

    @app.patch("/api/users/{user_id}")
    def update_user(user_id: int, request: UserChange, admin: CurrentUser):
        user = existing(user_id, admin)
        changes = request.model_dump(exclude_unset=True)
        if changes.get("password", "") is None:
            del changes["password"]
        if public(user)["role_managed"] and changes.get("role", user.role) != user.role:
            raise HTTPException(409, "The identity provider's groups set this role")
        if settings.restored_safe_mode and not _only_takes_access_away(user, changes):
            raise HTTPException(
                409,
                "Restored safe mode: you can only take access away, like blocking or "
                "deleting a user, or set a new password",
            )
        try:
            user = users.update(user_id, **changes)
            if "password" in changes:
                # Whoever knew the old one may have made a key.
                keys.delete_all(user_id)
        except KeyError as exc:
            raise HTTPException(404, "User not found") from exc
        except UserError as exc:
            raise HTTPException(409, str(exc)) from exc
        logger.info(
            "User %r changed by %r: %s",
            user.username,
            admin.username,
            ", ".join(sorted(changes)),
        )
        return public(user)

    @app.delete("/api/users/{user_id}", status_code=204)
    async def delete_user(user_id: int, admin: CurrentUser):
        user = existing(user_id, admin)
        try:
            await run_in_threadpool(users.delete, user_id)
        except KeyError as exc:
            raise HTTPException(404, "User not found") from exc
        except UserError as exc:
            raise HTTPException(409, str(exc)) from exc
        logger.info("User %r deleted by %r", user.username, admin.username)
