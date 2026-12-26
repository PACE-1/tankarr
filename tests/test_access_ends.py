"""Access that was taken away stays away: keys, restored backups, reader apps."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import respx
from fastapi.testclient import TestClient
from test_access import rate
from test_api_keys import KEYS, new_key, with_key
from test_oidc import mock_provider, settings_at
from test_users import LOGIN, READER, add_reader, app, oidc_sign_in, sign_in  # noqa: F401

from tankarr.app import create_app
from tankarr.backups import ApplicationBackups, restore_bundle

FAMILY = {"oidc_allowed_groups": "family", "oidc_owner_subjects": "fixture-owner"}


def last_sign_in(server, user_id: int, moment: datetime) -> None:
    with server.state.database.connect() as connection:
        connection.execute(
            "UPDATE user_account SET last_login_at=? WHERE id=?",
            (moment.isoformat(), user_id),
        )
    server.state.users._load()


# --- users of an identity provider


@respx.mock
def test_keys_of_a_provider_user_need_a_sign_in_every_month(tmp_path: Path):
    server = create_app(settings_at(tmp_path, **FAMILY))
    provider = mock_provider()
    reader, _ = oidc_sign_in(server, provider, sub="s1", groups=["family"])
    owner, _ = oidc_sign_in(server, provider, sub="fixture-owner")
    assert reader.get(KEYS).json()["sign_in_days"] == 30
    assert owner.get(KEYS).json()["sign_in_days"] is None
    phone = with_key(server, new_key(reader, "reading"))
    script = with_key(server, new_key(owner, "reading"))

    now = datetime.now(UTC)
    last_sign_in(server, 2, now - timedelta(days=29))
    assert phone.get("/api/manga").status_code == 200
    for number in (1, 2):
        last_sign_in(server, number, now - timedelta(days=31))
    assert phone.get("/api/manga").status_code == 401
    assert script.get("/api/manga").status_code == 200

    oidc_sign_in(server, provider, sub="s1", groups=["family"])
    assert phone.get("/api/manga").status_code == 200


@respx.mock
def test_a_refusal_by_the_provider_ends_sessions_and_keys_until_it_is_lifted(
    tmp_path: Path,
):
    server = create_app(settings_at(tmp_path, **FAMILY))
    provider = mock_provider()
    reader, _ = oidc_sign_in(server, provider, sub="s1", groups=["family"])
    other, _ = oidc_sign_in(server, provider, sub="s2", groups=["family"])
    phone = with_key(server, new_key(reader, "reading"))
    assert oidc_sign_in(server, provider, sub="s1", groups=[])[1] == 401
    assert phone.get("/api/manga").status_code == 401
    assert reader.get("/api/manga").status_code == 401
    assert other.get("/api/manga").status_code == 200
    # Somebody unknown leaves nothing behind.
    assert oidc_sign_in(server, provider, sub="s3", groups=[])[1] == 401
    assert len(server.state.users.list()) == 3

    again, status = oidc_sign_in(server, provider, sub="s1", groups=["family"])
    assert status == 303
    assert phone.get("/api/manga").status_code == 200
    assert again.get("/api/manga").status_code == 200


@respx.mock
def test_mapping_roles_deletes_the_keys_from_when_everybody_was_the_owner(
    tmp_path: Path, caplog
):
    provider = mock_provider()
    before = create_app(settings_at(tmp_path, oidc_allowed_groups="family"))
    relative, _ = oidc_sign_in(before, provider, sub="s1", groups=["family"])
    key = new_key(relative, "metrics", "reading")
    # A restart alone changes nothing.
    before = create_app(settings_at(tmp_path, oidc_allowed_groups="family"))
    assert with_key(before, key).get("/metrics").status_code == 200

    mapped = settings_at(
        tmp_path, oidc_allowed_groups="family", oidc_admin_groups="operators"
    )
    after = create_app(mapped)
    assert with_key(after, key).get("/metrics").status_code == 401
    assert "1 app keys" in caplog.text and key not in caplog.text
    # Only once: what the owner creates from now on is theirs.
    script = TestClient(
        after, headers={"X-Api-Key": after.state.authentication.api_key()}
    )
    later = new_key(script, "reading")
    again = create_app(mapped)
    assert with_key(again, later).get("/api/manga").status_code == 200


def test_keys_end_when_somebody_is_no_longer_the_first_administrator(
    tmp_path: Path, caplog
):
    def start(subjects: str):
        return create_app(
            settings_at(
                tmp_path,
                oidc_allowed_groups="family",
                oidc_admin_groups="operators",
                oidc_owner_subjects=subjects,
            )
        )

    provider = mock_provider()
    server = start("one")
    owner, _ = oidc_sign_in(server, provider, sub="one", groups=["family"])
    key = new_key(owner, "metrics", "reading")
    add_reader(owner)
    readers = new_key(sign_in(server, READER), "reading")
    # The first start with this version knows no earlier list.
    server.state.database.delete_setting("__oidc_owner_subjects")
    # The same list, and one more identity, change nothing.
    for subjects in ("one", "two, one", "one,two"):
        assert with_key(start(subjects), key).get("/metrics").status_code == 200
    assert "regenerate the API key" not in caplog.text

    changed = start("two")
    assert with_key(changed, key).get("/metrics").status_code == 401
    assert with_key(changed, readers).get("/api/manga").status_code == 200
    assert "1 app keys" in caplog.text and key not in caplog.text
    # Only once: what the first administrator creates from now on is theirs.
    script = TestClient(
        changed, headers={"X-Api-Key": changed.state.authentication.api_key()}
    )
    later = new_key(script, "reading")
    assert with_key(start("two"), later).get("/api/manga").status_code == 200
    # Nobody named any more is a change like any other.
    assert with_key(start(""), later).get("/api/manga").status_code == 401


# --- a new password


def test_a_new_password_by_an_administrator_deletes_the_users_keys(app):  # noqa: F811
    admin = sign_in(app, LOGIN)
    path = add_reader(admin)
    own = with_key(app, new_key(admin, "reading"))
    phone = with_key(app, new_key(sign_in(app, READER), "reading"))
    assert admin.patch(path, json={"content_limit": None}).status_code == 200
    assert phone.get("/api/manga").status_code == 200
    assert admin.patch(path, json={"password": "another-password"}).status_code == 200
    assert phone.get("/api/manga").status_code == 401
    assert own.get("/api/manga").status_code == 200


# --- a restored backup


@pytest.fixture
def restored(app, tmp_path: Path):  # noqa: F811
    """The installation from a backup, with a key and a user in it."""

    admin = sign_in(app, LOGIN)
    add_reader(admin)
    app.state.old_key = new_key(admin, "reading")
    backups = ApplicationBackups(app.state.settings, tmp_path / "backups")
    bundle = backups.export_path(backups.create()["name"])
    target = tmp_path / "restored"
    result = restore_bundle(bundle, target)
    assert result["removed_app_keys"] == 1
    assert "app keys" in result["next_step"]
    changes = {"data_dir": target, "restored_safe_mode": True}
    server = create_app(app.state.settings.model_copy(update=changes))
    server.state.old_key = app.state.old_key
    return server


def test_a_restored_backup_brings_no_keys_back(restored):
    assert (
        with_key(restored, restored.state.old_key).get("/api/manga").status_code == 401
    )
    assert sign_in(restored, LOGIN).get(KEYS).json()["keys"] == []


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
    assert (
        admin.post(KEYS, json={"name": "x", "scopes": ["reading"]}).status_code == 409
    )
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
    assert admin.delete(f"{KEYS}/1").status_code == 404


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


# --- reader apps where no login is needed


@pytest.mark.parametrize("method", ["forms", "external"])
def test_a_reader_app_is_asked_for_its_key_where_no_login_is_needed(app, method):  # noqa: F811
    admin = sign_in(app, LOGIN)
    add_reader(admin, content_limit="safe")
    key = new_key(sign_in(app, READER), "reading")
    rate(app, "series-1", "mangabaka", "erotica")
    settings = app.state.settings
    settings.auth_method = method
    settings.auth_trusted_proxies = "10.0.0.20"
    settings.auth_required_for_local = method == "external"
    phone = TestClient(app, client=("10.0.0.20", 5000))
    assert phone.get("/api/settings").status_code == 200
    for path in ("/opds", "/opds/series/series-1", "/opds/books/book-1/file/x.cbz"):
        answer = phone.get(path)
        assert answer.status_code == 401
        assert answer.headers["www-authenticate"].startswith("Basic ")
    catalogue = phone.get("/opds", auth=("reader", key))
    assert catalogue.status_code == 200
    assert "Reader Example" not in catalogue.text


def test_without_any_login_the_catalogue_stays_open(app):  # noqa: F811
    app.state.settings.auth_username = app.state.settings.auth_password = None
    assert "Reader Example" in TestClient(app).get("/opds").text
