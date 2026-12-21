"""Metron Western comic catalogue provider (optional, user-configured).

Metron (https://metron.cloud) provides a free REST API for Western and European
comic series, single issues, annuals, and collected-edition reprints using HTTP
Basic Auth (``TANKARR_METRON_USERNAME`` + ``TANKARR_METRON_PASSWORD``).

This source is inactive until credentials are configured and is only routed for
comic or unclassified works — never for confirmed manga, manhwa, or manhua.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from tankarr import USER_AGENT
from tankarr.comic_editions import (
    ANNUAL_KIND,
    REGULAR_KIND,
    ComicCollectedEdition,
    ComicIssueRef,
    classify_issue_kind,
    format_issue_label,
    normalize_issue_number,
)
from tankarr.config import Settings
from tankarr.metadata.base import MetadataSource, clean_text
from tankarr.providers.base import ProviderHTTP

MAX_ISSUE_PAGES = 5


def _positive_integer(value: object) -> int | None:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _metron_edition_format(series_type_name: str, title: str) -> str:
    combined = f"{series_type_name} {title}".casefold()
    if "omnibus" in combined:
        return "omnibus"
    if "intégrale" in combined or "integrale" in combined:
        return "integrale"
    if "album" in combined or "bande dessinée" in combined:
        return "european_album"
    if "hardcover" in combined or "hc" in combined.split():
        return "hardcover"
    if "trade paperback" in combined or "tpb" in combined:
        return "tpb"
    if "annual" in combined:
        return "single"
    return "collection"


def normalize_metron_series(payload: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Metron series resource (search item or full detail)."""

    external_id = clean_text(payload.get("id"))
    title = clean_text(payload.get("name") or payload.get("series"))
    year_began = _positive_integer(payload.get("year_began"))
    year_end = _positive_integer(payload.get("year_end"))
    issue_count = _positive_integer(payload.get("issue_count"))
    volume = _positive_integer(payload.get("volume"))

    publisher_raw = payload.get("publisher")
    publisher = (
        clean_text(publisher_raw.get("name"))
        if isinstance(publisher_raw, dict)
        else clean_text(publisher_raw)
    ) or None
    imprint_raw = payload.get("imprint")
    imprint = (
        clean_text(imprint_raw.get("name"))
        if isinstance(imprint_raw, dict)
        else clean_text(imprint_raw)
    ) or None

    series_type_raw = payload.get("series_type")
    series_type_name = (
        clean_text(series_type_raw.get("name"))
        if isinstance(series_type_raw, dict)
        else clean_text(series_type_raw)
    )

    genres = [
        clean_text(g.get("name") if isinstance(g, dict) else g)
        for g in (payload.get("genres") or [])
        if clean_text(g.get("name") if isinstance(g, dict) else g)
    ]

    external_ids: dict[str, str] = {}
    if external_id:
        external_ids["metron"] = external_id
    cv_id = _positive_integer(payload.get("cv_id"))
    if cv_id:
        external_ids["comicvine"] = str(cv_id)
    gcd_id = _positive_integer(payload.get("gcd_id"))
    if gcd_id:
        external_ids["gcd"] = str(gcd_id)

    status = (
        "ended"
        if year_end is not None
        or "one-shot" in series_type_name.casefold()
        or "limited" in series_type_name.casefold()
        else "ongoing"
    )
    cover_url = clean_text(payload.get("image")) or None
    alternate_titles: list[str] = []
    if title and year_began:
        alternate_titles.append(f"{title} ({year_began})")
    if title and volume and volume > 1:
        alternate_titles.append(f"{title} Vol. {volume}")

    url = f"https://metron.cloud/series/{external_id}/" if external_id else None
    links = [{"label": "Metron", "url": url}] if url else []
    tags = ["Comic"]
    if series_type_name:
        tags.append(series_type_name)
    if imprint:
        tags.append(imprint)

    return {
        "source": "metron",
        "external_id": external_id,
        "url": url,
        "title": title,
        "alternate_titles": alternate_titles,
        "description": clean_text(payload.get("desc")),
        "authors": [],
        "creators": [],
        "creator_links": [],
        "genres": genres,
        "tags": tags,
        "publisher": publisher,
        "year": year_began,
        "status": status,
        "work_type": "Comic",
        "content_kind": "comic",
        "catalogue_scope": "publication",
        "original_language": "en",
        "volume_count": None,
        "chapter_count": issue_count,
        "latest_release_chapter": issue_count,
        "rating": None,
        "published_start": str(year_began) if year_began else None,
        "published_end": str(year_end) if year_end else None,
        "cover": {"url": cover_url} if cover_url else None,
        "links": links,
        "external_ids": external_ids,
        "raw": payload,
    }


def normalize_metron_issue(
    payload: dict[str, Any],
    *,
    series_name: str = "",
    series_type: str = "",
) -> dict[str, Any]:
    """Normalize one Metron issue item (from issue_list or issue detail)."""

    issue_id = clean_text(payload.get("id"))
    raw_number = clean_text(payload.get("number"))
    number = normalize_issue_number(raw_number)
    issue_name = clean_text(payload.get("issue"))
    title_list = payload.get("name")
    story_title = (
        clean_text(title_list[0])
        if isinstance(title_list, list) and title_list
        else clean_text(title_list)
    )
    kind = classify_issue_kind(
        title=issue_name or story_title,
        series_type=series_type,
    )
    # Distinguish annual keys from regular issue numbers so #1 never collides.
    issue_key_number = (
        f"Annual {number}" if kind == ANNUAL_KIND and number else number or issue_id
    )
    label = format_issue_label(kind, number)
    display_title = f"{label}: {story_title}" if story_title else issue_name or label

    cover_url = clean_text(payload.get("image")) or None
    release_date = (
        clean_text(payload.get("store_date"))
        or clean_text(payload.get("cover_date"))
        or None
    )
    creators: list[dict[str, Any]] = []
    authors: list[str] = []
    for credit in payload.get("credits") or []:
        if not isinstance(credit, dict):
            continue
        creator_name = clean_text(credit.get("creator"))
        roles = [
            clean_text(r.get("name") if isinstance(r, dict) else r)
            for r in (credit.get("role") or [])
            if clean_text(r.get("name") if isinstance(r, dict) else r)
        ]
        if creator_name:
            if creator_name not in authors:
                authors.append(creator_name)
            creators.append({"name": creator_name, "roles": roles})

    reprints_raw = payload.get("reprints") or []
    reprints: list[dict[str, Any]] = []
    for rep in reprints_raw:
        if not isinstance(rep, dict):
            continue
        rep_id = clean_text(rep.get("id"))
        rep_label = clean_text(rep.get("issue"))
        rep_match = re.search(r"#\s*(\d+(?:\.\d+)?)\s*$", rep_label)
        rep_number = normalize_issue_number(rep_match.group(1)) if rep_match else ""
        rep_run = clean_text(rep_label[: rep_match.start()]) if rep_match else rep_label
        rep_kind = classify_issue_kind(title=rep_label)
        reprints.append(
            {
                "id": rep_id,
                "label": rep_label,
                "run_id": rep_run or series_name,
                "number": rep_number,
                "kind": rep_kind,
            }
        )

    publisher_raw = payload.get("publisher")
    publisher = (
        clean_text(publisher_raw.get("name"))
        if isinstance(publisher_raw, dict)
        else clean_text(publisher_raw)
    ) or None

    url = f"https://metron.cloud/issue/{issue_id}/" if issue_id else None
    return {
        "source": "metron",
        "external_id": issue_id,
        "entity_kind": "issue",
        "issue_kind": kind,
        "issue_number": issue_key_number,
        "volume_number": issue_key_number,
        "issue_title": display_title,
        "description": clean_text(payload.get("desc")),
        "authors": authors,
        "creators": creators,
        "publisher": publisher,
        "release_date": release_date,
        "isbn": clean_text(payload.get("isbn")) or None,
        "upc": clean_text(payload.get("upc")) or None,
        "page_count": _positive_integer(payload.get("page")),
        "cover": {"url": cover_url} if cover_url else None,
        "links": [{"label": "Metron", "url": url}] if url else [],
        "reprints": reprints,
        "work_type": "Comic",
    }


def metron_issues_to_edition_inputs(
    series_name: str,
    issues: list[dict[str, Any]],
    *,
    series_type: str = "",
    language: str = "en",
) -> tuple[list[ComicIssueRef], list[ComicCollectedEdition]]:
    """Convert normalized Metron issue records into read-only edition-map inputs."""

    issue_refs: list[ComicIssueRef] = []
    editions: list[ComicCollectedEdition] = []
    for item in issues:
        reprints = item.get("reprints") or []
        if reprints:
            refs = tuple(
                ComicIssueRef(
                    run_id=str(rep.get("run_id") or series_name),
                    number=str(rep.get("number") or ""),
                    kind=str(rep.get("kind") or REGULAR_KIND),
                    title=str(rep.get("label") or ""),
                    external_id=str(rep.get("id") or "") or None,
                )
                for rep in reprints
                if rep.get("number")
            )
            editions.append(
                ComicCollectedEdition(
                    edition_id=f"metron:{item.get('external_id')}",
                    title=str(item.get("issue_title") or series_name),
                    edition_format=_metron_edition_format(
                        series_type, str(item.get("issue_title") or "")
                    ),
                    language=language,
                    publisher=item.get("publisher"),
                    volume=str(item.get("issue_number") or "") or None,
                    reprints=refs,
                )
            )
        else:
            raw_num = str(item.get("issue_number") or "")
            clean_num = normalize_issue_number(
                re.sub(r"^annual\s+", "", raw_num, flags=re.IGNORECASE)
            )
            if not clean_num:
                continue
            issue_refs.append(
                ComicIssueRef(
                    run_id=series_name,
                    number=clean_num,
                    kind=str(item.get("issue_kind") or REGULAR_KIND),
                    title=str(item.get("issue_title") or ""),
                    external_id=str(item.get("external_id") or "") or None,
                    release_date=item.get("release_date"),
                )
            )
    return issue_refs, editions


class MetronMetadataSource(MetadataSource):
    name = "metron"
    label = "Metron"
    supports_series = True
    supports_volumes = True
    automatic_matching = True

    def __init__(self, settings: Settings):
        self.settings = settings
        self.api_url = settings.metron_api_url.rstrip("/")
        auth = (
            httpx.BasicAuth(settings.metron_username, settings.metron_password)
            if settings.metron_username and settings.metron_password
            else None
        )
        self.api = ProviderHTTP(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout_seconds=min(settings.request_timeout_seconds, 20.0),
            requests_per_second=0.5,
            auth=auth,
        )

    @property
    def configured(self) -> bool:
        return bool(self.settings.metron_username and self.settings.metron_password)

    @property
    def unavailable_reason(self) -> str | None:
        if self.configured:
            return None
        return (
            "Set TANKARR_METRON_USERNAME and TANKARR_METRON_PASSWORD to enable Metron"
        )

    async def search_series(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        cleaned = clean_text(query)
        if not cleaned:
            return []
        response = await self.api.request(
            "GET",
            f"{self.api_url}/series/",
            params={"name": cleaned},
        )
        payload = response.json()
        results = payload.get("results") if isinstance(payload, dict) else None
        if not isinstance(results, list):
            return []
        return [
            normalize_metron_series(item)
            for item in results[: max(1, limit)]
            if isinstance(item, dict) and item.get("id")
        ]

    async def get_series(self, external_id: str) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError(self.unavailable_reason or "Metron not configured")
        token = clean_text(external_id)
        if not token.isdigit():
            raise ValueError("Metron series identifiers are numeric")
        response = await self.api.request("GET", f"{self.api_url}/series/{token}/")
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise RuntimeError("Metron returned no series resource")
        return normalize_metron_series(payload)

    async def list_volumes(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        if not self.configured:
            return []
        external_ids = series.get("external_ids") or {}
        metron_id = clean_text(external_ids.get("metron"))
        if not metron_id or not metron_id.isdigit():
            return []
        series_name = clean_text(series.get("title"))
        raw = series.get("raw") if isinstance(series.get("raw"), dict) else {}
        st = raw.get("series_type")
        series_type = (
            clean_text(st.get("name")) if isinstance(st, dict) else clean_text(st)
        )

        items: list[dict[str, Any]] = []
        next_url: str | None = f"{self.api_url}/series/{metron_id}/issue_list/"
        for _ in range(MAX_ISSUE_PAGES):
            if not next_url:
                break
            response = await self.api.request("GET", next_url)
            payload = response.json()
            if not isinstance(payload, dict):
                break
            results = payload.get("results") or []
            if not isinstance(results, list) or not results:
                break
            for entry in results:
                if isinstance(entry, dict):
                    items.append(
                        normalize_metron_issue(
                            entry,
                            series_name=series_name,
                            series_type=series_type,
                        )
                    )
            next_candidate = payload.get("next")
            next_url = str(next_candidate) if next_candidate else None
        return items

    async def search_volume(
        self,
        series: dict[str, Any],
        volume: str,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        issues = await self.list_volumes(series)
        target = normalize_issue_number(volume).casefold()
        raw_target = clean_text(volume).casefold()
        return [
            item
            for item in issues
            if str(item.get("issue_number") or "").casefold() in {target, raw_target}
        ][: max(1, limit)]

    async def get_issue(self, issue_id: str) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError(self.unavailable_reason or "Metron not configured")
        token = clean_text(issue_id)
        if not token.isdigit():
            raise ValueError("Metron issue identifiers are numeric")
        response = await self.api.request("GET", f"{self.api_url}/issue/{token}/")
        payload = response.json()
        if not isinstance(payload, dict) or not payload.get("id"):
            raise RuntimeError("Metron returned no issue resource")
        return normalize_metron_issue(payload)

    async def aclose(self) -> None:
        await self.api.aclose()


__all__ = [
    "MetronMetadataSource",
    "metron_issues_to_edition_inputs",
    "normalize_metron_issue",
    "normalize_metron_series",
]
