from __future__ import annotations

import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import Mock

import pytest

from tankarr import __main__, __version__
from tankarr import database as database_module
from tankarr.app import create_app
from tankarr.backups import ApplicationBackups, create_pre_migration_backup
from tankarr.config import Settings
from tankarr.database import SCHEMA_VERSION, Database, DatabaseTooNew
from tests.test_deletion import chapter, manga


def _set_version(path, version):
    with sqlite3.connect(path) as connection:
        connection.execute(f"PRAGMA user_version={version}")
    connection.close()


def _files(folder):
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in folder.rglob("*")
        if path.is_file() and not path.name.endswith(("-shm", "-wal"))
    }


def test_startup_refuses_a_newer_database_before_writing_anything(tmp_path):
    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", library_dir=tmp_path / "library"
    )
    settings.ensure_directories()
    database = Database(settings.database_path)
    database.initialize()
    database.close()
    _set_version(settings.database_path, SCHEMA_VERSION + 1)
    # An interrupted settings change is normally finished first, on disk.
    (settings.data_dir / ".settings-transaction.json").write_text("{}")
    before = _files(tmp_path)

    with pytest.raises(DatabaseTooNew) as refused:
        create_app(settings)

    assert _files(tmp_path) == before
    message = str(refused.value)
    assert f"schema version {SCHEMA_VERSION + 1}" in message
    assert f"up to version {SCHEMA_VERSION}" in message
    assert __version__ in message
    assert "restore the backup" in message


def test_initialize_refuses_a_newer_database_without_a_migration_backup(tmp_path):
    path = tmp_path / "tankarr.sqlite3"
    _set_version(path, 99)
    before = path.read_bytes()
    backup = Mock()
    with pytest.raises(DatabaseTooNew):
        Database(path).initialize(before_migration=backup)
    backup.assert_not_called()
    assert path.read_bytes() == before


def test_the_command_line_shows_the_refusal_without_a_traceback(monkeypatch):
    monkeypatch.setattr(__main__, "get_settings", Mock())
    monkeypatch.setattr(__main__, "configure_logging", Mock())
    monkeypatch.setattr(
        __main__.uvicorn, "run", Mock(side_effect=DatabaseTooNew(SCHEMA_VERSION + 1))
    )
    with pytest.raises(SystemExit, match="schema version"):
        __main__.main()


@pytest.mark.parametrize("version", [0, SCHEMA_VERSION - 1, SCHEMA_VERSION])
def test_databases_of_released_versions_keep_opening(tmp_path, version):
    path = tmp_path / "tankarr.sqlite3"
    Database(path).initialize()
    _set_version(path, version)
    Database(path).initialize()
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_schema_31_gains_the_language_checks_and_keeps_its_rows(tmp_path):
    """Upstream numbered this table 16, a number this schema had already used."""

    path = tmp_path / "tankarr.sqlite3"
    database = Database(path)
    database.initialize()
    database.upsert_manga(manga(), "en", "all")
    database.upsert_chapters("manga-1", [chapter("chapter-1", "1")])
    database.mark_chapter_downloaded("chapter-1", tmp_path / "a.cbz")
    database.close()
    with sqlite3.connect(path) as connection:
        connection.execute("DROP TABLE language_check")
    connection.close()
    _set_version(path, 31)

    backup = Mock()
    database = Database(path)
    database.initialize(before_migration=backup)

    backup.assert_called_once()
    assert database.get_chapter("chapter-1")["downloaded"]
    assert database.language_checks("manga-1") == []
    with database.connect() as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert connection.execute(
            "SELECT 1 FROM sqlite_master WHERE name='idx_language_check_manga'"
        ).fetchone()
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
    database.close()


def test_a_database_with_the_first_job_table_migrates(tmp_path):
    fresh, legacy = tmp_path / "fresh.sqlite3", tmp_path / "legacy.sqlite3"
    Database(fresh).initialize()
    with sqlite3.connect(legacy) as connection:
        connection.execute(
            """
            CREATE TABLE download_job (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                manga_id TEXT NOT NULL,
                chapter_id TEXT NOT NULL,
                requested_language TEXT NOT NULL,
                status TEXT NOT NULL,
                progress REAL NOT NULL DEFAULT 0,
                message TEXT NOT NULL DEFAULT '',
                result_path TEXT,
                language_evidence_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(chapter_id, status)
            )
            """
        )
        connection.execute(
            "INSERT INTO download_job (manga_id,chapter_id,requested_language,"
            "status,message,created_at,updated_at) "
            "VALUES ('series','chapter','en','completed','kept','then','later')"
        )
    Database(legacy).initialize()

    def shape(path):
        with sqlite3.connect(path) as connection:
            columns = {
                row[1] for row in connection.execute("PRAGMA table_info(download_job)")
            }
            indexes = {
                row[1] for row in connection.execute("PRAGMA index_list(download_job)")
            }
        return columns, indexes

    assert shape(legacy) == shape(fresh)
    with sqlite3.connect(legacy) as connection:
        assert connection.execute(
            "SELECT chapter_id,status,message,updated_at FROM download_job"
        ).fetchall() == [("chapter", "completed", "kept", "later")]


SCHEMA_16 = Path(__file__).parent / "fixtures" / "schema-16.sql"


@pytest.mark.parametrize("place", ["_migrate_personal_tables", "install_slot_history"])
def test_an_upgrade_cut_off_many_times_keeps_the_backups(tmp_path, monkeypatch, place):
    """One step is cut off at its end, again and again, then it works."""

    settings = Settings(
        _env_file=None, data_dir=tmp_path / "data", library_dir=tmp_path / "library"
    )
    settings.ensure_directories()
    settings.backup_retention_count = 3
    path = settings.database_path
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_16.read_text())
    connection.close()
    older = [ApplicationBackups(settings).create()["name"] for _ in range(2)]

    def start():
        database = Database(path)
        try:
            database.initialize(
                before_migration=lambda: create_pre_migration_backup(settings)
            )
        finally:
            database.close()

    def bundles():
        return sorted((settings.data_dir / "backups").glob("tankarr-*.zip"))

    owner = Database if hasattr(Database, place) else database_module
    real = getattr(owner, place)

    def cut_off(connection, **options):
        real(connection, **options)
        connection.commit()
        raise RuntimeError("power cut")

    with monkeypatch.context() as patch:
        patch.setattr(
            owner, place, staticmethod(cut_off) if owner is Database else cut_off
        )
        for _attempt in range(5):
            with pytest.raises(RuntimeError, match="power cut"):
                start()

    kept = bundles()
    assert len(kept) == 3 and {*older} < {bundle.name for bundle in kept}
    for number, bundle in enumerate(kept):
        copy = tmp_path / f"copy-{number}.sqlite3"
        with zipfile.ZipFile(bundle) as archive:
            copy.write_bytes(archive.read("tankarr.sqlite3"))
        with sqlite3.connect(copy) as connection:
            assert connection.execute("PRAGMA user_version").fetchone()[0] == 16
            columns = connection.execute("PRAGMA table_info(reader_bookmark)")
            assert "user_id" not in {row[1] for row in columns}
        connection.close()

    # The version from before the upgrade refuses the file and leaves it alone.
    before = path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr(database_module, "SCHEMA_VERSION", 25)
        with pytest.raises(DatabaseTooNew, match=f"schema version {SCHEMA_VERSION}, "):
            start()
    assert path.read_bytes() == before
    # So do released versions: they only compare the number with their own.
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] > SCHEMA_VERSION
    connection.close()

    start()
    assert bundles() == kept
    with sqlite3.connect(path) as connection:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    connection.close()


def test_a_file_that_cannot_be_written_makes_no_backup(tmp_path):
    path = tmp_path / "tankarr.sqlite3"
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_16.read_text())
    connection.close()
    backup = Mock()
    database = Database(path)
    real = database._acquire

    def read_only():
        connection = real()
        connection.execute("PRAGMA query_only=1")
        return connection

    database._acquire = read_only
    with pytest.raises(sqlite3.OperationalError):
        database.initialize(before_migration=backup)
    backup.assert_not_called()
