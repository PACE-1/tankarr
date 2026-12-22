"""Read-only parser and page extractor for DRM-free fixed-layout image EPUBs.

Only single-image-per-page comic/manga EPUBs are accepted. Reflowable text
books, DRM-protected archives, and spine documents with zero or multiple images
are rejected with an explicit reason so Library Import never guesses at layout
or writes partial output.
"""

from __future__ import annotations

import posixpath
import re
import stat
import xml.etree.ElementTree as ET
import zipfile
from collections.abc import Iterator
from contextlib import contextmanager
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

from PIL import Image, UnidentifiedImageError

from tankarr.archive import IMAGE_SUFFIXES
from tankarr.import_limits import ImportLimitError, ImportLimits, check_page_geometry

EPUB_SUFFIXES = {".epub"}

MAX_EPUB_XML_BYTES = 2 * 1024 * 1024

DRM_MARKER_PATHS = frozenset({"meta-inf/rights.xml", "meta-inf/license.lcpl"})
FONT_OBFUSCATION_ALGORITHMS = frozenset(
    {
        "http://www.idpf.org/2008/embedding",
        "http://ns.adobe.com/pdf/enc#RC",
    }
)
FONT_SUFFIXES = frozenset({".ttf", ".otf", ".woff", ".woff2"})

XHTML_MEDIA_TYPES = frozenset({"application/xhtml+xml", "text/html", "image/svg+xml"})
XHTML_SUFFIXES = frozenset({".xhtml", ".html", ".htm", ".svg"})

_IGNORED_TEXT_TAGS = frozenset(
    {
        "head",
        "title",
        "style",
        "script",
        "noscript",
        "template",
        "metadata",
        "desc",
    }
)
_AMBIGUOUS_LAYOUT_TAGS = frozenset({"canvas", "iframe", "video", "audio"})
_ENTITY_DECL_RE = re.compile(rb"<!\s*ENTITY\b", re.IGNORECASE)


class EpubUnsupportedError(ValueError):
    """Raised when an EPUB cannot be imported as a fixed-layout image book."""


@contextmanager
def _damage_as_unsupported() -> Iterator[None]:
    """Report anything a damaged EPUB makes a decoder raise as unsupported.

    zipfile, zlib, expat and urllib each raise their own errors for malformed
    input, and one bad file must not stop the scan of the others.
    """

    try:
        yield
    except (EpubUnsupportedError, ImportLimitError):
        raise
    except Exception as exc:
        raise EpubUnsupportedError("EPUB archive is unreadable or invalid") from exc


def _local_name(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[1].lower()
    if ":" in tag:
        return tag.rsplit(":", 1)[1].lower()
    return tag.lower()


def _is_zip_symlink(info: zipfile.ZipInfo) -> bool:
    mode = (info.external_attr >> 16) & 0o170000
    return mode == stat.S_IFLNK


def _normalize_zip_path(raw_path: str) -> str:
    cleaned = unquote(raw_path).replace("\\", "/")
    if cleaned.startswith("/"):
        raise EpubUnsupportedError("EPUB contains an absolute internal path")
    normalized = posixpath.normpath(cleaned)
    if normalized in {"", "."} or normalized == ".." or normalized.startswith("../"):
        raise EpubUnsupportedError("EPUB contains an unsafe relative path")
    return normalized


def _resolve_relative_path(base_member: str, href: str) -> str:
    parsed = urlsplit(href.strip())
    if parsed.scheme or parsed.netloc:
        raise EpubUnsupportedError(
            "EPUB spine page uses an unsupported image reference"
        )
    path_part = parsed.path
    if not path_part:
        raise EpubUnsupportedError("EPUB spine page uses an empty image reference")
    if path_part.startswith("/"):
        raise EpubUnsupportedError("EPUB spine page uses an absolute image path")
    base_dir = posixpath.dirname(base_member)
    joined = (
        posixpath.join(base_dir, unquote(path_part)) if base_dir else unquote(path_part)
    )
    return _normalize_zip_path(joined)


def _read_bounded_member(archive: zipfile.ZipFile, info: zipfile.ZipInfo) -> bytes:
    if info.is_dir():
        raise EpubUnsupportedError("EPUB metadata entry is a directory")
    if _is_zip_symlink(info):
        raise EpubUnsupportedError("EPUB contains symlinked archive members")
    if info.file_size > MAX_EPUB_XML_BYTES:
        raise EpubUnsupportedError("EPUB XML metadata exceeds size limit")
    chunks: list[bytes] = []
    total = 0
    with archive.open(info) as handle:
        while chunk := handle.read(65536):
            total += len(chunk)
            if total > MAX_EPUB_XML_BYTES:
                raise EpubUnsupportedError("EPUB XML metadata exceeds size limit")
            chunks.append(chunk)
    return b"".join(chunks)


def _parse_xml_strict(raw: bytes, label: str) -> ET.Element:
    if _ENTITY_DECL_RE.search(raw):
        raise EpubUnsupportedError(f"EPUB {label} contains disallowed XML entities")
    try:
        return ET.fromstring(raw)
    except ET.ParseError as exc:
        raise EpubUnsupportedError(f"EPUB {label} is not valid XML") from exc


def _build_member_index(archive: zipfile.ZipFile) -> dict[str, zipfile.ZipInfo]:
    index: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        if _is_zip_symlink(info):
            raise EpubUnsupportedError("EPUB contains symlinked archive members")
        if info.is_dir():
            continue
        name = info.filename.replace("\\", "/")
        index[name] = info
    return index


def _check_drm(archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo]) -> None:
    lowered = {name.lower(): info for name, info in members.items()}
    for marker in DRM_MARKER_PATHS:
        if marker in lowered:
            raise EpubUnsupportedError("EPUB is DRM-protected")
    encryption_info = lowered.get("meta-inf/encryption.xml")
    if encryption_info is None:
        return
    raw = _read_bounded_member(archive, encryption_info)
    try:
        root = _parse_xml_strict(raw, "encryption metadata")
    except EpubUnsupportedError as exc:
        raise EpubUnsupportedError(
            "EPUB contains unreadable encryption metadata"
        ) from exc
    encrypted_nodes = [
        elem for elem in root.iter() if _local_name(elem.tag) == "encrypteddata"
    ]
    if not encrypted_nodes:
        return
    for node in encrypted_nodes:
        algorithm = ""
        uri = ""
        for child in node.iter():
            tag = _local_name(child.tag)
            if tag == "encryptionmethod" and not algorithm:
                algorithm = (child.attrib.get("Algorithm") or "").strip()
            elif tag == "cipherreference" and not uri:
                uri = (child.attrib.get("URI") or "").strip()
        is_font_obfuscation = (
            algorithm in FONT_OBFUSCATION_ALGORITHMS
            and Path(unquote(uri)).suffix.lower() in FONT_SUFFIXES
        )
        if not is_font_obfuscation:
            raise EpubUnsupportedError("EPUB is DRM-protected")


def _locate_opf_path(
    archive: zipfile.ZipFile, members: dict[str, zipfile.ZipInfo]
) -> str:
    lowered = {name.lower(): info for name, info in members.items()}
    container_info = lowered.get("meta-inf/container.xml")
    if container_info is None:
        raise EpubUnsupportedError("EPUB is missing META-INF/container.xml")
    root = _parse_xml_strict(
        _read_bounded_member(archive, container_info), "container.xml"
    )
    fallback_path: str | None = None
    for elem in root.iter():
        if _local_name(elem.tag) != "rootfile":
            continue
        full_path = (elem.attrib.get("full-path") or "").strip()
        if not full_path:
            continue
        media_type = (elem.attrib.get("media-type") or "").strip().lower()
        if media_type == "application/oebps-package+xml":
            return _normalize_zip_path(full_path)
        if fallback_path is None:
            fallback_path = _normalize_zip_path(full_path)
    if fallback_path is None:
        raise EpubUnsupportedError("EPUB container.xml lists no OPF package document")
    return fallback_path


def _has_visible_text(text: str | None) -> bool:
    if not text:
        return False
    cleaned = text.replace("\ufeff", "").replace("\u200b", "").replace("\u00a0", "")
    return bool(cleaned.strip())


def _extract_image_href(attrib: dict[str, str], tag: str) -> str | None:
    if tag == "img":
        for key, value in attrib.items():
            if _local_name(key) == "src" and value.strip():
                return value.strip()
        return None
    if tag == "image":
        for key, value in attrib.items():
            if _local_name(key) == "href" and value.strip():
                return value.strip()
        return None
    return None


def _inspect_xml_page(root: ET.Element) -> list[str]:
    root_tag = _local_name(root.tag)
    images: list[str] = []

    if root_tag == "svg":
        for elem in root.iter():
            tag = _local_name(elem.tag)
            if tag in _AMBIGUOUS_LAYOUT_TAGS:
                raise EpubUnsupportedError(
                    "EPUB uses an unsupported or ambiguous page layout"
                )
            if tag in {"text", "tspan", "textpath"}:
                if _has_visible_text(elem.text) or _has_visible_text(elem.tail):
                    raise EpubUnsupportedError(
                        "EPUB contains text content; only fixed-layout image EPUBs are supported"
                    )
            elif tag == "image":
                href = _extract_image_href(elem.attrib, "image")
                if href is None:
                    raise EpubUnsupportedError(
                        "EPUB spine page contains an image element without a source"
                    )
                images.append(href)
        return images

    def walk(node: ET.Element, *, in_ignored: bool, in_svg: bool) -> None:
        tag = _local_name(node.tag)
        if tag in _IGNORED_TEXT_TAGS:
            return
        if not in_ignored and tag in _AMBIGUOUS_LAYOUT_TAGS:
            raise EpubUnsupportedError(
                "EPUB uses an unsupported or ambiguous page layout"
            )
        next_svg = in_svg or tag == "svg"
        if not in_ignored:
            if not next_svg or tag in {"text", "tspan", "textpath"}:
                if _has_visible_text(node.text):
                    raise EpubUnsupportedError(
                        "EPUB contains text content; only fixed-layout image EPUBs are supported"
                    )
        if tag == "img":
            href = _extract_image_href(node.attrib, "img")
            if href is None:
                raise EpubUnsupportedError(
                    "EPUB spine page contains an image element without a source"
                )
            images.append(href)
        elif tag == "image" and next_svg:
            href = _extract_image_href(node.attrib, "image")
            if href is None:
                raise EpubUnsupportedError(
                    "EPUB spine page contains an image element without a source"
                )
            images.append(href)
        for child in node:
            walk(child, in_ignored=in_ignored, in_svg=next_svg)
            if not in_ignored and (
                not next_svg or tag in {"text", "tspan", "textpath"}
            ):
                if _has_visible_text(child.tail):
                    raise EpubUnsupportedError(
                        "EPUB contains text content; only fixed-layout image EPUBs are supported"
                    )

    body = next((elem for elem in root.iter() if _local_name(elem.tag) == "body"), None)
    walk(body if body is not None else root, in_ignored=False, in_svg=False)
    return images


class _HtmlPageParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.images: list[str] = []
        self.has_text = False
        self.has_ambiguous_tag = False
        self.missing_image_src = False
        self._ignored_depth = 0
        self._svg_depth = 0
        self._svg_text_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_name(tag)
        if lower in _IGNORED_TEXT_TAGS:
            self._ignored_depth += 1
            return
        if self._ignored_depth > 0:
            return
        if lower in _AMBIGUOUS_LAYOUT_TAGS:
            self.has_ambiguous_tag = True
            return
        if lower == "svg":
            self._svg_depth += 1
        elif self._svg_depth > 0 and lower in {"text", "tspan", "textpath"}:
            self._svg_text_depth += 1
        attrib = {key: (value or "") for key, value in attrs}
        if lower == "img":
            href = _extract_image_href(attrib, "img")
            if href is None:
                self.missing_image_src = True
            else:
                self.images.append(href)
        elif lower == "image" and self._svg_depth > 0:
            href = _extract_image_href(attrib, "image")
            if href is None:
                self.missing_image_src = True
            else:
                self.images.append(href)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = _local_name(tag)
        if lower in _IGNORED_TEXT_TAGS or self._ignored_depth > 0:
            return
        if lower in _AMBIGUOUS_LAYOUT_TAGS:
            self.has_ambiguous_tag = True
            return
        attrib = {key: (value or "") for key, value in attrs}
        if lower == "img":
            href = _extract_image_href(attrib, "img")
            if href is None:
                self.missing_image_src = True
            else:
                self.images.append(href)
        elif lower == "image" and self._svg_depth > 0:
            href = _extract_image_href(attrib, "image")
            if href is None:
                self.missing_image_src = True
            else:
                self.images.append(href)

    def handle_endtag(self, tag: str) -> None:
        lower = _local_name(tag)
        if lower in _IGNORED_TEXT_TAGS and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif lower == "svg" and self._svg_depth > 0:
            self._svg_depth -= 1
        elif lower in {"text", "tspan", "textpath"} and self._svg_text_depth > 0:
            self._svg_text_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._ignored_depth > 0:
            return
        if self._svg_depth > 0 and self._svg_text_depth == 0:
            return
        if _has_visible_text(data):
            self.has_text = True


def _inspect_spine_document(raw: bytes) -> list[str]:
    if _ENTITY_DECL_RE.search(raw):
        raise EpubUnsupportedError(
            "EPUB page document contains disallowed XML entities"
        )
    try:
        root = ET.fromstring(raw)
    except ET.ParseError:
        parser = _HtmlPageParser()
        parser.feed(raw.decode("utf-8", errors="replace"))
        parser.close()
        if parser.has_ambiguous_tag:
            raise EpubUnsupportedError(
                "EPUB uses an unsupported or ambiguous page layout"
            ) from None
        if parser.has_text:
            raise EpubUnsupportedError(
                "EPUB contains text content; only fixed-layout image EPUBs are supported"
            ) from None
        if parser.missing_image_src:
            raise EpubUnsupportedError(
                "EPUB spine page contains an image element without a source"
            ) from None
        return parser.images
    return _inspect_xml_page(root)


@_damage_as_unsupported()
def epub_spine_image_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    """Resolve every linear OPF spine item to its single image ZipInfo in order."""
    members = _build_member_index(archive)
    _check_drm(archive, members)

    opf_path = _locate_opf_path(archive, members)
    opf_info = members.get(opf_path)
    if opf_info is None:
        raise EpubUnsupportedError("EPUB is missing its OPF package document")
    opf_root = _parse_xml_strict(
        _read_bounded_member(archive, opf_info), "OPF package document"
    )

    for elem in opf_root.iter():
        if _local_name(elem.tag) != "meta":
            continue
        prop = (elem.attrib.get("property") or "").strip().lower()
        if (
            prop == "rendition:layout"
            and (elem.text or "").strip().lower() == "reflowable"
        ):
            raise EpubUnsupportedError(
                "EPUB is reflowable; only fixed-layout image EPUBs are supported"
            )
        name = (elem.attrib.get("name") or "").strip().lower()
        content = (elem.attrib.get("content") or "").strip().lower()
        if name == "fixed-layout" and content == "false":
            raise EpubUnsupportedError(
                "EPUB is reflowable; only fixed-layout image EPUBs are supported"
            )

    manifest: dict[str, tuple[str, str]] = {}
    for elem in opf_root.iter():
        if _local_name(elem.tag) != "item":
            continue
        item_id = (elem.attrib.get("id") or "").strip()
        href = (elem.attrib.get("href") or "").strip()
        media_type = (elem.attrib.get("media-type") or "").strip().lower()
        if not item_id or not href:
            continue
        resolved = _resolve_relative_path(opf_path, href)
        manifest[item_id] = (resolved, media_type)

    spine_elem = next(
        (elem for elem in opf_root.iter() if _local_name(elem.tag) == "spine"), None
    )
    if spine_elem is None:
        raise EpubUnsupportedError("EPUB OPF document is missing a spine")

    itemrefs = [child for child in spine_elem if _local_name(child.tag) == "itemref"]
    linear_itemrefs = [
        ref
        for ref in itemrefs
        if (ref.attrib.get("linear") or "yes").strip().lower() != "no"
    ]
    if not linear_itemrefs:
        raise EpubUnsupportedError("EPUB spine contains no readable pages")

    pages: list[zipfile.ZipInfo] = []
    for ref in linear_itemrefs:
        props = {
            token.lower() for token in (ref.attrib.get("properties") or "").split()
        }
        if "rendition:layout-reflowable" in props:
            raise EpubUnsupportedError(
                "EPUB is reflowable; only fixed-layout image EPUBs are supported"
            )
        idref = (ref.attrib.get("idref") or "").strip()
        entry = manifest.get(idref)
        if entry is None:
            raise EpubUnsupportedError("EPUB spine references a missing manifest item")
        member_path, media_type = entry
        member_info = members.get(member_path)
        if member_info is None:
            raise EpubUnsupportedError("EPUB spine references a missing archive entry")

        suffix = Path(member_path).suffix.lower()
        if (
            media_type.startswith("image/") and media_type != "image/svg+xml"
        ) or suffix in IMAGE_SUFFIXES:
            if suffix not in IMAGE_SUFFIXES:
                raise EpubUnsupportedError(
                    f"EPUB references an unsupported image format: {suffix or media_type}"
                )
            pages.append(member_info)
            continue

        if media_type in XHTML_MEDIA_TYPES or suffix in XHTML_SUFFIXES:
            raw_doc = _read_bounded_member(archive, member_info)
            image_refs = _inspect_spine_document(raw_doc)
            if not image_refs:
                raise EpubUnsupportedError("EPUB spine page contains no image")
            if len(image_refs) > 1:
                raise EpubUnsupportedError(
                    "EPUB spine page contains multiple images (ambiguous layout)"
                )
            image_path = _resolve_relative_path(member_path, image_refs[0])
            image_info = members.get(image_path)
            if image_info is None:
                raise EpubUnsupportedError("EPUB spine page references a missing image")
            image_suffix = Path(image_path).suffix.lower()
            if image_suffix not in IMAGE_SUFFIXES:
                raise EpubUnsupportedError(
                    f"EPUB references an unsupported image format: {image_suffix or 'unknown'}"
                )
            pages.append(image_info)
            continue

        raise EpubUnsupportedError(
            f"EPUB spine contains unsupported content ({media_type or suffix or 'unknown'})"
        )

    if not pages:
        raise EpubUnsupportedError("EPUB contains no image pages")
    return pages


@_damage_as_unsupported()
def epub_page_count(path: Path) -> int:
    """Validate an EPUB and return its fixed-layout image page count."""
    with zipfile.ZipFile(path) as archive:
        return len(epub_spine_image_members(archive))


def epub_page_signature(path: Path) -> tuple[tuple[int, int], ...]:
    """Return (size, CRC32) tuples for an EPUB's spine images in spine order."""
    try:
        with zipfile.ZipFile(path) as archive:
            members = epub_spine_image_members(archive)
            return tuple((info.file_size, info.CRC) for info in members)
    except (OSError, zipfile.BadZipFile, EpubUnsupportedError):
        return ()


@_damage_as_unsupported()
def extract_epub_pages(
    source: Path, target: Path, *, limits: ImportLimits
) -> list[Path]:
    """Extract fixed-layout EPUB images in exact OPF spine order into target."""
    target.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(source) as archive:
        members = epub_spine_image_members(archive)
        limits.check(sum(item.file_size for item in members), len(members), target)
        pages: list[Path] = []
        total = 0
        for index, item in enumerate(members, start=1):
            suffix = Path(item.filename).suffix.lower()
            page = target / f"{index:04d}{suffix}"
            with archive.open(item) as member, page.open("wb") as handle:
                while chunk := member.read(1024 * 1024):
                    total += len(chunk)
                    limits.check(total, index, target, reserve_output=False)
                    handle.write(chunk)
            check_page_geometry(page)
            try:
                with Image.open(page) as img:
                    img.verify()
            except (UnidentifiedImageError, OSError) as exc:
                raise EpubUnsupportedError(
                    f"EPUB page {index} is corrupt or unreadable"
                ) from exc
            pages.append(page)
        return pages
