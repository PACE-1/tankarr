"""Comic Vine: Western comic runs with covers and descriptions."""

from __future__ import annotations

import re
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from typing import Any

import httpx

from tankarr.comic_editions import normalize_issue_number
from tankarr.config import Settings
from tankarr.metadata.base import MetadataSource, clean_text
from tankarr.providers.base import ProviderHTTP, ProviderUnavailableError
from tankarr.release_kind import title_tokens

API_URL = "https://comicvine.gamespot.com/api"
USER_AGENT = "Tankarr (https://github.com/Renzodef/tankarr)"
PAGE_SIZE = 100
MAX_ISSUE_PAGES = 30
HOUR = 3600.0
# What a key may ask in an hour, for each kind of resource.
HOURLY_LIMIT = 200
# From here on background work waits, and the rest is for people. One run takes
# two or three requests of a kind, a long one with rivals many more.
BACKGROUND_LIMIT = 120
# How long nothing of a kind is asked after Comic Vine said "too many".
PAUSE_SECONDS = 900.0
# Far above a real description, far below what a manual work accepts.
MAX_DESCRIPTION = 5_000
# Comic Vine names no language: these lead, and their runs need no publisher
# in the name to be told from a translation. Without the words that one record
# has and another has not ("Titan", "Titan Comics"); a foreign branch such as
# "Marvel Italia" keeps its own name.
_ENGLISH_PUBLISHERS = frozenset(
    {
        "2000 ad",
        "abstract",
        "action lab",
        "aftershock",
        "ahoy",
        "albatross funny",
        "antarctic",
        "archie",
        "aspen mlt",
        "avatar",
        "awa",
        "black mask",
        "bongo",
        "boom",
        "cartoon",
        "charlton",
        "chaos",
        "crossgen",
        "dark horse",
        "dc",
        "dc black label",
        "defiant",
        "devil s due",
        "drawn quarterly",
        "dstlry",
        "dynamite",
        "eclipse",
        "fantagraphics",
        "fawcett",
        "gold key",
        "harvey",
        "icon",
        "idw",
        "image",
        "kitchen sink",
        "mad cave",
        "malibu",
        "marvel",
        "milestone",
        "mirage",
        "now",
        "oni",
        "quality",
        "rebellion",
        "red 5",
        "scout",
        "skybound",
        "slave labor graphics",
        "source point",
        "titan",
        "top cow",
        "top shelf",
        "udon",
        "valiant",
        "vault",
        "vertigo",
        "viper",
        "warren",
        "wildstorm",
        "zenescope",
    }
)
_COMPANY_WORDS = frozenset(
    "books comic comics co company corporation entertainment group inc llc ltd "
    "press productions publications publishing studios".split()
)


def is_english_publisher(publisher: str | None) -> bool:
    words = re.findall(r"[^\W_]+", (publisher or "").casefold())
    return " ".join(w for w in words if w not in _COMPANY_WORDS) in _ENGLISH_PUBLISHERS


def original_language(publisher: str | None) -> str | None:
    """English for the publishers known for it; of others nothing is known."""

    return "en" if is_english_publisher(publisher) else None


class ComicVineError(RuntimeError):
    """``status_code``: what the failure amounts to, as an HTTP status."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class ComicVineNotFound(ComicVineError):
    """There is no such run."""


class ComicVineLimit(ComicVineError):
    """The key has no requests left for now."""

    quota_reason = "Hourly limit reached; Tankarr asks again when it has passed"

    def __init__(self) -> None:
        super().__init__("Comic Vine's hourly limit is reached", 429)


class HourlyBudget:
    """What was asked of each kind of resource in the last hour.

    It starts empty with every start of Tankarr. When the key was used before,
    or by another program, the answer of Comic Vine starts the pause.
    """

    def __init__(self) -> None:
        self._spent: dict[str, deque[float]] = defaultdict(deque)
        self._paused_until: dict[str, float] = {}

    def left(self, resource: str, limit: int = HOURLY_LIMIT) -> int:
        now = time.monotonic()
        if now < self._paused_until.get(resource, now):
            return 0
        spent = self._spent[resource]
        while spent and now - spent[0] >= HOUR:
            spent.popleft()
        return max(0, limit - len(spent))

    def spend(self, resource: str, requests: int = 1) -> None:
        self._spent[resource].extend([time.monotonic()] * requests)

    def pause(self, resource: str) -> None:
        self._paused_until[resource] = time.monotonic() + PAUSE_SECONDS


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
    if publisher and not is_english_publisher(publisher):
        marks.append(publisher)
    return f"{name} ({', '.join(marks)})" if name and marks else name


def numbered_from_one(payload: dict[str, Any]) -> bool:
    """Whether issues 1 to the count are the issues of this run."""

    first = clean_text((payload.get("first_issue") or {}).get("issue_number"))
    last = clean_text((payload.get("last_issue") or {}).get("issue_number"))
    return first == "1" and last == str(payload.get("count_of_issues"))


def name_key(name: str) -> str:
    """A name without punctuation, accents and a leading "The"."""

    words = title_tokens(name)
    return " ".join(words[1:] if words[:1] == ["the"] and len(words) > 1 else words)


def run_key(record: dict[str, Any]) -> str:
    """What the names of two runs of one title have in common."""

    return name_key(record["run_name"])


_NAME_AND_YEAR = re.compile(r"(.+?)\s+(?:\(((?:19|20)\d{2})\)|((?:19|20)\d{2}))")


def name_and_year(query: str) -> tuple[str, int | None]:
    """A search for one run: "Batman (2016)" is the Batman of 2016.

    Comic Vine looks for the year among the words of the names, where it never
    is. A number of the future is part of the name: "Spider-Man 2099".
    """

    found = _NAME_AND_YEAR.fullmatch(query)
    year = int(found[2] or found[3]) if found else None
    if found is None or year is None or year > datetime.now(UTC).year + 1:
        return query, None
    return found[1], year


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


def _other_names(payload: dict[str, Any], name: str, title: str) -> list[str]:
    """The bare name and the aliases: "Teenage Mutant Ninja Turtles: The Last
    Ronin" for what Comic Vine calls "TMNT: The Last Ronin"."""

    aliases = str(payload.get("aliases") or "").splitlines()
    names = dict.fromkeys(clean_text(item) for item in [name, *aliases])
    return [item for item in names if item and item != title]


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
        "alternate_titles": _other_names(payload, name, title),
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
        "original_language": original_language(publisher),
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
            requests_per_second=1.0,
        )
        self.budget = HourlyBudget()

    @property
    def configured(self) -> bool:
        return bool(self.api_key)

    @property
    def unavailable_reason(self) -> str | None:
        return None if self.configured else "Set TANKARR_COMICVINE_API_KEY"

    def ready_for_background(self) -> bool:
        """Whether work nobody waits for may ask about another run."""

        return all(
            self.budget.left(resource, BACKGROUND_LIMIT)
            for resource in ("search", "volume", "issues")
        )

    async def _get(self, path: str, **params: Any) -> dict[str, Any]:
        if not self.configured:
            raise RuntimeError("Comic Vine not configured")
        resource = path.partition("/")[0]
        if not self.budget.left(resource):
            raise ComicVineLimit
        self.budget.spend(resource)
        try:
            response = await self.api.request(
                "GET",
                f"{API_URL}/{path}/",
                params={"api_key": self.api_key, "format": "json", **params},
            )
        except (httpx.HTTPError, ProviderUnavailableError) as exc:
            # The error text holds the address, and the address holds the key.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            if isinstance(exc, ProviderUnavailableError):
                status = exc.status_code
                # It was sent again before it was given up.
                self.budget.spend(resource, self.api.max_attempts - 1)
            # 420 is its own way to say too many requests.
            if status in {420, 429}:
                self.budget.pause(resource)
                raise ComicVineLimit from None
            raise (ComicVineNotFound if status == 404 else ComicVineError)(
                f"Comic Vine request failed ({status or type(exc).__name__})",
                status or 503,
            ) from None
        self.budget.spend(
            resource, len(response.extensions.get("tankarr_retry_statuses", ()))
        )
        payload = response.json()
        code = payload.get("status_code") if isinstance(payload, dict) else None
        if code == 101:
            raise ComicVineNotFound("Comic Vine has no such run", 404)
        if code == 107:
            self.budget.pause(resource)
            raise ComicVineLimit
        if not isinstance(payload, dict) or payload.get("error") != "OK":
            raise ComicVineError("Comic Vine refused the request")
        return payload

    async def search_series(
        self, query: str, limit: int = 10, *, page: int = 1
    ) -> list[dict[str, Any]]:
        if not self.configured or not clean_text(query):
            return []
        payload = await self._get(
            "search",
            resources="volume",
            query=clean_text(query),
            limit=limit,
            **({"page": page} if page > 1 else {}),
        )
        return [
            normalize_volume(item)
            for item in payload.get("results") or []
            if item.get("id") and item.get("name")
        ]

    async def find_runs(self, query: str) -> list[dict[str, Any]]:
        """Every run a person may mean, the likeliest first.

        Two thousand volumes have "Batman" in their name and the monthly of
        2016 is the thirty-sixth of them, behind its translations.
        """

        query = " ".join(query.split())
        name, year = name_and_year(query)
        found = await self.search_series(name, limit=PAGE_SIZE)

        def names(run: dict[str, Any]) -> set[str]:
            return {run_key(run), *map(name_key, run["alternate_titles"])}

        def is_asked(run: dict[str, Any]) -> bool:
            return (
                name_key(name) in names(run)
                and run["year"] == year
                and is_english_publisher(run["publisher"])
            )

        if year is not None and not any(map(is_asked, found)):
            # Further down, or the year is part of the name ("Blade Runner 2019").
            found += await self.search_series(query, limit=PAGE_SIZE)
            if not any(map(is_asked, found)) and len(found) >= PAGE_SIZE:
                found += await self.search_series(name, limit=PAGE_SIZE, page=2)

        known_year = any(map(is_asked, found))

        def is_year(run: dict[str, Any]) -> bool:
            if run["year"] is None or year is None or run["year"] == year:
                return run["year"] == year
            # "Avengers 2012" went on sale in December and is dated 2013.
            return (
                not known_year
                and abs(run["year"] - year) == 1
                and is_english_publisher(run["publisher"])
            )

        def distance(run: dict[str, Any]) -> int:
            if run["run_name"].casefold() == query.casefold():
                return 0
            if name_key(query) in names(run):
                return 1
            if name_key(name) not in names(run):
                return 4
            return 2 if is_year(run) else 3

        return sorted(
            {run["external_id"]: run for run in found}.values(),
            key=lambda run: (
                distance(run),
                # Comic Vine names no language: the English-language
                # publishers lead the translations.
                not is_english_publisher(run["publisher"]),
                # The books that collect a run trail the run itself.
                run["collected"],
                run["chapter_count"] == 1,
            ),
        )

    async def run_family(
        self, series: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """This run, and the other English-language runs of its name and year.

        Spider-Gwen began twice in 2015. Releases name both alike.
        """

        run_id = clean_text((series.get("external_ids") or {}).get("comicvine"))
        if not run_id:
            return None, []
        run = await self.get_series(run_id)
        name = run_key(run)
        found = await self.search_series(run["run_name"], limit=PAGE_SIZE)
        return run, [
            item
            for item in found
            if item["external_id"] != run_id
            and run_key(item) == name
            and item["year"] == run["year"]
            and (
                item["publisher"] == run["publisher"]
                or is_english_publisher(item["publisher"])
            )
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
