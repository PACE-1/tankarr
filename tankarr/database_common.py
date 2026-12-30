"""What the parts of the database class share: small helpers without any SQL.

Import these from here inside a ``database_*`` module. ``tankarr.database``
imports those modules, so they cannot import from it.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, datetime

# Books adopted in place from a read-only library. Their rows are owned
# (downloaded=1) but record no library_path: the file belongs to a folder
# Tankarr never writes to, and every managed-file operation leaves them out.
ADOPTED_PROVIDER = "adopted"


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _canonical_local_text(value: object) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return " ".join(normalized.split())


def _search_text(value: object) -> str:
    """Text without case and accents, for operator searches."""

    decomposed = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()


def _title_order(value: object) -> str:
    """Sort key that puts "Series 2" before "Series 10"."""

    return re.sub(r"\d+", lambda match: match[0].zfill(12), _search_text(value))
