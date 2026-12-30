"""Discovery: titles worth adding, from MangaBaka's and AniList's own rankings.

Off by default, and read only when somebody opens a list. A title is a
MangaBaka work, the same identity Add New uses: AniList's titles are matched by
AniList ID, never by title. When MangaBaka does not answer, they are listed
under their AniList ID (``al:123``) and matched later.

Each source is remembered on its own, so one that fails leaves the other's
titles, and its own last answer, on the page.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from time import monotonic
from typing import Any, Literal

import httpx
from fastapi import FastAPI, HTTPException

from tankarr.access import CurrentUser, Principal
from tankarr.catalogue import catalogue_card, mark_title_state, parse_catalogue_id
from tankarr.config import CATALOGUE_RATINGS, Settings
from tankarr.content_limit import rating_allowed, visible_titles
from tankarr.database import Database
from tankarr.error_text import failure_text
from tankarr.published_works import rows_from_work
from tankarr.redaction import redact_secrets

logger = logging.getLogger(__name__)

Card = dict[str, Any]
Row = Literal["trending", "popular", "upcoming"]

LIST_TTL = 6 * 3600.0
SIMILAR_TTL = 24 * 3600.0
TITLE_TTL = 7 * 24 * 3600.0
RETRY_AFTER = 60.0
# A source that needs longer keeps loading for the next visit.
LIST_WAIT = 15.0
MATCH_WAIT = 8.0
ROW_LIMIT = 60
# Ahead of background refreshes and of matching AniList titles.
WAITED_FOR = 20

MANGABAKA_SORT = {"trending": "trending_7d", "popular": "popularity_asc"}
ANILIST_SORT = {
    "trending": ("TRENDING_DESC", None),
    "popular": ("POPULARITY_DESC", None),
    "upcoming": ("POPULARITY_DESC", "NOT_YET_RELEASED"),
}
# The genres both catalogues know: MangaBaka's name → AniList's.
GENRES = {
    "action": "Action",
    "adventure": "Adventure",
    "comedy": "Comedy",
    "drama": "Drama",
    "ecchi": "Ecchi",
    "fantasy": "Fantasy",
    "horror": "Horror",
    "mahou_shoujo": "Mahou Shoujo",
    "mecha": "Mecha",
    "music": "Music",
    "mystery": "Mystery",
    "psychological": "Psychological",
    "romance": "Romance",
    "sci-fi": "Sci-Fi",
    "slice_of_life": "Slice of Life",
    "sports": "Sports",
    "supernatural": "Supernatural",
    "thriller": "Thriller",
}
_ANILIST_ID = re.compile(r"al:([1-9]\d{0,9})")


class SourceUnavailable(RuntimeError):
    """A source has not answered, and nothing it said earlier is kept."""


class Remembered:
    """Answers kept for a while, each loaded once however many ask for it."""

    def __init__(self, limit: int):
        self.limit = limit
        # key → (answer, answered, when to ask again)
        self._answers: OrderedDict[Any, tuple[Any, bool, float]] = OrderedDict()
        self._loading: dict[Any, asyncio.Task[None]] = {}

    def put(self, key: Any, answer: Any, ttl: float, *, answered: bool = True) -> None:
        self._answers[key] = (answer, answered, monotonic() + ttl)
        self._answers.move_to_end(key)
        while len(self._answers) > self.limit:
            self._answers.popitem(last=False)

    def known(self, key: Any, default: Any) -> Any:
        """What was answered last, however old, without asking."""

        answer, _, _ = self._answers.get(key, (default, False, 0.0))
        return default if answer is None else answer

    async def get(
        self, key: Any, load: Callable[[], Awaitable[Any]], ttl: float, wait: float
    ) -> tuple[Any, bool]:
        """The answer, and whether it is current.

        An outdated answer is used while its source fails. Without one,
        ``SourceUnavailable`` is raised.
        """

        known = self._answers.get(key)
        if known is None or known[2] <= monotonic():
            task = self._loading.get(key)
            if task is None or task.done():
                task = asyncio.create_task(self._load(key, load, ttl))
                self._loading[key] = task
            await asyncio.wait({task}, timeout=wait)
            known = self._answers.get(key)
        if known is None or (known[0] is None and not known[1]):
            raise SourceUnavailable
        return known[0], known[1] and known[2] > monotonic()

    async def _load(
        self, key: Any, load: Callable[[], Awaitable[Any]], ttl: float
    ) -> None:
        try:
            self.put(key, await load(), ttl)
        except Exception as exc:  # noqa: BLE001 - the other source stands alone
            logger.info(
                "Discovery: %s failed: %s",
                key,
                redact_secrets(failure_text(exc))[:300],
            )
            known = self._answers.get(key)
            self.put(key, known[0] if known else None, RETRY_AFTER, answered=False)
        finally:
            self._loading.pop(key, None)


def _card(record: dict[str, Any]) -> Card:
    return {
        **catalogue_card(record),
        "content_rating": record.get("content_rating"),
        "anilist_id": (record.get("external_ids") or {}).get("anilist"),
        "creators": list(record.get("creators") or []),
        "publishers": list(record.get("publishers") or []),
    }


def _anilist_card(record: dict[str, Any]) -> Card:
    """A title not matched yet. AniList only says whether a work is adult: the
    rating of any other is unknown until MangaBaka gives it."""

    external_id = str(record["external_id"])
    adult = record.get("content_rating") != "safe"
    return {
        **catalogue_card(record),
        "id": f"al:{external_id}",
        "external_id": None,
        "anilist_id": external_id,
        "catalogue_source": "anilist",
        "source_name": "AniList",
        "source_url": f"https://anilist.co/manga/{external_id}",
        "content_rating": "pornographic" if adult else None,
    }


def allowed_ratings(highest: str) -> tuple[str, ...]:
    return CATALOGUE_RATINGS[: CATALOGUE_RATINGS.index(highest) + 1]


def _visible(card: Card, highest: str) -> bool:
    """The one age check every title passes, whatever its source filtered."""

    if card.get("work_type") in {"Novel", "Light Novel"}:
        return False
    # A title without a rating is shown only when nothing is filtered.
    return highest == CATALOGUE_RATINGS[-1] or card.get(
        "content_rating"
    ) in allowed_ratings(highest)


def _volumes(
    works: list[dict[str, Any]], languages: frozenset[str]
) -> list[dict[str, Any]]:
    """Each volume of each edition once, printed or digital, by its first date."""

    volumes: dict[tuple[str, ...], dict[str, Any]] = {}
    for book in (row for work in works for row in rows_from_work(work)):
        if book["unit"] != "volume" or book["language"] not in languages:
            continue
        name = book["edition_name"] if book["edition"] != "single" else ""
        key = (book["language"], name, book["publisher"], book["number"])
        released = book["release_date"]
        known = volumes.get(key)
        if known is None or (released and (known["release_date"] or "9999") > released):
            volumes[key] = {
                "language": book["language"],
                "edition": name,
                "publisher": book["publisher"],
                "number": book["number"],
                "release_date": released,
            }
    return sorted(volumes.values(), key=_volume_order)


def _volume_order(book: dict[str, Any]) -> tuple[Any, ...]:
    try:
        number = float(book["number"])
    except ValueError:
        number = float("inf")
    return (book["language"], book["edition"], book["publisher"], number)


def _alternate(first: list[Card], second: list[Card]) -> list[Card]:
    merged: list[Card] = []
    for index in range(max(len(first), len(second))):
        merged += first[index : index + 1] + second[index : index + 1]
    return merged


class Discovery:
    def __init__(
        self, settings: Settings, database: Database, mangabaka: Any, anilist: Any
    ):
        self.settings = settings
        self.database = database
        self.mangabaka = mangabaka
        self.anilist = anilist
        self._lists = Remembered(64)
        self._details = Remembered(200)
        self._titles = Remembered(2_000)

    async def row(self, row: Row) -> dict[str, Any]:
        return await self._list(row, None)

    async def genre(self, genre: str) -> dict[str, Any]:
        return await self._list("popular", genre)

    async def _list(self, row: Row, genre: str | None) -> dict[str, Any]:
        highest = self.settings.discovery_max_rating
        ratings = allowed_ratings(highest)
        languages = frozenset(self.settings.search_language_codes)

        async def from_mangabaka() -> list[Card]:
            if row == "upcoming":
                return await self._upcoming_books(languages)
            return self._remember(
                await self.mangabaka.list_series(
                    MANGABAKA_SORT[row], ratings=ratings, genre=genre
                )
            )

        async def from_anilist() -> list[Card]:
            sort, status = ANILIST_SORT[row]
            return [
                _anilist_card(record)
                for record in await self.anilist.list_media(
                    sort,
                    status=status,
                    genre=GENRES[genre] if genre else None,
                    adult=highest == CATALOGUE_RATINGS[-1],
                )
            ]

        def dated_first(books: list[Card], announced: list[Card]) -> list[Card]:
            return [card for card in books if _visible(card, highest)][:40] + announced

        key = (row, genre, highest, languages if row == "upcoming" else None)
        return await self._combine(
            key,
            from_mangabaka,
            from_anilist,
            ttl=LIST_TTL,
            merge=dated_first
            if row == "upcoming"
            else (lambda baka, anilist: _alternate(anilist, baka)),
        )

    async def similar(self, identifier: str) -> dict[str, Any]:
        """Titles like this one. ``LookupError`` for a title that is unknown or
        above the age rating."""

        highest = self.settings.discovery_max_rating
        try:
            title = await self.title_card(identifier)
        except SourceUnavailable:
            return {
                "results": [],
                "unavailable": [self.mangabaka.label],
                "unrated": 0,
            }
        external_id, anilist_id = title["external_id"], title["anilist_id"]

        async def from_mangabaka() -> list[Card]:
            if not external_id:
                return []
            return self._remember(
                await self.mangabaka.similar_series(
                    external_id, ratings=allowed_ratings(highest)
                )
            )

        async def from_anilist() -> list[Card]:
            if not anilist_id:
                return []
            return [
                _anilist_card(record)
                for record in await self.anilist.recommendations(anilist_id)
            ]

        found = await self._combine(
            ("similar", title["id"], highest),
            from_mangabaka,
            from_anilist,
            kept=self._details,
            ttl=SIMILAR_TTL,
            merge=lambda baka, anilist: _alternate(anilist, baka),
        )
        found["results"] = [
            card for card in found["results"] if card["id"] != title["id"]
        ]
        return found

    async def title(self, identifier: str) -> dict[str, Any]:
        """One title with its volumes and relations. ``LookupError`` as for
        ``similar``; ``SourceUnavailable`` when MangaBaka does not answer."""

        card = await self.title_card(identifier)
        external_id = card["external_id"]
        highest = self.settings.discovery_max_rating
        languages = frozenset(
            {*self.settings.search_language_codes, card["original_language"]}
        )

        async def volumes() -> list[dict[str, Any]]:
            return _volumes(
                await self.mangabaka.list_works(external_id, priority=WAITED_FOR),
                languages,
            )

        async def relations() -> list[Card]:
            related = await self.mangabaka.related_series(
                external_id, ratings=allowed_ratings(highest)
            )
            return [
                {**work, "relation": relation}
                for (relation, _), work in zip(
                    related,
                    self._remember([record for _, record in related]),
                    strict=True,
                )
                if _visible(work, highest)
            ]

        async def ask(name: str, key: Any, load: Callable[[], Awaitable[Any]]) -> Any:
            try:
                answer, _ = await self._details.get(
                    (name, external_id, key), load, SIMILAR_TTL, LIST_WAIT
                )
            except SourceUnavailable:
                return None
            return answer

        books, related = await asyncio.gather(
            ask("volumes", languages, volumes), ask("relations", highest, relations)
        )
        owners, anilist_owners = await asyncio.to_thread(self._owners)
        return {
            **mark_title_state([card], owners, anilist_owners)[0],
            # None: MangaBaka did not say. An empty list: there are none.
            "volumes": books,
            "relations": related
            if related is None
            else mark_title_state(related, owners, anilist_owners),
        }

    async def title_card(self, identifier: str) -> Card:
        """One title by ``mb:123`` or ``al:123``."""

        if match := _ANILIST_ID.fullmatch(identifier):
            card = await self._by_anilist_id(match[1])
        elif external_id := parse_catalogue_id(identifier):

            async def load() -> Card | None:
                try:
                    record = await self.mangabaka.get_series(external_id)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code == 404:
                        return None
                    raise
                return _card(record) if record.get("external_id") else None

            card, _ = await self._titles.get(
                ("mangabaka", external_id), load, TITLE_TTL, LIST_WAIT
            )
        else:
            card = None
        if card is None or not _visible(card, self.settings.discovery_max_rating):
            raise LookupError(identifier)
        return card

    async def _combine(
        self,
        key: tuple[Any, ...],
        from_mangabaka: Callable[[], Awaitable[list[Card]]],
        from_anilist: Callable[[], Awaitable[list[Card]]],
        *,
        ttl: float,
        merge: Callable[[list[Card], list[Card]], list[Card]],
        kept: Remembered | None = None,
    ) -> dict[str, Any]:
        unavailable: list[str] = []

        async def ask(source: Any, load: Callable[[], Awaitable[Any]]) -> list[Card]:
            try:
                cards, current = await (kept or self._lists).get(
                    (source.name, *key), load, ttl, LIST_WAIT
                )
            except SourceUnavailable:
                cards, current = [], False
            if not current:
                unavailable.append(source.label)
            return cards

        baka, anilist = await asyncio.gather(
            ask(self.mangabaka, from_mangabaka), ask(self.anilist, from_anilist)
        )
        if self.mangabaka.label not in unavailable:
            anilist = await self._matched(anilist)
        else:
            anilist = [
                self._titles.known(("anilist", card["anilist_id"]), card)
                for card in anilist
            ]
        merged = merge(baka, anilist)
        matched = {card["anilist_id"] for card in merged if card["external_id"]}
        cards: dict[str, Card] = {}
        unrated: set[str] = set()
        for card in merged:
            if not card["external_id"] and card["anilist_id"] in matched:
                continue
            if _visible(card, self.settings.discovery_max_rating):
                cards.setdefault(card["id"], card)
            elif not card["external_id"] and card["content_rating"] is None:
                unrated.add(card["id"])
        owners, anilist_owners = await asyncio.to_thread(self._owners)
        return {
            "results": mark_title_state(
                list(cards.values())[:ROW_LIMIT], owners, anilist_owners
            ),
            "unavailable": sorted(unavailable),
            # Hidden until MangaBaka gives their content rating.
            "unrated": len(unrated),
        }

    async def _matched(self, cards: list[Card]) -> list[Card]:
        """The MangaBaka work of each AniList title; one it does not know
        cannot be added, so it is left out."""

        async def match(card: Card) -> Card | None:
            try:
                return await self._by_anilist_id(card["anilist_id"])
            except SourceUnavailable:
                return card

        return [card for card in await asyncio.gather(*map(match, cards)) if card]

    async def _by_anilist_id(self, anilist_id: str) -> Card | None:
        async def load() -> Card | None:
            record = await self.mangabaka.by_anilist_id(anilist_id)
            return _card(record) if record else None

        card, _ = await self._titles.get(
            ("anilist", anilist_id), load, TITLE_TTL, MATCH_WAIT
        )
        return card

    def _remember(self, records: list[dict[str, Any]]) -> list[Card]:
        """Cards of MangaBaka records, which also answer for their AniList ID."""

        cards = [_card(record) for record in records]
        for card in cards:
            self._titles.put(("mangabaka", card["external_id"]), card, TITLE_TTL)
            if card["anilist_id"]:
                self._titles.put(("anilist", card["anilist_id"]), card, TITLE_TTL)
        return cards

    async def _upcoming_books(self, languages: frozenset[str]) -> list[Card]:
        """Series with a volume on sale within 30 days, soonest first."""

        today = datetime.now(UTC).date().isoformat()
        books: dict[str, dict[str, Any]] = {}
        for work in await self.mangabaka.list_upcoming_works(priority=WAITED_FOR):
            series_id = str(work.get("series_id") or "")
            for book in rows_from_work(work):
                released = book["release_date"]
                if (
                    series_id
                    and book["unit"] == "volume"
                    and book["language"] in languages
                    and released
                    and released >= today
                    and (
                        series_id not in books
                        or released < books[series_id]["release_date"]
                    )
                ):
                    books[series_id] = {
                        key: book[key] for key in ("number", "language", "release_date")
                    }
        nearest = sorted(books, key=lambda item: books[item]["release_date"])[:100]
        found: dict[str, Card] = {}
        for start in range(0, len(nearest), 50):
            records = await self.mangabaka.get_many(nearest[start : start + 50])
            found |= {card["external_id"]: card for card in self._remember(records)}
        return [
            {**found[series_id], "next_volume": books[series_id]}
            for series_id in nearest
            if series_id in found
        ]

    def _owners(self) -> tuple[dict[str, str], dict[str, str]]:
        with self.database.connect() as connection:
            rows = connection.execute(
                "SELECT external_id, manga_id FROM metadata_source_record "
                "WHERE source='anilist' AND entity_type='series' AND entity_key=''"
            ).fetchall()
        return (
            self.database.catalogue_identity_owners(),
            {str(row["external_id"]): str(row["manga_id"]) for row in rows},
        )


def register_discovery_routes(
    app: FastAPI,
    settings: Settings,
    database: Database,
    sources: list[Any],
    *,
    mark: Callable[[Principal, list[dict[str, Any]]], Awaitable[list[dict[str, Any]]]],
) -> Discovery:
    """``mark`` adds the state of each title for one user."""

    by_name = {source.name: source for source in sources}
    discovery = Discovery(settings, database, by_name["mangabaka"], by_name["anilist"])

    def require_enabled() -> None:
        if not settings.discovery_enabled:
            raise HTTPException(
                status_code=404,
                detail="Discovery is off. Turn it on under Settings, Metadata.",
            )

    async def shown(answer: dict[str, Any], user: CurrentUser) -> dict[str, Any]:
        return {**answer, "results": await seen(user, answer["results"])}

    async def seen(user: CurrentUser, titles: list[Any]) -> list[dict[str, Any]]:
        return await mark(
            user, await asyncio.to_thread(visible_titles, database, user, titles)
        )

    async def require_allowed(identifier: str, user: CurrentUser) -> None:
        """``LookupError`` for a title above the user's own content limit."""

        if user.content_limit is None:
            return
        try:
            rating = (await discovery.title_card(identifier)).get("content_rating")
        except SourceUnavailable:
            rating = None
        if not rating_allowed(user.content_limit, [rating]):
            raise LookupError(identifier)

    @app.get("/api/discover/{row}")
    async def discover_row(row: Row, user: CurrentUser):
        require_enabled()
        return await shown(await discovery.row(row), user)

    @app.get("/api/discover/genres/{genre}")
    async def discover_genre(genre: str, user: CurrentUser):
        require_enabled()
        if genre not in GENRES:
            raise HTTPException(status_code=404, detail="Unknown genre")
        return await shown(await discovery.genre(genre), user)

    @app.get("/api/discover/titles/{identifier}")
    async def discover_title(identifier: str, user: CurrentUser):
        require_enabled()
        try:
            await require_allowed(identifier, user)
            title = await discovery.title(identifier)
            # The title first, then the related ones, if the catalogue answered.
            [shown_title, *related] = await seen(
                user, [title, *(title["relations"] or [])]
            )
            return {
                **shown_title,
                "relations": None if title["relations"] is None else related,
            }
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Title not found") from exc
        except SourceUnavailable as exc:
            raise HTTPException(
                status_code=502,
                detail="MangaBaka did not answer. Try again in a minute.",
            ) from exc

    @app.get("/api/discover/titles/{identifier}/similar")
    async def discover_similar(identifier: str, user: CurrentUser):
        require_enabled()
        try:
            await require_allowed(identifier, user)
            return await shown(await discovery.similar(identifier), user)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail="Title not found") from exc

    return discovery


__all__ = ["GENRES", "Discovery", "SourceUnavailable", "register_discovery_routes"]
