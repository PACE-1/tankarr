"""The optional age limit of a user: the highest content rating they may see.

One rule for the library, the reader, catalogue search and every later list.
Ratings are the catalogues' own words; there is no reliable age per work. A
work that no catalogue rated is hidden from a user with a limit, and when
catalogues disagree the strictest rating counts.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any

from tankarr.access import Principal
from tankarr.catalogue import parse_comic_id

if TYPE_CHECKING:
    from tankarr.database import Database

#: From open to explicit. A limit is one of the first three; None is no limit.
CONTENT_RATINGS = ("safe", "suggestive", "erotica", "pornographic")
CONTENT_LIMITS = CONTENT_RATINGS[:-1]
_LEVELS = {rating: level for level, rating in enumerate(CONTENT_RATINGS)}


def rating_allowed(limit: str | None, ratings: Iterable[object]) -> bool:
    """Whether a work with these catalogue ratings is within ``limit``."""

    if limit is None:
        return True
    known = {str(rating or "").strip().casefold() for rating in ratings} - {""}
    highest = _LEVELS["pornographic"]
    # An unknown word, like AniList's "nsfw", counts as the strictest rating.
    return bool(known) and (
        max(_LEVELS.get(rating, highest) for rating in known) <= _LEVELS[limit]
    )


def title_allowed(limit: str | None, title_id: object, rating: object) -> bool:
    """Whether somebody with ``limit`` may ask for this title.

    Comic Vine has no age ratings. What the text of a run gives away marks it as
    adult, but never rates it: with a limit there are none of its runs.
    """

    if parse_comic_id(title_id) is not None:
        return limit is None
    return rating_allowed(limit, [rating])


def _ratings(database: Database, manga_id: str | None = None) -> dict[str, list[str]]:
    query = """
        SELECT manga_id, source, json_extract(data_json, '$.content_rating') AS rating
        FROM metadata_source_record WHERE entity_type IN ('work', 'series')
        -- A run of Comic Vine is unrated, whatever a namesake elsewhere is.
        AND manga_id NOT IN (
            SELECT id FROM manga JOIN metadata_manual_correlation AS pin
            ON pin.manga_id=manga.id AND pin.source='comicvine'
            WHERE manga.provider='local' AND manga.category_override='comic'
        )
    """
    with database.connect() as connection:
        rows = connection.execute(
            query if manga_id is None else f"{query} AND manga_id=?",
            () if manga_id is None else (manga_id,),
        ).fetchall()
    ratings: dict[str, list[str]] = {}
    for row in rows:
        # AniList only says "not adult", which is no statement about the rest.
        if row["rating"] and (row["source"], row["rating"]) != ("anilist", "safe"):
            ratings.setdefault(str(row["manga_id"]), []).append(str(row["rating"]))
    return ratings


def visible_series(database: Database, principal: Principal) -> set[str] | None:
    """Ids of the library series this user may see; None means all of them."""

    if principal.content_limit is None:
        return None
    return {
        manga_id
        for manga_id, ratings in _ratings(database).items()
        if rating_allowed(principal.content_limit, ratings)
    }


def series_visible(database: Database, principal: Principal, manga_id: str) -> bool:
    if principal.content_limit is None:
        return True
    return rating_allowed(
        principal.content_limit, _ratings(database, manga_id).get(manga_id, ())
    )


def visible_titles(
    database: Database, principal: Principal, titles: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Catalogue titles (search, discovery) this user may see.

    Each carries its ``content_rating``. A library series behind a title that
    the user may not see is not mentioned.
    """

    shown = [
        dict(title)
        for title in titles
        if rating_allowed(principal.content_limit, [title.get("content_rating")])
    ]
    visible = visible_series(database, principal)
    if visible is not None:
        for title in shown:
            if title.get("library_manga_id") not in visible:
                title.update(in_library=False, library_manga_id=None)
    return shown


def parameters_visible(
    database: Database, principal: Principal, parameters: Mapping[str, Any]
) -> bool:
    """The check ``AccessMiddleware`` makes for a route about one series or book."""

    if "manga_id" in parameters and not series_visible(
        database, principal, str(parameters["manga_id"])
    ):
        return False
    release_id = parameters.get("release_id") or parameters.get("chapter_id")
    if release_id is None:
        return True
    with database.connect() as connection:
        row = connection.execute(
            "SELECT manga_id FROM chapter_release WHERE id=?", (str(release_id),)
        ).fetchone()
    return row is not None and series_visible(database, principal, str(row["manga_id"]))
