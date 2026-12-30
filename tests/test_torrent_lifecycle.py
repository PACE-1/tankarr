from __future__ import annotations

import asyncio
import errno
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from tankarr.database import Database
from tankarr.error_text import failure_text
from tankarr.failures import stored_failure_blames_no_release
from tankarr.internet_archive import InternetArchiveError
from tankarr.qbittorrent import QBitTorrentError
from tankarr.torrents import TorrentManager
from tests.test_torrents import (
    FakeMetadata,
    FakeProwlarr,
    FakeQBitTorrent,
    FakeService,
    direct_release,
    seed,
)


@pytest.fixture
def manager(tmp_path):
    database = Database(tmp_path / "db.sqlite3")
    database.initialize()
    seed(database)
    service = FakeService(tmp_path)
    service.settings.torrent_auto_import = False
    value = TorrentManager(
        database,
        service,
        Mock(),
        FakeMetadata(),
        FakeProwlarr(),
        FakeQBitTorrent(tmp_path),
    )
    yield value
    database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("start_monitor", [False, True])
async def test_stop_waits_for_direct_download_cleanup_and_keeps_job_resumable(
    manager, start_monitor
):
    job = manager.database.create_torrent_download("kamui", direct_release())
    started, cleaning, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def download(_job):
        manager.database.update_torrent_download(job["id"], status="downloading")
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cleaning.set()
            await finish.wait()
            # The database must remain usable until stop returns.
            manager.database.get_torrent_download(job["id"])

    manager._direct_download = download
    manager._run = AsyncMock(side_effect=lambda: None)
    if start_monitor:
        await manager.start()
    manager._start_direct_download(job)
    await started.wait()
    child = manager._direct_tasks[job["id"]]
    stopping = asyncio.create_task(manager.stop())
    try:
        await asyncio.wait_for(cleaning.wait(), 2)
        assert not stopping.done()
        manager._start_direct_download({**job, "id": job["id"] + 1})
        assert len(manager._direct_tasks) == 1
    finally:
        finish.set()
        await stopping
    assert child.done()
    assert not manager._direct_tasks
    assert manager.database.get_torrent_download(job["id"])["status"] == "downloading"
    await manager.stop()


@pytest.mark.asyncio
@pytest.mark.parametrize("usenet", [False, True])
async def test_moved_category_is_quarantined_without_starving_other_downloads(
    manager, usenet
):
    from types import SimpleNamespace

    from tests.test_torrents import release

    database = manager.database
    good = database.create_torrent_download("kamui", release(info_hash="1" * 40))
    bad = database.create_torrent_download(
        "kamui", {**release(info_hash="2" * 40), "id": "second-release"}
    )
    calls = []

    async def state(identifier):
        calls.append(identifier)
        foreign = identifier == ("bad-nzo" if usenet else bad["info_hash"])
        return {
            "where": "queue",
            "category": "other" if foreign else "tankarr",
            "status": "Downloading",
            "state": "downloading",
            "percentage": "50",
            "progress": 0.5,
        }

    if usenet:
        for job, identifier in ((good, "good-nzo"), (bad, "bad-nzo")):
            database.set_torrent_download_protocol(job["id"], "usenet")
            database.update_torrent_download(job["id"], client_id=identifier)
        manager.sabnzbd = SimpleNamespace(
            configured=True, job_state=state, delete=AsyncMock()
        )
    else:
        manager.qbittorrent.torrent_info = state
    await manager.poll_once()
    assert database.get_torrent_download(good["id"])["status"] == "downloading"
    assert database.get_torrent_download(good["id"])["progress"] == 0.5
    quarantined = database.get_torrent_download(bad["id"])
    assert quarantined["status"] == "failed"
    assert quarantined["qbit_state"] == "outside_category"
    assert "outside Tankarr" in quarantined["message"]
    calls.clear()
    await manager.poll_once()
    assert calls == ["good-nzo" if usenet else good["info_hash"]]
    assert not manager.qbittorrent.deleted
    if usenet:
        manager.sabnzbd.delete.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Failed", "Completed", "Downloading", None])
async def test_sab_retry_resubmits_failed_history_and_preserves_existing_success(
    manager, status
):
    from types import SimpleNamespace

    from tests.test_torrents import usenet_release

    job = manager.database.create_torrent_download("kamui", usenet_release())
    manager.database.set_torrent_download_protocol(job["id"], "usenet")
    manager.database.update_torrent_download(
        job["id"], status="failed", client_id="old-nzo"
    )
    state = (
        None
        if status is None
        else {
            "where": "queue" if status == "Downloading" else "history",
            "category": "tankarr",
            "status": status,
        }
    )
    manager.sabnzbd = SimpleNamespace(
        configured=True,
        job_state=AsyncMock(return_value=state),
        add_nzb_url=AsyncMock(return_value="new-nzo"),
    )
    retried = await manager.retry(job["id"])
    assert retried["status"] != "failed"
    if status in {"Failed", None}:
        manager.sabnzbd.add_nzb_url.assert_awaited_once()
        assert retried["client_id"] == "new-nzo"
        assert retried["status"] == "queued"
    else:
        manager.sabnzbd.add_nzb_url.assert_not_awaited()
        assert retried["client_id"] == "old-nzo"


@pytest.mark.asyncio
async def test_sab_retry_does_not_readd_a_foreign_category(manager):
    from types import SimpleNamespace

    from tankarr.sabnzbd import SABnzbdError
    from tests.test_torrents import usenet_release

    job = manager.database.create_torrent_download("kamui", usenet_release())
    manager.database.set_torrent_download_protocol(job["id"], "usenet")
    manager.database.update_torrent_download(
        job["id"], status="failed", client_id="old-nzo"
    )
    manager.sabnzbd = SimpleNamespace(
        configured=True,
        job_state=AsyncMock(
            return_value={"where": "history", "category": "other", "status": "Failed"}
        ),
        add_nzb_url=AsyncMock(),
    )
    with pytest.raises(SABnzbdError, match="outside Tankarr"):
        await manager.retry(job["id"])
    manager.sabnzbd.add_nzb_url.assert_not_awaited()
    assert manager.database.get_torrent_download(job["id"])["status"] == "failed"


def imported_history(database, *, manga_id="kamui", count=401):
    from tests.test_torrents import release

    rows = []
    for index in range(count):
        job = database.create_torrent_download(
            manga_id,
            {**release(info_hash=f"{index + 1:040x}"), "id": f"release-{index}"},
        )
        rows.append(
            database.update_torrent_download(
                job["id"], status="imported", qbit_state="uploading"
            )
        )
    return rows


@pytest.mark.asyncio
async def test_seeding_cleanup_visits_all_retained_pages_and_skips_removed_history(
    manager,
):
    manager.service.settings.torrent_completed_action = "remove_when_seeded"
    rows = imported_history(manager.database)
    for row in rows[200:]:
        manager.database.update_torrent_download(row["id"], qbit_state="removed")
    # Keep more than one page of eligible rows ahead of the oldest one too.
    for row in rows[201:]:
        manager.database.update_torrent_download(row["id"], qbit_state="uploading")
    calls = []

    async def state(info_hash):
        calls.append(info_hash)
        return {
            "category": "tankarr",
            "state": "stoppedUP" if info_hash == rows[0]["info_hash"] else "uploading",
        }

    manager.qbittorrent.torrent_info = state
    assert await manager._finish_seeded() == 1
    assert len(calls) == 400
    assert (
        manager.database.get_torrent_download(rows[0]["id"])["qbit_state"] == "removed"
    )
    assert rows[200]["info_hash"] not in calls


@pytest.mark.asyncio
async def test_seeding_cleanup_isolates_foreign_categories(manager):
    manager.service.settings.torrent_completed_action = "remove_when_seeded"
    good, foreign = imported_history(manager.database, count=2)

    async def state(info_hash):
        return {
            "category": "other" if info_hash == foreign["info_hash"] else "tankarr",
            "state": "stoppedUP",
        }

    manager.qbittorrent.torrent_info = state
    assert await manager._finish_seeded() == 1
    assert manager.qbittorrent.deleted == [(good["info_hash"], True)]
    assert manager.database.get_torrent_download(foreign["id"])["status"] == "imported"


def test_cleanup_pagination_does_not_skip_rows_removed_during_iteration(manager):
    rows = imported_history(manager.database)
    visited = []
    for row in manager.database.iter_torrent_cleanup():
        visited.append(row["id"])
        manager.database.update_torrent_download(row["id"], qbit_state="removed")
    assert visited == [row["id"] for row in reversed(rows)]
    assert list(manager.database.iter_torrent_cleanup()) == []


class CountingQBitTorrent:
    """Answers batched lookups and records each request's hashes."""

    def __init__(self, states):
        self.states = states
        self.requests: list[list[str]] = []

    async def torrents_info(self, hashes):
        hashes = list(hashes)
        self.requests.append(hashes)
        return {
            value: list(self.states[value]) for value in hashes if value in self.states
        }


@pytest.mark.asyncio
async def test_torrent_states_fetch_a_pass_in_one_request():
    import tankarr.torrents as torrents_module

    a, b, c = "a" * 40, "b" * 40, "c" * 40
    client = CountingQBitTorrent(
        {a: [{"hash": a}], c: [{"hash": c}, {"hash": c.upper()}]}
    )
    states = torrents_module._TorrentStates(client, [a, b.upper(), c])
    assert await states.get(a.upper()) == {"hash": a}
    assert await states.get(b) is None
    with pytest.raises(QBitTorrentError, match="duplicate"):
        await states.get(c)
    assert client.requests == [[a, b, c]]
    # Once the answer is old, the hashes still to visit are asked again.
    later = torrents_module._TorrentStates(client, [a, b, c], max_age=5)
    assert await later.get(a) == {"hash": a}
    later.fetched_at -= 6
    assert await later.get(b) is None
    assert client.requests[1:] == [[a, b, c], [b, c]]


@pytest.mark.asyncio
async def test_seeding_cleanup_asks_qbittorrent_once_per_batch(manager):
    manager.service.settings.torrent_completed_action = "remove_when_seeded"
    rows = imported_history(manager.database, count=3)
    client = CountingQBitTorrent(
        {
            rows[0]["info_hash"]: [
                {
                    "hash": rows[0]["info_hash"],
                    "category": "tankarr",
                    "state": "stoppedUP",
                }
            ],
            rows[1]["info_hash"]: [
                {
                    "hash": rows[1]["info_hash"],
                    "category": "tankarr",
                    "state": "uploading",
                }
            ],
        }
    )
    client.delete_torrent = AsyncMock()
    manager.qbittorrent = client
    assert await manager._finish_seeded() == 1
    assert len(client.requests) == 1
    assert sorted(client.requests[0]) == sorted(row["info_hash"] for row in rows)
    client.delete_torrent.assert_awaited_once_with(
        rows[0]["info_hash"], delete_files=True
    )
    # The torrent qBittorrent no longer knows is recorded as removed.
    assert (
        manager.database.get_torrent_download(rows[2]["id"])["qbit_state"] == "removed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("again", [False, True])
@pytest.mark.parametrize("usenet", [False, True])
async def test_the_poll_leaves_a_release_on_its_way_to_the_client_alone(
    manager, usenet, again
):
    from tests.test_torrents import release, usenet_release

    database = manager.database
    item = usenet_release() if usenet else release()
    job = database.create_torrent_download("kamui", item)
    if again:  # an earlier try left the state of its own download behind
        database.update_torrent_download(
            job["id"], status="failed", qbit_state="removed", client_id="old-nzo"
        )
        job = database.create_torrent_download("kamui", item)
        assert (job["qbit_state"], job["client_id"]) == (None, None)
    sending, answer = asyncio.Event(), asyncio.Event()

    async def add(*_args, **_values):
        sending.set()
        await answer.wait()
        manager.qbittorrent.current = {
            "category": "tankarr",
            "state": "downloading",
            "progress": 0.1,
        }
        return "nzo-1"

    manager._add_release = add
    manager.qbittorrent.wait_for_torrent = manager.qbittorrent.torrent_info
    manager.sabnzbd = Mock(configured=True, add_nzb_url=add)
    manager.sabnzbd.job_state = AsyncMock(return_value=None)
    handing_over = asyncio.create_task(manager.hand_over(job, item))
    await sending.wait()

    await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] == "adding"

    answer.set()
    done = await handing_over
    assert done["status"] == ("queued" if usenet else "downloading")
    assert not manager._handing_over


@pytest.mark.asyncio
@pytest.mark.parametrize("usenet", [False, True])
async def test_a_hand_over_that_ends_during_the_poll_is_not_a_failure(manager, usenet):
    from tests.test_torrents import release, usenet_release

    database = manager.database
    item = usenet_release() if usenet else release()
    job = database.create_torrent_download("kamui", item)
    if usenet:
        database.set_torrent_download_protocol(job["id"], "usenet")
        job = database.get_torrent_download(job["id"])
        manager.sabnzbd = Mock(configured=True)
        database.update_torrent_download(job["id"], status="queued", client_id="nzo-1")
        assert await manager._poll_usenet(job) is None
    else:

        async def outdated_answer(_info_hash):
            database.update_torrent_download(
                job["id"], status="downloading", qbit_state="downloading"
            )

        manager.qbittorrent.torrent_info = outdated_answer
        await manager.poll_once()
    assert database.get_torrent_download(job["id"])["status"] != "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("usenet", [False, True])
async def test_a_hand_over_cut_off_by_a_restart_is_a_local_fault(manager, usenet):
    from tests.test_torrents import release, usenet_release

    database = manager.database
    item = usenet_release() if usenet else release()
    job = database.create_torrent_download("kamui", item)
    if usenet:
        database.set_torrent_download_protocol(job["id"], "usenet")
        manager.sabnzbd = Mock(configured=True)
    await manager.poll_once()
    failed = database.get_torrent_download(job["id"])
    assert (failed["status"], failed["failure_scope"]) == ("failed", "local")
    assert "Interrupted before" in failed["message"]


@pytest.mark.parametrize("name", ["Kamui Volumes 1-23", "Kamui Vols. 01-23"])
def test_a_pack_on_its_way_holds_all_its_books(manager, name):
    from tankarr.torrent_utils import release_number_hints
    from tests.test_torrents import release

    volume, chapter = release_number_hints(name)
    manager.database.create_torrent_download(
        "kamui", {**release(), "title": name, "volume": volume, "chapter": chapter}
    )
    assert manager.database.pending_book_volumes(["kamui"]) == {
        "kamui": set(range(1, 24))
    }


@pytest.mark.asyncio
async def test_a_web_page_from_sabnzbd_does_not_stop_the_poll(manager):
    import httpx

    from tankarr.sabnzbd import SABnzbdClient
    from tests.test_torrents import release, usenet_release

    database = manager.database
    torrent = database.create_torrent_download("kamui", release(info_hash="1" * 40))
    usenet = database.create_torrent_download(
        "kamui", {**usenet_release(), "id": "usenet-release"}
    )
    database.set_torrent_download_protocol(usenet["id"], "usenet")
    database.update_torrent_download(usenet["id"], client_id="nzo")
    manager.settings.sabnzbd_url = "http://sabnzbd.test"
    manager.settings.sabnzbd_api_key = "fixture-key"
    manager.sabnzbd = SABnzbdClient(manager.settings)
    manager.sabnzbd._http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(200, text="<html>Sign in</html>")
        )
    )
    manager.qbittorrent.torrent_info = AsyncMock(
        return_value={"category": "tankarr", "state": "downloading", "progress": 0.5}
    )
    try:
        await manager.poll_once()
    finally:
        await manager.sabnzbd.aclose()
    assert database.get_torrent_download(torrent["id"])["status"] == "downloading"
    waiting = database.get_torrent_download(usenet["id"])
    assert waiting["status"] != "failed"
    assert waiting["message"] == "SABnzbd did not answer with JSON"


@pytest.mark.asyncio
async def test_an_unexpected_error_of_one_download_does_not_stop_the_others(manager):
    from tests.test_torrents import release

    database = manager.database
    jobs = [
        database.create_torrent_download(
            "kamui", {**release(info_hash=digit * 40), "id": f"release-{digit}"}
        )
        for digit in "123"
    ]
    record = manager._record_qbit_state

    def failing(job, current):
        if job["id"] == jobs[1]["id"]:
            raise TypeError("injected")
        return record(job, current)

    manager._record_qbit_state = failing
    manager.qbittorrent.torrent_info = AsyncMock(
        return_value={"category": "tankarr", "state": "downloading", "progress": 0.5}
    )
    # The pass is still reported as failed.
    with pytest.raises(TypeError, match="injected"):
        await manager.poll_once()
    assert [database.get_torrent_download(job["id"])["status"] for job in jobs] == [
        "downloading",
        "adding",
        "downloading",
    ]


@pytest.mark.parametrize(
    ("error", "scope", "said"),
    [
        (httpx.ReadTimeout(""), "service", ("did not answer in time", "press Retry")),
        (httpx.ConnectError(""), "service", ("cannot be reached", "press Retry")),
        (httpx.RemoteProtocolError(""), "service", ("cut off", "press Retry")),
        (
            InternetArchiveError("archive.org answered HTTP 404"),
            "",
            ("HTTP 404", "another release"),
        ),
        (OSError(errno.ENOSPC, "No space left on device"), "local", ("on the host",)),
    ],
    ids=lambda value: type(value).__name__,
)
async def test_a_failed_archive_download_says_why_and_what_to_do(
    manager, error, scope, said
):
    job = manager.database.create_torrent_download("kamui", direct_release())
    manager.internet_archive = Mock(download=AsyncMock(side_effect=error))
    manager.service.note_local_fault = Mock()
    await manager._direct_download(job)
    failed = manager.database.get_torrent_download(job["id"])
    assert (failed["status"], failed["failure_scope"] or "") == ("failed", scope)
    # The type stays in front: stored failures are told apart by it.
    assert failed["message"].startswith(f"{type(error).__name__}: ")
    for words in said:
        assert words in failed["message"]


def test_no_error_is_without_a_text():
    for error in (httpx.ReadTimeout(""), TimeoutError(), ConnectionResetError()):
        text = failure_text(error)
        assert text.startswith(f"{type(error).__name__}: ") and len(text) > 40
        assert stored_failure_blames_no_release(text) or isinstance(
            error, ConnectionResetError
        )
    assert "no reason was given" in failure_text(RuntimeError(" "))
    # What an error does say is left as it is.
    assert failure_text(ValueError("bad page 3")) == "ValueError: bad page 3"
