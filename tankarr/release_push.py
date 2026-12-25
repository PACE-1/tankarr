"""Releases announced by another tool, judged like any other release.

A push names a release; it is not told what to download from where. Only a
magnet link is taken from it. Anything else is looked up in Prowlarr by its
name, so the key of the pushing tool cannot make Tankarr or a download client
fetch an address of its choice.
"""

from __future__ import annotations

import asyncio
import logging
import re
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from tankarr.redaction import redact_secrets
from tankarr.release_decision import (
    Decision,
    TitleRules,
    corroborated_titles,
    decide_for_series,
    judge_slots,
)
from tankarr.slot_history import record_judgements
from tankarr.torrent_utils import magnet_info_hash

if TYPE_CHECKING:
    from tankarr.feed_sync import FeedSync

logger = logging.getLogger(__name__)

#: A read of the feed is over by then, or the caller tries again.
WAIT_SECONDS = 30.0
#: Group, year and format: an indexer need not match these word for word.
_BRACKETS = re.compile(r"\[[^\]]*\]|\([^)]*\)|\{[^}]*\}")


class PushedRelease(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=500)
    protocol: Literal["torrent", "usenet"] = "torrent"
    magnet_url: str | None = Field(default=None, max_length=8192)
    indexer: str = Field(default="", max_length=200)
    size_bytes: int = Field(default=0, ge=0)
    #: Whoever announces a torrent is seeding it.
    seeders: int = Field(default=1, ge=0)
    publish_at: str | None = Field(default=None, max_length=100)

    @field_validator("magnet_url")
    @classmethod
    def only_a_magnet(cls, value: str | None) -> str | None:
        if value:
            magnet_info_hash(value)
        return value or None

    def as_release(self) -> dict[str, Any]:
        return {
            "id": "",
            "provider": "prowlarr",
            "protocol": self.protocol,
            "title": self.title,
            "indexer": self.indexer,
            "size_bytes": self.size_bytes,
            "seeders": self.seeders,
            "publish_at": self.publish_at,
        }


class ReleasePushBusy(RuntimeError):
    """Another automatic grab is under way; the same push can be sent again."""


class ReleasePush:
    def __init__(self, feed: FeedSync):
        self.feed = feed
        self.monitor = feed.monitor
        self.torrents = feed.torrents
        self.database = feed.database

    async def push(self, pushed: PushedRelease) -> dict[str, Any]:
        """Judge the release, take it when it is wanted, and say why or why not."""

        self.monitor.service.assert_mutations_allowed()
        # Not beside a read of the feed: both could fill the same slot.
        try:
            await asyncio.wait_for(self.feed.lock.acquire(), WAIT_SECONDS)
        except TimeoutError as exc:
            raise ReleasePushBusy("The indexers' feed is being read") from exc
        try:
            return await self._push(pushed)
        finally:
            self.feed.lock.release()

    async def _push(self, pushed: PushedRelease) -> dict[str, Any]:
        entries = await self.feed.wanted_entries()
        index = await asyncio.to_thread(self.feed.index, entries)
        release = pushed.as_release()
        refused: list[tuple[str, Decision]] = []
        accepted: list[tuple[str, Decision]] = []
        for manga_id in sorted(index.lookup(pushed.title)):
            decision, _books, _chapter = await self._judge(
                manga_id, entries[manga_id], release
            )
            (accepted if decision.accepted else refused).append((manga_id, decision))
        if len(accepted) > 1:
            return _answer("rejected", "more than one wanted series has this name")
        if not accepted:
            if not refused:
                return _answer("rejected", "no wanted series has this name")
            manga_id, decision = refused[0]
            return _answer("rejected", *decision.reasons, manga_id=manga_id)
        manga_id, decision = accepted[0]
        if manga_id in self.monitor.hunting:
            raise ReleasePushBusy("This series is being searched")
        try:
            found = await self._obtain(manga_id, pushed)
        except (ValueError, RuntimeError) as exc:
            return _failed(manga_id, exc)
        if manga_id in self.monitor.hunting:
            raise ReleasePushBusy("This series is being searched")
        if found is None:
            return _answer(
                "rejected",
                "wanted, but no indexer in Prowlarr offers it under this name",
                manga_id=manga_id,
            )
        if found.get("download"):
            return _answer("rejected", "tried before", manga_id=manga_id)
        pending = self.torrents.pending
        if pending is not None and pending.dropped(manga_id, found):
            return _answer(
                "rejected", "dropped from the waiting releases", manga_id=manga_id
            )
        # What the indexer says of it counts, not what the push said.
        decision, books, chapter = await self._judge(manga_id, entries[manga_id], found)
        if not decision.accepted:
            return _answer("rejected", *decision.reasons, manga_id=manga_id)
        try:
            grabbed = await self.feed.take(
                manga_id, found, books, chapter, origin="pushed"
            )
        except Exception as exc:  # noqa: BLE001 - told to the caller
            return _failed(manga_id, exc)
        return _answer(
            "grabbed" if grabbed else "waiting", *decision.reasons, manga_id=manga_id
        )

    async def _judge(
        self, manga_id: str, entry: dict[str, Any], release: dict[str, Any]
    ) -> tuple[Decision, tuple[int, ...], str | None]:
        wanted, offers = await asyncio.to_thread(self.feed.series, manga_id, entry)
        rules = TitleRules.from_settings(self.monitor.settings, wanted.profile)
        if refusal := rules.refusal(release):
            return Decision(False, (refusal,)), (), None
        release = rules.apply(release)
        await asyncio.to_thread(
            record_judgements, self.database, manga_id, judge_slots([release], wanted)
        )
        return decide_for_series(
            release,
            wanted,
            corroborated=corroborated_titles([release, *offers], wanted),
        )

    async def _obtain(
        self, manga_id: str, pushed: PushedRelease
    ) -> dict[str, Any] | None:
        """The release in a form that can be grabbed."""

        if pushed.magnet_url:
            info_hash = magnet_info_hash(pushed.magnet_url)
            release = {
                **pushed.as_release(),
                "id": f"push-{info_hash}",
                "info_hash": info_hash,
                "download_ref": pushed.magnet_url,
                "language": "en",
                "category": "Pushed release",
                "source_url": "",
            }
            return self.torrents.prepare(manga_id, [release])[0]
        found = await self.torrents.search(
            manga_id,
            _BRACKETS.sub(" ", pushed.title).strip() or pushed.title,
            limit=75,
            _include_download_ref=True,
            sources=("prowlarr",),
        )
        name = " ".join(pushed.title.casefold().split())
        return next(
            (
                item
                for item in found["results"]
                if " ".join(str(item["title"]).casefold().split()) == name
                and str(item.get("protocol") or "torrent") == pushed.protocol
            ),
            None,
        )


def _answer(status: str, *reasons: str, manga_id: str | None = None) -> dict[str, Any]:
    return {
        "status": status,
        "accepted": status in {"grabbed", "waiting"},
        "reasons": list(reasons),
        "manga_id": manga_id,
    }


def _failed(manga_id: str, exc: Exception) -> dict[str, Any]:
    reason = redact_secrets(f"{type(exc).__name__}: {exc}")[:200]
    logger.warning("Pushed release not grabbed: %s", reason)
    return _answer("failed", reason, manga_id=manga_id)


__all__ = ["PushedRelease", "ReleasePush", "ReleasePushBusy"]
