"""Assemble an exact book from verified chapter files, then recycle its sources."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import tempfile
import zipfile
from collections import defaultdict
from contextlib import contextmanager
from dataclasses import asdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query

from tankarr.archive import IMAGE_SUFFIXES, MAX_COMIC_INFO_BYTES, package_cbz_validated
from tankarr.chapter_map import canonical_label, chapters_by_volume
from tankarr.chapter_mapping import effective_edition_book_count
from tankarr.comicinfo import build_comic_info
from tankarr.database import Database
from tankarr.import_limits import ImportLimitError, ImportLimits, check_page_geometry
from tankarr.importer import natural_key
from tankarr.naming import final_library_path
from tankarr.series_unit import is_volume_release
from tankarr.service import (
    LOCAL_CONTENT_FINGERPRINT_VERSION,
    ExternalImportConflict,
    LibraryUnavailable,
    RecoveryBlocked,
    TankarrService,
    UnsafeLibraryPath,
    local_page_content_sha256,
)


class AssemblyConflict(ValueError):
    def __init__(self, message: str, *, missing_chapters: list[str] | None = None):
        super().__init__(message)
        self.detail = {"message": message, "missing_chapters": missing_chapters or []}


def _source_label(release: dict[str, Any]) -> str:
    label = str(
        release.get("source_name") or release.get("provider") or "Unknown source"
    )
    language = str(release.get("language") or "").upper()
    suffix = f"({language})"
    return f"{label} {suffix}" if language and not label.endswith(suffix) else label


@contextmanager
def _open_library_file(path: Path, root: Path):
    """Open beneath the verified root without following changed symlink parents."""
    relative = path.relative_to(root)
    descriptor = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for part in relative.parts[:-1]:
            child = os.open(
                part,
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
                dir_fd=descriptor,
            )
            os.close(descriptor)
            descriptor = child
        file_descriptor = os.open(
            relative.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
            dir_fd=descriptor,
        )
        with os.fdopen(file_descriptor, "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise AssemblyConflict("A source is not a regular chapter file")
            yield handle
    finally:
        os.close(descriptor)


def _image_members(archive: zipfile.ZipFile) -> list[zipfile.ZipInfo]:
    entries = sorted(
        (
            item
            for item in archive.infolist()
            if not item.is_dir()
            and Path(item.filename).suffix.casefold() in IMAGE_SUFFIXES
            and not item.filename.startswith("__MACOSX")
            and not Path(item.filename).name.startswith(".")
        ),
        key=lambda item: natural_key(item.filename),
    )
    if not entries:
        raise AssemblyConflict("A chapter archive contains no image pages")
    if any(stat.S_ISLNK(item.external_attr >> 16) for item in entries):
        raise AssemblyConflict("Symlinked archive pages cannot be assembled")
    if any(item.flag_bits & 1 for item in entries):
        raise AssemblyConflict("Encrypted chapter pages cannot be assembled")
    return entries


def _file_state(info: os.stat_result) -> tuple[int, ...]:
    """Any write moves the change time, which no program can set back."""
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _hashed_file(path: Path, root: Path) -> tuple[dict[str, Any], tuple[int, ...]]:
    """Return the reviewed facts of one file and its state before the hash."""
    with _open_library_file(path, root) as handle:
        before = os.fstat(handle.fileno())
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
        handle.seek(0)
        with zipfile.ZipFile(handle) as archive:
            images = _image_members(archive)
            pages = len(images)
            expanded = sum(item.file_size for item in images)
        after = os.fstat(handle.fileno())

    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)

    if identity(before) != identity(after):
        raise AssemblyConflict("A chapter file changed while it was inspected")
    return {
        "path": str(path),
        "sha256": digest,
        "size": after.st_size,
        "identity": identity(after),
        "pages": pages,
        "expanded_bytes": expanded,
    }, _file_state(before)


def _file_snapshot(path: Path, root: Path) -> dict[str, Any]:
    return _hashed_file(path, root)[0]


class _HashedFiles:
    """Hashes taken before a write transaction and compared again inside it."""

    def __init__(self) -> None:
        self._files: dict[Path, tuple[dict[str, Any], tuple[int, ...]]] = {}

    def read(self, path: Path, root: Path) -> dict[str, Any]:
        self._files[path] = _hashed_file(path, root)
        return self._files[path][0]

    def recall(self, path: Path, root: Path) -> dict[str, Any]:
        if path in self._files:
            snapshot, state = self._files[path]
            with _open_library_file(path, root) as handle:
                if _file_state(os.fstat(handle.fileno())) == state:
                    return snapshot
        raise AssemblyConflict("A chapter file changed after it was checked")


class BookAssembler:
    def __init__(self, database: Database, service: TankarrService):
        self.database = database
        self.service = service
        self._confirmation_key = secrets.token_bytes(32)

    def _confirmation(self, plan: dict[str, Any]) -> str:
        reviewed = {
            **plan,
            "manga": {
                key: plan["manga"].get(key)
                for key in (
                    "id",
                    "title",
                    "authors",
                    "description",
                    "preferred_language",
                    "metadata",
                )
            },
        }
        payload = json.dumps(
            reviewed, sort_keys=True, separators=(",", ":"), default=str
        )
        return hmac.new(
            self._confirmation_key, payload.encode(), hashlib.sha256
        ).hexdigest()

    def _plan(
        self, manga_id: str, volume: str, inspect=_file_snapshot, *, space=True
    ) -> dict[str, Any]:
        label = canonical_label(volume)
        if label is None or Decimal(label) < 1:
            raise AssemblyConflict("Volume must be a positive number")
        manga = self.database.get_manga(manga_id, include_logical_counts=False)
        releases = self.database.list_chapters(manga_id, manga["preferred_language"])
        entries = self.database.chapter_map(manga_id)
        exact = chapters_by_volume(entries)
        required = sorted(exact.get(label, ()), key=Decimal)
        if not required:
            raise AssemblyConflict("An exact chapter-to-book map is required")
        if any(
            set(required) & chapters
            for other_volume, chapters in exact.items()
            if other_volume != label
        ):
            raise AssemblyConflict(
                "The exact map assigns a chapter to more than one book"
            )
        if any(
            release.get("downloaded")
            and is_volume_release(release)
            and canonical_label(release.get("volume")) == label
            for release in releases
            # An unresolved provider chapter with a volume hint is not a book.
            if str(release.get("release_unit") or "chapter") == "volume"
            or release.get("source_chapter") is None
        ):
            raise AssemblyConflict("This volume is already owned")
        root = self.service._series_root(manga)
        selected = []
        missing = []
        problems = []
        canonical = {number for numbers in exact.values() for number in numbers}
        # A whole chapter the map lists beside its own parts has no file of
        # its own: Adekan's volume 18 maps 65, 65.1 and 65.2, the two parts
        # are on disk and no source has ever carried a "65". The parts are
        # already required for this book, so they cover it; demanding the
        # whole as well only blocks the assembly for good. What counts is a
        # usable file, not a row: a provider may list the whole and never
        # deliver it. A book that maps the whole alone keeps the ordinary
        # path, where the parts stand in for it.
        required_parts: dict[str, list[str]] = defaultdict(list)
        for other in required:
            base = self._part_base(other)
            if base is not None and base in required:
                required_parts[base].append(other)
        # Only a complete contiguous set from one base is that chapter split
        # in two, exactly as the split candidates demand. A lone "55.5" is a
        # side story the sources list below the numbering, not half of 55.
        parts_in_book = {
            base
            for base, parts in required_parts.items()
            if len(parts) >= 2
            and sorted(parts, key=Decimal)
            == [
                canonical_label(format(Decimal(base) + Decimal(index) / 10, "f"))
                for index in range(1, len(parts) + 1)
            ]
        }
        for number in required:
            alternatives = [
                [
                    [
                        release
                        for release in releases
                        if canonical_label(release.get("chapter")) == number
                    ]
                ],
                *self._split_candidates(number, releases, canonical),
            ]
            chosen = None
            errors = []
            for groups in alternatives:
                files = []
                for candidates in groups:
                    item, failures = self._select_file(candidates, root, inspect)
                    errors.extend(failures)
                    if item is None:
                        break
                    files.append({**item, "chapter": number})
                else:
                    chosen = files
                    break
            if chosen is None:
                # Nothing at all to select for the whole, and its own parts
                # are the book: the whole was never published. A file that
                # existed and was refused is a failure, never a silent skip,
                # or an unsafe path would quietly drop a chapter.
                if number in parts_in_book and not errors:
                    continue
                missing.append(number)
                if errors:
                    problems.append(f"Chapter {number}: {errors[0]}")
            else:
                selected.extend(chosen)
        if missing:
            message = "Every mapped chapter must have a usable file on disk"
            if problems:
                message += ". " + "; ".join(problems)
            raise AssemblyConflict(message, missing_chapters=missing)
        paths = [Path(item["file"]["path"]) for item in selected]
        if len(set(paths)) != len(paths):
            raise AssemblyConflict("Several mapped chapters refer to the same file")
        self.service._assert_library_paths_not_shared(
            manga_id, {str(item["release"]["id"]) for item in selected}, paths
        )
        limits = ImportLimits.from_settings(self.service.settings)
        expanded = sum(item["file"]["expanded_bytes"] for item in selected)
        pages = sum(item["file"]["pages"] for item in selected)
        limits.check(
            expanded, pages, self.service.settings.data_dir, reserve_output=space
        )
        metadata = (self.database.get_series_metadata(manga_id) or {}).get("data") or {}
        volume_metadata = next(
            (
                item["data"]
                for item in self.database.list_volume_metadata(manga_id)
                if canonical_label(item["volume_key"]) == label
            ),
            {},
        )
        book_count = effective_edition_book_count(manga)
        if book_count is not None:
            metadata = {**metadata, "book_count": book_count}
        manga = {**manga, "metadata": metadata}
        chapter_ids = [str(item["release"]["id"]) for item in selected]
        identity = json.dumps([manga_id, manga["preferred_language"], label])
        sources = sorted({_source_label(item["release"]) for item in selected})
        notes = f"Assembled from chapters {', '.join(required)}; sources: {', '.join(sources)}"
        sections = []
        start = 0
        for item in selected:
            if not sections or sections[-1][0] != item["chapter"]:
                sections.append([item["chapter"], start])
            start += item["file"]["pages"]
        provenance = {
            "sections": sections,
            "version": 1,
            "chapter_ids": chapter_ids,
            "chapters": required,
            "volume": label,
            "sources": sources,
            "notes": notes,
        }
        book = {
            "id": "assembled-" + hashlib.sha256(identity.encode()).hexdigest()[:32],
            "provider": "assembled",
            "release_unit": "volume",
            "volume": label,
            "chapter": None,
            "language": manga["preferred_language"],
            "title": volume_metadata.get("title") or f"Volume {label}",
            "metadata": volume_metadata,
            "pages": pages,
            "version": 1,
            "groups": [],
            "publish_at": None,
            "source_url": "",
            "assembled_from": provenance,
            "notes": notes,
        }
        destination = self.service._confined_library_path(
            final_library_path(root, manga, book, self.service._naming()), root
        )
        return {
            "manga": manga,
            "volume": label,
            "map": [asdict(entry) for entry in entries],
            "releases": [
                release
                for release in releases
                if canonical_label(release.get("chapter")) in required
                or canonical_label(release.get("volume")) == label
                or self._part_base(release.get("chapter")) in required
            ],
            "selected": selected,
            "required": required,
            "book": book,
            "root": str(root),
            "destination": str(destination),
            "destination_file": inspect(destination, root)
            if destination.exists()
            else None,
        }

    @staticmethod
    def _part_base(label: object) -> str | None:
        canonical = canonical_label(label)
        if canonical is None:
            return None
        number = Decimal(canonical)
        if number != number.to_integral_value():
            return str(int(number))
        return None

    @classmethod
    def _split_candidates(cls, number, releases, canonical):
        base = Decimal(number)
        if base <= 0 or base != base.to_integral_value():
            return []
        sources = defaultdict(lambda: defaultdict(list))
        for release in releases:
            part = canonical_label(
                release.get("chapter")
                if release.get("chapter") is not None
                else release.get("source_chapter")
            )
            if part in canonical or cls._part_base(part) != number:
                continue
            source = str(
                release.get("source_key")
                or release.get("source_name")
                or release.get("provider")
            )
            sources[source][part].append(release)
        alternatives = []
        for source in sorted(sources):
            parts = sorted(sources[source], key=Decimal)
            # Only a complete contiguous set from one source represents the
            # whole chapter. A missing known final part cannot be truncated.
            expected = [
                canonical_label(format(base + Decimal(index) / 10, "f"))
                for index in range(1, len(parts) + 1)
            ]
            if len(parts) >= 2 and parts == expected:
                alternatives.append([sources[source][part] for part in parts])
        return alternatives

    def _select_file(self, candidates, root, inspect):
        errors = []
        for release in sorted(
            candidates,
            key=lambda release: (
                int(release.get("version") or 0),
                int(release.get("pages") or 0),
                str(release.get("publish_at") or ""),
                str(release.get("id") or ""),
            ),
            reverse=True,
        ):
            if (
                not release.get("downloaded")
                or is_volume_release(release)
                or str(release.get("numbering_status") or "mapped") != "mapped"
            ):
                continue
            try:
                recorded = release.get("library_path")
                if not recorded:
                    raise AssemblyConflict("No recorded library file")
                path = self.service._recorded_library_path(str(recorded), root)
                snapshot = inspect(path, root)
                expected = self.service._expected_library_digest(release)
                if expected and not hmac.compare_digest(expected, snapshot["sha256"]):
                    raise AssemblyConflict(
                        "The chapter file differs from its hash ledger"
                    )
                return {"release": release, "file": snapshot}, errors
            except (OSError, ValueError, zipfile.BadZipFile) as exc:
                errors.append(str(exc))
        return None, errors

    def _response(self, plan: dict[str, Any]) -> dict[str, Any]:
        return {
            "manga_id": plan["manga"]["id"],
            "volume": plan["volume"],
            "filename": Path(plan["destination"]).name,
            "pages": plan["book"]["pages"],
            "chapters": [
                {
                    "id": item["release"]["id"],
                    "chapter": item["chapter"],
                    "source_chapter": item["release"]["chapter"],
                    "pages": item["file"]["pages"],
                    "source": item["release"].get("source_name")
                    or item["release"]["provider"],
                }
                for item in plan["selected"]
            ],
            "confirmation_snapshot": self._confirmation(plan),
        }

    def preview(
        self, manga_id: str, volume: str, *, worker_manifest: bool = False
    ) -> dict[str, Any]:
        with self.database.read_snapshot():
            plan = self._plan(manga_id, volume)
            result = self._response(plan)
            if worker_manifest:
                result["worker_manifest"] = self.worker_manifest(plan)
            return result

    @staticmethod
    def worker_manifest(plan):
        """Portable packaging inputs; no library paths or credentials leave the host."""
        return {
            "version": 1,
            "comic_info": build_comic_info(
                plan["manga"], plan["book"], plan["book"]["pages"]
            ).decode("utf-8"),
            "pages": plan["book"]["pages"],
            "expanded_bytes": sum(
                x["file"]["expanded_bytes"] for x in plan["selected"]
            ),
            "sources": [
                {
                    "id": item["release"]["id"],
                    "file": f"{index:06d}.cbz",
                    **{key: item["file"][key] for key in ("sha256", "size", "pages")},
                }
                for index, item in enumerate(plan["selected"], start=1)
            ],
        }

    def _accept_prepared(self, plan, upload_id: str, workspace: Path):
        """Attest remote packaging without unpacking/repackaging on the library host.

        A worker is not trusted to assert provenance. Compare every ordered page
        with the still-owned sources, then use the normal publication/retirement
        transaction and its fresh snapshot checks.
        """
        if not re.fullmatch(r"[a-f0-9]{32}", upload_id):
            raise AssemblyConflict("Invalid assembly upload session")
        root = self.service.settings.data_dir / "import-uploads"
        source = root / upload_id / "assembled.cbz"
        destination = workspace / "assembled.cbz"
        manifest = self.worker_manifest(plan)
        maximum = (
            manifest["expanded_bytes"]
            + MAX_COMIC_INFO_BYTES
            + manifest["pages"] * 1024
            + 1024**2
        )
        limits = ImportLimits.from_settings(self.service.settings)
        archive_digest = hashlib.sha256()
        size = 0
        with (
            _open_library_file(source, root) as reader,
            destination.open("xb") as writer,
        ):
            limits.check(manifest["expanded_bytes"], manifest["pages"], workspace)
            while chunk := reader.read(1024 * 1024):
                size += len(chunk)
                if size > maximum:
                    raise AssemblyConflict(
                        "Prepared book exceeds the source size budget"
                    )
                archive_digest.update(chunk)
                writer.write(chunk)

        expected = hashlib.sha256(LOCAL_CONTENT_FINGERPRINT_VERSION)
        names = []
        sizes = []
        for item in plan["selected"]:
            with (
                _open_library_file(
                    Path(item["file"]["path"]), Path(plan["root"])
                ) as handle,
                zipfile.ZipFile(handle) as archive,
            ):
                members = _image_members(archive)
                if len({x.filename for x in members}) != len(members):
                    raise AssemblyConflict("Duplicate source page names")
                for member in members:
                    index = len(names) + 1
                    names.append(
                        f"{index:06d}{Path(member.filename).suffix.casefold()}"
                    )
                    sizes.append(member.file_size)
                    expected.update(f"{index}:{member.file_size}\0".encode())
                    with archive.open(member) as reader:
                        while chunk := reader.read(1024 * 1024):
                            expected.update(chunk)
        actual = hashlib.sha256(LOCAL_CONTENT_FINGERPRINT_VERSION)
        with zipfile.ZipFile(destination) as archive:
            if archive.namelist() != ["ComicInfo.xml", *names]:
                raise AssemblyConflict(
                    "Prepared book pages differ from the source order"
                )
            if any(x.compress_type != zipfile.ZIP_STORED for x in archive.infolist()):
                raise AssemblyConflict(
                    "Prepared books must store pages without compression"
                )
            info = archive.getinfo("ComicInfo.xml")
            if info.file_size > MAX_COMIC_INFO_BYTES:
                raise AssemblyConflict("Prepared book metadata exceeds the size limit")
            if archive.read(info) != manifest["comic_info"].encode("utf-8"):
                raise AssemblyConflict(
                    "Prepared book metadata differs from the preview"
                )
            for index, name in enumerate(names, start=1):
                member = archive.getinfo(name)
                if stat.S_ISLNK(member.external_attr >> 16) or member.flag_bits & 1:
                    raise AssemblyConflict("Unsafe prepared page")
                # Size is also bound by the ordered payload digest; reject bombs
                # before attempting to read any expanded page.
                if member.file_size != sizes[index - 1]:
                    raise AssemblyConflict("Prepared page exceeds the source budget")
                actual.update(f"{index}:{member.file_size}\0".encode())
                with archive.open(member) as reader:
                    while chunk := reader.read(1024 * 1024):
                        actual.update(chunk)
        if len(names) != manifest["pages"] or not hmac.compare_digest(
            expected.hexdigest(), actual.hexdigest()
        ):
            raise AssemblyConflict(
                "Prepared book does not contain exactly the source pages"
            )
        return (
            destination,
            {
                "sha256": archive_digest.hexdigest(),
                "size": size,
                "page_count": len(names),
            },
            actual.hexdigest(),
        )

    def _package(self, plan: dict[str, Any], workspace: Path):
        limits = ImportLimits.from_settings(self.service.settings)
        pages = []
        total = 0
        for item in plan["selected"]:
            # A verified private copy prevents later library edits from mixing
            # old and new bytes in the assembled volume.
            copied = workspace / "source.cbz"
            digest = hashlib.sha256()
            copied_bytes = 0
            with (
                _open_library_file(
                    Path(item["file"]["path"]), Path(plan["root"])
                ) as source,
                copied.open("xb") as target,
            ):
                while chunk := source.read(1024 * 1024):
                    copied_bytes += len(chunk)
                    if copied_bytes > item["file"]["size"]:
                        raise AssemblyConflict("A chapter file grew after preview")
                    limits.check(total + copied_bytes, len(pages), workspace)
                    digest.update(chunk)
                    target.write(chunk)
            if not hmac.compare_digest(digest.hexdigest(), item["file"]["sha256"]):
                raise AssemblyConflict("A chapter file changed after preview")
            with zipfile.ZipFile(copied) as archive:
                for member in _image_members(archive):
                    number = len(pages) + 1
                    page = (
                        workspace
                        / f"{number:06d}{Path(member.filename).suffix.casefold()}"
                    )
                    with archive.open(member) as reader, page.open("xb") as writer:
                        while chunk := reader.read(1024 * 1024):
                            total += len(chunk)
                            limits.check(total, number, workspace)
                            writer.write(chunk)
                    check_page_geometry(page)
                    pages.append(page)
            copied.unlink()
        if len(pages) != plan["book"]["pages"]:
            raise AssemblyConflict("Chapter page counts changed after preview")
        content_sha256 = local_page_content_sha256(pages)
        path, archive_info = package_cbz_validated(
            workspace / "assembled.cbz", pages, plan["manga"], plan["book"]
        )
        return path, archive_info, content_sha256

    def _publish_and_retire(self, plan, packaged, confirmation):
        path, archive_info, content_sha256 = packaged
        # Hashing and copying can take minutes, and every other database writer
        # would wait for it. Do both first, then compare only sizes and change
        # times in the transaction that records the book.
        hashed = _HashedFiles()

        def check(inspect, *, space=True):
            current = self._plan(
                plan["manga"]["id"], plan["volume"], inspect, space=space
            )
            if not hmac.compare_digest(self._confirmation(current), confirmation):
                raise AssemblyConflict(
                    "Series or files changed. Preview and confirm again"
                )
            return current

        with self.database.read_snapshot():
            reviewed = check(hashed.read)
        destination = Path(reviewed["destination"])

        def recall(file_path, root):
            # The new book is installed by now, and the import itself checks it.
            if file_path == destination:
                return reviewed["destination_file"]
            return hashed.recall(file_path, root)

        # The file and its provenance are published through the ordinary import
        # path. Its transaction commits before any source can enter the bin.
        result = self.service._publish_external_import_locked(
            plan["manga"]["id"],
            plan["book"],
            path,
            archive_info["sha256"],
            content_sha256,
            # The book is written already: do not ask for its space again.
            revalidate=lambda: check(recall, space=False),
        )
        book = self.database.get_chapter(result["chapter"]["id"])
        if (
            not book.get("downloaded")
            or book.get("provider") != "assembled"
            or book.get("assembled_from") != plan["book"]["assembled_from"]
            or book.get("local_import_sha256") != content_sha256
        ):
            raise AssemblyConflict(
                "The imported book has no committed assembly proof; chapters were kept"
            )
        root = self.service._series_root(plan["manga"])
        installed = self.service._recorded_library_path(str(book["library_path"]), root)
        if _file_snapshot(installed, root)["sha256"] != book["library_sha256"]:
            raise AssemblyConflict("The imported book changed; chapter files were kept")
        exact = chapters_by_volume(self.database.chapter_map(plan["manga"]["id"]))
        if sorted(exact.get(plan["volume"], ()), key=Decimal) != plan["required"]:
            raise AssemblyConflict("Book boundaries changed; chapter files were kept")
        for item in plan["selected"]:
            release = self.database.get_chapter(item["release"]["id"])
            if (
                any(
                    release.get(key) != item["release"].get(key)
                    for key in ("chapter", "language", "library_path", "downloaded")
                )
                or _file_snapshot(Path(item["file"]["path"]), root) != item["file"]
            ):
                raise AssemblyConflict("A chapter changed; source files were kept")
        page_ranges = {}
        offset = 0
        for item in plan["selected"]:
            pages = item["file"]["pages"]
            page_ranges[str(item["release"]["id"])] = (offset, pages)
            offset += pages
        retirement = self.service._delete_duplicate_chapter_files_locked(
            plan["manga"]["id"],
            only=set(plan["book"]["assembled_from"]["chapter_ids"]),
            recycle=True,
            volume=plan["volume"],
            assembled_bookmark_target=(str(book["id"]), page_ranges),
            expected_file_sha256={
                item["file"]["path"]: item["file"]["sha256"]
                for item in plan["selected"]
            },
        )
        return result, retirement

    async def assemble(
        self,
        manga_id: str,
        volume: str,
        confirmation_snapshot: str | None,
        *,
        prepared_upload_id: str | None = None,
    ) -> dict[str, Any]:
        async with self.service._mutation_lock:
            self.service.assert_mutations_allowed()

            def prepare():
                with self.database.read_snapshot():
                    plan = self._plan(manga_id, volume)
                if confirmation_snapshot is None or not hmac.compare_digest(
                    self._confirmation(plan), confirmation_snapshot
                ):
                    raise AssemblyConflict(
                        "Series or files changed. Preview and confirm again"
                    )
                return plan

            plan = await asyncio.to_thread(prepare)
            self.service.settings.staging_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(
                dir=self.service.settings.staging_dir, prefix="assemble-"
            ) as temporary:
                if prepared_upload_id is None:
                    packaged = await self._finish_thread(
                        self._package, plan, Path(temporary)
                    )
                else:
                    packaged = await self._finish_thread(
                        self._accept_prepared, plan, prepared_upload_id, Path(temporary)
                    )
                result, retirement = await self._finish_thread(
                    self._publish_and_retire, plan, packaged, confirmation_snapshot
                )
        result.pop("_already_imported", None)
        has_paths = retirement.pop("_has_paths", False)
        retirement["komga_scan"] = await self.service._request_komga_reconciliation(
            has_paths
            and not retirement.get("cleanup_errors")
            and not retirement.get("quarantine_files_remaining")
        )
        reader = await self.service._sync_imported_path_with_komga(Path(result["path"]))
        await self.service.notifier.chapter_imported(plan["manga"], result["chapter"])
        return {
            **self._response(plan),
            **result,
            "retirement": retirement,
            "reader": reader,
        }

    @staticmethod
    async def _finish_thread(function, *args):
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        cancelled = False
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                # Repeated cancellation must not release the mutation lock or
                # remove staging while the filesystem thread is still active.
                cancelled = True
        result = task.result()
        if cancelled:
            raise asyncio.CancelledError
        return result


def register_assemble_routes(
    app: FastAPI, database: Database, service: TankarrService
) -> BookAssembler:
    assembler = BookAssembler(database, service)

    @app.post("/api/manga/{manga_id}/volumes/{volume}/assemble")
    async def assemble_book(
        manga_id: str,
        volume: str,
        dry_run: bool = False,
        worker_manifest: bool = False,
        prepared_upload_id: str | None = Query(default=None, pattern="^[a-f0-9]{32}$"),
        confirmation_snapshot: str | None = Query(
            default=None, min_length=64, max_length=64, pattern="^[0-9a-f]{64}$"
        ),
    ):
        try:
            if dry_run:
                return await asyncio.to_thread(
                    assembler.preview, manga_id, volume, worker_manifest=worker_manifest
                )
            return await assembler.assemble(
                manga_id,
                volume,
                confirmation_snapshot,
                prepared_upload_id=prepared_upload_id,
            )
        except KeyError as exc:
            raise HTTPException(404, "Series not found") from exc
        except AssemblyConflict as exc:
            raise HTTPException(409, exc.detail) from exc
        except ExternalImportConflict as exc:
            raise HTTPException(
                409, {"message": str(exc), "missing_chapters": []}
            ) from exc
        except (RecoveryBlocked, LibraryUnavailable) as exc:
            raise HTTPException(503, str(exc)) from exc
        except (
            UnsafeLibraryPath,
            ImportLimitError,
            OSError,
            zipfile.BadZipFile,
            # A missing book cover, as the whole-series route reports it.
            ValueError,
        ) as exc:
            raise HTTPException(
                409, {"message": str(exc), "missing_chapters": []}
            ) from exc

    return assembler
