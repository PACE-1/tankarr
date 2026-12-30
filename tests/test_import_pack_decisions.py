from __future__ import annotations

import shutil
import zipfile
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image

from tankarr.archive import sha256
from tankarr.importer import (
    LanguageReviewRequired,
    LibraryImporter,
    TorrentImportAmbiguous,
)
from tankarr.language_audit import (
    audit_english_pages,
    automatic_english_decision,
    classify_english_text,
)
from tankarr.naming import final_library_path
from tankarr.service import ExternalImportConflict
from tests.test_assembled_upgrade import ReplacementReader
from tests.test_assembled_upgrade import archive as assembly_archive
from tests.test_assembly_provenance import assembled
from tests.test_deletion import chapter, make_service, manga
from tests.test_importer import PNG


@pytest.fixture
def context(tmp_path, monkeypatch):
    database, service, _reader = make_service(tmp_path)
    service.settings.ensure_directories()
    database.upsert_manga(manga(), "en", "all")
    database.update_manga("manga-1", {"series_unit_override": "chapters"})
    published = []

    async def publish(_manga, book, path, *_args):
        published.append(book)
        destination = (
            service.settings.library_dir
            / f"import-{book['volume'] or book['chapter']}.cbz"
        )
        shutil.copyfile(path, destination)
        return {"path": str(destination), "reused": False}

    monkeypatch.setattr(service, "publish_external_import", publish)
    monkeypatch.setattr(
        service, "reconcile_komga_library", AsyncMock(return_value={"ready": True})
    )
    calls = []

    def ocr(pages, **kwargs):
        calls.append(kwargs)
        return {
            "verdict": "review",
            "sampled_pages": len(pages),
            "reason": "Not enough dialogue",
        }

    monkeypatch.setattr("tankarr.importer.audit_english_pages", ocr)
    importer = LibraryImporter(service.settings, database, service)
    content = tmp_path / "pack"
    content.mkdir()
    job = {
        "manga_id": "manga-1",
        "language": "en",
        "source": "nyaa",
        "title": "Example [English]",
        "category": "Literature English-translated",
        "source_url": "https://example.test/release",
        "info_hash": "a" * 40,
    }
    return database, service, importer, content, job, published, calls


def archive(context, name, *, extra=b""):
    path = context[3] / name
    with zipfile.ZipFile(path, "w") as output:
        for number in range(4):
            output.writestr(f"{number:03}.png", PNG)
        if extra:
            output.writestr("edition.txt", extra)
    return path


def owned(context, number, *, provider="fixture", language="en", is_chapter=False):
    database, service, *_ = context
    identifier = f"{provider}-{language}-{number}"
    release = {
        **chapter(
            identifier, number if is_chapter else None, volume=number, language=language
        ),
        "provider": provider,
        "release_unit": "chapter" if is_chapter else "volume",
    }
    database.upsert_chapters("manga-1", [release])
    if not is_chapter:
        with database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET release_unit='volume' WHERE id=?",
                (identifier,),
            )
    path = service.settings.library_dir / f"{identifier}.cbz"
    path.write_bytes(b"existing file")
    database.mark_chapter_downloaded(identifier, path)
    return path


async def test_pack_imports_missing_books_in_chapter_mode_and_records_skipped_files(
    context,
):
    for number in (1, 2, 3):
        archive(context, f"Example v{number:02}.cbz")
    archive(context, "Extra story.cbz")
    first = owned(context, "1")
    human_chapter = owned(context, "2", is_chapter=True)
    _database, _service, importer, content, job, published, calls = context
    result = await importer.import_torrent_download(
        job, content, automatic_decision=True, skip_unnumbered=True
    )
    assert result["books"] == 2 and {book["volume"] for book in published} == {"2", "3"}
    assert {item["reason"] for item in result["skip_decisions"]} == {
        "already_owned",
        "unnumbered",
    }
    assert set(result["skipped_paths"]) == {"Extra story.cbz", "Example v01.cbz"}
    assert first.read_bytes() == b"existing file" and human_chapter.exists()
    assert calls == [{"detect_scripts": True}, {"detect_scripts": True}]
    assert all(
        audit["verdict"] == "review" for audit in result["language_evidence"]["ocr"]
    )
    assert all(
        audit["automatic_decision"]["basis"] == "metadata_fallback"
        for audit in result["language_evidence"]["ocr"]
    )


async def test_real_books_can_replace_assembled_and_other_language_does_not_own_slot(
    context,
):
    archive(context, "Example v01.cbz")
    archive(context, "Example v02.cbz")
    assembled = owned(context, "1", provider="assembled")
    italian = owned(context, "2", language="it")
    _database, _service, importer, content, job, published, _calls = context
    result = await importer.import_torrent_download(
        job, content, automatic_decision=True
    )
    assert result["books"] == 2 and {book["volume"] for book in published} == {"1", "2"}
    assert (
        assembled.exists() and italian.exists()
    )  # Actual replacement is the service's responsibility.


@pytest.mark.parametrize("identical", [False, True])
async def test_duplicate_slot_does_not_block_other_useful_books(context, identical):
    first = archive(context, "Example v01 A.cbz")
    second = context[3] / "Example v01 B.cbz"
    if identical:
        shutil.copyfile(first, second)
    else:
        archive(context, second.name, extra=b"different edition")
    archive(context, "Example v02.cbz")
    _database, _service, importer, content, job, published, _calls = context
    result = await importer.import_torrent_download(
        job, content, automatic_decision=True
    )
    assert {book["volume"] for book in published} == (
        {"1", "2"} if identical else {"2"}
    )
    assert {item["reason"] for item in result["skip_decisions"]} == {
        "identical_copy" if identical else "ambiguous_editions"
    }
    if identical:
        assert result["skipped_paths"] == [second.name]


async def test_entirely_owned_pack_has_explicit_rejection_decisions(context):
    archive(context, "Example v01.cbz")
    owned(context, "1")
    _database, _service, importer, content, job, published, _calls = context
    with pytest.raises(TorrentImportAmbiguous) as rejected:
        await importer.import_torrent_download(job, content, automatic_decision=True)
    assert rejected.value.skip_decisions == [
        {"path": "Example v01.cbz", "reason": "already_owned"}
    ]
    assert published == []


async def test_automatic_mode_never_uses_manual_confirmation_to_bypass_ocr(
    context, monkeypatch
):
    archive(context, "Example v01.cbz")
    monkeypatch.setattr(
        "tankarr.importer.audit_english_pages",
        lambda pages, **kwargs: {
            "verdict": "refused",
            "foreign_script_detected": True,
            "sampled_pages": 3,
        },
    )
    _database, _service, importer, content, job, published, _calls = context
    with pytest.raises(LanguageReviewRequired) as rejected:
        await importer.import_torrent_download(
            job, content, automatic_decision=True, confirm_language=True
        )
    assert rejected.value.evidence["manual_confirmation"] is False and published == []
    assert (
        rejected.value.evidence["ocr"][0]["automatic_decision"]["basis"]
        == "foreign_script"
    )


async def test_manual_confirmation_never_overrides_a_foreign_release_tag(context):
    archive(context, "Example v01 [JP].cbz")
    _database, _service, importer, content, job, published, calls = context

    with pytest.raises(LanguageReviewRequired) as rejected:
        await importer.import_torrent_download(job, content, confirm_language=True)

    audit = rejected.value.evidence["ocr"][0]
    assert rejected.value.evidence["manual_confirmation"] is True
    assert audit["automatic_decision"]["basis"] == "filename_language"
    assert published == [] and calls == [{"detect_scripts": True}]


async def test_explicit_foreign_filename_prevents_metadata_fallback(context):
    archive(context, "Example v01 [FR].cbz")
    _database, _service, importer, content, job, published, _calls = context
    with pytest.raises(LanguageReviewRequired) as rejected:
        await importer.import_torrent_download(job, content, automatic_decision=True)
    assert (
        rejected.value.evidence["ocr"][0]["automatic_decision"]["basis"]
        == "filename_language"
    )
    assert published == []


async def test_encoded_foreign_tag_in_download_url_prevents_automatic_import(context):
    archive(context, "Example v01.cbz")
    _database, _service, importer, content, job, published, _calls = context
    job["torrent_url"] = "https://example.test/Example%20%28JP%29/v01.cbr"

    with pytest.raises(LanguageReviewRequired) as rejected:
        await importer.import_torrent_download(job, content, automatic_decision=True)

    assert (
        rejected.value.evidence["ocr"][0]["automatic_decision"]["basis"]
        == "filename_language"
    )
    assert published == []


async def test_a_file_without_any_sign_of_english_waits_for_a_person(context):
    archive(context, "Example v01.cbz")
    _database, _service, importer, content, job, published, _calls = context
    # Tankarr searched for English; nothing found says that this is English.
    job.update(title="Example v01 (2017) NWME", category="Internet Archive · Example")
    with pytest.raises(LanguageReviewRequired) as held:
        await importer.import_torrent_download(job, content, automatic_decision=True)
    decision = held.value.evidence["ocr"][0]["automatic_decision"]
    assert decision["basis"] == "no_english_evidence"
    assert published == []
    # A person who has looked at it can still import it.
    result = await importer.import_torrent_download(job, content, confirm_language=True)
    assert result["books"] == 1


async def test_default_caller_keeps_manual_language_review_behavior(context):
    archive(context, "Example v01.cbz")
    _database, _service, importer, content, job, published, calls = context
    with pytest.raises(LanguageReviewRequired):
        await importer.import_torrent_download(job, content)
    assert published == [] and calls == [{}]


@pytest.mark.parametrize("automatic", [False, True])
async def test_one_publication_conflict_only_skips_that_book_in_automatic_mode(
    context, monkeypatch, automatic
):
    archive(context, "Example v01.cbz")
    archive(context, "Example v02.cbz")
    _database, service, importer, content, job, published, _calls = context
    original_publish = service.publish_external_import

    async def publish(manga_id, book, *args):
        if book["volume"] == "1":
            raise ExternalImportConflict("A real book already owns this slot")
        return await original_publish(manga_id, book, *args)

    monkeypatch.setattr(service, "publish_external_import", publish)
    if not automatic:
        with pytest.raises(ExternalImportConflict):
            await importer.import_torrent_download(job, content, confirm_language=True)
        assert published == []
        return
    result = await importer.import_torrent_download(
        job, content, automatic_decision=True
    )
    assert result["books"] == 1 and [book["volume"] for book in published] == ["2"]
    assert result["already_owned_paths"] == ["Example v01.cbz"]
    assert result["skip_decisions"][0]["reason"] == "owned_conflict"


async def test_pack_with_only_late_conflicts_is_rejected_with_paths(
    context, monkeypatch
):
    archive(context, "Example v01.cbz")
    _database, service, importer, content, job, _published, _calls = context
    monkeypatch.setattr(
        service,
        "publish_external_import",
        AsyncMock(side_effect=ExternalImportConflict("Owned")),
    )
    with pytest.raises(TorrentImportAmbiguous) as rejected:
        await importer.import_torrent_download(job, content, automatic_decision=True)
    assert rejected.value.skip_decisions == [
        {"path": "Example v01.cbz", "reason": "owned_conflict", "detail": "Owned"}
    ]


def test_language_word_in_series_title_does_not_override_matching_release_tag():
    decision = automatic_english_decision(
        {"verdict": "review"},
        declared_language="en",
        expected_language="en",
        names=["Japanese Ghost Stories v01 [English]"],
    )
    assert (
        decision["verdict"] == "confirmed" and decision["basis"] == "metadata_fallback"
    )


@pytest.mark.parametrize("text", ["こんにちは世界", "Привет товарищи", "مرحبا بالعالم"])
def test_ocr_foreign_alphabets_are_not_english_metadata_fallback(text):
    evidence = classify_english_text([text])
    assert evidence["foreign_script_detected"]
    decision = automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Example English"],
    )
    assert decision["verdict"] == "refused"


def test_script_detection_catches_nonlatin_pages_even_when_english_ocr_returns_no_text(
    tmp_path, monkeypatch
):
    path = tmp_path / "page.png"
    Image.new("RGB", (500, 700), "white").save(path)
    monkeypatch.setattr(
        "tankarr.language_audit.shutil.which", lambda name: "/fixture/tesseract"
    )

    def run(args, **_kwargs):
        return SimpleNamespace(
            returncode=0,
            stdout="Script: Han\nScript confidence: 8.2\n" if "osd" in args else "",
        )

    monkeypatch.setattr("tankarr.language_audit.subprocess.run", run)
    result = audit_english_pages([path], detect_scripts=True)
    assert result["foreign_script_detected"] and result["verdict"] == "refused"
    assert result["script_samples"] == [{"script": "Han", "confidence": 8.2}]


def test_unavailable_ocr_is_reported_as_inconclusive_and_uses_matching_tag(
    tmp_path, monkeypatch
):
    monkeypatch.setattr("tankarr.language_audit.shutil.which", lambda name: None)
    evidence = audit_english_pages([tmp_path / "page.png"], detect_scripts=True)
    assert evidence["verdict"] == "review"
    decision = automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Example [English]"],
    )
    assert (
        decision["verdict"] == "confirmed" and decision["basis"] == "metadata_fallback"
    )


async def test_automatic_pack_really_upgrades_assembly_and_retains_original_archive(
    context, tmp_path, monkeypatch
):
    database, service, importer, content, job, _published, _calls = context
    monkeypatch.setattr(
        service,
        "publish_external_import",
        type(service).publish_external_import.__get__(service, type(service)),
    )
    reader = ReplacementReader()
    monkeypatch.setattr(service, "komga", reader)
    original = {**assembled(), "pages": 1}
    staged, old_hash, old_content_hash = assembly_archive(
        tmp_path, original, "assembled-pages"
    )
    canonical = final_library_path(service.settings.library_dir, manga(), original)
    canonical.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(staged, canonical)
    database.publish_external_chapter(
        "manga-1", original, canonical, old_hash, old_content_hash
    )
    archive(context, "Example v01.cbz")

    result = await importer.import_torrent_download(
        job, content, automatic_decision=True, skip_unnumbered=True
    )

    assert result["books"] == 1 and result["already_owned"] == 0
    assert result["paths"] == [str(canonical)]
    replacement = database.get_chapter("assembled-1")
    assert replacement["provider"] == "nyaa" and replacement["assembled_from"] is None
    assert replacement["downloaded"] and replacement["release_unit"] == "volume"
    assert replacement["library_path"] == str(canonical)
    assert replacement["library_sha256"] == sha256(canonical) != old_hash
    assert replacement["local_import_sha256"] != old_content_hash
    retained = list(
        service.settings.library_dir.glob(".tankarr-delete-*/*.quarantined")
    )
    assert len(retained) == 1 and sha256(retained[0]) == old_hash
    assert reader.synced == [
        canonical.relative_to(service.settings.library_dir).as_posix()
    ]
    assert reader.purged == [] and database.list_deletion_operations() == []


@pytest.mark.parametrize(
    ("unit", "name", "hints", "expected"),
    [
        # A comic issue names no unit: the grab was for issue 2.
        ("chapters", "Example 002 (2021).cbz", {"chapter_hint": "2"}, (None, "2")),
        # Followed by book, a bare number is a book, whatever the title hint.
        ("volumes", "Example 002 (2021).cbz", {"chapter_hint": "2"}, ("2", None)),
        # The file says it is a book.
        ("chapters", "Example v02 (2021).cbz", {"chapter_hint": "2"}, ("2", None)),
        # The grab was for something else, or for nothing in particular.
        ("chapters", "Example 002 (2021).cbz", {"chapter_hint": "3"}, ("2", None)),
        ("chapters", "Example 002 (2021).cbz", {}, ("2", None)),
    ],
)
async def test_a_lone_bare_number_keeps_the_unit_it_was_grabbed_as(
    context, unit, name, hints, expected
):
    database, _service, importer, content, job, published, _calls = context
    database.update_manga("manga-1", {"series_unit_override": unit})
    archive(context, name)

    await importer.import_torrent_download(
        {**job, **hints}, content, automatic_decision=True
    )

    assert [(book["volume"], book["chapter"]) for book in published] == [expected]


def _numbering(published):
    return [(book["volume"], book["chapter"]) for book in published]


@pytest.mark.parametrize("with_books", [True, False])
async def test_bare_numbers_far_past_the_last_book_are_chapters(context, with_books):
    """A pack of books and loose chapters, and one with the chapters alone."""
    database, _service, importer, content, job, published, _calls = context
    database.upsert_manga({**manga(), "last_volume": "24"}, "en", "all")
    books = range(1, 21) if with_books else ()
    for number in books:
        archive(context, f"Example v{number:02} (2020) (Digital) (group) (f2).cbz")
    for number in range(187, 231):
        archive(context, f"Example {number} (2025) (Digital) (group).cbz")

    result = await importer.import_torrent_download(
        {**job, "title": "Example (Digital) (group)"},
        content,
        automatic_decision=True,
        skip_unnumbered=True,
    )

    assert result["skip_decisions"] == []
    assert sorted(_numbering(published), key=str) == sorted(
        [(str(number), None) for number in books]
        + [(None, str(number)) for number in range(187, 231)],
        key=str,
    )


@pytest.mark.parametrize(
    ("known", "names", "bare"),
    [
        # Nobody says how many books there are.
        (None, ["Example v01", "Example 187"], (None, None)),
        # New books the catalogue may not list yet.
        ("24", ["Example v24", "Example 27"], (None, None)),
        ("3", ["Example v03", "Example 9"], (None, None)),
        # The pack or the shelf goes further than the catalogue.
        ("3", ["Example v100", "Example 187"], (None, None)),
        # One long run reaches from possible books into chapters.
        ("24", ["Example v01", "Example 30", "Example 60"], (None, None)),
        # A year, not chapter 2021.
        ("24", ["Example v01", "Example 2021"], (None, None)),
        # Without a book beside it, a possible book stays a book.
        ("24", ["Example 27"], ("27", None)),
    ],
)
def test_bare_numbers_that_could_be_books_are_not_guessed(context, known, names, bare):
    database, _service, importer, content, *_ = context
    database.upsert_manga({**manga(), "last_volume": known}, "en", "all")
    for name in names:
        archive(context, f"{name}.cbz")

    scan = importer.scan_torrent_content(content, manga_id="manga-1")

    last = next(item for item in scan["items"] if item["path"] == f"{names[-1]}.cbz")
    assert (last["volume"], last["chapter"]) == bare


def test_books_on_disk_raise_a_catalogue_count_that_is_too_low(context):
    database, _service, importer, content, *_ = context
    database.upsert_manga({**manga(), "last_volume": "3"}, "en", "all")
    owned(context, "20")
    archive(context, "Example 21.cbz")

    scan = importer.scan_torrent_content(content, manga_id="manga-1")

    assert scan["items"][0]["volume"] == "21"


def _follow_in_issues(database, unit="chapters"):
    database.update_manga(
        "manga-1", {"series_unit_override": unit, "category_override": "comic"}
    )


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        # A bare number is the issue (#237).
        ("Example 082.cbz", (None, "82")),
        # A cover date after the number is not a volume (#238).
        ("Example 105 November 1947.cbz", (None, "105")),
        ("Example 091 1946.09 edited c2c JVJ BBoy yoc.cbz", (None, "91")),
        ("Example v3 012 (2016).cbz", (None, "12")),
        # A collected edition stays a book.
        ("Example Vol. 2.cbz", ("2", None)),
    ],
)
def test_a_comic_followed_in_issues_reads_names_as_issues(context, name, expected):
    database, _service, importer, content, *_ = context
    _follow_in_issues(database)
    archive(context, name)

    scan = importer.scan_torrent_content(content, manga_id="manga-1")

    assert [(item["volume"], item["chapter"]) for item in scan["items"]] == [expected]


@pytest.mark.parametrize(
    ("count", "names", "expected"),
    [
        # The only issue of a one-shot, named with its year (#340).
        (1, ["Example.2011.Digital"], [(None, "1")]),
        # A run of several issues: the year does not say which one.
        (6, ["Example 2011"], [(None, None)]),
        (6, ["Example 001 2011", "Example 002 2011"], [(None, "1"), (None, "2")]),
    ],
)
def test_a_year_is_not_the_issue_of_a_comic(context, count, names, expected):
    database, _service, importer, content, *_ = context
    _follow_in_issues(database)
    database.update_manga(
        "manga-1",
        {"expected_count_override": count, "expected_count_unit_override": "chapter"},
    )
    for name in names:
        archive(context, f"{name}.cbz")

    scan = importer.scan_torrent_content(content, manga_id="manga-1")

    assert [(item["volume"], item["chapter"]) for item in scan["items"]] == expected


def test_issue_reading_needs_a_comic_followed_in_issues(context):
    database, _service, importer, content, *_ = context
    archive(context, "Example 082.cbz")

    # A manga followed by chapters keeps the old reading: a lone bare number
    # is a book unless it was grabbed as a chapter.
    scan = importer.scan_torrent_content(content, manga_id="manga-1")
    assert (scan["items"][0]["volume"], scan["items"][0]["chapter"]) == ("82", None)

    _follow_in_issues(database, unit="volumes")
    scan = importer.scan_torrent_content(content, manga_id="manga-1")
    assert (scan["items"][0]["volume"], scan["items"][0]["chapter"]) == ("82", None)


async def test_dated_and_bare_issue_names_import_as_issues(context):
    database, _service, importer, content, job, published, _calls = context
    _follow_in_issues(database)
    for name in ("Example 082", "Example 091 1946.09", "Example 105 November 1947"):
        archive(context, f"{name}.cbz")

    await importer.import_torrent_download(
        {**job, "title": "Example issues"}, content, automatic_decision=True
    )

    assert sorted(_numbering(published), key=str) == [
        (None, "105"),
        (None, "82"),
        (None, "91"),
    ]


async def test_a_lone_file_named_by_its_release_title_is_that_issue(context):
    database, _service, importer, content, job, published, _calls = context
    _follow_in_issues(database)
    archive(context, "jumbo105.cbz")

    await importer.import_torrent_download(
        {**job, "title": "Example 105 November 1947"},
        content,
        automatic_decision=True,
    )

    assert _numbering(published) == [(None, "105")]


async def test_one_issue_as_archive_and_pdf_takes_the_archive(context, monkeypatch):
    """The Internet Archive torrent of Jumbo Comics 105 holds a CBR and a PDF."""
    database, _service, importer, content, job, published, _calls = context
    _follow_in_issues(database)
    archive(context, "Example 105 November 1947.cbz")
    (content / "Example 105 November 1947.pdf").write_bytes(b"%PDF-1.4 fixture")
    monkeypatch.setattr("tankarr.importer._pdf_page_count", lambda *_a, **_k: 4)

    result = await importer.import_torrent_download(
        {**job, "title": "Example 105 November 1947"},
        content,
        automatic_decision=True,
    )

    assert _numbering(published) == [(None, "105")]
    assert {"path": "Example 105 November 1947.pdf", "reason": "other_format"} in (
        result["skip_decisions"]
    )


def test_an_archive_and_a_pdf_with_other_pages_stay_a_choice():
    from tankarr.importer import _one_archive_beside_pdfs

    cbz = {"path": "Example 105.cbz", "kind": "archive", "images": 36}
    pdf = {"path": "Example 105.pdf", "kind": "archive", "images": 36}
    assert _one_archive_beside_pdfs([cbz, pdf]) is cbz
    assert _one_archive_beside_pdfs([cbz, {**pdf, "images": 40}]) is None
    assert _one_archive_beside_pdfs([cbz, {**cbz, "path": "Example 105 b.cbz"}]) is None


def pages(content, name, count):
    with zipfile.ZipFile(content / name, "w") as output:
        for number in range(count):
            output.writestr(f"{number:03}.png", PNG)


async def test_a_comic_file_of_one_page_is_a_cover_not_the_issue(context):
    database, service, importer, content, job, published, _calls = context
    database.update_manga("manga-1", {"category_override": "comic"})
    kept = owned(context, "9", is_chapter=True)
    pages(content, "Example 001 (2013).cbz", 1)
    with pytest.raises(TorrentImportAmbiguous, match=r"only 1 page\(s\)"):
        await importer.import_torrent_download(job, content, automatic_decision=True)
    assert published == []
    # Refusing a file changes nothing about the ones in the library.
    assert kept.read_bytes() == b"existing file"

    # The operator who looked at it may still take it.
    await importer.import_torrent_download(job, content, confirm_language=True)
    assert len(published) == 1


async def test_a_short_comic_is_whole_and_a_cover_beside_it_is_left_out(context):
    database, _service, importer, content, job, published, _calls = context
    database.update_manga("manga-1", {"category_override": "comic"})
    pages(content, "Example 001 (2013).cbz", 4)
    pages(content, "Example 001 (2013) (Variant).cbz", 1)
    result = await importer.import_torrent_download(
        job, content, automatic_decision=True
    )
    assert [book["pages"] for book in published] == [4]
    assert [item["reason"] for item in result["skip_decisions"]] == ["too_few_pages"]


async def test_a_short_manga_chapter_is_not_measured(context):
    _database, _service, importer, content, job, published, _calls = context
    pages(content, "Example c001.cbz", 1)
    await importer.import_torrent_download(job, content, automatic_decision=True)
    assert len(published) == 1


@pytest.mark.parametrize(
    ("collected", "numbering"), [(True, (None, "2")), (False, ("2", None))]
)
async def test_the_books_of_a_collected_run_fill_its_numbers(
    context, collected, numbering
):
    database, _service, importer, content, job, published, _calls = context
    database.update_manga("manga-1", {"category_override": "comic"})
    database.save_issue_listing(
        "manga-1",
        source="comicvine",
        external_id="4050-1",
        issue_count=3,
        dates={"2": "2026-04-01"},
        facts={"rival_dates": {}, "collected": collected},
    )
    pages(content, "Example v02 (2026).cbz", 4)
    await importer.import_torrent_download(
        {**job, "title": "Example v02 (2026)"}, content, confirm_language=True
    )
    assert _numbering(published) == [numbering]
