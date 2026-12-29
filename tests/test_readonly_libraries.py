"""Read-only libraries: an existing collection adopted in place.

The safety criteria are checked against the files themselves: path, bytes
(SHA-256), inode, size, modification time, permissions and format of every
entry under the root stay exactly as they were, and nothing is copied into
the managed library.
"""

from __future__ import annotations

import hashlib
import os
import stat
import struct
import tempfile
import time
import zipfile
import zlib
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import AdoptedFileProtected, Database
from tankarr.importer import _rar_list, pdf_tools_available, rar_tool
from tests.test_app_e2e import MB_URL, catalogue_payload
from tests.test_importer import (
    PNG,
    make_pdf,
    make_volume_zip,
    provision_library_identity,
    wait_until_ready,
)


def build_collection(root: Path) -> None:
    """A collection organised by someone else, with the usual mess in it."""

    make_volume_zip(root / "Example Saga" / "Example Saga v01.cbz")
    make_volume_zip(root / "Example Saga" / "Example Saga v02.zip", pages=4)
    (root / "Example Saga" / "notes.epub").write_bytes(b"PK\x03\x04not-a-comic")
    (root / "Example Saga" / "cover.jpg").write_bytes(PNG)
    empty = root / "Example Saga" / "Example Saga v09.cbz"
    with zipfile.ZipFile(empty, "w") as archive:
        archive.writestr("readme.txt", "no pages")
    pages = root / "Folder Tale" / "Vol 03"
    pages.mkdir(parents=True)
    for index in range(1, 4):
        (pages / f"{index:03d}.png").write_bytes(PNG)
    make_volume_zip(root / "Twin Titles" / "Twin Titles v01.cbz")
    make_volume_zip(root / "Twin Titles" / "Twin Titles v01 (alt scan).cbz")
    make_volume_zip(root / "Twin Titles" / "Twin Titles v02.cbz")
    make_volume_zip(root / "Loose" / "Loose c001.cbz")


def snapshot(root: Path) -> dict[str, tuple]:
    """Everything the safety criteria promise to keep, for every entry."""

    entries: dict[str, tuple] = {}
    for path in sorted([root, *root.rglob("*")]):
        info = path.lstat()
        relative = path.relative_to(root).as_posix()
        if stat.S_ISDIR(info.st_mode):
            entries[relative] = (
                "dir",
                info.st_ino,
                info.st_mtime_ns,
                stat.S_IMODE(info.st_mode),
                tuple(sorted(child.name for child in path.iterdir())),
            )
        else:
            data = path.read_bytes()
            entries[relative] = (
                "file",
                hashlib.sha256(data).hexdigest(),
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
                stat.S_IMODE(info.st_mode),
                data[:4],
            )
    return entries


def make_read_only(root: Path) -> None:
    for path in sorted(root.rglob("*"), key=lambda item: -len(item.parts)):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


def make_writable(root: Path) -> None:
    root.chmod(0o755)
    for path in root.rglob("*"):
        path.chmod(0o755 if path.is_dir() else 0o644)


def managed_files(library: Path) -> set[str]:
    return {
        path.relative_to(library).as_posix()
        for path in library.rglob("*")
        if path.is_file() and path.name != ".tankarr-library-id"
    }


@pytest.fixture
def app_settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
    )
    provision_library_identity(settings)
    return settings


def add_series(database: Database, manga_id: str, title: str, mode: str) -> None:
    database.upsert_manga(
        {
            "id": manga_id,
            "provider": "catalogue",
            "title": title,
            "description": "",
            "authors": [],
            "original_language": "ja",
        },
        "en",
        mode,
    )


def volume_release(manga_id: str, volume: int) -> dict:
    return {
        "id": f"{manga_id}-offer-{volume}",
        "chapter": None,
        "volume": str(volume),
        "release_unit": "volume",
        "title": f"Volume {volume}",
        "language": "en",
        "provider": "prowlarr",
        "groups": [],
        "publish_at": None,
        "source_url": f"https://indexer.example/{manga_id}/{volume}",
    }


def test_preview_reports_books_duplicates_unresolved_and_unsupported(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    build_collection(collection)
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        # Two editions of one work: the preview must not pick either.
        add_series(database, "twin-a", "Twin Titles", "none")
        add_series(database, "twin-b", "Twin Titles", "none")
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        assert root["available"] is True
        assert root["volumes"] == 0

        preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()

    groups = {group["title"]: group for group in preview["groups"]}
    saga = groups["Example Saga"]
    assert saga["mapping"] == "new"
    assert [
        (book["volume"], book["status"], book["format"]) for book in saga["books"]
    ] == [
        ("1", "new", "zip"),
        ("2", "new", "zip"),
    ]
    folder = groups["Folder Tale"]
    assert [
        (book["volume"], book["kind"], book["format"]) for book in folder["books"]
    ] == [("3", "folder", "folder")]
    twins = groups["Twin Titles"]
    assert twins["mapping"] == "ambiguous"
    assert twins["suggested_manga_id"] is None
    assert {item["id"] for item in twins["candidates"]} == {"twin-a", "twin-b"}
    assert twins["duplicates"] == [
        {
            "volume": "1",
            "paths": [
                "Twin Titles/Twin Titles v01 (alt scan).cbz",
                "Twin Titles/Twin Titles v01.cbz",
            ],
            "reason": "Several files claim this volume; none is adopted until one remains",
        }
    ]
    assert [book["status"] for book in twins["books"]] == [
        "duplicate",
        "duplicate",
        "new",
    ]
    # A loose chapter file is a book of its own, keyed by chapter number.
    assert [
        (book["unit"], book["chapter"], book["status"])
        for book in groups["Loose"]["books"]
    ] == [("chapter", "1", "new")]
    assert groups["Loose"]["unresolved"] == []
    unsupported = {item["path"]: item["reason"] for item in preview["unsupported"]}
    assert unsupported == {
        "Example Saga/Example Saga v09.cbz": "No pages found in this file",
        "Example Saga/notes.epub": "Unsupported format: .epub",
    }
    assert preview["summary"]["volumes"] == 6
    assert preview["summary"]["chapters"] == 1
    assert preview["summary"]["ambiguous"] == 1
    assert preview["summary"]["duplicates"] == 2
    assert preview["summary"]["unsupported"] == 2


def test_adoption_never_changes_a_read_only_root(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    build_collection(collection)
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            library_before = managed_files(app_settings.library_dir)
            root = client.post(
                "/api/readonly-libraries",
                json={"path": str(collection), "label": "Shelf"},
            ).json()
            if os.geteuid() != 0:
                assert root["writable"] is False
            preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            keys = {group["title"]: group["key"] for group in preview["groups"]}

            adopted = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": keys["Example Saga"],
                            "new_series": {"title": "Example Saga", "language": "en"},
                        },
                        {
                            "key": keys["Folder Tale"],
                            "new_series": {"title": "Folder Tale", "language": "en"},
                        },
                        {
                            "key": keys["Loose"],
                            "new_series": {"title": "Loose", "language": "en"},
                        },
                    ]
                },
            )
            assert adopted.status_code == 200, adopted.text
            result = adopted.json()
            assert result["registered"] == 4
            assert result["errors"] == []
            saga_id = next(
                item["manga_id"]
                for item in result["series"]
                if item["title"] == "Example Saga"
            )

            # The same request again registers nothing new.
            again = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {"key": keys["Example Saga"], "target_manga_id": saga_id},
                    ]
                },
            ).json()
            assert again["registered"] == 0
            assert again["unchanged"] == 2
            rescan = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            saga = next(g for g in rescan["groups"] if g["title"] == "Example Saga")
            assert saga["mapping"] == "registered"
            assert {book["status"] for book in saga["books"]} == {"registered"}

            database: Database = client.app.state.database
            series = database.get_manga(saga_id)
            assert series["monitor_mode"] == "none"
            assert not series["monitored"]
            owned = [
                chapter
                for chapter in database.list_all_chapters(saga_id)
                if chapter["downloaded"]
            ]
            assert sorted(chapter["volume"] for chapter in owned) == ["1", "2"]
            assert all(chapter["library_path"] is None for chapter in owned)
            with database.connect() as connection:
                assert (
                    connection.execute("SELECT COUNT(*) FROM download_job").fetchone()[
                        0
                    ]
                    == 0
                )

            volumes = client.get(f"/api/manga/{saga_id}/adopted-volumes").json()[
                "volumes"
            ]
            assert [item["state"] for item in volumes] == ["available", "available"]
            assert volumes[0]["path"] == str(
                collection / "Example Saga" / "Example Saga v01.cbz"
            )

            # The managed-file actions refuse an adopted book instead of
            # deleting, replacing or reclaiming it.
            chapter_id = owned[0]["id"]
            refused = client.delete(f"/api/manga/{saga_id}/chapters/{chapter_id}/file")
            assert refused.status_code == 409
            assert "read-only library" in refused.json()["detail"]
            refused = client.delete(
                f"/api/manga/{saga_id}/volumes/1/files", params={"language": "en"}
            )
            assert refused.status_code == 409
            with pytest.raises(AdoptedFileProtected):
                database.mark_chapter_downloaded(
                    chapter_id, app_settings.library_dir / "x.cbz"
                )

            # Deleting the series with its files touches only the managed library.
            preview = client.get(f"/api/manga/{saga_id}/delete-preview").json()
            assert preview["files"] == 0
            deleted = client.delete(
                f"/api/manga/{saga_id}",
                params={
                    "delete_files": "true",
                    "background": "false",
                    "confirmation_snapshot": preview["snapshot"],
                },
            )
            assert deleted.status_code == 200, deleted.text

            # The built-in reader streams adopted books from the root itself.
            folder_id = next(
                item["manga_id"]
                for item in result["series"]
                if item["title"] == "Folder Tale"
            )
            loose_id = next(
                item["manga_id"]
                for item in result["series"]
                if item["title"] == "Loose"
            )
            for manga_id in (folder_id, loose_id):
                book = client.get(f"/api/manga/{manga_id}/adopted-volumes").json()[
                    "volumes"
                ][0]
                assert book["readable"] is True
                opened = client.get(f"/api/reader/books/{book['chapter_id']}")
                assert opened.status_code == 200, opened.text
                assert opened.json()["page_count"] == 3
                page = client.get(f"/api/reader/books/{book['chapter_id']}/pages/2")
                assert page.status_code == 200
                assert page.content == PNG
                saved = client.put(
                    f"/api/reader/series/{manga_id}/bookmark",
                    json={"release_id": book["chapter_id"], "page_index": 1},
                )
                assert saved.status_code == 200, saved.text

            removed = client.delete(f"/api/readonly-libraries/{root['id']}").json()
            assert removed["volumes_forgotten"] == 2
            assert client.get("/api/readonly-libraries").json()["roots"] == []
            assert managed_files(app_settings.library_dir) == library_before
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def test_a_missing_root_keeps_its_books_owned_and_unavailable(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    make_volume_zip(collection / "Example Saga" / "Example Saga v01.cbz")
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        add_series(database, "saga", "Example Saga", "all")
        database.upsert_chapters("saga", [volume_release("saga", 1)])
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
        group = preview["groups"][0]
        assert group["mapping"] == "matched"
        assert group["suggested_manga_id"] == "saga"
        client.post(
            f"/api/readonly-libraries/{root['id']}/adopt",
            json={"groups": [{"key": group["key"], "target_manga_id": "saga"}]},
        )
        assert database.preferred_missing_releases("saga") == []

        unmounted = tmp_path / "unmounted"
        collection.rename(unmounted)
        roots = client.get("/api/readonly-libraries").json()["roots"]
        assert roots[0]["available"] is False
        assert roots[0]["volumes"] == 1
        volumes = client.get(f"/api/readonly-libraries/{root['id']}/volumes").json()
        assert [item["state"] for item in volumes["volumes"]] == ["root_unavailable"]
        assert volumes["volumes"][0]["available"] is False
        assert (
            client.get(f"/api/readonly-libraries/{root['id']}/scan").status_code == 409
        )
        # The reader says the library is unavailable instead of failing.
        book_id = volumes["volumes"][0]["chapter_id"]
        for url in (
            f"/api/reader/books/{book_id}",
            f"/api/reader/books/{book_id}/pages/0",
        ):
            unavailable = client.get(url)
            assert unavailable.status_code == 503
            assert "not available" in unavailable.json()["detail"]
        # Still owned: an unmounted share never becomes a download backlog.
        assert database.preferred_missing_releases("saga") == []
        assert [c["downloaded"] for c in database.list_all_chapters("saga")].count(
            True
        ) == 1

        unmounted.rename(collection)
        volumes = client.get(f"/api/readonly-libraries/{root['id']}/volumes").json()
        assert [item["state"] for item in volumes["volumes"]] == ["available"]

        # A file removed from a mounted root is reported, not forgotten.
        (collection / "Example Saga" / "Example Saga v01.cbz").unlink()
        preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
        assert preview["missing"] == [
            {
                "path": "Example Saga/Example Saga v01.cbz",
                "manga_id": "saga",
                "title": "Example Saga",
                "volume": "1",
                "chapter": None,
            }
        ]
        volumes = client.get(f"/api/readonly-libraries/{root['id']}/volumes").json()
        assert [item["state"] for item in volumes["volumes"]] == ["missing"]
        missing = client.get(f"/api/reader/books/{book_id}")
        assert missing.status_code == 404
        assert "missing" in missing.json()["detail"]


def test_mixed_series_wants_only_the_volumes_owned_nowhere(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    make_volume_zip(collection / "Example Saga" / "Example Saga v01.cbz")
    make_volume_zip(collection / "Example Saga" / "Example Saga v02.cbz")
    make_volume_zip(collection / "Example Saga" / "Example Saga v04.cbz")
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        add_series(database, "saga", "Example Saga", "all")
        database.upsert_chapters(
            "saga", [volume_release("saga", number) for number in range(1, 5)]
        )
        managed = app_settings.library_dir / "Example Saga" / "Example Saga - v004.cbz"
        make_volume_zip(managed)
        database.mark_chapter_downloaded("saga-offer-4", managed)
        wanted_before = {
            item["volume"] for item in database.preferred_missing_releases("saga")
        }
        assert wanted_before == {"1", "2", "3"}

        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
        group = preview["groups"][0]
        assert {book["volume"]: book["status"] for book in group["books"]} == {
            "1": "new",
            "2": "new",
            "4": "owned",
        }
        result = client.post(
            f"/api/readonly-libraries/{root['id']}/adopt",
            json={"groups": [{"key": group["key"], "target_manga_id": "saga"}]},
        ).json()
        assert result["registered"] == 2
        assert result["duplicates"] == [
            {
                "volume": "4",
                "paths": ["Example Saga/Example Saga v04.cbz"],
                "series": "Example Saga",
                "reason": "The series already owns this volume",
            }
        ]
        # Monitoring the existing series is unchanged by adoption.
        assert database.get_manga("saga")["monitor_mode"] == "all"
        wanted = database.preferred_missing_releases("saga")
        assert [item["volume"] for item in wanted] == ["3"]
        with database.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM download_job").fetchone()[0]
                == 0
            )
        # The managed book is still the managed one.
        assert database.get_chapter("saga-offer-4")["library_path"] == str(managed)


def test_roots_cannot_overlap_where_tankarr_writes(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    collection.mkdir()
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        for path in (
            app_settings.library_dir,
            app_settings.library_dir / "nested",
            app_settings.data_dir,
            tmp_path,
        ):
            path.mkdir(exist_ok=True)
            response = client.post("/api/readonly-libraries", json={"path": str(path)})
            assert response.status_code == 400, path
        assert (
            client.post("/api/readonly-libraries", json={"path": "relative/path"})
        ).status_code == 400
        assert (
            client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).status_code
            == 201
        )
        nested = collection / "inner"
        nested.mkdir()
        assert (
            client.post("/api/readonly-libraries", json={"path": str(nested)})
        ).status_code == 400
        # The managed-library guard refuses any path inside the root.
        service = client.app.state.service
        from tankarr.service import UnsafeLibraryPath

        with pytest.raises(UnsafeLibraryPath):
            service._confined_library_path(
                collection / "Example Saga v01.cbz", service._library_root()
            )


def chapter_release(manga_id: str, chapter: int) -> dict:
    return {
        "id": f"{manga_id}-chapter-{chapter}",
        "chapter": str(chapter),
        "volume": None,
        "release_unit": "chapter",
        "title": f"Chapter {chapter}",
        "language": "en",
        "provider": "prowlarr",
        "groups": [],
        "publish_at": None,
        "source_url": f"https://indexer.example/{manga_id}/c{chapter}",
    }


def make_rar(path: Path, members: dict[str, bytes]) -> None:
    """A stored (uncompressed) RAR 4 archive, written without the rar tool."""

    def block(head_type: int, flags: int, body: bytes) -> bytes:
        rest = struct.pack("<BHH", head_type, flags, 7 + len(body)) + body
        return struct.pack("<H", zlib.crc32(rest) & 0xFFFF) + rest

    data = b"Rar!\x1a\x07\x00" + block(0x73, 0, bytes(6))
    for name, payload in members.items():
        encoded = name.encode()
        header = struct.pack(
            "<IIBIIBBHI",
            len(payload),
            len(payload),
            0,
            zlib.crc32(payload),
            0x5A210000,
            20,
            0x30,
            len(encoded),
            0x20,
        )
        data += block(0x74, 0x8000, header + encoded) + payload
    data += block(0x7B, 0x4000, b"")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)


def test_loose_chapters_are_adopted_and_count_as_owned(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    for name in ("Chapter Saga c001.cbz", "Chapter Saga c002.cbz"):
        make_volume_zip(collection / "Chapter Saga" / name)
    make_volume_zip(collection / "Chapter Saga" / "Chapter Saga c003.cbz")
    make_volume_zip(collection / "Chapter Saga" / "Chapter Saga c003 (v2).cbz")
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            database: Database = client.app.state.database
            add_series(database, "saga", "Chapter Saga", "all")
            database.upsert_chapters(
                "saga", [chapter_release("saga", number) for number in range(1, 5)]
            )
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            group = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()[
                "groups"
            ][0]
            assert group["mapping"] == "matched"
            assert [(book["chapter"], book["status"]) for book in group["books"]] == [
                ("1", "new"),
                ("2", "new"),
                ("3", "duplicate"),
                ("3", "duplicate"),
            ]
            result = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={"groups": [{"key": group["key"], "target_manga_id": "saga"}]},
            ).json()
            assert result["registered"] == 2
            assert result["duplicates"][0]["chapter"] == "3"
            owned = {
                chapter["chapter"]: chapter
                for chapter in database.list_all_chapters("saga")
                if chapter["downloaded"] and chapter["provider"] == "adopted"
            }
            assert set(owned) == {"1", "2"}
            assert all(item["release_unit"] == "chapter" for item in owned.values())
            assert all(item["library_path"] is None for item in owned.values())
            # Wanted asks only for the chapters owned nowhere.
            wanted = database.preferred_missing_releases("saga")
            assert sorted(item["chapter"] for item in wanted) == ["3", "4"]
            # A loose chapter is protected like an adopted volume.
            refused = client.delete(f"/api/manga/saga/chapters/{owned['1']['id']}/file")
            assert refused.status_code == 409
            volumes = client.get("/api/manga/saga/adopted-volumes").json()["volumes"]
            assert [(item["unit"], item["chapter"]) for item in volumes] == [
                ("chapter", "1"),
                ("chapter", "2"),
            ]
            with database.connect() as connection:
                assert (
                    connection.execute("SELECT COUNT(*) FROM download_job").fetchone()[
                        0
                    ]
                    == 0
                )
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def test_monitor_switch_is_opt_in(tmp_path: Path, app_settings: Settings):
    collection = tmp_path / "collection"
    make_volume_zip(collection / "Quiet Saga" / "Quiet Saga v01.cbz")
    make_volume_zip(collection / "Loud Saga" / "Loud Saga v01.cbz")
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        add_series(database, "quiet", "Quiet Saga", "none")
        add_series(database, "loud", "Loud Saga", "none")
        database.upsert_chapters("loud", [volume_release("loud", 2)])
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        keys = {
            group["title"]: group["key"]
            for group in client.get(
                f"/api/readonly-libraries/{root['id']}/scan"
            ).json()["groups"]
        }
        default = client.post(
            f"/api/readonly-libraries/{root['id']}/adopt",
            json={"groups": [{"key": keys["Quiet Saga"], "target_manga_id": "quiet"}]},
        ).json()
        assert default["series"][0]["monitored"] is False
        assert database.get_manga("quiet")["monitor_mode"] == "none"

        opted_in = client.post(
            f"/api/readonly-libraries/{root['id']}/adopt",
            json={
                "groups": [{"key": keys["Loud Saga"], "target_manga_id": "loud"}],
                "monitor": True,
            },
        ).json()
        assert opted_in["series"][0]["monitored"] is True
        assert database.get_manga("loud")["monitor_mode"] == "all"
        assert [
            item["volume"] for item in database.preferred_missing_releases("loud")
        ] == ["2"]
        # Monitoring is turned on; acquiring is left to the monitor pass.
        with database.connect() as connection:
            assert (
                connection.execute("SELECT COUNT(*) FROM download_job").fetchone()[0]
                == 0
            )


@respx.mock
def test_a_group_maps_to_a_catalogue_work_not_yet_in_the_library(tmp_path: Path):
    respx.get(f"{MB_URL}/series/377").mock(
        return_value=Response(200, json={"data": catalogue_payload()})
    )
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        mangabaka_api_url=MB_URL,
        metadata_enabled=False,
        monitor_enabled=False,
    )
    provision_library_identity(settings)
    collection = tmp_path / "collection"
    make_volume_zip(collection / "Shelf Copy" / "Shelf Copy v01.cbz")
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(settings)) as client:
            wait_until_ready(client)
            client.app.state.providers.clear()
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            group = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()[
                "groups"
            ][0]
            assert group["mapping"] == "new"
            adopted = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": group["key"],
                            "catalogue": {"id": "mb:377", "language": "en"},
                        }
                    ]
                },
            )
            assert adopted.status_code == 200, adopted.text
            result = adopted.json()
            assert result["errors"] == []
            assert result["registered"] == 1
            series = client.app.state.database.get_manga(
                result["series"][0]["manga_id"]
            )
            assert series["provider"] == "catalogue"
            assert series["title"] == "Tankarr Test"
            assert series["monitor_mode"] == "none"
            # Exactly one target per group.
            refused = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": group["key"],
                            "target_manga_id": series["id"],
                            "catalogue": {"id": "mb:377", "language": "en"},
                        }
                    ]
                },
            ).json()
            assert refused["registered"] == 0
            assert "Choose an existing series" in refused["errors"][0]["error"]
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def poll_job(client: TestClient, job_id: str, *, until: set[str]) -> dict:
    job: dict = {}
    for _ in range(500):
        job = client.get(f"/api/readonly-libraries/jobs/{job_id}").json()
        if job["state"] in until:
            return job
        time.sleep(0.01)
    raise AssertionError(f"Job stayed {job.get('state')}")


def test_large_scans_and_adoptions_run_as_cancellable_jobs(
    tmp_path: Path, app_settings: Settings, monkeypatch: pytest.MonkeyPatch
):
    collection = tmp_path / "collection"
    for title in ("Alpha Saga", "Beta Saga"):
        for volume in (1, 2):
            make_volume_zip(collection / title / f"{title} v{volume:02d}.cbz")
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            libraries = client.app.state.readonly_libraries
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            jobs = f"/api/readonly-libraries/{root['id']}/jobs"

            # A small scan answers within the request.
            quick = client.post(jobs, json={"kind": "scan"}).json()
            assert quick["state"] == "completed"
            assert quick["result"]["summary"]["volumes"] == 4
            keys = {group["title"]: group["key"] for group in quick["result"]["groups"]}

            # A long one keeps running, reports progress and stops on request.
            original = libraries._scan_groups

            def endless(root_path, progress=None):
                progress.start("scanning", None)
                for _ in range(2000):
                    progress.check()
                    progress.done += 1
                    time.sleep(0.005)
                return original(root_path, progress)

            monkeypatch.setattr(libraries, "_scan_groups", endless)
            running = client.post(jobs, json={"kind": "scan", "wait_seconds": 0}).json()
            assert running["state"] == "running"
            assert running["progress"]["phase"] == "scanning"
            busy = client.post(jobs, json={"kind": "scan", "wait_seconds": 0})
            assert busy.status_code == 409
            client.delete(f"/api/readonly-libraries/jobs/{running['id']}")
            cancelled = poll_job(client, running["id"], until={"cancelled", "failed"})
            assert cancelled["state"] == "cancelled"
            assert cancelled["result"] is None
            monkeypatch.setattr(libraries, "_scan_groups", original)

            # Cancelling an adoption keeps what it already recorded.
            register = libraries._register_group

            def register_then_cancel(*args, **kwargs):
                outcome = register(*args, **kwargs)
                args[-1].cancel_event.set()
                return outcome

            monkeypatch.setattr(libraries, "_register_group", register_then_cancel)
            stopped = client.post(
                jobs,
                json={
                    "kind": "adopt",
                    "wait_seconds": 10,
                    "groups": [
                        {
                            "key": keys["Alpha Saga"],
                            "new_series": {"title": "Alpha Saga", "language": "en"},
                        },
                        {
                            "key": keys["Beta Saga"],
                            "new_series": {"title": "Beta Saga", "language": "en"},
                        },
                    ],
                },
            ).json()
            assert stopped["state"] == "cancelled"
            assert stopped["result"]["registered"] == 2
            assert [item["title"] for item in stopped["result"]["series"]] == [
                "Alpha Saga"
            ]
            monkeypatch.setattr(libraries, "_register_group", register)

            # Adopting again picks up the rest.
            finished = client.post(
                jobs,
                json={
                    "kind": "adopt",
                    "wait_seconds": 10,
                    "groups": [
                        {
                            "key": keys["Beta Saga"],
                            "new_series": {"title": "Beta Saga", "language": "en"},
                        }
                    ],
                },
            ).json()
            assert finished["state"] == "completed"
            assert finished["result"]["registered"] == 2
            assert finished["progress"] == {"phase": "adopting", "done": 1, "total": 1}
            assert client.get("/api/readonly-libraries/jobs/unknown").status_code == 404
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def rar_reader_works() -> bool:
    """Whether this host has a RAR reader Tankarr can drive (bsdtar, unar...)."""

    if rar_tool() is None:
        return False
    with tempfile.TemporaryDirectory() as temporary:
        probe = Path(temporary) / "probe.cbr"
        make_rar(probe, {"p001.png": PNG})
        return _rar_list(probe) == ["p001.png"]


@pytest.mark.skipif(not rar_reader_works(), reason="No working RAR reader installed")
def test_rar_books_are_scanned_and_adopted_without_writing(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    make_rar(
        collection / "Rar Saga" / "Rar Saga v01.cbr",
        {f"p{index:03d}.png": PNG for index in range(1, 4)},
    )
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            assert preview["unsupported"] == []
            group = preview["groups"][0]
            assert [
                (book["volume"], book["format"], book["images"])
                for book in group["books"]
            ] == [("1", "rar", 3)]
            result = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": group["key"],
                            "new_series": {"title": "Rar Saga", "language": "en"},
                        }
                    ]
                },
            ).json()
            assert result["registered"] == 1
            book = client.get(f"/api/readonly-libraries/{root['id']}/volumes").json()[
                "volumes"
            ][0]
            assert (book["format"], book["readable"]) == ("rar", False)
            # The reader declines it plainly; nothing is unpacked into the root.
            declined = client.get(f"/api/reader/books/{book['chapter_id']}")
            assert declined.status_code == 415
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


@pytest.mark.skipif(not pdf_tools_available(), reason="Poppler is not installed")
def test_pdf_books_are_scanned_and_adopted_without_writing(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    make_pdf(collection / "Pdf Saga" / "Pdf Saga v02.pdf", pages=3)
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            assert preview["unsupported"] == []
            group = preview["groups"][0]
            assert [
                (book["volume"], book["format"], book["images"])
                for book in group["books"]
            ] == [("2", "pdf", 3)]
            result = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": group["key"],
                            "new_series": {"title": "Pdf Saga", "language": "en"},
                        }
                    ]
                },
            ).json()
            assert result["registered"] == 1
            book = client.get(f"/api/readonly-libraries/{root['id']}/volumes").json()[
                "volumes"
            ][0]
            assert (book["format"], book["readable"]) == ("pdf", False)
            assert (
                client.get(f"/api/reader/books/{book['chapter_id']}").status_code == 415
            )
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def test_sidecar_cover_images_next_to_archives_do_not_hide_series_books(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    series_dir = collection / "Sidecar Saga"
    for volume in range(1, 5):
        make_volume_zip(series_dir / f"Sidecar Saga - v{volume:02d}.cbz")
        (series_dir / f"Sidecar Saga - v{volume:02d}.jpg").write_bytes(PNG)
    make_read_only(collection)
    before = snapshot(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            root_row = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            preview = client.get(
                f"/api/readonly-libraries/{root_row['id']}/scan"
            ).json()
            assert preview["unsupported"] == []
            assert len(preview["groups"]) == 1
            group = preview["groups"][0]
            assert [(book["volume"], book["format"]) for book in group["books"]] == [
                ("1", "zip"),
                ("2", "zip"),
                ("3", "zip"),
                ("4", "zip"),
            ]
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def test_series_artwork_next_to_chapter_folders_descends_into_chapters(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    series_dir = collection / "Artwork Saga"
    series_dir.mkdir(parents=True)
    for name in ("cover.jpg", "poster.jpg", "fanart.jpg"):
        (series_dir / name).write_bytes(PNG)
    for chapter in (1, 2):
        chapter_dir = series_dir / f"Chapter {chapter:02d}"
        chapter_dir.mkdir()
        for page in range(1, 5):
            (chapter_dir / f"{page:03d}.png").write_bytes(PNG)
    make_read_only(collection)
    try:
        with TestClient(create_app(app_settings)) as client:
            wait_until_ready(client)
            root_row = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            preview = client.get(
                f"/api/readonly-libraries/{root_row['id']}/scan"
            ).json()
            assert preview["unsupported"] == []
            assert len(preview["groups"]) == 1
            group = preview["groups"][0]
            assert [
                (book["chapter"], book["format"], book["images"])
                for book in group["books"]
            ] == [("1", "folder", 4), ("2", "folder", 4)]
    finally:
        make_writable(collection)


def test_a_renamed_adopted_file_is_adopted_again_with_its_record(
    tmp_path: Path, app_settings: Settings
):
    collection = tmp_path / "collection"
    folder = collection / "Moved Saga"
    old = folder / "Moved Saga v01.cbz"
    make_volume_zip(old)
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        add_series(database, "moved", "Moved Saga", "none")
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        base = f"/api/readonly-libraries/{root['id']}"

        def adopt() -> dict:
            scan = client.get(f"{base}/scan").json()
            response = client.post(
                f"{base}/adopt",
                json={
                    "groups": [
                        {"key": group["key"], "target_manga_id": "moved"}
                        for group in scan["groups"]
                    ]
                },
            )
            assert response.status_code == 200, response.text
            return response.json()

        def books() -> dict[str, tuple[str, str]]:
            with database.connect() as connection:
                rows = connection.execute(
                    "SELECT a.relative_path, a.chapter_id, c.volume FROM adopted_file a "
                    "JOIN chapter_release c ON c.id=a.chapter_id"
                ).fetchall()
            return {row[0]: (row[1], row[2]) for row in rows}

        assert adopt()["registered"] == 1
        identifier = books()["Moved Saga/Moved Saga v01.cbz"][0]
        renamed = folder / "Moved Saga v01 (Digital).cbz"
        old.rename(renamed)

        scan = client.get(f"{base}/scan").json()
        assert [book["status"] for book in scan["groups"][0]["books"]] == ["changed"]
        assert scan["missing"] == []
        result = adopt()
        assert (result["updated"], result["duplicates"]) == (1, [])
        assert books() == {"Moved Saga/Moved Saga v01 (Digital).cbz": (identifier, "1")}
        assert adopt()["unchanged"] == 1

        # Another book at the old path is a new record, not the moved one.
        make_volume_zip(folder / "source.cbz")
        (folder / "source.cbz").rename(old)
        assert adopt()["registered"] == 0  # Two files now claim volume 1.
        old.rename(folder / "Moved Saga v02.cbz")
        assert adopt()["registered"] == 1
        # While the adopted file is there, a copy of its volume stays a duplicate.
        assert len(books()) == 2


def test_a_new_book_can_take_the_old_path_of_a_moved_one(
    tmp_path: Path, app_settings: Settings
):
    from tankarr.readonly_libraries import ReadOnlyLibraries

    collection = tmp_path / "collection"
    first = collection / "Saga" / "Saga v01.cbz"
    make_volume_zip(first)
    database = Database(app_settings.database_path)
    database.initialize()
    for manga_id in ("one", "two"):
        add_series(database, manga_id, manga_id, "none")
    service = type("Service", (), {"assert_mutations_allowed": lambda *_a, **_k: None})
    libraries = ReadOnlyLibraries(app_settings, database, service())
    root = libraries.add_root(str(collection))

    def register(manga_id: str, folder: str) -> dict:
        groups, _unsupported = libraries._scan_groups(collection)
        group = next(g for g in groups if g["items"][0]["path"].startswith(folder))
        return libraries._register_group(
            root["id"], collection, group, database.get_manga(manga_id)
        )

    assert register("one", "Saga")["registered"] == 1
    moved = collection / "Archive" / "Saga v01.cbz"
    moved.parent.mkdir()
    first.rename(moved)
    assert register("one", "Archive")["updated"] == 1
    make_volume_zip(first, pages=5)
    assert register("two", "Saga")["registered"] == 1
    assert len(libraries.volumes()) == 2


def test_an_extras_folder_does_not_hide_an_adopted_folder_book(
    tmp_path: Path, app_settings: Settings
):
    pages = tmp_path / "collection" / "Saga" / "Vol 1"
    extras = pages / "extras"
    extras.mkdir(parents=True)
    for index in range(1, 7):
        (pages / f"{index:03d}.png").write_bytes(PNG)
    for index in range(1, 4):
        (extras / f"{index:03d}.png").write_bytes(PNG)
    loose = tmp_path / "collection" / "Mixed"
    (loose / "Chapter 1").mkdir(parents=True)
    for index in range(1, 4):
        (loose / f"{index:03d}.png").write_bytes(PNG)
        (loose / "Chapter 1" / f"{index:03d}.png").write_bytes(PNG)
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        root = client.post(
            "/api/readonly-libraries", json={"path": str(tmp_path / "collection")}
        ).json()
        scan = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()

    assert sorted(
        (book["path"], book["images"])
        for group in scan["groups"]
        for book in group["books"]
    ) == [("Mixed/Chapter 1", 3), ("Saga/Vol 1", 6)]
    unsupported = {item["path"]: item["reason"] for item in scan["unsupported"]}
    assert set(unsupported) == {"Mixed", "Saga/Vol 1/extras"}
    assert "Loose pages not adopted: 3" in unsupported["Mixed"]


def test_a_file_error_in_one_series_does_not_stop_the_adoption(
    tmp_path: Path, app_settings: Settings, monkeypatch
):
    from tankarr.readonly_libraries import ReadOnlyLibraries

    collection = tmp_path / "collection"
    make_volume_zip(collection / "Quiet Saga" / "Quiet Saga v01.cbz")
    make_volume_zip(collection / "Loud Saga" / "Loud Saga v01.cbz")
    register = ReadOnlyLibraries._register_group

    def flaky(self, root_id, root, group, manga, progress):
        if group["title"] == "Quiet Saga":
            raise FileNotFoundError("Quiet Saga v01.cbz")
        return register(self, root_id, root, group, manga, progress)

    monkeypatch.setattr(ReadOnlyLibraries, "_register_group", flaky)
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        database: Database = client.app.state.database
        add_series(database, "quiet", "Quiet Saga", "none")
        add_series(database, "loud", "Loud Saga", "none")
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        keys = {
            group["title"]: group["key"]
            for group in client.get(
                f"/api/readonly-libraries/{root['id']}/scan"
            ).json()["groups"]
        }
        result = client.post(
            f"/api/readonly-libraries/{root['id']}/adopt",
            json={
                "groups": [
                    {"key": keys["Quiet Saga"], "target_manga_id": "quiet"},
                    {"key": keys["Loud Saga"], "target_manga_id": "loud"},
                ]
            },
        ).json()
        assert [item["group"] for item in result["errors"]] == ["Quiet Saga"]
        assert result["registered"] == 1
