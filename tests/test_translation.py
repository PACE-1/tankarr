from __future__ import annotations

import asyncio
import json
import sys
import threading
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import respx
from PIL import Image

from tankarr.archive import package_cbz, sha256
from tankarr.chapter_mapping import suspect_volume_reasons
from tankarr.config import Settings
from tankarr.database import Database
from tankarr.service import TankarrService
from tankarr.settings_store import SECRET_PLACEHOLDER, settings_view, update_settings
from tankarr.translation import TranslationManager
from tankarr.translation_policy import (
    fallback_languages,
    normalize_fallback_languages,
    source_languages_to_search,
    source_mapping_language,
)
from tankarr.translation_worker import WorkerUnavailable
from tests.test_deletion import (
    RecordingKomga,
    chapter,
    manga,
    provision_library_identity,
)


@pytest.fixture
def translation(tmp_path):
    settings = Settings(
        _env_file=None,
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        translation_enabled=True,
        translation_processor_url="http://processor.local",
        translation_processor_token="processor-secret",
        translation_ai_url="https://ai.example.test/v1",
        translation_ai_api_key="ai-test-secret",
        translation_ai_model="example-model",
    )
    provision_library_identity(settings)
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga({**manga(), "provider": "catalogue"}, "en", "all")
    source = {**chapter("source-ja", "1", language="ja"), "provider": "suwayomi"}
    database.upsert_chapters("manga-1", [source], monitor_new=False)
    source = database.get_chapter("source-ja")
    provider = Mock()
    service = TankarrService(
        settings, database, {"suwayomi": provider}, RecordingKomga()
    )
    service._request_komga_reconciliation = AsyncMock(return_value={})
    sources = Mock(discover_and_refresh=AsyncMock(return_value={}))
    manager = TranslationManager(settings, database, service, sources)
    return manager, database, service, source


def stage(manager, source, tmp_path):
    job = manager.store.create("manga-1", source, "en")
    directory = manager.directory(job)
    directory.mkdir(parents=True)
    page = tmp_path / "page.png"
    Image.new("RGB", (600, 900), "white").save(page)
    package_cbz(
        directory / "source.cbz", [page], manager.database.get_manga("manga-1"), source
    )
    return job


def output_archive(manager, job, tmp_path, **changes):
    output = tmp_path / "result.cbz"
    page = tmp_path / "translated.png"
    Image.new("RGB", (600, 900), "gray").save(page)
    receipt = {
        "source_sha256": sha256(manager.directory(job) / "source.cbz"),
        "source_language": "ja",
        "target_language": "en",
        "page_count": 1,
        "translated_regions": 3,
        "untranslated_regions": 0,
        "detected_source_language": "ja",
        "detected_target_language": "en",
        "model": "example-model",
        **changes,
    }
    with zipfile.ZipFile(output, "w") as archive:
        archive.write(page, "00001.png")
        archive.writestr("translation.json", json.dumps(receipt))
    return output


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_read", [False, True])
async def test_worker_release_check_leaves_the_event_loop_responsive(
    translation, monkeypatch, cancel_during_read
):
    manager, database, _, source = translation
    job = manager.store.create("manga-1", source, "en")
    native = {**chapter("native-en", "1", language="en"), "provider": "suwayomi"}
    database.upsert_chapters("manga-1", [native], monitor_new=False)
    read_started = threading.Event()
    release_read = threading.Event()
    event_loop_responses = []

    def delaying(read):
        def wait_for_event_loop(*args):
            read_started.set()
            event_loop_responses.append(release_read.wait(1))
            return read(*args)

        return wait_for_event_loop

    for name in ("list_chapters", "list_queue_chapters"):
        monkeypatch.setattr(database, name, delaying(getattr(database, name)))
    logical_counts = Mock(wraps=database._attach_logical_chapter_counts)
    monkeypatch.setattr(database, "_attach_logical_chapter_counts", logical_counts)
    processing = asyncio.create_task(manager.process(job))
    try:
        assert await asyncio.to_thread(read_started.wait, 2)
        if cancel_during_read:
            manager.cancel_job(job)
    finally:
        release_read.set()
        await processing
    assert event_loop_responses == [True]
    logical_counts.assert_not_called()
    expected = "cancelled" if cancel_during_read else "waiting_native"
    assert manager.store.get(job["id"])["status"] == expected


def test_source_mapping_prefers_the_series_language():
    assert source_mapping_language("en", ["zh", "en"], translation_enabled=True) == "en"
    assert source_mapping_language("en", [], translation_enabled=False) == "en"
    assert source_mapping_language("en", ["zh"], translation_enabled=True) == "zh"
    with pytest.raises(ValueError, match="series language"):
        source_mapping_language("en", ["zh"], translation_enabled=False)


def test_automatic_sources_ignore_legacy_lists_and_accept_unknown_original():
    assert normalize_fallback_languages(" Original,fr,ja,FR ") == "original,fr,ja"
    work = {"preferred_language": "en", "original_language": "ja"}
    languages = fallback_languages(work, "ja")
    assert languages[0] == "ja"
    assert {"pt", "vi", "fr", "ar", "zh"} <= set(languages)
    assert "en" not in languages
    # A leftover series language list cannot narrow acquisition.
    assert (
        fallback_languages({**work, "translation_source_languages": "fr"}, "fr")
        == languages
    )
    assert set(
        fallback_languages({**work, "original_language": None}, "original")
    ) == set(languages)
    assert normalize_fallback_languages("auto") == "auto"
    with pytest.raises(ValueError):
        normalize_fallback_languages("original,xx")


def test_configured_sources_are_searched_the_library_profile_is_not():
    work = {"preferred_language": "en", "original_language": "ja"}
    capable = fallback_languages(work)
    # English is the library language. Italian existing as a product option,
    # or as the only entry in the library profile, does not make it the target
    # and does not hide Japanese or Chinese sources.
    assert source_languages_to_search(
        work, ["en", "ja", "zh", "it"], capable=capable
    ) == ["ja", "it", "zh"]
    assert source_languages_to_search(work, ["en"], capable=capable) == []
    assert "en" not in source_languages_to_search(
        work, ["EN", "JA", "zh"], capable=capable
    )


@pytest.mark.asyncio
async def test_translation_discovers_languages_without_an_enabled_source(
    translation, monkeypatch
):
    manager, _database, _service, _source = translation
    manager.settings.search_languages = "en,it"
    work = {"id": "manga-1", "preferred_language": "en", "original_language": "zh"}
    capable = fallback_languages(work)
    # Suwayomi only has English and Italian sources; no extension is added.
    monkeypatch.setattr(
        manager, "_configured_source_languages", AsyncMock(return_value=["en", "it"])
    )
    manager.settings.translation_enabled = False
    assert await manager._source_languages_after_preferred(work, capable) == ["it"]

    manager.settings.translation_enabled = True
    seen = set()
    for _ in range(len(capable)):
        batch = await manager._source_languages_after_preferred(work, capable)
        # Configured languages every pass, then a bounded batch of the rest.
        assert batch[0] == "it" and len(batch) == 4 and "en" not in batch
        seen.update(batch)
    assert seen == set(capable)
    assert "zh" in seen


def test_discovery_is_bounded_fair_and_survives_restart(translation):
    from tankarr.translation_store import TranslationStore

    manager, database, _service, _source = translation
    languages = ["ja", "fr", "pt", "vi", "it"]
    assert manager.store.discovery_batch("manga-1", languages) == ["ja", "fr", "pt"]
    restarted = TranslationStore(database)
    assert restarted.discovery_batch("manga-1", languages) == ["vi", "it", "ja"]
    assert restarted.discovery_batch("manga-1", []) == []


@pytest.mark.asyncio
async def test_known_unlisted_source_is_queued_without_network_search(
    translation, monkeypatch
):
    manager, database, _service, _source = translation
    manager.settings.translation_source_languages = "ja"
    database.upsert_chapters(
        "manga-1",
        [
            {
                **chapter("foreign-pt", "2", language="pt"),
                "provider": "suwayomi",
            }
        ],
        monitor_new=False,
    )
    monkeypatch.setattr(
        manager,
        "_missing",
        lambda _id: [{"chapter": "2", "volume": "1", "expected": True}],
    )
    assert await manager.queue_missing("manga-1") == 1
    assert manager.store.list()[0]["source"]["language"] == "pt"
    manager.release_sources.discover_and_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_foreign_volume_without_chapter_number_can_be_queued(translation):
    manager, database, service, _source = translation
    work = await service.add_manual_series(
        {
            "title": "Collected Work",
            "original_language": "zh",
            "expected_book_count": 2,
            "status": "ended",
        },
        "en",
        "all",
    )
    source = {
        **chapter("foreign-volume", None, language="zh"),
        "provider": "suwayomi",
        "volume": "1",
        "release_unit": "volume",
        "numbering_status": "unmapped",
        "numbering_method": "source_identity",
    }
    database.upsert_chapters(
        work["id"],
        [
            source,
            {
                **source,
                "id": "unmapped-chapter",
                "volume": "2",
                "release_unit": "chapter",
            },
        ],
        monitor_new=False,
    )
    assert database.get_chapter("foreign-volume")["numbering_status"] == "unmapped"
    assert "zh" not in manager.settings.search_language_set
    assert await manager.queue_missing(work["id"]) == 1
    job = manager.store.list(work["id"])[0]
    assert job["slot_key"] == "volume:1"
    assert job["source"]["id"] == "foreign-volume"
    assert job["source"]["language"] == "zh"
    assert job["target_language"] == "en"


@pytest.mark.asyncio
async def test_discovery_only_searches_three_languages_per_pass(
    translation, monkeypatch
):
    manager, _database, _service, _source = translation
    monkeypatch.setattr(
        manager,
        "_missing",
        lambda _id: [{"chapter": None, "volume": "2", "expected": True}],
    )
    assert await manager.queue_missing("manga-1") == 0
    calls = manager.release_sources.discover_and_refresh.await_args_list
    assert len(calls) == 3
    first = {call.kwargs["language"] for call in calls}
    manager.release_sources.discover_and_refresh.reset_mock()
    assert await manager.queue_missing("manga-1") == 0
    assert len(manager.release_sources.discover_and_refresh.await_args_list) == 3
    assert not first.intersection(
        call.kwargs["language"]
        for call in manager.release_sources.discover_and_refresh.await_args_list
    )


def test_translation_settings_defaults_secrets_and_validation(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    assert not settings.translation_enabled
    with pytest.raises(ValueError, match="required"):
        update_settings(settings, database, {"translation_enabled": True})
    update_settings(
        settings,
        database,
        {
            "translation_ai_api_key": "hidden-provider-key",
            "translation_processor_token": "hidden-processor-token",
            "translation_vision_url": "https://vision.example.test/v1",
            "translation_vision_model": "test-vision",
            "translation_vision_api_key": "hidden-vision-key",
        },
    )
    assert "hidden-provider-key" not in json.dumps(database.get_setting_overrides())
    assert "hidden-provider-key" not in json.dumps(settings_view(settings, database))
    assert "hidden-processor-token" not in repr(settings)
    assert "hidden-vision-key" not in repr(settings)
    assert "hidden-vision-key" not in json.dumps(settings_view(settings, database))
    assert "hidden-vision-key" not in json.dumps(database.get_setting_overrides())
    update_settings(settings, database, {"translation_ai_api_key": SECRET_PLACEHOLDER})
    assert settings.translation_ai_api_key == "hidden-provider-key"
    with pytest.raises(ValueError):
        update_settings(
            settings,
            database,
            {"translation_ai_url": "https://user:secret@example.test"},
        )


def test_local_fallback_only_requires_ai_settings(tmp_path):
    settings = Settings(_env_file=None, data_dir=tmp_path)
    database = Database(settings.database_path)
    database.initialize()
    update_settings(
        settings,
        database,
        {
            "translation_enabled": True,
            "translation_ai_url": "https://provider.example/v1",
            "translation_ai_model": "model",
            "translation_ai_api_key": "private-test-key",
        },
    )
    assert settings.translation_enabled
    assert settings.translation_processor_url is None
    assert settings.translation_processor_token is None


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["cancel", "disable", "stop"])
async def test_local_work_stops_without_publishing_on_interruption(
    translation, tmp_path, monkeypatch, action
):
    manager, _database, _service, source = translation
    manager.settings.translation_processor_url = None
    job = stage(manager, source, tmp_path)
    started, stopped = asyncio.Event(), asyncio.Event()

    async def running(_source, _output, _request, progress):
        progress(0, 2)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr("tankarr.translation.translate_archive", running)
    manager._publish = AsyncMock()
    task = asyncio.create_task(manager.process(job))
    await asyncio.wait_for(started.wait(), 2)
    if action == "cancel":
        manager.cancel_job(job)
    elif action == "disable":
        manager.settings.translation_enabled = False
    else:
        task.cancel()
    if action == "stop":
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        await asyncio.wait_for(task, 2)
    assert stopped.is_set()
    manager._publish.assert_not_awaited()
    assert (manager.directory(job) / "source.cbz").exists()


@pytest.mark.asyncio
async def test_local_ocr_provider_and_library_import(translation):
    import shutil

    from tests.test_local_translation import fixture, response

    if not shutil.which("tesseract"):
        pytest.skip("Tesseract is not installed on this test host")
    manager, database, _service, source = translation
    manager.settings.translation_processor_url = None
    manager.settings.translation_ai_url = "https://provider.example/v1"
    database.update_manga("manga-1", {"preferred_language": "it"})
    source = {**source, "id": "source-en", "language": "en"}
    database.upsert_chapters("manga-1", [source], monitor_new=False)
    source = database.get_chapter("source-en")
    job = manager.store.create("manga-1", source, "it")
    manager.directory(job).mkdir(parents=True)
    fixture(manager.directory(job), pages=1)
    with zipfile.ZipFile(manager.directory(job) / "source.cbz", "a") as archive:
        archive.writestr("ComicInfo.xml", "<ComicInfo/>")
    with respx.mock as mock:
        mock.post("https://provider.example/v1/chat/completions").mock(
            side_effect=response
        )
        await manager.process(job)
    saved = manager.store.get(job["id"])
    assert saved["status"] == "completed"
    imported = database.get_chapter(saved["result_chapter_id"])
    assert imported["downloaded"]
    assert imported["language"] == "it"
    assert imported["provider"] == "translated"
    assert not manager.directory(job).exists()


@pytest.mark.asyncio
async def test_preferred_release_blocks_translation_of_another_language(
    translation, monkeypatch
):
    manager, database, service, _source = translation
    database.upsert_chapters(
        "manga-1",
        [
            {
                **chapter("foreign-zh", "1", language="zh"),
                "provider": "suwayomi",
            }
        ],
        monitor_new=False,
    )
    usable = {
        "chapter": "1",
        "volume": "1",
        "expected": False,
        "provider": "suwayomi",
    }
    monkeypatch.setattr(
        service,
        "list_wanted",
        lambda: [{"manga": {"id": "manga-1"}, "chapters": [usable]}],
    )
    assert await manager.queue_missing("manga-1") == 0
    assert manager.store.list() == []


@pytest.mark.asyncio
async def test_missing_preferred_release_queues_any_other_language(
    translation, monkeypatch
):
    manager, database, _service, _source = translation
    database.upsert_chapters(
        "manga-1",
        [
            {
                **chapter("foreign-zh", "2", language="zh"),
                "provider": "suwayomi",
            }
        ],
        monitor_new=False,
    )
    monkeypatch.setattr(
        manager,
        "_missing",
        lambda _id: [{"chapter": "2", "volume": "1", "expected": True}],
    )
    assert await manager.queue_missing("manga-1") == 1
    job = manager.store.list()[0]
    assert job["source"]["language"] == "zh"
    assert job["target_language"] == "en"
    manager.release_sources.discover_and_refresh.assert_not_awaited()


@pytest.mark.asyncio
async def test_preferred_gap_searches_every_configured_source_language(translation):
    manager, database, _service, _source = translation
    manager.settings.search_languages = "en"
    monkey_missing = [{"chapter": "2", "volume": "1", "expected": True}]
    manager._missing = lambda _id: monkey_missing
    provider = Mock()
    provider.source_catalog = AsyncMock(
        return_value=[
            {"language": "en", "enabled": True},
            {"language": "ja", "enabled": True},
            {"language": "zh", "enabled": True},
            {"language": "it", "enabled": True},
            {"language": "ko", "enabled": False},
        ]
    )
    manager.release_sources.providers = {"suwayomi": provider}

    async def discover(_manga_id, *, monitor_new, language):
        assert monitor_new is False
        if language == "zh":
            database.upsert_chapters(
                "manga-1",
                [
                    {
                        **chapter("foreign-zh", "2", language="zh"),
                        "provider": "suwayomi",
                    }
                ],
                monitor_new=False,
            )
        return {}

    manager.release_sources.discover_and_refresh.side_effect = discover
    assert await manager.queue_missing("manga-1") == 1
    asked = provider.source_catalog.await_args.args[0]
    assert "ja" in asked and "zh" in asked and "it" in asked
    asked_languages = [
        call.kwargs["language"]
        for call in manager.release_sources.discover_and_refresh.await_args_list
    ]
    # Configured source languages first, then a bounded batch of the others.
    assert asked_languages[:3] == ["ja", "it", "zh"]
    assert len(asked_languages) == 6
    assert not {"en", "ja", "it", "zh"} & set(asked_languages[3:])
    job = manager.store.list()[0]
    assert job["source"]["language"] == "zh"
    assert job["target_language"] == "en"
    assert database.get_manga("manga-1")["preferred_language"] == "en"
    stored = database.get_chapter("foreign-zh")
    assert stored["language"] == "zh"
    assert not stored["downloaded"]


@pytest.mark.asyncio
async def test_english_sources_sweep_other_languages_in_bounded_batches(translation):
    manager, _database, _service, _source = translation
    manager.settings.search_languages = "en"
    manager._missing = lambda _id: [{"chapter": "2", "volume": "1", "expected": True}]
    provider = Mock()
    provider.source_catalog = AsyncMock(
        return_value=[{"language": "en", "enabled": True}]
    )
    manager.release_sources.providers = {"suwayomi": provider}
    assert await manager.queue_missing("manga-1") == 0
    calls = manager.release_sources.discover_and_refresh.await_args_list
    # Translation is on: other languages are searched a few per pass, as
    # translation inputs, without monitoring them or installing extensions.
    assert len(calls) == 3
    assert all(call.kwargs["monitor_new"] is False for call in calls)
    assert "en" not in {call.kwargs["language"] for call in calls}
    assert manager.store.list() == []


@pytest.mark.asyncio
async def test_translation_off_does_not_search_other_languages(translation):
    manager, database, _service, _source = translation
    manager.settings.translation_enabled = False
    manager.settings.search_languages = "en"
    manager._missing = lambda _id: [{"chapter": "2", "volume": "1", "expected": True}]
    provider = Mock()
    provider.source_catalog = AsyncMock(
        return_value=[
            {"language": "ja", "enabled": True},
            {"language": "zh", "enabled": True},
        ]
    )
    manager.release_sources.providers = {"suwayomi": provider}
    assert await manager.queue_missing("manga-1") == 0
    provider.source_catalog.assert_not_awaited()
    manager.release_sources.discover_and_refresh.assert_not_awaited()
    assert manager.store.list() == []
    assert database.get_manga("manga-1")["preferred_language"] == "en"


@pytest.mark.asyncio
async def test_disabled_fallback_never_discovers_or_downloads(translation):
    manager, _database, _service, _source = translation
    manager.settings.translation_enabled = False
    assert await manager.queue_missing("manga-1") == 0
    manager.release_sources.discover_and_refresh.assert_not_called()
    assert manager.store.list() == []


@pytest.mark.asyncio
async def test_global_switch_is_the_only_translation_gate(translation):
    manager, database, _service, _source = translation
    database.upsert_manga(
        {**manga(), "id": "manga-2", "title": "Second", "provider": "catalogue"},
        "en",
        "all",
    )
    for manga_id in ("manga-1", "manga-2"):
        stored = database.get_manga(manga_id)
        assert "translation_enabled" not in stored
        assert "translation_source_languages" not in stored
        assert manager.enabled(stored)
        ignored = database.update_manga(
            manga_id,
            {"translation_enabled": False, "translation_source_languages": "ja"},
        )
        assert "translation_enabled" not in ignored
        assert "translation_source_languages" not in ignored
    manager.settings.translation_enabled = False
    for manga_id in ("manga-1", "manga-2"):
        assert not manager.enabled(database.get_manga(manga_id))
        assert await manager.queue_missing(manga_id) == 0
    manager.release_sources.discover_and_refresh.assert_not_called()


def test_upgrade_drops_per_series_translation_columns(tmp_path):
    from tankarr.database import SCHEMA_VERSION

    settings = Settings(_env_file=None, data_dir=tmp_path / "data")
    database = Database(settings.database_path)
    database.initialize()
    database.upsert_manga({**manga(), "provider": "catalogue"}, "en", "all")
    with database.connect() as connection:
        names = {row[1] for row in connection.execute("PRAGMA table_info(manga)")}
        assert "translation_enabled" not in names
        assert "translation_source_languages" not in names
        connection.execute(
            "ALTER TABLE manga ADD COLUMN translation_enabled "
            "INTEGER NOT NULL DEFAULT 0"
        )
        connection.execute(
            "ALTER TABLE manga ADD COLUMN translation_source_languages "
            "TEXT NOT NULL DEFAULT ''"
        )
        connection.execute(
            "UPDATE manga SET translation_enabled=1, "
            "translation_source_languages='fr' WHERE id='manga-1'"
        )
        connection.execute("PRAGMA user_version=9")
    database.initialize(before_migration=lambda: None)
    with database.connect() as connection:
        names = {row[1] for row in connection.execute("PRAGMA table_info(manga)")}
        assert "translation_enabled" not in names
        assert "translation_source_languages" not in names
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    stored = database.get_manga("manga-1")
    assert stored["preferred_language"] == "en"
    assert stored["title"] == "Example"
    assert "translation_enabled" not in stored
    assert "translation_source_languages" not in stored


@pytest.mark.asyncio
async def test_native_first_and_foreign_queue_idempotence(translation, monkeypatch):
    manager, database, service, source = translation
    missing = {"chapter": "1", "volume": "1", "expected": True, "provider": "expected"}
    wanted = [
        {
            "manga": {"id": "manga-1"},
            "chapters": [{**missing, "expected": False, "provider": "suwayomi"}],
        }
    ]
    monkeypatch.setattr(service, "list_wanted", lambda: wanted)
    assert await manager.queue_missing("manga-1") == 0
    wanted[0]["chapters"] = [missing]
    assert await manager.queue_missing("manga-1") == 1
    assert await manager.queue_missing("manga-1") == 0
    manager.release_sources.discover_and_refresh.assert_not_awaited()
    assert database.get_manga("manga-1")["preferred_language"] == "en"
    assert manager.store.list()[0]["source"]["language"] == "ja"
    assert not database.get_chapter(source["id"])["downloaded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_vision", ["vision-model", "wrong-model"])
async def test_hook_delegates_and_validates_selected_models(
    translation, tmp_path, receipt_vision
):
    manager, database, _service, source = translation
    manager.settings.translation_backend = "hook"
    manager.settings.translation_hook = "dispatch"
    manager.settings.translation_hook_directory = tmp_path
    manager.settings.translation_vision_url = "http://vision.local/v1"
    manager.settings.translation_vision_model = "vision-model"
    manager.settings.translation_vision_api_key = "vision-test-secret"
    job = stage(manager, source, tmp_path)
    output = output_archive(manager, job, tmp_path, vision_model=receipt_vision)
    executable = tmp_path / "dispatch"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, shutil, sys\n"
        "job = json.load(sys.stdin)\n"
        "assert job['event'] == 'translation.requested'\n"
        "assert job['protocol_version'] == 1 and job['attempt'] == 0\n"
        "assert job['ai']['api_key'] == 'ai-test-secret'\n"
        "assert job['vision']['api_key'] == 'vision-test-secret'\n"
        "assert job['vision']['model'] == 'vision-model'\n"
        f"shutil.copyfile({str(output)!r}, job['result_path'])\n"
    )
    executable.chmod(0o700)
    await manager._process_attempt(job)
    result = manager.store.get(job["id"])
    if receipt_vision == "wrong-model":
        assert result["status"] == "failed"
        assert result["result_chapter_id"] is None
        return
    assert result["status"] == "completed"
    imported = database.get_chapter(result["result_chapter_id"])
    with zipfile.ZipFile(imported["library_path"]) as archive:
        metadata = archive.read("ComicInfo.xml").decode()
    assert "vision model vision-model" in metadata
    assert "vision-test-secret" not in metadata


@pytest.mark.asyncio
async def test_receipt_checked_and_machine_provenance_published(translation, tmp_path):
    manager, database, _service, source = translation
    job = stage(manager, source, tmp_path)
    output = output_archive(manager, job, tmp_path)
    await manager._publish(job, output, manager.directory(job) / "source.cbz")
    result = manager.store.get(job["id"])
    assert result["status"] == "completed"
    imported = database.get_chapter(result["result_chapter_id"])
    assert imported["provider"] == "translated"
    assert imported["language"] == "en"
    assert not database.get_chapter(source["id"])["downloaded"]
    with zipfile.ZipFile(imported["library_path"]) as archive:
        metadata = archive.read("ComicInfo.xml").decode()
    assert "Machine translation ja → en" in metadata
    assert "ai-test-secret" not in metadata


@pytest.mark.asyncio
async def test_a_published_translation_is_announced_like_a_download(
    translation, tmp_path
):
    """The "on chapter imported" event covers machine translations too."""

    manager, database, service, source = translation
    service.notifier.chapter_imported = AsyncMock(return_value=True)
    job = stage(manager, source, tmp_path)
    output = output_archive(manager, job, tmp_path)
    await manager._publish(job, output, manager.directory(job) / "source.cbz")
    result = manager.store.get(job["id"])
    service.notifier.chapter_imported.assert_awaited_once()
    manga, chapter = service.notifier.chapter_imported.await_args.args
    assert manga["id"] == source["manga_id"]
    assert chapter["id"] == result["result_chapter_id"]
    assert chapter["provider"] == "translated"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "receipt",
    [
        {"target_language": "it"},
        {"source_sha256": "0" * 64},
        {"untranslated_regions": 2},
        {"translated_regions": 0},
        {"page_count": 5},
        {
            "source_language_reader": {
                "unconfirmed_regions": [{"page": 1, "region": 0}],
                "regions": [{"confirmed": False}],
            }
        },
        {
            "source_language_reader": {
                "unconfirmed_regions": [],
                "regions": [{"confirmed": False}],
            }
        },
        {"source_language_reader": {"unconfirmed_regions": [], "regions": [None]}},
        {"source_language_reader": {}},
        {"source_language_reader": "invalid"},
    ],
)
async def test_bad_translation_never_enters_library(translation, tmp_path, receipt):
    manager, database, _service, source = translation
    job = stage(manager, source, tmp_path)
    output = output_archive(manager, job, tmp_path, **receipt)
    with pytest.raises(ValueError):
        await manager._publish(job, output, manager.directory(job) / "source.cbz")
    assert not any(item["downloaded"] for item in database.list_all_chapters("manga-1"))


@pytest.mark.asyncio
async def test_confirmed_independent_source_reading_can_be_published(
    translation, tmp_path
):
    manager, database, _service, source = translation
    job = stage(manager, source, tmp_path)
    output = output_archive(
        manager,
        job,
        tmp_path,
        source_language_reader={
            "unconfirmed_regions": [],
            "regions": [{"page": 1, "region": 0, "confirmed": True}],
        },
    )
    await manager._publish(job, output, manager.directory(job) / "source.cbz")
    assert any(item["downloaded"] for item in database.list_all_chapters("manga-1"))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["global", "language", "cancelled"])
async def test_disable_or_profile_change_prevents_publication(
    translation, tmp_path, change
):
    manager, database, _service, source = translation
    job = stage(manager, source, tmp_path)
    output = output_archive(manager, job, tmp_path)
    if change == "global":
        manager.settings.translation_enabled = False
    elif change == "language":
        database.update_manga("manga-1", {"preferred_language": "it"})
    else:
        manager.store.update(job["id"], status="cancelled")
    await manager._publish(job, output, manager.directory(job) / "source.cbz")
    assert not any(item["downloaded"] for item in database.list_all_chapters("manga-1"))


@pytest.mark.asyncio
async def test_processor_protocol_and_offline_retry(translation, tmp_path):
    manager, database, _service, source = translation
    job = stage(manager, source, tmp_path)
    url = f"http://processor.local/jobs/{job['id']}-0"
    with respx.mock as mock:
        get = mock.get(url).mock(
            side_effect=httpx.ConnectError("connection unavailable")
        )
        await manager.tick()
        assert manager.store.get(job["id"])["status"] == "queued"
        assert "retrying" in manager.store.get(job["id"])["message"]
        get.mock(return_value=httpx.Response(404))
        mock.put(url + "/source").respond(200)
        submitted = mock.post(url).respond(202, json={"status": "queued"})
        await manager.tick()
        assert manager.store.get(job["id"])["status"] == "processing"
        assert (
            submitted.calls.last.request.headers["Authorization"]
            == "Bearer processor-secret"
        )
        assert (
            json.loads(submitted.calls.last.request.content)["ai"]["api_key"]
            == "ai-test-secret"
        )
        get.mock(return_value=httpx.Response(200, json={"status": "completed"}))
        mock.get(url + "/result").respond(
            200, content=output_archive(manager, job, tmp_path).read_bytes()
        )
        await manager.tick()
    assert manager.store.get(job["id"])["status"] == "completed"


def test_translated_book_never_retires_human_chapters():
    assert "1" in suspect_volume_reasons(
        [
            {
                "id": "mtl",
                "provider": "translated",
                "downloaded": True,
                "release_unit": "volume",
                "volume": "1",
                "chapter": None,
                "pages": 180,
            }
        ]
    )


def test_job_survives_reopen_without_credentials(translation):
    manager, database, _service, source = translation
    job = manager.store.create("manga-1", {**source, "api_key": "never-save"}, "en")
    database.initialize()
    assert manager.store.get(job["id"])["source"]["id"] == source["id"]
    assert "never-save" not in json.dumps(manager.store.list())


@pytest.mark.asyncio
async def test_remote_cancellation_retries_while_translation_is_disabled(translation):
    manager, _database, _service, source = translation
    job = manager.store.create("manga-1", source, "en")
    manager.cancel_job(job)
    root = manager.settings.staging_dir / "translations" / "cancel-requests"
    pending = next(root.glob("*.json"))
    assert "ai-test-secret" not in pending.read_text()
    manager.settings.translation_enabled = False
    with respx.mock as mock:
        route = mock.delete(f"http://processor.local/jobs/{job['id']}-0")
        route.mock(side_effect=httpx.ConnectError("offline"))
        await manager.tick()
        assert pending.exists()
        route.mock(return_value=httpx.Response(202, json={"status": "cancelling"}))
        await manager.tick()
        assert not pending.exists()
    assert manager.store.get(job["id"])["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancellation_never_sends_new_credentials_to_old_processor(translation):
    manager, _database, _service, source = translation
    job = manager.store.create("manga-1", source, "en")
    manager.cancel_job(job)
    manager.settings.translation_processor_url = "https://new.example.test"
    with respx.mock:
        await manager.flush_cancellations()
    assert list(
        (manager.settings.staging_dir / "translations" / "cancel-requests").glob(
            "*.json"
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("backlog", ["waiting_native", "completed", "disabled"])
async def test_active_jobs_are_prioritized_across_series_and_history(
    translation, backlog
):
    manager, database, _service, source = translation
    database.upsert_manga(
        {**manga(), "id": "disabled-series", "provider": "catalogue"}, "en", "all"
    )
    backlog_jobs = []
    for index in range(201):
        job = manager.store.create(
            "disabled-series" if backlog == "disabled" else "manga-1",
            {**source, "chapter": str(index + 10), "volume": None},
            "en",
        )
        manager.store.update(
            job["id"], status="queued" if backlog == "disabled" else backlog
        )
        backlog_jobs.append(job)
    queued = manager.store.create(
        "manga-1", {**source, "chapter": "1000", "volume": None}, "en"
    )
    running = manager.store.create(
        "manga-1", {**source, "chapter": "1001", "volume": None}, "en"
    )
    manager.store.update(running["id"], status="processing")
    manager.process = AsyncMock()
    await manager.tick()
    assert [call.args[0]["id"] for call in manager.process.await_args_list] == [
        running["id"],
        # Every series stays eligible while the global switch is on.
        backlog_jobs[0]["id"] if backlog == "disabled" else queued["id"],
    ]
    assert {running["id"], queued["id"]} <= {
        job["id"] for job in manager.store.list("manga-1")
    }


@pytest.mark.asyncio
async def test_native_external_release_can_replace_machine_translation(
    translation, tmp_path
):
    from tankarr.archive import package_cbz_validated
    from tankarr.service import local_page_content_sha256

    manager, database, service, source = translation
    job = stage(manager, source, tmp_path)
    await manager._publish(
        job,
        output_archive(manager, job, tmp_path),
        manager.directory(job) / "source.cbz",
    )
    native = {
        **source,
        "id": "native",
        "provider": "manual",
        "language": "en",
        "pages": 1,
    }
    page = tmp_path / "native.png"
    Image.new("RGB", (600, 900), "black").save(page)
    target = tmp_path / "native.cbz"
    _, info = package_cbz_validated(
        target, [page], database.get_manga("manga-1"), native
    )
    async with service._mutation_lock:
        result = service._publish_external_import_locked(
            "manga-1", native, target, info["sha256"], local_page_content_sha256([page])
        )
    assert result["chapter"]["provider"] == "manual"
    assert result["chapter"]["downloaded"]
    assert database.get_chapter(f"translated:{job['id']}")["provider"] == "manual"


def retry_cancelled(manager, job):
    manager.cancel_job(job)
    return manager.store.update(
        job["id"],
        status="queued",
        attempts=job["attempts"] + 1,
        message="Retry requested",
    )


def test_cancel_retry_invalidates_old_attempt_and_its_progress(translation):
    manager, _database, _service, source = translation
    old = manager.store.create("manga-1", source, "en")
    current = retry_cancelled(manager, old)
    assert manager._current(old) is None
    manager._update_attempt(old, status="failed", message="Late old failure")
    manager.cancel_job(old)
    assert manager.store.get(old["id"]) == current
    assert manager._current(current) is not None
    assert manager.attempt_directory(old) != manager.attempt_directory(current)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [200, 404, 400, 500])
async def test_late_processor_response_cannot_change_retried_job(
    translation, tmp_path, status
):
    manager, _database, _service, source = translation
    old = stage(manager, source, tmp_path)
    entered, finish = asyncio.Event(), asyncio.Event()

    async def delayed(_request):
        entered.set()
        await finish.wait()
        return httpx.Response(status, json={"status": "completed"})

    with respx.mock as mock:
        mock.get(f"http://processor.local/jobs/{old['id']}-0").mock(side_effect=delayed)
        task = asyncio.create_task(manager.tick())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            current = retry_cancelled(manager, old)
        finally:
            finish.set()
            await task
        assert mock.calls.call_count == 1
    assert manager.store.get(old["id"]) == current


@pytest.mark.asyncio
async def test_stale_translation_cannot_publish_after_waiting_for_mutation_lock(
    translation, tmp_path
):
    manager, database, service, source = translation
    old = stage(manager, source, tmp_path)
    output = output_archive(manager, old, tmp_path)
    published = manager.attempt_directory(old) / "published.cbz"
    await service._mutation_lock.acquire()
    task = asyncio.create_task(
        manager._publish(old, output, manager.directory(old) / "source.cbz")
    )
    try:
        async with asyncio.timeout(5):
            while not published.exists():
                await asyncio.sleep(0.01)
        current = retry_cancelled(manager, old)
    finally:
        service._mutation_lock.release()
        await task
    assert manager.store.get(old["id"]) == current
    assert not any(row["downloaded"] for row in database.list_all_chapters("manga-1"))


@pytest.mark.asyncio
async def test_unavailable_hook_jobs_do_not_starve_other_workers(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    jobs = [
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(1, 5)
    ]
    blocked = {job["id"] for job in jobs[:2]}
    calls = []
    now = [100.0]
    monkeypatch.setattr(
        "tankarr.translation.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    active = 0
    peak = 0

    async def process(job):
        nonlocal active, peak
        calls.append(job["id"])
        if job["id"] in blocked:
            raise WorkerUnavailable("Worker is busy")
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    monkeypatch.setattr(manager, "process", process)
    await manager.tick()
    assert set(calls) == {job["id"] for job in jobs}
    calls.clear()
    await manager.tick()
    assert set(calls) == {job["id"] for job in jobs[2:]}
    assert peak == 2
    assert all(manager.store.get(job["id"])["status"] == "queued" for job in jobs)
    now[0] += 61
    calls.clear()
    await manager.tick()
    assert set(calls) == {job["id"] for job in jobs}


@pytest.mark.asyncio
async def test_expired_hook_retries_are_fair_while_a_long_job_is_running(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    jobs = [
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(4)
    ]
    now = [100.0]
    monkeypatch.setattr(
        "tankarr.translation.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    manager._retry_after = {
        (job["id"], job["attempts"]): 90.0 + n for n, job in enumerate(jobs[1:])
    }
    three_attempts = asyncio.Event()
    hold_long_job = asyncio.Event()
    calls = []

    async def process(job):
        if job["id"] == jobs[0]["id"]:
            await hold_long_job.wait()
            return
        calls.append(job["id"])
        # A slow availability check can outlast the previous job's cooldown.
        now[0] += 61
        if len(calls) == 3:
            three_attempts.set()
        await asyncio.sleep(0)
        raise WorkerUnavailable("Worker is busy")

    monkeypatch.setattr(manager, "process", process)
    task = asyncio.create_task(manager._process_hooks(jobs))
    try:
        await asyncio.wait_for(three_attempts.wait(), 2)
        assert calls[:3] == [job["id"] for job in jobs[1:]]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_unavailable_hook_retries_when_there_is_no_alternative(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    job = manager.store.create("manga-1", source, "en")
    process = AsyncMock(side_effect=WorkerUnavailable("Worker is offline"))
    monkeypatch.setattr(manager, "process", process)
    await manager.tick()
    await manager.tick()
    assert process.await_count == 2
    assert manager.store.get(job["id"])["status"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend,limit,expected",
    [("hook", 1, 1), ("hook", 3, 3), ("hook", 4, 4), ("auto", 4, 1)],
)
async def test_configurable_hook_capacity_preserves_native_serial_processing(
    translation, monkeypatch, backend, limit, expected
):
    manager, database, _service, source = translation
    update_settings(manager.settings, database, {"translation_hook_concurrency": limit})
    manager.settings.translation_backend = backend
    for n in range(5):
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
    active = peak = calls = 0

    async def process(_job):
        nonlocal active, peak, calls
        calls += 1
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1

    monkeypatch.setattr(manager, "process", process)
    await manager.tick()
    assert peak == expected
    assert calls == (5 if backend == "hook" else 2)


@pytest.mark.parametrize("limit", [0, 17, 2.5])
def test_hook_capacity_rejects_invalid_values(translation, limit):
    manager, database, _service, _source = translation
    with pytest.raises(ValueError):
        update_settings(
            manager.settings, database, {"translation_hook_concurrency": limit}
        )
    assert manager.settings.translation_hook_concurrency == 2


@pytest.mark.asyncio
async def test_hook_refills_a_slot_before_the_longest_job_finishes(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    jobs = [
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(3)
    ]
    release = asyncio.Event()
    replacement_started = asyncio.Event()
    calls = []

    async def process(job):
        calls.append(job["id"])
        if job["id"] == jobs[0]["id"]:
            await release.wait()
        if job["id"] == jobs[2]["id"]:
            replacement_started.set()

    monkeypatch.setattr(manager, "process", process)
    task = asyncio.create_task(manager.tick())
    try:
        await asyncio.wait_for(replacement_started.wait(), 2)
        assert not task.done()
        assert len(calls) == len(set(calls)) == 3
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_stopping_translation_cancels_all_owned_hook_tasks(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    for n in range(2):
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
    started, cancelled = set(), set()
    ready = asyncio.Event()

    async def process(job):
        started.add(job["id"])
        if len(started) == 2:
            ready.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.add(job["id"])

    monkeypatch.setattr(manager, "process", process)
    await manager.start()
    try:
        await asyncio.wait_for(ready.wait(), 2)
    finally:
        await manager.stop()
    assert cancelled == started
    assert len(cancelled) == 2


@pytest.mark.asyncio
async def test_hook_retries_a_free_worker_while_another_job_is_running(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "hook"
    jobs = [
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(2)
    ]
    now = [100.0]
    monkeypatch.setattr(
        "tankarr.translation.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    original_wait = asyncio.wait

    async def quick_wait(tasks, **kwargs):
        kwargs["timeout"] = 0.01
        return await original_wait(tasks, **kwargs)

    monkeypatch.setattr("tankarr.translation.asyncio.wait", quick_wait)
    release, retried = asyncio.Event(), asyncio.Event()
    attempts = 0

    async def process(job):
        nonlocal attempts
        if job["id"] == jobs[0]["id"]:
            await release.wait()
            return
        attempts += 1
        if attempts == 1:
            raise WorkerUnavailable("Worker is busy")
        retried.set()

    monkeypatch.setattr(manager, "process", process)
    task = asyncio.create_task(manager.tick())
    try:
        async with asyncio.timeout(2):
            while attempts < 1:
                await asyncio.sleep(0)
        now[0] += 61
        await asyncio.wait_for(retried.wait(), 2)
        assert not task.done()
        assert attempts == 2
    finally:
        release.set()
        await task


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["guard", "store"])
async def test_transient_queue_errors_do_not_cancel_running_hooks(
    translation, monkeypatch, failure
):
    from tankarr.service import RecoveryBlocked

    manager, database, _service, source = translation
    update_settings(manager.settings, database, {"translation_hook_concurrency": 2})
    manager.settings.translation_backend = "hook"
    long_job, short_job = (
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(2)
    )
    started, cancelled, finished = set(), set(), set()
    release, both = asyncio.Event(), asyncio.Event()
    broken = {"armed": False}

    async def process(job):
        started.add(job["id"])
        if len(started) == 2:
            both.set()
        try:
            if job["id"] == long_job["id"]:
                await release.wait()
            else:
                await both.wait()
                broken["armed"] = True  # The next wake-up meets a transient error.
            finished.add(job["id"])
            manager.store.update(
                job["id"], expected_attempt=job["attempts"], status="completed"
            )
        except asyncio.CancelledError:
            cancelled.add(job["id"])
            raise

    real_guard = manager.service.assert_mutations_allowed
    real_list = manager.store.list

    def guard(*args, **kwargs):
        if failure == "guard" and broken["armed"] and not release.is_set():
            raise RecoveryBlocked("library organization in progress")
        return real_guard(*args, **kwargs)

    def listing(*args, **kwargs):
        if failure == "store" and broken["armed"]:
            broken["armed"] = False
            raise RuntimeError("database is locked")
        return real_list(*args, **kwargs)

    monkeypatch.setattr(manager, "process", process)
    monkeypatch.setattr(manager.service, "assert_mutations_allowed", guard)
    monkeypatch.setattr(manager.store, "list", listing)
    loop = asyncio.create_task(manager._process_hooks(real_list(active=True)))
    try:
        await asyncio.wait_for(both.wait(), 2)
        for _ in range(50):
            if short_job["id"] in finished:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.1)
        assert not loop.done()
        assert long_job["id"] not in cancelled
    finally:
        release.set()
        await asyncio.wait_for(loop, 20)
    assert finished == {long_job["id"], short_job["id"]}
    assert not cancelled


def test_ai_address_is_compared_as_it_is_sent():
    from tankarr.translation import _sent_url

    # A trailing slash in Settings must not read as a changed address on
    # every check (that restarted the job without end).
    assert _sent_url("http://ai.example/v1/") == _sent_url("http://ai.example/v1")
    assert _sent_url("") == ""
    assert _sent_url(None) is None
