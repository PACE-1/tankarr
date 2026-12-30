"""User accounts: the first administrator and everybody added later.

The first administrator (``OWNER_ID``) signs in with the login from Settings,
the environment or the generated one; that login is not stored here. Its row
only gives personal data something to belong to. It cannot be removed,
disabled or demoted, so an installation never loses its last administrator.

All accounts are kept in memory: they are read on every request, and only this
class writes them.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import re
import secrets
import sqlite3
import threading
import unicodedata
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

from tankarr.access import OWNER_ID, Principal, Role
from tankarr.content_limit import CONTENT_LIMITS

if TYPE_CHECKING:
    from tankarr.database import Database

logger = logging.getLogger(__name__)

USER_TABLES = f"""
CREATE TABLE IF NOT EXISTS user_account (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    username TEXT NOT NULL COLLATE NOCASE,
    role TEXT NOT NULL,
    content_limit TEXT,
    disabled INTEGER NOT NULL DEFAULT 0,
    password_hash TEXT,
    identity TEXT UNIQUE,
    session_stamp TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_login_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_user_account_local_name
    ON user_account(username) WHERE kind='local';
CREATE TABLE IF NOT EXISTS api_key (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    scopes TEXT NOT NULL,
    digest TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_api_key_user ON api_key(user_id);
INSERT OR IGNORE INTO user_account
    (id, kind, username, role, session_stamp, created_at)
    VALUES ({OWNER_ID}, 'owner', '', 'admin', '',
            strftime('%Y-%m-%dT%H:%M:%f+00:00', 'now'));
"""

#: How a user's limited key begins (``api_keys.py``).
USER_KEY_PREFIX = "tk_"
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}
_MAX_CHECKED = 256
#: An identity provider tells nothing when it removes somebody. So what works
#: without a sign-in, like keys, ends this long after the last one.
CONFIRMED_DAYS = 30


def confirmed_since() -> str:
    """The oldest last sign-in that still counts, as it is stored."""

    return (datetime.now(UTC) - timedelta(days=CONFIRMED_DAYS)).isoformat()


def clean_text(value: str, limit: int) -> str:
    """Text from a user without control or direction characters."""

    kept = "".join(
        " " if character in "\r\n\t" else character
        for character in value
        if character in "\r\n\t" or unicodedata.category(character)[0] != "C"
    )
    return " ".join(kept.split())[:limit]


def same_name(one: str | None, other: str | None) -> bool:
    """Whether two user names would be taken for the same.

    Wider than the sign-in, which only ignores case: spaces and the Unicode
    forms of a letter cannot be seen either.
    """

    first, second = (
        " ".join(unicodedata.normalize("NFKC", name or "").casefold().split())
        for name in (one, other)
    )
    return bool(first) and first == second


#: Cyrillic and Greek letters that look like a Latin one, in small letters. Some
#: only do so as a capital, which ``casefold`` has already turned into these.
_LOOKALIKES = str.maketrans(
    "авеікмнорсѕтухјһԁԛԝӏαβεηικμνορτυχζϲϳı",
    "abeikmhopcstyxjhdqwlabehikmnoptuxzcji",
)


def _shape(name: str) -> str:
    text = " ".join(unicodedata.normalize("NFKC", name).casefold().split())
    return text.translate(_LOOKALIKES)


def looks_like(one: str, other: str) -> bool:
    """Whether a reader could take one shown name for the other.

    Wider than ``same_name``: letters of another alphabet count as well.
    """

    return bool(_shape(one)) and _shape(one) == _shape(other)


class UserError(ValueError):
    """A change to an account that is not allowed; the message is for the admin."""


@dataclass(frozen=True, slots=True)
class User:
    id: int
    #: ``owner``, ``local`` (password kept here) or ``oidc``.
    kind: Literal["owner", "local", "oidc"]
    username: str
    role: Role
    content_limit: str | None
    disabled: bool
    password_hash: str | None
    #: Changes whenever every session of this user has to end.
    session_stamp: str
    created_at: str
    last_login_at: str | None

    @property
    def active(self) -> bool:
        """Whether something may be done for this user while they are away."""

        if self.disabled:
            return False
        return self.kind != "oidc" or (self.last_login_at or "") >= confirmed_since()

    def principal(self) -> Principal:
        return Principal(
            user_id=self.id,
            username=self.username,
            role=self.role,
            # Administrators set the limits; one on their own account is moot.
            content_limit=None if self.role is Role.ADMIN else self.content_limit,
        )


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode("utf-8"), salt=salt, **_SCRYPT)
    return "scrypt${n}${r}${p}${salt}${digest}".format(
        **_SCRYPT,
        salt=base64.b64encode(salt).decode("ascii"),
        digest=base64.b64encode(digest).decode("ascii"),
    )


def password_matches(password: str, stored: str) -> bool:
    try:
        name, n, r, p, salt, digest = stored.split("$")
        if name != "scrypt":
            return False
        actual = hashlib.scrypt(
            password.encode("utf-8"),
            salt=base64.b64decode(salt),
            n=int(n),
            r=int(r),
            p=int(p),
        )
        return hmac.compare_digest(actual, base64.b64decode(digest))
    except (ValueError, binascii.Error):
        return False


# Compared when no such user exists, so that the answer takes equally long.
_NO_PASSWORD = hash_password(secrets.token_urlsafe(16))


class UserStore:
    def __init__(self, database: Database) -> None:
        self.database = database
        self._lock = threading.Lock()
        self._users: dict[int, User] = {}
        # Basic authentication repeats the password with every request, and a
        # proxy may add a header of its own; remember the answer under a keyed
        # digest instead of computing scrypt each time.
        self._checked: OrderedDict[bytes, tuple[str, bool]] = OrderedDict()
        self._checked_lock = threading.Lock()
        self._checked_key = secrets.token_bytes(32)
        #: Called after an account was removed, for what is not in the database.
        self.on_delete: list[Callable[[], None]] = []
        self._load()

    def _load(self) -> None:
        with self.database.connect() as connection:
            rows = connection.execute("SELECT * FROM user_account").fetchall()
        self._users = {
            row["id"]: User(
                id=row["id"],
                kind=row["kind"],
                username=row["username"],
                role=Role(row["role"]),
                content_limit=row["content_limit"],
                disabled=bool(row["disabled"]),
                password_hash=row["password_hash"],
                session_stamp=row["session_stamp"],
                created_at=row["created_at"],
                last_login_at=row["last_login_at"],
            )
            for row in rows
        }

    def get(self, user_id: int) -> User | None:
        return self._users.get(user_id)

    def first_administrator(self) -> User:
        return self._users[OWNER_ID]

    def list(self) -> list[User]:
        return sorted(self._users.values(), key=lambda user: user.id)

    def _login(self, username: str, password: str) -> tuple[User | None, str, bytes]:
        """The local user of a name, the hash to compare with, and its cache key."""

        wanted = username.casefold()
        user = next(
            (
                item
                for item in self._users.values()
                if item.kind == "local" and item.username.casefold() == wanted
            ),
            None,
        )
        stored = (user.password_hash if user else None) or _NO_PASSWORD
        text = f"{wanted}\0{password}".encode("utf-8", "replace")
        return user, stored, hmac.new(self._checked_key, text, hashlib.sha256).digest()

    def name_taken(self, username: str | None) -> bool:
        """Whether an account that signs in with a password has this name.

        The names from an identity provider are only shown and do not count.
        """

        return any(
            user.kind == "local" and same_name(user.username, username)
            for user in list(self._users.values())
        )

    def shares_login(self, username: str, password: str) -> bool:
        """Whether this is also the login of an added account, blocked or not.

        Slow only when an account has this name.
        """

        user, stored, key = self._login(username, password)
        if user is None:
            return False
        known = self._checked.get(key)
        if known is not None and known[0] == stored:
            return known[1]
        self.check_password(username, password)
        known = self._checked.get(key)
        return known[1] if known is not None else password_matches(password, stored)

    def known_password(self, username: str, password: str) -> tuple[bool, User | None]:
        """Whether the answer needs no computing, and the answer itself."""

        if not any(user.kind == "local" for user in self._users.values()):
            return True, None
        user, stored, key = self._login(username, password)
        known = self._checked.get(key)
        if known is None or known[0] != stored:
            return False, None
        matches = known[1] and user is not None and not user.disabled
        return True, user if matches else None

    def check_password(self, username: str, password: str) -> User | None:
        """The enabled local user with this name and password. Slow on purpose."""

        known, user = self.known_password(username, password)
        if known:
            return user
        _user, stored, key = self._login(username, password)
        matches = password_matches(password, stored)
        with self._checked_lock:
            self._checked[key] = stored, matches
            while len(self._checked) > _MAX_CHECKED:
                self._checked.popitem(last=False)
        # The account as it is now: it may have changed in the meantime.
        user, still_stored, _key = self._login(username, password)
        if not matches or user is None or user.disabled or still_stored != stored:
            return None
        return user

    def create_local(
        self,
        username: str,
        password: str,
        *,
        role: Role = Role.REQUESTER,
        content_limit: str | None = None,
    ) -> User:
        username = username.strip()
        if not username:
            raise UserError("Enter a user name")
        if ":" in username:
            raise UserError("Enter a user name without a colon")
        if self.name_taken(username):
            raise UserError("Another user has this name")
        return self._write(
            "INSERT INTO user_account (kind, username, role, content_limit, "
            "password_hash, session_stamp, created_at) "
            "VALUES ('local', :username, :role, :content_limit, :password_hash, "
            ":stamp, :now)",
            username=username,
            role=role,
            content_limit=_limit(content_limit),
            password_hash=hash_password(password),
        )

    def _unlike_others(self, username: str, user_id: int | None) -> str:
        """The name, with a number when another account is shown under it.

        An account keeps the number it has, so that it does not change its name
        with every sign-in.
        """

        others = {_shape(user.username) for user in self.list() if user.id != user_id}
        current = self._users[user_id].username if user_id is not None else ""
        numbered = re.fullmatch(re.escape(username) + r" \(\d+\)", current)
        if numbered and _shape(current) not in others:
            return current
        name, number = username, 1
        while _shape(name) in others:
            number += 1
            name = f"{username} ({number})"
        return name

    def oidc_user(self, identity: str, username: str, *, role: Role | None) -> User:
        """The account of a provider identity, created as a requester at first.

        ``role`` is what the provider's groups say; None leaves the role to
        the administrator.
        """

        username = clean_text(username, 200) or "OpenID Connect"
        if any(
            user.kind == "local" and looks_like(user.username, username)
            for user in self.list()
        ):
            # Never shown under the name of an account with a password: the
            # two would be mistaken for one person in lists and logs.
            username = f"{username[:180]} (OpenID Connect)"
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT id FROM user_account WHERE identity=?", (identity,)
            ).fetchone()
        username = self._unlike_others(username, row["id"] if row else None)
        if row is None:
            return self._write(
                "INSERT INTO user_account (kind, username, role, identity, "
                "session_stamp, created_at, last_login_at) "
                "VALUES ('oidc', :username, :role, :identity, :stamp, :now, :now)",
                username=username,
                role=role or Role.REQUESTER,
                identity=identity,
            )
        user = self._users[row["id"]]
        if user.username != username or (role is not None and user.role != role):
            user = self.update(user.id, username=username, role=role or user.role)
        return user

    def provider_refused(self, identity: str) -> None:
        """The provider no longer lets this identity in: end what it has here.

        The account stays, and everything works again after a new sign-in, so a
        mistake at the provider blocks nobody for good.
        """

        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT id, username FROM user_account WHERE identity=?", (identity,)
            ).fetchone()
        if row is not None:
            self._write(
                "UPDATE user_account SET last_login_at=NULL, session_stamp=:stamp "
                "WHERE id=:id",
                id=row["id"],
            )
            logger.warning(
                "The identity provider no longer lets %r in: their sessions and "
                "keys do not work until they can sign in again",
                row["username"],
            )

    def update(self, user_id: int, **changes: Any) -> User:
        """Change an account. A new role or password, or disabling the account,
        ends all its sessions; a new content limit applies to the next request."""

        user = self._existing(user_id)
        if user.kind == "owner":
            raise UserError("The first administrator cannot be changed here")
        if "password" in changes:
            if user.kind != "local":
                raise UserError("This user signs in with OpenID Connect")
            changes["password_hash"] = hash_password(changes.pop("password"))
        if "content_limit" in changes:
            changes["content_limit"] = _limit(changes["content_limit"])
        changes = {
            name: value
            for name, value in changes.items()
            if getattr(user, name) != value
        }
        if not changes:
            return user
        assignments = [f"{name}=:{name}" for name in changes]
        if changes.keys() & {"role", "disabled", "password_hash"}:
            assignments.append("session_stamp=:stamp")
        return self._write(
            f"UPDATE user_account SET {', '.join(assignments)} WHERE id=:id",
            id=user_id,
            **changes,
        )

    def delete(self, user_id: int) -> None:
        """Remove an account with its bookmarks and settings; its sessions end."""

        if self._existing(user_id).kind == "owner":
            raise UserError("The first administrator cannot be deleted")
        with self._lock:
            with self.database.connect() as connection:
                connection.execute("DELETE FROM user_account WHERE id=?", (user_id,))
            self._load()
        for forget in self.on_delete:
            forget()

    def signed_in(self, user_id: int) -> None:
        try:
            self._write(
                "UPDATE user_account SET last_login_at=:now WHERE id=:id", id=user_id
            )
        except (KeyError, sqlite3.Error):
            logger.warning("The time of a sign-in was not saved", exc_info=True)

    def _existing(self, user_id: int) -> User:
        user = self._users.get(user_id)
        if user is None:
            raise KeyError(user_id)
        return user

    def _write(self, statement: str, **values: Any) -> User:
        from tankarr.database import utc_now

        values = {"now": utc_now(), "stamp": secrets.token_urlsafe(18), **values}
        with self._lock:
            try:
                with self.database.connect() as connection:
                    cursor = connection.execute(statement, values)
            except sqlite3.IntegrityError as exc:
                raise UserError("Another user has this name") from exc
            self._load()
            return self._existing(values.get("id") or cursor.lastrowid)


def _limit(value: str | None) -> str | None:
    if value is not None and value not in CONTENT_LIMITS:
        raise UserError(f"Unknown content limit: {value}")
    return value
