from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.metadata.comicvine import ComicVineMetadataSource, normalize_volume


def volume(identifier, name, issues, year="2015"):
    return {
        "id": identifier,
        "name": name,
        "count_of_issues": issues,
        "start_year": year,
        "publisher": {"name": "Marvel"},
        "deck": None,
        "description": "<p>Worlds collide.</p>",
        "image": {"original_url": f"https://comicvine.gamespot.com/a/{identifier}.jpg"},
    }


def make_app(tmp_path: Path, **extra):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        **{"metadata_enabled": False, "komga_link_enabled": False, **extra},
    )
    for directory in (settings.data_dir, settings.library_dir):
        directory.mkdir(parents=True, exist_ok=True)
        (directory / ".tankarr-library-id").write_text("0123456789abcdef" * 2 + "\n")
    return create_app(settings)


def test_runs_carry_cover_and_description_and_the_exact_name_leads(
    tmp_path: Path, monkeypatch
):
    async def search(self, query, limit=10):
        return [
            normalize_volume(volume(1, "Secret Wars 2099", 5)),
            normalize_volume(volume(2, "Secret Wars", 9)),
            normalize_volume(volume(3, "Secret Wars", 0)),
        ]

    monkeypatch.setattr(ComicVineMetadataSource, "search_series", search)
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:
        runs = client.get("/api/search/comics?q=secret wars").json()["results"]
    assert [run["id"] for run in runs] == ["2", "1"]
    assert runs[0]["title"] == "Secret Wars (2015)"
    assert runs[0]["description"] == "Worlds collide."
    assert runs[0]["cover_url"].endswith("/2.jpg")


def test_without_a_key_no_comics_are_offered(tmp_path: Path):
    with TestClient(make_app(tmp_path)) as client:
        assert client.get("/api/search/comics?q=secret wars").json()["results"] == []


def test_runs_that_share_a_name_get_their_own_title():
    marvel = normalize_volume(volume(1, "Secret Wars", 9))
    panini = volume(2, "Secret Wars", 9)
    panini["publisher"] = {"name": "Panini"}
    assert marvel["title"] == "Secret Wars (2015)"
    assert normalize_volume(panini)["title"] == "Secret Wars (2015, Panini)"


@pytest.mark.parametrize(
    ("publisher", "english"),
    [
        ("Marvel", True),
        ("Boom! Studios", True),
        ("Valiant", True),
        ("Valiant Entertainment", True),
        ("Rebellion", True),
        ("Titan Comics", True),
        ("Archie Comics", True),
        ("Oni Press", True),
        ("Panini Comics", False),
        ("Marvel Italia", False),
        ("Dark Horse Deutschland", False),
        ("Comics", False),
        (None, False),
    ],
)
def test_only_known_publishers_make_a_run_english(publisher, english):
    run = volume(1, "Harbinger", 9)
    run["publisher"] = {"name": publisher}
    record = normalize_volume(run)
    assert record["original_language"] == ("en" if english else None)
    named = english or publisher is None
    assert record["title"] == (
        "Harbinger (2015)" if named else f"Harbinger (2015, {publisher})"
    )


@pytest.mark.parametrize("publisher", ["Valiant", "Panini"])
def test_a_run_is_stored_with_the_original_language_that_is_known(
    tmp_path: Path, monkeypatch, publisher
):
    found = volume(1, "Harbinger", 9)
    found["publisher"] = {"name": publisher}
    search_returns(monkeypatch, found)
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:
        (run,) = client.get("/api/search/comics?q=harbinger").json()["results"]
        added = client.post(
            "/api/manga/manual",
            json={
                "title": run["title"],
                "work_type": "Comic",
                "original_language": run["original_language"],
                "expected_unit": "issues",
                "expected_book_count": 9,
            },
        )
        assert added.status_code == 201, added.text
        known = "en" if publisher == "Valiant" else None
        assert added.json()["original_language"] == known


def test_a_run_not_numbered_from_one_is_marked():
    run = volume(1, "Old Run", 2)
    run["first_issue"] = {"issue_number": "500"}
    run["last_issue"] = {"issue_number": "501"}
    assert not normalize_volume(run)["numbered_from_one"]
    run["first_issue"] = {"issue_number": "1"}
    run["last_issue"] = {"issue_number": "2"}
    assert normalize_volume(run)["numbered_from_one"]


@pytest.mark.asyncio
async def test_a_failed_request_does_not_carry_the_key(tmp_path: Path):
    source = ComicVineMetadataSource(Settings(comicvine_api_key="topsecret"))
    request = httpx.Request("GET", "https://example.test/?api_key=topsecret")
    source.api.request = AsyncMock(
        side_effect=httpx.HTTPStatusError(
            str(request.url), request=request, response=httpx.Response(401)
        )
    )
    with pytest.raises(RuntimeError) as failed:
        await source.get_series("1")
    assert "topsecret" not in str(failed.value)
    await source.aclose()


def search_returns(monkeypatch, *volumes):
    async def search(self, query, limit=10):
        return [normalize_volume(item) for item in volumes]

    monkeypatch.setattr(ComicVineMetadataSource, "search_series", search)


def add_run(client, run):
    added = client.post(
        "/api/manga/manual",
        json={
            "title": run["title"],
            "work_type": "Comic",
            "original_language": "en",
            "expected_unit": "issues",
            "expected_book_count": run["issue_count"],
            "monitor_mode": "none",
        },
    )
    assert added.status_code in (200, 201), added.text
    return added.json()["id"]


def test_a_year_in_the_search_leads_to_the_run_of_that_year(
    tmp_path: Path, monkeypatch
):
    search_returns(
        monkeypatch,
        volume(1, "Secret Wars Too", 5, "2015"),
        volume(2, "Secret Wars", 12, "1984"),
        volume(3, "Secret Wars", 9, "2015"),
        volume(4, "Secret Wars 2099", 5, "2015"),
    )
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:

        def order(query):
            runs = client.get("/api/search/comics", params={"q": query}).json()
            return [run["id"] for run in runs["results"]]

        assert order("Secret Wars 2015")[:2] == ["3", "2"]
        assert order("secret wars (1984)")[:2] == ["2", "3"]
        # A number that is part of the name is not a year to look for.
        assert order("Secret Wars 2099")[0] == "4"


def test_a_run_dated_a_year_beside_the_search_says_so(tmp_path: Path, monkeypatch):
    foreign = volume(4, "Venom", 30, "2016")
    foreign["publisher"] = {"name": "Panini"}
    search_returns(
        monkeypatch,
        # On sale from November 2016; Comic Vine calls it the run of 2017.
        volume(1, "Venom", 22, "2017"),
        volume(2, "Venom", 35, "2018"),
        volume(3, "Venom Inc", 5, "2017"),
        foreign,
    )
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:

        def beside(query):
            runs = client.get("/api/search/comics", params={"q": query}).json()
            return {
                run["id"]: run["asked_year"]
                for run in runs["results"]
                if run["asked_year"]
            }

        assert beside("Venom 2016") == {"1": 2016}
        assert beside("Venom (2019)") == {"2": 2019}
        # The run that was asked for is there, or no year was asked.
        assert beside("Venom 2017") == {}
        assert beside("Venom 2014") == {}
        assert beside("Venom") == {}


def test_another_run_of_the_same_name_and_year_can_be_added(
    tmp_path: Path, monkeypatch
):
    search_returns(
        monkeypatch,
        volume(1, "King in Black", 5, "2021"),
        volume(2, "King in Black", 1, "2021"),
        volume(3, "King in Black", 1, "2021"),
    )
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:

        def runs():
            found = client.get("/api/search/comics?q=king in black").json()["results"]
            return {run["id"]: run for run in found}

        first = add_run(client, runs()["1"])
        # Without a pin the title is all there is to go by.
        assert runs()["2"]["library_manga_id"] == first
        client.app.state.database.replace_manual_metadata_correlations(
            first, {"comicvine": {"external_id": "1", "url": ""}}
        )
        book = runs()["2"]
        assert runs()["1"]["library_manga_id"] == first
        assert book["library_manga_id"] is None
        assert book["shares_title"] is True
        assert book["title"] == "King in Black (1 issue) (2021)"
        second = add_run(client, book)
        assert second != first
        client.app.state.database.replace_manual_metadata_correlations(
            second, {"comicvine": {"external_id": "2", "url": ""}}
        )
        assert runs()["2"]["library_manga_id"] == second
        assert runs()["3"]["title"] == "King in Black (Comic Vine 3) (2021)"


def test_runs_that_call_themselves_adult_are_marked(tmp_path: Path, monkeypatch):
    original = volume(1, "Sunset Story", 5)
    original["description"] = "<p>An erotic romance.</p>"
    translation = volume(2, "Sunset Story", 5)
    translation["description"] = "<p>Czech publication.</p>"
    press = volume(3, "Quiet Title", 2)
    press["publisher"] = {"name": "Eros Comix"}
    neurotic = volume(4, "Everyday Tale", 2)
    neurotic["description"] = "<p>A neurotic hero. For mature readers.</p>"
    search_returns(monkeypatch, original, translation, press, neurotic)
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:
        runs = client.get("/api/search/comics?q=story").json()["results"]
    assert {run["id"]: run["content_rating"] for run in runs} == {
        "1": "erotica",
        "2": "erotica",
        "3": "erotica",
        "4": None,
    }


def test_a_description_keeps_headings_lists_and_cells_apart():
    run = volume(1, "Secret Wars", 9)
    run["description"] = (
        "<p>Worlds <b>col</b>lide.</p><h2>Collected Editions</h2>"
        "<ul><li>One</li><li>Two</li></ul>"
        "<table><tr><th>Issue</th><th>Date</th></tr><tr><td>1</td><td>May</td></tr></table>"
    )
    assert normalize_volume(run)["description"] == (
        "Worlds collide.\nCollected Editions\nOne\nTwo\nIssue Date\n1 May"
    )


def test_the_run_of_a_common_name_is_found_among_its_namesakes(
    tmp_path: Path, monkeypatch
):
    asked = []
    book = volume(4, "Batman", 13, "2017")
    book["first_issue"] = {"issue_number": "1", "name": "Vol. 1: I Am Gotham"}
    book["last_issue"] = {"issue_number": "13", "name": "Vol. 13"}
    translation = volume(5, "Batman", 200, "2016")
    translation["publisher"] = {"name": "Panini"}
    spider_man = volume(6, "The Amazing Spider-Man", 28, "2014")
    ronin = volume(7, "TMNT: The Last Ronin", 5, "2020")
    ronin["aliases"] = "Teenage Mutant Ninja Turtles: The Last Ronin"
    runs = [
        volume(1, "Batman Beyond", 50, "2016"),
        translation,
        book,
        volume(2, "Batman", 716, "1940"),
        volume(3, "Batman", 163, "2016"),
        volume(8, "Amazing Spider-Man Family", 8, "2014"),
        spider_man,
        volume(9, "The Last Ronin Sketches", 1, "2020"),
        ronin,
    ]

    async def search(self, query, limit=10, *, page=1):
        asked.append((query, limit, page))
        return [normalize_volume(item) for item in runs]

    monkeypatch.setattr(ComicVineMetadataSource, "search_series", search)
    with TestClient(make_app(tmp_path, comicvine_api_key="key")) as client:

        def order(query):
            asked.clear()
            found = client.get("/api/search/comics", params={"q": query}).json()
            return [run["id"] for run in found["results"]]

        # The year is no word of the name, and the books trail the issues.
        for query in ("Batman 2016", "Batman (2016)"):
            assert order(query)[:4] == ["3", "5", "2", "4"]
            assert asked == [("Batman", 100, 1)]
        assert order("Batman")[:3] == ["2", "3", "4"]
        assert order("Amazing Spider-Man 2014")[0] == "6"
        assert order("Teenage Mutant Ninja Turtles The Last Ronin")[0] == "7"
        # The first issue can be on sale the year before its cover date.
        assert order("Batman 2015")[0] == "3"
        # No run of that year in the first answer: it can be further down, or
        # the year is part of the name.
        order("Batman 1999")
        assert asked == [("Batman", 100, 1), ("Batman 1999", 100, 1)]
        order("Spider-Man 2099")
        assert asked == [("Spider-Man 2099", 100, 1)]


def listed(numbers):
    return [
        {"id": index, "issue_number": number, "cover_date": "2016-07-01"}
        for index, number in enumerate(numbers, 1)
    ]


@pytest.mark.parametrize(
    ("numbers", "wanted"),
    [
        (range(9), range(9)),
        (range(789, 802), range(789, 802)),
        # The half and the lettered issue are part of the count, not numbers
        # to look for, and #4 was never printed.
        (["1", "1.MU", "2", "½", "3", "5"], [1, 2, 3, 5]),
        # A listing that is cut short proves nothing: the count is all there is.
        (["0", "1"], range(1, 10)),
    ],
    ids=["zero", "legacy", "gaps", "incomplete"],
)
def test_the_issues_of_a_run_are_those_the_catalogue_lists(
    tmp_path: Path, monkeypatch, numbers, wanted
):
    numbers = [str(number) for number in numbers]
    run = volume(7, "Civil War II", 9 if len(numbers) == 2 else len(numbers), "2016")

    async def get(self, path, **_params):
        if path == "issues":
            issues = listed(numbers)
            return {"results": issues, "number_of_total_results": len(issues)}
        return {"results": [run] if path == "search" else run}

    monkeypatch.setattr(ComicVineMetadataSource, "_get", get)
    app = make_app(tmp_path, comicvine_api_key="key", metadata_enabled=True)
    with respx.mock(assert_all_called=False) as router, TestClient(app) as client:
        router.route().mock(return_value=httpx.Response(404))
        added = add_run(
            client, client.get("/api/search/comics?q=civil").json()["results"][0]
        )

        def missing():
            entries = client.get("/api/wanted?fresh=true").json()
            return [int(row["chapter"]) for item in entries for row in item["chapters"]]

        client.patch(f"/api/manga/{added}", json={"monitor_mode": "all"})
        assert missing() == list(range(1, run["count_of_issues"] + 1))
        pinned = client.put(
            f"/api/manga/{added}/metadata/correlations",
            json={"correlations": {"comicvine": "7"}},
        )
        assert pinned.status_code == 200, pinned.text
        assert missing() == list(wanted)
        series = client.get(f"/api/manga/{added}").json()
        index = series["chapter_index"]
        assert index["expected_count"] == len(wanted)
        assert index["unresolved_expected_count"] == 0
        # Another refresh keeps the list.
        client.post(f"/api/manga/{added}/metadata/refresh")
        assert missing() == list(wanted)
