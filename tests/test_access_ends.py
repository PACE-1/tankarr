"""Access that was taken away stays away, also after a restored backup."""

from __future__ import annotations

from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient
from test_oidc import mock_provider, settings_at
from test_users import LOGIN, READER, add_reader, app, oidc_sign_in, sign_in  # noqa: F401

from tankarr.app import create_app
from tankarr.backups import ApplicationBackups, restore_bundle

FAMILY = {"oidc_allowed_groups": "family", "oidc_owner_subjects": "fixture-owner"}


# --- users of an identity provider


@respx.mock
def test_a_refusal_by_the_provider_ends_sessions_until_it_is_lifted(
    tmp_path: Path,
):
    server = create_app(settings_at(tmp_path, **FAMILY))
    provider = mock_provider()
    reader, _ = oidc_sign_in(server, provider, sub="s1", groups=["family"])
    other, _ = oidc_sign_in(server, provider, sub="s2", groups=["family"])
    assert oidc_sign_in(server, provider, sub="s1", groups=[])[1] == 401
    assert reader.get("/api/manga").status_code == 401
    assert other.get("/api/manga").status_code == 200
    # Somebody unknown leaves nothing behind.
    assert oidc_sign_in(server, provider, sub="s3", groups=[])[1] == 401
    assert len(server.state.users.list()) == 3

    again, status = oidc_sign_in(server, provider, sub="s1", groups=["family"])
    assert status == 303
    assert again.get("/api/manga").status_code == 200


# --- a restored backup


@pytest.fixture
def restored(app, tmp_path: Path):  # noqa: F811
    """The installation from a backup, with a user in it."""

    admin = sign_in(app, LOGIN)
    add_reader(admin)
    backups = ApplicationBackups(app.state.settings, tmp_path / "backups")
    bundle = backups.export_path(backups.create()["name"])
    target = tmp_path / "restored"
    result = restore_bundle(bundle, target)
    assert "Users page" in result["next_step"]
    changes = {"data_dir": target, "restored_safe_mode": True}
    return create_app(app.state.settings.model_copy(update=changes))


def test_safe_mode_lets_an_administrator_take_access_away_only(restored):
    admin = sign_in(restored, LOGIN)
    user = "/api/users/2"
    for refused in (
        {"role": "admin"},
        {"content_limit": "none"},
        {"disabled": True, "role": "admin"},
        {"password": "another-password", "role": "admin"},
    ):
        assert admin.patch(user, json=refused).status_code == 409, refused
    assert admin.post("/api/users", json=READER).status_code == 409
    assert restored.state.users.get(2).role == "requester"

    unchanged = {"role": "requester", "content_limit": None}
    assert admin.patch(user, json={"content_limit": "safe"}).status_code == 200
    for wider in ("suggestive", None):
        answer = admin.patch(user, json={"content_limit": wider})
        assert answer.status_code == 409
    unchanged["content_limit"] = "safe"
    for allowed in ({"password": "another-password"}, {"disabled": True, **unchanged}):
        assert admin.patch(user, json=allowed).status_code == 200
    assert admin.patch(user, json={"disabled": False}).status_code == 409
    assert admin.delete(user).status_code == 204
    # It is a route for administrators in safe mode too.
    assert TestClient(restored).delete("/api/users/1").status_code == 401


# --- pictures a content limit may hide


def test_a_cover_is_for_the_browser_only(app, monkeypatch):  # noqa: F811
    add_reader(sign_in(app, LOGIN))
    provider = next(iter(app.state.providers.values()))

    async def cover(*_):
        return b"picture", "image/jpeg"

    monkeypatch.setattr(type(provider), "get_cover", cover)
    answer = sign_in(app, READER).get(f"/api/covers/{provider.name}/series-1/a.jpg")
    assert answer.status_code == 200
    assert answer.headers["cache-control"].startswith("private")
