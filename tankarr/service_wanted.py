"""The Wanted list: what each monitored series still misses, and why.

Each series is computed once and kept until something it depends on changes.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

from tankarr.artwork_urls import series_artwork_url
from tankarr.chapter_mapping import build_chapter_index, canonical_number
from tankarr.monitoring import BACKLOG_MONITOR_MODES
from tankarr.read_model_cache import cache_now, next_publication
from tankarr.series_category import is_comic
from tankarr.series_summary import publication_summary
from tankarr.source_ranking import (
    beyond_chapter_limit,
    completed_chapter_limit,
    official_hosts,
    release_source_keys,
)
from tankarr.wanted_recovery import SERIES_SLOT


def _wanted_sort_key(item: dict[str, Any]) -> tuple[int, Decimal, Decimal]:
    """Numeric order for Wanted rows: volume then chapter, unparsable last."""

    def number(value: object) -> Decimal | None:
        try:
            return Decimal(str(value))
        except (InvalidOperation, ValueError):
            return None

    chapter = number(item.get("chapter"))
    volume = number(item.get("volume"))
    if chapter is None and volume is None:
        return (1, Decimal(0), Decimal(0))
    return (
        0,
        volume if volume is not None else Decimal(0),
        chapter if chapter is not None else Decimal(0),
    )


def _unobtainable_volumes(
    attempts_by_slot: dict[str, list[dict[str, Any]]],
) -> set[int]:
    """Book slots the indexer hunt has asked for and could not take."""

    volumes: set[int] = set()
    for slot_key, attempts in attempts_by_slot.items():
        if not slot_key.startswith("volume:"):
            continue
        if any(
            str(item.get("channel")) == "indexer_book"
            and str(item.get("outcome")) in {"not_offered", "ambiguous", "error"}
            for item in attempts
        ):
            try:
                volumes.add(int(float(slot_key.split(":", 1)[1])))
            except ValueError:
                continue
    return volumes


def _wanted_ranking_revision(
    source_keys: frozenset[str], demoted: frozenset[str], health: dict[str, int]
) -> tuple[Any, ...]:
    return (
        tuple(sorted(demoted & source_keys)),
        tuple(sorted((key, health[key]) for key in source_keys if key in health)),
    )


class WantedList:
    """The Wanted methods of ``TankarrService``."""

    def list_wanted(self) -> list[dict[str, Any]]:
        """Every monitored canonical slot absent from the managed library."""

        with self.database.read_snapshot():
            return self._list_wanted_snapshot()

    def _list_wanted_snapshot(self) -> list[dict[str, Any]]:
        now = cache_now()
        inputs = self.database.wanted_inputs()
        all_attempts = inputs["wanted_attempts"]
        failed_grabs = self.database.failed_grabs()
        active_by_manga: dict[str, dict[str, list[dict[str, Any]]]] = {}
        # Partition once. Walking every active job inside each series made a
        # warm rebuild O(series * jobs), despite reusing the static card cache.
        for active in inputs["active_jobs"].values():
            chapter = canonical_number(active.get("chapter"))
            volume = canonical_number(active.get("volume"))
            slot_key = (
                f"chapter:{chapter}"
                if chapter is not None
                else f"volume:{volume}"
                if volume is not None
                else f"release:{active['chapter_id']}"
            )
            active_by_manga.setdefault(str(active["manga_id"]), {}).setdefault(
                slot_key, []
            ).append(active)
        wanted: list[dict[str, Any]] = []
        seen_manga: set[str] = set()
        for manga in inputs["manga"]:
            manga_id = str(manga["id"])
            seen_manga.add(manga_id)
            metadata_row = inputs["metadata"].get(manga_id)
            metadata = metadata_row["data"] if metadata_row else manga.get("metadata")
            volume_overrides = inputs["volume_overrides"].get(manga_id, {})
            chapter_map = inputs["chapter_maps"].get(manga_id, [])
            active_by_slot = active_by_manga.get(manga_id, {})

            ranking = self.database.ranking_for(manga)
            blocked = inputs["blocked"].get(manga_id, {})
            demoted = inputs["demoted_sources"].get(manga_id, frozenset()) | inputs.get(
                "demoted_global", frozenset()
            )
            health = inputs.get("source_health") or {}
            indexer_volumes = inputs["indexer_volumes"].get(manga_id, set())
            pending_volumes = (inputs.get("pending_volumes") or {}).get(manga_id, set())
            release_count, downloaded_count, release_updated_at = inputs[
                "release_revisions"
            ].get(manga_id, (0, 0, ""))
            attempts_by_slot = all_attempts.get(manga_id, {})
            unobtainable_volumes = _unobtainable_volumes(attempts_by_slot)
            static_revision = (
                str(self.settings.preferred_unit),
                repr(ranking),
                str(manga.get("updated_at") or ""),
                release_count,
                downloaded_count,
                release_updated_at,
                str((metadata_row or {}).get("last_enriched_at") or ""),
                # Dates arrive between two metadata refreshes.
                repr((metadata or {}).get("volume_releases")),
                tuple(sorted(volume_overrides.items())),
                tuple(
                    (
                        item.source,
                        item.volumes,
                        item.chapters,
                        item.exact,
                        item.release_date,
                    )
                    for item in chapter_map
                ),
                tuple(
                    sorted(
                        (chapter_id, item["reason"], item["created_at"])
                        for chapter_id, item in blocked.items()
                    )
                ),
                tuple(sorted(indexer_volumes)),
                tuple(sorted(pending_volumes)),
                tuple(sorted(unobtainable_volumes)),
            )
            with self._wanted_series_cache_lock:
                cached = self._wanted_series_cache.get(manga_id)
            source_keys = cached[3] if cached is not None else frozenset()
            revision = (
                *static_revision,
                *_wanted_ranking_revision(source_keys, demoted, health),
            )
            if cached is not None and cached[0] == revision and cached[2] > now:
                entry = self._wanted_entry_with_active_jobs(
                    cached[1],
                    active_by_slot,
                    attempts_by_slot,
                    failed_grabs.get(manga_id),
                )
                if entry is not None:
                    wanted.append(entry)
                continue

            # Decoding every release in the library dominated even a warm
            # Wanted request. A cache hit needs only the grouped revision and
            # live-job rows above; fetch summaries solely for a series
            # whose static chapter map actually changed.
            releases = self.database.list_chapter_summaries(
                manga_id, str(manga["preferred_language"])
            )
            source_keys = frozenset(
                key for release in releases for key in release_source_keys(release)
            )
            revision = (
                *static_revision,
                *_wanted_ranking_revision(source_keys, demoted, health),
            )

            indexed_manga = {
                **manga,
                "_unit_context": {
                    "preferred": self.settings.preferred_unit,
                    "indexer_volumes": indexer_volumes,
                    "unobtainable_volumes": unobtainable_volumes,
                    "pending_volumes": pending_volumes,
                },
            }
            chapter_index = build_chapter_index(
                indexed_manga,
                metadata,
                releases,
                volume_overrides,
                chapter_map=chapter_map,
            )

            hosts = official_hosts(
                (metadata or {}).get("official_links"),
                language=str(manga.get("preferred_language") or ""),
            )
            blocked = {**ranking.refusals(releases, hosts), **blocked}
            candidates: list[dict[str, Any]] = []
            synthetic: list[dict[str, Any]] = []
            # Only completed works have a final catalogue boundary.
            frontier = completed_chapter_limit(
                metadata=metadata,
                status=publication_summary(manga, metadata)["status"],
                chapter_total=manga.get("expected_count_override")
                if str(manga.get("expected_count_unit_override") or "").casefold()
                == "chapter"
                else None,
            )
            for slot in chapter_index["slots"]:
                if slot.get("replaceable") and slot["monitored"]:
                    # A hand-built book off the edition's size: the shelf
                    # keeps it, the hunt looks for the edition's own copy.
                    synthetic.append(
                        {
                            "id": f"replace:{manga_id}:{slot['key']}",
                            "manga_id": manga_id,
                            "volume": slot["volume"],
                            "chapter": None,
                            "title": f"Replacing a hand-built book: {slot['replaceable']}",
                            "language": manga["preferred_language"],
                            "provider": "expected",
                            "groups": [],
                            "publish_at": None,
                            "source_url": "",
                            "pages": None,
                            "version": None,
                            "monitored": True,
                            "downloaded": False,
                            "library_path": None,
                            "queue_job_id": None,
                            "queue_status": None,
                            "expected": True,
                            "evidence": "replace_hand_built",
                        }
                    )
                    continue
                if (
                    not slot["expected"]
                    or slot["downloaded"]
                    or not slot["monitored"]
                    or slot.get("covered_by_volume")
                    or slot.get("covered_by_chapters")
                    or slot.get("covered_unmapped")
                ):
                    continue
                if frontier is not None and beyond_chapter_limit(slot, frontier):
                    continue
                if slot["available"]:
                    monitored_releases = [
                        release
                        for release in slot["releases"]
                        if slot.get("volume_monitor_state") == "monitored"
                        or release.get("monitored")
                    ]
                    if not monitored_releases:
                        continue
                    unblocked = [
                        release
                        for release in monitored_releases
                        if str(release["id"]) not in blocked
                    ]
                    if unblocked:
                        chosen = ranking.best(
                            unblocked,
                            preferred_source=manga.get("preferred_source_key"),
                            official_hosts=hosts,
                            demoted_sources=demoted,
                            health=health,
                        )
                    else:
                        chosen = ranking.best(
                            monitored_releases,
                            official_hosts=hosts,
                            health=health,
                            preferred_source=manga.get("preferred_source_key"),
                        )
                    if chosen is None:
                        continue
                    selected = dict(chosen)
                    if unblocked:
                        selected["blocked"] = False
                        selected["block_reason"] = None
                    else:
                        selected["blocked"] = True
                        selected["block_reason"] = blocked.get(
                            str(selected["id"]), {}
                        ).get("reason")
                    selected["queue_job_id"] = None
                    selected["queue_status"] = None
                    selected["_wanted_slot_key"] = str(slot["key"])
                    candidates.append(selected)
                    continue
                unit = (
                    "volume"
                    if slot["chapter"] is None and slot["volume"]
                    else "chapter"
                )
                synthetic.append(
                    {
                        "id": f"expected:{manga_id}:{slot['key']}",
                        "manga_id": manga_id,
                        "volume": slot["volume"],
                        "chapter": slot["chapter"],
                        "title": f"Expected {unit} — release not indexed",
                        "language": manga["preferred_language"],
                        "provider": "expected",
                        "groups": [],
                        "publish_at": None,
                        "source_url": "",
                        "pages": None,
                        "version": None,
                        "monitored": True,
                        "downloaded": False,
                        "library_path": None,
                        "queue_job_id": None,
                        "queue_status": None,
                        "expected": True,
                        "evidence": slot["evidence"],
                    }
                )
            unresolved = (
                int(chapter_index["unresolved_expected_count"])
                if manga["monitor_mode"] in BACKLOG_MONITOR_MODES
                else 0
            )
            # A paywalled episode at the official source is not missing: the
            # library is exactly as far as the publisher lets it be, the way a
            # not-yet-aired episode is not missing in Sonarr. It never joins
            # Wanted - the series page already shows the lock
            # - and it must not inflate the missing counter that tells the
            # operator how much work the library still has.
            locked = min(
                unresolved,
                int((chapter_index.get("dropped_releases") or {}).get("locked") or 0),
            )
            unresolved -= locked
            # A monitored work that no source lists and whose size no
            # catalogue knows has nothing to put in a row - and is exactly
            # the series that would otherwise vanish from Wanted while its
            # library stays empty. It gets a series-level entry so the
            # indexers are asked for it and the operator sees the verdict.
            no_sources = (
                not releases
                and not unresolved
                and not candidates
                and not synthetic
                and manga["monitor_mode"] in BACKLOG_MONITOR_MODES
            )
            # Keep the full Wanted contract without decoding the import and
            # numbering history of every release of every monitored work.
            full_candidates = self.database.chapters_by_ids(
                str(chapter["id"]) for chapter in candidates
            )
            candidates = [
                {**full_candidates[str(chapter["id"])], **chapter}
                for chapter in candidates
            ]
            static_entry = (
                None
                if not candidates
                and not synthetic
                and not unresolved
                and not no_sources
                else {
                    "manga": {
                        "id": manga["id"],
                        "title": manga["title"],
                        "provider": manga.get("provider", "catalogue"),
                        "source_name": manga.get("source_name"),
                        "is_comic": is_comic(manga, metadata),
                        "is_collected": bool((metadata or {}).get("collected")),
                        "cover_url": manga.get("cover_url")
                        or (
                            series_artwork_url(
                                str(manga["id"]), metadata_row.get("artwork_sha256")
                            )
                            if metadata_row and metadata_row.get("artwork_sha256")
                            else None
                        ),
                        "preferred_language": manga["preferred_language"],
                        "monitor_mode": manga["monitor_mode"],
                        # An automatic search reads its rules from here.
                        "quality_profile_id": manga.get("quality_profile_id"),
                        "status_override": manga.get("status_override"),
                    },
                    "chapters": sorted([*candidates, *synthetic], key=_wanted_sort_key),
                    "unmapped_expected_count": unresolved,
                    "unmapped_locked_count": locked,
                    "no_sources": no_sources,
                    "expected_count": chapter_index["expected_count"],
                    "expected_source": chapter_index["expected_source"],
                }
            )
            with self._wanted_series_cache_lock:
                self._wanted_series_cache[manga_id] = (
                    revision,
                    static_entry,
                    next_publication(releases, since=now, include_ranking=True),
                    source_keys,
                )
            entry = self._wanted_entry_with_active_jobs(
                static_entry,
                active_by_slot,
                attempts_by_slot,
                failed_grabs.get(manga_id),
            )
            if entry is not None:
                wanted.append(entry)
        with self._wanted_series_cache_lock:
            for manga_id in self._wanted_series_cache.keys() - seen_manga:
                del self._wanted_series_cache[manga_id]
        return wanted

    @staticmethod
    def _wanted_entry_with_active_jobs(
        entry: dict[str, Any] | None,
        active_by_slot: dict[str, list[dict[str, Any]]],
        attempts_by_slot: dict[str, list[dict[str, Any]]] | None = None,
        failed_by_slot: dict[str, str] | None = None,
    ) -> dict[str, Any] | None:
        """Attach the live facts a cached Wanted entry cannot hold.

        The entry is cached against a revision of the series' releases, but a
        recovery attempt changes neither the releases nor that revision: what
        each channel answered has to be joined here, next to the active jobs,
        or a cache hit would keep showing a slot as never searched.
        """

        from tankarr.wanted_recovery import slot_key_for, slot_verdict

        if entry is None:
            return None
        attempts_by_slot = attempts_by_slot or {}
        chapters: list[dict[str, Any]] = []
        for cached in entry["chapters"]:
            chapter = dict(cached)
            slot_key = str(chapter.pop("_wanted_slot_key", "")) or slot_key_for(chapter)
            active = min(
                active_by_slot.get(slot_key, []),
                key=lambda job: (
                    job["status"] == "queued",
                    int(job["job_id"]),
                ),
                default=None,
            )
            if active is not None:
                chapter["queue_job_id"] = int(active["job_id"])
                chapter["queue_status"] = str(active["status"])
            chapter["slot_key"] = slot_key
            chapter["recovery"] = slot_verdict(
                attempts_by_slot.get(slot_key, []),
                failed_grab=(failed_by_slot or {}).get(slot_key),
            )
            chapters.append(chapter)
        result = {**entry, "chapters": chapters}
        if entry.get("no_sources"):
            result["recovery"] = slot_verdict(attempts_by_slot.get(SERIES_SLOT, []))
        return result
