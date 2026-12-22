from __future__ import annotations

import sys
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from tankarr.config import Settings
from tankarr.monitor import ReleaseMonitor
from tankarr.suwayomi_runtime import SuwayomiDeferred, SuwayomiRuntime
from tests.test_suwayomi_runtime import fake_installed, python_command


@pytest.mark.asyncio
async def test_monitor_batch_does_not_launch_a_standalone_compaction_jvm(
    tmp_path, monkeypatch
):
    from tankarr import app as app_module
    from tests.test_performance import provision_library_identity

    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        suwayomi_enabled=True,
        suwayomi_mode="managed",
        suwayomi_catalogue_cleanup_enabled=False,
        suwayomi_catalogue_compact=True,
        suwayomi_idle_shutdown_minutes=2,
    )
    provision_library_identity(settings)
    app = app_module.create_app(settings)
    runtime = app.state.suwayomi_runtime
    runtime.database_path.parent.mkdir(parents=True, exist_ok=True)
    with runtime.database_path.open("wb") as stream:
        stream.truncate(100 * 1024 * 1024)
    monkeypatch.setattr(runtime, "installed", lambda: {"path": tmp_path / "server.jar"})
    execute = Mock()
    monkeypatch.setattr(app_module, "execute_h2", execute)
    try:
        await app.state.monitor.after_suwayomi_batch()
        execute.assert_not_called()
        assert not runtime.running
    finally:
        await runtime.aclose()
        app.state.database.close()


@pytest.mark.asyncio
async def test_catalogue_cleanup_waits_for_a_running_update(tmp_path, monkeypatch):
    from tankarr import app as app_module
    from tests.test_performance import provision_library_identity

    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        suwayomi_enabled=True,
        suwayomi_mode="managed",
        suwayomi_catalogue_cleanup_enabled=True,
    )
    provision_library_identity(settings)
    app = app_module.create_app(settings)
    runtime = app.state.suwayomi_runtime
    fake_installed(runtime.root)
    runtime.database_path.parent.mkdir(parents=True)
    runtime.database_path.touch()
    cleanup = Mock(return_value={"deleted": 0})
    monkeypatch.setattr(app_module, "apply_catalogue_pass", cleanup)
    monkeypatch.setattr(runtime, "_installing", True)
    try:
        await app.state.monitor.after_suwayomi_batch()
        cleanup.assert_not_called()
        status = app.state.monitor.suwayomi_catalogue_status["cleanup"]
        assert status["result"] == {"deferred": "update"}
    finally:
        await runtime.aclose()
        app.state.database.close()


def _runtime(tmp_path, *, minutes: int = 10) -> SuwayomiRuntime:
    root = tmp_path / "suwayomi"
    fake_installed(root)
    runtime = SuwayomiRuntime(
        root,
        java_executable=sys.executable,
        command_builder=python_command("import time; time.sleep(30)"),
        ready_probe=lambda: True,
    )
    runtime.configure_idle(minutes)
    return runtime


@pytest.mark.asyncio
async def test_status_reports_idle_without_starting_the_server(tmp_path):
    runtime = _runtime(tmp_path)
    status = runtime.status()
    assert status["running"] is False
    assert status["activity"] == "idle"
    assert runtime._process is None
    await runtime.aclose()


@pytest.mark.asyncio
async def test_retain_is_shared_and_idle_stop_respects_the_timeout(tmp_path):
    runtime = _runtime(tmp_path)
    async with runtime.retain():
        assert runtime.running is True
        assert runtime.in_use == 1
        async with runtime.retain():
            assert runtime.in_use == 2
        assert runtime.in_use == 1
    assert runtime.in_use == 0
    assert runtime.running is True
    assert await runtime.stop_if_idle() is False

    runtime._last_used = time.monotonic() - 1000
    runtime.needed_within = lambda: 60.0
    assert await runtime.stop_if_idle() is False
    assert runtime.running is True

    runtime.needed_within = lambda: 10_000.0
    assert await runtime.stop_if_idle() is True
    assert runtime.running is False
    assert runtime.activity() == "idle"
    await runtime.aclose()


@pytest.mark.asyncio
async def test_zero_timeout_and_an_operator_stop_stay_distinct(tmp_path):
    runtime = _runtime(tmp_path, minutes=0)
    await runtime.start()
    runtime._last_used = time.monotonic() - 10_000
    assert await runtime.stop_if_idle() is False
    assert runtime.running is True
    await runtime.stop(operator=True)
    assert runtime.activity() == "stopped"
    await runtime.aclose()


@pytest.mark.asyncio
async def test_automatic_work_waits_out_the_minimum_off_time(tmp_path):
    runtime = _runtime(tmp_path, minutes=10)
    await runtime.start()
    await runtime.stop()
    assert runtime.running is False
    with pytest.raises(SuwayomiDeferred):
        async with runtime.retain(automatic=True):
            pass
    assert runtime.running is False
    assert runtime.in_use == 0
    with pytest.raises(SuwayomiDeferred):
        async with runtime.retain(start=False):
            pass
    assert runtime._process is None

    async with runtime.retain():
        assert runtime.running is True
    await runtime.stop()
    runtime._stopped_at = time.monotonic() - 601
    async with runtime.retain(automatic=True):
        assert runtime.running is True
    await runtime.aclose()


@pytest.mark.asyncio
async def test_one_monitor_hold_covers_the_whole_pass(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        suwayomi_enabled=True,
        suwayomi_mode="managed",
        monitor_enabled=True,
        monitor_interval_seconds=1800,
        wanted_search_enabled=False,
    )
    entered = 0

    @asynccontextmanager
    async def session():
        nonlocal entered
        entered += 1
        yield

    monitor = SimpleNamespace(
        suwayomi_session=session,
        settings=settings,
        cycle_active=False,
        last_cycle_at=None,
        _wanted_search_task=None,
    )
    monitor._seconds_until_cycle = lambda: ReleaseMonitor._seconds_until_cycle(monitor)
    monitor._seconds_until_wanted = lambda: ReleaseMonitor._seconds_until_wanted(
        monitor
    )
    async with ReleaseMonitor._suwayomi_hold(monitor):
        async with ReleaseMonitor._suwayomi_hold(monitor):
            assert entered == 2
    assert entered == 2
    assert ReleaseMonitor._seconds_until_cycle(monitor) == 0.0
    monitor.last_cycle_at = (datetime.now(UTC) - timedelta(seconds=30)).isoformat()
    gap = ReleaseMonitor.seconds_until_suwayomi(monitor)
    assert 1500 < gap < 1800
