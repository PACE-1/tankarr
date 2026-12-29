"""What an administrator allows a requester: how much, and without asking.

A limit counts what the user asked for in a rolling period, in titles or in
volumes. A declined or withdrawn request gives its share back. ``check`` runs
in the transaction that stores the request, so requests sent at the same
moment are counted one after the other.
"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from tankarr.database import Database

RULE_TABLE = """
CREATE TABLE IF NOT EXISTS request_rule (
    user_id INTEGER PRIMARY KEY REFERENCES user_account(id) ON DELETE CASCADE,
    quota INTEGER,
    quota_unit TEXT NOT NULL DEFAULT 'titles',
    quota_days INTEGER NOT NULL DEFAULT 30,
    auto_approve INTEGER NOT NULL DEFAULT 0
);
"""

#: About how many chapters make a volume, for a work without a volume count.
_CHAPTERS_PER_VOLUME = 9


@dataclass(frozen=True, slots=True)
class Rule:
    #: None is no limit; 0 allows nothing.
    quota: int | None = None
    quota_unit: Literal["titles", "volumes"] = "titles"
    quota_days: int = 30
    auto_approve: bool = False


class QuotaReached(ValueError):
    """The message is for the user. ``left``: what the limit still allows,
    so a smaller wish may fit where this one did not."""

    def __init__(self, message: str, left: int = 0):
        super().__init__(message)
        self.left = left


def wish_size(scope: str, volumes: tuple[int, ...], work: Mapping[str, Any]) -> int:
    """How many volumes a wish counts for. What is not published yet counts
    as one, and so does a series whose length nobody knows."""

    if scope == "volumes":
        return len(volumes)
    if scope == "future":
        return 1
    try:
        if work.get("volume_count"):
            return max(1, math.ceil(float(work["volume_count"])))
        chapters = float(work.get("chapter_count") or 0)
    except (TypeError, ValueError, OverflowError):
        return 1
    return max(1, math.ceil(chapters / _CHAPTERS_PER_VOLUME))


class RequestRules:
    def __init__(self, database: Database) -> None:
        self.database = database

    def all(self) -> dict[int, Rule]:
        with self.database.connect() as connection:
            return {
                row["user_id"]: _rule(row)
                for row in connection.execute("SELECT * FROM request_rule")
            }

    def get(self, user_id: int) -> Rule:
        with self.database.connect() as connection:
            return _rule(
                connection.execute(
                    "SELECT * FROM request_rule WHERE user_id=?", (user_id,)
                ).fetchone()
            )

    def set(self, user_id: int, rule: Rule) -> None:
        with self.database.write_snapshot(), self.database.connect() as connection:
            connection.execute(
                "INSERT INTO request_rule VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(user_id) DO UPDATE SET quota=excluded.quota, "
                "quota_unit=excluded.quota_unit, quota_days=excluded.quota_days, "
                "auto_approve=excluded.auto_approve",
                (
                    user_id,
                    rule.quota,
                    rule.quota_unit,
                    rule.quota_days,
                    rule.auto_approve,
                ),
            )
            if not rule.auto_approve:
                # One that still waits for the catalogue is asked about again.
                connection.execute(
                    "UPDATE title_request SET automatic=0 "
                    "WHERE user_id=? AND state='pending'",
                    (user_id,),
                )

    def left(self, user_id: int) -> dict[str, Any] | None:
        """The limit of a user and what is left of it; None without one."""

        rule = self.get(user_id)
        if rule.quota is None:
            return None
        since = (datetime.now(UTC) - timedelta(days=rule.quota_days)).isoformat()
        with self.database.connect() as connection:
            [titles, volumes] = connection.execute(
                "SELECT COUNT(*), COALESCE(SUM(size), 0) FROM title_request "
                "WHERE user_id=? AND created_at>? AND state!='declined' AND size>0",
                (user_id, since),
            ).fetchone()
        used = volumes if rule.quota_unit == "volumes" else titles
        return {
            "limit": rule.quota,
            "unit": rule.quota_unit,
            "days": rule.quota_days,
            "left": max(0, rule.quota - used),
        }

    def check(self, user_id: int, size: int) -> None:
        """Raises ``QuotaReached`` when ``size`` more volumes are too much."""

        quota = self.left(user_id)
        if quota is None:
            return
        needed = size if quota["unit"] == "volumes" else 1
        if needed > quota["left"]:
            unit = quota["unit"] if needed != 1 else quota["unit"].removesuffix("s")
            period = "1 day" if quota["days"] == 1 else f"{quota['days']} days"
            raise QuotaReached(
                f"This asks for {needed} {unit}. You have {quota['left']} of "
                f"{quota['limit']} left for {period}",
                left=int(quota["left"]),
            )


def _rule(row: sqlite3.Row | None) -> Rule:
    if row is None:
        return Rule()
    return Rule(
        row["quota"], row["quota_unit"], row["quota_days"], bool(row["auto_approve"])
    )
