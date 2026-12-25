"""Smaller copies of large pages for the built-in reader, in a bounded cache.

The book itself is only ever read. A page is scaled and stored as WebP the
first time it is shown; whenever that is not possible, or not worth it, the
reader gets the original page.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
from contextlib import suppress
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageOps

from tankarr.import_limits import (
    MAX_PAGE_PIXELS,
    ImportLimitError,
    ImportLimits,
    run_decoder,
)

if TYPE_CHECKING:
    from tankarr.config import Settings

logger = logging.getLogger(__name__)

RENDER_VERSION = 1
CACHE_BYTES = 512 * 1024 * 1024
# A page within the width limit is only stored again as WebP above this size.
SMALL_PAGE_BYTES = 1024 * 1024
RENDER_SECONDS = 20
# With more pages waiting than this, the reader gets originals at once.
MAX_WAITING = 8
MAX_REMEMBERED_FAILURES = 10_000
WEBP_MAX_SIDE = 16383
_MODES = {"1", "L", "LA", "P", "RGB", "RGBA"}


def target_size(size: tuple[int, int], max_width: int) -> tuple[int, int]:
    """The size to show, never larger than the page. A spread holds two pages."""
    width, height = size
    allowed = max_width * 2 if width > height else max_width
    if width <= allowed:
        return size
    return allowed, max(1, round(height * allowed / width))


def _shown_sideways(image: Image.Image) -> bool:
    # Asking a PNG without this entry for its EXIF data would decode the page.
    return "exif" in image.info and image.getexif().get(0x0112, 1) >= 5


def worth_converting(content: bytes, max_width: int) -> bool:
    """Decide from the image header alone; no pixel is decoded here."""
    try:
        with Image.open(BytesIO(content)) as image:
            size = image.size
            if _shown_sideways(image):
                size = (size[1], size[0])
            shown = target_size(size, max_width)
            return (
                size[0] * size[1] <= MAX_PAGE_PIXELS
                and image.mode in _MODES
                and not getattr(image, "is_animated", False)
                and max(shown) <= WEBP_MAX_SIDE
                and (shown != size or len(content) > SMALL_PAGE_BYTES)
            )
    except Exception:  # noqa: BLE001
        # Pillow reports damaged headers with many exception types.
        return False


def _is_webp(content: bytes) -> bool:
    """Reject a copy that a crash left empty or cut short."""
    return (
        content[:4] == b"RIFF"
        and content[8:12] == b"WEBP"
        and int.from_bytes(content[4:8], "little") + 8 == len(content)
    )


class ReaderPageCache:
    suffix = ".webp"
    valid = staticmethod(_is_webp)
    worth = staticmethod(worth_converting)
    only_smaller = True

    def __init__(self, root: Path, settings: Settings, *, max_bytes: int = CACHE_BYTES):
        self.root = root
        self.max_bytes = max_bytes
        self._settings = settings
        self._render = asyncio.Semaphore(1)
        self._waiting = 0
        self._lock = threading.Lock()
        self._size: int | None = None
        # Pages that failed or did not get smaller: not tried again until restart.
        self._originals: dict[str, None] = {}

    @property
    def max_width(self) -> int:
        """0 while the feature is off."""
        if self._settings.restored_safe_mode:
            return 0
        return self._settings.reader_page_max_width

    @staticmethod
    def key(release_id: str, page_index: int, etag: str, max_width: int) -> str | None:
        """Name one page of one file state at one width; None while off."""
        if not max_width:
            return None
        identity = [RENDER_VERSION, release_id, page_index, etag, max_width]
        return hashlib.sha256(json.dumps(identity).encode()).hexdigest()

    def find(self, key: str) -> bytes | None:
        path = self._path(key)
        try:
            if path.is_symlink():
                return None
            content = path.read_bytes()
            if not self.valid(content):
                return None
            # The least recently shown pages are removed first. Once an hour is
            # exact enough and spares the disk a write per page.
            if time.time() - path.stat().st_mtime > 3600:
                os.utime(path)
            return content
        except OSError:
            return None

    async def convert(self, key: str, content: bytes, max_width: int) -> bytes | None:
        """Return the smaller copy, or None when the original is to be shown."""
        if (
            key in self._originals
            or self._waiting >= MAX_WAITING
            or not self.worth(content, max_width)
        ):
            return None
        self._waiting += 1
        try:
            # One page at a time, so a small computer stays usable.
            async with self._render:
                return await asyncio.to_thread(self._convert, key, content, max_width)
        finally:
            self._waiting -= 1

    def _path(self, key: str) -> Path:
        return self.root / f"{key}{self.suffix}"

    def _convert(self, key: str, content: bytes, max_width: int) -> bytes | None:
        # Another request may have converted the same page while this one waited.
        if key in self._originals:
            return None
        if (ready := self.find(key)) is not None:
            return ready
        try:
            if self.root.is_symlink():
                return None
            self.root.mkdir(parents=True, exist_ok=True)
            limits = replace(
                ImportLimits.from_settings(self._settings),
                expanded_bytes=max(len(content), 1024 * 1024),
            )
            limits.check(len(content), 1, self.root)
            with tempfile.TemporaryDirectory(
                prefix=".render-", dir=self.root
            ) as directory:
                source = Path(directory) / "source"
                source.write_bytes(content)
                output = Path(directory) / "output" / f"page{self.suffix}"
                try:
                    # A child process gives its memory back and can be stopped.
                    run_decoder(
                        [
                            sys.executable,
                            "-m",
                            "tankarr.reader_page_cache",
                            str(source),
                            str(output),
                            str(max_width),
                        ],
                        output.parent,
                        limits,
                        timeout=RENDER_SECONDS,
                    )
                    result = output.read_bytes()
                except (ImportLimitError, FileNotFoundError) as exc:
                    logger.warning("Reader page kept as it is: %s", exc)
                    self._keep_original(key)
                    return None
                if not self.valid(result) or (
                    self.only_smaller and len(result) >= len(content)
                ):
                    self._keep_original(key)
                    return None
                self._store(key, output, len(result))
                return result
        except (OSError, ValueError) as exc:
            # A full or read-only disk: the original is always available.
            logger.warning("Reader page cache unavailable: %s", exc)
            return None

    def _keep_original(self, key: str) -> None:
        if len(self._originals) >= MAX_REMEMBERED_FAILURES:
            self._originals.pop(next(iter(self._originals)))
        self._originals[key] = None

    def _store(self, key: str, output: Path, size: int) -> None:
        with self._lock:
            if self._size is None:
                self._size = self._sweep(self.max_bytes, keep=output.parent.parent)
            output.replace(self._path(key))
            self._size += size
            if self._size > self.max_bytes:
                self._size = self._sweep(self.max_bytes * 9 // 10)

    def _sweep(self, limit: int, *, keep: Path | None = None) -> int:
        """Remove the least recently shown pages above the limit."""
        pages = []
        for entry in os.scandir(self.root):
            if entry.name.startswith(".render-") and keep is not None:
                # Left behind by a stop in the middle of a conversion.
                if entry.name != keep.name and entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
            elif entry.name.endswith(self.suffix):
                info = entry.stat(follow_symlinks=False)
                pages.append((info.st_mtime_ns, info.st_size, entry.path))
        total = sum(size for _shown, size, _path in pages)
        for _shown, size, path in sorted(pages):
            if total <= limit:
                break
            with suppress(OSError):
                os.unlink(path)
                total -= size
        return total


def _is_jpeg(content: bytes) -> bool:
    return content[:3] == b"\xff\xd8\xff" and content[-2:] == b"\xff\xd9"


def _can_be_jpeg(content: bytes, _max_width: int) -> bool:
    try:
        with Image.open(BytesIO(content)) as image:
            return (
                image.size[0] * image.size[1] <= MAX_PAGE_PIXELS
                and image.mode in _MODES | {"CMYK"}
                and not getattr(image, "is_animated", False)
            )
    except Exception:  # noqa: BLE001 - as in worth_converting
        return False


class JpegPageCache(ReaderPageCache):
    """JPEG copies for reader apps, which need not know WebP or AVIF."""

    suffix = ".jpg"
    valid = staticmethod(_is_jpeg)
    worth = staticmethod(_can_be_jpeg)
    only_smaller = False

    @property
    def max_width(self) -> int:
        """The widest copy; 0 while nothing may be written."""
        return 0 if self._settings.restored_safe_mode else WEBP_MAX_SIDE


def render(source: Path, destination: Path, max_width: int) -> None:
    with Image.open(source) as image:
        if image.width * image.height > MAX_PAGE_PIXELS:
            raise ValueError("The page has too many pixels")
        profile = image.info.get("icc_profile") if image.mode[:3] == "RGB" else None
        swapped = _shown_sideways(image)
        shown = target_size(image.size[::-1] if swapped else image.size, max_width)
        if image.mode in {"1", "P"}:
            # These modes cannot be scaled smoothly.
            image = image.convert("RGBA" if image.has_transparency_data else "RGB")
        # Loads a JPEG at a reduced size when that is enough.
        image.thumbnail(shown[::-1] if swapped else shown, Image.Resampling.LANCZOS)
        image = ImageOps.exif_transpose(image)
        if destination.suffix == ".jpg":
            if image.has_transparency_data:
                # A page is paper: what is transparent is white.
                page = image.convert("RGBA")
                image = Image.new("RGB", page.size, "white")
                image.paste(page, mask=page.getchannel("A"))
            image.convert("RGB").save(
                destination, format="JPEG", quality=88, icc_profile=profile
            )
            return
        if image.mode not in {"RGB", "RGBA"}:
            image = image.convert("RGBA" if image.mode == "LA" else "RGB")
        image.save(
            destination, format="WEBP", quality=82, method=3, icc_profile=profile
        )


if __name__ == "__main__":
    render(Path(sys.argv[1]), Path(sys.argv[2]), int(sys.argv[3]))
