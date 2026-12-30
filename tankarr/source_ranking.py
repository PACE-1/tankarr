"""Deterministic release selection across providers and Suwayomi sources.

Every release carries a *source key*: the provider name for direct
providers (``mangadex``) or ``suwayomi:<id>`` for a Suwayomi extension
source. Every source belongs to a *class* known from a static table:

* ``official`` — publishers' own platforms (MANGA Plus, Webtoons…): legal,
  day-zero, sometimes reduced resolution, often a rolling window;
* ``origin`` — groups that publish their own series (Asura, Flame…): best
  quality for those series, nothing else;
* ``scan_hq`` — curated scanlation catalogues (Weeb Central, MangaDex);
* ``aggregator`` — fast mirrors of everything, uneven quality;
* ``unknown`` — anything Tankarr has never heard of.

Selection happens in one of two *phases*. A chapter published in the last
``FRESH_WINDOW_DAYS`` is *fresh*: the official source wins because it is
the legitimate day-zero release and its window closes soon. Everything
else is *backfill*: completeness and scan quality win, volumes beat loose
chapters, official platforms (which keep only a few chapters) come last.

The operator can pin an explicit order per phase; any source not listed
falls back to its class. The final key is a total order, so the same
input always yields the same choice.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any
from urllib.parse import urlsplit

from tankarr.catalogue_consensus import count_is_reliable
from tankarr.issue_numbers import expected_issues
from tankarr.quality_profile import QualityProfile
from tankarr.source_health import NEUTRAL_COMPONENT
from tankarr.torrent_sources import EXTERNAL_IMPORT_PROVIDERS

FRESH_WINDOW_DAYS = 21
SUSPECT_PAGE_COUNT = 5

SOURCE_CLASSES = ("official", "origin", "scan_hq", "aggregator", "unknown")
# Slugs are matched against the normalized source name and package suffix.
KNOWN_SOURCE_CLASSES: dict[str, str] = {
    # official platforms
    "mangaplus": "official",
    "webtoons": "official",
    "webtoon": "official",
    "kmanga": "official",
    "comikey": "official",
    "azuki": "official",
    "inkr": "official",
    "mangamo": "official",
    "shonenjump": "official",
    "viz": "official",
    "tapas": "official",
    "bilibilicomics": "official",
    "lezhin": "official",
    "tappytoon": "official",
    "pocketcomics": "official",
    # origin groups
    "asurascans": "origin",
    "asura": "origin",
    "flamecomics": "origin",
    "flamescans": "origin",
    "reaperscans": "origin",
    "luminousscans": "origin",
    "drakescans": "origin",
    "genzupdates": "origin",
    "hivescans": "origin",
    "rizzfables": "origin",
    "nightscans": "origin",
    # curated scanlation catalogues
    "weebcentral": "scan_hq",
    "mangasee": "scan_hq",
    "mangalife": "scan_hq",
    "mangadex": "scan_hq",
    "dynasty": "scan_hq",
    # aggregators
    "mangafire": "aggregator",
    "mangabuddy": "aggregator",
    "mangak": "aggregator",
    "mangapill": "aggregator",
    "mangakakalot": "aggregator",
    "manganato": "aggregator",
    "manganelo": "aggregator",
    "batoto": "aggregator",
    "bato": "aggregator",
    "comick": "aggregator",
    "mangareader": "aggregator",
    "mangago": "aggregator",
    "mangaowl": "aggregator",
    "toonily": "aggregator",
    "mangapark": "aggregator",
    "mangahub": "aggregator",
    "mangatown": "aggregator",
    "mangafox": "aggregator",
    "fanfox": "aggregator",
}

PHASE_CLASS_ORDER: dict[str, tuple[str, ...]] = {
    "fresh": ("official", "origin", "scan_hq", "aggregator", "unknown"),
    "backfill": ("origin", "scan_hq", "aggregator", "official", "unknown"),
}

_SLUG_STRIP = re.compile(r"[^a-z0-9]+")


_PARENTHETICAL = re.compile(r"\([^)]*\)")


def official_hosts(
    official_links: Iterable[dict[str, Any]] | None, *, language: str | None = None
) -> frozenset[str]:
    """Hosts of the work's official platforms, optionally for one language."""

    hosts: set[str] = set()
    for link in official_links or []:
        link_language = str(link.get("language") or "unknown").casefold()
        if language and link_language not in {language.casefold(), "unknown"}:
            continue
        host = (urlsplit(str(link.get("url") or "")).hostname or "").casefold()
        if host:
            hosts.add(host.removeprefix("www."))
    return frozenset(hosts)


def release_host(release: dict[str, Any]) -> str:
    return _release_host(str(release.get("source_url") or ""))


@lru_cache(maxsize=16384)
def _release_host(url: str) -> str:
    host = (urlsplit(url).hostname or "").casefold()
    return host.removeprefix("www.")


def slug(value: object) -> str:
    """``"MANGA Plus by SHUEISHA (EN)"`` → ``"mangaplusbyshueisha"``.

    Parenthesised suffixes (the language tag Suwayomi appends) are dropped
    so operators can write ``suwayomi:weebcentral`` for "Weeb Central (EN)".
    """

    return _SLUG_STRIP.sub("", _PARENTHETICAL.sub("", str(value or "")).casefold())


def source_class(
    *, provider: object, source_key: object = None, source_name: object = None
) -> str:
    """Classify a release's source from what Tankarr knows about it."""

    return _source_class(
        str(provider or ""), str(source_key or ""), str(source_name or "")
    )


@lru_cache(maxsize=2048)
def _source_class(provider: str, source_key: str, source_name: str) -> str:
    candidates: list[str] = []
    key = str(source_key or "")
    if ":" in key:
        candidates.append(slug(key.split(":", 1)[1]))
    candidates.append(slug(source_name))
    candidates.append(slug(provider))
    for candidate in candidates:
        if not candidate:
            continue
        if candidate in KNOWN_SOURCE_CLASSES:
            return KNOWN_SOURCE_CLASSES[candidate]
        # "mangaplusbyshueishaen" still starts with "mangaplus".
        for known, klass in KNOWN_SOURCE_CLASSES.items():
            if len(known) >= 5 and candidate.startswith(known):
                return klass
    return "unknown"


def release_source_keys(release: dict[str, Any]) -> tuple[str, ...]:
    """Every key an operator could use to name this release's source."""

    keys: list[str] = []
    provider = str(release.get("provider") or "").casefold()
    source_key = str(release.get("source_key") or "").casefold()
    source_name = slug(release.get("source_name"))
    if source_key:
        keys.append(source_key)
        if ":" in source_key and source_name:
            keys.append(f"{source_key.split(':', 1)[0]}:{source_name}")
    elif provider and source_name:
        keys.append(f"{provider}:{source_name}")
    if provider:
        keys.append(provider)
    return tuple(dict.fromkeys(keys))


def is_official_release(
    release: dict[str, Any], official_hosts: frozenset[str] = frozenset()
) -> bool:
    """Whether this release is from the publisher platform for this work."""

    if not official_hosts:
        return (
            source_class(
                provider=release.get("provider"),
                source_key=release.get("source_key"),
                source_name=release.get("source_name"),
            )
            == "official"
        )
    host = release_host(release)
    return bool(
        host
        and any(
            host == wanted or host.endswith("." + wanted) for wanted in official_hosts
        )
    )


def class_for_work(
    release: dict[str, Any], official_hosts: frozenset[str] = frozenset()
) -> str:
    """The source class of a release, seen from the work it belongs to."""

    klass = source_class(
        provider=release.get("provider"),
        source_key=release.get("source_key"),
        source_name=release.get("source_name"),
    )
    if official_hosts:
        # The catalogue knows which platforms publish *this* work: a
        # release from one of them is official, an "official" platform
        # that does not carry the work is just another mirror.
        host = release_host(release)
        if host and any(host == h or host.endswith("." + h) for h in official_hosts):
            return "official"
        if klass == "official":
            return "aggregator"
    return klass


#: Not a source anybody chooses: the operator's own files and Tankarr's work.
OWN_PROVIDERS = EXTERNAL_IMPORT_PROVIDERS | {"local", "adopted"}


ENDED_STATUSES = frozenset(
    {"ended", "completed", "finished", "complete", "cancelled", "canceled"}
)


def completed_chapter_limit(
    *,
    metadata: dict[str, Any] | None = None,
    status: object = None,
    chapter_total: object = None,
) -> Decimal | None:
    """Final catalogue chapter number, only once publication has ended.

    Configured sources define availability while a work is running. A slower
    publisher feed never limits another source or invalidates an owned file.
    """

    if str(status or "").casefold() in ENDED_STATUSES:
        # A manual managed-edition total is an explicit operator decision and
        # therefore wins over the original-work catalogue cardinality.
        total = chapter_total
        if total is None and count_is_reliable(metadata, "chapter"):
            # A count only one catalogue claims is not a frontier: Hansel &
            # Gretel's lone "1 chapter" would otherwise close a 22-chapter
            # series. Corroborated, or from before corroboration existed, it
            # stands; contested or lone, the work has no frontier at all.
            total = (metadata or {}).get("chapter_count")
        if issues := expected_issues(metadata, chapter_total):
            # The last number of a run is not the number of its issues.
            total = issues[-1]
        try:
            number = Decimal(str(total))
        except (ArithmeticError, ValueError, TypeError):
            number = None
        if number is not None and number.is_finite() and number > 0:
            return number
        # An ended work whose length nobody recorded has no usable frontier:
        # falling back to the mapped official source would cut the tail off
        # exactly the works that need it least.
        return None

    return None


def beyond_chapter_limit(release: dict[str, Any], frontier: Decimal | None) -> bool:
    """Whether a release exceeds the reliable total of a completed work."""

    if frontier is None:
        return False
    raw = str(release.get("chapter") or "").strip()
    if not raw:
        return False  # a volume, or an unnumbered release: not a claim
    try:
        number = Decimal(raw)
    except (ArithmeticError, ValueError):
        return False
    return bool(number.is_finite() and number > frontier)


def normalize_source_list(value: object) -> str:
    """Canonical comma-separated list of source keys (order kept, dedup)."""

    seen: list[str] = []
    for raw in str(value or "").split(","):
        token = raw.strip().casefold()
        if not token:
            continue
        if not re.fullmatch(r"[a-z0-9_-]+(?::[a-z0-9_-]+)?", token):
            raise ValueError(
                f"Invalid source key {raw.strip()!r}: use provider, "
                "provider:source-id or provider:source-name (letters, digits, '-')"
            )
        if token not in seen:
            seen.append(token)
    return ",".join(seen)


def release_phase(
    publish_at: object,
    *,
    now: datetime | None = None,
    window_days: int = FRESH_WINDOW_DAYS,
) -> str:
    """``fresh`` when the release came out inside the window, else ``backfill``."""

    raw = str(publish_at or "").strip()
    if not raw:
        return "backfill"
    try:
        published = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return "backfill"
    if published.tzinfo is None:
        published = published.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    return "fresh" if current - published <= timedelta(days=window_days) else "backfill"


def group_phase(
    releases: Iterable[dict[str, Any]], *, now: datetime | None = None
) -> str:
    """A logical chapter is fresh when any of its releases is."""

    return (
        "fresh"
        if any(release_phase(r.get("publish_at"), now=now) == "fresh" for r in releases)
        else "backfill"
    )


@dataclass(frozen=True)
class SourceRanking:
    """Operator preferences: explicit source order per phase."""

    fresh: tuple[str, ...] = ()
    backfill: tuple[str, ...] = ()
    preference_profile: str = "balanced"
    #: The quality profile of the series being ranked, if it has one.
    profile: QualityProfile | None = None

    @classmethod
    def from_settings(
        cls,
        *,
        fresh: object = "",
        backfill: object = "",
        provider_priority: Sequence[str] = (),
        preference_profile: str = "balanced",
    ) -> SourceRanking:
        """Backfill inherits the legacy provider order when it has no list."""

        fresh_keys = tuple(k for k in normalize_source_list(fresh).split(",") if k)
        backfill_keys = tuple(
            k for k in normalize_source_list(backfill).split(",") if k
        )
        if not backfill_keys:
            backfill_keys = tuple(str(name).casefold() for name in provider_priority)
        return cls(
            fresh=fresh_keys,
            backfill=backfill_keys,
            preference_profile=preference_profile,
        )

    def class_order(self, default: str) -> tuple[str, ...]:
        if self.profile is not None:
            return tuple(sorted(PHASE_CLASS_ORDER["fresh"], key=self.profile.position))
        if self.preference_profile == "official":
            return PHASE_CLASS_ORDER["fresh"]
        if self.preference_profile == "curated":
            return ("scan_hq", "origin", "official", "aggregator", "unknown")
        return PHASE_CLASS_ORDER[default]

    def upgrade_key(
        self, release: dict[str, Any], hosts: frozenset[str]
    ) -> tuple[int, int]:
        """Stable preferences only: age, size and transient health cannot cause churn."""
        if self.profile is not None:
            # Only the tier: the order inside one is no reason to download twice.
            if release.get("provider") in OWN_PROVIDERS:
                return 0, 0
            return 2 - self.profile.tier(class_for_work(release, hosts)), 0
        klass = (
            "official"
            if is_official_release(release, hosts)
            else source_class(
                provider=release.get("provider"),
                source_key=release.get("source_key"),
                source_name=release.get("source_name"),
            )
        )
        order = "backfill"
        return self.explicit_rank(release, "backfill"), self.class_order(order).index(
            klass
        )

    def refusals(
        self,
        releases: Iterable[dict[str, Any]],
        official_hosts: frozenset[str] = frozenset(),
    ) -> dict[str, dict[str, str]]:
        """Releases the quality profile does not allow, as release blocks."""

        if self.profile is None:
            return {}
        return {
            str(release["id"]): {"reason": reason, "created_at": ""}
            for release in releases
            if release.get("provider") not in OWN_PROVIDERS
            and (
                reason := self.profile.refusal(class_for_work(release, official_hosts))
            )
        }

    def explicit_rank(self, release: dict[str, Any], phase: str) -> int:
        order = self.fresh if phase == "fresh" else self.backfill
        keys = release_source_keys(release)
        best = len(order)
        for index, wanted in enumerate(order):
            for key in keys:
                # Exact key, or a name prefix ("suwayomi:mangaplus" matches
                # "suwayomi:mangaplusbyshueisha").
                if key == wanted or (
                    ":" in wanted
                    and len(wanted.split(":", 1)[1]) >= 4
                    and key.startswith(wanted)
                ):
                    best = min(best, index)
        return best

    def sort_key(
        self,
        release: dict[str, Any],
        *,
        phase: str,
        official_hosts: frozenset[str] = frozenset(),
        demoted_sources: frozenset[str] = frozenset(),
        health: Mapping[str, int] | None = None,
    ) -> tuple[int | str, ...]:
        """Lower sorts first. Total order: ties end on source key and id.

        ``demoted_sources`` are the sources that keep failing on this work:
        they stay usable, but every healthy source is tried first.
        ``health`` is the perennial standings from measured failures and
        download speed: it orders sources inside their class and follows
        them as their behaviour changes over time.
        """

        klass = class_for_work(release, official_hosts)
        order_name = phase
        class_rank = self.class_order(order_name).index(klass)
        is_volume = str(release.get("release_unit") or "chapter") == "volume" or (
            not release.get("chapter") and bool(release.get("volume"))
        )
        # Backfill prefers whole volumes; fresh releases are chapters by nature.
        unit_penalty = (
            (0 if is_volume else 1) if phase == "backfill" else (1 if is_volume else 0)
        )
        pages = int(release.get("pages") or 0)
        suspect = 1 if 0 < pages < SUSPECT_PAGE_COUNT else 0
        keys = release_source_keys(release)
        demoted = (
            1 if demoted_sources and any(key in demoted_sources for key in keys) else 0
        )
        # The perennial standings: a source that keeps failing, or crawls,
        # sorts behind its class peers; a fast reliable one sorts first.
        # The first key with a record wins - keys go most-specific first,
        # and an unmeasured alias must not hide a measured source.
        standings = NEUTRAL_COMPONENT
        if health:
            for key in keys:
                if key in health:
                    standings = health[key]
                    break
        common = (
            self.explicit_rank(release, phase),
            # A source that keeps failing on this work is the last resort.
            demoted,
            # A whole volume file beats loose chapters from a better class:
            # the unit decision was taken when the map was built.
            unit_penalty,
        )
        quality = (
            class_rank,
            standings,
            suspect,
            -int(release.get("version") or 0),
            -pages,
        )
        identity = (
            str(release.get("source_key") or release.get("provider") or ""),
            str(release.get("id") or ""),
        )
        return (
            2
            if release.get("provider") == "translated"
            else int(release.get("provider") == "assembled"),
            *common,
            *quality,
            _descending(str(release.get("publish_at") or "")),
            *identity,
        )

    def best(
        self,
        releases: Sequence[dict[str, Any]],
        *,
        now: datetime | None = None,
        official_hosts: frozenset[str] = frozenset(),
        demoted_sources: frozenset[str] = frozenset(),
        health: Mapping[str, int] | None = None,
        preferred_source: str | None = None,
    ) -> dict[str, Any] | None:
        phase = group_phase(releases, now=now)
        candidates = list(releases)
        if not candidates:
            return None
        return min(
            candidates,
            key=lambda item: (
                bool(preferred_source)
                and (
                    preferred_source.casefold() not in release_source_keys(item)
                    or any(key in demoted_sources for key in release_source_keys(item))
                ),
                self.sort_key(
                    item,
                    phase=phase,
                    official_hosts=official_hosts,
                    demoted_sources=demoted_sources,
                    health=health,
                ),
            ),
        )


def _descending(text: str) -> str:
    """Map a string so that lexical ascending order equals descending order."""

    return "".join(chr(0x10FFFF - ord(ch)) for ch in text) if text else "￿"


__all__ = [
    "beyond_chapter_limit",
    "completed_chapter_limit",
    "FRESH_WINDOW_DAYS",
    "KNOWN_SOURCE_CLASSES",
    "PHASE_CLASS_ORDER",
    "SourceRanking",
    "group_phase",
    "is_official_release",
    "official_hosts",
    "release_host",
    "normalize_source_list",
    "release_phase",
    "release_source_keys",
    "source_class",
]
