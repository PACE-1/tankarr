import pytest

from tankarr.language_audit import (
    _shows_english,
    accept_declared_english_release,
    automatic_english_decision,
    classify_english_text,
    corroborate_release_language,
    declares_english,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_last", [False, True])
async def test_pack_import_shares_ocr_evidence_without_accepting_a_foreign_file(
    tmp_path, monkeypatch, foreign_last
):
    from tankarr.config import Settings
    from tankarr.database import Database
    from tankarr.importer import LanguageReviewRequired, LibraryImporter
    from tests.test_importer import make_volume_zip, provision_library_identity
    from tests.test_torrents import FakeService, release, seed

    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
    )
    settings.ensure_directories()
    provision_library_identity(settings)
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    published = []

    class PublishingService(FakeService):
        async def publish_external_import(self, _manga_id, chapter, path, *_args):
            published.append(chapter)
            return {"path": str(path), "reused": False}

        async def reconcile_komga_library(self):
            return {"ready": True}

    audited = 0

    def audit(_pages, **kwargs):
        nonlocal audited
        audited += 1
        if audited < 5:
            return {
                "verdict": "confirmed",
                "successful_samples": 3,
                "foreign_letter_count": 0,
            }
        return {
            "verdict": "refused" if foreign_last else "review",
            "successful_samples": 3,
            "foreign_letter_count": 3 if foreign_last else 0,
            "foreign_script_detected": foreign_last,
            "poor_english_signal": not foreign_last,
        }

    monkeypatch.setattr("tankarr.importer.audit_english_pages", audit)
    content = tmp_path / "pack"
    content.mkdir()
    for number in range(1, 6):
        make_volume_zip(content / f"Fixture v{number:02d}.cbz")
    importer = LibraryImporter(settings, database, PublishingService(tmp_path))
    job = database.create_torrent_download(
        "kamui", {**release(), "title": "Fixture v01-05 [Digital]", "volume": "1-5"}
    )
    if foreign_last:
        with pytest.raises(LanguageReviewRequired):
            await importer.import_torrent_download(
                job, content, automatic_decision=True
            )
        assert published == []
    else:
        result = await importer.import_torrent_download(
            job, content, automatic_decision=True
        )
        assert result["books"] == 5
        assert len(published) == 5
        assert (
            result["language_evidence"]["ocr"][-1]["automatic_decision"]["basis"]
            == "release_ocr"
        )
    database.close()


def confirmed():
    return {
        "verdict": "confirmed",
        "successful_samples": 3,
        "automatic_decision": {"verdict": "confirmed", "basis": "ocr"},
    }


def uncertain():
    return {
        "verdict": "review",
        "successful_samples": 3,
        "foreign_letter_count": 0,
        "poor_english_signal": True,
        "automatic_decision": {"verdict": "review", "basis": "ocr_noise"},
    }


def test_strong_release_evidence_corroborates_an_inconclusive_file():
    audits = [confirmed() for _ in range(4)] + [uncertain()]
    result = corroborate_release_language(audits)
    assert result[-1]["automatic_decision"]["verdict"] == "confirmed"
    assert result[-1]["automatic_decision"]["basis"] == "release_ocr"
    assert audits[-1]["automatic_decision"]["verdict"] == "review"


@pytest.mark.parametrize(
    "kind",
    [
        "foreign_script",
        "foreign_letters",
        "failed_ocr",
        "filename",
        "weak_majority",
        "metadata_only",
    ],
)
def test_release_evidence_never_overrides_contradictions_or_weak_samples(kind):
    audits = [confirmed() for _ in range(4)] + [uncertain()]
    if kind == "foreign_script":
        audits[-1]["foreign_script_detected"] = True
    elif kind == "foreign_letters":
        audits[-1]["foreign_letter_count"] = 1
    elif kind == "failed_ocr":
        audits[-1]["successful_samples"] = 0
    elif kind == "filename":
        audits[-1]["automatic_decision"] = {
            "verdict": "refused",
            "basis": "filename_language",
        }
    elif kind == "weak_majority":
        audits.append(uncertain())
    else:
        for audit in audits[:-1]:
            audit["automatic_decision"]["basis"] = "metadata_fallback"
    assert (
        corroborate_release_language(audits)[-1]["automatic_decision"]["verdict"]
        != "confirmed"
    )


def test_a_silent_file_is_vouched_for_by_an_english_pack():
    silent = {
        **uncertain(),
        "poor_english_signal": False,
        "automatic_decision": {"verdict": "review", "basis": "no_english_evidence"},
    }
    audits = [confirmed() for _ in range(4)] + [silent]
    result = corroborate_release_language(audits)
    assert result[-1]["automatic_decision"]["basis"] == "release_ocr"
    # On its own it stays a question.
    assert accept_declared_english_release([silent]) == [silent]


# What the English model made of three pages of an Arabic Batman comic (#309).
ARABIC_PAGES = [
    "me a i to at so see is as Yel ob gd JS cls Ue ae ll Sys 15 pe oT " * 3,
    "his on me if a i or in no at be is we ob lg cel yt jb ols Uo GS " * 3,
    "and oh he me if my a i to as it is we Lal cd yl Ol 53 gS be wl ie " * 3,
]


def decision_for(audit, names, **extra):
    return automatic_english_decision(
        audit,
        declared_language="en",
        expected_language="en",
        names=names,
        **extra,
    )


@pytest.mark.parametrize(
    "texts",
    [ARABIC_PAGES, ["SMASH!", "VROOM!", "GLUB GLUB GLUB"], ["", "", ""], []],
)
def test_nothing_that_says_english_is_no_reason_to_import(texts):
    audit = {
        **classify_english_text(texts),
        "english_words": _shows_english(texts),
        "successful_samples": len(texts),
    }
    names = ["Batman - White Knight 01 (2017) NWME", "Internet Archive · Batman"]
    audit["automatic_decision"] = decision_for(audit, names)
    (result,) = accept_declared_english_release([audit])
    assert result["automatic_decision"]["verdict"] == "review"
    # The same pages of an item that is filed as English are let in.
    audit["automatic_decision"] = decision_for(
        audit, [names[0], f"{names[1]} [English]"]
    )
    (result,) = accept_declared_english_release([audit])
    assert result["automatic_decision"]["verdict"] == "confirmed"


def test_a_few_english_words_on_the_pages_are_evidence():
    texts = ["You THERE get what ob ls", "", "that was not JS ols"]
    audit = {**classify_english_text(texts), "english_words": _shows_english(texts)}
    assert audit["verdict"] == "review"
    decision = decision_for(audit, ["Harbor 001 (2020) (Digital)"])
    assert (decision["verdict"], decision["english_evidence"]) == ("confirmed", "pages")


@pytest.mark.parametrize(
    ("name", "english"),
    [
        ("Gantz v03 (2009) (Dark Horse) (Digital)", True),
        ("Gantz v03 [English]", True),
        ("Gantz v03 (en)", True),
        ("Literature English-translated", True),
        ("Gantz v03 (2009) (Digital)", False),
        ("Gantz v03 [Non-English]", False),
        ("X-Men 001 (En Sabah Nur Variant)", False),
        # A title, not a tag.
        ("The English Harbor 001 (2020)", False),
    ],
)
def test_what_counts_as_a_release_that_says_it_is_english(name, english):
    assert declares_english([name], ["Dark Horse"]) is english


def test_short_common_fragments_do_not_confirm_english_dialogue():
    audit = classify_english_text(["a i the " * 30 + "longwords " * 30])
    assert audit["verdict"] == "review"
    assert audit["dialogue_word_count"] == 1


def test_foreign_filename_is_refused_even_when_ocr_is_noisy():
    decision = automatic_english_decision(
        uncertain(),
        declared_language="en",
        expected_language="en",
        names=["Fixture v01 [RAW]"],
    )
    assert decision["verdict"] == "refused"
    assert decision["basis"] == "filename_language"


def weak(**extra):
    return {
        **uncertain(),
        "word_count": 162,
        "long_word_ratio": 0.21,
        "script_samples": [
            {"script": "Japanese", "confidence": 0.9},
            {"script": "Latin", "confidence": 3.1},
            {"script": "Katakana", "confidence": 0.0},
        ],
        **extra,
    }


@pytest.mark.parametrize(
    "audit",
    [
        weak(
            automatic_decision={
                "verdict": "review",
                "basis": "ocr_noise",
                "english_evidence": "pages",
            }
        ),
        # One page guessing a script is not evidence of a language.
        weak(
            script_review_required=True,
            script_samples=[{"script": "Cyrillic", "confidence": 6.4}],
            automatic_decision={
                "verdict": "review",
                "basis": "script_uncertain",
                "english_evidence": "release",
            },
        ),
    ],
)
def test_weak_ocr_on_a_declared_english_release_is_accepted(audit):
    result = accept_declared_english_release([confirmed(), audit])
    decision = result[-1]["automatic_decision"]
    assert decision["verdict"] == "confirmed"
    assert decision["basis"] == "declared_release"
    assert decision["previous_decision"] == audit["automatic_decision"]
    assert result[0] == confirmed()


@pytest.mark.parametrize(
    "audit",
    [
        weak(foreign_script_detected=True),
        weak(foreign_letter_count=2),
        weak(
            script_samples=[
                {"script": "Japanese", "confidence": 4.2},
                {"script": "Japanese", "confidence": 2.5},
            ]
        ),
        weak(automatic_decision={"verdict": "review", "basis": "repeated_text"}),
        weak(automatic_decision={"verdict": "refused", "basis": "foreign_script"}),
        weak(automatic_decision={"verdict": "refused", "basis": "filename_language"}),
    ],
)
def test_weak_ocr_never_overrides_foreign_evidence(audit):
    result = accept_declared_english_release([audit])
    assert result[0]["automatic_decision"] == audit["automatic_decision"]


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign", [False, True])
async def test_pack_of_short_balloons_imports_unless_a_page_is_foreign(
    tmp_path, monkeypatch, foreign
):
    from tankarr.config import Settings
    from tankarr.database import Database
    from tankarr.importer import LanguageReviewRequired, LibraryImporter
    from tests.test_importer import make_volume_zip, provision_library_identity
    from tests.test_torrents import FakeService, release, seed

    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        metadata_enabled=False,
    )
    settings.ensure_directories()
    provision_library_identity(settings)
    database = Database(settings.database_path)
    database.initialize()
    seed(database)
    published = []

    class PublishingService(FakeService):
        async def publish_external_import(self, _manga_id, chapter, path, *_args):
            published.append(chapter)
            return {"path": str(path), "reused": False}

        async def reconcile_komga_library(self):
            return {"ready": True}

    audited = 0

    def audit(_pages, **kwargs):
        # Short speech-balloon lines: every book reads as OCR fragments, too
        # weak for the release-level corroboration, with no other alphabet.
        nonlocal audited
        audited += 1
        evidence = {
            "verdict": "review",
            "successful_samples": 3,
            "foreign_letter_count": 0,
            "foreign_script_detected": False,
            "poor_english_signal": True,
            "word_count": 156,
            "long_word_ratio": 0.205,
            "script_samples": [{"script": "Katakana", "confidence": 0.0}],
        }
        if foreign and audited == 2:
            evidence.update(
                verdict="refused", foreign_script_detected=True, foreign_letter_count=40
            )
        return evidence

    monkeypatch.setattr("tankarr.importer.audit_english_pages", audit)
    content = tmp_path / "pack"
    content.mkdir()
    for number in range(1, 4):
        make_volume_zip(content / f"Fixture v{number:02d}.cbz")
    importer = LibraryImporter(settings, database, PublishingService(tmp_path))
    job = database.create_torrent_download(
        "kamui",
        {**release(), "title": "Fixture v01-03 (Digital) [English]", "volume": "1-3"},
    )
    if foreign:
        with pytest.raises(LanguageReviewRequired) as rejected:
            await importer.import_torrent_download(
                job, content, automatic_decision=True
            )
        assert published == []
        assert rejected.value.evidence["ocr"][1]["automatic_decision"]["basis"] == (
            "foreign_script"
        )
    else:
        result = await importer.import_torrent_download(
            job, content, automatic_decision=True
        )
        assert result["books"] == 3 and len(published) == 3
        assert result["language_evidence"]["verdict"] == "confirmed"
        assert {
            audit["automatic_decision"]["basis"]
            for audit in result["language_evidence"]["ocr"]
        } == {"declared_release"}
    database.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", ["review", "refused"])
async def test_only_a_real_contradiction_is_reported_as_a_language_conflict(
    tmp_path, verdict
):
    from tankarr.database import Database
    from tankarr.torrents import TorrentManager
    from tests.test_torrents import (
        FakeMetadata,
        FakeProwlarr,
        FakeQBitTorrent,
        FakeService,
        release,
        seed,
    )

    class Importer:
        async def import_torrent_download(self, job, content, **_kwargs):
            from tankarr.importer import LanguageReviewRequired

            raise LanguageReviewRequired(
                {
                    "verdict": "review",
                    "ocr": [
                        {
                            "verdict": verdict,
                            "automatic_decision": {"verdict": verdict},
                        }
                    ],
                }
            )

    database = Database(tmp_path / "tankarr.sqlite3")
    database.initialize()
    seed(database)
    job = database.create_torrent_download("kamui", release())
    content = tmp_path / "download"
    content.mkdir()
    (content / "v1.cbz").write_bytes(b"bytes")
    qbit = FakeQBitTorrent(content)
    qbit.current = {
        "hash": job["info_hash"],
        "category": "tankarr",
        "state": "pausedUP",
        "progress": 1,
    }
    manager = TorrentManager(
        database,
        FakeService(tmp_path),
        Importer(),
        FakeMetadata(),
        FakeProwlarr(),
        qbit,
    )

    await manager.poll_once()
    message = database.get_torrent_download(job["id"])["message"]

    if verdict == "refused":
        assert "conflict with the series language" in message
    else:
        assert "conflict" not in message
        assert "could not confirm the pages are English" in message
