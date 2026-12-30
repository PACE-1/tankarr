"""Pick up new releases from the indexers' own feed, minutes after posting.

The Wanted search asks a question per series, so it runs every few hours. The
feed is one question for the whole library: what is new since last time? Each
release is matched by its name against an index of the wanted titles and then
judged by the same rules as every other automatic grab.

What was read is remembered per indexer. A page that holds nothing known means
releases were missed in between: older pages are read until something known
turns up, and when nothing does, the wanted series are searched a few per
cycle instead. The cost of a cycle is bounded whatever the library holds.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Iterable
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from tankarr.database import Database, utc_now
from tankarr.error_text import failure_text
from tankarr.pending_releases import SlotFilled, grab_or_wait
from tankarr.prowlarr import FEED_PAGE_SIZE, ProwlarrClient
from tankarr.redaction import redact_secrets
from tankarr.release_decision import (
    Decision,
    RunClues,
    SeriesWanted,
    TitleRules,
    corroborated_titles,
    decide_for_series,
    judge_slots,
)
from tankarr.release_kind import title_tokens
from tankarr.release_upgrade import Held, decide_upgrade
from tankarr.series_summary import automatic_updates_paused
from tankarr.slot_history import record_judgements

if TYPE_CHECKING:
    from tankarr.monitor import ReleaseMonitor
    from tankarr.torrents import TorrentManager

logger = logging.getLogger(__name__)

FEED_STATE_SETTING = "__runtime_feed_sync"
#: Requests for one read of the feed, the first page included.
MAX_PAGES = 5
MAX_GRABS_PER_CYCLE = 10
#: Series searched per cycle while a gap is being made up for.
GAP_SEARCHES_PER_CYCLE = 3
MAX_BACKOFF_SECONDS = 6 * 3600


class WantedIndex:
    """Which wanted series a release name can be about.

    Looks up every run of words of the name, so the cost depends on the name
    and not on the number of series.
    """

    def __init__(self, titles: dict[str, Iterable[str]]):
        self._series: dict[tuple[str, ...], set[str]] = {}
        for manga_id, names in titles.items():
            for name in names:
                words = tuple(title_tokens(name))
                # Releases drop a leading "The".
                for form in {words, words[1:] if words[:1] == ("the",) else words}:
                    if form:
                        self._series.setdefault(form, set()).add(manga_id)
        self._longest = max(map(len, self._series), default=0)

    def lookup(self, release_name: str) -> set[str]:
        words = tuple(title_tokens(release_name))
        found: set[str] = set()
        for start in range(len(words)):
            for end in range(start + 1, min(start + self._longest, len(words)) + 1):
                found |= self._series.get(words[start:end], set())
        return found


class FeedSync:
    """Reads the feed on its own schedule; off until the operator enables it."""

    def __init__(
        self,
        database: Database,
        monitor: ReleaseMonitor,
        torrents: TorrentManager,
        prowlarr: ProwlarrClient,
    ):
        self.database = database
        self.monitor = monitor
        self.torrents = torrents
        self.prowlarr = prowlarr
        self.task: asyncio.Task | None = None
        self.running = False
        self.lock = asyncio.Lock()
        self._state: dict[str, Any] = {}
        try:
            stored = database.get_setting_overrides().get(FEED_STATE_SETTING)
            state = json.loads(stored) if stored else {}
            if isinstance(state, dict):
                self._state = state
        except (TypeError, ValueError):
            pass  # a corrupt memo is an empty memo

    @property
    def enabled(self) -> bool:
        settings = self.monitor.settings
        return bool(
            settings.feed_sync_enabled
            and settings.monitor_enabled
            and self.prowlarr.enabled
            and self.prowlarr.configured
        )

    async def start(self) -> None:
        if self.enabled and self.task is None:
            self.task = asyncio.create_task(self._run(), name="tankarr-feed-sync")

    async def stop(self) -> None:
        task, self.task = self.task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._seconds_until_due())
            try:
                await self.run_once()
            except Exception as exc:  # noqa: BLE001 - one outage is not a dead feed
                logger.warning(
                    "Feed sync failed: %s",
                    redact_secrets(failure_text(exc))[:300],
                )

    def _seconds_until_due(self) -> float:
        try:
            due = datetime.fromisoformat(str(self._state["next_at"]))
            return max(1.0, (due - datetime.now(UTC)).total_seconds())
        except (KeyError, TypeError, ValueError):
            return 1.0

    def status(self) -> dict[str, Any]:
        result = self._state.get("result") or {}
        notes = [
            f"{name} could not be read; its releases are picked up when it answers"
            for name in result.get("unavailable") or []
        ]
        return {
            "enabled": self.enabled,
            "running": self.running,
            "last_run_at": self._state.get("last_at"),
            "next_run_at": self._state.get("next_at") if self.enabled else None,
            "last_error": self._state.get("error") or "; ".join(notes) or None,
            "last_result": self._state.get("result"),
        }

    async def run_once(self) -> dict[str, Any]:
        """Read what is new, grab what is wanted, make up for what was missed."""

        async with self.lock:
            self.running = True
            interval = float(self.monitor.settings.feed_sync_interval_seconds)
            try:
                result = await self._sync()
                self._state.update(result=result, error=None, failures=0)
                return result
            except Exception as exc:
                # An indexer over its limit is not helped by asking again soon.
                failures = int(self._state.get("failures") or 0) + 1
                interval = max(
                    interval,
                    min(interval * 2 ** min(failures, 10), MAX_BACKOFF_SECONDS),
                )
                message = redact_secrets(failure_text(exc))[:300]
                self._state.update(error=message, failures=failures)
                raise
            finally:
                self.running = False
                self._state["last_at"] = utc_now()
                self._state["next_at"] = (
                    datetime.now(UTC) + timedelta(seconds=interval)
                ).isoformat()
                self.database.save_setting(
                    FEED_STATE_SETTING, json.dumps(self._state, separators=(",", ":"))
                )

    async def _sync(self) -> dict[str, Any]:
        self.monitor.service.assert_mutations_allowed()
        releases, seen, result = await self._read()
        entries = await self.wanted_entries()
        result.update(await self._grab_wanted(releases, entries))
        left = result.pop("left")
        result["upgrades"] = await self._grab_upgrades(
            releases,
            {*result.pop("claimed")},
            MAX_GRABS_PER_CYCLE - len(result["grabbed"]) - len(result["errors"]),
        )
        # Only now: a crash before this point reads the same releases again.
        await asyncio.to_thread(self.database.record_feed_releases, seen)
        if result["gaps"]:
            current = self._state.get("gap")
            if current:
                # A gap while the last one is still being caught up: finish
                # that list first, or the same first series are asked again
                # at every gap and the later ones never. The series already
                # asked are asked once more for the new gap afterwards.
                current.setdefault("again_at", utc_now())
            else:
                self._state["gap"] = {"at": utc_now(), "searched": []}
        elif left:
            # The next read may not reach back to them: searched for as well.
            gap = self._state.get("gap") or {"searched": list(entries)}
            self._state["gap"] = {
                "at": utc_now(),
                "searched": [item for item in gap["searched"] if item not in left],
            }
        result["gap_searches"] = await self._search_after_gap(entries)
        logger.info("Feed sync: %s", result)
        return result

    async def wanted_entries(self) -> dict[str, dict[str, Any]]:
        """The Wanted rows an automatic grab may fill, by series."""

        return {
            str(entry["manga"]["id"]): entry
            for entry in await asyncio.to_thread(self.monitor.service.list_wanted)
            if str(entry["manga"].get("preferred_language") or "") == "en"
            and not automatic_updates_paused(entry["manga"])
        }

    async def _read(
        self,
    ) -> tuple[list[dict[str, Any]], dict[int, list[str]], dict[str, Any]]:
        """The feed back to the last known release of every indexer."""

        known_indexers = await asyncio.to_thread(self.database.feed_indexers)
        releases: dict[str, dict[str, Any]] = {}
        seen: dict[int, list[str]] = {}
        names: dict[int, str] = {}
        unavailable: set[int] = set()
        gaps: set[int] = set()
        behind: set[int] | None = None  # every indexer, on the first page
        new = pages = 0
        while pages < MAX_PAGES and (behind is None or behind):
            try:
                page = await self.prowlarr.latest(
                    offset=pages * FEED_PAGE_SIZE, indexer_ids=behind
                )
            except Exception as exc:
                if behind is None:
                    raise
                logger.info("Feed page %s failed: %s", pages + 1, type(exc).__name__)
                break  # what is left in ``behind`` was not reached: a gap
            pages += 1
            names.update(page.indexers)
            for release in page.releases:
                releases.setdefault(str(release["info_hash"]), release)
            asked = set(page.indexers) if behind is None else behind
            behind = set()
            known = await asyncio.to_thread(self.database.known_feed_keys, page.keys)
            for indexer in asked:
                before = set(seen.get(indexer, ()))
                keys = [k for k in page.keys.get(indexer, []) if k not in before]
                fresh = [k for k in keys if (indexer, k) not in known]
                new += len(fresh)
                if indexer in page.unavailable:
                    unavailable.add(indexer)
                    if before:
                        gaps.add(indexer)
                    continue
                seen.setdefault(indexer, []).extend(keys)
                if indexer not in known_indexers:
                    continue  # its first read is where it starts from
                if len(fresh) < len(keys):
                    continue  # reached what the last read saw
                if keys:
                    behind.add(indexer)
                elif before:
                    gaps.add(indexer)  # it has no older page to offer
        gaps |= behind or set()
        return (
            list(releases.values()),
            seen,
            {
                "releases": len(releases),
                "new": new,
                "requests": pages,
                "gaps": sorted(names[item] for item in gaps),
                "unavailable": sorted(names[item] for item in unavailable),
            },
        )

    async def _grab_wanted(
        self, releases: list[dict[str, Any]], entries: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        index = await asyncio.to_thread(self.index, entries)
        matches: dict[str, list[dict[str, Any]]] = {}
        rules: dict[str, TitleRules] = {}
        for release in releases:
            for manga_id in index.lookup(str(release["title"])):
                if manga_id not in rules:
                    rules[manga_id] = TitleRules.from_settings(
                        self.monitor.settings,
                        self.database.profile_for(entries[manga_id]["manga"]),
                    )
                if rules[manga_id].refusal(release) is None:
                    matches.setdefault(manga_id, []).append(
                        rules[manga_id].apply(release)
                    )

        accepted: dict[str, list[tuple[Decision, dict[str, Any]]]] = {}
        wanted: dict[str, SeriesWanted] = {}
        vouched: dict[str, frozenset[str]] = {}
        clues: dict[str, RunClues] = {}
        takers: dict[str, set[str]] = {}
        for manga_id, candidates in matches.items():
            if manga_id in self.monitor.hunting:
                continue  # its own search is running and sees these too
            wanted[manga_id], offers = await asyncio.to_thread(
                self.series, manga_id, entries[manga_id]
            )
            # A feed page rarely holds a work's whole run of books. What
            # earlier searches found for it counts as evidence too.
            vouched[manga_id] = corroborated_titles(
                [*candidates, *offers], wanted[manga_id]
            )
            clues[manga_id] = wanted[manga_id].clues([*candidates, *offers])
            candidates = self.torrents.prepare(manga_id, candidates)
            for release in candidates:
                if release["download"]:
                    continue  # tried before: the Wanted search decides on retries
                decision, _books, _chapter = decide_for_series(
                    release,
                    wanted[manga_id],
                    corroborated=vouched[manga_id],
                    clues=clues[manga_id],
                )
                if decision.accepted:
                    accepted.setdefault(manga_id, []).append((decision, release))
                    takers.setdefault(str(release["info_hash"]), set()).add(manga_id)
                elif decision.review:
                    release["_review"] = decision.review
                    release["_review_resolution"] = decision.resolution
                    release["_review_issue"] = decision.issue
            self.monitor._queue_indexer_reviews(manga_id, candidates)
            await asyncio.to_thread(
                record_judgements,
                self.database,
                manga_id,
                judge_slots(candidates, wanted[manga_id]),
            )

        grabbed: list[str] = []
        errors: list[str] = []
        left: set[str] = set()
        for manga_id, choices in accepted.items():
            choices.sort(key=lambda item: item[0].score, reverse=True)
            for _decision, release in choices:
                if len(takers[str(release["info_hash"])]) > 1:
                    continue  # two wanted works share the name: a guess
                # Judged again against what is left: an earlier choice may
                # already fill the slot, or most of what a pack holds.
                decision, books, chapter = decide_for_series(
                    release,
                    wanted[manga_id],
                    corroborated=vouched[manga_id],
                    clues=clues[manga_id],
                )
                if not decision.accepted:
                    continue
                if len(grabbed) + len(errors) >= MAX_GRABS_PER_CYCLE:
                    left.add(manga_id)
                    break
                try:
                    if await self.take(
                        manga_id, release, books, chapter, origin="from the feed"
                    ):
                        grabbed.append(str(release["title"])[:200])
                except SlotFilled:
                    continue  # taken since the series was judged
                except Exception as exc:  # noqa: BLE001 - the next one may work
                    errors.append(
                        redact_secrets(f"{release['title']}: {exc}")[:200],
                    )
                    continue
                wanted[manga_id] = replace(
                    wanted[manga_id],
                    volumes=wanted[manga_id].volumes - set(books),
                    chapters=wanted[manga_id].chapters - {chapter},
                )
        return {
            "matched": len(takers),
            "grabbed": grabbed,
            "errors": errors,
            "claimed": list(takers),
            "left": left,
        }

    async def _grab_upgrades(
        self, releases: list[dict[str, Any]], claimed: set[str], limit: int
    ) -> list[str]:
        """Grab what is better than an owned file, where a profile asks for it.

        What is missing goes first: a release that a wanted series could take,
        by its name, is not looked at here.
        """

        replaceable = await asyncio.to_thread(self.monitor.replaceable_series)
        if not replaceable:
            return []
        index = await asyncio.to_thread(
            self.index, {key: {"manga": manga} for key, manga in replaceable.items()}
        )
        revisions = self.monitor.replaces_revisions
        matches: dict[str, list[dict[str, Any]]] = {}
        for release in releases:
            if str(release["info_hash"]) not in claimed:
                for manga_id in index.lookup(str(release["title"])):
                    matches.setdefault(manga_id, []).append(release)
        accepted: dict[tuple[str, str], list[tuple[Decision, dict, Held]]] = {}
        takers: dict[str, set[str]] = {}
        for manga_id, found in matches.items():
            if manga_id in self.monitor.hunting:
                continue
            series, held = await asyncio.to_thread(
                self.monitor.replaceable_files, replaceable[manga_id]
            )
            rules = TitleRules.from_settings(self.monitor.settings, series.profile)
            candidates = [
                rules.apply(release)
                for release in found
                if rules.refusal(release) is None
            ]
            vouched = corroborated_titles(candidates, series)
            clues = series.clues(candidates)
            for release in self.torrents.prepare(manga_id, candidates):
                decision, owned = decide_upgrade(
                    release,
                    series,
                    held,
                    revisions=revisions,
                    corroborated=vouched,
                    clues=clues,
                )
                if release["download"] or owned is None:
                    continue
                accepted.setdefault((manga_id, owned.chapter_id), []).append(
                    (decision, release, owned)
                )
                takers.setdefault(str(release["info_hash"]), set()).add(manga_id)
        grabbed: list[str] = []
        for (manga_id, _chapter_id), choices in accepted.items():
            if len(grabbed) >= limit:
                break
            _decision, release, owned = max(choices, key=lambda item: item[0].score)
            if len(takers[str(release["info_hash"])]) > 1:
                continue
            if not self.monitor.still_replaceable(manga_id):
                continue  # stopped while the earlier ones were grabbed
            try:
                await self.torrents.grab(
                    manga_id,
                    str(release["provider"]),
                    str(release["id"]),
                    replaces=owned,
                )
            except Exception as exc:  # noqa: BLE001 - the owned file is still there
                logger.info(
                    "Upgrade to %s not grabbed: %s",
                    release["title"],
                    redact_secrets(failure_text(exc))[:200],
                )
                continue
            grabbed.append(str(release["title"])[:200])
        return grabbed

    def index(self, entries: dict[str, dict[str, Any]]) -> WantedIndex:
        return WantedIndex(
            {
                manga_id: self.monitor._hunt_titles(entry["manga"])
                for manga_id, entry in entries.items()
            }
        )

    def series(
        self, manga_id: str, entry: dict[str, Any]
    ) -> tuple[SeriesWanted, list[dict[str, Any]]]:
        return (
            self.monitor.series_wanted(manga_id, entry),
            self.database.list_indexer_offers(manga_id),
        )

    async def take(
        self,
        manga_id: str,
        release: dict[str, Any],
        books: tuple[int, ...],
        chapter: str | None,
        *,
        origin: str,
    ) -> bool:
        """Grab the release, or let it wait; says which of the two happened."""

        from tankarr.wanted_recovery import (
            CHANNEL_INDEXER_BOOK,
            CHANNEL_INDEXER_CHAPTER,
            GRABBED,
            PENDING,
            slot_key_for,
        )

        job = await grab_or_wait(
            self.torrents,
            manga_id,
            release,
            volumes=books,
            chapter=chapter,
            only_wanted=True,
        )
        if chapter is not None:
            if job is not None:
                self.database.update_torrent_download(job["id"], chapter_hint=chapter)
            slots = [slot_key_for({"chapter": chapter})]
            channel = CHANNEL_INDEXER_CHAPTER
        else:
            if job is not None and len(books) == 1:
                self.database.update_torrent_download(
                    job["id"], volume_hint=str(books[0])
                )
            slots = [slot_key_for({"volume": volume}) for volume in books]
            channel = CHANNEL_INDEXER_BOOK
        for slot in slots:
            self.database.record_wanted_attempt(
                manga_id,
                slot,
                channel=channel,
                outcome=PENDING if job is None else GRABBED,
                detail=(
                    f"waiting: {release['title']}"
                    if job is None
                    else f"{origin}: {release['title']}"
                )[:200],
            )
        return job is not None

    async def _search_after_gap(self, entries: dict[str, dict[str, Any]]) -> int:
        """Search for what the feed no longer shows, a few series per cycle."""

        gap = self._state.get("gap")
        if not gap:
            return 0
        pending = [item for item in entries if item not in gap["searched"]]
        if not pending:
            if gap.get("again_at"):
                self._state["gap"] = {"at": gap["again_at"], "searched": []}
            else:
                self._state.pop("gap")
            return 0
        if self.monitor.wanted_search_running:
            return 0  # that pass is asking already; continue in a later cycle
        done = 0
        for manga_id in pending[:GAP_SEARCHES_PER_CYCLE]:
            gap["searched"].append(manga_id)
            try:
                await self.monitor.search_wanted_series(
                    manga_id,
                    trigger="feed_gap",
                    asked_since=datetime.fromisoformat(gap["at"]),
                )
                done += 1
            except Exception as exc:  # noqa: BLE001 - the Wanted pass covers it
                logger.info(
                    "Search after a feed gap failed for %s: %s",
                    manga_id,
                    type(exc).__name__,
                )
        return done


__all__ = ["FeedSync", "WantedIndex"]
