"""Conservatively fix reversed book scans when a trusted cover is available."""

from __future__ import annotations

from pathlib import Path
from statistics import StatisticsError, correlation

from PIL import Image, ImageChops, ImageStat, UnidentifiedImageError

# Tonal spread (0-255) below which a picture is a plain surface.
PLAIN_SPREAD = 6
# How closely the last page's picture must follow the cover's, and by how much
# more than the first page's.
COVER_LIKENESS = 0.7
LIKENESS_MARGIN = 0.3


def _sample(path: Path) -> Image.Image:
    with Image.open(path) as opened:
        opened.draft("RGB", (40, 60))
        return opened.convert("RGB").resize((40, 60))


def _cover_distance(reference: Image.Image, candidate: Image.Image) -> float:
    difference = ImageChops.difference(reference, candidate)
    return sum(ImageStat.Stat(difference).mean) / 3


def _likeness(reference: Image.Image, candidate: Image.Image) -> float:
    """Correlate the two pictures, whatever their brightness; 0 for a plain page."""

    # A small grid tolerates the different crop of a scan and a catalogue cover.
    left, right = (
        image.convert("L").resize((20, 30)) for image in (reference, candidate)
    )
    if min(ImageStat.Stat(image).stddev[0] for image in (left, right)) < PLAIN_SPREAD:
        return 0.0
    try:
        return correlation(left.tobytes(), right.tobytes())
    except StatisticsError:
        return 0.0


def _shows_cover(reference: Image.Image, first: Image.Image, last: Image.Image) -> bool:
    spread = max(ImageStat.Stat(reference).stddev)
    if spread < PLAIN_SPREAD:
        # A plain cover has only its colour to go by, and blank white, grey and
        # black pages are in every book.
        colour = ImageStat.Stat(reference).mean
        return max(colour) - min(colour) > 60 and _cover_distance(reference, last) < 10
    likeness = _likeness(reference, last)
    return (
        likeness >= COVER_LIKENESS
        and likeness - _likeness(reference, first) >= LIKENESS_MARGIN
    )


def restore_cover_first(pages: list[Path], cover: Path) -> bool:
    """Reverse a volume only when its final page clearly matches its cover.

    The filename sequence alone cannot distinguish a reversed scan from a
    deliberate back cover. Without strong visual evidence, leave it untouched.
    """

    if len(pages) < 20 or not cover.is_file() or cover.is_symlink():
        return False
    try:
        reference = _sample(cover)
        first_page, last_page = _sample(pages[0]), _sample(pages[-1])
    except (OSError, ValueError, UnidentifiedImageError, Image.DecompressionBombError):
        return False
    first = _cover_distance(reference, first_page)
    last = _cover_distance(reference, last_page)
    if last > 75 or first - last < 25:
        return False
    # Similar brightness is not enough: a blank last page is close to any pale
    # cover. The last page must show the cover's picture.
    if not _shows_cover(reference, first_page, last_page):
        return False

    destination = pages[0].parent / ".cover-first"
    destination.mkdir(exist_ok=False)
    reordered: list[Path] = []
    for number, page in enumerate(reversed(pages), start=1):
        target = destination / f"{number:04d}{page.suffix.lower()}"
        page.rename(target)
        reordered.append(target)
    pages[:] = reordered
    return True
