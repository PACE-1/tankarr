"""Comic runs for Add New, from the Grand Comics Database (comics.org).

MangaBaka carries few Western comics. The GCD answers without an account, but
allows an anonymous address only 30 requests an hour, so answers are kept.
Its data is licensed CC BY-SA 4.0.
"""

from __future__ import annotations

import re
from time import monotonic
from typing import Any

from tankarr.providers.base import ProviderHTTP

API_URL = "https://www.comics.org/api/v2"
USER_AGENT = "Tankarr (https://github.com/Renzodef/tankarr)"
PAGE_LIMIT = 2
KEEP_SECONDS = 86_400.0
KEEP_QUERIES = 200
RESULT_LIMIT = 24


def _words(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def comic_runs(
    rows: list[dict[str, Any]], query: str, languages: frozenset[str]
) -> list[dict[str, Any]]:
    """The runs worth offering, best match first."""

    wanted = _words(query)
    ranked = []
    for row in rows:
        name = str(row.get("name") or "").strip()
        issues = row.get("issue_count")
        identifier = row.get("id")
        if not name or not identifier or not isinstance(issues, int) or issues < 1:
            continue
        if str(row.get("language") or "") not in languages:
            continue
        year = row.get("year_began")
        kind = str(row.get("publishing_format") or "").strip()
        # One "issue" that is a book or a promotion ranks below a real run.
        single = issues == 1
        words = _words(name)
        order = (
            words != wanted,
            single,
            words[-len(wanted) :] != wanted,
            row.get("country") != "us",
            -issues,
            year or 9999,
        )
        ranked.append(
            (
                order,
                {
                    "id": f"gcd:{identifier}",
                    "title": f"{name} ({year})" if year else name,
                    "year": year,
                    "publisher": (row.get("publisher") or {}).get("name"),
                    "issue_count": issues,
                    "format": kind or None,
                    "ended": row.get("year_ended") is not None,
                },
            )
        )
    return [run for _, run in sorted(ranked, key=lambda item: item[0])][:RESULT_LIMIT]


class GrandComicsDatabase:
    def __init__(self, api_url: str = API_URL):
        self.api_url = api_url.rstrip("/")
        self.api = ProviderHTTP(
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            timeout_seconds=15.0,
            requests_per_second=1.0,
        )
        self._kept: dict[str, tuple[float, list[dict[str, Any]]]] = {}

    async def _rows(self, query: str) -> list[dict[str, Any]]:
        key = " ".join(_words(query))
        kept = self._kept.get(key)
        if kept and kept[0] > monotonic():
            return kept[1]
        rows: list[dict[str, Any]] = []
        for page in range(1, PAGE_LIMIT + 1):
            response = await self.api.request(
                "GET",
                f"{self.api_url}/series/",
                params={"name": query, "format": "json", "page": page},
            )
            payload = response.json()
            rows.extend(payload.get("results") or [])
            if not payload.get("next"):
                break
        while len(self._kept) >= KEEP_QUERIES:
            self._kept.pop(next(iter(self._kept)))
        self._kept[key] = (monotonic() + KEEP_SECONDS, rows)
        return rows

    async def search(
        self, query: str, languages: frozenset[str]
    ) -> list[dict[str, Any]]:
        cleaned = " ".join(query.split())
        if not _words(cleaned):
            return []
        return comic_runs(await self._rows(cleaned), cleaned, languages)

    async def aclose(self) -> None:
        await self.api.aclose()
