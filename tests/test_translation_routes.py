from __future__ import annotations

import io
import zipfile
from unittest.mock import AsyncMock, Mock

from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

from tankarr.models import UpdateMangaRequest
from tankarr.translation_routes import register_translation_routes
from tests.test_translation import translation as translation


def client_for(manager):
    app = FastAPI()
    register_translation_routes(
        app, manager, Mock(search_wanted_series=AsyncMock(return_value={}))
    )
    return TestClient(app)


def source_cbz():
    image = io.BytesIO()
    Image.new("RGB", (600, 900), "white").save(image, format="PNG")
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        archive.writestr("0001.png", image.getvalue())
    return result.getvalue()


def test_book_upload_stages_and_never_publishes_source(translation):
    manager, database, _service, _source = translation
    client = client_for(manager)
    response = client.post(
        "/api/manga/manga-1/translations/upload?source_language=ja&volume=2",
        content=source_cbz(),
    )
    assert response.status_code == 200, response.text
    job = response.json()
    assert job["slot_key"] == "volume:2"
    assert (manager.directory(job) / "source.cbz").exists()
    assert all(not item["downloaded"] for item in database.list_all_chapters("manga-1"))
    duplicate = client.post(
        "/api/manga/manga-1/translations/upload?source_language=ja&volume=2",
        content=source_cbz(),
    )
    assert duplicate.status_code == 409
    assert (
        client.post(f"/api/translations/{job['id']}/cancel").json()["status"]
        == "cancelled"
    )
    assert client.post(f"/api/translations/{job['id']}/retry").json()["attempts"] == 1


def test_upload_rejects_disabled_same_language_and_missing_number(translation):
    manager, database, _service, _source = translation
    client = client_for(manager)
    for query in ("source_language=en&volume=1", "source_language=ja"):
        assert (
            client.post(
                "/api/manga/manga-1/translations/upload?" + query, content=source_cbz()
            ).status_code
            == 400
        )
    manager.settings.translation_enabled = False
    assert (
        client.post(
            "/api/manga/manga-1/translations/upload?source_language=ja&volume=1",
            content=source_cbz(),
        ).status_code
        == 400
    )
    assert manager.store.list() == []


def test_global_setting_controls_series_search_and_legacy_flags_are_ignored(
    translation,
):
    manager, database, _service, _source = translation
    client = client_for(manager)
    stored = database.get_manga("manga-1")
    assert "translation_enabled" not in stored
    assert "translation_source_languages" not in stored
    assert client.post("/api/manga/manga-1/translations/search").status_code == 200
    database.update_manga(
        "manga-1",
        {"translation_enabled": True, "translation_source_languages": "fr"},
    )
    ignored = database.get_manga("manga-1")
    assert "translation_enabled" not in ignored
    assert "translation_source_languages" not in ignored
    manager.settings.translation_enabled = False
    response = client.post("/api/manga/manga-1/translations/search")
    assert response.status_code == 400
    assert response.json()["detail"] == "Enable translation fallback in Settings first"


def test_series_api_no_longer_offers_translation_settings():
    request = UpdateMangaRequest(
        translation_enabled=True, translation_source_languages="fr"
    )
    assert request.model_dump(exclude_none=True) == {}
    assert "translation_enabled" not in request.model_json_schema()["properties"]
    assert (
        "translation_source_languages" not in request.model_json_schema()["properties"]
    )


def test_queue_read_does_not_expose_provider_keys(translation):
    manager, _database, _service, source = translation
    manager.store.create("manga-1", source, "en")
    response = client_for(manager).get("/api/translations")
    assert response.status_code == 200
    assert "ai-test-secret" not in response.text
    assert "processor-secret" not in response.text


UPLOAD = "/api/manga/manga-1/translations/upload?source_language=ja&volume=2"


def test_a_job_cancelled_by_an_edition_change_can_be_uploaded_again(translation):
    manager, database, _service, _source = translation
    client = client_for(manager)
    job = client.post(UPLOAD, content=source_cbz()).json()
    database.update_manga("manga-1", {"edition_book_count": 12})
    assert manager._current(manager.store.get(job["id"])) is None
    assert manager.store.get(job["id"])["status"] == "cancelled"
    # The staged archive may be another book now: a blind retry is refused.
    refused = client.post(f"/api/translations/{job['id']}/retry")
    assert refused.status_code == 409 and "Upload" in refused.json()["detail"]
    again = client.post(UPLOAD, content=source_cbz())
    assert again.status_code == 200, again.text
    assert again.json()["id"] == job["id"] and again.json()["attempts"] == 1
    assert manager._current(again.json()) is not None
    # While it is queued the slot is taken, as before.
    assert client.post(UPLOAD, content=source_cbz()).status_code == 409


def test_retry_follows_an_edition_change_when_the_source_is_still_listed(translation):
    manager, database, _service, source = translation
    job = manager.store.create("manga-1", source, "en")
    database.update_manga("manga-1", {"edition_book_count": 12})
    assert manager._current(job) is None
    response = client_for(manager).post(f"/api/translations/{job['id']}/retry")
    assert response.status_code == 200, response.text
    assert manager._current(response.json()) is not None


def test_a_translation_that_left_the_library_can_be_made_again(translation):
    manager, database, _service, source = translation
    client = client_for(manager)
    job = manager.store.create("manga-1", source, "en")
    result = {
        **source,
        "id": f"translated:{job['id']}",
        "provider": "translated",
        "language": "en",
    }
    database.upsert_chapters("manga-1", [result], monitor_new=False)
    manager.store.update(job["id"], status="completed", result_chapter_id=result["id"])
    get_chapter = database.get_chapter
    downloaded = True

    def chapter(identifier):
        return {**get_chapter(identifier), "downloaded": downloaded}

    database.get_chapter = chapter
    assert client.post(f"/api/translations/{job['id']}/retry").status_code == 409
    downloaded = False
    response = client.post(f"/api/translations/{job['id']}/retry")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "queued"
    assert response.json()["result_chapter_id"] is None


def test_retry_asks_for_an_upload_that_no_longer_exists(translation):
    manager, _database, _service, _source = translation
    client = client_for(manager)
    job = client.post(UPLOAD, content=source_cbz()).json()
    client.post(f"/api/translations/{job['id']}/cancel")
    (manager.directory(job) / "source.cbz").unlink()
    assert client.post(f"/api/translations/{job['id']}/retry").status_code == 409
    assert client.post(UPLOAD, content=source_cbz()).status_code == 200
