"""MangaDex volume cover catalogue, matched strictly by cross-catalogue ID.

MangaDex serves official tankobon volume cover art without requiring an API key.
To avoid title-matching ambiguity, this source only links a series when an exact
MangaDex UUID is already known or when a candidate's ``attributes.links`` matches
an exact cross-catalogue identifier (AniList, MyAnimeList, MangaUpdates, or Kitsu)
from the series record.
"""

from __future__ import annotations

import re
from typing import Any

from tankarr import USER_AGENT
from tankarr.config import Settings
from tankarr.metadata.base import MetadataSource, clean_text
from tankarr.providers.base import ProviderHTTP

API_BASE = "https://api.mangadex.org"
COVERS_BASE = "https://uploads.mangadex.org/covers"
UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
CONTENT_RATINGS = ("safe", "suggestive", "erotica", "pornographic")
MAX_COVER_PAGES = 5
COVERS_PAGE_LIMIT = 100


def normalize_volume_token(value: object) -> str | None:
    """Normalize a volume label like ``'01'`` or ``'1.0'`` to ``'1'``."""

    raw = clean_text(value)
    if not raw:
        return None
    try:
        numeric = float(raw)
    except ValueError:
        return None
    if numeric <= 0:
        return None
    if numeric.is_integer():
        return str(int(numeric))
    return f"{numeric:g}"


def _mangaupdates_variants(value: object) -> set[str]:
    """Return equivalent base-36 and numeric forms of a MangaUpdates ID."""

    token = clean_text(value).casefold()
    if not token:
        return set()
    variants = {token}
    if token.isdigit():
        # Convert decimal MangaUpdates ID to base-36 slug too.
        number = int(token)
        digits = "0123456789abcdefghijklmnopqrstuvwxyz"
        chars: list[str] = []
        while number > 0:
            number, rem = divmod(number, 36)
            chars.append(digits[rem])
        if chars:
            variants.add("".join(reversed(chars)))
    elif re.fullmatch(r"[0-9a-z]+", token):
        try:
            variants.add(str(int(token, 36)))
        except ValueError:
            pass
    return variants


def _candidate_matches_external_ids(
    links: dict[str, Any], external_ids: dict[str, str]
) -> bool:
    """Return True when a MangaDex manga shares an exact cross-catalogue ID."""

    if not isinstance(links, dict):
        return False
    direct_checks = (
        ("al", "anilist"),
        ("mal", "myanimelist"),
        ("kt", "kitsu"),
    )
    for md_key, series_key in direct_checks:
        expected = clean_text(external_ids.get(series_key))
        actual = clean_text(links.get(md_key))
        if expected and actual and expected.casefold() == actual.casefold():
            return True
    expected_mu = clean_text(external_ids.get("mangaupdates"))
    actual_mu = clean_text(links.get("mu"))
    if expected_mu and actual_mu:
        if _mangaupdates_variants(expected_mu) & _mangaupdates_variants(actual_mu):
            return True
    return False


def _select_best_cover(
    covers: list[dict[str, Any]],
    *,
    preferred_language: str,
    original_language: str,
) -> dict[str, Any]:
    """Choose the best cover for one volume, preferring requested then original locale."""

    def rank(item: dict[str, Any]) -> tuple[int, str]:
        attrs = item.get("attributes") or {}
        locale = clean_text(attrs.get("locale")).casefold()
        if preferred_language and locale == preferred_language:
            priority = 3
        elif original_language and locale == original_language:
            priority = 2
        elif locale == "ja":
            priority = 1
        else:
            priority = 0
        return (priority, str(attrs.get("updatedAt") or attrs.get("createdAt") or ""))

    return max(covers, key=rank)


def normalize_mangadex_covers(
    manga_uuid: str,
    covers: list[dict[str, Any]],
    *,
    preferred_language: str = "en",
    original_language: str = "ja",
) -> list[dict[str, Any]]:
    """Group MangaDex cover_art records into one volume entry per volume number."""

    by_volume: dict[str, list[dict[str, Any]]] = {}
    for item in covers:
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") or {}
        file_name = clean_text(attrs.get("fileName"))
        volume = normalize_volume_token(attrs.get("volume"))
        if not file_name or not volume:
            continue
        by_volume.setdefault(volume, []).append(item)

    results: list[dict[str, Any]] = []
    pref = clean_text(preferred_language).casefold()
    orig = clean_text(original_language).casefold()
    for volume, group in sorted(by_volume.items(), key=lambda pair: float(pair[0])):
        chosen = _select_best_cover(
            group, preferred_language=pref, original_language=orig
        )
        attrs = chosen.get("attributes") or {}
        file_name = clean_text(attrs.get("fileName"))
        cover_id = clean_text(chosen.get("id")) or f"{manga_uuid}:v{volume}"
        results.append(
            {
                "source": "mangadex",
                "external_id": cover_id,
                "volume_number": volume,
                "issue_number": volume,
                "issue_title": f"Volume {volume}",
                "description": clean_text(attrs.get("description")),
                "cover": {"url": f"{COVERS_BASE}/{manga_uuid}/{file_name}"},
                "links": [
                    {
                        "label": "MangaDex",
                        "url": f"https://mangadex.org/title/{manga_uuid}",
                    }
                ],
                "work_type": "Manga",
            }
        )
    return results


class MangaDexMetadataSource(MetadataSource):
    name = "mangadex"
    label = "MangaDex"
    supports_series = False
    supports_volumes = True
    automatic_matching = False

    def __init__(self, settings: Settings):
        self.settings = settings
        self.api = ProviderHTTP(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout_seconds=min(settings.request_timeout_seconds, 15.0),
            requests_per_second=2.0,
        )

    @property
    def configured(self) -> bool:
        return True

    async def search_series(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        return []

    async def get_series(self, external_id: str) -> dict[str, Any]:
        raise NotImplementedError(
            "MangaDex is configured as a volume-cover source only"
        )

    async def _resolve_manga_uuid(self, series: dict[str, Any]) -> str | None:
        external_ids = {
            str(k).casefold(): str(v).strip()
            for k, v in (series.get("external_ids") or {}).items()
            if v not in (None, "")
        }
        direct = external_ids.get("mangadex", "")
        if UUID_PATTERN.fullmatch(direct):
            return direct

        has_cross_id = any(
            external_ids.get(key)
            for key in ("anilist", "myanimelist", "mangaupdates", "kitsu")
        )
        title = clean_text(series.get("title"))
        if not has_cross_id or not title:
            return None

        params: list[tuple[str, str]] = [
            ("title", title),
            ("limit", "10"),
            *[("contentRating[]", rating) for rating in CONTENT_RATINGS],
        ]
        response = await self.api.request("GET", f"{API_BASE}/manga", params=params)
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, list):
            return None

        matched_ids: list[str] = []
        for item in data:
            if not isinstance(item, dict):
                continue
            manga_id = clean_text(item.get("id"))
            links = (item.get("attributes") or {}).get("links") or {}
            if UUID_PATTERN.fullmatch(manga_id) and _candidate_matches_external_ids(
                links, external_ids
            ):
                if manga_id not in matched_ids:
                    matched_ids.append(manga_id)
        return matched_ids[0] if len(matched_ids) == 1 else None

    async def list_volumes(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        manga_uuid = await self._resolve_manga_uuid(series)
        if not manga_uuid:
            return []

        all_covers: list[dict[str, Any]] = []
        for page in range(MAX_COVER_PAGES):
            offset = page * COVERS_PAGE_LIMIT
            params = [
                ("manga[]", manga_uuid),
                ("limit", str(COVERS_PAGE_LIMIT)),
                ("offset", str(offset)),
                ("order[volume]", "asc"),
            ]
            response = await self.api.request("GET", f"{API_BASE}/cover", params=params)
            payload = response.json()
            batch = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(batch, list) or not batch:
                break
            all_covers.extend(batch)
            total = int(payload.get("total") or 0)
            if len(all_covers) >= total or len(batch) < COVERS_PAGE_LIMIT:
                break

        return normalize_mangadex_covers(
            manga_uuid,
            all_covers,
            preferred_language=str(series.get("preferred_language") or "en"),
            original_language=str(series.get("original_language") or "ja"),
        )

    async def aclose(self) -> None:
        await self.api.aclose()


__all__ = [
    "MangaDexMetadataSource",
    "normalize_mangadex_covers",
    "normalize_volume_token",
]
