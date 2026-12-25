"""Opt-in replacement by a strictly preferred configured source."""

from dataclasses import replace

from tankarr.chapter_mapping import canonical_number
from tankarr.source_numbering import is_not_yet_released, is_stub

MAX_UPGRADES_PER_SERIES = 20


def preferred_source_upgrades(chapters, ranking, hosts=frozenset()):
    """Only strictly better stable preferences for the same canonical content.

    Ignore fluctuating health/age/size, unmonitored and ambiguous releases,
    mixed languages, and chapter-vs-book comparisons. Never redownload on a tie.
    """
    from collections import defaultdict

    from tankarr.chapter_mapping import logical_release_key, volume_scoped_numbering

    scoped = volume_scoped_numbering(chapters)
    slots = defaultdict(list)
    for release in chapters:
        if release.get("release_unit", "chapter") != "chapter":
            continue
        if release.get("numbering_status", "mapped") != "mapped":
            continue
        if canonical_number(release.get("chapter")) is None:
            continue
        key = (
            release.get("language"),
            logical_release_key(release, volume_scoped=scoped),
        )
        slots[key].append(release)
    result = []
    for releases in slots.values():
        owned = [r for r in releases if r.get("downloaded")]
        if not owned or any(r.get("queue_status") for r in releases):
            continue
        candidates = [
            r
            for r in releases
            if not r.get("downloaded")
            and not r.get("blocked")
            and r.get("monitored", True)
            and r.get("provider") != "manual"
            and not is_not_yet_released(r)
            and not is_stub(r)
        ]
        if not candidates:
            continue
        candidate = min(
            candidates, key=lambda r: (ranking.upgrade_key(r, hosts), str(r["id"]))
        )
        if ranking.upgrade_key(candidate, hosts) < min(
            ranking.upgrade_key(r, hosts) for r in owned
        ):
            result.append(candidate)
    return result


def series_upgrade_candidates(database, settings, manga):
    """Every upgrade this series should get now, before the per-pass limit."""

    from tankarr.monitoring import ON_COMPLETION_MONITOR_MODE
    from tankarr.series_summary import automatic_updates_paused
    from tankarr.source_ranking import (
        beyond_chapter_limit,
        completed_chapter_limit,
        official_hosts,
        release_source_keys,
    )

    profile = database.profile_for(manga)
    if (
        not (profile.upgrades if profile else settings.source_upgrade_enabled)
        or automatic_updates_paused(manga)
        or not manga.get("monitored")
        or manga.get("monitor_mode") == ON_COMPLETION_MONITOR_MODE
    ):
        return []
    manga_id = str(manga["id"])
    language = str(manga.get("preferred_language") or "")
    metadata = (database.get_series_metadata(manga_id) or {}).get("data") or {}
    # An official release that already failed here, or that comes from
    # a source Tankarr no longer trusts, is not an upgrade: replacing
    # a file that works with one that cannot be fetched only costs a
    # failed download every cycle.
    ranking = replace(settings.source_ranking, profile=profile)
    hosts = official_hosts(metadata.get("official_links"), language=language)
    releases = database.list_chapters(manga_id, language)
    blocked = {
        **ranking.refusals(releases, hosts),
        **database.blocked_releases(manga_id),
    }
    demoted = database.demoted_sources(manga_id)
    frontier = completed_chapter_limit(
        status=str(manga.get("status") or ""), metadata=metadata
    )
    return [
        release
        for release in preferred_source_upgrades(
            [
                {
                    **release,
                    "blocked": str(release["id"]) in blocked
                    or bool(set(release_source_keys(release)) & demoted),
                }
                for release in releases
            ],
            ranking,
            hosts,
        )
        if not beyond_chapter_limit(release, frontier)
    ]
