from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException
from test_requests import Site
from test_requests import site as site

from tankarr.database import Database
from tankarr.request_rules import wish_size
from tankarr.service import RecoveryBlocked

DISCORD = "https://discord.com/api/webhooks/123456789/" + "placeholder-token-1234"


def reader_id(site: Site, name: str = "reader") -> int:
    users = site.admin.get("/api/users").json()["users"]
    return next(user["id"] for user in users if user["username"] == name)


def allow(site: Site, name: str = "reader", **rule) -> None:
    answer = site.admin.put(f"/api/requests/rules/{reader_id(site, name)}", json=rule)
    assert answer.status_code == 200, answer.text


def quota(client) -> dict | None:
    return client.get("/api/requests/options").json()["quota"]


# ------------------------------------------------------------------- limits


def test_a_limit_counts_titles_and_gives_back(site):
    assert quota(site.reader) is None
    allow(site, quota=2)
    first = site.ask(site.reader, 1)
    second = site.ask(site.reader, 2)
    assert quota(site.reader) == {"limit": 2, "unit": "titles", "days": 30, "left": 0}
    assert "0 of 2" in site.ask(site.reader, 3, status=409)["detail"]
    # Nobody else is affected.
    site.ask(site.second, 3)
    site.answer("decline", 1, first["id"])
    site.ask(site.reader, 3)
    site.reader.delete(f"/api/requests/{second['id']}")
    assert quota(site.reader)["left"] == 1
    # An approved request keeps its share, also when the series is deleted.
    fourth = site.ask(site.reader, 4)
    manga_id = site.answer("approve", 4, fourth["id"])["library_manga_id"]
    with site.database.connect() as connection:
        connection.execute("DELETE FROM manga WHERE id=?", (manga_id,))
    assert quota(site.reader)["left"] == 0
    with site.database.connect() as connection:
        connection.execute("UPDATE title_request SET created_at='2020-01-01'")
    assert quota(site.reader)["left"] == 2


def test_a_limit_counts_volumes(site):
    allow(site, quota=1, quota_unit="volumes", quota_days=1)
    site.ask(site.reader, 9, scope="volumes", volumes=[1])
    assert site.ask(site.reader, 8, scope="volumes", volumes=[1], status=409) == {
        "detail": "This asks for 1 volume. You have 0 of 1 left for 1 day"
    }
    site.answer("decline", 9, site.queue()[0]["requests"][0]["id"])
    allow(site, quota=4, quota_unit="volumes", quota_days=7)
    site.ask(site.reader, 1, scope="volumes", volumes=[1, 2, 2])
    # The catalogue says three volumes.
    site.ask(site.reader, 2, status=409)
    site.ask(site.reader, 2, scope="future")
    assert quota(site.reader)["left"] == 1
    # What the library already looks for costs nothing.
    second = site.ask(site.second, 3)
    site.answer("approve", 3, second["id"])
    assert site.ask(site.reader, 3)["state"] == "approved"
    assert quota(site.reader)["left"] == 1
    allow(site, quota=0)
    site.ask(site.reader, 5, status=409)
    assert wish_size("all", (), {"chapter_count": "91"}) == 11
    assert wish_size("all", (), {"volume_count": "many"}) == 1


def test_a_limit_holds_for_requests_at_the_same_moment(site):
    allow(site, quota=2)
    account = reader_id(site)
    user = site.app.state.users.get(account).principal()
    from tankarr.requests import RequestError, Wish

    def ask(number: int) -> bool:
        try:
            site.requests.store.create(
                user, str(number), Wish(), {"title": "Work"}, manga_id=None,
                covered=False, progress="none",
            )  # fmt: skip
        except RequestError:
            return False
        return True

    with ThreadPoolExecutor(8) as pool:
        assert sum(pool.map(ask, range(10, 26))) == 2


def test_only_administrators_set_rules_and_only_for_requesters(site):
    account = reader_id(site)
    path = f"/api/requests/rules/{account}"
    assert site.reader.put(path, json={"auto_approve": True}).status_code == 403
    assert site.reader.get("/api/requests/rules").status_code == 403
    assert site.admin.put("/api/requests/rules/1", json={}).status_code == 404
    assert site.admin.put("/api/requests/rules/999", json={}).status_code == 404
    assert site.admin.put(path, json={"quota": -1}).status_code == 422
    rules = site.admin.get("/api/requests/rules").json()["rules"]
    assert rules[str(account)] == {
        "quota": None,
        "quota_unit": "titles",
        "quota_days": 30,
        "auto_approve": False,
    }


# ------------------------------------------------------- automatic approval


def test_a_trusted_user_is_approved_at_once(site):
    assert site.ask(site.second)["state"] == "pending"
    allow(site, auto_approve=True, quota=1)
    assert site.ask(site.reader)["state"] == "approved"
    [series] = site.series()
    # Only their own request: the other one now asks for an existing series.
    [group] = site.queue()
    assert group["library_manga_id"] == series["id"]
    assert [row["username"] for row in group["requests"]] == ["second"]
    # Trust does not lift the limit.
    site.ask(site.reader, 2, status=409)


def test_automatic_approval_waits_for_what_is_down(site, monkeypatch):
    allow(site, auto_approve=True)
    real = site.requests.adds.add

    async def blocked(*_args, **_options):
        raise RecoveryBlocked("not now")

    monkeypatch.setattr(site.requests.adds, "add", blocked)
    assert site.ask(site.reader)["state"] == "pending"
    site.sync()
    assert site.states(site.reader) == ["pending"]
    monkeypatch.setattr(site.requests.adds, "add", real)
    site.sync()
    assert site.states(site.reader) == ["approved"]


def test_a_failed_automatic_approval_goes_to_the_administrator(site, monkeypatch):
    allow(site, auto_approve=True)

    async def gone(*_args, **_options):
        raise HTTPException(404, "Catalogue record not found")

    monkeypatch.setattr(site.requests.adds, "add", gone)
    request = site.ask(site.reader)
    assert (request["state"], request["open"], request["reason"]) == (
        "failed",
        True,
        "",
    )
    assert len(site.queue()) == 1
    monkeypatch.undo()


def test_taking_the_trust_away_stops_what_still_waits(site, monkeypatch):
    allow(site, auto_approve=True)

    async def blocked(*_args, **_options):
        raise RecoveryBlocked("not now")

    with monkeypatch.context() as patch:
        patch.setattr(site.requests.adds, "add", blocked)
        site.ask(site.reader)
    allow(site, auto_approve=False)
    site.sync()
    assert site.states(site.reader) == ["pending"]
    assert site.series() == []


def test_the_first_version_of_the_table_is_kept(site):
    request = site.ask(site.reader)
    path = site.database.path
    with sqlite3.connect(path) as connection:
        for column in ("size", "automatic"):
            connection.execute(f"ALTER TABLE title_request DROP COLUMN {column}")
        connection.execute("DROP TABLE request_rule")
        connection.execute("PRAGMA user_version=27")
    database = Database(path)
    database.initialize()
    with database.connect() as connection:
        row = connection.execute("SELECT * FROM title_request").fetchone()
        assert (row["id"], row["automatic"]) == (request["id"], 0)


def test_automatic_approval_follows_a_new_content_limit(site, monkeypatch):
    allow(site, auto_approve=True)

    async def blocked(*_args, **_options):
        raise RecoveryBlocked("not now")

    with monkeypatch.context() as patch:
        patch.setattr(site.requests.adds, "add", blocked)
        site.ask(site.reader, 1)
        site.ask(site.reader, 66)
    site.admin.patch(site.reader_path, json={"content_limit": "safe"})
    site.sync()
    assert [series["title"] for series in site.series()] == ["Work 1"]
    # An administrator decides about the other.
    [left] = site.queue()
    assert (left["external_id"], left["requests"][0]["state"]) == ("66", "failed")
