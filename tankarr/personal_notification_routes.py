"""``/api/notifications``: where one user wants to hear about their requests.

Off until an administrator turns it on. A user sees and changes only their
own addresses, and a stored address is never sent back.
"""

from __future__ import annotations

import time
from collections import OrderedDict
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, ConfigDict, Field

from tankarr.access import CurrentUser
from tankarr.config import Settings
from tankarr.notification_outbox import PERSONAL_EVENTS, NotificationOutbox

ChannelName = Literal["ntfy", "discord"]
TEST_SECONDS = 30


class PersonalChannel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Null keeps the stored address, an empty one removes the channel.
    address: str | None = Field(default=None, max_length=300)
    events: Annotated[
        list[Literal["approved", "declined", "available"]], Field(max_length=10)
    ] = list(PERSONAL_EVENTS)


def register_personal_notification_routes(
    app: FastAPI, settings: Settings, outbox: NotificationOutbox
) -> None:
    last_tests: OrderedDict[int, float] = OrderedDict()

    def allowed() -> None:
        if not settings.personal_notifications:
            raise HTTPException(409, "Personal notifications are turned off")

    def own(user_id: int):
        enabled = settings.personal_notifications
        return {
            "enabled": enabled,
            "ntfy_server": settings.personal_ntfy_url if enabled else None,
            "channels": outbox.channels(user_id) if enabled else [],
        }

    @app.get("/api/notifications")
    def personal_notifications(user: CurrentUser):
        return own(user.user_id)

    @app.put("/api/notifications/{channel}")
    def set_personal_notification(
        channel: ChannelName, body: PersonalChannel, user: CurrentUser
    ):
        allowed()
        try:
            outbox.set_channel(user.user_id, channel, body.address, body.events)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        return own(user.user_id)

    @app.post("/api/notifications/{channel}/test")
    async def test_personal_notification(channel: ChannelName, user: CurrentUser):
        allowed()
        now = time.monotonic()
        if now - last_tests.get(user.user_id, -TEST_SECONDS) < TEST_SECONDS:
            raise HTTPException(429, "Wait half a minute before the next test")
        last_tests[user.user_id] = now
        last_tests.move_to_end(user.user_id)
        while len(last_tests) > 1000:
            last_tests.popitem(last=False)
        try:
            return {"ok": await outbox.test(user.user_id, channel)}
        except KeyError as exc:
            raise HTTPException(404, "This channel is not set up") from exc
