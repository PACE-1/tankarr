from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tankarr.service import TankarrService
from tankarr.torrents import TorrentManager


def test_an_untagged_file_is_told_apart_only_where_numbering_restarts():
    claims = [
        ({"manga_id": "m", "volume": "2", "chapter": "1"}, Path("a")),
        ({"manga_id": "m", "volume": None, "chapter": "1"}, Path("b")),
    ]
    rows = [{"chapter": "1", "volume": "1"}, {"chapter": "1", "volume": "2"}]
    service = SimpleNamespace(
        database=SimpleNamespace(list_all_chapters=lambda _: rows)
    )
    assert TankarrService._one_book_is_unnamed(service, claims)
    del rows[0]
    assert not TankarrService._one_book_is_unnamed(service, claims)


def test_only_a_different_cover_is_set_aside(tmp_path: Path):
    source, destination = tmp_path / "new.jpg", tmp_path / "cover.jpg"
    source.write_bytes(b"new")
    destination.write_bytes(b"new")
    kept: list[list[Path]] = []
    service = SimpleNamespace(recycle_leftover_artwork=kept.append)
    TankarrService._keep_replaced_cover(service, source, destination)
    assert kept == []
    destination.write_bytes(b"mine")
    TankarrService._keep_replaced_cover(service, source, destination)
    assert kept == [[destination]]


@pytest.mark.asyncio
async def test_a_pack_with_files_left_over_keeps_them_on_disk():
    manager = SimpleNamespace(
        qbittorrent=SimpleNamespace(delete_torrent=AsyncMock()),
        database=SimpleNamespace(update_torrent_download=lambda *a, **k: {}),
    )
    job = {
        "id": 1,
        "info_hash": "hash",
        "language_evidence": {"import_decisions": {"skipped": [{"path": "x"}]}},
    }
    await TorrentManager._remove_from_client(manager, job, "removed")
    manager.qbittorrent.delete_torrent.assert_awaited_once_with(
        "hash", delete_files=False
    )
