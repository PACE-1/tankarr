from __future__ import annotations

import sqlite3
from unittest.mock import Mock

import pytest

from tankarr import __main__, __version__
from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.database import SCHEMA_VERSION, Database, DatabaseTooNew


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
