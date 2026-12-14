from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from tankarr.config import Settings
from tankarr.naming import (
    NamingTemplates,
    chapter_filename,
    final_library_path,
    series_directory_name,
    validate_template,
)
from tankarr.readers import template_url
from tests.test_organization import add_legacy_download, make_service, manga

MANGA = {"id": "m1", "title": "Example Series", "authors": ["Example Author"]}
VOLUME = {
    "id": "v",
    "volume": "7",
    "chapter": None,
    "language": "en",
    "provider": "local",
}
CHAPTER = {"id": "c", "volume": None, "chapter": "12.5", "language": "en"}
BOTH = {"id": "b", "volume": "2", "chapter": "9", "language": "en"}
CUSTOM = NamingTemplates(
    folder="{Series}", file="{Series} {Volume} {Chapter} ({Language})"
)


@pytest.mark.parametrize("item", [VOLUME, CHAPTER, BOTH])
def test_default_templates_keep_naming_v2_byte_for_byte(item):
    root = Path("/library")
    assert final_library_path(root, MANGA, item, NamingTemplates()) == (
        final_library_path(root, MANGA, item)
    )


def test_custom_templates_drop_empty_tokens_without_gaps():
    assert series_directory_name(MANGA, CUSTOM) == "Example Series"
    assert (
        chapter_filename(MANGA, VOLUME, "en", CUSTOM) == "Example Series v007 (en).cbz"
    )
    assert chapter_filename(MANGA, CHAPTER, "en", CUSTOM) == (
        "Example Series c012.5 (en).cbz"
    )
    assert chapter_filename(MANGA, BOTH, "en", CUSTOM) == (
        "Example Series v002 c009 (en).cbz"
    )


def test_empty_bracketed_token_is_removed():
    naming = NamingTemplates(file="{Series} [{Volume}] [{Chapter}] {Language}")
    assert chapter_filename(MANGA, CHAPTER, "en", naming) == (
        "Example Series [c012.5] en.cbz"
    )


def test_long_names_keep_every_identifying_token():
    long = {**MANGA, "title": "T" * 400, "authors": ["A" * 400]}
    naming = NamingTemplates(
        folder="{Authors} - {Series}",
        file="{Series} - {Volume} - {Chapter} - {Language} - " + "x" * 10,
    )
    name = chapter_filename(long, BOTH, "en", naming)
    assert len(name.encode()) <= 255
    assert "v002" in name and "c009" in name and " en " in name
    assert len(series_directory_name(long, naming).encode()) <= 240


@pytest.mark.parametrize(
    ("template", "kind", "message"),
    [
        ("{Series} {Volume}", "file", "must contain {Chapter}, {Language}"),
        ("{Volume} {Chapter}", "folder", "Unknown folder template token"),
        ("{Authors}", "folder", "must contain {Series}"),
        ("{Series}/{Volume} {Chapter} {Language}", "file", "not allowed"),
        ("{Series {Volume} {Chapter} {Language}", "file", "not allowed"),
        ("{Volume} {Chapter} {Language} {Volume}", "file", "only once"),
        ("{Volume} {Chapter} {Language} " + "x" * 41, "file", "limited to 40"),
        ("{Authors} {Series}", "file", "Unknown file template token: {Authors}"),
    ],
)
def test_invalid_templates_are_refused(template, kind, message):
    with pytest.raises(
        ValueError, match=message.replace("{", r"\{").replace("}", r"\}")
    ):
        validate_template(template, kind=kind)


def test_settings_refuse_an_invalid_template(tmp_path):
    with pytest.raises(ValidationError):
        Settings(data_dir=tmp_path, library_file_template="{Series}")


def test_reader_folder_placeholder_follows_the_folder_template():
    url = template_url("https://reader.example/{folder}", MANGA, CUSTOM)
    assert url == "https://reader.example/Example%20Series"


@pytest.mark.asyncio
async def test_changing_a_template_moves_files_on_the_next_organization(tmp_path):
    database, service, _komga = make_service(tmp_path)
    manga_data, chapter_data, _old, destination = add_legacy_download(database, service)
    await service.organize_library()
    assert destination.exists()
    stamp = service._organization_stamp()
    destination.with_suffix(".jpg").write_bytes(b"poster")
    (destination.parent / "cover.jpg").write_bytes(b"cover")

    service.settings.library_folder_template = "{Series}"
    service.settings.library_file_template = "{Series} {Volume} {Chapter} {Language}"
    assert service._organization_stamp() != stamp

    result = await service.organize_library()

    moved = (
        service.settings.library_dir
        / "Example Series"
        / "Example Series v001 c001 en.cbz"
    )
    assert result["moved"] == 1
    assert moved.exists()
    assert not destination.exists()
    assert database.get_chapter(chapter_data["id"])["library_path"] == str(moved)
    assert moved.with_suffix(".jpg").read_bytes() == b"poster"
    assert (moved.parent / "cover.jpg").read_bytes() == b"cover"
    assert not destination.parent.exists()
    assert result["naming_format"] == (
        "{Series}/{Series} {Volume} {Chapter} {Language}.cbz"
    )
    assert manga_data["title"] == manga()["title"]
