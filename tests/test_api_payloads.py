"""Real API replies that the frontend checks its types against.

``frontend/src/apiPayloads.json`` holds one reply per endpoint;
``frontend/src/apiPayloads.test.ts`` assigns them to the types in ``types.ts``.
This test fails when a reply gains, loses or retypes a field. Update the file
with ``UPDATE_API_PAYLOADS=1 pytest tests/test_api_payloads.py``, then run
``npx tsc -b`` in ``frontend``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import Database
from tests.test_importer import provision_library_identity
from tests.test_torrents import release

FIXTURE = Path(__file__).parents[1] / "frontend" / "src" / "apiPayloads.json"


def _seed(settings: Settings) -> None:
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga(
        {
            "id": "example",
            "provider": "suwayomi",
            "title": "Example",
            "description": "",
            "cover_url": None,
            "authors": ["Author"],
            "original_language": "ja",
            "status": "ongoing",
            "available_languages": ["en"],
            "source_url": "https://example.test/series",
        },
        "en",
        "all",
    )
    database.upsert_chapters(
        "example",
        [
            {
                "id": f"example-{number or 'book'}",
                "volume": volume,
                "chapter": number,
                "title": "",
                "language": "en",
                "provider": "suwayomi",
                "source_name": "Example source",
                "groups": [],
                "publish_at": "2026-01-01T00:00:00+00:00",
                "source_url": f"https://example.test/{number}",
            }
            for volume, number in (("1", None), (None, "2"), (None, "3"), (None, "4"))
        ],
    )
    for chapter_id in ("example-book", "example-2"):
        path = settings.library_dir / "Example" / f"{chapter_id}.cbz"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"fixture")
        database.mark_chapter_downloaded(chapter_id, path)
    database.record_page_quality(
        "example", "example-2", verdict="degraded", assessment={"reason": "too short"}
    )
    with database.connect() as connection:
        connection.execute(
            "INSERT INTO download_job (manga_id, chapter_id, requested_language, "
            "status, created_at, updated_at) VALUES "
            "('example', 'example-3', 'en', 'failed', '2026-01-01', '2026-01-01')"
        )
    item = {**release(), "provider": "prowlarr", "indexer": "Example"}
    download = database.create_torrent_download("example", item)
    database.update_torrent_download(download["id"], status="failed")
    database.block_failed_release(download, "failed")


def _shape(value: Any) -> Any:
    """Field names and value types, without the values."""

    if isinstance(value, dict):
        return {key: _shape(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        shapes = {json.dumps(_shape(item), sort_keys=True) for item in value}
        return [json.loads(shape) for shape in sorted(shapes)]
    return "number" if type(value) in (int, float) else type(value).__name__


def test_recorded_payloads_match_the_api(tmp_path: Path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        auth_method="forms",
        auth_username="fixture-user",
        auth_password="fixture-password",
        monitor_enabled=False,
        metadata_enabled=False,
    )
    provision_library_identity(settings)
    _seed(settings)
    client = TestClient(create_app(settings))
    login = client.post(
        "/api/auth/login",
        json={"username": "fixture-user", "password": "fixture-password"},
    )
    payloads = {"login": login.json()}
    for name, path in {
        "authStatus": "/api/auth/status",
        "library": "/api/manga",
        "series": "/api/manga/example?compact=true",
        "units": "/api/manga/example/units",
        "chapterFiles": "/api/manga/example/chapters",
        "deletePreview": "/api/manga/example/delete-preview",
        "jobs": "/api/jobs",
        "torrents": "/api/torrents",
        "history": "/api/history",
        "releaseBlocklist": "/api/release-blocklist",
        "wanted": "/api/wanted?compact=true",
        "monitorStatus": "/api/monitor/status",
    }.items():
        response = client.get(path)
        assert response.status_code == 200, (path, response.text)
        payloads[name] = response.json()
        assert payloads[name], f"{path} is empty, so its type is not checked"

    password = "fixture-password"
    added = client.post(
        "/api/users", json={"username": "fixture-requester", "password": password}
    )
    assert added.status_code == 201, added.text
    payloads["users"] = client.get("/api/users").json()
    requester = (added.json()["username"], password)
    client.cookies.clear()
    payloads["requesterLibrary"] = client.get("/api/manga", auth=requester).json()
    assert payloads["requesterLibrary"]

    if os.environ.get("UPDATE_API_PAYLOADS"):
        text = json.dumps(payloads, indent=1, ensure_ascii=False)
        FIXTURE.write_text(text.replace(str(tmp_path), "/path/to") + "\n", "utf-8")
    assert _shape(json.loads(FIXTURE.read_text("utf-8"))) == _shape(payloads)
