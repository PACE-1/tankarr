"""Automatic volume search through Prowlarr for series that follow volumes.

Whole-volume books rarely come from Suwayomi extensions; they live on
Usenet and torrent indexers as official digital releases ("BECK v03 (2019)
(Kodansha Comics USA) (Digital)"). For every missing volume of a series in
the volumes unit the Wanted cycle asks Prowlarr with a few deterministic
queries and grabs one release only when the match is unambiguous: every
word of the title is in the release name and the release names exactly
that volume number. Usenet official digital releases win; torrents need
seeders.
"""

from __future__ import annotations

import logging
from random import randrange
from typing import Any

from tankarr.internet_archive import PROVIDER_NAME as DIRECT_PROVIDER
from tankarr.release_decision import (
    SeriesWanted,
    Wanted,
    _identity_review_reason,
    _publisher_conflict_reason,
    _title_leads,
    automatic_candidates,
    best_release,
    family_corroborates,
    judge_slots,
    rank_release,
)
from tankarr.release_kind import classify_release, title_matches_release
from tankarr.slot_history import record_judgements
from tankarr.torrent_utils import release_match_score

logger = logging.getLogger(__name__)

MAX_GRABS_PER_CYCLE = 10


def series_queries(title: str, publisher: str | list[str] | None = None) -> list[str]:
    """Indexers tokenise poorly ("BECK v03" finds nothing, "BECK Kodansha"
    lists every volume): ask once per series, publishers first (the English
    edition's before the original), then the bare title, and pick the books
    from the pooled results."""

    base = " ".join(str(title or "").split()).strip()
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    queries: list[str] = []
    for name in publishers:
        clean = " ".join(str(name or "").replace("&", " ").split()).strip()
        if clean and f"{base} {clean}" not in queries:
            queries.append(f"{base} {clean}")
    queries.append(base)
    return queries


def volume_queries(title: str, volume: int, publisher: str | None = None) -> list[str]:
    return series_queries(title, publisher)


def book_queries(title: str, volume: int) -> list[str]:
    """One book by number, when the series queries buried it: "Mars" on a
    usenet indexer is seventy-five rows of Mars Attacks and Warlord of Mars
    before "MARS.Vol.14.2019.digital" ever shows; "Mars v14" is that row."""

    base = " ".join(str(title or "").split()).strip()
    number = int(volume)
    return [f"{base} v{number:02d}", f"{base} Vol {number}", f"{base} volume {number}"]


#: Targeted book queries per pass, over every title the work is asked by: an
#: indexer call is not free.
MAX_VOLUME_QUERIES_PER_PASS = 18


def pick_release(
    results: list[dict[str, Any]],
    *,
    title: str,
    volume: int,
    publisher: str | list[str] | None,
    single_volume: bool = False,
    volume_count: int | None = None,
    wanted_volumes: set[int] | None = None,
    family_corroborated: bool | None = None,
    creators: tuple[str, ...] | list[str] = (),
) -> dict[str, Any] | None:
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    # The planner asks about one release at a time: the family it belongs
    # to was judged on the whole pool and is handed down, not recomputed.
    corroborated = (
        family_corroborates(title, results, volume_count, publishers)
        if family_corroborated is None
        else family_corroborated
    )
    wanted = Wanted(
        title=title,
        volume=volume,
        publishers=tuple(publishers),
        creators=tuple(creators),
        single_volume=single_volume,
        volume_count=volume_count,
        wanted_volumes=frozenset(wanted_volumes or ()),
        family_corroborated=corroborated,
    )
    return best_release(results, wanted)[0]


def plan_releases(
    results: list[dict[str, Any]],
    *,
    title: str,
    missing_volumes: list[int],
    publisher: str | list[str] | None,
    single_volume: bool = False,
    volume_count: int | None = None,
    creators: tuple[str, ...] | list[str] = (),
) -> list[tuple[dict[str, Any], tuple[int, ...]]]:
    """Greedily cover the backlog with the fewest safe unique releases."""

    wanted = set(missing_volumes)
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    family_corroborated = family_corroborates(title, results, volume_count, publishers)
    candidates: list[tuple[tuple[int, ...], dict[str, Any], set[int]]] = []
    for release in results:
        covered = {
            volume
            for volume in wanted
            if pick_release(
                [release],
                title=title,
                volume=volume,
                publisher=publisher,
                single_volume=single_volume,
                volume_count=volume_count,
                wanted_volumes=wanted,
                family_corroborated=family_corroborated,
                creators=creators,
            )
            is not None
        }
        if not covered:
            continue
        quality = max(
            (rank_release(release, name) for name in publishers),
            default=rank_release(release, None),
        )
        size_per_volume = int(release.get("size_bytes") or 0) // len(covered)
        score = (
            len(covered),
            *quality[:-1],
            -size_per_volume,
            quality[-1],
        )
        candidates.append((score, release, covered))

    selected: list[tuple[dict[str, Any], tuple[int, ...]]] = []
    uncovered = set(wanted)
    used: set[str] = set()
    while uncovered and len(selected) < MAX_GRABS_PER_CYCLE:
        available = [
            (score, release, covered & uncovered)
            for score, release, covered in candidates
            if str(release.get("id")) not in used and covered & uncovered
        ]
        if not available:
            break
        score, release, newly_covered = max(
            available,
            key=lambda item: (
                len(item[2]),
                *item[0][1:],
                -min(item[2]),
                str(item[1].get("id") or ""),
            ),
        )
        del score
        coverage = tuple(sorted(newly_covered))
        selected.append((release, coverage))
        used.add(str(release.get("id")))
        uncovered.difference_update(newly_covered)
    return selected


def offered_volumes(
    results: list[dict[str, Any]],
    *,
    title: str,
    publisher: str | list[str] | None = None,
    single_volume: bool = False,
    volume_count: int | None = None,
    creators: tuple[str, ...] | list[str] = (),
) -> list[dict[str, Any]]:
    """Every book the indexers offer for this work: one row per volume."""

    rows: list[dict[str, Any]] = []
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    corroborated = family_corroborates(title, results, volume_count, publishers)
    for release in results:
        name = str(release.get("title") or "")
        if release_match_score(title, name) < 100 or not title_matches_release(
            title, name, creators
        ):
            continue
        identity_review = _identity_review_reason(title, name, publishers, creators)
        if identity_review and not (
            corroborated
            and _title_leads(title, name)
            and identity_review != "release names an unverified publisher"
        ):
            continue
        kind = classify_release(title=name, size_bytes=release.get("size_bytes"))
        if kind.kind == "rejected" or kind.kind == "chapter":
            continue
        if not (
            str(release.get("protocol") or "torrent") in {"usenet", "http"}
            or int(release.get("seeders") or 0) > 0
        ):
            continue
        volumes: list[int] = []
        if kind.kind == "pack":
            volumes = list(kind.volumes)
        elif kind.volume:
            try:
                volumes = [int(float(kind.volume))]
            except ValueError:
                volumes = []
        elif single_volume:
            volumes = [1]
        for number in volumes:
            rows.append(
                {
                    "volume": number,
                    "protocol": release.get("protocol") or "torrent",
                    "title": name,
                    "size_bytes": release.get("size_bytes") or 0,
                }
            )
    return rows


def _prune_conflicting_stored_offers(
    torrents: Any,
    manga: dict[str, Any],
    publisher: str | list[str] | None,
) -> None:
    """Discard cached books that explicitly name a different publisher."""

    database = getattr(torrents, "database", None)
    listing = getattr(database, "list_indexer_offers", None)
    deleting = getattr(database, "delete_indexer_offers", None)
    if listing is None or deleting is None:
        return
    manga_id = str(manga["id"])
    stored = listing(manga_id)
    if not stored:
        return
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    invalid = [
        row
        for row in stored
        if _publisher_conflict_reason(str(row["title"]), publishers)
    ]
    if invalid:
        deleting(manga_id, invalid)


async def probe_offers(
    torrents: Any,
    *,
    manga: dict[str, Any],
    publisher: str | list[str] | None,
    single_volume: bool = False,
    volume_count: int | None = None,
    creators: tuple[str, ...] | list[str] = (),
) -> int:
    """Record what the indexers offer for a work without grabbing anything
    (coverage for the unit choice of ended works)."""

    _prune_conflicting_stored_offers(torrents, manga, publisher)
    pooled: dict[str, dict[str, Any]] = {}
    direct_available = bool(getattr(torrents, "direct_available", False))
    indexer_available = bool(
        getattr(getattr(torrents, "prowlarr", None), "enabled", False)
        and getattr(getattr(torrents, "prowlarr", None), "configured", False)
    )
    if direct_available:
        try:
            result = await torrents.search(
                str(manga["id"]),
                str(manga["title"]),
                limit=75,
                sources=(DIRECT_PROVIDER,),
            )
            for release in result.get("results") or []:
                pooled.setdefault(str(release.get("id")), release)
        except Exception:  # noqa: BLE001 - the indexers may still offer books
            pass
    search_sources = {"sources": ("prowlarr",)} if direct_available else {}
    for query in (
        series_queries(str(manga["title"]), publisher)
        if not direct_available or indexer_available
        else []
    ):
        try:
            result = await torrents.search(
                str(manga["id"]), query, limit=75, **search_sources
            )
        except Exception:  # noqa: BLE001 - next cycle
            continue
        for release in result.get("results") or []:
            pooled.setdefault(str(release.get("id")), release)
    offers = offered_volumes(
        list(pooled.values()),
        title=str(manga["title"]),
        publisher=publisher,
        single_volume=single_volume,
        volume_count=volume_count,
        creators=creators,
    )
    recorder = getattr(
        getattr(torrents, "database", None), "record_indexer_offers", None
    )
    if recorder is not None and offers:
        recorder(str(manga["id"]), offers)
    return len({row["volume"] for row in offers})


async def hunt_volumes(
    torrents: Any,
    *,
    manga: dict[str, Any],
    missing_volumes: list[int],
    publisher: str | list[str] | None,
    single_volume: bool = False,
    volume_count: int | None = None,
    creators: tuple[str, ...] | list[str] = (),
    max_book_queries: int = MAX_VOLUME_QUERIES_PER_PASS,
    by_hand: bool = False,
) -> dict[str, Any]:
    """Grab one release per missing volume when an unambiguous one exists."""

    from tankarr.pending_releases import grab_or_wait

    settings = getattr(torrents, "settings", None)
    _prune_conflicting_stored_offers(torrents, manga, publisher)
    grabbed: list[dict[str, Any]] = []
    errors: list[str] = []
    profile = (
        torrents.database.profile_for(manga)
        if manga.get("quality_profile_id")
        else None
    )
    wanted = sorted(set(missing_volumes))
    if not wanted:
        return {"grabbed": [], "errors": [], "searched_volumes": []}
    pooled: dict[str, dict[str, Any]] = {}
    direct_available = bool(getattr(torrents, "direct_available", False))
    indexer_available = bool(
        getattr(getattr(torrents, "prowlarr", None), "enabled", False)
        and getattr(getattr(torrents, "prowlarr", None), "configured", False)
    )
    if direct_available:
        try:
            result = await torrents.search(
                str(manga["id"]),
                str(manga["title"]),
                limit=75,
                _include_download_ref=True,
                sources=(DIRECT_PROVIDER,),
            )
            errors.extend(str(error)[:200] for error in result.get("errors") or [])
            for release in automatic_candidates(
                result.get("results") or [], settings, profile
            ):
                pooled.setdefault(str(release.get("id")), release)
        except Exception as exc:  # noqa: BLE001 - the indexers may still offer books
            errors.append(f"Internet Archive: {type(exc).__name__}: {exc}"[:200])
    search_sources = {"sources": ("prowlarr",)} if direct_available else {}
    numbered = not direct_available or indexer_available
    queries = series_queries(str(manga["title"]), publisher) if numbered else []
    for query in queries:
        try:
            # A release the rules send to review keeps its download_ref: a
            # human accepting it later must be able to grab the same result,
            # not one whose reference was stripped for public API callers.
            result = await torrents.search(
                str(manga["id"]),
                query,
                limit=75,
                _include_download_ref=True,
                **search_sources,
            )
        except Exception as exc:  # noqa: BLE001 - next query / next cycle
            errors.append(f"{query!r}: {type(exc).__name__}: {exc}"[:200])
            continue
        errors.extend(str(error)[:200] for error in result.get("errors") or [])
        if query == queries[-1] and result.get("received") == 0:
            # Not one result for the bare title: no numbered form of it can
            # find more. ``received`` is absent when the source cannot say.
            numbered = False
        for release in automatic_candidates(
            result.get("results") or [], settings, profile
        ):
            pooled.setdefault(str(release.get("id")), release)
        planned = plan_releases(
            list(pooled.values()),
            title=str(manga["title"]),
            missing_volumes=wanted,
            publisher=publisher,
            single_volume=single_volume,
            volume_count=volume_count,
            creators=creators,
        )
        if set().union(*(set(coverage) for _release, coverage in planned)) == set(
            wanted
        ):
            break  # every wanted book already has a candidate
    # Books the series queries did not surface: ask for them by number.
    planned = plan_releases(
        list(pooled.values()),
        title=str(manga["title"]),
        missing_volumes=wanted,
        publisher=publisher,
        single_volume=single_volume,
        volume_count=volume_count,
        creators=creators,
    )
    covered_now = set().union(*(set(coverage) for _release, coverage in planned))
    # One form for every book before a second form for any: a long backlog is
    # asked broadly, a single book in every way it is named.
    unasked = [v for v in wanted if v not in covered_now] if numbered else []
    book_forms = [
        (number, query)
        for forms in zip(
            *(
                [(number, query) for query in book_queries(str(manga["title"]), number)]
                for number in unasked
            ),
            strict=True,
        )
        for number, query in forms
    ]
    if len(book_forms) > max_book_queries:
        # Start elsewhere each time, or the last books are never asked for.
        start = randrange(len(book_forms))
        book_forms = [*book_forms[start:], *book_forms[:start]]
    found: set[int] = set()
    asked = 0
    for number, query in book_forms:
        if asked >= max_book_queries:
            break
        if number in found:
            continue
        asked += 1
        try:
            result = await torrents.search(
                str(manga["id"]),
                query,
                limit=40,
                _include_download_ref=True,
                **search_sources,
            )
        except Exception as exc:  # noqa: BLE001 - next query / next cycle
            errors.append(f"{query!r}: {type(exc).__name__}: {exc}"[:200])
            continue
        errors.extend(str(error)[:200] for error in result.get("errors") or [])
        for release in automatic_candidates(
            result.get("results") or [], settings, profile
        ):
            pooled.setdefault(str(release.get("id")), release)
            kind = classify_release(
                title=str(release.get("title") or ""),
                size_bytes=release.get("size_bytes"),
            )
            if kind.kind == "volume" and str(kind.volume or "").isdigit():
                found.add(int(str(kind.volume)))
    offers = offered_volumes(
        list(pooled.values()),
        title=str(manga["title"]),
        publisher=publisher,
        single_volume=single_volume,
        volume_count=volume_count,
        creators=creators,
    )
    recorder = getattr(
        getattr(torrents, "database", None), "record_indexer_offers", None
    )
    if recorder is not None and offers:
        recorder(str(manga["id"]), offers)
    if hasattr(getattr(torrents, "database", None), "connect"):
        record_judgements(
            torrents.database,
            str(manga["id"]),
            judge_slots(
                list(pooled.values()),
                SeriesWanted(
                    manga_id=str(manga["id"]),
                    titles=(str(manga["title"]),),
                    volumes=frozenset(wanted),
                    publishers=(publisher,)
                    if isinstance(publisher, str)
                    else tuple(publisher or ()),
                    creators=tuple(creators),
                    volume_count=1 if single_volume else volume_count,
                ),
            ),
        )
    reviewer = getattr(getattr(torrents, "database", None), "add_match_review", None)
    if reviewer is not None:
        for release in pooled.values():
            note = release.get("_review")
            if note:
                reviewer(
                    str(manga["id"]),
                    kind="release",
                    provider=str(release.get("provider") or "prowlarr"),
                    candidate_id=str(release.get("id")),
                    title=str(release.get("title") or ""),
                    source_name=release.get("indexer"),
                    source_url=release.get("source_url"),
                    confidence=0.6,
                    reason=note,
                    payload={
                        key: value
                        for key, value in release.items()
                        if key not in {"_review", "_review_resolution"}
                    },
                    resolution=release.get("_review_resolution"),
                )
    planned = plan_releases(
        list(pooled.values()),
        title=str(manga["title"]),
        missing_volumes=wanted,
        publisher=publisher,
        single_volume=single_volume,
        volume_count=volume_count,
        creators=creators,
    )
    for chosen, coverage in planned:
        try:
            job = await grab_or_wait(
                torrents,
                str(manga["id"]),
                chosen,
                volumes=coverage,
                by_hand=by_hand,
            )
            waiting = job is None
            job = job or {}
            # The hunt knows which book this is even when the release name
            # carries no number (one-book works): tell the importer.
            setter = getattr(
                getattr(torrents, "database", None), "update_torrent_download", None
            )
            if setter is not None and job.get("id") is not None and len(coverage) == 1:
                setter(job["id"], volume_hint=str(coverage[0]))
            grabbed.append(
                {
                    "volume": coverage[0] if len(coverage) == 1 else None,
                    "volumes": list(coverage),
                    "title": chosen.get("title"),
                    "protocol": chosen.get("protocol"),
                    "job_id": job.get("id"),
                    # Chosen, but its delay is not over: a slot taken care of.
                    **({"waiting": True} if waiting else {}),
                }
            )
        except Exception as exc:  # noqa: BLE001
            label = (
                f"v{coverage[0]}"
                if len(coverage) == 1
                else f"v{coverage[0]}-{coverage[-1]}"
            )
            errors.append(f"{label}: {type(exc).__name__}: {exc}"[:200])
    if grabbed:
        logger.info(
            "Volume hunt for %s grabbed %s",
            manga.get("title"),
            [item["volumes"] for item in grabbed],
        )
    return {
        "grabbed": grabbed,
        "errors": errors,
        "searched_volumes": wanted,
        # add_match_review records near-misses as already refused by the
        # deterministic rules. They remain visible in history, but there is
        # no open review for the operator to resolve.
        "needs_review": False,
    }


__all__ = [
    "automatic_candidates",
    "hunt_volumes",
    "offered_volumes",
    "pick_release",
    "plan_releases",
    "probe_offers",
    "rank_release",
    "series_queries",
    "volume_queries",
]
