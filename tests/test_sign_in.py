"""Signing in with more than one account: sessions, waiting and the first
administrator's own rights."""

from __future__ import annotations

import asyncio
import base64

import httpx
import pytest
from fastapi.testclient import TestClient
from test_security_hardening import FakeClock
from test_users import LOGIN, READER, add_reader, app, sign_in  # noqa: F401

from tankarr import users as users_module
from tankarr.app import create_app
from tankarr.auth import LoginThrottle

DEPUTY = {"username": "deputy", "password": "deputy-password"}
SIGN_IN = "/api/auth/login"


def at_address(app, address: str, **options) -> TestClient:  # noqa: F811
    return TestClient(app, client=(address, 1), **options)


def basic(username: str, password: str) -> dict[str, str]:
    credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
    return {"Authorization": f"Basic {credentials}"}


def at_once(app, requests: list[dict]) -> list[int]:  # noqa: F811
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://testserver"
        ) as client:
            return await asyncio.gather(*(client.request(**each) for each in requests))

    return [answer.status_code for answer in asyncio.run(run())]


# --- the account of a session is the one that was checked


@pytest.mark.parametrize("change", ["deleted", "password", "disabled"])
def test_an_account_that_changes_during_the_sign_in_gets_no_session(
    app,  # noqa: F811
    monkeypatch,
    change,
):
    number = int(add_reader(sign_in(app, LOGIN)).rsplit("/", 1)[1])
    compare = users_module.password_matches

    def changed_meanwhile(password, stored):
        answer = compare(password, stored)
        users = app.state.users
        if change == "deleted":
            users.delete(number)
        elif change == "password":
            users.update(number, password="new-password-1")
        else:
            users.update(number, disabled=True)
        return answer

    monkeypatch.setattr(users_module, "password_matches", changed_meanwhile)
    client = TestClient(app)
    answer = client.post(SIGN_IN, json={**READER, "remember_me": True})
    assert answer.status_code == 401
    assert not client.get("/api/auth/status").json()["authenticated"]


def test_a_session_of_a_deleted_account_is_nobody(app):  # noqa: F811
    path = add_reader(sign_in(app, LOGIN))
    user = app.state.users.get(int(path.rsplit("/", 1)[1]))
    app.state.users.delete(user.id)
    manager = app.state.authentication
    assert (
        manager.session_user(manager.create_session(remember=True, user=user)) is None
    )
    with pytest.raises(AttributeError):
        manager.create_session(remember=True, user=None)


# --- waiting after wrong passwords


def test_a_sign_in_takes_back_only_its_own_failures(app):  # noqa: F811
    add_reader(sign_in(app, LOGIN))
    client = TestClient(app)
    answers = []
    for number in range(8):
        wrong = {"username": "owner", "password": f"wrong-{number}"}
        answers.append(client.post(SIGN_IN, json=wrong).status_code)
        client.post(SIGN_IN, json=READER)
    assert answers == [401] * 5 + [429] * 3


@pytest.mark.parametrize("name", ["reader", "Reader"])
def test_a_shared_name_is_not_forgiven_by_the_added_user(app, name):  # noqa: F811
    """Wrong passwords for it may have been meant for the first administrator."""

    add_reader(sign_in(app, LOGIN))
    app.state.settings.auth_username = name
    clock = FakeClock()
    app.state.authentication.throttle._clock = clock
    client = TestClient(app)
    answers = []
    for number in range(8):
        wrong = {"username": name, "password": f"wrong-{number}"}
        answers.append(client.post(SIGN_IN, json=wrong).status_code)
        client.post(SIGN_IN, json=READER)
    assert answers == [401] * 5 + [429] * 3
    # It is a wait, not a lock, and the first administrator's own sign-in ends it.
    clock.now += LoginThrottle.MAX_DELAY_SECONDS
    assert client.post(SIGN_IN, json=READER).status_code == 200
    owner = {"username": name, "password": LOGIN["password"]}
    assert client.post(SIGN_IN, json=owner).status_code == 200
    assert not app.state.authentication.throttle._clients


def test_a_typed_name_is_neither_kept_nor_logged(app, caplog):  # noqa: F811
    """People type a password into the wrong field, and it may be long."""

    add_reader(sign_in(app, LOGIN))
    typed = "Fixture-Password" + "\U0001f600" * 40
    client = TestClient(app)
    client.post(SIGN_IN, json={"username": typed, "password": "x"})
    client.get("/api/manga", headers=basic(typed, "y"))
    throttle = app.state.authentication.throttle
    [entry] = throttle._clients.values()
    [(kept, failures)] = entry.failures.items()
    assert failures == 2 and len(kept) == 32
    state = repr(throttle._clients) + repr(throttle._repeats)
    assert "fixture-password" not in (state + caplog.text).casefold()
    assert caplog.text.count("for account (unknown name) from") == 2
    # The names of accounts stay in the log.
    for name in ("owner", "READER"):
        client.post(SIGN_IN, json={"username": name, "password": "x"})
        assert f"Sign-in failed for account {name!r} from" in caplog.text


def test_with_one_account_a_sign_in_takes_back_everything(app):  # noqa: F811
    client = TestClient(app)
    for number in range(4):
        wrong = {"username": f"onwer{number}", "password": "fixture-password"}
        assert client.post(SIGN_IN, json=wrong).status_code == 401
    assert client.post(SIGN_IN, json=LOGIN).status_code == 200
    for number in range(4):
        wrong = {"username": "owner", "password": f"wrong-{number}"}
        assert client.post(SIGN_IN, json=wrong).status_code == 401
    assert client.post(SIGN_IN, json=LOGIN).status_code == 200


def test_wrong_passwords_elsewhere_do_not_keep_the_owner_out(app):  # noqa: F811
    add_reader(sign_in(app, LOGIN))
    for host in range(1, 5):
        for number in range(6):
            wrong = {"username": "owner", "password": f"wrong-{host}-{number}"}
            at_address(app, f"203.0.113.{host}").post(SIGN_IN, json=wrong)
    home = at_address(app, "198.51.100.7")
    assert home.post(SIGN_IN, json=LOGIN).status_code == 200


@pytest.mark.parametrize("accounts", [1, 2])
@pytest.mark.parametrize("way", ["form", "header"])
@pytest.mark.parametrize("same", [True, False])
def test_wrong_passwords_sent_at_once_wait_like_one_after_another(
    app,  # noqa: F811
    accounts,
    way,
    same,
):
    if accounts == 2:
        add_reader(sign_in(app, LOGIN))
    requests = []
    for number in range(60):
        password = "wrong" if same else f"wrong-{number}"
        login = {"username": "owner", "password": password}
        requests.append(
            {"method": "POST", "url": SIGN_IN, "json": login}
            if way == "form"
            else {
                "method": "GET",
                "url": "/api/manga",
                "headers": basic(*login.values()),
            }
        )
    answers = at_once(app, requests)
    assert (answers.count(401), answers.count(429)) == (5, 55)


@pytest.mark.parametrize("way", ["form", "header"])
def test_a_right_guess_behind_many_wrong_ones_is_not_looked_at(app, way):  # noqa: F811
    add_reader(sign_in(app, LOGIN))
    logins = [{**LOGIN, "password": f"wrong-{number}"} for number in range(20)]
    answers = at_once(
        app,
        [
            {"method": "POST", "url": SIGN_IN, "json": login}
            if way == "form"
            else {
                "method": "GET",
                "url": "/api/manga",
                "headers": basic(*login.values()),
            }
            for login in [*logins, LOGIN]
        ],
    )
    assert answers == [401] * 5 + [429] * 16


def test_a_right_password_sent_many_times_at_once_is_checked_once(
    app,  # noqa: F811
    monkeypatch,
):
    add_reader(sign_in(app, LOGIN))
    checked = []
    compare = users_module.password_matches

    def counted(password, stored):
        checked.append(password)
        return compare(password, stored)

    monkeypatch.setattr(users_module, "password_matches", counted)
    page = {"method": "GET", "url": "/api/manga"}
    for login in (READER, LOGIN):
        requests = [{**page, "headers": basic(*login.values())}] * 30
        assert at_once(app, requests) == [200] * 30
    assert checked == [READER["password"]]


@pytest.mark.parametrize("username", ["owner", "reader", "nobody"])
def test_the_answers_do_not_tell_which_accounts_exist(app, username):  # noqa: F811
    add_reader(sign_in(app, LOGIN))
    client = TestClient(app)
    answers = [
        client.post(SIGN_IN, json={"username": username, "password": f"wrong-{n}"})
        for n in range(6)
    ]
    assert [answer.status_code for answer in answers] == [401] * 5 + [429]
    assert {answer.text for answer in answers[:5]} == {
        '{"detail":"Invalid username or password"}'
    }


@pytest.mark.parametrize(
    "outdated", [basic("owner", "last-years-password"), {"X-Api-Key": "f" * 64}]
)
def test_an_app_with_an_old_password_only_slows_itself_down(app, outdated):  # noqa: F811
    old = TestClient(app, headers=outdated)
    codes = [old.get("/api/manga").status_code for _ in range(20)]
    assert codes == [401] * 5 + [429] * 15
    assert TestClient(app).post(SIGN_IN, json=LOGIN).status_code == 200
    other = TestClient(app, headers=basic(*LOGIN.values()))
    assert other.get("/api/manga").status_code == 200


def test_a_password_next_to_the_calendar_key_is_not_looked_at(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    key = admin.post("/api/calendar/feed").json()["key"]
    for password in ("wrong", READER["password"]):
        answer = TestClient(app).get(
            "/api/calendar.ics", params={"key": key}, headers=basic("reader", password)
        )
        assert answer.status_code == 200


def test_the_throttle_remembers_a_bounded_number_of_things():
    clock = FakeClock()
    throttle = LoginThrottle(clock=clock)
    for number in range(100):
        throttle.failed("203.0.113.9", f"name-{number}", f"credential-{number}")
    assert throttle.retry_after("203.0.113.9") == LoginThrottle.MAX_DELAY_SECONDS
    [entry] = throttle._clients.values()
    assert len(entry.failures) <= LoginThrottle.MAX_ACCOUNTS + 1 and entry.total == 100
    for number in range(LoginThrottle.MAX_CLIENTS + 10):
        throttle.failed(str(number), "", "credential")
    assert len(throttle._clients) == len(throttle._repeats) == LoginThrottle.MAX_CLIENTS

    assert [throttle.begin("client") for _ in range(6)] == [0.0] * 5 + [1.0]
    for _ in range(5):
        throttle.finish("client", failed=False)
    assert "client" not in throttle._clients
    clock.now += LoginThrottle.FORGET_AFTER_SECONDS + 1
    assert throttle.retry_after("203.0.113.9") == 0.0


# --- one name, one person


@pytest.mark.parametrize("name", ["READER", " reader", "\uff52eader", "re\u0301ader"])
def test_two_people_cannot_have_the_same_name(app, name):  # noqa: F811
    admin = sign_in(app, LOGIN)
    taken = "r\u00e9ader" if "\u0301" in name else "reader"
    login = {"username": taken, "password": "reader-password"}
    assert admin.post("/api/users", json=login).status_code == 201
    assert admin.post("/api/users", json={**login, "username": name}).status_code == 409
    answer = admin.put("/api/settings", json={"auth_username": name})
    assert answer.status_code == 409
    assert app.state.settings.auth_username == "owner"
    # Nor can a new user take the first administrator's.
    app.state.settings.auth_username = "somebody"
    other = {**login, "username": "Some\uff42ody "}
    assert app.state.users.name_taken("somebody") is False
    assert (
        sign_in(app, {**LOGIN, "username": "somebody"})
        .post("/api/users", json=other)
        .status_code
        == 409
    )


@pytest.mark.parametrize("disabled", [False, True])
def test_a_name_from_the_environment_that_a_user_has_opens_the_lesser_account(
    app,  # noqa: F811
    caplog,
    disabled,
):
    add_reader(sign_in(app, LOGIN))
    app.state.users.update(2, disabled=disabled)
    settings = app.state.settings.model_copy(update={"auth_username": "reader"})
    server = create_app(settings)
    assert "same user name as an added user" in caplog.text
    # Different passwords: everybody is themselves.
    owner = {"username": "reader", "password": LOGIN["password"]}
    assert sign_in(server, owner).get("/api/users").status_code == 200
    assert (
        TestClient(server, headers=basic(*owner.values())).get("/api/users").status_code
        == 200
    )
    # The same password.
    settings.auth_password = READER["password"]
    client = TestClient(server)
    answer = client.post(SIGN_IN, json=READER)
    header = TestClient(server, headers=basic(*READER.values())).get("/api/users")
    if disabled:
        assert (answer.status_code, header.status_code) == (401, 401)
    else:
        assert answer.json()["role"] == "requester"
        assert header.status_code == 403
    # Another way in stays: the API key.
    key = server.state.authentication.api_key()
    script = TestClient(server, headers={"X-Api-Key": key})
    assert script.get("/api/users").status_code == 200


# --- what belongs to the first administrator


def test_another_administrator_cannot_become_the_first(app):  # noqa: F811
    owner = sign_in(app, LOGIN)
    owner.post("/api/users", json={**DEPUTY, "role": "admin"})
    deputy = sign_in(app, DEPUTY)
    key = owner.get("/api/auth/api-key").json()["api_key"]
    assert deputy.get("/api/auth/api-key").status_code == 403
    assert deputy.post("/api/auth/api-key/regenerate").status_code == 403
    for name, value in (
        ("auth_password", "another-password"),
        ("auth_username", "somebody"),
        ("auth_method", "basic"),
        ("auth_required_for_local", False),
        ("auth_trusted_proxies", "192.0.2.0/24"),
    ):
        changes = {name: value, "backup_retention_count": 3}
        assert deputy.put("/api/settings", json=changes).status_code == 403
    assert sign_in(app, LOGIN).get("/api/users").status_code == 200
    assert app.state.settings.backup_retention_count != 3
    # Choosing Komga saves its connection too: refused as a whole as well.
    changes = {
        "reader_kind": "komga",
        "reader_url": "http://komga.example",
        "reader_api_key": "fixture-key",
        "auth_method": "basic",
    }
    assert deputy.put("/api/settings", json=changes).status_code == 403
    saved = app.state.database.get_setting_overrides()
    assert not [name for name in saved if name.startswith(("reader_", "komga_"))]
    assert not app.state.settings.komga_link_enabled
    changes = {"backup_retention_count": 3}
    assert deputy.put("/api/settings", json=changes).status_code == 200

    # A backup holds the first administrator's login.
    name = deputy.post("/api/system/backup").json()["name"]
    download = f"/api/system/backups/{name}/download"
    assert deputy.get(download).status_code == 403
    assert owner.get(download).status_code == 200

    # The API key and an installation that needs no login stay the owner.
    script = TestClient(app, headers={"X-Api-Key": key})
    assert script.get("/api/auth/api-key").json()["api_key"] == key
    app.state.settings.auth_required_for_local = False
    home = at_address(app, "10.0.0.20")
    assert home.get("/api/auth/api-key").status_code == 200
