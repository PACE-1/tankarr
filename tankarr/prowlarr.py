from __future__ import annotations

import asyncio
import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from html import unescape
from time import monotonic
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from tankarr import USER_AGENT
from tankarr.config import Settings
from tankarr.http import async_client
from tankarr.sabnzbd import nzb_pseudo_hash
from tankarr.search_quota import SearchQuota
from tankarr.torrent_utils import (
    INFO_HASH_PATTERN,
    MAX_TORRENT_BYTES,
    SHORTEST_PAGE,
    cap_per_protocol,
    magnet_info_hash,
    release_match_score,
    release_number_hints,
    torrent_info_hash,
)

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
STANDARD_BOOK_CATEGORIES = {
    7000: "Books",
    7010: "Magazines",
    7020: "EBooks",
    7030: "Comics",
    7040: "Technical",
    7050: "Other books",
    7060: "Foreign books",
}
BOOK_CATEGORY_PATTERN = re.compile(
    r"(?:^|[\s/_-])(?:books?|e-?books?|comics?|manga|literature|mags?|"
    r"magazines?|novels?|fumetti)(?:$|[\s/_-])",
    re.IGNORECASE,
)
NON_ENGLISH_RELEASE_TAG_PATTERN = re.compile(
    r"(?:\[|\()(?:ja|jp|jpn|japanese|it|ita|italian|fr|fre|french|es|spa|"
    r"spanish|de|ger|german|ru|rus|pt(?:-br)?|por|cn|chi|zh|kr|kor)"
    r"(?:\]|\))",
    re.IGNORECASE,
)
RAW_RELEASE_MARKER_PATTERN = re.compile(
    r"(?:\[|\()[^\]\)]{0,12}raw[^\]\)]{0,12}(?:\]|\))",
    re.IGNORECASE,
)


DEFAULT_INDEXER_PRIORITY = 50
# Searches go to the indexers on this list, so a new one must not wait long.
INDEXER_CACHE_SECONDS = 60
#: What Newznab and Torznab indexers return at most in one answer.
FEED_PAGE_SIZE = 100
# An indexer that has been failing for longer than this no longer keeps an
# empty answer open: a dead indexer must not make every slot retry forever.
OUTAGE_HOLDS_VERDICT = timedelta(days=7)

# Why a result never reached the list, as shown in interactive search.
DISCARD_UNREADABLE = "unreadable result"
DISCARD_NO_HASH = "torrent without an info hash or magnet link"
DISCARD_NO_LINK = "no usable download link"
DISCARD_LANGUAGE = "not in English"
DISCARD_CATEGORY = "outside the selected categories"
DISCARD_INDEXER = "outside the selected indexers"
DISCARD_DUPLICATE = "duplicate of another result"
DISCARD_LIMIT = "over the result limit"


class ProwlarrError(RuntimeError):
    pass


class _Discarded(Exception):
    """One search result was refused; the message is the reason."""


class SearchResults(list[dict[str, Any]]):
    """The accepted releases, with what the answer left out.

    ``discarded`` counts refused results by reason. ``unavailable`` names the
    indexers that could not answer: Prowlarr returns 200 and an empty list for
    those, which is not evidence that nobody has the release. ``received`` is
    the size of Prowlarr's own answer, and ``complete`` whether no indexer cut
    its part of it off (None when that is not known).
    """

    def __init__(
        self,
        releases: list[dict[str, Any]],
        *,
        discarded: dict[str, int],
        unavailable: list[str],
        received: int,
        complete: bool | None = None,
    ) -> None:
        super().__init__(releases)
        self.discarded = discarded
        self.unavailable = unavailable
        self.received = received
        self.complete = complete


def _timestamp(value: object) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _positive_integer(value: object) -> int | None:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if 0 < parsed <= 2_147_483_647 else None


def _nonnegative_integer(value: object) -> int:
    try:
        parsed = int(str(value))
    except (TypeError, ValueError):
        return 0
    return max(0, min(parsed, 9_223_372_036_854_775_807))


@dataclass(frozen=True)
class FeedPage:
    """One page of the newest releases, as each indexer listed them."""

    releases: list[dict[str, Any]]
    #: A key for every listed item, the unusable ones included: what tells
    #: whether a page reaches back to the last one.
    keys: dict[int, list[str]]
    #: The indexers that were asked, and those of them that did not answer.
    indexers: dict[int, str]
    unavailable: frozenset[int]


class ProwlarrClient:
    """Indexer discovery and verified torrent hand-off through Prowlarr."""

    def __init__(self, settings: Settings):
        self.settings = settings
        #: Set by the application: counts the searches of a day.
        self.quota: SearchQuota | None = None
        #: The most rows each indexer has given in one answer. Prowlarr does
        #: not tell how long the pages of an indexer are.
        self._longest_answers: dict[int, int] = {}
        self._indexer_cache: tuple[float, tuple[object, object], list[Any]] | None = (
            None
        )

    @property
    def configured(self) -> bool:
        return bool(self.settings.prowlarr_url and self.settings.prowlarr_api_key)

    @property
    def enabled(self) -> bool:
        return bool(self.settings.prowlarr_enabled)

    def _client(self) -> httpx.AsyncClient:
        if not self.enabled:
            raise ProwlarrError("Prowlarr is disabled")
        if not self.configured:
            raise ProwlarrError("Prowlarr URL and API key are required")
        return async_client(
            base_url=self.settings.prowlarr_url,
            timeout=httpx.Timeout(self.settings.request_timeout_seconds),
            follow_redirects=False,
            headers={
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
                "X-Api-Key": str(self.settings.prowlarr_api_key),
            },
        )

    async def probe(self) -> dict[str, Any]:
        async with self._client() as client:
            status = await self._get_json(client, "/api/v1/system/status")
            raw_indexers = await self._get_json(client, "/api/v1/indexer")

        if not isinstance(status, dict):
            raise ProwlarrError("Prowlarr returned an invalid system status")
        if not isinstance(raw_indexers, list):
            raise ProwlarrError("Prowlarr returned an invalid indexer list")

        indexers, categories = self._catalog(raw_indexers)
        return {
            "ok": True,
            "version": str(status.get("version") or "unknown")[:80],
            "instance_name": str(status.get("instanceName") or "Prowlarr")[:120],
            "indexers": indexers,
            "categories": categories,
            "enabled_indexers": sum(1 for item in indexers if item["enabled"]),
            "compatible_indexers": sum(
                1 for item in indexers if item["enabled"] and item["compatible"]
            ),
        }

    async def search(
        self,
        query: str,
        language: str = "en",
        limit: int = 50,
    ) -> SearchResults:
        normalized = " ".join(str(query or "").split()).strip()
        if len(normalized) < 2 or len(normalized) > 200:
            raise ValueError("Prowlarr search query must contain 2 to 200 characters")
        if (
            self.enabled
            and self.configured
            and self.quota is not None
            and not self.quota.take()
        ):
            raise ProwlarrError(
                f"The limit of {self.quota.limit} indexer searches per day is "
                "reached; automatic searches go on later"
            )
        bounded_limit = max(1, min(int(limit), 75))
        parameters: list[tuple[str, object]] = [
            ("query", normalized),
            ("type", "search"),
            ("limit", bounded_limit),
        ]
        parameters.extend(
            ("categories", category_id)
            for category_id in sorted(self.settings.prowlarr_category_id_set)
        )
        started = datetime.now(UTC)
        async with self._client() as client:
            indexers = await self._indexers(client)
            payload, silent = await self._ask(
                client, parameters, self._searched_indexers(indexers), "search"
            )
            rows = Counter(
                indexer_id
                for raw in payload
                if isinstance(raw, dict)
                and (indexer_id := _positive_integer(raw.get("indexerId")))
            )
            spent = await self._spent_indexers(client, indexers, rows)
            unavailable, every_one = await self._unavailable_indexers(
                client, indexers, started, silent, spent
            )
        if every_one and not payload:
            raise ProwlarrError(
                f"No indexer could answer the search: {', '.join(unavailable)}"
            )

        priorities = {
            int(item["id"]): _positive_integer(item.get("priority"))
            for item in indexers
        }
        output: list[dict[str, Any]] = []
        seen_hashes: set[str] = set()
        discarded: Counter[str] = Counter()
        for raw in payload:
            try:
                release = self._read_release(raw, normalized, language)
            except _Discarded as reason:
                discarded[str(reason)] += 1
                continue
            if release["info_hash"] in seen_hashes:
                discarded[DISCARD_DUPLICATE] += 1
                continue
            seen_hashes.add(release["info_hash"])
            release["indexer_priority"] = (
                priorities.get(release["indexer_id"]) or DEFAULT_INDEXER_PRIORITY
            )
            output.append(release)
        output.sort(
            key=lambda item: (
                int(item["match_score"]),
                -int(item["indexer_priority"]),
                int(item["seeders"]),
                int(item["downloads"]),
            ),
            reverse=True,
        )
        kept = cap_per_protocol(output, bounded_limit)
        if len(kept) < len(output):
            discarded[DISCARD_LIMIT] += len(output) - len(kept)
        return SearchResults(
            kept,
            discarded=dict(discarded),
            unavailable=unavailable,
            received=len(payload),
            complete=self._is_complete(rows, bounded_limit),
        )

    def _is_complete(self, rows: Mapping[int, int], limit: int) -> bool:
        """Whether no indexer cut its answer off at the end of a page.

        Pages have 20 to 100 rows, and Prowlarr leaves out some of them (other
        categories). So an answer is only complete when it is very short, or
        less than half of what the same indexer has given at once before.
        """

        complete = True
        for indexer_id, count in rows.items():
            longest = max(count, self._longest_answers.get(indexer_id, 0))
            self._longest_answers[indexer_id] = longest
            if count >= SHORTEST_PAGE and count * 2 >= min(longest, limit):
                complete = False
        return complete

    async def latest(
        self, *, offset: int = 0, indexer_ids: Collection[int] | None = None
    ) -> FeedPage:
        """What the indexers posted last: Prowlarr's search without a query."""

        started = datetime.now(UTC)
        async with self._client() as client:
            known = await self._indexers(client)
            asked = {
                identifier: name
                for identifier, name in self._searched_indexers(known).items()
                if (indexer_ids is None or identifier in indexer_ids)
                and any(
                    int(item["id"]) == identifier and item.get("supportsRss", True)
                    for item in known
                )
            }
            if not asked:
                raise ProwlarrError(
                    "None of the selected Prowlarr indexers offers a feed"
                    if known
                    else "Prowlarr did not list its indexers"
                )
            payload, silent = await self._ask(
                client,
                [
                    ("query", ""),
                    ("type", "search"),
                    ("limit", FEED_PAGE_SIZE),
                    ("offset", offset),
                    *(
                        ("categories", item)
                        for item in sorted(self.settings.prowlarr_category_id_set)
                    ),
                ],
                asked,
                "feed",
            )
            failing = await self._failing_indexers(client, started)
        unavailable = frozenset(asked).intersection(silent.union(failing))
        if len(unavailable) == len(asked) and not payload:
            raise ProwlarrError(
                f"No indexer could answer the feed: {', '.join(asked.values())}"
            )
        priorities = {
            int(item["id"]): _positive_integer(item.get("priority")) for item in known
        }
        keys: dict[int, list[str]] = {}
        releases: list[dict[str, Any]] = []
        for raw in payload:
            identifier = (
                _positive_integer(raw.get("indexerId"))
                if isinstance(raw, dict)
                else None
            )
            if identifier not in asked:
                continue
            identity = str(raw.get("guid") or raw.get("infoHash") or raw.get("title"))
            keys.setdefault(identifier, []).append(
                hashlib.sha256(identity.encode()).hexdigest()[:32]
            )
            try:
                release = self._read_release(raw, "", "en")
            except _Discarded:
                continue
            release["indexer_priority"] = (
                priorities.get(identifier) or DEFAULT_INDEXER_PRIORITY
            )
            releases.append(release)
        return FeedPage(releases, keys, asked, unavailable)

    async def _ask(
        self,
        client: httpx.AsyncClient,
        parameters: list[tuple[str, object]],
        asked: dict[int, str],
        purpose: str,
    ) -> tuple[list[Any], frozenset[int]]:
        """The answers of the indexers, and which of them gave none.

        Prowlarr answers a request for several indexers when the slowest is
        done, so each gets a request of its own: a slow or broken one then
        costs its own results only. ``asked`` is in order of preference.
        """

        async def ask(identifiers: Collection[int]) -> list[Any]:
            payload = await self._get_json(
                client,
                "/api/v1/search",
                params=[*parameters, *(("indexerIds", item) for item in identifiers)],
            )
            if not isinstance(payload, list):
                raise ProwlarrError("Prowlarr returned an invalid search result")
            return payload

        if not asked:  # the indexer list could not be read, or holds none of them
            return await ask(sorted(self.settings.prowlarr_indexer_id_set)), frozenset()

        async def ask_one(identifier: int) -> list[Any] | ProwlarrError:
            try:
                return await ask([identifier])
            except ProwlarrError as exc:
                return exc

        answers = await asyncio.gather(*map(ask_one, asked))
        errors = {
            identifier: answer
            for identifier, answer in zip(asked, answers, strict=True)
            if isinstance(answer, ProwlarrError)
        }
        if len(errors) == len(asked):
            reasons = ", ".join(dict.fromkeys(map(str, errors.values())))
            raise ProwlarrError(
                f"No indexer could answer the {purpose}: "
                f"{', '.join(asked.values())} ({reasons})"
            )
        return [
            item for answer in answers if isinstance(answer, list) for item in answer
        ], frozenset(errors)

    async def _indexers(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """Prowlarr's indexer list: search results carry no priority."""

        key = (self.settings.prowlarr_url, self.settings.prowlarr_api_key)
        cached = self._indexer_cache
        if (
            cached is not None
            and cached[1] == key
            and monotonic() - cached[0] < INDEXER_CACHE_SECONDS
        ):
            return cached[2]
        try:
            raw = await self._get_json(client, "/api/v1/indexer")
        except ProwlarrError:
            return []  # the search itself worked; rank without priorities
        indexers = [
            item
            for item in (raw if isinstance(raw, list) else [])
            if isinstance(item, dict) and _positive_integer(item.get("id")) is not None
        ]
        self._indexer_cache = (monotonic(), key, indexers)
        return indexers

    async def _unavailable_indexers(
        self,
        client: httpx.AsyncClient,
        indexers: list[dict[str, Any]],
        started: datetime,
        silent: frozenset[int],
        spent: frozenset[int] = frozenset(),
    ) -> tuple[list[str], bool]:
        """The searched indexers that did not answer, and whether that is all.

        Prowlarr hides a failing indexer behind an empty result; only
        ``indexerstatus`` tells. One in ``silent`` gave no answer at all: a
        recent outage, unless Prowlarr has been reporting it for long. One in
        ``spent`` was not asked, because its query limit is reached. The names
        cover recent outages; the flag covers every outage, however old.
        """

        failing = dict.fromkeys(silent, True)
        failing |= await self._failing_indexers(client, started)
        failing |= dict.fromkeys(spent, True)
        searched = {
            identifier: f"{name} (query limit reached)" if identifier in spent else name
            for identifier, name in self._searched_indexers(indexers).items()
        }
        down = [identifier for identifier in searched if identifier in failing]
        every_one = bool(searched) and len(down) == len(searched)
        return [
            searched[identifier]
            for identifier in down
            if every_one or failing[identifier]
        ], every_one

    def _searched_indexers(self, indexers: list[dict[str, Any]]) -> dict[int, str]:
        """The names of the indexers a search goes to, by id, the preferred first."""

        selected = self.settings.prowlarr_indexer_id_set
        indexers = sorted(
            indexers,
            key=lambda item: (
                _positive_integer(item.get("priority")) or DEFAULT_INDEXER_PRIORITY,
                int(item["id"]),
            ),
        )
        return {
            int(item["id"]): " ".join(str(item.get("name") or item["id"]).split())[:200]
            for item in indexers
            if item.get("enable") and (not selected or int(item["id"]) in selected)
        }

    async def _failing_indexers(
        self, client: httpx.AsyncClient, started: datetime
    ) -> dict[int, bool]:
        """Indexers that did not answer a search, and whether that is recent."""

        try:
            raw = await self._get_json(client, "/api/v1/indexerstatus")
        except ProwlarrError:
            return {}
        now = datetime.now(UTC)
        failing: dict[int, bool] = {}
        for item in raw if isinstance(raw, list) else []:
            if not isinstance(item, dict):
                continue
            indexer_id = _positive_integer(item.get("indexerId"))
            disabled_till = _timestamp(item.get("disabledTill"))
            failed_at = _timestamp(item.get("mostRecentFailure"))
            if indexer_id is None or not (
                (disabled_till is not None and disabled_till > now)
                or (failed_at is not None and failed_at >= started)
            ):
                continue
            since = _timestamp(item.get("initialFailure"))
            failing[indexer_id] = since is None or now - since < OUTAGE_HOLDS_VERDICT
        return failing

    async def _spent_indexers(
        self,
        client: httpx.AsyncClient,
        indexers: list[dict[str, Any]],
        rows: Mapping[int, int],
    ) -> frozenset[int]:
        """The searched indexers whose query limit in Prowlarr is used up.

        Prowlarr then answers with an empty list and reports nothing. Only an
        indexer that has a limit and gave no result is looked at, and only
        Prowlarr's own statistics are read: this costs the indexers nothing.
        """

        searched = self._searched_indexers(indexers)
        limits: dict[int, dict[int, int]] = {}
        for item in indexers:
            identifier = int(item["id"])
            if identifier not in searched or rows.get(identifier):
                continue
            fields = {
                str(field.get("name")): field.get("value")
                for field in item.get("fields") or []
                if isinstance(field, dict)
            }
            limit = _positive_integer(fields.get("baseSettings.queryLimit"))
            if limit is not None:
                hours = 1 if str(fields.get("baseSettings.limitsUnit")) == "1" else 24
                limits.setdefault(hours, {})[identifier] = limit
        spent: set[int] = set()
        for hours, limited in limits.items():
            since = datetime.now(UTC) - timedelta(hours=hours)
            try:
                raw = await self._get_json(
                    client,
                    "/api/v1/indexerstats",
                    params=[
                        ("startDate", since.strftime("%Y-%m-%dT%H:%M:%SZ")),
                        ("indexers", ",".join(map(str, sorted(limited)))),
                    ],
                )
            except ProwlarrError:
                continue
            for item in (raw.get("indexers") or []) if isinstance(raw, dict) else []:
                identifier = _positive_integer(item.get("indexerId")) or 0
                queries = _nonnegative_integer(
                    item.get("numberOfQueries")
                ) + _nonnegative_integer(item.get("numberOfRssQueries"))
                if identifier in limited and queries >= limited[identifier]:
                    spent.add(identifier)
        return frozenset(spent)

    async def resolve_download(
        self, download_ref: str, expected_hash: str
    ) -> tuple[str, bytes | str]:
        """Resolve one cached result without exposing Prowlarr credentials."""

        normalized_hash = str(expected_hash or "").casefold()
        if INFO_HASH_PATTERN.fullmatch(normalized_hash) is None:
            raise ValueError("Invalid Prowlarr info hash")
        if str(download_ref).startswith("magnet:"):
            if magnet_info_hash(download_ref) != normalized_hash:
                raise ValueError("Prowlarr magnet hash differs from its search result")
            return "magnet", download_ref

        current = self._safe_download_ref(download_ref, normalized_hash)
        async with self._client() as client:
            for _ in range(2):
                try:
                    response = await client.get(
                        current,
                        headers={"Accept": "application/x-bittorrent"},
                    )
                except httpx.HTTPError as exc:
                    raise ProwlarrError(
                        f"Prowlarr download failed: {type(exc).__name__}"
                    ) from exc
                if response.status_code in {301, 302, 303, 307, 308}:
                    location = str(response.headers.get("location") or "")
                    if location.startswith("magnet:"):
                        if magnet_info_hash(location) != normalized_hash:
                            raise ValueError(
                                "Prowlarr redirect hash differs from its search result"
                            )
                        return "magnet", location
                    current = self._safe_download_ref(location, normalized_hash)
                    continue
                if response.status_code == 401:
                    raise ProwlarrError("Prowlarr rejected the API key")
                if response.status_code == 403:
                    # Prowlarr passes on the indexer's own refusal (a login,
                    # a ratio rule): the key itself was accepted.
                    raise ProwlarrError(
                        "The indexer refused the download (HTTP 403); "
                        "check the indexer in Prowlarr"
                    )
                try:
                    response.raise_for_status()
                except httpx.HTTPError as exc:
                    raise ProwlarrError(
                        f"Prowlarr download failed with HTTP {response.status_code}"
                    ) from exc
                if len(response.content) > MAX_TORRENT_BYTES:
                    raise ValueError(
                        "Prowlarr torrent exceeds the metadata safety limit"
                    )
                if torrent_info_hash(response.content) != normalized_hash:
                    raise ValueError(
                        "Prowlarr torrent hash differs from its search result"
                    )
                return "torrent", response.content
        raise ProwlarrError("Prowlarr returned too many download redirects")

    @staticmethod
    async def _get_json(
        client: httpx.AsyncClient,
        path: str,
        *,
        params: list[tuple[str, object]] | None = None,
    ) -> Any:
        try:
            response = await client.get(path, params=params)
            if response.status_code in {401, 403}:
                raise ProwlarrError("Prowlarr rejected the API key")
            response.raise_for_status()
        except ProwlarrError:
            raise
        except httpx.HTTPError as exc:
            raise ProwlarrError(
                f"Prowlarr request failed: {type(exc).__name__}"
            ) from exc
        if len(response.content) > MAX_RESPONSE_BYTES:
            raise ProwlarrError("Prowlarr response exceeds the safety limit")
        try:
            return response.json()
        except ValueError as exc:
            raise ProwlarrError("Prowlarr returned invalid JSON") from exc

    def _normalize_release(
        self,
        raw: object,
        query: str,
        language: str,
    ) -> dict[str, Any] | None:
        try:
            return self._read_release(raw, query, language)
        except _Discarded:
            return None

    def _read_release(
        self,
        raw: object,
        query: str,
        language: str,
    ) -> dict[str, Any]:
        """One Prowlarr result as a release; raises with the reason to skip it."""

        if not isinstance(raw, dict):
            raise _Discarded(DISCARD_UNREADABLE)
        protocol = str(raw.get("protocol") or "").casefold()
        if protocol not in {"torrent", "usenet"}:
            raise _Discarded(DISCARD_UNREADABLE)
        # Some indexers escape a name, even twice: "Locke &amp;amp; Key".
        title = unescape(unescape(str(raw.get("title") or "")))
        title = " ".join(title.split()).strip()
        indexer_id = _positive_integer(raw.get("indexerId"))
        indexer = " ".join(str(raw.get("indexer") or "").split()).strip()
        if not title or indexer_id is None or not indexer:
            raise _Discarded(DISCARD_UNREADABLE)
        if protocol == "usenet":
            # NZBs have no info hash: a stable digest of the release guid
            # plays that role so the job table and the UI treat both alike.
            guid = str(raw.get("guid") or raw.get("downloadUrl") or "").strip()
            if not guid:
                raise _Discarded(DISCARD_UNREADABLE)
            info_hash = nzb_pseudo_hash(guid)
            download_ref = str(raw.get("downloadUrl") or "").strip()
            if not download_ref.startswith(("http://", "https://")):
                raise _Discarded(DISCARD_NO_LINK)
        else:
            info_hash = str(raw.get("infoHash") or "").strip().casefold()
            if INFO_HASH_PATTERN.fullmatch(info_hash) is None:
                info_hash = self._magnet_hash(raw)
            download_ref = self._release_download_ref(raw, info_hash)
            if download_ref is None:
                raise _Discarded(DISCARD_NO_LINK)
        category_ids, category_names = self._release_categories(raw.get("categories"))
        # Some indexers supply language markers as tags or flags rather than
        # putting them in the title/category. Preserve that refusal evidence.
        tags = []
        for values in (raw.get("tags"), raw.get("indexerFlags")):
            if not isinstance(values, list):
                continue
            for value in values:
                tag = value.get("name") if isinstance(value, dict) else value
                if isinstance(tag, str):
                    tags.append(tag.strip())
        if language.casefold() == "en" and self._clearly_non_english_release(
            title, [*category_names, *tags]
        ):
            raise _Discarded(DISCARD_LANGUAGE)
        selected = self.settings.prowlarr_category_id_set
        if selected and not category_ids.intersection(selected):
            raise _Discarded(DISCARD_CATEGORY)
        configured_indexers = self.settings.prowlarr_indexer_id_set
        if configured_indexers and indexer_id not in configured_indexers:
            raise _Discarded(DISCARD_INDEXER)
        volume, chapter = release_number_hints(title)
        size_bytes = _nonnegative_integer(raw.get("size"))
        flags = {
            str(item).casefold()
            for item in raw.get("indexerFlags") or []
            if isinstance(item, str)
        }
        source_url = self._public_http_url(raw.get("infoUrl"))
        return {
            "id": f"{indexer_id}-{info_hash}",
            "provider": "prowlarr",
            "protocol": protocol,
            "provider_label": f"Prowlarr · {indexer}",
            "indexer": indexer[:200],
            "indexer_id": indexer_id,
            "indexer_priority": DEFAULT_INDEXER_PRIORITY,
            "title": title[:500],
            "language": language,
            "category_id": str(min(category_ids)) if category_ids else "",
            "category_ids": sorted(category_ids),
            "category": ", ".join(category_names)[:500]
            or ("Prowlarr usenet" if protocol == "usenet" else "Prowlarr torrent"),
            "size": self._format_size(size_bytes),
            "size_bytes": size_bytes,
            "seeders": _nonnegative_integer(raw.get("seeders")),
            "leechers": _nonnegative_integer(raw.get("leechers")),
            "downloads": _nonnegative_integer(raw.get("grabs")),
            "comments": 0,
            "trusted": "trusted" in flags,
            "remake": False,
            "info_hash": info_hash,
            "publish_at": str(raw.get("publishDate") or "")[:100] or None,
            "source_url": source_url,
            "download_ref": download_ref,
            "volume": volume,
            "chapter": chapter,
            "match_score": release_match_score(query, title),
        }

    @staticmethod
    def _magnet_hash(raw: dict[str, Any]) -> str:
        """The hash of a torrent whose indexer only gives a magnet link.

        A bare .torrent link stays refused: jobs, the blocklist and duplicate
        checks are all keyed on the hash, which is unknown until download.
        """

        for candidate in (
            raw.get("magnetUrl"),
            raw.get("guid"),
            raw.get("downloadUrl"),
        ):
            value = str(candidate or "").strip()
            if value.startswith("magnet:"):
                try:
                    return magnet_info_hash(value)
                except ValueError:
                    continue
        raise _Discarded(DISCARD_NO_HASH)

    @staticmethod
    def _clearly_non_english_release(title: str, categories: list[str]) -> bool:
        """Reject only explicit non-English evidence before costly downloading.

        Ambiguous releases remain eligible and are still required to pass the
        archive and OCR audit after qBittorrent finishes.
        """

        if NON_ENGLISH_RELEASE_TAG_PATTERN.search(title):
            return True
        if RAW_RELEASE_MARKER_PATTERN.search(title):
            return True
        return any(
            re.search(r"(?:^|[\s/_-])raws?(?:$|[\s/_-])", category, re.IGNORECASE)
            for category in categories
        )

    def _release_download_ref(
        self, raw: dict[str, Any], expected_hash: str
    ) -> str | None:
        candidates = [
            raw.get("guid"),
            raw.get("downloadUrl"),
            raw.get("magnetUrl"),
        ]
        for candidate in candidates:
            value = str(candidate or "").strip()
            if not value:
                continue
            try:
                if value.startswith("magnet:"):
                    if magnet_info_hash(value) == expected_hash:
                        return value
                    continue
                return self._safe_download_ref(value, expected_hash)
            except ValueError:
                continue
        return None

    def _safe_download_ref(self, raw: object, expected_hash: str) -> str:
        value = str(raw or "").strip()
        if not value or len(value) > 65_535:
            raise ValueError("Invalid Prowlarr download reference")
        if value.startswith("magnet:"):
            if magnet_info_hash(value) != expected_hash:
                raise ValueError("Prowlarr magnet hash differs from its search result")
            return value
        parsed = urlsplit(value)
        base = urlsplit(str(self.settings.prowlarr_url or ""))
        if parsed.username or parsed.password or parsed.fragment:
            raise ValueError("Unsafe Prowlarr download reference")
        if parsed.scheme or parsed.netloc:
            if (
                parsed.scheme.casefold() != base.scheme.casefold()
                or parsed.hostname != base.hostname
                or parsed.port != base.port
            ):
                raise ValueError("Prowlarr download reference changed origin")
        if not re.fullmatch(r"/[1-9][0-9]*/download", parsed.path):
            raise ValueError("Unsupported Prowlarr download path")
        query = [
            (key, item)
            for key, item in parse_qsl(parsed.query, keep_blank_values=True)
            if key.casefold() != "apikey"
        ]
        if not query:
            raise ValueError("Prowlarr download reference is incomplete")
        return urlunsplit(("", "", parsed.path, urlencode(query, doseq=True), ""))

    @staticmethod
    def _release_categories(raw: object) -> tuple[set[int], list[str]]:
        identifiers: set[int] = set()
        names: list[str] = []

        def collect(values: object) -> None:
            if not isinstance(values, list):
                return
            for item in values:
                if not isinstance(item, dict):
                    continue
                identifier = _positive_integer(item.get("id"))
                if identifier is not None:
                    identifiers.add(identifier)
                name = " ".join(str(item.get("name") or "").split()).strip()
                if name and name not in names:
                    names.append(name[:200])
                collect(item.get("subCategories"))

        collect(raw)
        return identifiers, names

    @staticmethod
    def _public_http_url(raw: object) -> str:
        value = str(raw or "").strip()
        if not value or len(value) > 2_000:
            return ""
        parsed = urlsplit(value)
        if parsed.scheme.casefold() not in {"http", "https"} or not parsed.hostname:
            return ""
        if parsed.username or parsed.password:
            return ""
        return value

    @staticmethod
    def _format_size(value: int) -> str:
        amount = float(max(0, value))
        units = ("B", "KiB", "MiB", "GiB", "TiB")
        for unit in units:
            if amount < 1024 or unit == units[-1]:
                return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
            amount /= 1024
        return f"{int(value)} B"

    def _catalog(
        self, raw_indexers: list[object]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        category_names: dict[int, set[str]] = defaultdict(set)
        category_indexers: dict[int, set[int]] = defaultdict(set)
        indexer_categories: dict[int, set[int]] = defaultdict(set)
        parsed_indexers: list[dict[str, Any]] = []

        for raw in raw_indexers:
            if not isinstance(raw, dict):
                continue
            indexer_id = _positive_integer(raw.get("id"))
            name = str(raw.get("name") or "").strip()
            if indexer_id is None or not name:
                continue
            capabilities = raw.get("capabilities")
            roots = (
                capabilities.get("categories") if isinstance(capabilities, dict) else []
            )
            self._collect_categories(
                roots if isinstance(roots, list) else [],
                indexer_id=indexer_id,
                names=category_names,
                indexers=category_indexers,
                selected=indexer_categories[indexer_id],
            )
            parsed_indexers.append(
                {
                    "id": indexer_id,
                    "name": name[:200],
                    "enabled": bool(raw.get("enable")),
                    "protocol": str(raw.get("protocol") or "unknown")[:30],
                    "priority": int(raw.get("priority") or 0),
                }
            )

        configured_indexers = self.settings.prowlarr_indexer_id_set
        indexer_output: list[dict[str, Any]] = []
        for item in parsed_indexers:
            indexer_id = int(item["id"])
            compatible = bool(indexer_categories[indexer_id])
            item["compatible"] = compatible
            item["selected"] = (
                indexer_id in configured_indexers
                if configured_indexers
                else bool(item["enabled"] and compatible)
            )
            item["category_ids"] = sorted(indexer_categories[indexer_id])
            indexer_output.append(item)
        indexer_output.sort(
            key=lambda item: (
                not item["enabled"],
                not item["compatible"],
                int(item["priority"]),
                str(item["name"]).casefold(),
            )
        )

        configured_categories = self.settings.prowlarr_category_id_set
        category_output = [
            {
                "id": category_id,
                "name": STANDARD_BOOK_CATEGORIES.get(
                    category_id,
                    min(
                        category_names[category_id],
                        key=lambda value: (len(value), value),
                    ),
                ),
                "indexer_ids": sorted(category_indexers[category_id]),
                "selected": category_id in configured_categories,
            }
            for category_id in category_names
        ]
        category_output.sort(
            key=lambda item: (
                0 if int(item["id"]) in STANDARD_BOOK_CATEGORIES else 1,
                int(item["id"]),
                str(item["name"]).casefold(),
            )
        )
        return indexer_output, category_output

    @classmethod
    def _collect_categories(
        cls,
        values: list[object],
        *,
        indexer_id: int,
        names: dict[int, set[str]],
        indexers: dict[int, set[int]],
        selected: set[int],
        book_parent: bool = False,
    ) -> None:
        for raw in values:
            if not isinstance(raw, dict):
                continue
            category_id = _positive_integer(raw.get("id"))
            name = str(raw.get("name") or "").strip()
            is_book = bool(
                book_parent
                or (category_id is not None and category_id in STANDARD_BOOK_CATEGORIES)
                or BOOK_CATEGORY_PATTERN.search(name)
            )
            if is_book and category_id is not None and name:
                names[category_id].add(name[:200])
                indexers[category_id].add(indexer_id)
                selected.add(category_id)
            children = raw.get("subCategories")
            cls._collect_categories(
                children if isinstance(children, list) else [],
                indexer_id=indexer_id,
                names=names,
                indexers=indexers,
                selected=selected,
                book_parent=is_book,
            )
