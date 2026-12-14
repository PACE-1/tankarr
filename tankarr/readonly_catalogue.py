"""Bulk catalogue matching for the groups of a read-only library scan.

A large existing collection holds many series that are not in the library
yet. Instead of searching the catalogue one group at a time, the operator asks
for candidates for every unmatched group at once. Nothing is written: the
result only proposes works, and a group is adopted only when the operator
presses Adopt with the work chosen.

A work is proposed as *confident* only when exactly one candidate has a title
or an alternative title that equals the group's name once both are
normalised. Anything looser is shown as candidates to choose from.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from tankarr.catalogue import catalogue_card
from tankarr.metadata.base import normalized_title
from tankarr.redaction import redact_secrets

# Groups matched in one request; the client sends larger previews in batches.
MATCH_GROUP_LIMIT = 200
# Candidates returned per group.
MATCH_CANDIDATES = 5
# Records asked from the catalogue per search; the confident check sees them all.
MATCH_SEARCH_LIMIT = 10
# Catalogue searches running at the same time.
MATCH_CONCURRENCY = 4

CatalogueSearch = Callable[[str, int], Awaitable[list[dict[str, Any]]]]


class CatalogueMatchError(ValueError):
    """A bulk match request that cannot be carried out."""


def match_key(value: object) -> str:
    """Normalised form used to compare a folder name with catalogue titles.

    Case, accents on Latin letters, punctuation and spacing are ignored and
    ``&``/``+`` read as words. A name made only of punctuation keeps its
    case-folded text so it never matches everything.
    """

    text = " ".join(str(value or "").split())
    return normalized_title(text) or text.casefold()


def _candidate(record: dict[str, Any], owners: dict[str, str]) -> dict[str, Any]:
    card = catalogue_card(record)
    owner = owners.get(str(card["external_id"]))
    alternatives = [str(title) for title in card.get("alternate_titles") or [] if title]
    return {
        "id": card["id"],
        "external_id": card["external_id"],
        "title": card["title"],
        "native_title": card.get("native_title"),
        "alternate_titles": alternatives[:10],
        "year": card.get("year"),
        "cover_url": card.get("cover_url"),
        "authors": list(card.get("authors") or [])[:5],
        "in_library": owner is not None,
        "library_manga_id": owner,
        "_names": {
            match_key(name)
            for name in (
                card["title"],
                record.get("title"),
                card.get("native_title"),
                *(record.get("localized_titles") or {}).values(),
                *(record.get("alternate_titles") or []),
            )
            if name
        },
    }


def _match_group(
    group: dict[str, str], records: list[dict[str, Any]], owners: dict[str, str]
) -> dict[str, Any]:
    wanted = match_key(group["title"])
    candidates: list[dict[str, Any]] = []
    seen: set[str] = set()
    for record in records:
        if not record.get("external_id"):
            continue
        candidate = _candidate(record, owners)
        if candidate["id"] in seen:
            continue
        seen.add(candidate["id"])
        candidates.append(candidate)
    for item in candidates:
        item["exact"] = bool(wanted) and wanted in item.pop("_names")
    exact = [item for item in candidates if item["exact"]]
    confident = exact[0]["id"] if len(exact) == 1 else None
    # Exact matches first, so a confident pick is never cut off.
    ordered = exact + [item for item in candidates if not item["exact"]]
    shown = ordered[:MATCH_CANDIDATES]
    if confident:
        status = "matched"
    elif shown:
        status = "choose"
    else:
        status = "not_found"
    return {
        "key": group["key"],
        "title": group["title"],
        "status": status,
        "confident": confident,
        "candidates": shown,
        "error": None,
    }


async def match_catalogue(
    groups: list[dict[str, Any]],
    search: CatalogueSearch,
    owners: dict[str, str],
    *,
    concurrency: int = MATCH_CONCURRENCY,
) -> dict[str, Any]:
    """Propose catalogue works for scan groups. Reads only; adopts nothing.

    ``groups`` carry the preview's ``key`` and ``title``. ``search(query,
    limit)`` returns normalised catalogue records; ``owners`` maps catalogue
    ids already in the library to their series, so those works are marked
    and never proposed as a new series. A failed search is reported for its
    group and does not fail the others. Groups with the same normalised name
    share one search.
    """

    if len(groups) > MATCH_GROUP_LIMIT:
        raise CatalogueMatchError(
            f"Match at most {MATCH_GROUP_LIMIT} series per request"
        )
    cleaned = []
    for group in groups:
        key = str(group.get("key") or "")
        title = " ".join(str(group.get("title") or "").split())
        if not key or not title:
            raise CatalogueMatchError("Every series needs its key and title")
        cleaned.append({"key": key, "title": title})

    semaphore = asyncio.Semaphore(max(1, concurrency))
    searches: dict[str, asyncio.Task] = {}

    async def run_search(query: str) -> list[dict[str, Any]]:
        async with semaphore:
            return list(await search(query, MATCH_SEARCH_LIMIT))

    for group in cleaned:
        name = match_key(group["title"])
        if name not in searches:
            searches[name] = asyncio.ensure_future(run_search(group["title"]))
    await asyncio.gather(*searches.values(), return_exceptions=True)

    matches = []
    for group in cleaned:
        task = searches[match_key(group["title"])]
        error = task.exception()
        if error is not None:
            matches.append(
                {
                    "key": group["key"],
                    "title": group["title"],
                    "status": "error",
                    "confident": None,
                    "candidates": [],
                    "error": redact_secrets(str(error) or type(error).__name__),
                }
            )
            continue
        matches.append(_match_group(group, task.result(), owners))
    summary = {
        status: sum(1 for item in matches if item["status"] == status)
        for status in ("matched", "choose", "not_found", "error")
    }
    return {"matches": matches, "summary": summary}
