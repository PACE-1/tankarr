from __future__ import annotations

import base64
import json
import sqlite3
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import respx
from fastapi.testclient import TestClient
from httpx import Response
from joserfc import jwt
from test_native_reader import seed_reader
from test_oidc import BASE, ISSUER, mock_provider, settings_at

from tankarr import users as users_module
from tankarr.app import create_app
from tankarr.backups import ApplicationBackups, restore_bundle
from tankarr.config import Settings
from tankarr.database import SCHEMA_VERSION, Database
from tankarr.users import UserError, UserStore

LOGIN = {"username": "owner", "password": "fixture-password"}
READER = {"username": "reader", "password": "reader-password"}
SCHEMA_16 = Path(__file__).parent / "fixtures" / "schema-16.sql"


@pytest.fixture
def app(tmp_path: Path):
    app, _database = seed_reader(tmp_path)
    settings = app.state.settings
    settings.auth_username, settings.auth_password = LOGIN.values()
    return app


def sign_in(app, login: dict[str, str]) -> TestClient:
    client = TestClient(app)
    answer = client.post("/api/auth/login", json={**login, "remember_me": True})
    assert answer.status_code == 200, answer.text
    return client


def add_reader(admin: TestClient, **fields) -> str:
    answer = admin.post("/api/users", json={**READER, **fields})
    assert answer.status_code == 201, answer.text
    return f"/api/users/{answer.json()['id']}"


def test_an_added_user_is_a_requester_with_their_own_reading(app):
    admin = sign_in(app, LOGIN)
    page = "/api/reader/series/series-1/bookmark"
    admin.put(page, json={"release_id": "book-1", "page_index": 1})
    add_reader(admin)
    reader = sign_in(app, READER)
    assert reader.get("/api/auth/status").json() == {
        "configured": True,
        "method": "forms",
        "authenticated": True,
        "username": "reader",
        "role": "requester",
    }

    assert reader.get("/api/reader/bookmarks").json() == []
    assert reader.get("/api/reader/books/book-1").json()["bookmarked"] is False
    reader.put(page, json={"release_id": "book-2", "page_index": 0})
    link = reader.get("/api/manga/series-1/reader-link").json()
    assert link["bookmark"]["chapter_id"] == "book-2"
    assert reader.delete(page).status_code == 204
    [kept] = admin.get("/api/reader/bookmarks").json()
    assert (kept["chapter_id"], kept["page_index"]) == ("book-1", 1)

    choice = {"display_mode": "webtoon", "reading_direction": None}
    path = "/api/reader/series/series-1/preference"
    assert reader.put(path, json=choice).json() == choice
    assert reader.put(path, json={"display_mode": "sideways"}).status_code == 422
    assert (
        reader.put("/api/reader/series/none/preference", json=choice).status_code == 404
    )
    assert reader.get("/api/reader/books/book-1").json()["display_mode"] == "webtoon"
    assert admin.get("/api/reader/books/book-1").json()["display_mode"] == "manga"
    # The series' own setting, by an administrator, is the default for everybody.
    with app.state.database.connect() as connection:
        connection.execute("UPDATE manga SET reader_direction_override='ltr'")
    reader.put(path, json={"display_mode": None})
    assert reader.get("/api/reader/books/book-1").json()["reading_direction"] == "ltr"

    for method, address in (("GET", "/api/users"), ("POST", "/api/users")):
        assert reader.request(method, address, json=READER).status_code == 403


def test_dismissed_alerts_are_per_administrator(app):
    admin = sign_in(app, LOGIN)
    add_reader(admin, role="admin")
    other = sign_in(app, READER)
    dismissed = {"signature": "12 failed downloads"}
    admin.post("/api/system/alerts/failed_jobs/dismiss", json=dismissed)
    database = app.state.database
    assert list(database.dismissed_alerts(user_id=1)) == ["failed_jobs"]
    assert database.dismissed_alerts(user_id=2) == {}
    assert other.get("/api/system/status").status_code == 200


@pytest.mark.parametrize(
    "change", [{"role": "admin"}, {"disabled": True}, {"password": "another-password"}]
)
def test_a_changed_account_ends_its_sessions_at_once(app, change):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    reader = sign_in(app, READER)
    assert reader.get("/api/manga").status_code == 200
    assert admin.patch(account, json=change).status_code == 200
    assert reader.get("/api/manga").status_code == 401
    assert reader.get("/api/auth/status").json()["authenticated"] is False
    assert admin.get("/api/manga").status_code == 200
    # Changing it back does not bring the old session back.
    admin.patch(account, json={"role": "requester", "disabled": False})
    assert reader.get("/api/manga").status_code == 401


def test_a_deleted_user_is_gone_with_everything_personal(app):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    reader = sign_in(app, READER)
    reader.put(
        "/api/reader/series/series-1/bookmark",
        json={"release_id": "book-1", "page_index": 1},
    )
    assert admin.delete(account).status_code == 204
    assert reader.get("/api/manga").status_code == 401
    answer = TestClient(app).post("/api/auth/login", json=READER)
    assert answer.status_code == 401
    with app.state.database.connect() as connection:
        assert not connection.execute("SELECT 1 FROM reader_bookmark").fetchall()
    # The number of a deleted account is never given to the next one.
    assert add_reader(admin) != account
    assert reader.get("/api/manga").status_code == 401


def test_the_content_limit_applies_to_an_open_session(app):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    reader = sign_in(app, READER)
    assert reader.get("/api/manga/series-1").status_code == 200
    assert admin.patch(account, json={"content_limit": "safe"}).status_code == 200
    assert reader.get("/api/manga/series-1").status_code == 404
    assert admin.patch(account, json={"content_limit": "mild"}).status_code == 409


def test_the_last_administrator_stays(app):
    admin = sign_in(app, LOGIN)
    owner = "/api/users/1"
    account = add_reader(admin, role="admin")
    second = sign_in(app, READER)
    for client in (admin, second):
        assert client.delete(owner).status_code == 409
        for change in ({"role": "requester"}, {"disabled": True}):
            assert client.patch(owner, json=change).status_code == 409
    # Nor does anybody lock themselves out.
    assert second.patch(account, json={"role": "requester"}).status_code == 409
    assert second.delete(account).status_code == 409
    assert admin.get("/api/users").json()["users"][0]["role"] == "admin"


def test_user_answers_and_errors_carry_no_secrets(app):
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    text = admin.get("/api/users").text
    for secret in ("scrypt", "stamp", "identity", *(LOGIN | READER).values()):
        assert secret not in text or secret == READER["username"]
    for name in ("Reader", "OWNER"):
        again = admin.post("/api/users", json={**READER, "username": name})
        assert again.status_code == 409
    short = admin.post("/api/users", json={"username": "x", "password": "short"})
    assert short.status_code == 422


def test_basic_authentication_names_the_user_and_computes_the_hash_once(
    app, monkeypatch
):
    admin = sign_in(app, LOGIN)
    account = add_reader(admin)
    computed = []
    real = users_module.password_matches
    monkeypatch.setattr(
        users_module,
        "password_matches",
        lambda *args: computed.append(1) or real(*args),
    )
    client = TestClient(app)
    for _ in range(3):
        assert client.get("/api/manga", auth=tuple(READER.values())).status_code == 200
    assert client.get("/api/users", auth=tuple(READER.values())).status_code == 403
    assert len(computed) == 1
    admin.patch(account, json={"password": "another-password"})
    assert client.get("/api/manga", auth=tuple(READER.values())).status_code == 401


def test_the_status_page_is_no_way_around_the_throttle(app):
    client = TestClient(app)
    answers = [
        client.get("/api/auth/status", auth=("owner", "wrong")).status_code
        for _ in range(6)
    ]
    assert answers == [200] * 5 + [429]
    assert client.get("/api/auth/status").json()["authenticated"] is False


def test_a_signed_in_user_cannot_try_other_logins_unnoticed(app):
    add_reader(sign_in(app, LOGIN))
    reader = sign_in(app, READER)
    key = app.state.authentication.api_key()
    # Right or wrong, the answer tells nothing about the login of another user.
    for credentials in (
        {"auth": tuple(LOGIN.values())},
        {"auth": ("owner", "wrong")},
        {"headers": {"X-Api-Key": key}},
    ):
        status = reader.get("/api/auth/status", **credentials).json()
        assert (status["username"], status["role"]) == ("reader", "requester")
        assert reader.get("/api/users", **credentials).status_code == 403


def test_a_new_role_mapping_ends_the_sessions_of_the_old_one(app):
    client = sign_in(app, LOGIN)
    app.state.settings.oidc_admin_groups = "operators"
    assert client.get("/api/manga").status_code == 401


def test_a_forged_session_is_refused(app):
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    reader = sign_in(app, READER)
    encoded, signature = reader.cookies["tankarr_session"].split(".")
    payload = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    del payload["user"]
    payload["username"] = "owner"
    forged = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    cookie = {"Cookie": f"tankarr_session={forged}.{signature}"}
    assert TestClient(app).get("/api/manga", headers=cookie).status_code == 401


def test_at_home_a_signed_in_user_is_themselves_and_others_the_owner(app):
    app.state.settings.auth_required_for_local = False
    client = TestClient(app, client=("1.1.1.1", 1000))
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    home = TestClient(app, client=("127.0.0.1", 1000))
    assert home.get("/api/auth/status").json()["role"] == "admin"
    assert client.get("/api/manga").status_code == 401
    home.post("/api/auth/login", json=READER)
    assert home.get("/api/auth/status").json()["username"] == "reader"
    assert home.get("/api/users").status_code == 403
    assert admin.get("/api/users").json()["login_skipped"] is True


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


# OpenID Connect ---------------------------------------------------------------


@respx.mock
def oidc_sign_in(app, key, **claims) -> tuple[TestClient, int]:
    client = TestClient(app, base_url=BASE)
    start = client.get("/api/auth/oidc/login", follow_redirects=False)
    params = parse_qs(urlsplit(start.headers["location"]).query)
    token = jwt.encode(
        {"alg": "RS256", "kid": key.kid},
        {
            "iss": ISSUER,
            "aud": "fixture-client",
            "iat": int(time.time()),
            "exp": int(time.time()) + 300,
            "nonce": params["nonce"][0],
            **claims,
        },
        key,
    )
    respx.post(f"{ISSUER}token").mock(
        return_value=Response(
            200,
            json={"access_token": "a", "token_type": "Bearer", "id_token": token},
        )
    )
    answer = client.get(
        f"/api/auth/oidc/callback?code=c&state={params['state'][0]}",
        follow_redirects=False,
    )
    # A refusal sends the browser back to the sign-in page.
    refused = answer.headers.get("location", "").endswith("/?signin=failed")
    return client, 401 if refused else answer.status_code


@respx.mock
def test_groups_map_to_roles_and_new_users_are_requesters(tmp_path: Path):
    app = create_app(
        settings_at(
            tmp_path,
            oidc_allowed_groups="family",
            oidc_admin_groups="operators",
            oidc_owner_subjects="fixture-owner",
        )
    )
    key = mock_provider()

    def who(**claims):
        client, status = oidc_sign_in(app, key, **claims)
        assert status == 303
        return client, client.get("/api/auth/status").json()

    reader, status = who(sub="s1", groups=["family"], preferred_username="alice")
    assert (status["username"], status["role"]) == ("alice", "requester")
    admin, status = who(sub="s2", groups=["operators"], name="bob")
    assert (status["username"], status["role"]) == ("bob", "admin")
    owner, status = who(sub="fixture-owner")
    assert (status["username"], status["role"]) == ("fixture-user", "admin")
    assert oidc_sign_in(app, key, sub="s3", groups=["strangers"])[1] == 401

    accounts = owner.get("/api/users").json()["users"]
    assert [item["username"] for item in accounts] == ["fixture-user", "alice", "bob"]
    alice = f"/api/users/{accounts[1]['id']}"
    # The provider decides, so the role cannot drift from its groups here.
    assert accounts[1]["role_managed"] is True
    assert owner.patch(alice, json={"role": "admin"}).status_code == 409

    # A changed group changes the role and ends the sessions with the old one.
    _, status = who(sub="s2", groups=["family"], name="bob")
    assert status["role"] == "requester"
    assert admin.get("/api/users").status_code == 401

    assert owner.patch(alice, json={"disabled": True}).status_code == 200
    assert reader.get("/api/manga").status_code == 401
    assert oidc_sign_in(app, key, sub="s1", groups=["family"])[1] == 401
    assert len(owner.get("/api/users").json()["users"]) == 3


@respx.mock
def test_without_a_role_mapping_an_identity_is_the_first_administrator(tmp_path: Path):
    app = create_app(settings_at(tmp_path))
    client, status = oidc_sign_in(app, mock_provider(), sub="fixture-subject")
    assert status == 303
    assert client.get("/api/auth/status").json()["username"] == "fixture-user"
    assert len(client.get("/api/users").json()["users"]) == 1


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
    admin = sign_in(app, LOGIN)
    names = [user["username"] for user in admin.get("/api/users").json()["users"]]
    assert personal_data(app.state.database) == OLD_DATA
    if older:
        assert names == ["owner"]
    else:
        assert names == ["owner", "reader"]
        [saved] = sign_in(app, READER).get("/api/reader/bookmarks").json()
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
    identity = store.oidc_user("issuer\nsubject", "reader", role=None)
    # Names of a provider may repeat; only the identity counts.
    local = store.create_local(**READER)
    assert store.check_password("READER", READER["password"]) == local
    assert store.check_password("reader", "wrong") is None
    with pytest.raises(UserError):
        store.update(identity.id, password="another-password")
    with pytest.raises(UserError):
        store.create_local("with:colon", "fixture-password")
    for change in (lambda: store.update(1, role="requester"), lambda: store.delete(1)):
        with pytest.raises(UserError):
            change()


def test_a_provider_name_never_passes_for_an_account_with_a_password(
    tmp_path: Path,
):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    store = UserStore(database)
    local = store.create_local(**READER)
    # The third one has a Cyrillic "а" in it.
    for number, name in enumerate(("reader", "READER", "re\u0430der"), 1):
        user = store.oidc_user(f"issuer\n{name}", name, role=None)
        assert user.id != local.id
        shown = f"{name} (OpenID Connect)"
        assert user.username == (shown if number == 1 else f"{shown} ({number})")
    assert store.oidc_user("issuer\nother", "someone", role=None).username == (
        "someone"
    )


def test_two_provider_accounts_are_never_shown_under_one_name(tmp_path: Path):
    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    store = UserStore(database)

    def sign_in(subject: str, name: str) -> str:
        return store.oidc_user(f"issuer\n{subject}", name, role=None).username

    assert sign_in("a", "Sam Poe") == "Sam Poe"
    assert sign_in("b", " sam  poe ") == "sam poe (2)"
    # A Cyrillic "о" and "е", and somebody whose name has the number already.
    assert sign_in("c", "Sam P\u043e\u0435") == "Sam P\u043e\u0435 (3)"
    assert sign_in("d", "Sam Poe (2)") == "Sam Poe (2) (2)"
    # Nobody's name changes with another sign-in, whoever comes first.
    assert sign_in("c", "Sam P\u043e\u0435") == "Sam P\u043e\u0435 (3)"
    assert sign_in("b", "sam poe") == "sam poe (2)"
    assert sign_in("a", "Sam Poe") == "Sam Poe"
    # A new name at the provider still arrives.
    assert sign_in("b", "Alex") == "Alex"
    assert sign_in("e", "\u0418\u0432\u0430\u043d") == "\u0418\u0432\u0430\u043d"
