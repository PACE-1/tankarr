"""One failing translation job must not stop, strand or repeat work for good."""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
import respx

from tankarr.providers.base import ProviderRequestError, ProviderUnavailableError
from tankarr.service import RecoveryBlocked
from tests.test_translation import output_archive, stage
from tests.test_translation import translation as translation


@pytest.fixture
def clock(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(
        "tankarr.translation.time", SimpleNamespace(monotonic=lambda: now[0])
    )
    return now


def queue(manager, source, count):
    return [
        manager.store.create(
            "manga-1", {**source, "id": f"source-{n}", "chapter": str(n)}, "en"
        )
        for n in range(count)
    ]


def hook(manager, tmp_path, body):
    manager.settings.translation_backend = "hook"
    manager.settings.translation_hook = "dispatch"
    manager.settings.translation_hook_directory = tmp_path
    executable = tmp_path / "dispatch"
    executable.write_text(
        f"#!{sys.executable}\nimport json, pathlib, sys, time\n"
        f"job = json.load(sys.stdin)\nroot = pathlib.Path({str(tmp_path)!r})\n{body}"
    )
    executable.chmod(0o700)


@pytest.mark.asyncio
@pytest.mark.parametrize("trouble", ["series deleted", "recovery", "unexpected"])
async def test_an_error_in_one_hook_job_does_not_cancel_its_siblings(
    translation, monkeypatch, trouble
):
    manager, database, _service, source = translation
    manager.settings.translation_backend = "hook"
    broken, healthy = queue(manager, source, 2)
    stopped = asyncio.Event()
    cancelled = []

    async def process(job):
        if job["id"] == broken["id"]:
            stopped.set()
            if trouble == "series deleted":
                with database.connect() as connection:
                    connection.execute(
                        "DELETE FROM translation_job WHERE id=?", (job["id"],)
                    )
                manager.store.get(job["id"])
            raise {
                "recovery": RecoveryBlocked("library organization in progress"),
                "unexpected": TypeError("fixture"),
            }[trouble]
        await stopped.wait()
        try:
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            cancelled.append(job["id"])
            raise
        manager.store.update(job["id"], status="completed")

    monkeypatch.setattr(manager, "process", process)
    await asyncio.wait_for(manager.tick(), 5)
    assert not cancelled
    assert manager.store.get(healthy["id"])["status"] == "completed"
    if trouble != "series deleted":
        # Still queued: neither error says that this book cannot be translated.
        assert manager.store.get(broken["id"])["status"] == "queued"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        ProviderUnavailableError("offline"),
        ProviderRequestError("timed out", transient=True),
        httpx.ConnectError("offline"),
        *(
            httpx.HTTPStatusError(
                "fixture",
                request=httpx.Request("GET", "https://ai.example.test"),
                response=httpx.Response(status),
            )
            for status in (401, 402, 429, 503)
        ),
    ],
)
async def test_an_outage_never_fails_a_job(translation, monkeypatch, clock, error):
    manager, _database, _service, source = translation
    job = manager.store.create("manga-1", source, "en")
    process = AsyncMock(side_effect=error)
    monkeypatch.setattr(manager, "process", process)
    waits = []
    for _ in range(40):
        await manager.tick()
        waits.append(manager._retry_after[(job["id"], 0)] - clock[0])
        clock[0] += waits[-1] + 1
    assert process.await_count == 40
    assert manager.store.get(job["id"])["status"] == "queued"
    assert waits[:4] == [60, 120, 240, 480] and max(waits) == 3600


@pytest.mark.asyncio
async def test_a_source_that_refuses_the_release_still_fails(translation, monkeypatch):
    manager, _database, _service, source = translation
    job = manager.store.create("manga-1", source, "en")
    monkeypatch.setattr(
        manager, "process", AsyncMock(side_effect=ProviderRequestError("no pages"))
    )
    await manager.tick()
    assert manager.store.get(job["id"])["status"] == "failed"


@pytest.mark.asyncio
async def test_two_jobs_that_keep_timing_out_let_later_jobs_run_and_then_stop(
    translation, monkeypatch, clock
):
    manager, _database, _service, source = translation
    jobs = queue(manager, source, 4)
    stuck = {job["id"] for job in jobs[:2]}
    calls = []

    async def process(job):
        calls.append(job["id"])
        manager._update_attempt(job, status="processing")
        if job["id"] in stuck:
            raise httpx.ReadTimeout("fixture")
        manager._update_attempt(job, status="completed")

    monkeypatch.setattr(manager, "process", process)
    for _ in range(4):
        await manager.tick()
        clock[0] += 15
    assert all(
        manager.store.get(job["id"])["status"] == "completed" for job in jobs[2:]
    )
    for _ in range(40):
        clock[0] += 3601
        await manager.tick()
    assert all(manager.store.get(key)["status"] == "failed" for key in stuck)
    assert all(calls.count(key) == 24 for key in stuck)


@pytest.mark.asyncio
async def test_a_worker_that_always_hits_its_time_limit_is_stopped(
    translation, monkeypatch, clock
):
    manager, _database, _service, source = translation
    manager.settings.translation_backend = "mit"
    job = manager.store.create("manga-1", source, "en")
    process = AsyncMock(side_effect=TimeoutError)
    monkeypatch.setattr(manager, "process", process)
    for _ in range(10):
        await manager.tick()
        clock[0] += 3601
    assert process.await_count == 5
    assert manager.store.get(job["id"])["status"] == "failed"


@pytest.mark.asyncio
async def test_pages_that_need_review_run_once_and_say_so(translation, tmp_path, clock):
    manager, _database, _service, source = translation
    job = stage(manager, source, tmp_path)
    hook(
        manager,
        tmp_path,
        "with (root / 'runs').open('a') as runs: runs.write('x')\nsys.exit(76)\n",
    )
    for _ in range(3):
        await manager.tick()
        clock[0] += 3601
    result = manager.store.get(job["id"])
    assert result["status"] == "failed" and "need review" in result["message"]
    assert (tmp_path / "runs").read_text() == "x"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "status", "runs"),
    [("translation_failed", "failed", 5), ("provider_unavailable", "processing", 8)],
)
async def test_a_runner_that_keeps_failing_on_a_page_is_limited_an_outage_is_not(
    translation, tmp_path, clock, code, status, runs
):
    manager, _database, _service, source = translation
    job = stage(manager, source, tmp_path)
    receipt = json.dumps({"code": code, "retryable": True})
    hook(
        manager,
        tmp_path,
        "with (root / 'runs').open('a') as runs: runs.write('x')\n"
        "result = pathlib.Path(job['result_path'])\n"
        f"result.with_suffix('.failure.json').write_text({receipt!r})\n"
        "sys.exit(75)\n",
    )
    for _ in range(8):
        await manager.tick()
        clock[0] += 3601
    assert manager.store.get(job["id"])["status"] == status
    assert len((tmp_path / "runs").read_text()) == runs


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "restart"])
async def test_a_hook_can_tell_a_cancellation_from_a_restart(
    translation, tmp_path, ending
):
    manager, _database, _service, source = translation
    job = stage(manager, source, tmp_path)
    hook(manager, tmp_path, "(root / 'started').touch()\ntime.sleep(60)\n")
    await manager.start()
    try:
        async with asyncio.timeout(10):
            while not (tmp_path / "started").exists():
                await asyncio.sleep(0.02)
        marker = (
            manager.attempt_directory(job) / "worker-checkpoints" / "cancel-requested"
        )
        if ending == "cancel":
            manager.cancel_job(job)
            async with asyncio.timeout(10):
                while not marker.exists():
                    await asyncio.sleep(0.02)
    finally:
        await manager.stop()
    assert marker.exists() is (ending == "cancel")


@pytest.mark.asyncio
async def test_a_processor_failure_that_may_be_retried_is_submitted_again(
    translation, tmp_path, clock
):
    manager, _database, _service, source = translation
    job = stage(manager, source, tmp_path)
    url = f"http://processor.local/jobs/{job['id']}-0"
    interrupted = {
        "status": "failed",
        "failure": {"code": "provider_interrupted", "retryable": True},
    }
    with respx.mock as mock:
        mock.get(url).respond(200, json=interrupted)
        submitted = mock.post(url).respond(202, json={"status": "queued"})
        await manager.tick()
        assert not submitted.called
        clock[0] += 61
        await manager.tick()
        assert submitted.call_count == 1
        assert manager.store.get(job["id"])["status"] == "processing"
        mock.get(url).respond(
            200,
            json={
                "status": "failed",
                "failure": {"code": "page_review_required", "retryable": False},
            },
        )
        await manager.tick()
    result = manager.store.get(job["id"])
    assert result["status"] == "failed" and "need review" in result["message"]


@pytest.mark.asyncio
async def test_an_unreadable_cancellation_does_not_stop_the_queue(
    translation, monkeypatch
):
    manager, _database, _service, source = translation
    manager.store.create("manga-1", source, "en")
    root = manager.settings.staging_dir / "translations" / "cancel-requests"
    root.mkdir(parents=True)
    (root / "broken.json").write_text("")
    process = AsyncMock()
    monkeypatch.setattr(manager, "process", process)
    await manager.tick()
    process.assert_awaited_once()
    assert not list(root.glob("*.json"))


@pytest.mark.asyncio
async def test_a_book_with_many_confirmed_regions_is_published(translation, tmp_path):
    manager, _database, _service, source = translation
    job = stage(manager, source, tmp_path)
    regions = [
        {"page": 1, "region": n, "confirmed": True, "reader_lines": [n, n]}
        for n in range(3000)
    ]
    output = output_archive(
        manager,
        job,
        tmp_path,
        source_language_reader={
            "pages": 1,
            "regions": regions,
            "unconfirmed_regions": [],
        },
    )
    await manager._publish(job, output, manager.directory(job) / "source.cbz")
    assert manager.store.get(job["id"])["status"] == "completed"
