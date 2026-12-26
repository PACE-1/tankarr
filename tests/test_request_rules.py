from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from test_requests import Site
from test_requests import site as site

from tankarr import notification_outbox, notify
from tankarr import requests as requests_module
from tankarr.config import normalize_notification_events, normalize_personal_ntfy_url
from tankarr.database import Database
from tankarr.notification_outbox import MAX_ATTEMPTS
from tankarr.request_notices import NOTICES_PER_HOUR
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


class Outside:
    """Every service on the internet; it keeps what it is sent."""

    def __init__(self, monkeypatch):
        self.sent: list[tuple[str, dict]] = []
        self.status = 200

        def handle(request: httpx.Request) -> httpx.Response:
            self.sent.append((str(request.url), json.loads(request.content)))
            return httpx.Response(
                self.status, headers={"Location": "http://192.0.2.1/inside"}
            )

        def client(**options):
            return httpx.AsyncClient(transport=httpx.MockTransport(handle), **options)

        monkeypatch.setattr(notification_outbox, "async_client", client)
        monkeypatch.setattr(notify, "async_client", client)

    def text(self) -> str:
        return json.dumps(self.sent)


@pytest.fixture
def outside(monkeypatch) -> Outside:
    return Outside(monkeypatch)


def deliver(site: Site) -> None:
    asyncio.run(site.app.state.notification_outbox.deliver_due())


def waiting(site: Site) -> list[dict]:
    with site.database.connect() as connection:
        rows = connection.execute("SELECT * FROM notification_outbox ORDER BY id")
        return [dict(row) for row in rows]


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


# ------------------------------------------------------------ notifications


def hear(site: Site, client, channel="ntfy", address="reader-topic", **more):
    site.app.state.settings.personal_notifications = True
    answer = client.put(
        f"/api/notifications/{channel}", json={"address": address, **more}
    )
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_nothing_is_sent_before_it_is_turned_on(site, outside):
    site.app.state.settings.ntfy_url = "https://ntfy.example"
    assert site.reader.get("/api/notifications").json() == {
        "enabled": False,
        "ntfy_server": None,
        "channels": [],
    }
    refused = site.reader.put("/api/notifications/ntfy", json={"address": "a-topic-1"})
    assert refused.status_code == 409
    request = site.ask(site.reader)
    site.answer("approve", 1, request["id"])
    assert waiting(site) == []


def test_a_requester_hears_the_answer_and_the_arrival(site, outside):
    hear(site, site.reader)
    hear(site, site.second, "discord", DISCORD, events=["available"])
    first = site.ask(site.reader, scope="volumes", volumes=[1, 2])
    second = site.ask(site.second, scope="volumes", volumes=[1])
    other = site.ask(site.reader, 2)
    series = site.answer("approve", 1, first["id"], second["id"])["library_manga_id"]
    site.answer("decline", 2, other["id"], reason="Not‮ here")
    site.own(series, "1")
    site.own(series, "2")
    deliver(site)
    ntfy = [body for url, body in outside.sent if url == "https://ntfy.sh"]
    assert [(body["title"], body["message"]) for body in ntfy] == [
        ("Request approved", "Work 1\nIt will be in the library soon."),
        ("Request declined", "Work 2\nNot here"),
        ("Ready to read", "Work 1\nThe first part of your request is here."),
        ("Ready to read", "Work 1\nEverything you asked for is here."),
    ]
    [discord] = [body for url, body in outside.sent if url == DISCORD]
    assert discord["allowed_mentions"] == {"parse": []}
    assert series not in outside.text() and ".cbz" not in outside.text()
    assert waiting(site) == []
    # A file that goes and comes back is no news.
    with site.database.connect() as connection:
        connection.execute("UPDATE chapter_release SET downloaded=0")
    site.sync()
    site.own(series, "1")
    assert waiting(site) == []


def test_a_title_above_a_new_limit_is_not_mentioned(site, outside):
    hear(site, site.reader)
    request = site.ask(site.reader, 66)
    site.admin.patch(f"/api/users/{reader_id(site)}", json={"content_limit": "safe"})
    site.answer("approve", 66, request["id"])
    assert waiting(site) == []


@pytest.mark.parametrize(
    ("channel", "address"),
    [
        ("ntfy", "http://127.0.0.1/topic"),
        ("ntfy", "../../admin/topic"),
        ("ntfy", "short"),
        ("ntfy", "topic-with-newline\n"),
        ("discord", "http://discord.com/api/webhooks/123456/" + "x" * 30),
        ("discord", "https://discord.com.example/api/webhooks/123456/" + "x" * 30),
        ("discord", "https://discord.com@192.0.2.1/api/webhooks/123456/" + "x" * 30),
        ("discord", "https://discord.com:8443/api/webhooks/123456/" + "x" * 30),
        ("discord", DISCORD + "/../../../users"),
        ("discord", DISCORD + "?wait=1"),
        ("discord", "https://192.0.2.1/api/webhooks/123456/" + "x" * 30),
    ],
)
def test_an_address_cannot_name_a_host(site, outside, channel, address):
    site.app.state.settings.personal_notifications = True
    answer = site.reader.put(f"/api/notifications/{channel}", json={"address": address})
    # A trailing line break is only white space.
    assert answer.status_code == (200 if address.endswith("\n") else 400)
    assert outside.sent == []


def test_a_redirect_is_not_followed_and_the_address_stays_hidden(site, outside):
    shown = hear(site, site.reader, "discord", DISCORD)
    assert DISCORD.rsplit("/", 1)[1] not in json.dumps(shown)
    assert shown["channels"][1]["hint"] == "…1234"
    assert site.second.get("/api/notifications").json()["channels"][1]["hint"] is None
    outside.status = 302
    test = site.reader.post("/api/notifications/discord/test")
    assert test.json() == {"ok": False}
    assert [url for url, _ in outside.sent] == [DISCORD]
    assert site.reader.post("/api/notifications/discord/test").status_code == 429
    assert site.second.post("/api/notifications/discord/test").status_code == 404
    # Null keeps the address, an empty one removes it.
    site.reader.put("/api/notifications/discord", json={"events": []})
    assert site.reader.get("/api/notifications").json()["channels"][1]["configured"]
    site.reader.put("/api/notifications/discord", json={"address": ""})
    assert not site.reader.get("/api/notifications").json()["channels"][1]["configured"]


def test_a_failed_delivery_is_tried_again_and_given_up(site, outside):
    hear(site, site.reader)
    request = site.ask(site.reader)
    site.answer("approve", 1, request["id"])
    outside.status = 500
    deliver(site)
    [row] = waiting(site)
    assert row["attempts"] == 1
    # Not before its time.
    deliver(site)
    assert len(outside.sent) == 1
    for _ in range(MAX_ATTEMPTS):
        with site.database.connect() as connection:
            connection.execute("UPDATE notification_outbox SET next_attempt_at=?",
                               (notification_outbox._in(-1),))  # fmt: skip
        deliver(site)
    assert len(outside.sent) == MAX_ATTEMPTS
    assert waiting(site) == []


def test_deleting_a_user_deletes_what_waits_for_them(site, outside):
    hear(site, site.reader)
    request = site.ask(site.reader)
    site.answer("approve", 1, request["id"])
    assert len(waiting(site)) == 1
    site.admin.delete(f"/api/users/{reader_id(site)}")
    assert waiting(site) == []
    with site.database.connect() as connection:
        assert not connection.execute("SELECT 1 FROM user_notification").fetchone()


def test_administrators_hear_about_new_requests(site, outside):
    settings = site.app.state.settings
    settings.ntfy_url = "https://ntfy.example"
    settings.webhook_url = "https://hook.example"
    settings.webhook_skip_events = "request_created"
    site.ask(site.reader, 1)
    assert waiting(site) == []
    settings.ntfy_on_request_created = True
    site.ask(site.reader, 2, note="see http://example.org")
    allow(site, auto_approve=True)
    site.ask(site.reader, 3, scope="volumes", volumes=[2])
    deliver(site)
    assert [url for url, _ in outside.sent] == ["https://ntfy.example"] * 2
    first, second = (body["message"] for _, body in outside.sent)
    assert first == "reader asks for the whole series [en]. It waits for your answer."
    assert second == "reader asks for volumes 2 [en]. It is approved automatically."
    # Asking and withdrawing in a loop does not flood them.
    allow(site)
    for _ in range(NOTICES_PER_HOUR):
        request = site.ask(site.reader, 9)
        site.reader.delete(f"/api/requests/{request['id']}")
    assert len(waiting(site)) == NOTICES_PER_HOUR - 2


def test_each_channel_leaves_out_its_own_events(site, outside):
    settings = site.app.state.settings
    settings.ntfy_url = "https://ntfy.example"
    settings.webhook_url = "https://hook.example"
    settings.ntfy_skip_events = "chapter_imported,download_failed"
    outside.status = 503
    notifier = site.service.notifier
    assert not asyncio.run(notifier.job_failed("Title", "detail"))
    assert [url for url, _ in outside.sent] == ["https://hook.example"]
    [row] = waiting(site)
    assert (row["channel"], row["user_id"], row["attempts"]) == ("webhook", None, 0)
    with site.database.connect() as connection:
        connection.execute("UPDATE notification_outbox SET next_attempt_at=?",
                           (notification_outbox._in(-1),))  # fmt: skip
    outside.status = 200
    deliver(site)
    assert outside.sent[1][1]["message"] == "detail"
    assert waiting(site) == []


def test_settings_are_checked():
    assert normalize_notification_events(" volume_released,Chapter_imported,") == (
        "chapter_imported,volume_released"
    )
    with pytest.raises(ValueError):
        normalize_notification_events("everything")
    assert normalize_personal_ntfy_url("https://ntfy.sh/") == "https://ntfy.sh"
    for wrong in ("ntfy.sh", "file:///etc/passwd", "https://user:placeholder@ntfy.sh"):
        with pytest.raises(ValueError):
            normalize_personal_ntfy_url(wrong)


def test_the_first_version_of_the_table_is_kept(site):
    request = site.ask(site.reader)
    path = site.database.path
    with sqlite3.connect(path) as connection:
        for column in ("size", "automatic", "told"):
            connection.execute(f"ALTER TABLE title_request DROP COLUMN {column}")
        connection.execute("DROP TABLE request_rule")
        connection.execute("DROP TABLE notification_outbox")
        connection.execute("DROP TABLE user_notification")
        connection.execute("PRAGMA user_version=27")
    database = Database(path)
    database.initialize()
    with database.connect() as connection:
        row = connection.execute("SELECT * FROM title_request").fetchone()
        assert (row["id"], row["automatic"], row["told"]) == (request["id"], 0, 0)


def test_what_the_library_covers_is_asked_for_once(site, monkeypatch):
    site.ask(site.admin, 1)
    site.answer("approve", 1, site.queue()[0]["requests"][0]["id"])
    allow(site, quota=1)
    assert site.ask(site.reader, 1)["state"] == "approved"
    assert "already" in site.ask(site.reader, 1, status=409)["detail"]
    assert site.ask(site.second, 1)["state"] == "approved"
    monkeypatch.setattr(requests_module, "MAX_COVERED", 3)
    wishes = [{"scope": "volumes", "volumes": [number]} for number in (1, 2, 3)]
    answers = [
        site.reader.post("/api/requests", json={"title_id": "mb:1", **wish})
        for wish in wishes
    ]
    assert [answer.status_code for answer in answers] == [201, 201, 409]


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


def test_a_name_from_an_identity_provider_is_plain_text(site, outside):
    settings = site.app.state.settings
    settings.ntfy_on_request_created = True
    settings.webhook_url = "http://hook.example.test/"
    settings.discord_webhook_url = DISCORD
    users = site.app.state.users
    name = "bob\n# [here](http://192.0.2.1)\u202egnp"
    user = users.oidc_user("issuer\nsubject", name, role=None)
    assert user.username == "bob # [here](http://192.0.2.1)gnp"
    assert users.oidc_user("issuer\nother", "\u202e", role=None).username
    session = site.app.state.authentication.create_session(remember=False, user=user)
    site.ask(TestClient(site.app, cookies={"tankarr_session": session}), 1)
    deliver(site)
    [embed] = [sent["embeds"][0] for _url, sent in outside.sent if "embeds" in sent]
    assert embed["description"].startswith(
        r"bob \# [here]\(http\://192.0.2.1)gnp asks for"
    )
