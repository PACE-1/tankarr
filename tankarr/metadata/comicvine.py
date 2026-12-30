"""Comic Vine: Western comic runs with covers and descriptions."""

from __future__ import annotations

import re
from typing import Any

import httpx

from tankarr.comic_editions import normalize_issue_number
from tankarr.config import Settings
from tankarr.metadata.base import MetadataSource, clean_text
from tankarr.providers.base import ProviderHTTP
from tankarr.release_kind import title_tokens

API_URL = "https://comicvine.gamespot.com/api"
USER_AGENT = "Tankarr (https://github.com/Renzodef/tankarr)"
PAGE_SIZE = 100
MAX_ISSUE_PAGES = 30
# Far above a real description, far below what a manual work accepts.
MAX_DESCRIPTION = 5_000
# Comic Vine names no language: these lead, and their runs need no publisher
# in the name to be told from a translation.
ENGLISH_PUBLISHERS = frozenset(
    {
        "Marvel",
        "DC Comics",
        "Image",
        "Dark Horse Comics",
        "IDW Publishing",
        "Boom! Studios",
        "Dynamite Entertainment",
        "Vertigo",
    }
)


def _number(value: object) -> int | None:
    try:
        number = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _cover(payload: dict[str, Any]) -> dict[str, str] | None:
    image = payload.get("image") or {}
    url = clean_text(image.get("original_url") or image.get("super_url"))
    # Comic Vine shows a placeholder where it has no picture.
    return {"url": url} if url and "blank.png" not in url else None


_CELL_END = re.compile(r"</(?:td|th)\s*>", re.IGNORECASE)
_BLOCK_EDGE = re.compile(
    r"</?(?:p|div|h[1-6]|ul|ol|li|table|caption|thead|tbody|tr|blockquote|figure"
    r"|figcaption)\b[^>]*>",
    re.IGNORECASE,
)


def _plain(value: object) -> str:
    """Text without tags, keeping apart what the page shows apart."""

    markup = _BLOCK_EDGE.sub("\n", _CELL_END.sub(" ", str(value or "")))
    lines = (" ".join(line.split()) for line in clean_text(markup).splitlines())
    return "\n".join(line for line in lines if line)


def _text(payload: dict[str, Any]) -> str:
    text = _plain(payload.get("deck")) or _plain(payload.get("description"))
    return text[:MAX_DESCRIPTION]


# Publishers of erotic comics only. Comic Vine rates nothing by age.
ADULT_PUBLISHERS = frozenset(
    {
        "amerotica",
        "carnal comics",
        "class comics",
        "eros comix",
        "eurotica",
        "fakku",
    }
)
_ADULT_WORDS = re.compile(
    r"\b(?:erotic(?:a|ally)?|porn(?:o|ographic|ography)?|hentai|xxx|x-rated|nsfw"
    r"|bdsm|adults[ -]only|sexually explicit)\b",
    re.IGNORECASE,
)


def names_adult_content(name: str, publisher: str | None, description: str) -> bool:
    """Whether the record itself says so. A silent record proves nothing."""

    return (publisher or "").casefold() in ADULT_PUBLISHERS or bool(
        _ADULT_WORDS.search(f"{name}\n{description}")
    )


def run_title(name: str, year: int | None, publisher: str | None) -> str:
    """Runs share names, and the title names the folder: tell them apart."""

    marks = [str(year)] if year else []
    if publisher and publisher not in ENGLISH_PUBLISHERS:
        marks.append(publisher)
    return f"{name} ({', '.join(marks)})" if name and marks else name


def numbered_from_one(payload: dict[str, Any]) -> bool:
    """Whether issues 1 to the count are the issues of this run."""

    first = clean_text((payload.get("first_issue") or {}).get("issue_number"))
    last = clean_text((payload.get("last_issue") or {}).get("issue_number"))
    return first == "1" and last == str(payload.get("count_of_issues"))


def run_key(record: dict[str, Any]) -> str:
    """What the names of two runs of one title have in common."""

    words = title_tokens(record["run_name"])
    return " ".join(words[1:] if words[:1] == ["the"] and len(words) > 1 else words)


# How Comic Vine names the one issue, or every issue, of a collected edition.
_BOOK_NAME = re.compile(
    r"(?:vol(?:ume)?s?\.?\s*\d+|(?:hc|sc|tpb|gn)\b|hard\s?cover|soft\s?cover"
    r"|trade paperback|omnibus|(?:absolute|deluxe) edition)",
    re.IGNORECASE,
)
_COLLECTS = re.compile(
    r"\bcollected editions? of\b"
    r"|^(?:series|set) of (?:\S+ ){0,3}?(?:hard\s?covers|(?:trade[ -])?paperbacks)\b"
    r"|\b(?:hard\s?covers?|paperbacks?|omnibus(?:es)?|editions?|tpbs?|trades?)\b"
    r"[^.]{0,60}?\b(?:collect(?:s|ing)|reprint(?:s|ing))\b"
    r"|^collect(?:s|ing)\b|\. collects\b",
    re.IGNORECASE,
)
# From here on a description lists the books that collect the run itself.
_COLLECTED_IN = re.compile(r"\bcollected (?:in|editions?(?! of\b))\b", re.IGNORECASE)


def is_collected(payload: dict[str, Any]) -> bool:
    """Whether a Comic Vine volume is a line of books, not of issues.

    "Absolute Batman" is a monthly from 2024 and its hardcovers from 2025.
    """

    names = [
        clean_text((payload.get(key) or {}).get("name"))
        for key in ("first_issue", "last_issue")
    ]
    if all(_BOOK_NAME.match(name) for name in names):
        return True
    text = " ".join(f"{_plain(payload.get('deck'))} {_text(payload)}".split())
    return bool(_COLLECTS.search(_COLLECTED_IN.split(text)[0]))


def normalize_volume(payload: dict[str, Any]) -> dict[str, Any]:
    """A Comic Vine "volume", which is what Tankarr calls a comic run."""

    external_id = clean_text(payload.get("id"))
    name = clean_text(payload.get("name"))
    year = _number(payload.get("start_year"))
    issues = _number(payload.get("count_of_issues"))
    publisher = clean_text((payload.get("publisher") or {}).get("name")) or None
    url = f"https://comicvine.gamespot.com/volume/4050-{external_id}/"
    title = run_title(name, year, publisher)
    return {
        "source": "comicvine",
        "external_id": external_id,
        "url": url,
        "title": title,
        # Without the year and publisher.
        "run_name": name,
        "alternate_titles": [name] if name != title else [],
        "numbered_from_one": numbered_from_one(payload),
        "collected": is_collected(payload),
        "description": _text(payload),
        "authors": [],
        "creators": [],
        "creator_links": [],
        "genres": [],
        "tags": ["Comic"],
        "publisher": publisher,
        "year": year,
        "status": None,
        "work_type": "Comic",
        "content_kind": "comic",
        "catalogue_scope": "work",
        "original_language": "en",
        "volume_count": None,
        "chapter_count": issues,
        "latest_release_chapter": issues,
        "rating": None,
        "published_start": str(year) if year else None,
        "published_end": None,
        "cover": _cover(payload),
        "links": [{"label": "Comic Vine", "url": url}],
        "external_ids": {"comicvine": external_id},
    }


def normalize_issue(payload: dict[str, Any]) -> dict[str, Any]:
    number = normalize_issue_number(clean_text(payload.get("issue_number")))
    name = clean_text(payload.get("name"))
    url = clean_text(payload.get("site_detail_url"))
    return {
        "source": "comicvine",
        "external_id": clean_text(payload.get("id")),
        "entity_kind": "issue",
        "issue_kind": "regular",
        "issue_number": number,
        "volume_number": number,
        "issue_title": f"#{number}: {name}" if name else f"#{number}",
        "description": _text(payload),
        "authors": [],
        "creators": [],
        "publisher": None,
        "release_date": clean_text(
            payload.get("store_date") or payload.get("cover_date")
        )
        or None,
        "cover": _cover(payload),
        "links": [{"label": "Comic Vine", "url": url}] if url else [],
        "reprints": [],
        "work_type": "Comic",
    }


class ComicVineMetadataSource(MetadataSource):
    name = "comicvine"
    label = "Comic Vine"
    supports_series = True
    supports_volumes = True
    # A run is chosen by a person in Add New, never guessed from a title.
    automatic_matching = False

    def __init__(self, settings: Settings):
        self.api_key = (settings.comicvine_api_key or "").strip()
        self.api = ProviderHTTP(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout_seconds=min(settings.request_timeout_seconds, 20.0),
            # 200 requests an hour for each kind of resource.
            requests_per_second=1.0,
        )

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def unavailable_reason(self) -> str | None:
        return None if self.configured else "Set TANKARR_COMICVINE_API_KEY"

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("Comic Vine not configured")
        try:
            response = await self.api.request(
                "GET",
                f"{API_URL}/{path}/",
                params={"api_key": self.api_key, "format": "json", **params},
            )
        except httpx.HTTPError as exc:
            # The error text holds the address, and the address holds the key.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            raise RuntimeError(
                f"Comic Vine request failed ({status or type(exc).__name__})"
            ) from None
        payload = response.json()
        if not isinstance(payload, dict) or payload.get("error") != "OK":
            raise RuntimeError("Comic Vine refused the request")
        return payload

    async def search_series(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        if not self.configured or not clean_text(query):
            return []
        payload = await self._get(
            "search", resources="volume", query=clean_text(query), limit=limit
        )
        return [
            normalize_volume(item)
            for item in payload.get("results") or []
            if item.get("id") and item.get("name")
        ]

    async def same_year_runs(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        """The other English-language runs that share the name and the year.

        Spider-Gwen began twice in 2015. Releases name both alike.
        """

        run_id = clean_text((series.get("external_ids") or {}).get("comicvine"))
        if not run_id:
            return []
        run = await self.get_series(run_id)
        name = run_key(run)
        found = await self.search_series(run["run_name"], limit=PAGE_SIZE)
        return [
            item
            for item in found
            if item["external_id"] != run_id
            and run_key(item) == name
            and item["year"] == run["year"]
            and item["publisher"] in ENGLISH_PUBLISHERS | {run["publisher"]}
            and not item["collected"]
        ]

    async def get_series(self, external_id: str) -> dict[str, Any]:
        if not clean_text(external_id).isdigit():
            raise ValueError("Comic Vine volume identifiers are numeric")
        payload = await self._get(f"volume/4050-{clean_text(external_id)}")
        return normalize_volume(payload.get("results") or {})

    async def list_volumes(self, series: dict[str, Any]) -> list[dict[str, Any]]:
        volume_id = clean_text((series.get("external_ids") or {}).get("comicvine"))
        if not self.configured or not volume_id.isdigit():
            return []
        issues: list[dict[str, Any]] = []
        for page in range(MAX_ISSUE_PAGES):
            payload = await self._get(
                "issues",
                filter=f"volume:{volume_id}",
                offset=page * PAGE_SIZE,
                limit=PAGE_SIZE,
            )
            results = payload.get("results") or []
            issues.extend(normalize_issue(item) for item in results)
            total = payload.get("number_of_total_results") or 0
            if not results or len(issues) >= total:
                break
        return issues

    async def aclose(self) -> None:
        await self.api.aclose()
