"""Recommendations and a user's own AniList list."""

from __future__ import annotations

import asyncio
import json

import httpx
from test_request_rules import allow, reader_id, waiting
from test_requests import Site
from test_requests import site as site

from tankarr import reading_lists, request_notices
from tankarr.discovery import _card, mark_title_state


class SimilarTitles:
    """``Discovery`` as far as similar titles need it."""

    def __init__(self, site: Site, similar: dict[str, list[int]]):
        self.site = site
        self.answers = similar
        self.asked: list[str] = []
        self.ratings: dict[int, str | None] = {}

    async def similar(self, identifier: str) -> dict:
        self.asked.append(identifier)
        if identifier not in self.answers:
            raise LookupError(identifier)
        cards = [
            _card(
                {
                    "external_id": str(number),
                    "title": f"Work {number}",
                    "content_rating": self.ratings.get(number, "safe"),
                }
            )
            for number in self.answers[identifier]
        ]
        # AniList found it, MangaBaka has not said which work it is.
        cards.append({**cards[0], "id": "al:9", "external_id": None})
        owners = self.site.database.catalogue_identity_owners()
        return {
            "results": mark_title_state(cards, owners),
            "unavailable": ["AniList"],
            "unrated": 0,
        }


def reading(site: Site, client, number: int, *, day: int) -> str:
    """A series in the library in which this user has a bookmark."""

    request = site.ask(site.second, number)
    manga_id = site.answer("approve", number, request["id"])["library_manga_id"]
    site.own(manga_id, "1")
    user_id = reader_id(site, "reader" if client is site.reader else "second")
    site.database.save_reader_bookmark(
        manga_id, f"{manga_id}-1", page_index=0, user_id=user_id
    )
    with site.database.connect() as connection:
        connection.execute(
            "UPDATE reader_bookmark SET updated_at=? WHERE manga_id=? AND user_id=?",
            (f"2026-01-0{day}", manga_id, user_id),
        )
    return manga_id


def recommended(client) -> list[tuple[str, list[str]]]:
    answer = client.get("/api/recommendations")
    assert answer.status_code == 200, answer.text
    return [
        (title["id"], [cause["title"] for cause in title["because"]])
        for title in answer.json()["results"]
    ]


def test_recommendations_follow_only_your_own_reading(site):
    settings = site.app.state.settings
    assert site.reader.get("/api/recommendations").status_code == 404
    settings.discovery_enabled = True
    first = reading(site, site.reader, 1, day=1)
    reading(site, site.reader, 2, day=2)
    reading(site, site.second, 3, day=3)
    similar = site.app.state.discovery = SimilarTitles(
        site, {"mb:1": [10, 11, 2, 12], "mb:2": [13, 11], "mb:3": [99]}
    )
    # Two reasons first, then by rank; owned and unmatched titles left out.
    assert recommended(site.reader) == [
        ("mb:11", ["Work 2", "Work 1"]),
        ("mb:13", ["Work 2"]),
        ("mb:10", ["Work 1"]),
        ("mb:12", ["Work 1"]),
    ]
    assert similar.asked == ["mb:2", "mb:1"]
    answer = site.reader.get("/api/recommendations").json()
    assert answer["results"][2]["because"] == [{"manga_id": first, "title": "Work 1"}]
    assert answer["unavailable"] == ["AniList"]
    assert recommended(site.second) == [("mb:99", ["Work 3"])]

    # Requested, also when declined, and dismissed titles are left out.
    request = site.ask(site.reader, 13)
    site.answer("decline", 13, request["id"])
    dismissed = "/api/recommendations/dismissed"
    assert site.reader.put(f"{dismissed}/mb:11").status_code == 204
    assert site.reader.put(f"{dismissed}/mb:11").status_code == 204
    assert site.reader.put(f"{dismissed}/nonsense").status_code == 404
    assert [title for title, _ in recommended(site.reader)] == ["mb:10", "mb:12"]
    site.second.delete(f"{dismissed}/mb:11")
    assert len(recommended(site.reader)) == 2
    site.reader.delete(f"{dismissed}/mb:11")
    assert len(recommended(site.reader)) == 3


def test_recommendations_keep_the_content_limit(site):
    site.app.state.settings.discovery_enabled = True
    reading(site, site.reader, 1, day=1)
    similar = site.app.state.discovery = SimilarTitles(site, {"mb:1": [10, 11]})
    similar.ratings = {10: "erotica", 11: None}
    assert len(recommended(site.reader)) == 2
    site.admin.patch(f"/api/users/{reader_id(site)}", json={"content_limit": "safe"})
    # The bookmarked series has no rating, so it is hidden and causes nothing.
    assert recommended(site.reader) == []
    with site.database.connect() as connection:
        connection.execute(
            "INSERT INTO metadata_source_record (manga_id, source, entity_type, "
            "entity_key, external_id, match_confidence, data_json, raw_json, fetched_at) "
            "SELECT id, 'mangaupdates', 'series', '', '1', 1, "
            "'{\"content_rating\": \"safe\"}', '{}', '2026' FROM manga WHERE source_id='1'"
        )
    similar.ratings[11] = "safe"
    assert [title for title, _ in recommended(site.reader)] == ["mb:11"]


class AniList:
    """AniList's list of one user, and MangaBaka's answer for its ids."""

    def __init__(self, *numbers: int):
        self.numbers = list(numbers)
        self.asked: list[dict] = []
        self.lookups: list[int] = []
        self.private = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            number = int(request.url.path.rsplit("/", 1)[1])
            self.lookups.append(number)
            return httpx.Response(
                200,
                json={"data": {"series": [{"id": number - 100, "state": "active"}]}},
            )
        self.asked.append(json.loads(request.content)["variables"])
        if self.private:
            return httpx.Response(404, json={"errors": [{"message": "Private User"}]})
        entries = [{"media": {"id": 100 + n, "title": {}}} for n in self.numbers]
        return httpx.Response(
            200,
            json={"data": {"MediaListCollection": {"lists": [{"entries": entries}]}}},
        )


def link(site: Site, client, anilist: AniList, name: str = "Some_Reader") -> None:
    lists = site.app.state.reading_lists
    lists.transport = httpx.MockTransport(anilist)
    lists.lookup_interval_seconds = 0
    answer = client.put("/api/reading-list", json={"username": name})
    assert answer.status_code == 200, answer.text


def run(site: Site) -> None:
    async def once() -> None:
        lists = site.app.state.reading_lists
        for user_id in lists._due():
            await lists.sync(user_id)

    asyncio.run(once())


def an_hour_later(site: Site) -> None:
    asked_at = site.app.state.reading_lists._asked_at
    for user_id in asked_at:
        asked_at[user_id] -= reading_lists.MIN_PAUSE_SECONDS


def status(client) -> dict | None:
    return client.get("/api/reading-list").json()["list"]


def test_planned_titles_become_requests_within_the_limit(site):
    anilist = AniList(1, 66, 2, 3)
    assert status(site.reader) is None
    run(site)
    assert anilist.asked == []
    site.admin.patch(
        f"/api/users/{reader_id(site)}", json={"content_limit": "suggestive"}
    )
    allow(site, quota=2)
    link(site, site.reader, anilist)
    run(site)
    assert anilist.asked == [{"u": "Some_Reader", "s": ["PLANNING"], "chunk": 1}]
    # 66 is above the content limit; 3 waits for the next period.
    assert [group["external_id"] for group in site.queue()] == ["1", "2"]
    shown = status(site.reader)
    assert (shown["requested"], shown["waiting"], shown["error"]) == (2, 1, None)
    assert status(site.second) is None

    # Not before its time; then only what waited is looked up.
    run(site)
    assert len(anilist.asked) == 1
    allow(site, quota=5)
    anilist.lookups.clear()
    # Linked again soon after a run that asked for something: not yet either.
    link(site, site.reader, anilist)
    run(site)
    assert anilist.lookups == []
    an_hour_later(site)
    run(site)
    assert anilist.lookups == [103]
    assert (status(site.reader)["requested"], status(site.reader)["waiting"]) == (3, 0)

    # A declined request is not made again, whatever the list is called.
    [first, *_] = site.queue()
    site.answer("decline", 1, first["requests"][0]["id"])
    link(site, site.reader, anilist, "other-name")
    run(site)
    assert len(site.queue()) == 2


def test_a_trusted_user_and_a_list_that_cannot_be_read(site):
    allow(site, auto_approve=True)
    anilist = AniList(1)
    anilist.private = True
    link(site, site.reader, anilist)
    run(site)
    assert "is private" in status(site.reader)["error"]
    anilist.private = False
    link(site, site.reader, anilist)
    run(site)
    assert site.states(site.reader) == ["approved"]
    assert len(site.series()) == 1
    # Another user planning the same title asks for nothing new.
    link(site, site.second, anilist)
    run(site)
    assert site.states(site.second) == []


def test_a_long_list_is_approved_automatically_in_small_parts(site, monkeypatch):
    monkeypatch.setattr(reading_lists, "ENTRIES_PER_RUN", 4)
    monkeypatch.setattr(reading_lists, "AUTOMATIC_PER_RUN", 2)
    allow(site, auto_approve=True)
    anilist = AniList(*range(1, 10))
    for _ in range(3):
        # Taking the list away and back starts no new run.
        site.reader.delete("/api/reading-list")
        link(site, site.reader, anilist)
        run(site)
    assert len(site.series()) == 2
    # An administrator answers the others.
    assert [group["external_id"] for group in site.queue()] == ["3", "4"]
    an_hour_later(site)
    run(site)
    assert len(site.series()) == 4


def test_messages_about_lists_have_the_limit_of_all_messages(site, monkeypatch):
    monkeypatch.setattr(request_notices, "NOTICES_PER_HOUR", 2)
    monkeypatch.setattr(reading_lists, "ENTRIES_PER_RUN", 1)
    settings = site.app.state.settings
    settings.ntfy_url = "https://ntfy.example"
    settings.ntfy_on_request_created = True
    anilist = AniList(1, 2, 3, 4)
    for _ in range(4):
        link(site, site.reader, anilist)
        run(site)
        an_hour_later(site)
    assert len(site.queue()) == 4
    assert len(waiting(site)) == 2


def test_a_full_limit_stops_the_lookups(site, monkeypatch):
    allow(site, quota=0)
    anilist = AniList(*range(1, 20))
    link(site, site.reader, anilist)
    run(site)
    assert len(anilist.lookups) == 5
    assert status(site.reader)["waiting"] == 19
    allow(site)
    monkeypatch.setattr(reading_lists, "ENTRIES_PER_RUN", 3)
    link(site, site.reader, anilist)
    run(site)
    assert (status(site.reader)["requested"], status(site.reader)["waiting"]) == (3, 16)


def test_unlinking_and_deleting_a_user(site):
    anilist = AniList(1)
    link(site, site.reader, anilist)
    link(site, site.second, anilist)
    run(site)
    assert site.reader.delete("/api/reading-list").status_code == 204
    assert status(site.reader) is None

    def accounts() -> set[str]:
        with site.database.connect() as connection:
            rows = connection.execute("SELECT DISTINCT account FROM import_list_item")
            return {row[0] for row in rows}

    second = reader_id(site, "second")
    assert f"user:{second}" in accounts()
    site.admin.delete(f"/api/users/{second}")
    assert accounts() == {f"user:{reader_id(site)}"}
    wrong = site.reader.put("/api/reading-list", json={"username": "a b:c"})
    assert wrong.status_code == 422


def test_administrators_get_one_message_for_a_list(site):
    settings = site.app.state.settings
    settings.ntfy_url = "https://ntfy.example"
    settings.ntfy_on_request_created = True
    link(site, site.reader, AniList(1, 2, 3))
    run(site)
    with site.database.connect() as connection:
        [row] = connection.execute("SELECT notification FROM notification_outbox")
    assert json.loads(row[0])["message"] == (
        "reader asks for 3 titles of their AniList list."
    )


def test_a_user_blocked_during_a_run_asks_for_nothing_more(site):
    class Blocking(AniList):
        def __call__(self, request):
            if request.method == "GET" and self.lookups:
                site.app.state.users.update(reader_id(site), disabled=True)
            return super().__call__(request)

    link(site, site.reader, Blocking(1, 2, 3))
    run(site)
    assert [group["external_id"] for group in site.queue()] == ["1"]


def test_large_titles_at_the_top_do_not_hold_back_smaller_ones(site, monkeypatch):
    """With a volume limit, five long series at the top of the list made every
    title after them wait, also those that fit."""

    original = site.catalogue.get_series

    async def sized(external_id: str) -> dict:
        record = await original(external_id)
        record["volume_count"] = 20 if int(record["external_id"]) <= 6 else 1
        return record

    monkeypatch.setattr(site.catalogue, "get_series", sized)
    allow(site, quota=3, quota_unit="volumes")
    link(site, site.reader, AniList(*range(1, 10)))
    run(site)
    assert [group["external_id"] for group in site.queue()] == ["7", "8", "9"]
    assert status(site.reader)["waiting"] == 6


def test_an_unlinked_list_asks_for_nothing_more(site):
    class Unlinking(AniList):
        def __call__(self, request):
            if request.method == "GET" and self.lookups:
                site.reader.delete("/api/reading-list")
            return super().__call__(request)

    link(site, site.reader, Unlinking(1, 2, 3))
    run(site)
    assert [group["external_id"] for group in site.queue()] == ["1"]
