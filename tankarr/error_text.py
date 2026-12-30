"""What an error says to a person."""

from __future__ import annotations

import zipfile
import zlib

import httpx

from tankarr.import_limits import DAMAGED_FILE, ImportLimitError


def failure_text(exc: BaseException) -> str:
    """``<exception type>: <what happened and what to do>``.

    A timeout or a dropped connection often carries no text of its own, and
    "ReadTimeout: " tells nobody anything. The type stays in front: stored
    failures are told apart by it. A file that cannot be imported needs none:
    what is wrong with it is said in full.
    """

    if isinstance(exc, (zipfile.BadZipFile, zlib.error)):
        return DAMAGED_FILE
    if isinstance(exc, ImportLimitError) and str(exc).strip():
        return str(exc).strip()
    detail = str(exc).strip()
    if not detail:
        if isinstance(exc, (httpx.TimeoutException, TimeoutError)):
            detail = "the server did not answer in time. Try again later"
        elif isinstance(exc, (httpx.ConnectError, ConnectionRefusedError)):
            detail = "the server cannot be reached. Check the network and try again"
        elif isinstance(exc, (httpx.TransportError, ConnectionError)):
            detail = "the connection was cut off. Try again"
        elif isinstance(exc, MemoryError):
            detail = "this host ran out of memory"
        else:
            detail = "no reason was given. The application logs can say more"
    return f"{type(exc).__name__}: {detail}"
