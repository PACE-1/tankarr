"""Releases pushed by another tool, and the key that only does that."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tankarr.app import create_app
from tankarr.auth import AuthenticationManager
from tests.test_auth import _settings
from tests.test_end_to_end_chain import TITLE, Chain, catalogue_work

PUSH = "/api/release/push"
KEY = "/api/auth/release-push-key"
LOGIN = ("fixture-user", "fixture-password")
RELEASE = f"{TITLE} v01 (2021) (Digital) (Group)"


@pytest.fixture
def client(tmp_path: Path):
    settings = _settings(
        tmp_path,
        auth_method="forms",
        auth_username=LOGIN[0],
        auth_password=LOGIN[1],
    )
    with TestClient(create_app(settings)) as client:
        client.key_path = settings.data_dir / "release-push-key"
        yield client


def test_there_is_no_key_until_the_operator_creates_one(client):
    assert client.get(KEY, auth=LOGIN).json() == {"api_key": None}
    assert not client.key_path.exists()
    assert client.post(PUSH, json={"title": RELEASE}).status_code == 401
    assert client.post(KEY).status_code == 401
    assert not client.key_path.exists()


def test_the_key_opens_the_push_and_nothing_else(client):
    key = client.post(KEY, auth=LOGIN).json()["api_key"]
    assert client.key_path.stat().st_mode & 0o777 == 0o600
    headers = {"X-Api-Key": key}
    answer = client.post(PUSH, json={"title": RELEASE}, headers=headers)
    assert answer.status_code == 200
    assert answer.json() == {
        "status": "rejected",
        "accepted": False,
        "reasons": ["no wanted series has this name"],
        "manga_id": None,
    }
    bearer = {"Authorization": f"Bearer {key}"}
    assert client.post(PUSH, json={"title": "x"}, headers=bearer).status_code == 200
    # In the address it would end up in access logs.
    assert client.post(f"{PUSH}?apikey={key}", json={"title": "x"}).status_code == 401


def test_no_other_route_or_method_accepts_the_key(client, tmp_path: Path):
    key = client.post(KEY, auth=LOGIN).json()["api_key"]
    manager = AuthenticationManager(client.app.state.settings)
    opened = set()
    routes = [
        (method, route.path)
        for route in client.app.routes
        for method in getattr(route, "methods", None) or ()
    ]
    assert len(routes) > 100
    for method, path in [*routes, ("GET", PUSH), ("POST", f"{PUSH}/")]:
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "headers": [(b"x-api-key", key.encode())],
        }
        assert not manager.request_authenticated(scope), (method, path)
        if manager.release_push_authenticated(scope):
            opened.add((method, path))
    assert opened == {("POST", PUSH)}
    for method, path in (("GET", "/api/manga"), ("GET", KEY), ("POST", KEY)):
        answer = client.request(method, path, headers={"X-Api-Key": key})
        assert answer.status_code == 401


def test_a_replaced_or_deleted_key_stops_at_once_and_guesses_are_slowed(client):
    def push(key: str) -> int:
        headers = {"X-Api-Key": key}
        return client.post(PUSH, json={"title": "x"}, headers=headers).status_code

    old = client.post(KEY, auth=LOGIN).json()["api_key"]
    new = client.post(KEY, auth=LOGIN).json()["api_key"]
    assert (push(old), push(new)) == (401, 200)
    assert client.delete(KEY, auth=LOGIN).status_code == 204
    assert not client.key_path.exists()
    assert push(new) == 401
    assert [push(str(number) * 64) for number in range(5)][-1] == 429


def pushing(tmp_path: Path) -> Chain:
    """An installation where nothing but a push grabs a release."""

    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {"wanted_search_enabled": False}
    return chain


def push(chain: Chain, title: str, **fields) -> dict:
    answer = chain.client.post(PUSH, json={"title": title, **fields})
    assert answer.status_code == 200, answer.text
    return answer.json()


def test_a_wanted_release_is_found_in_prowlarr_and_grabbed_once(tmp_path: Path):
    chain = pushing(tmp_path)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        answer = push(chain, RELEASE)
        assert answer["status"] == "rejected"
        assert "no indexer in Prowlarr" in answer["reasons"][0]

        chain.network.release(RELEASE, seeders=5)
        # An address in the push is not opened, whatever it is called.
        address = "http://192.0.2.7/file.torrent"
        answer = push(chain, RELEASE, download_url=address, downloadUrl=address)
        assert (answer["status"], answer["accepted"]) == ("grabbed", True)
        assert answer["manga_id"] == chain.manga_id
        assert push(chain, RELEASE)["accepted"] is False
        chain.wait_for_status(RELEASE, "imported")
        again = push(chain, f"{TITLE} v01 (2021) (Digital) (Other)")
        assert again["accepted"] is False and again["reasons"]
        assert chain.network.grabs == [RELEASE]
        assert not any("192.0.2.7" in url for url in chain.network.unexpected)


def test_a_magnet_link_in_a_push_is_never_used(tmp_path: Path):
    chain = pushing(tmp_path)
    foreign = "0" * 40
    magnet = f"magnet:?xt=urn:btih:{foreign}"
    links = {"magnet_url": magnet, "magnetUrl": magnet, "download_ref": magnet}
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        answer = push(chain, RELEASE, **links)
        assert answer["status"] == "rejected"
        assert "no indexer in Prowlarr" in answer["reasons"][0]
        assert chain.network.grabs == []

        # The indexer's own release is taken, not the one linked in the push.
        chain.network.release(RELEASE, seeders=5)
        assert push(chain, RELEASE, **links)["status"] == "grabbed"
        chain.wait_for_status(RELEASE, "imported")
        assert chain.network.grabs == [RELEASE]


def test_a_push_waits_for_the_delay_like_any_other_release(tmp_path: Path):
    chain = pushing(tmp_path)
    chain.settings["torrent_delay_minutes"] = 60
    chain.network.release(RELEASE, seeders=5)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        assert push(chain, RELEASE)["status"] == "waiting"
        (row,) = chain.get("/api/pending-releases")
        assert chain.client.delete(f"/api/pending-releases/{row['id']}").is_success
        assert push(chain, RELEASE)["reasons"] == ["dropped from the waiting releases"]
        assert chain.network.grabs == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"title": "  "},
        {"title": "x", "protocol": "direct"},
    ],
)
def test_a_malformed_push_is_refused(client, body: dict):
    key = client.post(KEY, auth=LOGIN).json()["api_key"]
    answer = client.post(PUSH, json=body, headers={"X-Api-Key": key})
    assert answer.status_code == 422


def test_a_push_during_another_search_is_asked_to_come_back(tmp_path: Path):
    chain = pushing(tmp_path)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        monitor = chain.client.app.state.monitor
        monitor.hunting.add(chain.manga_id)
        try:
            answer = chain.client.post(PUSH, json={"title": RELEASE})
        finally:
            monitor.hunting.discard(chain.manga_id)
        assert answer.status_code == 503
        assert answer.headers["retry-after"] == "60"


def test_a_failing_indexer_search_is_answered_not_raised(tmp_path: Path):
    chain = pushing(tmp_path)
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        chain.client.app.state.settings.prowlarr_enabled = False
        answer = push(chain, RELEASE)
        assert (answer["status"], answer["accepted"]) == ("failed", False)
        assert answer["reasons"]
