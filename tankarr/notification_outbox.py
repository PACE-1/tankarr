"""Notifications that wait: for a second try, or for one user's own channel.

``Notifier`` still sends the installation's events at once. What a channel
does not accept is kept here and tried again. Messages for one user are only
written here, in the transaction that causes them, and sent by ``run``.

A user names their own channel, so Tankarr never requests an address that a
user typed: an ntfy topic goes to the one server the administrator chose, and
a Discord webhook is reduced to its number and token and rebuilt.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import httpx

from tankarr import USER_AGENT
from tankarr.http import async_client
from tankarr.notify import (
    PRIORITY_NUMBERS,
    Channel,
    Notification,
    Notifier,
    describe_failure,
    discord_message,
)

if TYPE_CHECKING:
    from tankarr.config import Settings
    from tankarr.database import Database

logger = logging.getLogger(__name__)

OUTBOX_TABLES = """
CREATE TABLE IF NOT EXISTS notification_outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- Whose own channel; null for a channel of the installation.
    user_id INTEGER REFERENCES user_account(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    notification TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_notification_outbox_user
    ON notification_outbox(user_id);
CREATE TABLE IF NOT EXISTS user_notification (
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    channel TEXT NOT NULL,
    address TEXT NOT NULL,
    events TEXT NOT NULL,
    PRIMARY KEY (user_id, channel)
);
"""

POLL_SECONDS = 15.0
#: After one minute, one, two, four ... about two hours in all.
MAX_ATTEMPTS = 8
#: Nobody needs a message that is a day late.
STALE_SECONDS = 86_400
#: A dead channel must not fill the database.
MAX_WAITING = 200
PERSONAL_EVENTS = ("approved", "declined", "available")
_NTFY_TOPIC = re.compile(r"[A-Za-z0-9_-]{8,64}")
_DISCORD = re.compile(
    r"https://(?:discord|discordapp)\.com/api/webhooks/(\d{5,25}/[A-Za-z0-9_-]{20,100})/?"
)


class NtfyTopic(Channel):
    name = "ntfy"
    label = "ntfy"

    @staticmethod
    def address(value: str) -> str:
        if not _NTFY_TOPIC.fullmatch(value):
            raise ValueError(
                "An ntfy topic has 8 to 64 letters, digits, dashes or underscores"
            )
        return value

    async def send(
        self, client: httpx.AsyncClient, address: str, notification: Notification
    ) -> httpx.Response:
        return await client.post(
            self.settings.personal_ntfy_url.rstrip("/"),
            json={
                "topic": self.address(address),
                "title": notification.title,
                "message": notification.message,
                "tags": list(notification.tags),
                "priority": PRIORITY_NUMBERS["default"],
            },
        )


class DiscordWebhook(Channel):
    name = "discord"
    label = "Discord"

    @staticmethod
    def address(value: str) -> str:
        match = _DISCORD.fullmatch(value)
        if match is None:
            raise ValueError(
                "Paste the whole address of a Discord webhook "
                "(https://discord.com/api/webhooks/...)"
            )
        return match[1]

    async def send(
        self, client: httpx.AsyncClient, address: str, notification: Notification
    ) -> httpx.Response:
        return await client.post(
            f"https://discord.com/api/webhooks/{address}",
            json={**discord_message(notification), "allowed_mentions": {"parse": []}},
        )


class NotificationOutbox:
    def __init__(self, settings: Settings, database: Database, notifier: Notifier):
        self.settings = settings
        self.database = database
        self.notifier = notifier
        self.personal = {
            channel.name: channel(settings) for channel in (NtfyTopic, DiscordWebhook)
        }
        notifier.on_failure = self.put

    # ----------------------------------------------------------- one user

    def channels(self, user_id: int) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            rows = {
                row["channel"]: row
                for row in connection.execute(
                    "SELECT channel, address, events FROM user_notification "
                    "WHERE user_id=?",
                    (user_id,),
                )
            }
        return [
            {
                "channel": name,
                "configured": name in rows,
                # The end of it, to tell two apart: the address is a secret.
                "hint": f"…{rows[name]['address'][-4:]}" if name in rows else None,
                "events": json.loads(rows[name]["events"])
                if name in rows
                else list(PERSONAL_EVENTS),
            }
            for name in self.personal
        ]

    def set_channel(
        self, user_id: int, name: str, address: str | None, events: Iterable[str]
    ) -> None:
        """``address``: None keeps the stored one, an empty one removes it."""

        chosen = json.dumps(
            [event for event in PERSONAL_EVENTS if event in set(events)]
        )
        if address is not None and (address := address.strip()):
            address = self.personal[name].address(address)
        with self.database.connect() as connection:
            if address is None:
                connection.execute(
                    "UPDATE user_notification SET events=? WHERE user_id=? AND channel=?",
                    (chosen, user_id, name),
                )
                return
            # What still waited was meant for the old address.
            connection.execute(
                "DELETE FROM notification_outbox WHERE user_id=? AND channel=?",
                (user_id, name),
            )
            if not address:
                connection.execute(
                    "DELETE FROM user_notification WHERE user_id=? AND channel=?",
                    (user_id, name),
                )
                return
            connection.execute(
                "INSERT INTO user_notification (user_id, channel, address, events) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(user_id, channel) DO UPDATE SET "
                "address=excluded.address, events=excluded.events",
                (user_id, name, address, chosen),
            )

    def tell(self, user_id: int, notification: Notification) -> None:
        """Write a message for one user to each channel that wants the event."""

        if not self.settings.personal_notifications:
            return
        for channel in self.channels(user_id):
            if channel["configured"] and notification.event in channel["events"]:
                self.put(channel["channel"], notification, user_id=user_id, delay=0)

    # ------------------------------------------------------------ sending

    def put(
        self,
        channel: str,
        notification: Notification,
        *,
        user_id: int | None = None,
        delay: float = 60,
    ) -> None:
        with self.database.connect() as connection:
            [waiting] = connection.execute(
                "SELECT COUNT(*) FROM notification_outbox "
                "WHERE channel=? AND user_id IS ?",
                (channel, user_id),
            ).fetchone()
            if waiting >= MAX_WAITING:
                logger.warning("Too many %s notifications wait; one is lost", channel)
                return
            connection.execute(
                "INSERT INTO notification_outbox "
                "(user_id, channel, notification, next_attempt_at) VALUES (?, ?, ?, ?)",
                (user_id, channel, json.dumps(asdict(notification)), _in(delay)),
            )

    async def run(self) -> None:
        while True:
            try:
                await self.deliver_due()
            except Exception:  # noqa: BLE001 - the next pass repeats it
                logger.warning("Sending the notifications failed", exc_info=True)
            await asyncio.sleep(POLL_SECONDS)

    async def deliver_due(self) -> None:
        rows = await asyncio.to_thread(self._due)
        for row in rows:
            try:
                await self._deliver(row)
            except Exception as exc:  # noqa: BLE001 - tried again later
                await asyncio.to_thread(self._postpone, row, describe_failure(exc))
            else:
                await asyncio.to_thread(self._forget, row["id"])

    def _due(self) -> list[dict[str, Any]]:
        with self.database.connect() as connection:
            # From before a long stop or out of a restored backup.
            connection.execute(
                "DELETE FROM notification_outbox WHERE next_attempt_at<?",
                (_in(-STALE_SECONDS),),
            )
            return [
                dict(row)
                for row in connection.execute(
                    "SELECT waiting.*, personal.address FROM notification_outbox "
                    "AS waiting LEFT JOIN user_notification AS personal "
                    "ON personal.user_id=waiting.user_id "
                    "AND personal.channel=waiting.channel "
                    "WHERE next_attempt_at<=? ORDER BY waiting.id LIMIT 50",
                    (_in(0),),
                )
            ]

    async def _deliver(self, row: Mapping[str, Any]) -> None:
        stored = json.loads(row["notification"])
        notification = Notification(**{**stored, "tags": tuple(stored["tags"])})
        if row["user_id"] is None:
            channel = self.notifier.channel(row["channel"])
            if channel is not None and channel.configured:
                await channel.deliver(notification)
        elif row["address"] and self.settings.personal_notifications:
            await self.send_personal(row["channel"], row["address"], notification)

    async def send_personal(
        self, name: str, address: str, notification: Notification
    ) -> None:
        async with async_client(
            timeout=10, follow_redirects=False, headers={"User-Agent": USER_AGENT}
        ) as client:
            response = await self.personal[name].send(client, address, notification)
            response.raise_for_status()

    async def test(self, user_id: int, name: str) -> bool:
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT address FROM user_notification WHERE user_id=? AND channel=?",
                (user_id, name),
            ).fetchone()
        if row is None:
            raise KeyError(name)
        try:
            await self.send_personal(
                name,
                row["address"],
                Notification(
                    "test",
                    "Tankarr",
                    "Your notifications arrive here.",
                    tags=("books",),
                ),
            )
        except httpx.HTTPError as exc:
            logger.info("A personal test message failed (%s)", describe_failure(exc))
            return False
        return True

    def _postpone(self, row: Mapping[str, Any], reason: str) -> None:
        attempts = row["attempts"] + 1
        if attempts >= MAX_ATTEMPTS:
            logger.warning(
                "Gave up on a %s notification after %d attempts (%s)",
                row["channel"],
                attempts,
                reason,
            )
            self._forget(row["id"])
            return
        with self.database.connect() as connection:
            connection.execute(
                "UPDATE notification_outbox SET attempts=?, next_attempt_at=? WHERE id=?",
                (attempts, _in(60 * 2 ** (attempts - 1)), row["id"]),
            )

    def _forget(self, notification_id: int) -> None:
        try:
            with self.database.connect() as connection:
                connection.execute(
                    "DELETE FROM notification_outbox WHERE id=?", (notification_id,)
                )
        except sqlite3.Error:
            # Better twice than never; the next pass sends it again.
            logger.warning("A sent notification was not removed", exc_info=True)


def _in(seconds: float) -> str:
    return (datetime.now(UTC) + timedelta(seconds=seconds)).isoformat()
