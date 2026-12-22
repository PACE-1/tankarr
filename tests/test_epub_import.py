"""Fixed-layout image EPUB import tests."""

from __future__ import annotations

import hashlib
import io
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from tankarr.app import create_app
from tankarr.config import Settings
from tankarr.epub import EpubUnsupportedError, epub_page_count, extract_epub_pages
from tankarr.import_limits import ImportLimitError, ImportLimits
from tankarr.importer import LibraryImporter
from tests.test_importer import (
    provision_library_identity,
    wait_for_import,
    wait_until_ready,
)


def _png_bytes(color: tuple[int, int, int], size: tuple[int, int] = (40, 60)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _write_epub(
    path: Path,
    *,
    pages: list[tuple[str, str, bytes]],
    spine_order: list[str] | None = None,
    xhtml_templates: dict[str, str] | None = None,
    layout_meta: str | None = "pre-paginated",
    extra_files: dict[str, bytes] | None = None,
    include_nonlinear_nav: bool = False,
) -> Path:
    """Build a minimal EPUB archive for testing.

    ``pages`` is a list of ``(item_id, image_filename, image_bytes)``.
    ``spine_order`` optionally overrides the order of ``item_id`` entries in
    the OPF spine so tests can decouple spine order from image filenames.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    order = spine_order or [item_id for item_id, _, _ in pages]
    templates = xhtml_templates or {}

    meta_lines = []
    if layout_meta is not None:
        meta_lines.append(f'<meta property="rendition:layout">{layout_meta}</meta>')

    manifest_lines: list[str] = []
    spine_lines: list[str] = []
    if include_nonlinear_nav:
        manifest_lines.append(
            '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>'
        )
        spine_lines.append('<itemref idref="nav" linear="no"/>')

    for item_id, image_name, _ in pages:
        manifest_lines.append(
            f'<item id="img-{item_id}" href="images/{image_name}" media-type="image/png"/>'
        )
        manifest_lines.append(
            f'<item id="{item_id}" href="text/{item_id}.xhtml" media-type="application/xhtml+xml"/>'
        )

    for item_id in order:
        spine_lines.append(f'<itemref idref="{item_id}"/>')

    opf = f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">urn:uuid:12345</dc:identifier>
    <dc:title>Test Manga</dc:title>
    {"".join(meta_lines)}
  </metadata>
  <manifest>
    {"".join(manifest_lines)}
  </manifest>
  <spine>
    {"".join(spine_lines)}
  </spine>
</package>
"""
    container = """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", container)
        archive.writestr("OEBPS/content.opf", opf)
        if include_nonlinear_nav:
            archive.writestr(
                "OEBPS/nav.xhtml",
                """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>Table of Contents</title></head>
  <body><nav><ol><li><a href="text/p_first.xhtml">Cover</a></li></ol></nav></body>
</html>""",
            )
        for item_id, image_name, image_bytes in pages:
            archive.writestr(f"OEBPS/images/{image_name}", image_bytes)
            doc = templates.get(
                item_id,
                f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <head><title>{item_id}</title></head>
  <body><img src="../images/{image_name}" alt=""/></body>
</html>""",
            )
            archive.writestr(f"OEBPS/text/{item_id}.xhtml", doc)
        for rel_path, payload in (extra_files or {}).items():
            archive.writestr(rel_path, payload)
    return path


def _app_settings(tmp_path: Path) -> Settings:
    import_dir = tmp_path / "import"
    import_dir.mkdir(parents=True, exist_ok=True)
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        import_dir=import_dir,
        monitor_enabled=False,
        auth_enabled=False,
        metadata_enabled=False,
        catalog_search_enabled=False,
    )
    provision_library_identity(settings)
    return settings


def test_fixed_layout_epub_imports_in_spine_order_and_preserves_source(tmp_path: Path):
    """Spine order overrides alphabetical image filenames and leaves source untouched."""
    settings = _app_settings(tmp_path)
    red = _png_bytes((220, 20, 20))
    green = _png_bytes((20, 200, 20))
    blue = _png_bytes((20, 40, 220))

    # Deliberately name images out of spine order: z_first -> a_second -> m_third.
    source = _write_epub(
        settings.import_dir / "Spine Saga" / "Spine Saga v01.epub",
        pages=[
            ("p_third", "m_third.png", blue),
            ("p_first", "z_first.png", red),
            ("p_second", "a_second.png", green),
        ],
        spine_order=["p_first", "p_second", "p_third"],
        xhtml_templates={
            "p_second": """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:svg="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">
  <head><title>SVG wrapper page</title></head>
  <body><svg:svg viewBox="0 0 40 60"><svg:image xlink:href="../images/a_second.png" width="40" height="60"/></svg:svg></body>
</html>"""
        },
        include_nonlinear_nav=True,
    )
    source_before = hashlib.sha256(source.read_bytes()).hexdigest()

    with TestClient(create_app(settings)) as client:
        wait_until_ready(client)
        scan = client.get("/api/import/scan").json()
        assert scan["skipped"] == []
        assert len(scan["groups"]) == 1
        group = scan["groups"][0]
        assert group["items"][0]["images"] == 3
        assert group["items"][0]["volume"] == "1"

        response = client.post(
            "/api/import", json={"groups": [group], "language": "en"}
        )
        assert response.status_code == 202
        status = wait_for_import(client)
        assert status["errors"] == []
        assert status["imported"] == 1

    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before

    cbz_files = list(settings.library_dir.rglob("*.cbz"))
    assert len(cbz_files) == 1
    with zipfile.ZipFile(cbz_files[0]) as cbz:
        names = sorted(n for n in cbz.namelist() if n.endswith(".png"))
        assert names == ["0001.png", "0002.png", "0003.png"]
        assert [cbz.read(name) for name in names] == [red, green, blue]
        assert "ComicInfo.xml" in cbz.namelist()

    # Re-importing the exact same EPUB is recognized as an identical duplicate.
    assert (
        LibraryImporter._matching_archive_page_signature(source, cbz_files[0]) is True
    )


@pytest.mark.parametrize(
    "label, kwargs, expected_fragment",
    [
        (
            "reflowable-meta",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "layout_meta": "reflowable",
            },
            "reflowable",
        ),
        (
            "visible-text",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "xhtml_templates": {
                    "p1": """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <body><p>Chapter One: A Novel</p><img src="../images/01.png"/></body>
</html>"""
                },
            },
            "text content",
        ),
        (
            "svg-text",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "xhtml_templates": {
                    "p1": """<?xml version="1.0" encoding="UTF-8"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink">
  <image xlink:href="../images/01.png"/>
  <text x="10" y="20">Dialogue</text>
</svg>"""
                },
            },
            "text content",
        ),
        (
            "no-image",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "xhtml_templates": {
                    "p1": """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml"><body><div/></body></html>"""
                },
            },
            "no image",
        ),
        (
            "multi-image-ambiguous",
            {
                "pages": [
                    ("p1", "01.png", _png_bytes((10, 10, 10))),
                    ("p2", "02.png", _png_bytes((20, 20, 20))),
                ],
                "spine_order": ["p1"],
                "xhtml_templates": {
                    "p1": """<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="http://www.w3.org/1999/xhtml">
  <body><img src="../images/01.png"/><img src="../images/02.png"/></body>
</html>"""
                },
            },
            "multiple images",
        ),
        (
            "drm-encryption",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "extra_files": {
                    "META-INF/encryption.xml": b"""<?xml version="1.0" encoding="UTF-8"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/images/01.png"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>"""
                },
            },
            "DRM-protected",
        ),
        (
            "drm-lcp",
            {
                "pages": [("p1", "01.png", _png_bytes((10, 10, 10)))],
                "extra_files": {"META-INF/license.lcpl": b'{"id":"lcp"}'},
            },
            "DRM-protected",
        ),
    ],
)
def test_unsupported_epubs_are_rejected_with_clear_reason(
    tmp_path: Path, label: str, kwargs: dict, expected_fragment: str
):
    settings = _app_settings(tmp_path)
    epub_path = _write_epub(
        settings.import_dir / "Rejected" / f"Rejected {label} v01.epub", **kwargs
    )
    with pytest.raises(EpubUnsupportedError, match=expected_fragment):
        epub_page_count(epub_path)

    scan = LibraryImporter(settings, object(), object()).scan()  # type: ignore[arg-type]
    assert scan["groups"] == []
    assert len(scan["skipped"]) == 1
    assert expected_fragment.lower() in scan["skipped"][0]["reason"].lower()


def test_font_obfuscation_encryption_xml_is_allowed(tmp_path: Path):
    epub_path = _write_epub(
        tmp_path / "ObfuscatedFont v01.epub",
        pages=[("p1", "01.png", _png_bytes((50, 60, 70)))],
        extra_files={
            "META-INF/encryption.xml": b"""<?xml version="1.0" encoding="UTF-8"?>
<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container"
            xmlns:enc="http://www.w3.org/2001/04/xmlenc#">
  <enc:EncryptedData>
    <enc:EncryptionMethod Algorithm="http://www.idpf.org/2008/embedding"/>
    <enc:CipherData><enc:CipherReference URI="OEBPS/fonts/custom.otf"/></enc:CipherData>
  </enc:EncryptedData>
</encryption>"""
        },
    )
    assert epub_page_count(epub_path) == 1


def test_failed_epub_conversion_leaves_no_partial_book_or_db_rows(tmp_path: Path):
    """A corrupt image on page 2 fails mid-conversion with zero library artifacts."""
    settings = _app_settings(tmp_path)
    source = _write_epub(
        settings.import_dir / "Broken Saga" / "Broken Saga v01.epub",
        pages=[
            ("p1", "01.png", _png_bytes((100, 100, 100))),
            ("p2", "02.png", b"not-a-valid-image-payload"),
        ],
    )
    source_before = hashlib.sha256(source.read_bytes()).hexdigest()

    with TestClient(create_app(settings)) as client:
        wait_until_ready(client)
        group = client.get("/api/import/scan").json()["groups"][0]
        response = client.post(
            "/api/import", json={"groups": [group], "language": "en"}
        )
        assert response.status_code == 202
        status = wait_for_import(client)
        assert status["imported"] == 0
        assert len(status["errors"]) == 1
        assert "corrupt" in status["errors"][0]["error"].lower()
        for series in client.get("/api/manga").json():
            detail = client.get(f"/api/manga/{series['id']}").json()
            assert detail["chapters"] == []

    assert list(settings.library_dir.rglob("*.cbz")) == []
    assert list(settings.staging_dir.glob("import-*")) == []
    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_before


def test_readonly_libraries_still_report_epub_as_unsupported(tmp_path: Path):
    app_settings = _app_settings(tmp_path)
    collection = tmp_path / "collection"
    _write_epub(
        collection / "Epub Saga" / "Epub Saga v01.epub",
        pages=[("p1", "01.png", _png_bytes((10, 20, 30)))],
    )
    with TestClient(create_app(app_settings)) as client:
        wait_until_ready(client)
        root = client.post(
            "/api/readonly-libraries", json={"path": str(collection)}
        ).json()
        preview = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
        assert preview["groups"] == []
        assert preview["unsupported"] == [
            {
                "path": "Epub Saga/Epub Saga v01.epub",
                "reason": "Unsupported format: .epub",
            }
        ]


def _damage_epub(path: Path, damage: str) -> None:
    page = '<html xmlns="http://www.w3.org/1999/xhtml"><body>{}</body></html>'
    templates = {
        "encoding": '<?xml version="1.0" encoding="Shift_JIS"?>' + page.format(""),
        "image address": page.format('<img src="//[x"/>'),
        "nesting": page.format("<div>" * 3000 + "</div>" * 3000),
    }
    _write_epub(
        path,
        pages=[("p1", "01.png", _png_bytes((1, 2, 3)))],
        xhtml_templates={"p1": templates[damage]} if damage in templates else None,
    )
    with zipfile.ZipFile(path) as archive:
        members = {item.filename: archive.read(item) for item in archive.infolist()}
    name = next(item for item in members if item.endswith("p1.xhtml"))
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for member, content in members.items():
            archive.writestr(member, content)
        info = archive.getinfo(name)
    data = bytearray(path.read_bytes())
    if damage == "compressed data":
        start = info.header_offset + 30 + len(name.encode())
        data[start : start + info.compress_size] = b"\xff" * info.compress_size
    elif damage == "encrypted member":
        central = data.rindex(name.encode()) - 46
        data[central + 8] |= 1
        data[info.header_offset + 6] |= 1
    path.write_bytes(data)


@pytest.mark.parametrize(
    "damage",
    ["encoding", "image address", "nesting", "compressed data", "encrypted member"],
)
def test_a_malformed_epub_is_skipped_and_the_scan_continues(
    tmp_path: Path, damage: str
):
    _damage_epub(tmp_path / "Broken v01.epub", damage)
    good = [("p1", "01.png", _png_bytes((1, 2, 3)))]
    _write_epub(tmp_path / "Good v02.epub", pages=good)

    scan = LibraryImporter.__new__(LibraryImporter)._scan_root(tmp_path)

    assert [item["path"] for group in scan["groups"] for item in group["items"]] == [
        "Good v02.epub"
    ]
    assert scan["skipped"] == [
        {
            "path": "Broken v01.epub",
            "reason": "EPUB archive is unreadable or invalid",
        }
    ]


def test_an_import_limit_is_not_reported_as_a_damaged_epub(tmp_path: Path):
    pages = [(f"p{n}", f"{n}.png", _png_bytes((n, 2, 3))) for n in (1, 2)]
    source = _write_epub(tmp_path / "Good v01.epub", pages=pages)

    with pytest.raises(ImportLimitError, match="1-page safety limit"):
        extract_epub_pages(source, tmp_path / "pages", limits=ImportLimits(pages=1))
