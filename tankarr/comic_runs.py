"""Comic runs of Comic Vine: finding, naming and asking for them.

MangaBaka carries few Western comics. A run is added as a manual work that is
pinned to its Comic Vine id. As a title that somebody can request it has the
id ``cv:<Comic Vine id>``.

Comic Vine rates nothing by age, so a comic counts as unrated: an account with
a content limit is offered none, and Comic Vine is not even asked for it. What
the text of a run marks as adult is left out unless the account asks for it.

The key allows 200 requests an hour for each kind of resource, and the whole
installation shares it. What requesters may spend of it is limited for each
user and for all of them together; answers are kept, and cost nothing again.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import HTTPException

from tankarr.access import Principal
from tankarr.catalogue import comic_id, parse_comic_id
from tankarr.metadata.comicvine import (
    ComicVineLimit,
    ComicVineMetadataSource,
    ComicVineNotFound,
    is_english_publisher,
    name_and_year,
    name_key,
    names_adult_content,
    run_key,
    run_title,
)

if TYPE_CHECKING:
    from tankarr.database import Database

#: How many runs one search offers.
MAX_COMIC_RUNS = 60
HOUR = 3600.0
#: Searches an hour. One can take three requests to Comic Vine, so all
#: requesters together leave at least 80 of 200 to the installation itself.
USER_SEARCHES = 20
ALL_SEARCHES = 40
#: Runs an hour that are looked up by their id, one request each.
USER_LOOKUPS = 20
ALL_LOOKUPS = 60
SEARCH_SECONDS = HOUR
RECORD_SECONDS = 6 * HOUR
KEPT_SEARCHES = 64
KEPT_RECORDS = 2000


class Allowance:
    """How often requesters may ask Comic Vine in an hour."""

    def __init__(self, each: int, together: int) -> None:
        self.each = each
        self.together = together
        self._spent: deque[tuple[float, int]] = deque()

    def spend(self, user_id: int) -> tuple[float, int]:
        """Count one question; the receipt gives it back with ``refund``."""

        now = time.monotonic()
        while self._spent and now - self._spent[0][0] >= HOUR:
            self._spent.popleft()
        own = [when for when, user in self._spent if user == user_id]
        if len(own) >= self.each:
            oldest = own[0]
        elif len(self._spent) >= self.together:
            oldest = self._spent[0][0]
        else:
            receipt = (now, user_id)
            self._spent.append(receipt)
            return receipt
        raise HTTPException(
            429,
            "Too many comic searches in the last hour. Try again later",
            headers={"Retry-After": str(math.ceil(oldest + HOUR - now))},
        )

    def refund(self, receipt: tuple[float, int]) -> None:
        """Comic Vine did not answer: that is no fault of who asked."""

        with suppress(ValueError):
            self._spent.remove(receipt)


class Kept:
    """The latest answers, each for a limited time."""

    def __init__(self, size: int, seconds: float) -> None:
        self.size = size
        self.seconds = seconds
        self._items: OrderedDict[str, tuple[float, Any]] = OrderedDict()

    def get(self, key: str) -> Any:
        kept = self._items.get(key)
        if kept is None or time.monotonic() - kept[0] >= self.seconds:
            return None
        self._items.move_to_end(key)
        return kept[1]

    def put(self, key: str, value: Any) -> None:
        self._items[key] = time.monotonic(), value
        self._items.move_to_end(key)
        while len(self._items) > self.size:
            self._items.popitem(last=False)


@dataclass(frozen=True, slots=True)
class ComicLibrary:
    """Which runs the library has."""

    series: frozenset[str]
    #: Comic Vine id to series.
    runs: Mapping[str, str]

    def place(self, record: Mapping[str, Any]) -> tuple[str, str | None]:
        """The title a run is added under, and its library series."""

        from tankarr.database import local_series_identity

        name = record["run_name"]
        count = record["chapter_count"]
        marks = [
            f"{count} issue" if count == 1 else f"{count} issues",
            f"Comic Vine {record['external_id']}",
        ]
        titles = [record["title"]] + [
            run_title(f"{name} ({mark})", record["year"], record["publisher"])
            for mark in marks
        ]
        if record["external_id"] in self.runs:
            return titles[0], self.runs[record["external_id"]]
        pinned = set(self.runs.values())
        manga_id = None
        for title in titles:
            manga_id = f"local-{local_series_identity(title, [])[:32]}"
            if manga_id not in self.series:
                return title, None
            # Pinned to another run, it is a book of the same name and
            # year. Without a pin, the title is all there is to go by.
            if manga_id not in pinned:
                return title, manga_id
        return titles[-1], manga_id


def request_facts(record: Mapping[str, Any]) -> dict[str, Any]:
    """What a stored request keeps of a run, so that approving it later needs
    no answer from Comic Vine."""

    return {
        key: record.get(key)
        for key in (
            "external_id",
            "title",
            "run_name",
            "year",
            "publisher",
            "chapter_count",
            "numbered_from_one",
            "collected",
            "description",
        )
    }


class ComicRuns:
    def __init__(
        self,
        database: Database,
        source: Callable[[], ComicVineMetadataSource | None],
    ) -> None:
        self.database = database
        self._source = source
        self._searches = Kept(KEPT_SEARCHES, SEARCH_SECONDS)
        self._records = Kept(KEPT_RECORDS, RECORD_SECONDS)
        self.searches = Allowance(USER_SEARCHES, ALL_SEARCHES)
        self.lookups = Allowance(USER_LOOKUPS, ALL_LOOKUPS)
        #: One question at a time for each user, so repeating it is free.
        self._asking: dict[int, asyncio.Lock] = {}

    def source(self) -> ComicVineMetadataSource | None:
        source = self._source()
        return source if source is not None and source.configured else None

    def offered(self, user: Principal) -> bool:
        """Whether this user can find comics at all."""

        return user.content_limit is None and self.source() is not None

    def library(self) -> ComicLibrary:
        with self.database.connect() as connection:
            series = connection.execute("SELECT id FROM manga").fetchall()
            runs = connection.execute(
                "SELECT external_id, manga_id FROM metadata_manual_correlation "
                "WHERE source='comicvine' AND NULLIF(trim(external_id), '') "
                "IS NOT NULL ORDER BY manga_id"
            ).fetchall()
        return ComicLibrary(
            frozenset(str(row["id"]) for row in series),
            {str(row["external_id"]): str(row["manga_id"]) for row in runs},
        )

    def owners(self) -> dict[str, str]:
        """Title id of a run to its series, like ``catalogue_identity_owners``."""

        return {comic_id(run): owner for run, owner in self.library().runs.items()}

    # ------------------------------------------------------------- finding

    async def find(self, query: str, user: Principal) -> list[dict[str, Any]]:
        """The runs a search may mean, each with its ``content_rating``."""

        source = self.source()
        if source is None or user.content_limit is not None:
            return []
        if user.is_admin:
            return await self._ask(source, query)
        key = " ".join(query.split()).casefold()
        async with self._asking.setdefault(user.user_id, asyncio.Lock()):
            found = self._searches.get(key)
            if found is None:
                receipt = self.searches.spend(user.user_id)
                try:
                    found = await self._ask(source, query)
                except HTTPException:
                    self.searches.refund(receipt)
                    raise
                self._searches.put(key, found)
        return found

    async def _ask(
        self, source: ComicVineMetadataSource, query: str
    ) -> list[dict[str, Any]]:
        try:
            records = await source.find_runs(query)
        except ComicVineLimit as exc:
            raise HTTPException(503, f"{exc}. Try again later") from exc
        except Exception as exc:  # noqa: BLE001 - the address holds the API key
            raise HTTPException(502, "Comic Vine search failed") from exc
        # Translations of a work often say nothing where the original does.
        adult = {
            record["run_name"].casefold() for record in records if _says_adult(record)
        }
        # The likeliest come first; nobody reads two hundred.
        return [
            self._keep(record, adult=record["run_name"].casefold() in adult)
            for record in [run for run in records if run["chapter_count"]][
                :MAX_COMIC_RUNS
            ]
        ]

    def _keep(self, record: dict[str, Any], *, adult: bool) -> dict[str, Any]:
        """Remember a record. Once marked as adult, it stays so."""

        known = self._records.get(record["external_id"])
        adult = adult or bool(known and known["content_rating"])
        record = {**record, "content_rating": "erotica" if adult else None}
        self._records.put(record["external_id"], record)
        return record

    async def record(self, title: str, user: Principal) -> dict[str, Any]:
        """One run by its title id, for somebody who asks for it."""

        run_id = parse_comic_id(title)
        source = self.source()
        if run_id is None or source is None or user.content_limit is not None:
            raise HTTPException(404, "Title not found")
        known = self._records.get(run_id)
        if known is not None:
            return known
        receipt = None if user.is_admin else self.lookups.spend(user.user_id)
        try:
            record = await source.get_series(run_id)
        except ComicVineNotFound as exc:
            raise HTTPException(404, "Title not found") from exc
        except Exception as exc:  # noqa: BLE001 - the address holds the API key
            if receipt is not None:
                self.lookups.refund(receipt)
            if isinstance(exc, ComicVineLimit):
                raise HTTPException(503, f"{exc}. Try again later") from exc
            raise HTTPException(502, "Comic Vine did not answer") from exc
        if record["external_id"] != run_id or not record["run_name"]:
            raise HTTPException(404, "Title not found")
        return self._keep(record, adult=_says_adult(record))

    async def cards(
        self, query: str, user: Principal, *, adult: bool = False
    ) -> dict[str, Any]:
        """A search as the interface and ``/api/v1`` show it.

        An administrator gets every run and its rating. For a requester the
        marked runs are only counted, unless they ask for them.
        """

        records = await self.find(query, user)
        library = await asyncio.to_thread(self.library)
        asked_name, asked_year = name_and_year(" ".join(query.split()))

        def is_named(record: dict[str, Any]) -> bool:
            return run_key(record) == name_key(asked_name) and is_english_publisher(
                record["publisher"]
            )

        dated_as_asked = any(
            record["year"] == asked_year and is_named(record) for record in records
        )

        def dated_beside(record: dict[str, Any]) -> bool:
            """The run that was asked for, under the year before or after."""

            return (
                asked_year is not None
                and not dated_as_asked
                and record["year"] is not None
                and abs(record["year"] - asked_year) == 1
                and is_named(record)
            )

        shown = [
            record
            for record in records
            if user.is_admin or adult or not record["content_rating"]
        ]
        results = []
        for record in shown:
            title, library_id = library.place(record)
            title_id = comic_id(record["external_id"])
            results.append(
                {
                    "id": record["external_id"],
                    "title_id": title_id,
                    # What a request for it is known by.
                    "external_id": title_id,
                    "title": title,
                    "year": record["year"],
                    "asked_year": asked_year if dated_beside(record) else None,
                    "publisher": record["publisher"],
                    "original_language": record["original_language"],
                    "issue_count": record["chapter_count"],
                    "numbered_from_one": record["numbered_from_one"],
                    "collected": record["collected"],
                    "description": record["description"],
                    "cover_url": (record["cover"] or {}).get("url"),
                    "library_manga_id": library_id,
                    # The library has another run of this name and year.
                    "shares_title": library_id is None and title != record["title"],
                    "content_rating": record["content_rating"],
                }
            )
        return {"results": results, "hidden_adult": len(records) - len(shown)}


def _says_adult(record: Mapping[str, Any]) -> bool:
    return names_adult_content(
        record["run_name"], record["publisher"], record["description"]
    )
