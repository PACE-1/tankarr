"""Because you read: titles like the ones a user keeps a bookmark in.

Built on demand from the user's own bookmarks and from ``Discovery.similar``,
which asks the catalogues about one work by its ID and remembers the answer.
Nothing about the user leaves the server, and nobody else's reading counts.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from fastapi import FastAPI, HTTPException

from tankarr.access import CurrentUser, Principal
from tankarr.catalogue import parse_catalogue_id
from tankarr.content_limit import visible_series, visible_titles

if TYPE_CHECKING:
    from tankarr.config import Settings
    from tankarr.database import Database
    from tankarr.discovery import Discovery
    from tankarr.requests import Requests

DISMISSED_TABLE = """
CREATE TABLE IF NOT EXISTS dismissed_title (
    user_id INTEGER NOT NULL REFERENCES user_account(id) ON DELETE CASCADE,
    external_id TEXT NOT NULL,
    PRIMARY KEY (user_id, external_id)
) WITHOUT ROWID;
"""

#: The series read last; more would only repeat the same titles.
SOURCES = 6
LIMIT = 30
MAX_DISMISSED = 5_000


class Recommendations:
    def __init__(
        self,
        database: Database,
        requests: Requests,
        discovery: Callable[[], Discovery],
    ) -> None:
        self.database = database
        self.requests = requests
        self.discovery = discovery

    async def for_user(self, user: Principal) -> dict[str, Any]:
        """``unavailable`` names the catalogues that did not answer."""

        sources, left_out = await asyncio.to_thread(self._reading, user)
        answers = await asyncio.gather(
            *(self._similar(external_id) for external_id, _ in sources)
        )
        found: dict[str, dict[str, Any]] = {}
        # The best match of every series before the second best of any.
        ranked = [
            (position, title)
            for rank in range(max((len(a["results"]) for a in answers), default=0))
            for position, answer in enumerate(answers)
            for title in answer["results"][rank : rank + 1]
        ]
        for position, title in ranked:
            external_id = title.get("external_id")
            # One not matched yet cannot be compared with what they know.
            if not external_id or external_id in left_out or title["in_library"]:
                continue
            found.setdefault(external_id, {**title, "because": []})["because"].append(
                sources[position][1]
            )
        titles = sorted(found.values(), key=lambda title: -len(title["because"]))
        shown = await asyncio.to_thread(visible_titles, self.database, user, titles)
        return {
            "results": await self.requests.mark(user, shown[:LIMIT]),
            "unavailable": sorted(
                {name for answer in answers for name in answer["unavailable"]}
            ),
        }

    async def _similar(self, external_id: str) -> dict[str, Any]:
        try:
            return await self.discovery().similar(f"mb:{external_id}")
        except LookupError:
            # Above the age rating of discovery, or gone from the catalogue.
            return {"results": [], "unavailable": []}

    def _reading(
        self, user: Principal
    ) -> tuple[list[tuple[str, dict[str, str]]], set[str]]:
        """The user's latest series with their catalogue ids, and the ids of
        titles they asked for or do not want to see."""

        visible = visible_series(self.database, user)
        catalogue_ids = {
            manga_id: external_id
            for external_id, manga_id in self.database.catalogue_identity_owners().items()
        }
        sources = [
            (
                catalogue_ids[row["manga_id"]],
                {"manga_id": row["manga_id"], "title": row["manga_title"]},
            )
            for row in self.database.list_reader_bookmarks(user_id=user.user_id)
            if row["manga_id"] in catalogue_ids
            and (visible is None or row["manga_id"] in visible)
        ]
        with self.database.connect() as connection:
            left_out = {
                row[0]
                for row in connection.execute(
                    "SELECT external_id FROM dismissed_title WHERE user_id=? "
                    "UNION SELECT external_id FROM title_request WHERE user_id=?",
                    (user.user_id, user.user_id),
                )
            }
        return sources[:SOURCES], left_out

    def dismiss(self, user_id: int, external_id: str) -> bool:
        with self.database.write_snapshot(), self.database.connect() as connection:
            [count] = connection.execute(
                "SELECT COUNT(*) FROM dismissed_title WHERE user_id=?", (user_id,)
            ).fetchone()
            if count >= MAX_DISMISSED:
                return False
            connection.execute(
                "INSERT OR IGNORE INTO dismissed_title VALUES (?, ?)",
                (user_id, external_id),
            )
        return True

    def restore(self, user_id: int, external_id: str) -> None:
        with self.database.connect() as connection:
            connection.execute(
                "DELETE FROM dismissed_title WHERE user_id=? AND external_id=?",
                (user_id, external_id),
            )


def register_recommendation_routes(
    app: FastAPI, settings: Settings, recommendations: Recommendations
) -> None:
    def catalogue_number(title_id: str) -> str:
        external_id = parse_catalogue_id(title_id)
        if external_id is None:
            raise HTTPException(404, "Title not found")
        return external_id

    @app.get("/api/recommendations")
    async def recommended_titles(user: CurrentUser):
        if not settings.discovery_enabled:
            raise HTTPException(404, "Discovery is off")
        return await recommendations.for_user(user)

    @app.put("/api/recommendations/dismissed/{title_id}", status_code=204)
    def dismiss_title(title_id: str, user: CurrentUser):
        if not recommendations.dismiss(user.user_id, catalogue_number(title_id)):
            raise HTTPException(409, "Too many titles are hidden")

    @app.delete("/api/recommendations/dismissed/{title_id}", status_code=204)
    def restore_title(title_id: str, user: CurrentUser):
        recommendations.restore(user.user_id, catalogue_number(title_id))
