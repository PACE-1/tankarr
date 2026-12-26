from __future__ import annotations

import logging
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tankarr import logs
from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.redaction import redact_log


@pytest.fixture
def clean_root_logger():
    root = logging.getLogger()
    level = root.level
    handlers = list(root.handlers)
    yield root
    for handler in list(root.handlers):
        if handler not in handlers:
            root.removeHandler(handler)
            handler.close()
    root.setLevel(level)


def _settings(tmp_path: Path, **overrides: object) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
        update_check_enabled=False,
        auth_required=False,
        **overrides,
    )


def test_levels_are_normalised_and_validated():
    assert logs.normalize_log_level(" Warning ") == "warning"
    assert logs.normalize_log_level("warn") == "warning"
    assert logs.normalize_log_level("critical") == "error"
    assert Settings(log_level="DEBUG").log_level == "debug"
    with pytest.raises(ValueError):
        logs.normalize_log_level("verbose")
    with pytest.raises(ValueError):
        Settings(log_level="loud")


@pytest.mark.parametrize("base", ["", "/tankarr"])
def test_debug_access_log_omits_openid_callback_query(
    tmp_path, clean_root_logger, base
):
    settings = _settings(tmp_path, log_level="debug")
    path = logs.configure_logging(settings)
    callback = f"{base}/api/auth/oidc/callback"
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d',
        "192.0.2.10",
        "GET",
        f"{callback}?code=fixture-code&state=fixture-state&error_description=fixture-secret",
        "1.1",
        401,
    )
    message = path.read_text()
    assert f"GET {callback} HTTP/1.1" in message
    assert "401" in message
    assert "fixture-code" not in message
    assert "fixture-state" not in message
    assert "fixture-secret" not in message


def test_configure_logging_writes_a_rotating_file_and_keeps_one_handler(
    tmp_path: Path, clean_root_logger
):
    settings = _settings(tmp_path, log_level="debug")
    path = logs.configure_logging(settings)
    again = logs.configure_logging(settings)
    assert path == again == tmp_path / "data" / "logs" / "tankarr.log"
    file_handlers = [
        handler
        for handler in clean_root_logger.handlers
        if getattr(handler, "tankarr_file", False)
    ]
    assert len(file_handlers) == 1
    assert file_handlers[0].maxBytes == logs.MAX_BYTES
    assert file_handlers[0].backupCount == logs.BACKUP_COUNT
    assert clean_root_logger.level == logging.DEBUG
    # SABnzbd's API key travels in the query string: httpx must never log URLs.
    assert logging.getLogger("httpx").level == logging.WARNING
    logging.getLogger("httpx").info(
        "HTTP Request: GET http://sabnzbd:8080/api?apikey=fixture-secret"
    )

    logging.getLogger("tankarr.test").debug("a debug line")
    logging.getLogger("tankarr.test").warning("a warning line")
    logging.getLogger("tankarr.test").error("an error line\nwith a second line")
    for handler in file_handlers:
        handler.flush()

    everything = logs.tail_log(settings, lines=10)
    assert "fixture-secret" not in "\n".join(everything)
    assert [line.split(" ", 3)[2] for line in everything[:2]] == ["DEBUG", "WARNING"]
    assert everything[-1] == "with a second line"
    warnings = logs.tail_log(settings, lines=10, minimum_level="warning")
    assert len(warnings) == 3
    assert warnings[0].endswith("a warning line")
    assert warnings[-1] == "with a second line"
    assert logs.tail_log(settings, lines=1, minimum_level="error") == [
        "with a second line"
    ]
    assert [item["name"] for item in logs.log_files(settings)] == ["tankarr.log"]


def test_changing_the_level_in_settings_applies_at_once(
    tmp_path: Path, clean_root_logger
):
    settings = _settings(tmp_path)
    logs.configure_logging(settings)
    assert clean_root_logger.level == logging.INFO
    with TestClient(create_app(settings)) as client:
        saved = client.put("/api/settings", json={"log_level": "debug"})
        assert saved.status_code == 200
        assert clean_root_logger.level == logging.DEBUG
        assert (
            client.put("/api/settings", json={"log_level": "loud"}).status_code == 400
        )
        assert client.get("/api/settings").json()["log_level"]["value"] == "debug"


def test_the_system_page_lists_tails_and_downloads_the_log(
    tmp_path: Path, clean_root_logger
):
    settings = _settings(tmp_path)
    logs.configure_logging(settings)
    logging.getLogger("tankarr.test").info("hello from the test")
    for handler in clean_root_logger.handlers:
        handler.flush()
    (tmp_path / "data" / "logs" / "tankarr.log.1").write_text(
        "older\n", encoding="utf-8"
    )
    (tmp_path / "data" / "logs" / "notes.txt").write_text(
        "not a log\n", encoding="utf-8"
    )

    with TestClient(create_app(settings)) as client:
        listing = client.get("/api/system/logs").json()
        assert listing["level"] == "info"
        assert sorted(item["name"] for item in listing["files"]) == [
            "tankarr.log",
            "tankarr.log.1",
        ]
        tail = client.get("/api/system/logs/tail?lines=20").json()["lines"]
        assert any(line.endswith("hello from the test") for line in tail)
        assert client.get("/api/system/logs/tail?lines=0").status_code == 422
        assert client.get("/api/system/logs/tail?level=loud").status_code == 422
        download = client.get("/api/system/logs/tankarr.log.1/download")
        assert download.status_code == 200
        assert download.text == "older\n"
        assert download.headers["content-disposition"].endswith('"tankarr.log.1"')
        assert client.get("/api/system/logs/notes.txt/download").status_code == 404
        # A name that tries to leave the folder never reaches the database file.
        escaped = client.get("/api/system/logs/%2E%2E%2Ftankarr.sqlite3/download")
        assert escaped.status_code == 404 or "text/html" in escaped.headers.get(
            "content-type", ""
        )
        assert b"SQLite format" not in escaped.content


def test_request_lines_are_logged_only_at_debug(tmp_path: Path, clean_root_logger):
    settings = Settings(
        data_dir=tmp_path / "data", library_dir=tmp_path / "library", log_level="info"
    )
    logs.configure_logging(settings)
    access = logging.getLogger("uvicorn.access")
    record = access.makeRecord(
        "uvicorn.access", logging.INFO, __file__, 1, "GET /api/health 200", (), None
    )
    assert not access.filter(record)
    settings.log_level = "debug"
    logs.apply_log_level(settings)
    assert access.filter(record)


GENERATED = (
    "2026-12-01 10:00:00,000 WARNING tankarr.auth: No login was configured, so "
    "Tankarr created one. Username: admin  Password: fixture-password-_1  Sign in "
    "and change it under Settings > Security. Until then it is kept in "
    "/config/generated-login.json."
)


def test_the_log_is_shown_without_passwords(tmp_path: Path, clean_root_logger):
    """Every administrator reads the log, also the files of earlier versions."""

    settings = _settings(tmp_path)
    folder = tmp_path / "data" / "logs"
    folder.mkdir(parents=True)
    old = (
        f"first line\n{GENERATED}\n"
        "2026-12-01 10:00:01,000 ERROR tankarr.test: 403 for "
        "http://sab.example/api?mode=queue&apikey=fixture-key\nlast line é\n"
    )
    for name in ("tankarr.log", "tankarr.log.1"):
        (folder / name).write_text(old, encoding="utf-8")
    with TestClient(create_app(settings)) as client:
        texts = [
            client.get(f"/api/system/logs/{path}").text
            for path in (
                "tail",
                "tail?level=warning",
                "tankarr.log/download",
                "tankarr.log.1/download",
            )
        ]
    for text in texts:
        assert "fixture-password" not in text and "fixture-key" not in text
        assert "Username: admin  Password: [redacted]  Sign in" in text
        assert "mode=queue&apikey=[redacted]" in text
    assert texts[-1] == old.replace("fixture-password-_1", "[redacted]").replace(
        "fixture-key", "[redacted]"
    )


def test_a_long_log_is_downloaded_whole(tmp_path: Path):
    path = tmp_path / "tankarr.log"
    lines = [f"{number} {'x' * 90}\n" for number in range(3000)]
    lines[700] = GENERATED + "\r\n"
    path.write_text("".join(lines), encoding="utf-8", newline="")
    parts = list(logs.read_log(path))
    assert len(parts) > 2
    assert b"".join(parts).decode() == "".join(lines).replace(
        "fixture-password-_1", "[redacted]"
    )


def test_printed_configuration_keeps_its_passwords():
    line = 'INFO config: {"authPassword" : "fixture \\" one", "port" : "4567"}'
    assert redact_log(line) == (
        'INFO config: {"authPassword" : "[redacted]", "port" : "4567"}'
    )
    assert redact_log("The password: it was wrong") == "The password: it was wrong"


@pytest.mark.parametrize(
    "line",
    ['"authPassword" : 4711,', '{"authPassword":4711}', "server.authPassword = 4711"],
)
def test_a_printed_login_of_digits_is_masked(line):
    assert redact_log(line) == line.replace("4711", "[redacted]")


def test_names_in_lines_of_earlier_versions_are_masked():
    for start in (
        "WARNING tankarr.app: Sign-in failed for user",
        "WARNING tankarr.app: Local sign-in rejected for user",
        "WARNING tankarr.auth: Authentication failed for user",
    ):
        for name in ("typed", "it's typed", 'it\'s "typed" \\', "a from b"):
            line = f"{start} {name!r} from 192.0.2.1"
            assert redact_log(line) == f"{start} [redacted] from 192.0.2.1"
    for line in (
        "Sign-in failed for account 'reader' from 192.0.2.1",
        "Sign-in failed for user (unknown name) from 192.0.2.1",
        "User 'reader' signed in from 192.0.2.1",
        "Downloading 4711 pages for user 'reader'; password = 4711 is an example",
    ):
        assert redact_log(line) == line
