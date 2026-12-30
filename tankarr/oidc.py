"""Optional OpenID Connect login into a Tankarr session.

Authorization Code with PKCE and nonce; Authlib validates signed ID tokens.
The provider's tokens and PKCE verifier never enter the browser session.
"""

from __future__ import annotations

import json
import logging
import time
from collections import OrderedDict
from typing import Any
from urllib.parse import urlsplit

from authlib.integrations.starlette_client import OAuth
from fastapi import FastAPI, HTTPException, Request
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import RedirectResponse

from tankarr.access import OWNER_ID, Role
from tankarr.api_keys import ApiKeyStore
from tankarr.auth import (
    SESSION_COOKIE,
    AuthenticationManager,
    client_address,
    too_many_attempts,
)
from tankarr.config import Settings
from tankarr.users import User, UserStore, looks_like

logger = logging.getLogger(__name__)
FLOW_SECONDS = 600
#: Refused sign-ins here, apart from any user name: those have no colon.
_THROTTLED_AS = "oidc:"


class StateCache:
    """Bounded, expiring, server-side flow data; a consumed state cannot replay."""

    def __init__(self) -> None:
        self.entries: OrderedDict[str, tuple[float, str]] = OrderedDict()

    async def get(self, key: str) -> str | None:
        stored = self.entries.get(key)
        if stored and stored[0] > time.monotonic():
            return stored[1]
        self.entries.pop(key, None)
        return None

    async def set(self, key: str, value: str, expires: int) -> None:
        now = time.monotonic()
        for old in list(self.entries):
            if self.entries[old][0] <= now:
                self.entries.pop(old)
        self.entries[key] = (now + min(expires, FLOW_SECONDS), value)
        while len(self.entries) > 1024:
            self.entries.popitem(last=False)

    async def delete(self, key: str) -> None:
        self.entries.pop(key, None)


def _secure_url(value: str) -> bool:
    try:
        parts = urlsplit(value)
        return bool(
            parts.scheme == "https"
            and parts.hostname
            and not parts.username
            and not parts.password
            and not parts.fragment
        )
    except ValueError:
        return False


def _reject_oidc(settings: Settings, message: str) -> None:
    """Startup errors stay specific, and name the lockout guard when it applies."""

    if settings.oidc_disable_local_login:
        message = (
            "TANKARR_OIDC_DISABLE_LOCAL_LOGIN requires a valid OpenID Connect "
            f"configuration: {message}"
        )
    raise ValueError(message)


def validate_oidc_settings(settings: Settings) -> None:
    if settings.oidc_disable_local_login and not settings.oidc_enabled:
        raise ValueError(
            "TANKARR_OIDC_DISABLE_LOCAL_LOGIN requires TANKARR_OIDC_ENABLED "
            "and a valid OpenID Connect configuration. Tankarr refused to "
            "start so this setting cannot lock out the login page."
        )
    if not settings.oidc_enabled:
        return
    if settings.auth_method != "forms" or not settings.auth_required:
        _reject_oidc(
            settings,
            "OpenID Connect requires forms authentication and a required login",
        )
    if (
        not _secure_url(settings.oidc_issuer_url)
        or urlsplit(settings.oidc_issuer_url).query
    ):
        _reject_oidc(
            settings,
            "TANKARR_OIDC_ISSUER_URL must be an HTTPS issuer without "
            "credentials or query",
        )
    if not settings.oidc_client_id or not settings.oidc_client_secret:
        _reject_oidc(
            settings,
            "TANKARR_OIDC_CLIENT_ID and TANKARR_OIDC_CLIENT_SECRET are required",
        )
    callback = urlsplit(settings.oidc_redirect_uri)
    if (
        not _secure_url(settings.oidc_redirect_uri)
        or callback.query
        or callback.path != f"{settings.url_base}/api/auth/oidc/callback"
    ):
        _reject_oidc(
            settings,
            "TANKARR_OIDC_REDIRECT_URI must be the HTTPS Tankarr callback URL",
        )
    if "openid" not in settings.oidc_scopes.split():
        _reject_oidc(settings, "TANKARR_OIDC_SCOPES must include openid")
    if not any(
        map(
            _csv,
            (
                settings.oidc_allowed_subjects,
                settings.oidc_allowed_groups,
                settings.oidc_admin_groups,
                settings.oidc_owner_subjects,
            ),
        )
    ):
        _reject_oidc(
            settings,
            "Set TANKARR_OIDC_ALLOWED_SUBJECTS or TANKARR_OIDC_ALLOWED_GROUPS",
        )


def _with_local_login(settings: Settings, message: str) -> str:
    if settings.oidc_disable_local_login:
        return message
    return f"{message}; use local login"


def _csv(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def identity_allowed(claims: dict[str, Any], settings: Settings) -> bool:
    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject:
        return False
    if subject in _csv(settings.oidc_allowed_subjects) | _csv(
        settings.oidc_owner_subjects
    ):
        return True
    return _in_group(claims, settings.oidc_allowed_groups) or _in_group(
        claims, settings.oidc_admin_groups
    )


def _identity(claims: dict[str, Any], settings: Settings) -> str:
    """A subject is only unique within its provider."""

    return f"{settings.oidc_issuer_url}\n{claims.get('sub')}"


def _in_group(claims: dict[str, Any], allowed: str) -> bool:
    groups = claims.get("groups")
    return isinstance(groups, list) and any(
        isinstance(group, str) and group in _csv(allowed) for group in groups
    )


def account_for(claims: dict[str, Any], settings: Settings, users: UserStore) -> User:
    """The account of an identity that may sign in, created when it is new.

    That is the first administrator for everybody while no role is mapped,
    which is how it was before accounts, and for the owner's own subjects.
    A new account is a requester unless a group makes it an administrator.
    """

    mapped = bool(_csv(settings.oidc_admin_groups))
    if not mapped and not _csv(settings.oidc_owner_subjects):
        return users.first_administrator()
    subject = str(claims["sub"])
    if subject in _csv(settings.oidc_owner_subjects):
        return users.first_administrator()
    role = None
    if mapped:
        admin = _in_group(claims, settings.oidc_admin_groups)
        role = Role.ADMIN if admin else Role.REQUESTER
    name = next(
        (
            value
            for key in ("preferred_username", "name", "email")
            if isinstance(value := claims.get(key), str) and value.strip()
        ),
        subject,
    )
    name = name.strip()[:180]
    if looks_like(name, settings.auth_username):
        # Never shown under the first administrator's name.
        name = f"{name} (OpenID Connect)"
    user = users.oidc_user(_identity(claims, settings), name, role=role)
    if user.disabled:
        raise ValueError("The account is disabled")
    return user


_EVERYBODY_IS_OWNER = "__oidc_everybody_is_owner"
_OWNER_SUBJECTS = "__oidc_owner_subjects"


def end_former_owners_keys(settings: Settings, keys: ApiKeyStore) -> None:
    """Delete the first administrator's keys when an identity is no longer that.

    A key does not say who created it. New identities change nothing, and the
    first start with this version only takes the list down.
    """

    database = keys.database
    now = sorted(_csv(settings.oidc_owner_subjects))
    stored = database.get_setting(_OWNER_SUBJECTS)
    before = json.loads(stored) if stored is not None else []
    if now == before:
        return
    if set(before) - set(now) and (count := keys.delete_all(OWNER_ID)):
        logger.warning(
            "TANKARR_OIDC_OWNER_SUBJECTS no longer names everybody it did. %d app "
            "keys of the first administrator were deleted: create new ones, and "
            "regenerate the API key",
            count,
        )
    database.save_setting(_OWNER_SUBJECTS, json.dumps(now))


def end_shared_keys(settings: Settings, keys: ApiKeyStore) -> None:
    """Delete the first administrator's keys when roles are mapped at last.

    Until then everybody from the provider was the first administrator, so
    nobody can tell whose those keys are. Their sessions end as well.
    """

    if not settings.oidc_enabled:
        return
    database = keys.database
    mapped = _csv(settings.oidc_admin_groups) or _csv(settings.oidc_owner_subjects)
    before = database.get_setting(_EVERYBODY_IS_OWNER) is not None
    if not mapped and not before:
        database.save_setting(_EVERYBODY_IS_OWNER, "true")
    elif mapped and before:
        if count := keys.delete_all(OWNER_ID):
            logger.warning(
                "OpenID Connect users have their own accounts now. %d app keys from "
                "the time when everybody was the first administrator were deleted: "
                "create new ones, and regenerate the API key",
                count,
            )
        database.delete_setting(_EVERYBODY_IS_OWNER)


def register_oidc_routes(
    app: FastAPI,
    settings: Settings,
    authentication: AuthenticationManager,
    users: UserStore,
) -> None:
    validate_oidc_settings(settings)
    if not settings.oidc_enabled:

        async def disabled():
            raise HTTPException(404, "OpenID Connect is disabled")

        # Keep the frontend's SPA fallback from treating disabled API routes
        # as successful HTML pages when a production frontend is installed.
        app.add_api_route("/api/auth/oidc/login", disabled, methods=["GET"])
        app.add_api_route("/api/auth/oidc/callback", disabled, methods=["GET"])
        return
    cache = StateCache()
    oauth = OAuth(cache=cache)
    client = oauth.register(
        "tankarr",
        client_id=settings.oidc_client_id,
        client_secret=settings.oidc_client_secret,
        server_metadata_url=f"{settings.oidc_issuer_url.rstrip('/')}/.well-known/openid-configuration",
        client_kwargs={
            "scope": settings.oidc_scopes,
            "code_challenge_method": "S256",
            "timeout": 15,
        },
    )
    client.framework.expires_in = FLOW_SECONDS
    app.state.oidc_client = client
    app.add_middleware(
        SessionMiddleware,
        secret_key=authentication.oidc_state_signing_key(),
        session_cookie="tankarr_oidc_flow",
        max_age=FLOW_SECONDS,
        path=settings.url_base or "/",
        same_site="lax",
        https_only=True,
    )

    @app.get("/api/auth/oidc/login")
    async def oidc_login(request: Request):
        wait = authentication.throttle.retry_after(client_address(request.scope))
        if wait > 0:
            return too_many_attempts(wait)
        try:
            metadata = await client.load_server_metadata()
            if metadata.get("issuer") != settings.oidc_issuer_url or not all(
                _secure_url(str(metadata.get(name) or ""))
                for name in ("authorization_endpoint", "token_endpoint", "jwks_uri")
            ):
                raise ValueError("Invalid OpenID Connect discovery document")
            response = await client.authorize_redirect(
                request, settings.oidc_redirect_uri
            )
            response.headers["Cache-Control"] = "no-store"
            return response
        except Exception as exc:  # noqa: BLE001 - provider errors can contain secrets
            logger.warning(
                "OpenID Connect provider unavailable (%s)", type(exc).__name__
            )
            raise HTTPException(
                502,
                _with_local_login(settings, "OpenID Connect provider unavailable"),
            ) from None

    @app.get("/api/auth/oidc/callback")
    async def oidc_callback(request: Request):
        address = client_address(request.scope)
        wait = authentication.throttle.retry_after(address)
        if wait > 0:
            return too_many_attempts(wait)
        try:
            token = await client.authorize_access_token(
                request,
                claims_options={
                    "iss": {"essential": True, "value": settings.oidc_issuer_url}
                },
                leeway=30,
            )
            claims = token.get("userinfo")
            if not token.get("id_token") or not isinstance(claims, dict):
                raise ValueError("No identity")
            if not identity_allowed(claims, settings):
                await run_in_threadpool(
                    users.provider_refused, _identity(claims, settings)
                )
                raise ValueError("Identity is not allowed")
            user = await run_in_threadpool(account_for, claims, settings, users)
            session = authentication.create_session(remember=False, user=user)
        except Exception as exc:  # noqa: BLE001 - never echo tokens, codes or provider URLs
            request.session.clear()
            authentication.throttle.failed(address, _THROTTLED_AS)
            logger.warning("OpenID Connect sign-in rejected (%s)", type(exc).__name__)
            # A person is waiting in the browser: back to the sign-in page, which
            # says that it failed. Why is only in the log.
            return RedirectResponse(
                f"{settings.url_base}/?signin=failed",
                status_code=303,
                headers={"Cache-Control": "no-store"},
            )
        request.session.clear()
        authentication.sign_in_succeeded(address, _THROTTLED_AS)
        response = RedirectResponse(
            f"{settings.url_base}/",
            status_code=303,
            headers={"Cache-Control": "no-store"},
            background=BackgroundTask(users.signed_in, user.id),
        )
        response.set_cookie(
            SESSION_COOKIE,
            session,
            httponly=True,
            secure=True,
            samesite="lax",
            path=settings.url_base or "/",
        )
        return response
