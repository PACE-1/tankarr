from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings, normalize_anilist_statuses
from tankarr.database import Database
from tankarr.import_lists import (
    ADDED,
    ERROR,
    IN_LIBRARY,
    SKIPPED,
    AniListImportList,
    ImportListError,
    ImportListSkip,
    parse_list_collection,
    select_catalogue_id,
)
from tankarr.settings_store import coerce_setting
from tests.test_app_e2e import catalogue_payload, wait_ready
from tests.test_deletion import manga, provision_library_identity

ANILIST = "https://anilist.test"
MANGABAKA = "https://mangabaka.test/v1"


def list_payload(*media: tuple[int, str], has_next: bool = False) -> dict:
    return {
        "data": {
            "MediaListCollection": {
                "hasNextChunk": has_next,
                "lists": [
                    {
                        "entries": [
                            {"media": {"id": mid, "title": {"romaji": title}}}
                            for mid, title in media
                        ]
                    }
                ],
            }
        }
    }


def series(sid: int, *, state: str = "active", merged_with=None) -> dict:
    return {"id": sid, "state": state, "merged_with": merged_with, "title": "x"}


class FakeServices:
    """AniList and MangaBaka behind one httpx.MockTransport."""

    def __init__(self, entries, mapping, *, list_status: int = 200, list_body=None):
        self.entries = entries
        self.mapping = mapping  # anilist id -> list of series, or an int status
        self.list_status = list_status
        self.list_body = list_body
        self.list_requests: list[dict] = []
        self.lookups: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "anilist.test":
            body = json.loads(request.content)
            self.list_requests.append(body)
            payload = self.list_body or list_payload(*self.entries)
            return httpx.Response(self.list_status, json=payload)
        anilist_id = int(request.url.path.rsplit("/", 1)[1])
        assert request.url.path == f"/v1/source/anilist/{anilist_id}"
        self.lookups.append(anilist_id)
        answer = self.mapping.get(anilist_id, [])
        if isinstance(answer, int):
            return httpx.Response(answer, json={"status": answer})
        return httpx.Response(
            200,
            json={"status": 200, "data": {"source_response": None, "series": answer}},
        )


def make_settings(tmp_path: Path, **changes) -> Settings:
    values = {
        "_env_file": None,
        "data_dir": tmp_path / "data",
        "library_dir": tmp_path / "library",
        "anilist_api_url": ANILIST,
        "mangabaka_api_url": MANGABAKA,
        "import_list_anilist_username": "reader",
    }
    values.update(changes)
    return Settings(**values)


def make_list(tmp_path: Path, services: FakeServices, **changes):
    settings = make_settings(tmp_path, **changes)
    database = Database(settings.database_path)
    database.initialize()
    added: list[str] = []

    async def add_work(catalogue_id: str) -> str:
        added.append(catalogue_id)
        if catalogue_id == "900":
            raise ImportListSkip("finished work")
        return f"series-{catalogue_id}"

    import_list = AniListImportList(
        settings,
        database,
        add_work=add_work,
        transport=httpx.MockTransport(services),
        lookup_interval_seconds=0,
    )
    return import_list, database, added


# -- parsing and validation ---------------------------------------------------


def test_the_list_collection_is_flattened_and_bad_entries_dropped():
    payload = list_payload((1, "One"), (2, "Two"), has_next=True)
    payload["data"]["MediaListCollection"]["lists"].append(
        {"entries": [{"media": {"id": None}}, {"media": {"id": 3, "title": {}}}]}
    )
    payload["data"]["MediaListCollection"]["lists"][0]["entries"][0]["media"]["title"][
        "english"
    ] = "One (EN)"
    entries, has_next = parse_list_collection(payload)
    assert entries == [
        {"anilist_id": 1, "title": "One (EN)"},
        {"anilist_id": 2, "title": "Two"},
        {"anilist_id": 3, "title": ""},
    ]
    assert has_next is True
    assert parse_list_collection({"data": {"MediaListCollection": None}}) == ([], False)


def test_statuses_are_validated_and_normalized():
    assert (
        normalize_anilist_statuses(" current, planning,CURRENT ") == "CURRENT,PLANNING"
    )
    assert Settings(_env_file=None).import_list_anilist_statuses == "CURRENT,PLANNING"
    with pytest.raises(ValueError, match="Unknown AniList list status"):
        normalize_anilist_statuses("CURRENT,READING")
    with pytest.raises(ValueError):
        normalize_anilist_statuses(" , ")
    assert coerce_setting("import_list_anilist_statuses", "paused") == "PAUSED"
    with pytest.raises(ValueError):
        coerce_setting("import_list_anilist_statuses", "WATCHING")
    assert coerce_setting("import_list_monitor_mode", "Existing") == "existing"
    with pytest.raises(ValueError):
        coerce_setting("import_list_monitor_mode", "everything")
    with pytest.raises(ValueError):
        coerce_setting("import_list_anilist_username", "two words")
    with pytest.raises(ValueError):
        coerce_setting("import_list_interval_hours", "169")


def test_the_import_list_is_off_by_default():
    settings = Settings(_env_file=None)
    assert settings.import_list_anilist_username == ""
    assert settings.import_list_monitor_mode == "future"
    assert settings.import_list_interval_hours == 12


@pytest.mark.parametrize(
    ("candidates", "expected"),
    [
        ([series(1677)], "1677"),
        ([], None),
        ([series(5, state="deleted")], None),
        ([series(1677), series(1678)], None),
        ([series(40, state="merged", merged_with=1677)], "1677"),
        ([series(40, state="merged", merged_with=1677), series(1677)], "1677"),
    ],
)
def test_mangabaka_mapping_needs_exactly_one_work(candidates, expected):
    catalogue_id, reason = select_catalogue_id({"data": {"series": candidates}})
    assert catalogue_id == expected
    assert bool(reason) is (expected is None)
    if len(candidates) == 2 and expected is None:
        assert "mb:1677" in reason and "mb:1678" in reason


# -- sync -----------------------------------------------------------------------


async def test_sync_is_a_no_op_while_no_user_name_is_set(tmp_path):
    services = FakeServices([(1, "One")], {1: [series(10)]})
    import_list, _, added = make_list(
        tmp_path, services, import_list_anilist_username=""
    )
    summary = await import_list.sync()
    assert summary["enabled"] is False
    assert summary["fetched"] == 0
    assert services.list_requests == [] and services.lookups == [] and added == []


async def test_sync_adds_skips_and_remembers_every_entry(tmp_path):
    services = FakeServices(
        [
            (105778, "Chainsaw Man"),
            (2, "Owned"),
            (3, "Unknown"),
            (4, "Ambiguous"),
            (5, "Merged"),
            (6, "Finished"),
            (7, "Flaky"),
            (105778, "Chainsaw Man"),  # also on a custom list
        ],
        {
            105778: [series(1677)],
            2: [series(20)],
            3: 404,
            4: [series(40), series(41)],
            5: [series(50, state="merged", merged_with=51)],
            6: [series(900)],
            7: 503,
        },
    )
    import_list, database, added = make_list(tmp_path, services)
    database.upsert_manga(
        {**manga("owned"), "provider": "catalogue", "source_id": "20"}, "en", "all"
    )
    assert database.catalogue_identity_owners().get("20") == "owned"

    summary = await import_list.sync()

    assert services.list_requests[0]["variables"] == {
        "u": "reader",
        "s": ["CURRENT", "PLANNING"],
        "chunk": 1,
    }
    assert (
        "MediaListCollection(userName: $u, type: MANGA"
        in (services.list_requests[0]["query"])
    )
    assert summary["fetched"] == 7
    assert summary["added"] == 2
    assert added == ["1677", "51", "900"]
    assert summary["already_in_library"] == 1
    skipped = {item["anilist_id"]: item["reason"] for item in summary["skipped"]}
    assert set(skipped) == {3, 4, 6}
    assert "does not know" in skipped[3]
    assert "several" in skipped[4]
    assert skipped[6] == "finished work"
    assert [item["anilist_id"] for item in summary["errors"]] == [7]
    items = {item["external_id"]: item for item in import_list.items()}
    assert items["105778"]["status"] == ADDED
    assert items["105778"]["manga_id"] == "series-1677"
    assert items["105778"]["catalogue_id"] == "1677"
    assert items["2"]["status"] == IN_LIBRARY and items["2"]["manga_id"] == "owned"
    assert items["4"]["status"] == SKIPPED
    assert items["7"]["status"] == ERROR
    assert import_list.last_result["errors"] == 1


async def test_a_removed_series_is_not_added_again_and_errors_are_retried(tmp_path):
    services = FakeServices([(1, "Kept"), (2, "Flaky")], {1: [series(10)], 2: 503})
    import_list, _, added = make_list(tmp_path, services)
    first = await import_list.sync()
    assert first["added"] == 1 and len(first["errors"]) == 1
    assert added == ["10"]

    # "series-10" never reached the library here, exactly as if the operator
    # had deleted it since: it stays out. The failed entry is tried again.
    services.mapping[2] = [series(20)]
    second = await import_list.sync()
    assert added == ["10", "20"]
    assert second["added"] == 1
    assert second["previously_processed"] == 1
    assert services.lookups == [1, 2, 2]

    third = await import_list.sync()
    assert third["added"] == 0 and third["previously_processed"] == 2
    assert added == ["10", "20"]


@pytest.mark.parametrize(
    ("status", "body", "match"),
    [
        (404, {"errors": [{"message": "User not found", "status": 404}]}, "not found"),
        (403, {"errors": [{"message": "Private User", "status": 403}]}, "private"),
        (500, {"errors": [{"message": "Internal error"}]}, "500"),
    ],
)
async def test_an_unreadable_list_is_a_clear_error(tmp_path, status, body, match):
    services = FakeServices([], {}, list_status=status, list_body=body)
    import_list, _, added = make_list(tmp_path, services)
    with pytest.raises(ImportListError, match=match):
        await import_list.sync()
    assert import_list.last_error and match in import_list.last_error
    assert added == [] and services.lookups == []


# -- API ------------------------------------------------------------------------


def test_the_sync_endpoint_adds_through_add_new_and_lists_items(tmp_path, monkeypatch):
    settings = make_settings(
        tmp_path,
        frontend_dir=tmp_path / "no-frontend",
        auth_required=False,
        metadata_enabled=False,
        monitor_enabled=False,
        update_check_enabled=False,
        import_list_anilist_username="",
    )
    provision_library_identity(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        wait_ready(client)
        # Off by default: nothing to sync.
        assert client.get("/api/import-lists/anilist").json()["enabled"] is False
        disabled = client.post("/api/import-lists/anilist/sync")
        assert disabled.status_code == 409

        services = FakeServices(
            [(105778, "Chainsaw Man"), (3, "Unknown")],
            {105778: [series(377)], 3: []},
        )
        import_list = app.state.import_list
        import_list.transport = httpx.MockTransport(services)
        import_list.lookup_interval_seconds = 0
        source = next(
            item for item in app.state.metadata.sources if item.name == "mangabaka"
        )

        async def get_series(external_id: str) -> dict:
            assert external_id == "377"
            return source._normalize(catalogue_payload())

        monkeypatch.setattr(source, "get_series", get_series)
        settings.import_list_anilist_username = "reader"

        response = client.post("/api/import-lists/anilist/sync")
        assert response.status_code == 200, response.text
        summary = response.json()
        assert summary["fetched"] == 2
        assert summary["added"] == 1
        assert summary["already_in_library"] == 0
        assert summary["skipped"] == [
            {
                "anilist_id": 3,
                "title": "Unknown",
                "reason": "MangaBaka has no active series for this AniList id",
            }
        ]
        assert summary["errors"] == []

        manga_id = app.state.database.catalogue_identity_owners()["377"]
        series_row = app.state.database.get_manga(manga_id)
        assert series_row["title"] == "Tankarr Test"
        assert series_row["monitor_mode"] == "future"
        assert series_row["preferred_language"] == settings.default_language

        listing = client.get("/api/import-lists/anilist").json()
        assert listing["enabled"] is True
        assert listing["last_result"]["added"] == 1
        by_id = {item["external_id"]: item for item in listing["items"]}
        assert by_id["105778"]["manga_id"] == manga_id
        assert by_id["3"]["status"] == SKIPPED

        # Running again finds nothing new and adds nothing twice.
        again = client.post("/api/import-lists/anilist/sync").json()
        assert again["added"] == 0 and again["previously_processed"] == 2
