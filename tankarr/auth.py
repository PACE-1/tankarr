from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from secrets import compare_digest
from typing import Any
from urllib.parse import parse_qs, urlsplit

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from tankarr.access import (
    OWNER_ID,
    Principal,
    Role,
    scope_principal,
    set_principal,
)
from tankarr.config import Settings
from tankarr.url_base import route_path
from tankarr.users import User, UserStore, same_name

logger = logging.getLogger(__name__)

PUBLIC_HEALTHCHECK_PATHS = frozenset({"/api/health", "/api/ready"})
LOGIN_PATH = "/api/auth/login"
STATUS_PATH = "/api/auth/status"
# Tankarr Reader signs in here by itself and cannot fill in a proxy's login page.
READER_APP_PATH = "/v1/"
PUBLIC_AUTH_PATHS = frozenset(
    {
        STATUS_PATH,
        LOGIN_PATH,
        "/api/auth/logout",
        "/api/auth/oidc/login",
        "/api/auth/oidc/callback",
    }
)
SESSION_COOKIE = "tankarr_session"
GENERATED_USERNAME = "admin"
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_BASIC_PREFIX = "Basic "
_MAX_ENCODED_CREDENTIAL_LENGTH = 8192
_MAX_LOGIN_BODY_BYTES = 8192
_SESSION_SECONDS = 12 * 60 * 60
_REMEMBERED_SESSION_SECONDS = 30 * 24 * 60 * 60
_MAX_CLOCK_SKEW_SECONDS = 300
_SIGNING_SECRET_BYTES = 32
# Other applications authenticate with this header instead of the login.
API_KEY_HEADER = "x-api-key"
_API_KEY_BYTES = 32
#: The one request that the release push key allows.
RELEASE_PUSH_PATH = "/api/release/push"
_API_KEY_PATTERN = re.compile(r"^[0-9a-f]{64}$")
# Calendar applications can send neither a header nor a login, so this one
# read-only path accepts its own key in the address. The key opens nothing else.
CALENDAR_FEED_PATH = "/api/calendar.ics"


# Reader apps offer a user name and a password and nothing else. Below this path
# the password is a limited key; the account's own password is refused.
OPDS_PATH = "/opds"


def is_opds_path(path: str) -> bool:
    return path == OPDS_PATH or path.startswith(f"{OPDS_PATH}/")


class RefusedCredential(Exception):
    """A limited key that is wrong or revoked; nothing else lets the request in.

    ``guess`` says whether it may be somebody trying passwords. A key has too
    many random bits to be guessed, and an app keeps sending one that was
    deleted: that must not slow down anybody else at its address.
    """

    def __init__(self, *, guess: bool = False) -> None:
        super().__init__()
        self.guess = guess


class TooManyAttempts(Exception):
    """No password or key is looked at for this many seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__()
        self.retry_after = retry_after


def _query_key(scope: Scope) -> str | None:
    query = scope.get("query_string", b"").decode("latin-1")
    return next(iter(parse_qs(query).get("key", [])), None)


def bearer_token(authorization: str | None) -> str | None:
    """The token of a ``Bearer`` header: the API key for scrapers and scripts."""

    if not authorization:
        return None
    scheme, separator, token = authorization.partition(" ")
    if not separator or scheme.casefold() != "bearer":
        return None
    token = token.strip()
    return token if 0 < len(token) <= 256 else None


def basic_credentials(authorization: str | None) -> tuple[str, str] | None:
    """The user name and password a Basic header claims; nothing is checked."""

    if not authorization:
        return None
    scheme, separator, encoded = authorization.partition(" ")
    if not separator or scheme.casefold() != _BASIC_PREFIX.rstrip().casefold():
        return None
    if len(encoded) > _MAX_ENCODED_CREDENTIAL_LENGTH:
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    username, _separator, password = decoded.partition(":")
    return username, password


def client_address(scope: Scope) -> str:
    """The peer address uvicorn resolved (behind a trusted proxy: the client)."""

    client = scope.get("client")
    return str(client[0]) if client else "unknown"


def _ip(value: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        return ipaddress.ip_address(value.split("%", 1)[0].strip())
    except ValueError:
        return None


_CARRIER_GRADE_NAT = ipaddress.ip_network("100.64.0.0/10")


def is_local_address(value: str) -> bool:
    """Loopback, a private network, link-local or a Tailscale address."""

    address = _ip(value)
    if address is None:
        return False
    return bool(
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or (address.version == 4 and address in _CARRIER_GRADE_NAT)
    )


def forwarded_clients(headers: Headers) -> list[str]:
    """The X-Forwarded-For chain, original client first, empty when absent.

    Every header line counts: a proxy may append its own line instead of
    extending the client's, and reading only the first line would let a
    spoofed first line hide the real chain behind it.
    """

    chain: list[str] = []
    for name, value in headers.raw:
        if name.lower() == b"x-forwarded-for":
            chain.extend(
                item.strip()
                for item in value.decode("latin-1").split(",")
                if item.strip()
            )
    return chain


# Headers a reverse proxy that signed the user in may carry their name in.
REMOTE_USER_HEADERS = ("remote-user", "x-forwarded-user", "x-authentik-username")


@dataclass(slots=True)
class _Attempts:
    #: Failures by the account they claimed to be.
    failures: dict[str, int] = field(default_factory=dict)
    last: float = 0.0
    blocked_until: float = 0.0
    #: Passwords being checked at this moment.
    checking: int = 0

    @property
    def total(self) -> int:
        return sum(self.failures.values())


class LoginThrottle:
    """Slow password guessing down: backoff per client after repeated failures.

    The first attempts are free, then every failure doubles the wait up to a
    minute, so a person who mistypes is barely affected while a dictionary
    attack drops to about one guess per minute. State is in memory: a restart
    forgets it, which only helps someone who can already restart Tankarr.

    * Every claimed account counts towards the wait of the client, and a
      sign-in only takes back the failures of its own account.
    * There is no count of an account over all clients: with one, anybody who
      knows a name could keep its owner out.
    * The same wrong ``credential`` again is no new guess. Repeats only slow
      down themselves, so an application with an old password does not keep
      everybody else at its address out.
    * Accounts are kept as a short digest: people type passwords into the name
      field, and a typed name can be long.
    * A check that takes time is announced with ``begin`` and counts as a
      failure until ``finish``, so sending guesses at once gains nothing.
    """

    FREE_ATTEMPTS = 5
    MAX_DELAY_SECONDS = 60.0
    FORGET_AFTER_SECONDS = 3600.0
    MAX_CLIENTS = 4096
    MAX_ACCOUNTS = 32

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, _Attempts] = OrderedDict()
        self._repeats: OrderedDict[tuple[str, str], _Attempts] = OrderedDict()
        self._digest_key = secrets.token_bytes(32)

    def _digest(self, account: str) -> str:
        """The account without its name; "" stays what belongs to none."""

        if not account:
            return ""
        return hashlib.blake2b(
            account.casefold().encode("utf-8", "replace"),
            key=self._digest_key,
            digest_size=16,
        ).hexdigest()

    def _current(self, entries: OrderedDict, key: object) -> _Attempts | None:
        """What is known of a key, without failures from long ago."""

        entry = entries.get(key)
        if entry is None:
            return None
        if entry.failures and self._clock() - entry.last > self.FORGET_AFTER_SECONDS:
            entry.failures.clear()
            entry.blocked_until = 0.0
        if not entry.failures and not entry.checking:
            del entries[key]
            return None
        return entry

    def _wait(self, client: str, credential: str) -> float:
        now = self._clock()
        own = self._current(self._clients, client)
        if own and own.checking and own.checking + own.total >= self.FREE_ATTEMPTS:
            return max(1.0, own.blocked_until - now)
        found = (own, self._current(self._repeats, (client, credential)))
        return max(0.0, *(entry.blocked_until - now for entry in found if entry), 0.0)

    def _count(self, entries: OrderedDict, key: object, account: str) -> None:
        now = self._clock()
        entry = self._current(entries, key) or _Attempts()
        entries[key] = entry
        entries.move_to_end(key)
        if account not in entry.failures and len(entry.failures) >= self.MAX_ACCOUNTS:
            account = ""
        entry.failures[account] = entry.failures.get(account, 0) + 1
        entry.last = now
        if entry.total >= self.FREE_ATTEMPTS:
            doublings = min(entry.total - self.FREE_ATTEMPTS, 16)
            entry.blocked_until = now + min(self.MAX_DELAY_SECONDS, 2.0**doublings)
        while len(entries) > self.MAX_CLIENTS:
            entries.popitem(last=False)

    def _failed(self, client: str, account: str, credential: str) -> None:
        if credential:
            repeat = self._current(self._repeats, (client, credential)) is not None
            self._count(self._repeats, (client, credential), "")
            if repeat:
                return
        self._count(self._clients, client, self._digest(account))

    def retry_after(self, client: str, credential: str = "") -> float:
        with self._lock:
            return self._wait(client, credential)

    def failed(self, client: str, account: str = "", credential: str = "") -> None:
        with self._lock:
            self._failed(client, account, credential)

    def succeeded(self, client: str, account: str | None = None) -> None:
        """Take back the failures of ``account``, or of everybody at once."""

        with self._lock:
            entry = self._current(self._clients, client)
            if entry is None:
                return
            if account is None:
                entry.failures.clear()
                entry.blocked_until = 0.0
            else:
                entry.failures.pop(self._digest(account), None)
            self._current(self._clients, client)

    def begin(self, client: str, credential: str = "") -> float:
        """Announce a check; more than 0 is the wait when it may not start."""

        with self._lock:
            wait = self._wait(client, credential)
            if wait > 0:
                return wait
            entry = self._current(self._clients, client) or _Attempts()
            entry.checking += 1
            self._clients[client] = entry
            return 0.0

    def finish(
        self, client: str, *, failed: bool, account: str = "", credential: str = ""
    ) -> None:
        with self._lock:
            entry = self._clients.get(client)
            if entry is not None:
                entry.checking = max(0, entry.checking - 1)
            if failed:
                self._failed(client, account, credential)
            self._current(self._clients, client)


# Checking a password is slow on purpose and takes 16 MB. Threads of its own keep
# it from taking those of the other routes, and two bound what it can cost.
_PASSWORD_THREADS = ThreadPoolExecutor(2, thread_name_prefix="tankarr-password")


def too_many_attempts(retry_after: float) -> JSONResponse:
    return JSONResponse(
        {"detail": "Too many failed sign-in attempts; try again shortly"},
        status_code=429,
        headers={
            "Cache-Control": "no-store",
            "Retry-After": str(max(1, int(retry_after + 0.999))),
        },
    )


def _generated_login_path(settings: Settings) -> Path:
    return settings.data_dir / "generated-login.json"


def _read_generated_login(settings: Settings) -> tuple[str, str] | None:
    path = _generated_login_path(settings)
    try:
        if path.is_symlink():
            return None
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    username, password = payload.get("username"), payload.get("password")
    if (
        isinstance(username, str)
        and isinstance(password, str)
        and username
        and password
    ):
        return username, password
    return None


def generated_login_active(settings: Settings) -> bool:
    """Whether the live login is the one Tankarr created on its first start."""

    generated = _read_generated_login(settings)
    return generated is not None and generated == (
        settings.auth_username,
        settings.auth_password,
    )


def forget_generated_login(settings: Settings) -> None:
    """Drop the fallback once a login has been saved from Settings."""

    _generated_login_path(settings).unlink(missing_ok=True)


def ensure_login(settings: Settings) -> str | None:
    """Never serve an instance without a login by accident.

    Credentials come from Settings > Security first, then from the
    environment. Without either, Tankarr uses the login it created on an
    earlier start, or creates one now: ``admin`` with a random password, kept
    in an owner-only file in the data directory and printed once to the console,
    whatever the log level. It is no log record: the log file is for every
    administrator, this password only for whoever runs the server.
    Credentials configured later in the environment or in Settings take over.
    Returns the password when one was created.
    """

    if settings.auth_configured or not settings.auth_required:
        return None
    generated = _read_generated_login(settings)
    created = None
    if generated is None:
        created = secrets.token_urlsafe(18)
        generated = (GENERATED_USERNAME, created)
        path = _generated_login_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
        descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump({"username": generated[0], "password": created}, handle)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)
    settings.auth_username, settings.auth_password = generated
    if created is not None:
        kept_in = _generated_login_path(settings)
        print(
            "No login was configured, so Tankarr created one. "
            f"Username: {generated[0]}  Password: {created}  "
            "Sign in and change it under Settings > Security. "
            f"Until then it is kept in {kept_in}.",
            file=sys.stderr,
            flush=True,
        )
        logger.warning(
            "No login was configured. The generated one is in the console output "
            "and in %s",
            kept_in,
        )
    return created


def _read_secret(path: Path, minimum_length: int) -> bytes | None:
    """The stored secret, or None when the file is missing or too short."""

    try:
        if path.is_symlink():
            raise OSError(f"{path} must not be a symlink")
        secret = path.read_bytes()
    except FileNotFoundError:
        return None
    return secret if len(secret) >= minimum_length else None


def _load_signing_secret(path: Path) -> bytes:
    """A random per-installation key, created once with owner-only access."""

    secret = _read_secret(path, _SIGNING_SECRET_BYTES)
    if secret is None:
        secret = secrets.token_bytes(_SIGNING_SECRET_BYTES)
        _write_secret(path, secret)
    return secret


def _write_secret(path: Path, secret: bytes) -> None:
    """Replace the secret file atomically, readable by the owner only."""

    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    descriptor = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(secret)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class LimitedKey:
    """A key for one purpose, stored like the API key; none until it is created.

    It opens nothing by itself: the caller checks which request it is for.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def read(self) -> str | None:
        stored = _read_secret(self.path, 2 * _API_KEY_BYTES)
        key = stored.decode("ascii", "replace").strip() if stored else ""
        return key if _API_KEY_PATTERN.match(key) else None

    def renew(self) -> str:
        """Create or replace the key; a previous one stops working at once."""

        key = secrets.token_hex(_API_KEY_BYTES)
        _write_secret(self.path, f"{key}\n".encode("ascii"))
        return key

    def delete(self) -> None:
        self.path.unlink(missing_ok=True)

    def valid(self, presented: str | None) -> bool:
        key = self.read() if presented else None
        if not presented or key is None:
            return False
        return compare_digest(presented.strip().encode("utf-8"), key.encode("ascii"))


def _urlsafe_encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _urlsafe_decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.b64decode(value + padding, altchars=b"-_", validate=True)


class AuthenticationManager:
    """Dynamic ARR-style authentication backed by the live Settings object."""

    def __init__(self, settings: Settings, users: UserStore | None = None) -> None:
        self.settings = settings
        # Everybody but the first administrator, whose login is in Settings.
        self.users = users
        # An allow-list makes logout durable across restarts. Restoring an
        # installation without this disposable store invalidates old sessions.
        self.session_path = settings.data_dir / "auth-sessions.sqlite3"
        self.signing_secret_path = settings.data_dir / "auth-signing-key"
        self._signing_secret: bytes | None = None
        self._signing_secret_lock = threading.Lock()
        self.api_key_path = settings.data_dir / "api-key"
        self._api_key: str | None = None
        self.calendar_feed_key = LimitedKey(settings.data_dir / "calendar-feed-key")
        # Apart from the sign-in throttle: a calendar that keeps polling with a
        # retired key must not lock its owner out of the login.
        self.calendar_throttle = LoginThrottle()
        self._api_key_lock = threading.Lock()
        self.release_push_key = LimitedKey(settings.data_dir / "release-push-key")
        self.throttle = LoginThrottle()
        # Password checks that run now, so that the same one runs only once.
        self._checks: dict[str, Future[User | None]] = {}
        self._checks_lock = threading.Lock()
        self._fingerprint_key = secrets.token_bytes(32)
        # Credentials for part of what a user may do. Each entry recognises
        # its own credential in a request and returns the user with
        # ``Principal.scopes`` set, or None quickly for any other request. It
        # raises ``RefusedCredential`` for one of its own that is not valid.
        # Which routes accept a scope is decided in ``route_policies.py``.
        self.limited_credentials: list[Callable[[Scope], Principal | None]] = [
            self._release_push_principal
        ]

    def owner(self, scopes: frozenset[str] | None = None) -> Principal:
        """The first administrator, whose login is the one in Settings."""

        return Principal(
            user_id=OWNER_ID,
            username=self.settings.auth_username or "",
            role=Role.ADMIN,
            scopes=scopes,
        )

    def principal(self, user: User) -> Principal:
        return self.owner() if user.id == OWNER_ID else user.principal()

    def _release_push_principal(self, scope: Scope) -> Principal | None:
        if not self.release_push_authenticated(scope):
            return None
        return self.owner(frozenset({"release-push"}))

    def _sessions(self) -> sqlite3.Connection:
        self.session_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.session_path, os.O_CREAT | os.O_WRONLY, 0o600)
        os.close(descriptor)
        connection = sqlite3.connect(self.session_path, timeout=5)
        connection.execute(
            "CREATE TABLE IF NOT EXISTS sessions "
            "(digest TEXT PRIMARY KEY, expires_at INTEGER NOT NULL)"
        )
        return connection

    @staticmethod
    def _token_digest(token: str) -> str:
        return hashlib.sha256(token.encode("utf-8")).hexdigest()

    def revoke_session(self, token: str | None) -> None:
        if not token or len(token) > 8192:
            return
        connection = self._sessions()
        try:
            with connection:
                connection.execute(
                    "DELETE FROM sessions WHERE digest = ? OR expires_at <= ?",
                    (self._token_digest(token), int(time.time())),
                )
        finally:
            connection.close()

    @property
    def configured(self) -> bool:
        return self.settings.auth_configured

    @property
    def method(self) -> str:
        return self.settings.auth_method

    def credentials_valid(self, username: str, password: str) -> bool:
        expected_username = self.settings.auth_username or ""
        expected_password = self.settings.auth_password or ""
        username_matches = compare_digest(
            username.encode("utf-8"), expected_username.encode("utf-8")
        )
        password_matches = compare_digest(
            password.encode("utf-8"), expected_password.encode("utf-8")
        )
        return bool(self.configured and username_matches & password_matches)

    async def check_login(self, scope: Scope, username: str, password: str) -> User:
        """The user who signs in with a name and password, as they were checked.

        Raises ``TooManyAttempts``, or ``PermissionError`` when they are wrong.
        """

        client = client_address(scope)
        credential = self._fingerprint(username, password)
        # Nothing may wait between here and the count of a wrong password: the
        # first administrator's is compared right away.
        self._require_no_wait(client, credential)
        user = (
            self.users.first_administrator()
            if self._first_administrators_login(username, password)
            else await self._check_password(client, username, password, credential)
        )
        if user is None:
            raise PermissionError
        if user.kind == "owner" or not self._first_administrators_name(username):
            self.sign_in_succeeded(client, username)
        return user

    def _first_administrators_name(self, username: str) -> bool:
        """Whether wrong passwords for this name may have been meant for them.

        An environment variable may give them the name of an added user. That
        user's own sign-in then takes nothing back; failures still expire.
        """

        return username.casefold() == (self.settings.auth_username or "").casefold()

    def _first_administrators_login(self, username: str, password: str) -> bool:
        """Whether this login is the one in Settings, and only that.

        An environment variable may give the first administrator the name of an
        added user. With the same password as well, it is the lesser account.
        """

        return self.credentials_valid(username, password) and not (
            self.users is not None and self.users.shares_login(username, password)
        )

    def sign_in_succeeded(self, client: str, account: str) -> None:
        # With one account nobody else can have been guessing by signing in.
        alone = self.users is None or len(self.users.list()) == 1
        self.throttle.succeeded(client, None if alone else account)

    def _fingerprint(self, *parts: str | None) -> str:
        """Recognises the same credential again without keeping it."""

        text = "\0".join(part or "" for part in parts)
        return hmac.new(
            self._fingerprint_key, text.encode("utf-8", "replace"), hashlib.sha256
        ).hexdigest()

    def _require_no_wait(self, client: str, credential: str) -> None:
        wait = self.throttle.retry_after(client, credential)
        if wait > 0:
            raise TooManyAttempts(wait)

    async def _check_password(
        self,
        client: str,
        username: str,
        password: str,
        credential: str,
        *,
        counted: bool = True,
    ) -> User | None:
        """The added user with this password; a wrong one is counted.

        No lock is held while a password is checked. Requests with the same
        one, like the many of an application that starts, wait for the first.
        """

        if self.users is None:
            if counted:
                self.throttle.failed(client, username, credential)
            return None
        key = self._fingerprint(username.casefold(), password)
        while True:
            if counted:
                self._require_no_wait(client, credential)
            known, user = self.users.known_password(username, password)
            if known:
                if user is None and counted:
                    self.throttle.failed(client, username, credential)
                return user
            with self._checks_lock:
                running = self._checks.get(key)
                if running is None:
                    if counted:
                        wait = self.throttle.begin(client, credential)
                        if wait > 0:
                            raise TooManyAttempts(wait)
                    started = _PASSWORD_THREADS.submit(
                        self._run_check,
                        key,
                        client,
                        username,
                        password,
                        credential,
                        counted,
                    )
                    self._checks[key] = started
            # Shielded: whoever hangs up has still made an attempt.
            if running is None:
                return await asyncio.shield(asyncio.wrap_future(started))
            await asyncio.wait([asyncio.shield(asyncio.wrap_future(running))])

    def _run_check(
        self,
        key: str,
        client: str,
        username: str,
        password: str,
        credential: str,
        counted: bool,
    ) -> User | None:
        user = None
        try:
            user = self.users.check_password(username, password)
            return user
        finally:
            if counted:
                self.throttle.finish(
                    client,
                    failed=user is None,
                    account=username,
                    credential=credential,
                )
            with self._checks_lock:
                self._checks.pop(key, None)

    def create_owner_session(self, *, remember: bool, now: int | None = None) -> str:
        """A session of the first administrator."""

        return self._new_session({}, remember=remember, now=now)

    def create_session(
        self, *, remember: bool, user: User, now: int | None = None
    ) -> str:
        """A session of ``user``, whose stamp must be the one that was checked."""

        if user.id == OWNER_ID:
            return self.create_owner_session(remember=remember, now=now)
        account = {
            "username": user.username,
            "user": user.id,
            "stamp": user.session_stamp,
        }
        return self._new_session(account, remember=remember, now=now)

    def _new_session(
        self, account: dict[str, Any], *, remember: bool, now: int | None
    ) -> str:
        if not self.configured:
            raise RuntimeError("Tankarr authentication is not configured")
        issued_at = int(time.time() if now is None else now)
        lifetime = _REMEMBERED_SESSION_SECONDS if remember else _SESSION_SECONDS
        payload = {
            "username": self.settings.auth_username,
            "issued_at": issued_at,
            "expires_at": issued_at + lifetime,
            "nonce": secrets.token_urlsafe(18),
            **account,
        }
        encoded = _urlsafe_encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        signature = hmac.new(
            self._signing_key(), encoded.encode("ascii"), hashlib.sha256
        ).digest()
        token = f"{encoded}.{_urlsafe_encode(signature)}"
        connection = self._sessions()
        try:
            with connection:
                connection.execute(
                    "DELETE FROM sessions WHERE expires_at <= ?", (issued_at,)
                )
                connection.execute(
                    "INSERT INTO sessions(digest, expires_at) VALUES (?, ?)",
                    (self._token_digest(token), payload["expires_at"]),
                )
        finally:
            connection.close()
        return token

    def validate_session(self, token: str | None, *, now: int | None = None) -> bool:
        return self.session_user(token, now=now) is not None

    def session_user(
        self, token: str | None, *, now: int | None = None
    ) -> Principal | None:
        """The user of a session, with the role the account has now."""

        payload = self._session_payload(token, now=now)
        if payload is None:
            return None
        if "user" not in payload:
            # The first administrator, also in sessions from before accounts.
            same_name = compare_digest(
                str(payload.get("username") or "").encode("utf-8"),
                str(self.settings.auth_username or "").encode("utf-8"),
            )
            return self.owner() if same_name else None
        user = self.users.get(payload["user"]) if self.users else None
        if (
            user is None
            or user.disabled
            or user.id == OWNER_ID
            or not compare_digest(
                str(payload.get("stamp") or "").encode("utf-8"),
                user.session_stamp.encode("utf-8"),
            )
        ):
            return None
        return user.principal()

    def _session_payload(
        self, token: str | None, *, now: int | None
    ) -> dict[str, Any] | None:
        """What a genuine, current and not logged-out session says."""

        if not token or not self.configured:
            return None
        encoded, separator, supplied_signature = token.partition(".")
        if not separator or not encoded or not supplied_signature:
            return None
        if len(encoded) > 4096 or len(supplied_signature) > 256:
            return None
        try:
            expected_signature = hmac.new(
                self._signing_key(), encoded.encode("ascii"), hashlib.sha256
            ).digest()
            decoded_signature = _urlsafe_decode(supplied_signature)
            payload = json.loads(_urlsafe_decode(encoded))
        except (binascii.Error, UnicodeDecodeError, ValueError, json.JSONDecodeError):
            return None
        if not hmac.compare_digest(decoded_signature, expected_signature):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            issued_at = int(payload["issued_at"])
            expires_at = int(payload["expires_at"])
        except (KeyError, TypeError, ValueError):
            return None
        current = int(time.time() if now is None else now)
        if issued_at > current + _MAX_CLOCK_SKEW_SECONDS or expires_at <= current:
            return None
        if expires_at - issued_at not in {
            _SESSION_SECONDS,
            _REMEMBERED_SESSION_SECONDS,
        }:
            return None
        # Never resurrect a logged-out token if storage is missing/unreadable.
        try:
            connection = sqlite3.connect(
                f"{self.session_path.resolve().as_uri()}?mode=ro", uri=True, timeout=5
            )
            try:
                known = connection.execute(
                    "SELECT 1 FROM sessions WHERE digest = ? AND expires_at > ?",
                    (self._token_digest(token), current),
                ).fetchone()
                return payload if known is not None else None
            finally:
                connection.close()
        except (sqlite3.Error, OSError):
            return None

    def api_key(self) -> str:
        """The installation's API key, created on first use and kept on disk.

        Other applications send it in the ``X-Api-Key`` header instead of the
        login. It is independent of the password, so changing the password
        does not break every integration, and it can be regenerated on its
        own when it leaks.
        """

        if self._api_key is None:
            with self._api_key_lock:
                if self._api_key is None:
                    stored = _read_secret(self.api_key_path, 2 * _API_KEY_BYTES)
                    key = stored.decode("ascii", "replace").strip() if stored else ""
                    if not _API_KEY_PATTERN.match(key):
                        key = secrets.token_hex(_API_KEY_BYTES)
                        _write_secret(self.api_key_path, f"{key}\n".encode("ascii"))
                    self._api_key = key
        return self._api_key

    def regenerate_api_key(self) -> str:
        """Replace the API key; the previous one stops working at once."""

        with self._api_key_lock:
            key = secrets.token_hex(_API_KEY_BYTES)
            _write_secret(self.api_key_path, f"{key}\n".encode("ascii"))
            self._api_key = key
        return key

    def api_key_valid(self, presented: str | None) -> bool:
        if not presented:
            return False
        return compare_digest(
            presented.strip().encode("utf-8"), self.api_key().encode("ascii")
        )

    def calendar_feed_authenticated(self, scope: Scope) -> bool:
        """The feed's key opens one address, for reading only."""

        if (
            scope.get("method") not in {"GET", "HEAD"}
            or route_path(scope) != CALENDAR_FEED_PATH
        ):
            return False
        return self.calendar_feed_key.valid(_query_key(scope))

    def release_push_authenticated(self, scope: Scope) -> bool:
        """The limited key opens exactly one route, with one method."""

        if scope.get("method") != "POST" or route_path(scope) != RELEASE_PUSH_PATH:
            return False
        headers = Headers(scope=scope)
        return self.release_push_key.valid(
            headers.get(API_KEY_HEADER) or bearer_token(headers.get("authorization"))
        )

    def trusted_proxy(self, address: str) -> bool:
        peer = _ip(address)
        if peer is None:
            return False
        return any(peer in network for network in self.settings.trusted_proxy_networks)

    def client_is_local(self, scope: Scope) -> bool:
        """Whether the request comes from the operator's own network.

        A proxy Tankarr trusts speaks for the client it forwards. Forwarding
        headers from an address Tankarr does not trust make the client
        unknowable, so nobody is local then: a proxy on the LAN must not turn
        the whole internet into local addresses. When uvicorn already resolved
        the chain (FORWARDED_ALLOW_IPS), the peer is the forwarded client.
        """

        peer = client_address(scope)
        forwarded = forwarded_clients(Headers(scope=scope))
        if not forwarded:
            return is_local_address(peer)
        if self.trusted_proxy(peer):
            # Walk right to left past the proxies Tankarr trusts: the first
            # address that is not one of them is the client. Anything a
            # client prepended to spoof a local address sits further left
            # and is never reached. A chain of trusted proxies only, or an
            # unparseable entry, fails closed.
            for entry in reversed(forwarded):
                if _ip(entry) is None:
                    return False
                if not self.trusted_proxy(entry):
                    return is_local_address(entry)
            return False
        # Untrusted peer: the only believable chain is the one uvicorn
        # already resolved, where the peer itself is the rightmost entry.
        # A spoofed entry naming the peer further left proves nothing.
        peer_ip = _ip(peer)
        return bool(
            peer_ip is not None
            and _ip(forwarded[-1]) == peer_ip
            and is_local_address(peer)
        )

    async def authenticate(self, scope: Scope) -> Principal | None:
        """The user behind a request, or None when it needs a sign-in.

        A wrong password or key is counted. Raises ``TooManyAttempts``.
        """

        client = client_address(scope)
        if self._calendar_feed_opened(scope, client):
            # Before a password that came with it: that would be a guess whose
            # answer nobody counts.
            return self.owner(frozenset({"calendar"}))
        headers = Headers(scope=scope)
        authorization = headers.get("authorization")
        api_key = headers.get(API_KEY_HEADER)
        if not (authorization or api_key):
            return self.identify(scope)
        claimed = basic_credentials(authorization)
        account = claimed[0] if claimed is not None else ""
        credential = self._fingerprint(authorization, api_key)
        try:
            principal = self.limited_user(scope)
        except RefusedCredential as refused:
            if refused.guess:
                self._require_no_wait(client, credential)
                self.throttle.failed(client, account, credential)
            self._log_refused(client, account)
            return None
        if principal is not None:
            return principal
        self._require_no_wait(client, credential)
        principal = self._recognised(scope)
        if principal is not None:
            return principal
        let_in = self._let_in_by_address(scope)
        if claimed is not None:
            user = await self._check_password(
                client, *claimed, credential, counted=let_in is None
            )
            if user is not None:
                return user.principal()
        elif let_in is None and (api_key or bearer_token(authorization)):
            # A wrong key is guessed like a wrong password: same backoff.
            self.throttle.failed(client, credential=credential)
        else:
            return let_in
        if let_in is None:
            self._log_refused(client, account)
        return let_in

    def loggable_name(self, typed: str) -> str:
        """A typed user name for the log, only when an account has it.

        Anything else may be a password or a key in the wrong field.
        """

        name = typed[:256]
        known = same_name(name, self.settings.auth_username) or (
            self.users is not None and self.users.name_taken(name)
        )
        return repr(name[:64]) if known else "(unknown name)"

    def _log_refused(self, client: str, account: str) -> None:
        if account:
            logger.warning(
                "Authentication failed for account %s from %s",
                self.loggable_name(account),
                client,
            )
        else:
            logger.warning("Authentication failed with an API key from %s", client)

    def _calendar_feed_opened(self, scope: Scope, client: str) -> bool:
        if (
            route_path(scope) != CALENDAR_FEED_PATH
            or self.calendar_throttle.retry_after(client) > 0
            or not self.calendar_feed_authenticated(scope)
        ):
            return False
        self.calendar_throttle.succeeded(client)
        return True

    def limited_user(self, scope: Scope) -> Principal | None:
        """The user of a limited key. Raises ``RefusedCredential``."""

        for recognise in self.limited_credentials:
            principal = recognise(scope)
            if principal is not None:
                return principal
        return None

    def identify(self, scope: Scope) -> Principal | None:
        """The user behind a request without a password of an added account."""

        if self.configured:
            try:
                principal = self.limited_user(scope)
            except RefusedCredential:
                return None
            if principal is not None:
                return principal
        return self.signed_in_user(scope)

    def signed_in_user(self, scope: Scope) -> Principal | None:
        """Like ``identify``, but limited keys do not count."""

        if not self.configured:
            return self.owner()
        return self._recognised(scope) or self._let_in_by_address(scope)

    def _recognised(self, scope: Scope) -> Principal | None:
        """The user of a session, or the first administrator's login or key."""

        headers = Headers(scope=scope)
        if self.method == "forms":
            # First: a signed-in user is themselves, at home too, and cannot
            # try another user's password without the throttle noticing.
            principal = self.session_user(self._session_cookie(headers.get("cookie")))
            if principal is not None:
                return principal
        claimed = basic_credentials(headers.get("authorization"))
        if claimed is not None and self._first_administrators_login(*claimed):
            return self.owner()
        if self.api_key_valid(
            headers.get(API_KEY_HEADER) or bearer_token(headers.get("authorization"))
        ):
            return self.owner()
        return None

    def _let_in_by_address(self, scope: Scope) -> Principal | None:
        """Without a login, whoever is trusted by address is the first
        administrator, as they were before there were more accounts."""

        if is_opds_path(route_path(scope)):
            # A reader app sends its key only when it is asked for one. Let in
            # without asking, it would show everything to whoever has a limit.
            return None
        if route_path(scope).startswith(READER_APP_PATH) and (
            self.method == "external" or Headers(scope=scope).get("authorization")
        ):
            # The proxy lets the app through without its own sign-in, so an
            # address that vouches for everything else proves nothing here.
            # Nor may a refused login become the first administrator's: the app
            # of a user with a content limit would then show everything.
            return None
        if not self.settings.auth_required_for_local and self.client_is_local(scope):
            return self.owner()
        if self.method == "external" and self.trusted_proxy(client_address(scope)):
            return self.owner()
        return None

    def request_authenticated(self, scope: Scope) -> bool:
        return self.signed_in_user(scope) is not None

    def status(self, scope: Scope) -> dict[str, Any]:
        user = scope_principal(scope)
        authenticated = user is not None
        username = (user.username or None) if user else None
        if authenticated and self.method == "external":
            headers = Headers(scope=scope)
            for name in REMOTE_USER_HEADERS:
                value = (headers.get(name) or "").strip()
                if value:
                    username = value[:200]
                    break
        return {
            "configured": self.configured,
            "method": self.method,
            "authenticated": authenticated,
            "username": username,
            **({"role": user.role} if user else {}),
        }

    def _signing_key(self) -> bytes:
        # A random secret keeps a captured cookie from being an offline
        # password oracle; mixing in the password still ends every session
        # when the password changes.
        if self._signing_secret is None:
            with self._signing_secret_lock:
                if self._signing_secret is None:
                    self._signing_secret = _load_signing_secret(
                        self.signing_secret_path
                    )
        password = (self.settings.auth_password or "").encode("utf-8")
        # Deciding differently who is the first administrator ends sessions too.
        roles = (self.settings.oidc_admin_groups, self.settings.oidc_owner_subjects)
        mapping = b"\0" + json.dumps(roles).encode("utf-8") if any(roles) else b""
        return hmac.new(
            self._signing_secret,
            b"tankarr-session-v2\0" + password + mapping,
            hashlib.sha256,
        ).digest()

    def oidc_state_signing_key(self) -> str:
        return _urlsafe_encode(
            hmac.new(
                self._signing_key(), b"tankarr-oidc-state", hashlib.sha256
            ).digest()
        )

    @staticmethod
    def _session_cookie(raw_cookie: str | None) -> str | None:
        if not raw_cookie or len(raw_cookie) > 16384:
            return None
        parsed = SimpleCookie()
        try:
            parsed.load(raw_cookie)
        except CookieError:
            return None
        morsel = parsed.get(SESSION_COOKIE)
        return morsel.value if morsel is not None else None


def _public_forms_asset(path: str) -> bool:
    return (
        path == "/"
        or path.startswith("/assets/")
        or path
        in {
            "/favicon.ico",
            "/favicon.svg",
            "/manifest.webmanifest",
        }
    )


class AuthenticationMiddleware:
    """Protect Tankarr with Basic auth or an internal forms session."""

    def __init__(self, app: ASGIApp, *, manager: AuthenticationManager) -> None:
        self.app = app
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = route_path(scope)
        if scope["type"] == "websocket":
            principal = None
            if not self.manager.configured:
                principal = self.manager.owner()
            else:
                with suppress(TooManyAttempts):
                    principal = await self.manager.authenticate(scope)
            if principal is None:
                await send({"type": "websocket.close", "code": 1008})
                return
            set_principal(scope, principal)
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http" and path == LOGIN_PATH:
            # The only public route that reads a body: keep it small.
            length = Headers(scope=scope).get("content-length")
            if scope.get("method") == "POST" and (
                length is None
                or not length.isdigit()
                or int(length) > _MAX_LOGIN_BODY_BYTES
            ):
                await JSONResponse(
                    {"detail": "Login request body is missing or too large"},
                    status_code=413,
                    headers={"Cache-Control": "no-store"},
                )(scope, receive, send)
                return
        if scope["type"] == "http" and not self.manager.configured:
            set_principal(scope, self.manager.owner())
            await self.app(scope, receive, send)
            return
        if (
            scope["type"] != "http"
            or path in PUBLIC_HEALTHCHECK_PATHS
            or (path in PUBLIC_AUTH_PATHS and path != STATUS_PATH)
            or (
                self.manager.method in {"forms", "external"}
                and scope.get("method") in {"GET", "HEAD"}
                and _public_forms_asset(path)
            )
        ):
            await self.app(scope, receive, send)
            return

        try:
            principal = await self.manager.authenticate(scope)
        except TooManyAttempts as exc:
            await too_many_attempts(exc.retry_after)(scope, receive, send)
            return
        # The status page answers everybody, but a password or key sent to it
        # is throttled and counted like anywhere else.
        if principal is not None or path == STATUS_PATH:
            set_principal(scope, principal)
            await self.app(scope, receive, send)
            return

        if (
            path == CALENDAR_FEED_PATH
            and scope.get("method") in {"GET", "HEAD"}
            and _query_key(scope)
        ):
            client = client_address(scope)
            wait = self.manager.calendar_throttle.retry_after(client)
            if wait > 0:
                await too_many_attempts(wait)(scope, receive, send)
                return
            self.manager.calendar_throttle.failed(client)
            logger.warning("Calendar feed refused: wrong key from %s", client)

        headers = {"Cache-Control": "no-store"}
        if self.manager.method == "basic" or is_opds_path(path):
            headers["WWW-Authenticate"] = 'Basic realm="Tankarr", charset="UTF-8"'
        response = JSONResponse(
            {"detail": "Authentication required"},
            status_code=401,
            headers=headers,
        )
        await response(scope, receive, send)


def _same_origin_request(headers: Headers) -> bool:
    """Whether a browser sent this request from Tankarr's own pages.

    Browsers label every request with ``Sec-Fetch-Site`` (older ones only with
    ``Origin``); API clients such as curl or scripts send neither and are
    authenticated on their own. A form or script on another site, including
    another application on the same host under a different port, is refused
    before it can change anything with the user's session or cached login.
    """

    fetch_site = headers.get("sec-fetch-site")
    if fetch_site is not None:
        return fetch_site.strip().casefold() in {"same-origin", "none"}
    origin = headers.get("origin")
    if origin is None:
        return True
    try:
        origin_host = urlsplit(origin.strip()).netloc.casefold()
    except ValueError:
        return False
    if not origin_host:
        return False
    hosts = {
        value.split(",")[0].strip().casefold()
        for value in (headers.get("host"), headers.get("x-forwarded-host"))
        if value
    }
    return origin_host in hosts


class CrossOriginProtectionMiddleware:
    """Refuse state-changing requests that another site makes a browser send."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] == "http"
            and scope.get("method") not in SAFE_METHODS
            and not _same_origin_request(Headers(scope=scope))
        ):
            await JSONResponse(
                {"detail": "Cross-origin request refused"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)


SECURITY_HEADERS: tuple[tuple[bytes, bytes], ...] = (
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"same-origin"),
    (b"cross-origin-opener-policy", b"same-origin"),
    (
        b"content-security-policy",
        b"frame-ancestors 'none'; base-uri 'self'; object-src 'none'",
    ),
)
_SECURITY_HEADER_NAMES = frozenset(name for name, _ in SECURITY_HEADERS)


class SecurityHeadersMiddleware:
    """Headers that stop framing, MIME sniffing and referrer leaks."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = [
                    (name, value)
                    for name, value in message.get("headers", [])
                    if name.lower() not in _SECURITY_HEADER_NAMES
                ]
                message = {**message, "headers": [*headers, *SECURITY_HEADERS]}
            await send(message)

        await self.app(scope, receive, send_with_headers)


_TAKES_ACCESS_AWAY = re.compile(
    r"DELETE /api/auth/keys/[0-9]+|(DELETE|PATCH) /api/users/[0-9]+"
)


class RestoreSafetyMiddleware:
    """A restored installation is inspectable but cannot resume old work."""

    def __init__(self, app: ASGIApp, *, settings: Settings) -> None:
        self.app, self.settings = app, settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = route_path(scope)
        inspections = {
            "/api/system/preflight",
            "/api/acquisition/preview",
            "/api/library/list/preview",
            "/api/library/repair/preview",
            "/api/system/backup",
        }
        # A backup may bring back somebody who was removed since. Routes with
        # a choice, like a changed account, check it themselves.
        takes_access_away = _TAKES_ACCESS_AWAY.fullmatch(
            f"{scope.get('method')} {path}"
        )
        if (
            scope["type"] == "http"
            and self.settings.restored_safe_mode
            and not takes_access_away
            and scope.get("method") not in {"GET", "HEAD", "OPTIONS"}
            and path not in PUBLIC_AUTH_PATHS
            and path not in inspections
            and not (
                path.startswith("/api/system/backups/") and path.endswith("/verify")
            )
        ):
            await JSONResponse(
                {
                    "detail": "Restored safe mode: inspect storage and configuration, then restart with TANKARR_RESTORED_SAFE_MODE=false to enable changes"
                },
                status_code=409,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)
