from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_native_reader import seed_reader

from tankarr.app import create_app
from tankarr.backups import ApplicationBackups, restore_bundle
from tankarr.config import Settings
from tankarr.database import SCHEMA_VERSION, Database
from tankarr.users import User, UserError, UserStore

LOGIN = {"username": "owner", "password": "fixture-password"}
READER = {"username": "reader", "password": "reader-password"}
SCHEMA_16 = Path(__file__).parent / "fixtures" / "schema-16.sql"


@pytest.fixture
def app(tmp_path: Path):
    app, _database = seed_reader(tmp_path)
    settings = app.state.settings
    settings.auth_username, settings.auth_password = LOGIN.values()
    return app


def as_user(app, user: User) -> TestClient:
    """A client whose requests all come from this user."""

    app.state.authentication.signed_in_user = lambda _scope: user.principal()
    return TestClient(app)


def test_every_user_has_their_own_reading(app):
    store = app.state.users
    owner = store.first_administrator()
    page = "/api/reader/series/series-1/bookmark"
    as_user(app, owner).put(page, json={"release_id": "book-1", "page_index": 1})
    added = store.create_local(**READER)
    assert added.principal().role == "requester"
    reader = as_user(app, added)

    assert reader.get("/api/reader/bookmarks").json() == []
    assert reader.get("/api/reader/books/book-1").json()["bookmarked"] is False
    reader.put(page, json={"release_id": "book-2", "page_index": 0})
    link = reader.get("/api/manga/series-1/reader-link").json()
    assert link["bookmark"]["chapter_id"] == "book-2"
    assert reader.delete(page).status_code == 204
    [kept] = as_user(app, owner).get("/api/reader/bookmarks").json()
    assert (kept["chapter_id"], kept["page_index"]) == ("book-1", 1)

    reader = as_user(app, added)
    choice = {"display_mode": "webtoon", "reading_direction": None}
    path = "/api/reader/series/series-1/preference"
    assert reader.put(path, json=choice).json() == choice
    assert reader.put(path, json={"display_mode": "sideways"}).status_code == 422
    assert (
        reader.put("/api/reader/series/none/preference", json=choice).status_code == 404
    )
    assert reader.get("/api/reader/books/book-1").json()["display_mode"] == "webtoon"
    # The series' own setting, by an administrator, is the default for everybody.
    with app.state.database.connect() as connection:
        connection.execute("UPDATE manga SET reader_direction_override='ltr'")
    reader.put(path, json={"display_mode": None})
    assert reader.get("/api/reader/books/book-1").json()["reading_direction"] == "ltr"
    reader.put(path, json=choice)
    book = as_user(app, owner).get("/api/reader/books/book-1").json()
    assert book["display_mode"] == "manga"


def test_dismissed_alerts_are_per_administrator(app):
    other = app.state.users.create_local(**READER, role="admin")
    admin = as_user(app, app.state.users.first_administrator())
    dismissed = {"signature": "12 failed downloads"}
    admin.post("/api/system/alerts/failed_jobs/dismiss", json=dismissed)
    database = app.state.database
    assert list(database.dismissed_alerts(user_id=1)) == ["failed_jobs"]
    assert database.dismissed_alerts(user_id=other.id) == {}
    assert as_user(app, other).get("/api/system/status").status_code == 200


def test_a_deleted_user_is_gone_with_everything_personal(app):
    store = app.state.users
    user = store.create_local(**READER)
    as_user(app, user).put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-1", "page_index": 1},
    )
    store.delete(user.id)
    with app.state.database.connect() as connection:
        assert not connection.execute("SELECT 1 FROM reader_bookmark").fetchall()
    # The number of a deleted account is never given to the next one.
    assert store.create_local(**READER).id != user.id


def test_an_open_installation_stays_open(tmp_path: Path):
    app, database = seed_reader(tmp_path)
    client = TestClient(app)
    assert client.get("/api/auth/status").json() == {
        "configured": False,
        "method": "forms",
        "authenticated": True,
        "username": None,
        "role": "admin",
    }
    client.put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-1", "page_index": 1},
    )
    assert database.reader_bookmark("series-1", user_id=1)["page_index"] == 1
    assert client.get("/api/system/status").status_code == 200


# Upgrade and restore ----------------------------------------------------------


def old_database(path: Path) -> None:
    """A database that v0.23.0-rc.5 (schema 16) created and filled."""

    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path)
    for name, arity in (("source_gate_key", 3), ("search_text", 1), ("title_order", 1)):
        connection.create_function(name, arity, lambda *_: "", deterministic=True)
    connection.executescript(SCHEMA_16.read_text("utf-8"))
    connection.close()


def before_accounts(path: Path) -> None:
    """The last schema without accounts, as schema 25 left it."""

    database = Database(path)
    database.initialize()
    database.close()
    with sqlite3.connect(path) as connection:
        connection.executescript(
            """
            CREATE TABLE b (manga_id TEXT PRIMARY KEY REFERENCES manga(id)
                ON DELETE CASCADE, chapter_id TEXT NOT NULL REFERENCES
                chapter_release(id) ON DELETE CASCADE, page_index INTEGER NOT NULL
                DEFAULT 0, updated_at TEXT NOT NULL);
            INSERT INTO b SELECT manga_id, chapter_id, page_index, updated_at
                FROM reader_bookmark;
            CREATE TABLE d (key TEXT PRIMARY KEY, signature TEXT NOT NULL,
                dismissed_at TEXT NOT NULL);
            INSERT INTO d SELECT key, signature, dismissed_at FROM dismissed_alert;
            DROP TABLE reader_bookmark; DROP TABLE dismissed_alert;
            DROP TABLE reader_preference; DROP TABLE user_account;
            ALTER TABLE b RENAME TO reader_bookmark;
            ALTER TABLE d RENAME TO dismissed_alert;
            PRAGMA user_version=25;
            """
        )
    connection.close()


def personal_data(database: Database) -> tuple:
    return (
        {
            item["manga_id"]: (item["chapter_id"], item["page_index"])
            for item in database.list_reader_bookmarks(user_id=1)
        },
        database.dismissed_alerts(user_id=1),
    )


OLD_DATA = (
    {"series-1": ("book-1-2", 7), "series-2": ("book-2-1", 3)},
    {"failed_jobs": "12 failed downloads"},
)


@pytest.mark.parametrize("version", [16, 25])
def test_an_upgrade_gives_everything_personal_to_the_first_administrator(
    tmp_path: Path, version: int
):
    path = tmp_path / "tankarr.sqlite3"
    old_database(path)
    if version == 25:
        before_accounts(path)
    for _start in range(2):
        database = Database(path)
        database.initialize()
        assert personal_data(database) == OLD_DATA
        store = UserStore(database)
        assert [(user.id, user.kind, user.role) for user in store.list()] == [
            (1, "owner", "admin")
        ]
        with database.connect() as connection:
            [found] = connection.execute("PRAGMA user_version").fetchone()
            assert found == SCHEMA_VERSION
            assert not connection.execute("PRAGMA foreign_key_check").fetchall()
            assert not connection.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE '%before_users'"
            ).fetchall()
        database.close()
    # Deleting a series still takes its bookmark along.
    database.delete_manga_record("series-1")
    assert list(personal_data(database)[0]) == ["series-2"]


def test_an_interrupted_upgrade_starts_again(tmp_path: Path, monkeypatch):
    path = tmp_path / "tankarr.sqlite3"
    old_database(path)
    real = Database._migrate_personal_tables

    def interrupted(connection):
        connection.set_trace_callback(None)
        real(connection)
        raise RuntimeError("power cut")

    monkeypatch.setattr(Database, "_migrate_personal_tables", staticmethod(interrupted))
    with pytest.raises(RuntimeError):
        Database(path).initialize()
    monkeypatch.undo()
    database = Database(path)
    database.initialize()
    assert personal_data(database) == OLD_DATA


@pytest.mark.parametrize("older", [True, False])
def test_a_restored_backup_keeps_the_accounts_it_had(tmp_path: Path, older: bool):
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        auth_username="owner",
        auth_password="fixture-password",
        monitor_enabled=False,
        metadata_enabled=False,
        suwayomi_enabled=False,
    )
    old_database(settings.database_path)
    if not older:
        database = Database(settings.database_path)
        database.initialize()
        UserStore(database).create_local(**READER)
        database.save_reader_bookmark("series-1", "book-1-1", page_index=2, user_id=2)
        database.close()
    backups = ApplicationBackups(settings, tmp_path / "backups")
    bundle = backups.export_path(backups.create()["name"])
    restored = tmp_path / "restored"
    restore_bundle(bundle, restored)
    app = create_app(settings.model_copy(update={"data_dir": restored}))
    names = [user.username for user in app.state.users.list()]
    assert personal_data(app.state.database) == OLD_DATA
    if older:
        assert names == [""]
    else:
        assert names == ["", "reader"]
        [saved] = (
            as_user(app, app.state.users.get(2)).get("/api/reader/bookmarks").json()
        )
        assert (saved["chapter_id"], saved["page_index"]) == ("book-1-1", 2)


def test_a_session_does_not_fit_another_account_with_the_same_number(tmp_path: Path):
    """An older backup in the same data directory may count the numbers again."""

    stores = []
    for name in ("a", "b"):
        database = Database(tmp_path / f"{name}.sqlite3")
        database.initialize()
        stores.append(UserStore(database))
    first, second = (store.create_local(**READER) for store in stores)
    assert first.id == second.id
    assert first.session_stamp != second.session_stamp


def test_the_store_refuses_what_the_screen_does_not_offer(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    store = UserStore(database)
    local = store.create_local(**READER)
    assert store.check_password("READER", READER["password"]) == local
    assert store.check_password("reader", "wrong") is None
    with pytest.raises(UserError):
        store.create_local("with:colon", "fixture-password")
    for change in (lambda: store.update(1, role="requester"), lambda: store.delete(1)):
        with pytest.raises(UserError):
            change()
