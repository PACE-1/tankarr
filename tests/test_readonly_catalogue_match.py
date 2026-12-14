"""Bulk catalogue matching for the groups of a read-only library scan."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.metadata.mangabaka import MangaBakaMetadataSource
from tankarr.readonly_catalogue import (
    MATCH_CANDIDATES,
    MATCH_GROUP_LIMIT,
    CatalogueMatchError,
    match_catalogue,
    match_key,
)
from tests.test_app_e2e import MB_URL, catalogue_payload
from tests.test_importer import (
    make_volume_zip,
    provision_library_identity,
    wait_until_ready,
)
from tests.test_readonly_libraries import make_read_only, make_writable, snapshot


def record(external_id: int, title: str, *alternatives: str, **extra) -> dict:
    payload = catalogue_payload(id=external_id, title=title, **extra)
    if alternatives:
        payload["secondary_titles"] = {
            "en": [{"title": alternative} for alternative in alternatives]
        }
    return MangaBakaMetadataSource._normalize(payload)


def fake_search(results: dict[str, list[dict] | Exception]):
    calls: list[tuple[str, int]] = []

    async def search(query: str, limit: int) -> list[dict]:
        calls.append((query, limit))
        outcome = results.get(query, [])
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return search, calls


def run(groups, search, owners=None, **kwargs):
    return asyncio.run(match_catalogue(groups, search, owners or {}, **kwargs))


def test_match_key_ignores_case_accents_and_punctuation():
    assert match_key("  Pokémon:  Special! ") == match_key("pokemon special")
    assert match_key("Cats & Dogs") == match_key("cats and dogs")
    assert match_key("!!!") == "!!!"


def test_an_exact_title_is_a_confident_match():
    search, calls = fake_search(
        {
            "Example Saga": [
                record(10, "Example Saga: Rebirth"),
                record(11, "example saga"),
            ]
        }
    )
    result = run([{"key": "dir:Example Saga", "title": "Example Saga"}], search)
    [match] = result["matches"]
    assert match["key"] == "dir:Example Saga"
    assert match["status"] == "matched"
    assert match["confident"] == "mb:11"
    # The exact match comes first; the looser one is still offered.
    assert [item["id"] for item in match["candidates"]] == ["mb:11", "mb:10"]
    assert match["candidates"][0]["exact"] is True
    assert match["candidates"][0]["cover_url"] == "https://cdn.test/cover.jpg"
    assert match["candidates"][0]["year"] == 2001
    assert result["summary"] == {
        "matched": 1,
        "choose": 0,
        "not_found": 0,
        "error": 0,
    }
    assert calls == [("Example Saga", 10)]


def test_an_alternative_title_is_a_confident_match():
    search, _calls = fake_search(
        {"Folder Tale": [record(20, "Official Name", "Folder Tale")]}
    )
    [match] = run([{"key": "k", "title": "Folder Tale"}], search)["matches"]
    assert match["confident"] == "mb:20"
    assert match["candidates"][0]["alternate_titles"] == ["Folder Tale"]


def test_two_equal_matches_leave_the_choice_to_the_operator():
    search, _calls = fake_search(
        {
            "Twin Titles": [
                record(30, "Twin Titles", year=1990),
                record(31, "Twin Titles", year=2020),
            ]
        }
    )
    [match] = run([{"key": "k", "title": "Twin Titles"}], search)["matches"]
    assert match["status"] == "choose"
    assert match["confident"] is None
    assert {item["id"] for item in match["candidates"]} == {"mb:30", "mb:31"}


def test_loose_results_are_candidates_and_no_results_is_not_found():
    search, _calls = fake_search(
        {"Loose": [record(40 + index, f"Loose Ends {index}") for index in range(8)]}
    )
    result = run(
        [{"key": "a", "title": "Loose"}, {"key": "b", "title": "Nothing Here"}],
        search,
    )
    loose, nothing = result["matches"]
    assert loose["status"] == "choose"
    assert loose["confident"] is None
    assert len(loose["candidates"]) == MATCH_CANDIDATES
    assert nothing["status"] == "not_found"
    assert nothing["candidates"] == []
    assert result["summary"]["choose"] == 1
    assert result["summary"]["not_found"] == 1


def test_a_catalogue_error_for_one_group_does_not_fail_the_others():
    search, _calls = fake_search(
        {
            "Broken": RuntimeError(
                "503 from https://mb.example/search?api_key=0123456789abcdef"
            ),
            "Fine": [record(50, "Fine")],
        }
    )
    result = run(
        [{"key": "a", "title": "Broken"}, {"key": "b", "title": "Fine"}], search
    )
    broken, fine = result["matches"]
    assert broken["status"] == "error"
    assert "0123456789abcdef" not in broken["error"]
    assert "503" in broken["error"]
    assert fine["confident"] == "mb:50"
    assert result["summary"]["error"] == 1
    assert result["summary"]["matched"] == 1


def test_a_work_already_in_the_library_is_marked():
    search, _calls = fake_search({"Owned": [record(60, "Owned"), record(61, "Own")]})
    [match] = run([{"key": "k", "title": "Owned"}], search, owners={"60": "series-60"})[
        "matches"
    ]
    owned, other = match["candidates"]
    assert owned["in_library"] is True
    assert owned["library_manga_id"] == "series-60"
    assert other["in_library"] is False
    assert other["library_manga_id"] is None
    # Still the one exact match: the operator maps the group to that series.
    assert match["confident"] == "mb:60"


def test_groups_with_the_same_name_share_one_search_and_concurrency_is_bounded():
    running = 0
    peak = 0

    async def search(query: str, limit: int) -> list[dict]:
        nonlocal running, peak
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0.01)
        running -= 1
        return [record(70, query)]

    groups = [{"key": f"k{index}", "title": f"Series {index}"} for index in range(12)]
    groups.append({"key": "dup", "title": "series 0"})
    result = run(groups, search, concurrency=3)
    assert peak <= 3
    assert result["summary"]["matched"] == 13
    assert result["matches"][-1]["key"] == "dup"


def test_the_request_size_is_limited():
    search, calls = fake_search({})
    groups = [
        {"key": f"k{index}", "title": f"T{index}"}
        for index in range(MATCH_GROUP_LIMIT + 1)
    ]
    with pytest.raises(CatalogueMatchError):
        run(groups, search)
    assert calls == []


@respx.mock
def test_endpoint_matches_scan_groups_without_touching_the_root(tmp_path: Path):
    respx.get(f"{MB_URL}/series/search").mock(
        return_value=Response(
            200, json={"data": [catalogue_payload(title="Shelf Copy")]}
        )
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        mangabaka_api_url=MB_URL,
        metadata_enabled=False,
        monitor_enabled=False,
    )
    provision_library_identity(settings)
    collection = tmp_path / "collection"
    make_volume_zip(collection / "Shelf Copy" / "Shelf Copy v01.cbz")
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(settings)) as client:
            wait_until_ready(client)
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            [group] = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()[
                "groups"
            ]
            assert group["mapping"] == "new"
            url = f"/api/readonly-libraries/{root['id']}/catalogue-matches"
            response = client.post(
                url,
                json={"groups": [{"key": group["key"], "title": group["title"]}]},
            )
            assert response.status_code == 200, response.text
            [match] = response.json()["matches"]
            assert match["key"] == group["key"]
            assert match["confident"] == "mb:377"
            assert match["candidates"][0]["in_library"] is False
            # Nothing was adopted or added.
            assert client.app.state.database.list_manga() == []

            too_many = client.post(
                url,
                json={
                    "groups": [
                        {"key": f"k{index}", "title": "Shelf Copy"}
                        for index in range(MATCH_GROUP_LIMIT + 1)
                    ]
                },
            )
            assert too_many.status_code == 422
            missing = client.post(
                "/api/readonly-libraries/unknown/catalogue-matches",
                json={"groups": [{"key": "k", "title": "Shelf Copy"}]},
            )
            assert missing.status_code == 404
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before
