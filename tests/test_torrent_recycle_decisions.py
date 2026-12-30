from pathlib import Path

import pytest

from tankarr.app import _torrent_review_reason
from tankarr.database import Database
from tankarr.download_recycle import BIN_NAME
from tankarr.importer import LanguageReviewRequired
from tankarr.internet_archive import PROTOCOL as DIRECT_PROTOCOL
from tankarr.torrents import TorrentManager
from tests.test_torrents import (
    FakeMetadata,
    FakeProwlarr,
    FakeQBitTorrent,
    FakeService,
    SuccessfulImporter,
    refusal_context,
    release,
    seed,
)


def legacy_context(tmp_path, qbit_cls=FakeQBitTorrent):
    """A torrent_download row the pre-existing recycle sweep left pending."""
    database = Database(tmp_path / "db.sqlite3")
    database.initialize()
    seed(database)
    job = database.create_torrent_download("kamui", release())
    content = tmp_path / "download"
    content.mkdir()
    (content / "v1.cbz").write_bytes(b"retained bytes")
    qbit = qbit_cls(content)
    manager = TorrentManager(
        database,
        FakeService(tmp_path),
        SuccessfulImporter(),
        FakeMetadata(),
        FakeProwlarr(),
        qbit,
    )
    legacy = database.update_torrent_download(
        job["id"],
        status="failed",
        qbit_state="recycle_pending",
        content_path=content,
        language_evidence={"payload_retirement_key": "a" * 32},
    )
    return database, manager, qbit, legacy, content


@pytest.mark.asyncio
async def test_client_failure_preserves_payload_and_next_poll_retries(
    tmp_path, monkeypatch
):
    database, manager, qbit, job, content = legacy_context(tmp_path)
    original = qbit.delete_torrent

    async def unavailable(*args, **kwargs):
        raise OSError("client temporarily unavailable")

    monkeypatch.setattr(qbit, "delete_torrent", unavailable)
    failed = await manager._recycle_rejected_payload(job)
    assert failed["qbit_state"] == "recycle_pending"
    assert (content / "v1.cbz").read_bytes() == b"retained bytes"
    monkeypatch.setattr(qbit, "delete_torrent", original)
    await manager.poll_once()
    completed = database.get_torrent_download(job["id"])
    assert completed["qbit_state"] == "removed"
    retired = Path(completed["language_evidence"]["retired_payload"])
    assert (retired / "v1.cbz").read_bytes() == b"retained bytes"
    assert not content.exists()
    assert qbit.deleted == [(job["info_hash"], False)]


@pytest.mark.asyncio
async def test_shared_payload_is_neither_detached_nor_moved(tmp_path):
    database, manager, qbit, job, content = legacy_context(tmp_path)
    second = database.create_torrent_download(
        "kamui", {**release(info_hash="a" * 40), "id": "another-pack"}
    )
    database.update_torrent_download(second["id"], content_path=content / "v1.cbz")
    # Safety checks read the ledger directly, not the paginated UI listing.
    failed = await manager._recycle_rejected_payload(job)
    assert failed["qbit_state"] == "recycle_pending"
    assert content.exists() and not qbit.deleted


@pytest.mark.asyncio
async def test_successful_partial_pack_persists_import_and_skip_decisions(tmp_path):
    database, manager, qbit, job, content = legacy_context(tmp_path)

    class PartialImporter:
        async def import_torrent_download(self, job, content, **options):
            assert options["automatic_decision"] and options["skip_unnumbered"]
            assert not options["confirm_language"]
            return {
                "books": 1,
                "paths": ["library/v12.cbz"],
                "already_owned": 14,
                "already_owned_paths": ["v01.cbz"],
                "skipped_paths": ["extras.cbz"],
                "skip_decisions": [{"path": "extras.cbz", "reason": "unnumbered"}],
                "language_evidence": {"verdict": "confirmed"},
            }

    manager.importer = PartialImporter()
    result = await manager._import(job, {}, confirm_language=False)
    assert result["status"] == "imported"
    assert "Imported 1" in result["message"] and "skipped 14" in result["message"]
    assert "1 file(s) need a volume or chapter number" in result["message"]
    assert result["language_evidence"]["import_decisions"] == {
        "imported_paths": ["library/v12.cbz"],
        "already_owned_paths": ["v01.cbz"],
        "skipped": [{"path": "extras.cbz", "reason": "unnumbered"}],
    }
    assert content.exists() and not qbit.deleted


@pytest.mark.asyncio
async def test_new_attempt_of_same_job_recycles_its_own_payload(tmp_path):
    database, manager, qbit, job, content = legacy_context(tmp_path)
    first = await manager._recycle_rejected_payload(job)
    first_path = Path(first["language_evidence"]["retired_payload"])
    database.retry_torrent_download(job["id"])
    content.mkdir()
    (content / "v1.cbz").write_bytes(b"second attempt")
    next_job = database.update_torrent_download(
        job["id"],
        status="failed",
        qbit_state="recycle_pending",
        language_evidence={"payload_retirement_key": "c" * 32},
    )
    second = await manager._recycle_rejected_payload(next_job)
    second_path = Path(second["language_evidence"]["retired_payload"])
    assert first_path != second_path
    assert (first_path / "v1.cbz").read_bytes() == b"retained bytes"
    assert (second_path / "v1.cbz").read_bytes() == b"second attempt"
    assert second["qbit_state"] == "removed" and not content.exists()


@pytest.mark.asyncio
async def test_misconfigured_download_root_cannot_retire_library(tmp_path):
    database, manager, qbit, job, content = legacy_context(tmp_path)
    manager.settings.library_dir = content
    failed = await manager._recycle_rejected_payload(job)
    assert failed["qbit_state"] == "recycle_pending"
    assert (content / "v1.cbz").read_bytes() == b"retained bytes"
    assert not qbit.deleted


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "action,protocol",
    [
        ("seed", "torrent"),
        ("remove_after_import", "torrent"),
        ("remove_when_seeded", "torrent"),
        ("remove_after_import", "usenet"),
        ("remove_when_seeded", "usenet"),
        ("remove_after_import", DIRECT_PROTOCOL),
        ("remove_when_seeded", DIRECT_PROTOCOL),
    ],
)
async def test_refusal_completed_action_matrix(tmp_path, action, protocol):
    """A refused import follows torrent_completed_action: seed keeps the client
    entry and payload for review, remove_when_seeded keeps a torrent seeding
    until the sweep reaps it, and every other combination (remove_after_import,
    plus remove_when_seeded for the protocols the seeding sweep cannot watch)
    detaches the client entry without deleting files and moves the payload to
    the recycle bin, where the retention days apply."""
    database, manager, qbit, job, content = refusal_context(tmp_path, action, protocol)
    bin_root = manager.direct_download_dir if protocol == DIRECT_PROTOCOL else tmp_path

    refused = await manager._refuse_import(
        job, content, "Import refused: language conflict"
    )

    assert refused["status"] == "failed"
    assert "language conflict" in refused["message"]
    if action == "seed":
        assert refused["qbit_state"] == "review_required"
        assert qbit.deleted == []
        assert (content / "v1.cbz").read_bytes() == b"refused bytes"
        assert "retired_payload" not in refused["language_evidence"]
        assert not (bin_root / BIN_NAME).exists()
    elif action == "remove_when_seeded" and protocol == "torrent":
        assert refused["qbit_state"] == "seeding"
        assert qbit.deleted == []
        assert (content / "v1.cbz").read_bytes() == b"refused bytes"
        assert "retired_payload" not in refused["language_evidence"]
        assert not (bin_root / BIN_NAME).exists()
    else:
        if protocol == "usenet":
            assert manager.sabnzbd.deleted == [("SABnzbd_nzo_1", False)]
        elif protocol == "torrent":
            assert qbit.deleted == [(job["info_hash"], False)]
        else:
            assert qbit.deleted == []
        assert refused["qbit_state"] == "removed"
        assert not content.exists()
        retired = Path(refused["language_evidence"]["retired_payload"])
        recycle_bin = bin_root / BIN_NAME
        assert retired.is_relative_to(recycle_bin)
        assert (retired / "v1.cbz").read_bytes() == b"refused bytes"
        assert any(entry.suffix == ".json" for entry in recycle_bin.iterdir())


@pytest.mark.asyncio
async def test_refused_seeding_jobs_are_queried_at_sql_level(tmp_path):
    database, manager, qbit, job, content = refusal_context(
        tmp_path, "remove_when_seeded"
    )
    refused = await manager._refuse_import(
        job, content, "Import refused: language conflict"
    )
    plain = database.create_torrent_download(
        "kamui", {**release(info_hash="e" * 40), "id": "plain-failed"}
    )
    database.update_torrent_download(
        plain["id"], status="failed", qbit_state="review_required"
    )

    seeding = database.list_torrent_downloads(
        statuses=("failed",),
        exclude_removed=True,
        qbit_state="seeding",
    )

    assert [row["id"] for row in seeding] == [refused["id"]]
    cleanup_ids = [row["id"] for row in database.iter_torrent_cleanup()]
    assert refused["id"] in cleanup_ids
    assert plain["id"] not in cleanup_ids


@pytest.mark.asyncio
async def test_refused_remove_when_seeded_is_reaped_by_the_seeding_sweep(
    tmp_path,
):
    """A refused download kept seeding under remove_when_seeded is visited by
    the same _finish_seeded loop as imported torrents."""
    database, manager, qbit, job, content = refusal_context(
        tmp_path, "remove_when_seeded"
    )
    refused = await manager._refuse_import(
        job, content, "Import refused: language conflict"
    )
    assert refused["qbit_state"] == "seeding"

    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "uploading",
        "progress": 1,
    }
    assert await manager._finish_seeded() == 0
    assert qbit.deleted == []
    assert (content / "v1.cbz").read_bytes() == b"refused bytes"

    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "stoppedUP",
        "progress": 1,
    }
    assert await manager._finish_seeded() == 1
    assert qbit.deleted == [(job["info_hash"], True)]
    assert not content.exists()
    reaped = database.get_torrent_download(job["id"])
    assert reaped["qbit_state"] == "removed"
    assert reaped["status"] == "failed"
    assert not (tmp_path / BIN_NAME).exists()
    # The seeding sweep does not pick the reaped row up again.
    assert await manager._finish_seeded() == 0


class DoubtfulImporter(SuccessfulImporter):
    """A wordless book: OCR says nothing until a person confirms it."""

    verdict = "review"

    async def import_torrent_download(self, job, content, **options):
        if options["confirm_language"]:
            return await super().import_torrent_download(job, content, **options)
        raise LanguageReviewRequired(
            {
                "verdict": "review",
                "ocr": [{"automatic_decision": {"verdict": self.verdict}}],
            }
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["torrent", "usenet", DIRECT_PROTOCOL])
@pytest.mark.parametrize(
    "action", ["seed", "remove_after_import", "remove_when_seeded"]
)
async def test_a_language_doubt_keeps_the_download_and_stops_the_search(
    tmp_path, action, protocol
):
    database, manager, qbit, job, content = refusal_context(tmp_path, action, protocol)
    manager.importer = DoubtfulImporter()
    database.update_torrent_download(job["id"], content_path=content)
    slots = {int(value) for value in str(job["volume_hint"]).split("-")}

    held = await manager._import(
        database.get_torrent_download(job["id"]), {}, confirm_language=False
    )

    assert held["status"] == "failed"
    assert _torrent_review_reason(held) == "language"
    assert (content / "v1.cbz").read_bytes() == b"refused bytes"
    assert qbit.deleted == []
    assert database.list_release_blocklist() == []
    assert slots <= database.pending_book_volumes(["kamui"])["kamui"]
    # A file nobody has answered for is not cleaned up after seeding.
    assert held["id"] not in [row["id"] for row in database.iter_torrent_cleanup()]

    imported = await manager._import(held, {}, confirm_language=True)
    assert imported["status"] == "imported"
    assert database.pending_book_volumes(["kamui"]) == {}


@pytest.mark.asyncio
async def test_a_held_chapter_is_not_searched_again(tmp_path):
    database, manager, _qbit, job, content = refusal_context(tmp_path, "seed")
    manager.importer = DoubtfulImporter()
    with database.connect() as connection:
        connection.execute(
            "UPDATE torrent_download SET volume_hint=NULL, chapter_hint='4'"
        )
    database.update_torrent_download(job["id"], content_path=content)
    await manager._import(
        database.get_torrent_download(job["id"]), {}, confirm_language=False
    )
    assert database.pending_chapters("kamui") == {"4"}


@pytest.mark.asyncio
async def test_removing_a_held_download_blocks_it_and_frees_the_slot(tmp_path):
    database, manager, _qbit, job, content = refusal_context(tmp_path, "seed")
    manager.importer = DoubtfulImporter()
    database.update_torrent_download(job["id"], content_path=content)
    await manager._import(
        database.get_torrent_download(job["id"]), {}, confirm_language=False
    )
    await manager.discard(job["id"])
    assert database.pending_book_volumes(["kamui"]) == {}
    (blocked,) = database.list_release_blocklist()
    assert blocked["info_hash"] == job["info_hash"]


@pytest.mark.asyncio
async def test_foreign_pages_are_still_refused_and_the_search_goes_on(tmp_path):
    database, manager, _qbit, job, content = refusal_context(
        tmp_path, "remove_after_import"
    )
    manager.importer = DoubtfulImporter()
    manager.importer.verdict = "refused"
    database.update_torrent_download(job["id"], content_path=content)
    refused = await manager._import(
        database.get_torrent_download(job["id"]), {}, confirm_language=False
    )
    assert "conflict with the series language" in refused["message"]
    assert database.pending_book_volumes(["kamui"]) == {}
    assert len(database.list_release_blocklist()) == 1
    assert not content.exists()
