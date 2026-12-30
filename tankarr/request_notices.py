"""What people hear about requests.

Everything here goes through ``NotificationOutbox``, in the transaction that
causes it, and only when somebody turned it on: administrators through the
channels of the installation, a requester through their own. A requester's
message holds the title, the answer and the reason, and nothing else.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from tankarr.catalogue import catalogue_id
from tankarr.content_limit import title_allowed
from tankarr.notify import Notification

if TYPE_CHECKING:
    from tankarr.notification_outbox import NotificationOutbox

#: Asking and withdrawing in a loop must not flood the administrators.
NOTICES_PER_HOUR = 30


class RequestNotices:
    def __init__(self, outbox: NotificationOutbox) -> None:
        self.outbox = outbox
        self.settings = outbox.settings
        self._sent: dict[int, deque[float]] = {}
        self._lock = threading.Lock()

    def administrators(self, row: Mapping[str, Any]) -> None:
        """A new request, or one that could not be approved automatically."""

        if not self.settings.ntfy_on_request_created or self._too_many(row["user_id"]):
            return
        name = row["username"] or self.settings.auth_username or "Administrator"
        wanted = {
            "all": "the whole series",
            "future": "new releases",
            "volumes": "volumes "
            + ", ".join(str(volume) for volume in row["volumes"][:20])
            + (" …" if len(row["volumes"]) > 20 else ""),
        }[row["scope"]]
        if row["state"] == "failed":
            answer = "It could not be approved automatically and needs your answer."
        elif row["automatic"]:
            answer = "It is approved automatically."
        else:
            answer = "It waits for your answer."
        title = str(row["work"]["title"])[:200]
        notification = Notification(
            "request_created",
            f"Request — {title}",
            f"{name[:100]} asks for {wanted} [{row['language']}]. {answer}",
            tags=("books", "raised_hand"),
            data={
                "title": title,
                "title_id": catalogue_id(row["external_id"]),
                "user": name,
                "scope": row["scope"],
                "volumes": row["volumes"],
                "language": row["language"],
                "state": row["state"],
            },
        )
        for channel in self.outbox.notifier.wanting(notification.event):
            self.outbox.put(channel.name, notification, delay=0)

    def reading_list(self, user_id: int, name: str, count: int) -> None:
        """One message for all the requests a reading list made."""

        if not self.settings.ntfy_on_request_created or self._too_many(user_id):
            return
        notification = Notification(
            "request_created",
            "Requests from a reading list",
            f"{name[:100]} asks for {count} titles of their AniList list.",
            tags=("books", "raised_hand"),
            data={"user": name, "count": count},
        )
        for channel in self.outbox.notifier.wanting(notification.event):
            self.outbox.put(channel.name, notification, delay=0)

    def requester(self, row: Mapping[str, Any], event: str) -> None:
        """``event``: ``approved``, ``declined``, ``part`` or ``complete``."""

        if row["user_disabled"] or not title_allowed(
            row["content_limit"],
            row["external_id"],
            row["work"].get("content_rating"),
        ):
            return
        title = str(row["work"]["title"])[:200]
        heading, text = {
            "approved": ("Request approved", "It will be in the library soon."),
            "declined": ("Request declined", row["reason"]),
            "part": ("Ready to read", "The first part of your request is here."),
            "complete": ("Ready to read", "Everything you asked for is here."),
        }[event]
        self.outbox.tell(
            row["user_id"],
            Notification(
                "available" if event in {"part", "complete"} else event,
                heading,
                f"{title}\n{text}".strip(),
            ),
        )

    def _too_many(self, user_id: int) -> bool:
        now = time.monotonic()
        with self._lock:
            sent = self._sent.setdefault(user_id, deque(maxlen=NOTICES_PER_HOUR))
            if len(sent) == NOTICES_PER_HOUR and now - sent[0] < 3600:
                return True
            sent.append(now)
            return False
