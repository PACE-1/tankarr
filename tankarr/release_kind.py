"""Is this release a chapter, a whole book, or a pack of books?

Sources rarely say. MangaFire lists the one-volume graphic novel *Grass*
as "Ch. 1 - volume 1" with 454 pages; Usenet names a Kodansha book
"BECK v03 (2019) (Kodansha Comics USA) (Digital)"; a torrent bundles
"The Legend of Kamui v01-02 (2025) (c2c)". The classifier reads, in this
order of strength: page count, name markers (volume/chapter/range,
cover-to-cover), and size bands. Language tags reject non-English items.
Every verdict carries its evidence so the UI can show why.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime

from tankarr.torrent_utils import (
    book_range,
    identity_text,
    release_number_hints,
)

BOOK_MIN_PAGES = 120
CHAPTER_MAX_PAGES = 90
BOOK_MIN_BYTES = 40 * 1024 * 1024
CHAPTER_MAX_BYTES = 60 * 1024 * 1024
# Issues or chapters numbered without a volume marker: "Series 001-040",
# "Series #1-72", "Series (01 - 75)". Years ("1990-2001") are not ranges.
ISSUE_RANGE = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:\#|issues?[\s._]*\#?|c|ch(?:apters?)?\.?)?\s*"
    r"(?!(?:19|20)\d{2}\b)0*(\d{1,4})\s*[-–~]\s*\#?0*(\d{1,4})(?![\d.]*\d)(?![a-z])"
)
LIGHT_NOVEL = re.compile(r"(?i)\blight[\s._-]*novels?\b|[\[(]\s*LN\s*[\])]")
COVER_TO_COVER = re.compile(r"(?i)\(c2c\)|\bc2c\b|cover.to.cover")
VOLUME_WORD = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:v|vol(?:ume)?|tome|t)\.?\s*0*(\d+)(?![a-z0-9])"
)
FRENCH_TOME = re.compile(r"(?i)\bT0*(\d+)\b")
# A different binding of the same work. The shelf is counted in the
# catalogue's tankobon; an omnibus, deluxe or perfect edition numbers its
# books differently ("Deluxe Edition v05" of Yokohama Kaidashi Kikou is
# tankobon 13-14) and grabbing it beside single volumes filed the same
# story twice under two numberings.
OTHER_EDITION = re.compile(
    r"(?i)\b(?:deluxe|omnibus|collector'?s?|perfect|master|big|ultimate|definitive"
    r"|absolute|artist'?s?|gallery)[\s._-]+edition\b"
    r"|\bomnibus\b|\bdeluxe\b|\bviz[\s._-]?big\b|\blibrary[\s._-]+edition\b"
    r"|\b(?:kanzenban|bunkoban|aizoban)\b|\b\d+\s*-?\s*in\s*-?\s*1\b"
)
# "Infinity 001 (2013) (Variant) (Cover ONLY)"; "(2 covers)" is a whole issue.
COVERS_ONLY = re.compile(r"(?i)\bcovers?[\s._-]+only\b")
NON_ENGLISH = re.compile(
    r"(?i)\b(french|français|german|deutsch|spanish|español|italian|italiano|portugu[eê]s|polish|russian|japanese|korean|chinese|vostfr|multi)\b|\[(fr|de|es|it|pt|ru|ja|jp|ko|zh)\]|\bT0*\d+\b.*\b(FRENCH|TONER)\b"
    # A Japanese volume marker ("第01-14巻", "全14巻") names a raw tankobon
    # pack, whatever English the uploader appended in brackets: Yokohama
    # Kaidashi Kikou's "第01-14巻 [... vol 01-14]" was grabbed twice for an
    # English shelf and refused twice at import.
    r"|第\s*\d+(?:\s*[-~]\s*\d+)?\s*巻|全\s*\d+\s*巻|\[raws?\]"
)


@dataclass(frozen=True)
class ReleaseKind:
    # "chapter" | "volume" | "pack" | "issues" | "unknown" | "rejected"
    # ("issues" is a pack of numbered issues or chapters, not of books)
    kind: str
    volume: str | None = None
    volumes: tuple[int, ...] = ()
    chapter: str | None = None
    evidence: tuple[str, ...] = field(default_factory=tuple)


# Publisher names that open a release name: "VIZ.Media-Kingdom.Vol.10",
# "BOOM.Studios-Series.Vol.03". Only a prefix joined to the rest by a dash.
_PUBLISHER_PREFIX = re.compile(
    r"(?i)^\s*(?:[\[(][^\])]*[\])]\s*)*"
    r"(?:(?:[a-z0-9&']+[\s._]){0,3}?(?:studios|comics|press|media|publishing|books|entertainment)"
    r"|kodansha(?:[\s._]usa)?|yen[\s._]press|seven[\s._]seas|dark[\s._]horse|idw|vertical|tokyopop)"
    r"[\s._]*-[\s._]*"
)


def without_publisher_prefix(name: str) -> str:
    """The release name without a leading publisher ("BOOM.Studios-")."""

    stripped = _PUBLISHER_PREFIX.sub("", name, count=1)
    return stripped if stripped.strip() else name


def without_title(name: str, work_title: str | None) -> str:
    """The release name with the work's own title taken out, so that words of
    the title ("The Japanese Garden") are not read as tags."""

    words = re.findall(r"[a-z0-9]+", identity_text(work_title or "").casefold())
    if not words:
        return name
    pattern = (
        r"(?<![a-z0-9])" + r"[^a-z0-9]+".join(map(re.escape, words)) + r"(?![a-z0-9])"
    )
    return re.sub(pattern, " ", identity_text(name), flags=re.IGNORECASE)


def classify_release(
    *,
    title: str,
    pages: int | None = None,
    size_bytes: int | None = None,
    language: str = "en",
    work_title: str | None = None,
) -> ReleaseKind:
    name = " ".join(str(title or "").split())
    evidence: list[str] = []
    tags = without_title(name, work_title)
    if language.casefold() == "en" and NON_ENGLISH.search(tags):
        return ReleaseKind("rejected", evidence=("non-English tag in the name",))
    if OTHER_EDITION.search(tags):
        return ReleaseKind("rejected", evidence=("another edition of the work",))
    if LIGHT_NOVEL.search(tags):
        return ReleaseKind("rejected", evidence=("a light novel, not the comic",))
    if COVERS_ONLY.search(tags):
        return ReleaseKind("rejected", evidence=("only the cover, not the pages",))
    if books := book_range(name):
        first, last = books
        return ReleaseKind(
            "pack",
            volumes=tuple(range(first, last + 1)),
            evidence=(f"volume range {first}-{last}",),
        )
    span = ISSUE_RANGE.search(tags)
    if span:
        first, last = int(span.group(1)), int(span.group(2))
        if 0 <= first < last:
            return ReleaseKind(
                "issues",
                chapter=f"{first}-{last}",
                evidence=(f"issue or chapter range {first}-{last}",),
            )
    volume_hint, chapter_hint = release_number_hints(name)
    if pages is not None and pages > 0:
        if pages >= BOOK_MIN_PAGES:
            evidence.append(f"{pages} pages")
            return ReleaseKind(
                "volume",
                volume=volume_hint
                or (chapter_hint if _looks_like_book_number(chapter_hint) else None),
                evidence=tuple(evidence),
            )
        if pages <= CHAPTER_MAX_PAGES and not volume_hint:
            evidence.append(f"{pages} pages")
            return ReleaseKind(
                "chapter", chapter=chapter_hint, evidence=tuple(evidence)
            )
    if volume_hint and not chapter_hint:
        evidence.append("volume marker")
        if COVER_TO_COVER.search(name):
            evidence.append("cover-to-cover scan")
        return ReleaseKind("volume", volume=volume_hint, evidence=tuple(evidence))
    if chapter_hint and not volume_hint:
        if size_bytes and size_bytes >= BOOK_MIN_BYTES * 4:
            return ReleaseKind(
                "unknown",
                chapter=chapter_hint,
                evidence=("chapter marker but book-sized",),
            )
        return ReleaseKind(
            "chapter", chapter=chapter_hint, evidence=("chapter marker",)
        )
    if volume_hint and chapter_hint:
        return ReleaseKind(
            "chapter",
            volume=volume_hint,
            chapter=chapter_hint,
            evidence=("chapter inside a volume label",),
        )
    if size_bytes:
        if size_bytes >= BOOK_MIN_BYTES:
            return ReleaseKind(
                "volume",
                evidence=(f"{size_bytes // (1024 * 1024)} MB without a number",),
            )
        if size_bytes <= CHAPTER_MAX_BYTES:
            return ReleaseKind(
                "chapter",
                evidence=(f"{size_bytes // (1024 * 1024)} MB without a number",),
            )
    return ReleaseKind("unknown", evidence=("no number, no pages, no size",))


ALLOWED_AFTER_TITLE = re.compile(
    r"^(?:(?:v|vol|vols|volume|volumes|tome|t|tpb|ch|chapter|c)\d*|digital|complete|omnibus|deluxe|edition|master|color|colored|colour|coloured|hybrid|manga|comic|comics|ebook|\d+|20\d\d|19\d\d)$"
)


def title_tokens(value: str) -> list[str]:
    """A name as the words a title is compared by."""

    return [
        token
        for token in re.split(r"[^a-z0-9]+", identity_text(value).casefold())
        if token
    ]


_BOOK_MARKER = re.compile(r"^(?:v|vols?|volumes?|tome|t|tpb)(\d*)$")


def _number_extends_title(following: list[str]) -> bool:
    """Whether a number between the title and the volume marker belongs to
    another title: "Spider-Man 2099 v01" is not Spider-Man. A year may stand
    there: "Akira 2000 v03"."""

    numbers = 0
    while numbers < len(following) and following[numbers].isdecimal():
        numbers += 1
    marker = _BOOK_MARKER.match(following[numbers]) if following[numbers:] else None
    if marker is None or not (
        marker[1] or "".join(following[numbers + 1 : numbers + 2]).isdecimal()
    ):
        return False
    latest = datetime.now(UTC).year + 1
    return any(
        len(number) != 4 or not 1900 <= int(number) <= latest
        for number in following[:numbers]
    )


def title_matches_release(
    title: str,
    release_name: str,
    creators: tuple[str, ...] | list[str] = (),
    *,
    book: bool = False,
) -> bool:
    """The work's title must appear as a contiguous phrase, followed only by
    a number, a volume/chapter marker, a year, an edition word, a bracket,
    or the work's own creator ("Black Magic by Masamune Shirow").
    "Kingdom Vol.10" and "VIZ.Media-Kingdom.Vol.10" pass; "Momose Akira no
    Hatsukoi" (for *Akira*) and "Monster War v01" (for *Monster*) do not.
    A leading "The" in the catalogue title is optional: releases drop it.
    For a ``book``, a number before the volume marker must be a year."""

    creator_tokens = {
        token
        for name in creators
        for token in title_tokens(str(name))
        if len(token) >= 3
    }
    forms = [title_tokens(title)]
    if forms[0][:1] == ["the"] and len(forms[0]) > 1:
        forms.append(forms[0][1:])
    found = title_tokens(release_name)
    for wanted in forms:
        if not wanted or len(found) < len(wanted):
            continue
        for start in range(len(found) - len(wanted) + 1):
            if found[start : start + len(wanted)] != wanted:
                continue
            if book and _number_extends_title(found[start + len(wanted) :]):
                continue
            after = (
                found[start + len(wanted)] if start + len(wanted) < len(found) else None
            )
            if (
                after is None
                or ALLOWED_AFTER_TITLE.match(after)
                or after == "by"
                or after in creator_tokens
            ):
                return True
    return False


def _looks_like_book_number(value: str | None) -> bool:
    try:
        return (
            value is not None
            and float(value) == int(float(value))
            and 0 < int(float(value)) <= 300
        )
    except ValueError:
        return False


__all__ = [
    "BOOK_MIN_PAGES",
    "without_publisher_prefix",
    "without_title",
    "ReleaseKind",
    "classify_release",
    "title_matches_release",
    "title_tokens",
]
