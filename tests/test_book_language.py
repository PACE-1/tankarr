from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tankarr import importer as importer_module
from tankarr.app import create_app
from tankarr.book_language import from_import, from_page_text, page_language
from tankarr.config import Settings
from tests.test_importer import make_volume_zip, provision_library_identity

ENGLISH = "What are you doing here? You know that they want this from your father."
JAPANESE = "今日はとても寒いですね どこへ行くつもりですか"
PORTUGUESE = "Você não sabe que isso está aqui? Ela é minha, mas eu não quero."


def pages(*texts: str) -> list[dict]:
    return [
        {"w": 800, "h": 1200, "rows": [[text, 0.9, 0.1, 0.5, 0.3, 0.03]]}
        for text in texts
    ]


@pytest.mark.parametrize(
    ("text", "original", "expected"),
    [
        (ENGLISH, "ja", "en"),
        (JAPANESE, "", "ja"),
        ("今天天气真的很冷 你要去哪里呢", "", "zh"),
        ("今天天气真的很冷 你要去哪里呢", "ja", "ja"),
        ("오늘은 정말 추워요 어디로 가는", "", "ko"),
        (PORTUGUESE, "ja", "pt"),
        ("Non sono questo, ma che cosa hai?", "", "it"),
        ("Vous êtes dans une maison avec les autres, mais pas nous", "", "fr"),
        # Drawn Japanese sound effects do not outweigh the dialogue.
        (ENGLISH + " ドドド ゴゴゴ", "ja", "en"),
        ("BOOM", "ja", None),
        ("", "ja", None),
    ],
)
def test_page_language(text, original, expected):
    assert page_language(text, original) == expected


def test_foreign_covers_do_not_outvote_the_story():
    """Dragon Quest: Dai: English pages between Japanese covers and colophon."""
    result = from_page_text(
        pages(JAPANESE, JAPANESE, *[ENGLISH] * 20, JAPANESE), expected="en"
    )
    assert (result["verdict"], result["detected"]) == ("confirmed", "en")
    assert result["confidence"] == 0.87
    assert result["pages_read"] == 23
    assert result["sample_pages"][0] == 3


def test_another_language_is_named():
    result = from_page_text(pages(*[PORTUGUESE] * 6), expected="en")
    assert (result["verdict"], result["detected"]) == ("different", "pt")
    assert result["confidence"] == 1.0


@pytest.mark.parametrize(
    "texts",
    [["", "BOOM", ENGLISH], [ENGLISH, JAPANESE] * 5],
    ids=["silent", "mixed"],
)
def test_no_clear_majority_is_not_a_language(texts):
    result = from_page_text(pages(*texts), expected="en")
    assert (result["verdict"], result["detected"]) == ("unconfirmed", None)


def test_import_sample_becomes_a_report():
    audit = {
        "sample_pages": [36, 99, 162],
        "successful_samples": 3,
        "dialogue_pages": 2,
        "script_samples": [
            {"script": "Japanese", "confidence": 5.0},
            {"script": "Japanese", "confidence": 3.0},
            {"script": "Latin", "confidence": 1.0},
        ],
    }
    confirmed = from_import(
        audit, {"verdict": "confirmed", "basis": "ocr", "reason": "ok"}, expected="en"
    )
    assert (confirmed["verdict"], confirmed["detected"]) == ("confirmed", "en")
    assert confirmed["confidence"] == 0.67
    assert confirmed["sample_pages"] == [36, 99, 162]
    foreign = {"verdict": "refused", "basis": "foreign_script", "reason": "other"}
    refused = from_import(audit, foreign, expected="en")
    assert (refused["verdict"], refused["detected"]) == ("different", "ja")
    assert (refused["source"], refused["confidence"]) == ("import", 0.67)
    approved = from_import(audit, foreign, expected="en", confirmed_by_hand=True)
    assert (approved["verdict"], approved["source"]) == ("confirmed", "manual")
    # Portuguese shares its alphabet with English: the English check alone passes it.
    sampled = {**audit, "page_languages": {"pt": 2, "en": 1}}
    ocr = {"verdict": "confirmed", "basis": "ocr", "reason": "ok"}
    named = from_import(sampled, ocr, expected="en")
    assert (named["verdict"], named["detected"]) == ("different", "pt")
    assert named["confidence"] == 0.67
    one_page = {**audit, "page_languages": {"pt": 1, "en": 1}}
    assert from_import(one_page, ocr, expected="en")["verdict"] == "confirmed"
    for votes in ({"pt": 1}, {}):
        no_english = from_import({**audit, "page_languages": votes}, ocr, expected="en")
        assert (no_english["verdict"], no_english["detected"]) == ("unconfirmed", None)
    italian = {**audit, "page_languages": {"it": 3}}
    other = {"verdict": "review", "basis": "release_language", "reason": "not English"}
    assert from_import(italian, other, expected="it")["verdict"] == "confirmed"
    # Japanese pages read with English letters never turn into English.
    noise = {**audit, "page_languages": {"en": 2}}
    drawn = {"verdict": "refused", "basis": "foreign_script", "reason": "other"}
    assert from_import(noise, drawn, expected="en")["detected"] == "ja"
    # The label let it in; nobody read English on the pages.
    silent = from_import(
        {}, {"verdict": "confirmed", "basis": "metadata_fallback"}, expected="en"
    )
    assert (silent["verdict"], silent["detected"]) == ("unconfirmed", None)


FOREIGN = {
    "verdict": "refused",
    "foreign_script_detected": True,
    "successful_samples": 3,
    "sample_pages": [2, 3, 5],
    "script_samples": [{"script": "Japanese", "confidence": 6.0}] * 3,
    "reason": "Sampled pages use a non-Latin alphabet",
}


def library(tmp_path: Path, monkeypatch, audit: dict, name: str = "Dai 1.zip"):
    archive = tmp_path / "incoming" / name
    make_volume_zip(archive, pages=6)
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=tmp_path / "incoming",
        monitor_enabled=False,
    )
    provision_library_identity(settings)
    monkeypatch.setattr(
        importer_module, "audit_english_pages", lambda _pages, **_kwargs: dict(audit)
    )
    app = create_app(settings)
    app.state.database.upsert_manga(
        {
            "id": "dai",
            "provider": "mangadex",
            "title": "Dai",
            "description": "",
            "cover_url": None,
            "authors": [],
            "original_language": "ja",
            "status": "completed",
            "last_volume": "22",
            "last_chapter": None,
            "available_languages": ["en"],
            "source_url": "https://mangadex.org/title/dai",
        },
        "en",
        "existing",
    )
    return app, archive


def import_volume(client, archive: Path, **extra):
    return client.post(
        "/api/manga/dai/manual-import",
        json={
            "path": archive.name,
            "language": "en",
            "source_url": "https://example.test/dai",
            "source_name": "Example scans",
            "parts": [{"volume": "1", "page_start": 1, "page_end": 6}],
            **extra,
        },
    )


@pytest.mark.parametrize(
    ("audit", "name", "verdict", "detected"),
    [
        (FOREIGN, "Dai 1.zip", "different", "ja"),
        ({"verdict": "review", "poor_english_signal": True}, "Dai 1.zip", None, None),
        ({"verdict": "confirmed"}, "Dai 1 [ja].zip", None, None),
    ],
    ids=["other-alphabet", "noisy", "file-name"],
)
def test_manual_import_never_waits_for_the_language(
    tmp_path, monkeypatch, audit, name, verdict, detected
):
    app, archive = library(tmp_path, monkeypatch, audit, name)
    with TestClient(app) as client:
        response = import_volume(client, archive)
        assert response.status_code == 201, response.text
        verdict = verdict or "unconfirmed"
        assert response.json()["language_evidence"]["verdict"] == "review"
        assert response.json()["language_checks"][0]["verdict"] == verdict
        chapter = client.get("/api/manga/dai").json()["chapters"][0]
        assert chapter["downloaded"] is True
        check = chapter["language_check"]
        assert (check["expected"], check["detected"]) == ("en", detected)
        assert (check["verdict"], check["source"]) == (verdict, "import")
        book = client.get("/api/manga/dai/units").json()["books"][0]
        assert book["language_check"]["verdict"] == verdict
        report = client.get("/api/metadata/audit").json()
        assert report["counts"]["book_language"] == 1
        finding = next(
            item
            for item in report["series"][0]["findings"]
            if item["code"] == "book_language"
        )
        assert finding["series_language"] == "en"
        assert finding["books"] == [
            {
                "chapter_id": chapter["id"],
                "number": "1",
                "unit": "volume",
                "detected_language": detected,
                "confidence": check["confidence"],
                "verdict": verdict,
            }
        ]


def test_confirmed_language_is_stored_without_a_finding(tmp_path, monkeypatch):
    app, archive = library(tmp_path, monkeypatch, {"verdict": "confirmed"})
    with TestClient(app) as client:
        assert import_volume(client, archive).status_code == 201
        chapter = client.get("/api/manga/dai").json()["chapters"][0]
        assert chapter["language_check"]["verdict"] == "confirmed"
        assert "book_language" not in client.get("/api/metadata/audit").json()["counts"]


def test_stronger_evidence_about_the_same_pages_is_kept(tmp_path, monkeypatch):
    app, archive = library(tmp_path, monkeypatch, FOREIGN)
    database = app.state.database
    with TestClient(app) as client:
        import_volume(client, archive)
        book = client.get("/api/manga/dai").json()["chapters"][0]["id"]

        def stored():
            chapter = client.get("/api/manga/dai").json()["chapters"][0]
            assert chapter["language_check"] is not None
            return database.language_checks("dai")[0]["source"]

        read = from_page_text(pages(*[ENGLISH] * 6), expected="en")
        database.record_language_check(book, read)
        assert stored() == "pages"
        # The same file again: three sampled pages do not outweigh all of them.
        assert import_volume(client, archive).status_code == 201
        assert stored() == "pages"
        assert import_volume(client, archive, confirm_language=True).status_code == 201
        assert stored() == "manual"
        # Other pages under the same book: the old answer says nothing about them.
        with database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET local_import_sha256=?, library_sha256=?,"
                " updated_at='2030-01-01T00:00:00+00:00'",
                ("c" * 64, "d" * 64),
            )
        assert database.language_checks() == []
        database.record_language_check(book, read)
        assert database.language_checks("dai")[0]["source"] == "pages"


def test_checks_survive_new_metadata_in_the_same_file(tmp_path, monkeypatch):
    app, archive = library(tmp_path, monkeypatch, FOREIGN)
    with TestClient(app) as client:
        import_volume(client, archive)
        with app.state.database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET library_sha256=?", ("d" * 64,)
            )
        chapter = client.get("/api/manga/dai").json()["chapters"][0]
        assert chapter["language_check"]["verdict"] == "different"


@pytest.mark.parametrize("manga_id", [None, "dai"])
def test_reading_the_checks_never_scans_the_catalogue(tmp_path, monkeypatch, manga_id):
    app, _archive = library(tmp_path, monkeypatch, FOREIGN)
    database = app.state.database
    with database.connect() as connection:
        # After an upgrade SQLite knows the size of the catalogue, not of the checks.
        connection.execute("ANALYZE")
        connection.execute("DELETE FROM sqlite_stat1")
        connection.execute(
            "INSERT INTO sqlite_stat1 (tbl, idx, stat) VALUES"
            " ('chapter_release', NULL, '730000')"
        )
    statements = []
    real = database._open

    def traced():
        connection = real()
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(database, "_open", traced)
    database._idle.clear()
    database.language_checks(manga_id)
    query = next(sql for sql in statements if "FROM language_check" in sql)
    with database.connect() as connection:
        plan = [
            str(row[3]) for row in connection.execute("EXPLAIN QUERY PLAN " + query)
        ]
    assert plan[0].startswith("SEARCH lc" if manga_id else "SCAN lc"), plan
    assert plan[1].startswith("SEARCH c "), plan


@pytest.mark.parametrize("damage", ["cut", "page"])
def test_a_damaged_file_is_refused_with_a_reason(tmp_path, monkeypatch, damage):
    app, archive = library(tmp_path, monkeypatch, FOREIGN)
    data = bytearray(archive.read_bytes())
    if damage == "cut":
        archive.write_bytes(data[: len(data) // 2])
    else:
        start = data.index(b"IDAT")
        data[start : start + 8] = b"\0" * 8
        archive.write_bytes(data)
    with TestClient(app) as client:
        refused = import_volume(client, archive)
        assert refused.status_code == 409
        assert "damaged" in refused.json()["detail"]
        assert client.get("/api/manga/dai").json()["chapters"] == []
