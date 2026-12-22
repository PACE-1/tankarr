import asyncio
import hashlib
import json
import sys
import threading

import pytest
import respx
from httpx import Response

from tankarr.suwayomi_runtime import (
    SuwayomiDeferred,
    SuwayomiRuntime,
    SuwayomiRuntimeBusy,
    SuwayomiRuntimeError,
)
from tests.test_suwayomi_runtime import (
    JAR_BYTES,
    JAR_URL,
    RELEASES,
    SUMS_URL,
    fake_installed,
    python_command,
    release_payload,
)


def mock_release():
    digest = hashlib.sha256(JAR_BYTES).hexdigest()
    respx.get(RELEASES).mock(return_value=Response(200, json=release_payload()))
    respx.get(SUMS_URL).mock(
        return_value=Response(200, text=f"{digest}  Suwayomi-Server-v9.9.9.jar\n")
    )
    respx.get(JAR_URL).mock(return_value=Response(200, content=JAR_BYTES))


def runtime_fixture(tmp_path):
    root = tmp_path / "suwayomi"
    fake_installed(root)
    runtime = SuwayomiRuntime(
        root,
        releases_api=RELEASES,
        pinned_release=None,
        java_executable=sys.executable,
        command_builder=python_command("import time; time.sleep(30)"),
        ready_probe=lambda: True,
    )
    runtime.home.mkdir()
    (runtime.home / "database.fixture").write_text("old schema and data")
    return runtime


def leftovers(runtime):
    return [
        path.name
        for pattern in (".rollback-home-*", ".failed-update-*")
        for path in runtime.root.glob(pattern)
    ]


def record_starts(runtime, monkeypatch):
    """The version behind every process the runtime starts, and the process."""

    started = []
    spawn = runtime._spawn

    async def recorded():
        await spawn()
        started.append((runtime.installed()["tag"], runtime._process))

    monkeypatch.setattr(runtime, "_spawn", recorded)
    return started


async def until(condition):
    async with asyncio.timeout(10):
        while not condition():
            await asyncio.sleep(0.01)


def hold_snapshot(runtime, monkeypatch):
    entered, release = threading.Event(), threading.Event()
    snapshot = runtime._snapshot_home

    def held(destination):
        entered.set()
        release.wait(10)
        snapshot(destination)

    monkeypatch.setattr(runtime, "_snapshot_home", held)
    return entered, release


def hold_probe(runtime, tag="v9.9.9"):
    """Keep ``tag`` starting up until the returned event is set."""

    answered = asyncio.Event()
    runtime._ready_probe = lambda: (
        runtime.installed()["tag"] != tag or (answered.is_set())
    )

    async def short_sleep(_seconds):
        await asyncio.sleep(0.01)

    runtime._sleep = short_sleep
    return answered


@pytest.mark.asyncio
@respx.mock
async def test_failed_health_restores_old_binary_and_data_and_restarts(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    (runtime.root / ".failed-update-earlier").mkdir()
    (runtime.root / ".rollback-home-interrupted").mkdir()
    await runtime.start()

    async def unhealthy(*, timeout):
        if runtime.installed()["tag"] != "v0":
            (runtime.home / "database.fixture").write_text("new incompatible schema")
            return False
        return True

    monkeypatch.setattr(runtime, "wait_ready", unhealthy)
    try:
        with pytest.raises(
            SuwayomiRuntimeError, match="previous engine and data restored"
        ):
            await runtime.install()
        assert runtime.running
        assert runtime.installed()["tag"] == "v0"
        assert (runtime.home / "database.fixture").read_text() == "old schema and data"
        assert leftovers(runtime) == []
        assert [path.name for path in runtime.server_dir.glob("*.jar")] == ["fake.jar"]
        assert runtime.update_failed_before("v9.9.9")
        assert not runtime.update_failed_before("v9.9.10")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_successful_update_is_health_verified_before_snapshot_retirement(
    tmp_path,
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    try:
        await runtime.install()
        state = json.loads(runtime.state_path.read_text())
        assert state["health_verified"] is True
        assert "pending_update" not in state
        assert not list(runtime.root.glob(".rollback-home-*"))
        assert (runtime.server_dir / "fake.jar").exists()
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_restart_rolls_back_an_interrupted_attempt_without_running_new_binary(
    tmp_path,
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    await runtime.install(start=False)
    state = json.loads(runtime.state_path.read_text())
    state["pending_update"]["attempted"] = True
    runtime._write_state(state)
    (runtime.home / "database.fixture").write_text("partial migration")
    await runtime.aclose()
    restarted = SuwayomiRuntime(
        runtime.root,
        java_executable=sys.executable,
        command_builder=python_command("import time; time.sleep(30)"),
        ready_probe=lambda: True,
    )
    try:
        await restarted.start()
        assert restarted.installed()["tag"] == "v0"
        assert (
            restarted.home / "database.fixture"
        ).read_text() == "old schema and data"
    finally:
        await restarted.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_deferred_update_runs_health_check_when_first_started(tmp_path):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    try:
        await runtime.install(start=False)
        assert not runtime.running
        assert runtime.installed()["health_verified"] is False
        await runtime.start()
        assert runtime.installed()["health_verified"] is True
        assert runtime.installed()["tag"] == "v9.9.9"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("restored_home", [False, True])
@respx.mock
async def test_rollback_restart_survives_both_directory_rename_crash_windows(
    tmp_path, restored_home
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    await runtime.install(start=False)
    state = json.loads(runtime.state_path.read_text())
    state["pending_update"]["attempted"] = True
    runtime._write_state(state)
    pending = state["pending_update"]
    (runtime.home / "database.fixture").write_text("partly migrated data")
    runtime.home.rename(runtime.root / pending["failed_home"])
    if restored_home:
        (runtime.root / pending["backup"]).rename(runtime.home)
    try:
        await runtime.start()
        assert runtime.installed()["tag"] == "v0"
        assert (runtime.home / "database.fixture").read_text() == "old schema and data"
        assert leftovers(runtime) == []
        # Interrupted is not the same as failed: it may be tried again.
        assert not runtime.update_failed_before("v9.9.9")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_a_request_during_the_snapshot_waits_for_the_new_version(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    started = record_starts(runtime, monkeypatch)
    entered, release = hold_snapshot(runtime, monkeypatch)
    served = []

    async def request():
        async with runtime.retain():
            served.append(runtime.installed()["tag"])

    try:
        await runtime.start()
        update = asyncio.create_task(runtime.install())
        await until(entered.is_set)
        waiting = asyncio.create_task(request())
        await asyncio.sleep(0.1)
        assert not runtime.running and served == []
        with pytest.raises(SuwayomiDeferred):
            async with runtime.retain(start=False):
                pass
        release.set()
        await asyncio.gather(update, waiting)
        assert [tag for tag, _process in started] == ["v0", "v9.9.9"]
        assert served == ["v9.9.9"]
        assert runtime.installed()["health_verified"] is True
    finally:
        release.set()
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_a_request_during_the_health_check_waits_and_gets_the_old_version(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    started = record_starts(runtime, monkeypatch)
    hold_probe(runtime)
    try:
        await runtime.start()
        await runtime.wait_ready()
        update = asyncio.create_task(runtime.install())
        await until(lambda: len(started) == 2)

        async def request():
            async with runtime.retain():
                return runtime.installed()["tag"]

        waiting = asyncio.create_task(request())
        await asyncio.sleep(0.05)
        started[1][1].kill()
        with pytest.raises(SuwayomiRuntimeError, match="previous engine"):
            await update
        assert await waiting == "v0"
        assert runtime.update_failed_before("v9.9.9")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_an_update_during_crash_backoff_runs_only_the_new_version(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    started = record_starts(runtime, monkeypatch)
    entered, release = hold_snapshot(runtime, monkeypatch)
    backoff = asyncio.Event()

    async def sleep(_seconds):
        await backoff.wait()

    runtime._sleep = sleep
    try:
        await runtime.start()
        started[0][1].kill()
        await until(lambda: runtime.status()["consecutive_crashes"] == 1)
        update = asyncio.create_task(runtime.install(start=False))
        await until(entered.is_set)
        backoff.set()
        await asyncio.sleep(0.1)
        assert not runtime.running
        release.set()
        await update
        assert [tag for tag, _process in started] == ["v0", "v9.9.9"]
        assert runtime.running
        assert runtime.installed()["health_verified"] is True
    finally:
        release.set()
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_stop_during_the_health_check_stays_stopped_and_blames_nobody(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    started = record_starts(runtime, monkeypatch)
    hold_probe(runtime)
    try:
        await runtime.start()
        update = asyncio.create_task(runtime.install())
        await until(lambda: len(started) == 2)
        await runtime.stop(operator=True)
        with pytest.raises(SuwayomiRuntimeError, match="previous engine"):
            await update
        assert all(process.returncode is not None for _tag, process in started)
        assert len(started) == 2
        assert runtime.installed()["tag"] == "v0"
        assert not runtime.update_failed_before("v9.9.9")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_stop_during_the_snapshot_leaves_the_health_check_to_the_next_start(
    tmp_path, monkeypatch
):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    entered, release = hold_snapshot(runtime, monkeypatch)
    try:
        await runtime.start()
        update = asyncio.create_task(runtime.install())
        await until(entered.is_set)
        await runtime.stop(operator=True)
        release.set()
        await update
        assert not runtime.running
        assert runtime.installed()["health_verified"] is False
        assert len(leftovers(runtime)) == 1  # the copy a rollback needs
        await runtime.start()
        assert runtime.installed()["health_verified"] is True
        assert leftovers(runtime) == []
    finally:
        release.set()
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_idle_shutdown_leaves_the_health_check_alone(tmp_path, monkeypatch):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    started = record_starts(runtime, monkeypatch)
    answered = hold_probe(runtime)
    runtime.configure_idle(1)
    try:
        await runtime.start()
        update = asyncio.create_task(runtime.install())
        await until(lambda: len(started) == 2)
        runtime._last_used -= 1000
        assert await runtime.stop_if_idle() is False
        answered.set()
        await update
        assert runtime.installed()["health_verified"] is True
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_an_answer_after_the_new_version_died_is_not_healthy(tmp_path):
    mock_release()
    runtime = runtime_fixture(tmp_path)

    async def answered_by_something_else():
        if runtime.installed()["tag"] != "v0":
            runtime._process.kill()
            await runtime._process.wait()
        return True

    runtime._ready_probe = answered_by_something_else
    try:
        with pytest.raises(SuwayomiRuntimeError, match="previous engine"):
            await runtime.install()
        assert runtime.installed()["tag"] == "v0"
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_a_failed_snapshot_leaves_no_partial_copy(tmp_path, monkeypatch):
    mock_release()
    runtime = runtime_fixture(tmp_path)

    def partial_copy(_home, destination, **_options):
        destination.mkdir()
        (destination / "database.fixture").write_text("old sch")
        raise OSError("disk full")

    monkeypatch.setattr("tankarr.suwayomi_runtime.shutil.copytree", partial_copy)
    try:
        await runtime.start()
        with pytest.raises(OSError, match="disk full"):
            await runtime.install()
        assert runtime.running
        assert runtime.installed()["tag"] == "v0"
        assert leftovers(runtime) == []
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
@respx.mock
async def test_an_update_does_not_copy_a_database_under_cleanup(tmp_path):
    mock_release()
    runtime = runtime_fixture(tmp_path)
    runtime._catalogue_cleanup = True
    try:
        with pytest.raises(SuwayomiRuntimeBusy):
            await runtime.install()
        assert runtime.installed()["tag"] == "v0"
        assert not runtime.update_failed_before("v9.9.9")
    finally:
        await runtime.aclose()


@pytest.mark.asyncio
async def test_automatic_updates_skip_a_failed_release_until_a_newer_one(
    tmp_path, monkeypatch
):
    from tankarr.app import create_app
    from tankarr.config import Settings
    from tests.test_performance import provision_library_identity

    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        suwayomi_enabled=True,
        suwayomi_mode="managed",
        suwayomi_auto_update=True,
    )
    provision_library_identity(settings)
    app = create_app(settings)
    runtime = app.state.suwayomi_runtime
    fake_installed(runtime.root)
    runtime._write_state({**runtime.installed(), "failed_update": "v2.0.10"})
    latest = "v2.0.10"
    installs = []

    async def check_update():
        return {"latest": latest, "update_available": True}

    async def install(*, channel):
        installs.append(latest)
        raise SuwayomiRuntimeError("fixture")

    async def not_ready(**_options):
        return False

    monkeypatch.setattr(runtime, "check_update", check_update)
    monkeypatch.setattr(runtime, "install", install)
    monkeypatch.setattr(runtime, "start", not_ready)
    monkeypatch.setattr(runtime, "wait_ready", not_ready)
    update_now = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", "") == "/api/system/suwayomi/update"
    )
    maintain = dict(
        zip(update_now.__code__.co_freevars, update_now.__closure__, strict=True)
    )["maintain_managed_suwayomi"].cell_contents
    try:
        result = await maintain()
        assert installs == []
        assert result["server"]["held"] == "this release failed its health check"
        await maintain(force=True)  # the operator's button
        assert installs == ["v2.0.10"]
        latest = "v2.0.11"
        await maintain()
        assert installs == ["v2.0.10", "v2.0.11"]
    finally:
        await runtime.aclose()
        app.state.database.close()
