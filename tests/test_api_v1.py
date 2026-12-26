"""The versioned API: its schema, its error format and unknown paths."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from test_access import as_user, build
from test_api_keys import new_key, with_key
from test_requests import Site
from test_users import LOGIN, app, sign_in  # noqa: F401

FIXTURE = Path(__file__).parent / "fixtures" / "api-v1.json"
RECORDS = [
    {
        "external_id": "1",
        "title": "Example",
        "authors": ["Author"],
        "year": 2020,
        "volume_count": 3,
        "content_rating": "safe",
    },
    {"external_id": "2", "title": "Other", "content_rating": "erotica"},
]


@pytest.fixture
def catalogue(app, monkeypatch):  # noqa: F811
    class Catalogue:
        name = "mangabaka"

        async def search_series(self, _query, limit):
            return RECORDS

    monkeypatch.setattr(app.state.metadata, "sources", [Catalogue()])
    return app


def published(schema: dict[str, Any]) -> dict[str, Any]:
    """The /api/v1 part of the schema, without wording that libraries choose."""

    def trim(value: Any) -> Any:
        if isinstance(value, dict):
            return {
                key: trim(item)
                for key, item in value.items()
                if not (key in {"title", "description"} and isinstance(item, str))
            }
        return [trim(item) for item in value] if isinstance(value, list) else value

    paths = {
        path: {
            method: {
                "parameters": operation.get("parameters", []),
                "body": operation.get("requestBody"),
                "responses": operation["responses"],
            }
            for method, operation in item.items()
        }
        for path, item in schema["paths"].items()
        if path.startswith("/api/v1/")
    }
    models: dict[str, Any] = {}
    waiting = [json.dumps(paths)]
    while waiting:
        text = waiting.pop()
        for name, model in schema["components"]["schemas"].items():
            if name not in models and f'"#/components/schemas/{name}"' in text:
                models[name] = model
                waiting.append(json.dumps(model))
    return trim({"paths": paths, "models": models})


def test_the_published_schema_only_changes_on_purpose(tmp_path: Path):
    """Run with UPDATE_API_V1=1 to accept a change. An application written for
    the old schema must still work with the new one."""

    found = published(TestClient(build(tmp_path)).get("/openapi.json").json())
    if os.environ.get("UPDATE_API_V1"):
        FIXTURE.write_text(json.dumps(found, indent=2, sort_keys=True) + "\n")
    assert found == json.loads(FIXTURE.read_text())
    assert len(found["paths"]) >= 4


def test_status_says_who_asks_and_what_they_may_do(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    answer = admin.get("/api/v1/status").json()
    assert answer.pop("version")
    assert answer == {"username": "owner", "role": "admin", "scopes": None}
    key = new_key(admin, "requests", "reading")
    answer = with_key(app, key).get("/api/v1/status").json()
    assert answer["scopes"] == ["reading", "requests"]


def test_search_is_typed_and_follows_the_content_limit(catalogue):
    admin = sign_in(catalogue, LOGIN)
    client = with_key(catalogue, new_key(admin, "requests"))
    page = client.get("/api/v1/search", params={"q": "example"}).json()
    assert (page["page"], page["page_size"], page["total"]) == (1, 2, 2)
    first = page["items"][0]
    assert (first["title"], first["year"], first["in_library"]) == (
        "Example",
        2020,
        False,
    )
    as_user(catalogue, content_limit="safe")
    page = TestClient(catalogue).get("/api/v1/search", params={"q": "example"}).json()
    assert [title["title"] for title in page["items"]] == ["Example"]


def test_a_key_requests_and_withdraws_for_its_own_user(tmp_path, monkeypatch):
    site = Site(tmp_path, monkeypatch)
    client = with_key(site.app, new_key(site.reader, "requests"))
    [first, *_] = client.get("/api/v1/search", params={"q": "work"}).json()["items"]
    assert (first["id"], first["state"]) == ("mb:1", None)
    wish = {"title_id": first["id"], "scope": "volumes", "volumes": [2, 1]}
    made = client.post("/api/v1/requests", json=wish)
    assert made.status_code == 201, made.text
    assert (made.json()["state"], made.json()["volumes"]) == ("pending", [1, 2])
    site.ask(site.reader, 377)
    site.ask(site.second, 1)

    page = client.get("/api/v1/requests", params={"page_size": 1}).json()
    assert (page["total"], [item["title_id"] for item in page["items"]]) == (
        2,
        ["mb:377"],
    )
    page = client.get("/api/v1/requests?page_size=1&page=2").json()
    assert page["items"] == [made.json()]
    assert client.get("/api/v1/requests?page=3").json()["items"] == []
    [first, *_] = client.get("/api/v1/search", params={"q": "work"}).json()["items"]
    assert first["state"] == "pending"

    of_second = with_key(site.app, new_key(site.second, "requests"))
    mine = f"/api/v1/requests/{made.json()['id']}"
    assert of_second.delete(mine).status_code == 404
    assert client.delete(mine).status_code == 204
    refused = [
        client.delete(mine),
        client.post("/api/v1/requests", json={"title_id": "mb:1", "scope": "volumes"}),
        client.post("/api/v1/requests", json={"title_id": "nonsense"}),
    ]
    assert [answer.status_code for answer in refused] == [404, 422, 404]
    assert all(isinstance(answer.json()["detail"], str) for answer in refused)
    # Approving is for administrators who sign in, not for a key of one.
    of_admin = with_key(site.app, new_key(site.admin, "requests"))
    queue = "/api/requests/queue/1/approve"
    body = {"request_ids": [1]}
    assert of_admin.get("/api/requests/queue").status_code == 403
    assert of_admin.post(queue, json=body).status_code == 403


def test_every_error_has_one_format(catalogue, monkeypatch):
    admin = sign_in(catalogue, LOGIN)
    reading = with_key(catalogue, new_key(admin, "reading"))
    requests = with_key(catalogue, new_key(admin, "requests"))

    async def fails(*_arguments, **_options):
        raise RuntimeError("https://example.test/?key=secret")

    monkeypatch.setattr(
        catalogue.state.metadata.sources[0].__class__, "search_series", fails
    )
    for client, path, status in (
        (TestClient(catalogue), "/api/v1/status", 401),
        (reading, "/api/v1/search?q=example", 403),
        (requests, "/api/v1/search?q=e", 422),
        (requests, "/api/v1/search?q=example", 502),
        (requests, "/api/v1/nothing", 404),
    ):
        answer = client.get(path)
        assert answer.status_code == status, path
        assert list(answer.json()) == ["detail"]
        assert isinstance(answer.json()["detail"], str)
        assert "secret" not in answer.text
    # The other routes keep the answer they had.
    assert isinstance(admin.get("/api/search?q=e").json()["detail"], list)


def test_an_unknown_api_path_is_not_the_web_page(tmp_path: Path):
    client = TestClient(build(tmp_path), follow_redirects=False)
    for path in ("/api", "/api/", "/api/nothing", "/api/v1/nothing", "/api/manga/"):
        for method in ("GET", "POST", "DELETE"):
            answer = client.request(method, path)
            assert answer.status_code == 404, (method, path)
            assert answer.json() == {"detail": "Not Found"}
    assert client.post("/api/search").status_code == 405
    for path in ("/", "/apiary", "/series/api/x"):
        assert client.get(path).text == "page"
