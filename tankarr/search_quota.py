"""How many searches Tankarr may send to the indexers in a day.

Indexers with a small daily limit answer nothing once it is spent. The
operator can keep Tankarr under it: automatic searches then stop and are
repeated later, and what a person searches for is counted but never refused.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

logger = logging.getLogger(__name__)

STATE_SETTING = "__runtime_indexer_searches"
#: The window of an indexer's limit: the last 24 hours, counted by the hour.
WINDOW = timedelta(hours=24)

_by_hand: ContextVar[bool] = ContextVar("searching_by_hand", default=False)


@contextmanager
def searching_by_hand() -> Iterator[None]:
    """A person waits for the searches in this block."""

    token = _by_hand.set(True)
    try:
        yield
    finally:
        _by_hand.reset(token)


class SearchQuota:
    def __init__(self, database: Any, settings: Any) -> None:
        self.database = database
        self.settings = settings
        self._hours: dict[str, int] | None = None

    @property
    def limit(self) -> int:
        """Searches per day; 0 is no limit."""

        return int(self.settings.prowlarr_daily_searches)

    def take(self) -> bool:
        """Count one search, or say that an automatic one has to wait."""

        if not self.limit:
            return True
        now = datetime.now(UTC)
        hours = self._recent(now)
        if sum(hours.values()) >= self.limit and not _by_hand.get():
            return False
        hour = now.replace(minute=0, second=0, microsecond=0).isoformat()
        hours[hour] = hours.get(hour, 0) + 1
        try:
            self.database.save_setting(STATE_SETTING, json.dumps(hours))
        except sqlite3.Error:
            logger.warning("Could not store the number of indexer searches")
        return True

    def _recent(self, now: datetime) -> dict[str, int]:
        if self._hours is None:
            try:
                stored = self.database.get_setting_overrides().get(STATE_SETTING)
                self._hours = {
                    str(hour): int(count)
                    for hour, count in json.loads(stored or "{}").items()
                }
            except (AttributeError, TypeError, ValueError):
                self._hours = {}
        # An hour counts until its last minute is a day ago.
        since = (now - WINDOW - timedelta(hours=1)).isoformat()
        self._hours = {
            hour: count for hour, count in self._hours.items() if hour > since
        }
        return self._hours
