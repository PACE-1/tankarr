"""Whose fault a failed download is: this host, the source, or the release.

Only a ``release`` failure says anything about the release itself, so only
that one may keep it out of automatic selection.
"""

from __future__ import annotations

import errno
import re
import sqlite3
from collections.abc import Iterator
from datetime import timedelta

import httpx

from tankarr.archive import ImportDurabilityError, StagedFileChanged
from tankarr.providers.base import (
    RETRYABLE_STATUS_CODES,
    ProviderRequestError,
    ProviderUnavailableError,
)
from tankarr.source_circuit import source_outage

LOCAL = "local"
SERVICE = "service"
RELEASE = "release"
# A local fault that outlived its retries, or that no retry can fix.
REVIEW = "review"

# A source that refused or garbled a request may have been down in a way its
# error did not say. Such a block ends after this time; a file that was
# fetched and proved bad stays blocked.
OUTAGE_BLOCK = timedelta(days=7)
OUTAGE_BLOCK_CODES = frozenset(
    {"ProviderRequestError", "StaleSuwayomiIdentity", "HTTPStatusError"}
)

# Every download would meet these, so they pause the queue.
_PAUSING_ERRNOS = frozenset(
    {
        errno.ENOSPC,
        errno.EDQUOT,
        errno.EROFS,
        errno.ESTALE,
        errno.ENOTCONN,
        errno.ENODEV,
    }
)
_DATABASE_FAULT = re.compile(
    r"locked|busy|disk is full|disk i/o|unable to open|readonly", re.IGNORECASE
)


class LibraryUnavailable(RuntimeError):
    pass


class LibraryRootUnavailable(LibraryUnavailable):
    """An additional library folder is not there; the others still work."""


class UnsafeLibraryPath(ValueError):
    pass


def _chain(exc: BaseException) -> Iterator[BaseException]:
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def disk_full(exc: BaseException) -> bool:
    return any(
        isinstance(item, OSError) and item.errno in {errno.ENOSPC, errno.EDQUOT}
        for item in _chain(exc)
    )


def pauses_downloads(exc: BaseException) -> bool:
    """True for a full disk, a missing library or an unusable database."""

    return any(
        (
            isinstance(item, LibraryUnavailable)
            and not isinstance(item, LibraryRootUnavailable)
        )
        or (isinstance(item, OSError) and item.errno in _PAUSING_ERRNOS)
        or (
            isinstance(item, sqlite3.OperationalError)
            and _DATABASE_FAULT.search(str(item)) is not None
        )
        for item in _chain(exc)
    )


def failure_scope(exc: BaseException) -> str:
    if pauses_downloads(exc):
        return LOCAL
    if isinstance(exc, httpx.HTTPStatusError):
        retryable = exc.response.status_code in RETRYABLE_STATUS_CODES
        return SERVICE if retryable else RELEASE
    if isinstance(exc, ProviderRequestError):
        if (
            isinstance(exc, ProviderUnavailableError)
            or exc.transient
            or exc.status_code in RETRYABLE_STATUS_CODES
            or (
                exc.status_code is None
                and isinstance(exc.__cause__, ProviderUnavailableError)
            )
        ):
            return SERVICE
        return RELEASE
    if (
        isinstance(exc, (httpx.TransportError, TimeoutError, ConnectionError))
        or getattr(exc, "transient", False) is True
    ):
        return SERVICE
    if isinstance(
        exc,
        (
            LibraryUnavailable,
            UnsafeLibraryPath,
            StagedFileChanged,
            ImportDurabilityError,
            sqlite3.Error,
            MemoryError,
            FileExistsError,
            FileNotFoundError,
            PermissionError,
        ),
    ):
        return LOCAL
    # A damaged image also raises OSError, but without an error number.
    if isinstance(exc, OSError) and exc.errno is not None:
        return LOCAL
    return RELEASE


def needs_person(exc: BaseException) -> bool:
    """A local fault that comes back until somebody looks at the files."""

    return isinstance(exc, (UnsafeLibraryPath, FileExistsError))


# Failures as they were stored: "<exception type>: <detail>".
_STORED_LOCAL = re.compile(
    r"(?:LibraryUnavailable|LibraryRootUnavailable|ImportDurabilityError|PermissionError): "
    r"|OSError: \[Errno \d+\]"
    r"|OperationalError: .*(?:locked|busy|disk is full|disk i/o|unable to open|readonly)",
    re.IGNORECASE,
)
_STORED_OUTAGE = re.compile(
    r"(?:ProviderUnavailableError|TransportError|ConnectError|ConnectTimeout|ReadTimeout"
    r"|ReadError|WriteError|WriteTimeout|PoolTimeout|RemoteProtocolError|ProxyError"
    r"|TimeoutError|TimeoutException): ",
)


_SABNZBD_LOCAL = re.compile(
    r"disk is full|disk full|write error|no space left|permission denied",
    re.IGNORECASE,
)


def sabnzbd_local_fault(message: str) -> bool:
    """SABnzbd's own storage failed: the same NZB works once that is fixed."""

    return message.startswith("SABnzbd: ") and bool(_SABNZBD_LOCAL.search(message))


def stored_failure_blames_no_release(reason: object) -> bool:
    """True when a stored reason is clearly a local fault or an outage."""

    text = str(reason or "")
    if (
        _STORED_LOCAL.match(text)
        or _STORED_OUTAGE.match(text)
        or sabnzbd_local_fault(text)
    ):
        return True
    return text.startswith("ProviderRequestError: Suwayomi ") and source_outage(text)


class SourceUnreachable(ValueError):
    """A catalogue is down or out of quota: the same call can work later."""
