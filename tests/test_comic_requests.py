"""Requesters find and request comic runs of Comic Vine."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from test_api_keys import new_key, with_key
from test_comic_catalogue_search import volume
from test_request_rules import allow, hear, quota, waiting
from test_requests import Site

from tankarr import comic_runs
from tankarr.catalogue_add import CatalogueAdds
from tankarr.failures import SourceUnreachable
from tankarr.metadata.comicvine import (
    ComicVineError,
    ComicVineMetadataSource,
    ComicVineNotFound,
)
from tankarr.release_sources import ReleaseSourceManager


def numbered(run: dict, first: str = "1") -> dict:
    last = int(first) + run["count_of_issues"] - 1
    run["first_issue"] = {"issue_number": first}
    run["last_issue"] = {"issue_number": str(last)}
    return run


class ComicVine(ComicVineMetadataSource):
    """The real source; only what goes over the network is made up."""

    def __init__(self) -> None:
        super().__init__(
            SimpleNamespace(comicvine_api_key="key", request_timeout_seconds=5)
        )
        self.asked: list[str] = []
        self.down = False
        adult = numbered(volume(66, "Secret Night", 4))
        adult["description"] = "<p>An erotic thriller.</p>"
        translation = numbered(volume(67, "Secret Night", 4, "2017"))
        books = numbered(volume(8, "Secret Wars Library", 3))
        books["deck"] = "Hardcovers collecting the monthly."
        self.runs = {
            str(run["id"]): run
            for run in (
                numbered(volume(1, "Secret Wars", 18)),
                numbered(volume(2, "Secret Wars", 5)),
                numbered(volume(9, "Secret Empire", 3), "500"),
                adult,
                translation,
                books,
            )
        }

    async def _get(self, path: str, **params):
        self.asked.append(path)
        if self.down:
            raise ComicVineError("Comic Vine request failed (503)", 503)
        if path == "search":
            return {"results": list(self.runs.values())}
        if path == "issues":
            return {"results": [], "number_of_total_results": 0}
        run = self.runs.get(path.removeprefix("volume/4050-"))
        if run is None:
            raise ComicVineNotFound("Comic Vine has no such run", 404)
        return {"results": run}


class ComicSite(Site):
    def __init__(self, tmp_path, monkeypatch):
        real: list = []
        prepare = CatalogueAdds.__init__

        def remember(adds, *args, set_up, **options):
            real.append(set_up)
            prepare(adds, *args, set_up=set_up, **options)

        monkeypatch.setattr(CatalogueAdds, "__init__", remember)
        super().__init__(tmp_path, monkeypatch)
        self.real_set_up = real[0]
        self.vine = ComicVine()
        monkeypatch.setattr(
            self.app.state.metadata, "sources", [self.catalogue, self.vine]
        )

    def find(self, client, query="secret", **params) -> dict[str, dict]:
        answer = client.get("/api/search/comics", params={"q": query, **params})
        assert answer.status_code == 200, answer.text
        return {run["id"]: run for run in answer.json()["results"]}

    def want(self, client, number, status=201, **wish):
        answer = client.post("/api/requests", json={"title_id": f"cv:{number}", **wish})
        assert answer.status_code == status, answer.text
        return answer.json()

    def limit(self, rating: str | None) -> None:
        answer = self.admin.patch(self.reader_path, json={"content_limit": rating})
        assert answer.status_code == 200, answer.text

    def pins(self) -> dict[str, str]:
        return dict(self.requests.comics.library().runs)


@pytest.fixture
def site(tmp_path, monkeypatch) -> ComicSite:
    return ComicSite(tmp_path, monkeypatch)


# ------------------------------------------------------------ the whole way


def test_a_requester_finds_requests_and_gets_a_comic(site):
    assert site.reader.get("/api/requests/options").json()["comics"] is True
    run = site.find(site.reader)["1"]
    assert (run["title"], run["title_id"]) == ("Secret Wars (2015)", "cv:1")
    assert run["cover_url"].endswith("/1.jpg")
    assert run["description"] == "Worlds collide."
    assert (run["publisher"], run["issue_count"]) == ("Marvel", 18)
    assert run["title_state"] is None

    made = site.want(site.reader, 1, note="please")
    assert (made["title_id"], made["state"]) == ("cv:1", "pending")
    assert (made["cover_url"], made["work_type"]) == (run["cover_url"], "Comic")
    assert site.find(site.reader)["1"]["title_state"] == "pending"
    assert site.find(site.second)["1"]["title_state"] is None
    site.want(site.reader, 1, status=409)
    second = site.want(site.second, 1)

    [group] = site.queue()
    assert (group["title_id"], group["external_id"]) == ("cv:1", "cv:1")
    assert (group["publisher"], group["chapter_count"]) == ("Marvel", 18)
    assert (group["monitor_mode"], group["namesake"]) == ("all", False)
    assert "comic" not in group
    # Approving needs no answer of Comic Vine.
    site.vine.down = True
    asked = len(site.vine.asked)
    manga_id = site.answer("approve", "cv:1", made["id"], second["id"])[
        "library_manga_id"
    ]
    assert len(site.vine.asked) == asked

    manga = site.database.get_manga(manga_id)
    assert (manga["title"], manga["provider"]) == ("Secret Wars (2015)", "local")
    assert (manga["category_override"], manga["monitor_mode"]) == ("comic", "all")
    assert manga["expected_count_override"] == 18
    assert site.pins() == {"1": manga_id}
    assert site.states(site.reader) == site.states(site.second) == ["approved"]
    run = site.find(site.reader)["1"]
    assert (run["library_manga_id"], run["title_state"]) == (manga_id, "approved")
    link = site.reader.get(f"/api/manga/{manga_id}/reader-link").json()
    assert link["title_id"] == "cv:1"
    # Already on its way: nothing to approve again.
    site.answer("approve", "cv:1", made["id"], status=409)


def test_a_comic_is_requested_as_a_whole_run(site):
    site.want(site.reader, 1, status=409, scope="future")
    site.want(site.reader, 1, status=409, scope="volumes", volumes=[1])
    site.want(site.reader, 404, status=404)
    for title in ("cv:0", "cv:x", "cv:1/../2", "comicvine:1"):
        answer = site.reader.post("/api/requests", json={"title_id": title})
        assert answer.status_code == 404, title
    made = site.want(site.reader, 1)
    site.answer("approve", "cv:1", made["id"], status=409, volumes=[1])
    site.answer("approve", "cv:1", made["id"], status=409, monitor_mode="future")
    assert site.queue()


def test_a_declined_comic_is_not_added(site):
    made = site.want(site.reader, 1)
    site.answer("decline", "cv:1", made["id"], reason="Not this one")
    assert site.states(site.reader) == ["declined"]
    assert site.pins() == {}


def test_a_run_added_by_hand_answers_its_request(site):
    site.want(site.reader, 1)
    added = site.admin.post(
        "/api/manga/manual",
        json={
            "title": "Secret Wars (2015)",
            "original_language": "en",
            "expected_unit": "issues",
            "expected_book_count": 18,
        },
    ).json()
    site.database.replace_manual_metadata_correlations(
        added["id"], {"comicvine": {"external_id": "1", "url": ""}}
    )
    site.sync()
    assert site.states(site.reader) == ["approved"]


def test_a_namesake_waits_for_an_administrator(site):
    allow(site, auto_approve=True)
    site.want(site.reader, 1)
    assert site.states(site.reader) == ["approved"]
    # Release names do not tell the two runs of 2015 apart.
    second = site.want(site.reader, 2)
    assert site.states(site.reader)[0] == "failed"
    [group] = site.queue()
    assert (group["namesake"], group["monitor_mode"]) == (True, "none")
    manga_id = site.answer("approve", "cv:2", second["id"])["library_manga_id"]
    manga = site.database.get_manga(manga_id)
    assert manga["title"] == "Secret Wars (5 issues) (2015)"
    assert manga["monitor_mode"] == "none"
    assert set(site.pins()) == {"1", "2"}


# --------------------------------------------------------------- the set-up


def test_the_set_up_pins_the_run_and_waits_for_comic_vine(site, monkeypatch):
    seen: list[str] = []

    async def correlate(manga_id, values):
        seen.append(values["comicvine"])
        if site.vine.down:
            raise SourceUnreachable("down")

    async def nothing(*_arguments, **_options):
        return {}

    monkeypatch.setattr(
        site.app.state.metadata, "update_manual_correlations", correlate
    )
    monkeypatch.setattr(ReleaseSourceManager, "discover_and_refresh", nothing)
    monkeypatch.setattr(site.app.state.monitor, "search_wanted_series", nothing)
    monkeypatch.setattr(site.app.state.monitor, "queue_missing", nothing)
    made = site.want(site.reader, 9)
    manga_id = site.answer("approve", "cv:9", made["id"])["library_manga_id"]

    def mode() -> str:
        return site.database.get_manga(manga_id)["monitor_mode"]

    # It starts at #500: nothing is wanted before the list of issues is there.
    assert mode() == "none"
    row = {
        "manga_id": manga_id,
        "catalogue_id": "cv:9",
        "monitor_new": 1,
        "search": 1,
    }
    site.vine.down = True
    with pytest.raises(SourceUnreachable):
        asyncio.run(site.real_set_up(row))
    site.vine.down = False
    asyncio.run(site.real_set_up(row))
    assert (mode(), seen) == ("none", ["9", "9"])
    monkeypatch.setattr(
        site.database,
        "get_series_metadata",
        lambda _id: {"data": {"issue_numbers": ["500", "501", "502"]}},
    )
    asyncio.run(site.real_set_up(row))
    assert mode() == "all"


def test_none_chosen_during_the_set_up_is_kept(site, monkeypatch):
    """The set-up turned the monitoring on over the person's choice (#341)."""

    async def nothing(*_arguments, **_options):
        return {}

    monkeypatch.setattr(site.app.state.metadata, "update_manual_correlations", nothing)
    monkeypatch.setattr(ReleaseSourceManager, "discover_and_refresh", nothing)
    made = site.want(site.reader, 9)
    manga_id = site.answer("approve", "cv:9", made["id"])["library_manga_id"]
    row = {"manga_id": manga_id, "catalogue_id": "cv:9", "monitor_new": 1, "search": 1}
    site.requests.adds.note_setup(manga_id, monitor_new=True, search=True)
    answer = site.admin.patch(f"/api/manga/{manga_id}", json={"monitor_mode": "none"})
    assert answer.status_code == 200, answer.text
    monkeypatch.setattr(
        site.database,
        "get_series_metadata",
        lambda _id: {"data": {"issue_numbers": ["500", "501", "502"]}},
    )

    asyncio.run(site.real_set_up(row))

    assert site.database.get_manga(manga_id)["monitor_mode"] == "none"


def test_an_outage_of_comic_vine_is_told_from_a_wrong_id(site):
    made = site.want(site.reader, 1)
    manga_id = site.answer("approve", "cv:1", made["id"])["library_manga_id"]
    correlate = site.app.state.metadata.update_manual_correlations
    site.vine.down = True
    with pytest.raises(SourceUnreachable):
        asyncio.run(correlate(manga_id, {"comicvine": "1"}))
    site.vine.down = False
    with pytest.raises(ValueError, match="could not load that exact ID"):
        asyncio.run(correlate(manga_id, {"comicvine": "404"}))


# ----------------------------------------------------------- content limits


@pytest.mark.parametrize("rating", ["safe", "suggestive", "erotica"])
def test_an_account_with_a_limit_has_no_comics(site, rating):
    request = site.want(site.second, 1)
    marked = site.want(site.second, 66, adult=True)
    manga_id = site.answer("approve", "cv:1", request["id"])["library_manga_id"]
    adult_id = site.answer("approve", "cv:66", marked["id"])["library_manga_id"]
    assert site.reader.get(f"/api/manga/{manga_id}").status_code == 200
    site.limit(rating)
    asked = len(site.vine.asked)

    # Search
    assert site.reader.get("/api/requests/options").json()["comics"] is False
    for adult in (False, True):
        found = site.reader.get(f"/api/search/comics?q=secret&adult={adult}")
        assert found.json() == {"results": [], "hidden_adult": 0}
    key = with_key(site.app, new_key(site.reader, "requests"))
    assert key.get("/api/v1/search/comics?q=secret&adult=true").json()["total"] == 0
    # Request: an existing, an owned and an unknown run are all the same.
    for number in (1, 2, 66, 404):
        for adult in (False, True):
            refused = site.want(site.reader, number, status=404, adult=adult)
            assert refused == {"detail": "Title not found"}
    body = {"title_id": "cv:1", "adult": True}
    assert key.post("/api/v1/requests", json=body).status_code == 404
    # Detail, covers and the library
    for hidden in (manga_id, adult_id):
        for path in (
            f"/api/manga/{hidden}",
            f"/api/manga/{hidden}/reader-link",
            f"/api/metadata/artwork/{hidden}/series",
            f"/api/metadata/artwork/{hidden}/series/thumbnail/320",
            f"/api/metadata/artwork/{hidden}/volumes/1",
            f"/api/covers/local/{hidden}/cover.jpg",
            f"/opds/series/{hidden}",
            f"/v1/series/{hidden}",
            f"/v1/series/{hidden}/cover",
        ):
            assert site.reader.get(path).status_code in {401, 404}, path
    shown = {item["id"] for item in site.reader.get("/api/manga?fresh=true").json()}
    assert not shown & {manga_id, adult_id}
    # Comic Vine was not asked for somebody who may see nothing of it.
    assert len(site.vine.asked) == asked


def test_a_rating_from_elsewhere_does_not_rate_a_comic(site):
    request = site.want(site.second, 1)
    manga_id = site.answer("approve", "cv:1", request["id"])["library_manga_id"]
    site.database.save_metadata_source_record(
        manga_id=manga_id,
        entity_type="work",
        entity_key="",
        source="mangabaka",
        external_id="5",
        match_confidence=1.0,
        match_reason="",
        data={"title": "Secret Wars", "content_rating": "safe"},
        raw={},
    )
    site.limit("safe")
    assert site.reader.get(f"/api/manga/{manga_id}").status_code == 404


def test_a_new_limit_hides_requests_and_stops_automatic_approval(site):
    site.want(site.reader, 1)
    site.want(site.reader, 66, adult=True)
    with site.database.connect() as connection:
        connection.execute("UPDATE title_request SET automatic=1")
    # The rating given for its words, "erotica", is not within this limit.
    site.limit("erotica")
    assert site.states(site.reader) == []
    key = with_key(site.app, new_key(site.reader, "requests"))
    assert key.get("/api/v1/requests").json()["total"] == 0
    site.sync()
    assert site.pins() == {}
    assert {group["requests"][0]["state"] for group in site.queue()} == {"failed"}
    # Nor is the user told about it.
    hear(site, site.reader)
    for number in (1, 66):
        [request] = [
            group["requests"][0]
            for group in site.queue()
            if group["external_id"] == f"cv:{number}"
        ]
        site.answer("decline", f"cv:{number}", request["id"], reason="No")
    assert waiting(site) == []


def test_marked_runs_are_hidden_until_somebody_asks_for_them(site):
    answer = site.reader.get("/api/search/comics?q=secret").json()
    # The translation says nothing itself; its original does.
    assert not {"66", "67"} & {run["id"] for run in answer["results"]}
    assert answer["hidden_adult"] == 2
    assert "Night" not in str(answer)
    key = with_key(site.app, new_key(site.reader, "requests"))
    items = key.get("/api/v1/search/comics?q=secret").json()["items"]
    assert not {"cv:66", "cv:67"} & {item["id"] for item in items}
    for number in (66, 67):
        site.want(site.reader, number, status=404)
        body = {"title_id": f"cv:{number}"}
        assert key.post("/api/v1/requests", json=body).status_code == 404

    asked = site.find(site.reader, adult=True)
    assert asked["66"]["content_rating"] == asked["67"]["content_rating"] == "erotica"
    site.want(site.reader, 67, adult=True)
    # Without a search before it, the text of the run itself is read.
    site.requests.comics._records = comic_runs.Kept(10, 60)
    site.want(site.reader, 66, status=404)
    site.want(site.reader, 66, adult=True)
    # An administrator's search still names them, for its own switch.
    assert site.find(site.admin)["66"]["content_rating"] == "erotica"


# ------------------------------------------------------------------ quotas


def test_comics_count_for_the_limit_like_manga(site):
    allow(site, quota=3, quota_unit="volumes")
    # 18 issues are two volumes' worth, as 18 chapters are.
    first = site.want(site.reader, 1)
    assert quota(site.reader)["left"] == 1
    # Three collected books are three volumes, not a third of one.
    assert "3 volumes" in site.want(site.reader, 8, status=409)["detail"]
    site.reader.delete(f"/api/requests/{first['id']}")
    site.want(site.reader, 8)
    assert quota(site.reader)["left"] == 0
    refused = site.want(site.reader, 9, status=409)
    assert "left for 30 days" in refused["detail"]

    allow(site, "second", quota=2)
    site.want(site.second, 1)
    site.ask(site.second, 1)  # A manga with the same number is another title.
    site.want(site.second, 9, status=409)
    site.ask(site.second, 3, status=409)


def test_automatic_approval_adds_a_comic(site):
    allow(site, auto_approve=True, quota=1)
    made = site.want(site.reader, 1)
    assert made["state"] == "approved"
    assert set(site.pins()) == {"1"}
    site.want(site.reader, 9, status=409)
    # What the library already follows counts for no limit.
    assert site.want(site.second, 1)["state"] == "approved"


# ------------------------------------------------------- the key they share


def test_one_user_cannot_spend_the_key(site, monkeypatch):
    monkeypatch.setattr(site.requests.comics.searches, "each", 2)
    monkeypatch.setattr(site.requests.comics.searches, "together", 3)
    for _ in range(5):
        site.find(site.reader, "Secret  Wars")
        site.find(site.second, "secret wars")
    assert site.vine.asked == ["search"]
    site.find(site.reader, "other")
    refused = site.reader.get("/api/search/comics?q=third")
    assert refused.status_code == 429
    assert 0 < int(refused.headers["Retry-After"]) <= 3600
    key = with_key(site.app, new_key(site.reader, "requests"))
    answer = key.get("/api/v1/search/comics?q=third")
    assert (answer.status_code, list(answer.json())) == (429, ["detail"])
    # What is known already is still shown, and others are not held up.
    assert site.find(site.reader, "other")
    assert site.find(site.second, "third")
    assert site.second.get("/api/search/comics?q=fourth").status_code == 429
    assert site.find(site.admin, "fourth")
    assert site.vine.asked == ["search"] * 4


def test_the_allowance_leaves_room_and_comes_back(monkeypatch):
    # One search asks Comic Vine three times at most; it allows 200 an hour.
    assert comic_runs.USER_SEARCHES * 2 <= comic_runs.ALL_SEARCHES
    assert comic_runs.ALL_SEARCHES * 3 <= 120
    now = [0.0]
    monkeypatch.setattr(comic_runs.time, "monotonic", lambda: now[0])
    allowance = comic_runs.Allowance(1, 5)
    allowance.spend(7)
    with pytest.raises(comic_runs.HTTPException):
        allowance.spend(7)
    allowance.spend(8)
    now[0] = 3600.0
    allowance.spend(7)


def test_ids_cannot_be_tried_without_end(site, monkeypatch):
    monkeypatch.setattr(site.requests.comics.lookups, "each", 2)
    for number in (301, 302):
        site.want(site.reader, number, status=404)
    site.want(site.reader, 303, status=429)
    assert len(site.vine.asked) == 2
    # A run from a search needs no look-up.
    site.find(site.second)
    site.want(site.reader, 1)


def test_an_outage_uses_up_nobodys_allowance(site, monkeypatch):
    comics = site.requests.comics
    for allowance in (comics.searches, comics.lookups):
        monkeypatch.setattr(allowance, "each", 1)
        monkeypatch.setattr(allowance, "together", 1)
    site.vine.down = True
    for _ in range(3):
        assert site.reader.get("/api/search/comics?q=secret").status_code == 502
        site.want(site.reader, 1, status=502)
    site.vine.down = False
    site.want(site.reader, 1)
    assert site.find(site.reader)
    # The one that was answered counts.
    assert site.reader.get("/api/search/comics?q=other").status_code == 429


def test_a_limited_account_sees_a_comic_that_the_manga_catalogue_rated(site):
    """What docs/how-it-works.md says of limits and comics (#344)."""

    manga_id = "rated-comic"
    site.database.upsert_manga(
        {
            "id": manga_id,
            "provider": "catalogue",
            "title": "Bone",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "en",
            "available_languages": ["en"],
        },
        "en",
        "none",
    )
    site.database.update_manga(manga_id, {"category_override": "comic"})
    site.database.save_metadata_source_record(
        manga_id,
        entity_type="work",
        entity_key="",
        source="mangabaka",
        external_id="5",
        match_confidence=1.0,
        match_reason="",
        data={"title": "Bone", "content_rating": "safe"},
        raw={},
    )
    site.limit("safe")
    assert site.reader.get(f"/api/manga/{manga_id}").status_code == 200


def test_an_outage_is_told_without_details(site):
    site.vine.down = True
    answer = site.reader.get("/api/search/comics?q=secret")
    assert (answer.status_code, answer.json()["detail"]) == (
        502,
        "Comic Vine search failed",
    )
    site.want(site.reader, 1, status=502)


def test_without_a_key_there_are_no_comics(site):
    site.vine.api_key = ""
    assert site.reader.get("/api/requests/options").json()["comics"] is False
    assert site.find(site.reader) == {}
    site.want(site.reader, 1, status=404)


# --------------------------------------------------------------- /api/v1


def test_the_versioned_api_requests_a_comic(site):
    key = with_key(site.app, new_key(site.reader, "requests"))
    items = key.get("/api/v1/search/comics?q=secret wars").json()["items"]
    [first] = [item for item in items if item["id"] == "cv:1"]
    assert (first["title"], first["chapter_count"]) == ("Secret Wars (2015)", 18)
    assert (first["in_library"], first["state"]) == (False, None)
    assert first["cover_url"].endswith("/1.jpg")
    made = key.post("/api/v1/requests", json={"title_id": "cv:1"})
    assert made.status_code == 201, made.text
    assert (made.json()["title_id"], made.json()["state"]) == ("cv:1", "pending")
    reading = with_key(site.app, new_key(site.reader, "reading"))
    assert reading.get("/api/v1/search/comics?q=secret").status_code == 403
