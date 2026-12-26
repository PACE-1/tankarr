"""Limited keys of a user: what they open, for whom and for how long."""

from __future__ import annotations

import logging
import re
import sqlite3
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from test_access import rate
from test_users import LOGIN, READER, add_reader, app, sign_in  # noqa: F401

from tankarr.access import Access
from tankarr.auth import LoginThrottle
from tankarr.redaction import redact_secrets
from tankarr.route_policies import ROUTE_POLICIES

KEYS = "/api/auth/keys"
STATUS = "/api/v1/status"


def new_key(client: TestClient, *scopes: str) -> str:
    answer = client.post(KEYS, json={"name": "Phone", "scopes": scopes})
    assert answer.status_code == 201, answer.text
    assert answer.headers["cache-control"] == "no-store"
    return answer.json()["key"]


def with_key(app, key: str, header: str = "X-Api-Key") -> TestClient:  # noqa: F811
    value = f"Bearer {key}" if header == "Authorization" else key
    return TestClient(app, headers={header: value}, raise_server_exceptions=False)


class Unlimited(LoginThrottle):
    def _wait(self, client: str, credential: str) -> float:
        return 0.0


def test_a_key_opens_the_routes_of_its_scope_and_no_other(app):  # noqa: F811
    app.state.authentication.throttle = Unlimited()
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    reader = sign_in(app, READER)
    keys = {
        (role, scope): new_key(client, scope)
        for role, client, scopes in (
            ("admin", admin, ("reading", "requests", "metrics", "release-push")),
            ("requester", reader, ("reading", "requests")),
        )
        for scope in scopes
    }
    for (role, scope), key in keys.items():
        client = with_key(app, key)
        for route, policy in ROUTE_POLICIES.items():
            method, path = route.split(" ")
            if method == "MOUNT" or policy.access is Access.PUBLIC:
                continue
            address = re.sub(r"\{[^}]+\}", "1", path)
            answer = client.request(method, address)
            expected = policy.scope in {scope, "status"}
            assert (answer.status_code != 403) is expected, (role, scope, route)
            assert answer.status_code != 401


def test_what_each_scope_opens_is_a_reviewed_list():
    opened: dict[str, int] = {}
    for policy in ROUTE_POLICIES.values():
        if policy.scope:
            opened[policy.scope] = opened.get(policy.scope, 0) + 1
            if policy.scope in {"metrics", "release-push", "calendar"}:
                assert policy.access is Access.ADMIN
    assert opened == {
        "calendar": 1,
        "metrics": 1,
        "release-push": 1,
        "reading": 13,
        "requests": 4,
        "status": 1,
    }


def test_a_key_is_shown_once_and_stored_as_a_digest(app, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    admin = sign_in(app, LOGIN)
    key = new_key(admin, "reading")
    assert re.fullmatch(r"tk_[a-z2-7]{32}", key)
    listed = admin.get(KEYS)
    assert listed.json()["keys"][0]["username"] == "owner"
    assert key not in listed.text and "digest" not in listed.text
    assert with_key(app, key).get(STATUS).json()["scopes"] == ["reading"]
    # Also when somebody types it as the user name.
    assert TestClient(app).get("/api/manga", auth=(key, "")).status_code == 401
    login = {"username": key, "password": "x"}
    assert TestClient(app).post("/api/auth/login", json=login).status_code == 401
    assert key not in caplog.text
    assert redact_secrets(f"for {key!r}") == "for '[redacted]'"
    with app.state.database.connect() as connection:
        dump = "\n".join(connection.iterdump())
    assert key not in dump and key[3:] not in dump


@pytest.mark.parametrize("header", ["X-Api-Key", "Authorization"])
def test_a_key_works_in_either_header_and_not_in_the_address(app, header):  # noqa: F811
    key = new_key(sign_in(app, LOGIN), "reading")
    assert with_key(app, key, header).get("/api/manga").status_code == 200
    # A first letter that a phone made a capital is no obstacle.
    assert with_key(app, key.capitalize(), header).get(STATUS).status_code == 200
    for name in ("key", "api_key", "apikey"):
        assert TestClient(app).get("/api/manga", params={name: key}).status_code == 401


def test_a_requester_gets_only_keys_for_a_requester(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    reader = sign_in(app, READER)
    assert reader.get(KEYS).json() == {
        "keys": [],
        "scopes": ["reading", "requests"],
        "sign_in_days": None,
    }
    for scopes, status in (
        (["metrics"], 403),
        (["reading", "release-push"], 403),
        (["everything"], 422),
        ([], 422),
        (["status"], 422),
    ):
        body = {"name": "x", "scopes": scopes}
        assert reader.post(KEYS, json=body).status_code == status
    # Nor does a key make another key.
    client = with_key(app, new_key(reader, "reading", "requests"))
    assert client.get(KEYS).status_code == 403
    body = {"name": "x", "scopes": ["reading"]}
    assert client.post(KEYS, json=body).status_code == 403


def test_a_key_never_allows_more_than_its_user_may_now(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    account = add_reader(admin, role="admin")
    other = sign_in(app, READER)
    client = with_key(app, new_key(other, "metrics", "reading"))
    assert client.get("/metrics").status_code == 200
    # A key of an administrator reads like a requester.
    assert "library_path" not in client.get("/api/manga/series-1").text

    admin.patch(account, json={"role": "requester"})
    assert client.get("/metrics").status_code == 403
    assert client.get("/api/manga/series-1").status_code == 200
    rate(app, "series-1", "mangabaka", "erotica")
    admin.patch(account, json={"content_limit": "safe"})
    assert client.get("/api/manga/series-1").status_code == 404
    assert client.get("/api/reader/books/book-1/pages/0").status_code == 404
    assert client.get("/api/manga?fresh=true").json() == []
    admin.patch(account, json={"disabled": True})
    assert client.get(STATUS).status_code == 401
    admin.patch(account, json={"disabled": False})
    assert client.get(STATUS).status_code == 200

    assert admin.delete(account).status_code == 204
    assert client.get(STATUS).status_code == 401
    assert admin.get(KEYS).json()["keys"] == []
    with app.state.database.connect() as connection:
        assert not connection.execute("SELECT 1 FROM api_key").fetchall()


def test_revoking_works_at_once_and_only_for_ones_own(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    reader = sign_in(app, READER)
    of_admin, of_reader = new_key(admin, "reading"), new_key(reader, "reading")
    first, second = (key["id"] for key in admin.get(KEYS).json()["keys"])
    assert [key["id"] for key in reader.get(KEYS).json()["keys"]] == [second]
    assert reader.delete(f"{KEYS}/{first}").status_code == 404
    assert with_key(app, of_admin).get(STATUS).json()["username"] == "owner"

    assert admin.delete(f"{KEYS}/{second}").status_code == 204
    assert with_key(app, of_reader).get(STATUS).status_code == 401
    assert reader.delete(f"{KEYS}/{second}").status_code == 404
    assert admin.delete(f"{KEYS}/{first}").status_code == 204
    assert with_key(app, of_admin).get(STATUS).status_code == 401


def test_a_wrong_key_is_refused_even_where_no_login_is_needed(app):  # noqa: F811
    app.state.settings.auth_required_for_local = False
    admin = TestClient(app, client=("192.0.2.1", 1))
    admin.post("/api/auth/login", json=LOGIN)
    key = new_key(admin, "reading")
    [listed] = admin.get(KEYS).json()["keys"]
    home = {"client": ("127.0.0.1", 1)}
    assert TestClient(app, **home).get("/api/settings").status_code == 200
    with_it = TestClient(app, headers={"X-Api-Key": key}, **home)
    assert with_it.get("/api/settings").status_code == 403
    admin.delete(f"{KEYS}/{listed['id']}")
    assert with_it.get("/api/settings").status_code == 401
    # A session next to it does not help either.
    assert admin.get("/api/manga", headers={"X-Api-Key": key}).status_code == 401


def test_an_app_with_a_deleted_key_slows_nobody_down(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    old, good = (with_key(app, new_key(admin, "reading")) for _ in range(2))
    [first, _second] = admin.get(KEYS).json()["keys"]
    admin.delete(f"{KEYS}/{first['id']}")
    codes = [old.get("/api/manga").status_code for _ in range(10)]
    assert codes == [401] * 10
    assert good.get("/api/manga").status_code == 200
    assert TestClient(app).post("/api/auth/login", json=LOGIN).status_code == 200


def test_a_key_works_while_its_address_waits(app):  # noqa: F811
    phone = with_key(app, new_key(sign_in(app, LOGIN), "reading"))
    for number in range(5):
        wrong = {**LOGIN, "password": f"wrong-{number}"}
        TestClient(app).post("/api/auth/login", json=wrong)
    assert TestClient(app).post("/api/auth/login", json=LOGIN).status_code == 429
    assert phone.get("/api/manga").status_code == 200


def test_an_upgrade_from_the_previous_schema_adds_the_table(app):  # noqa: F811
    database = app.state.database
    with database.connect() as connection:
        connection.execute("DROP TABLE api_key")
        connection.execute("PRAGMA user_version=25")
    database.initialize()
    with sqlite3.connect(Path(database.path)) as connection:
        assert connection.execute("SELECT count(*) FROM api_key").fetchone() == (0,)
