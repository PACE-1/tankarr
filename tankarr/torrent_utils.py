"""Torrent helpers shared by Prowlarr, qBittorrent and the importer:
release numbering hints, title scoring, magnet/torrent info hashes.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
import xml.etree.ElementTree as ET
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any
from urllib.parse import parse_qsl, urlsplit

MAX_TORRENT_BYTES = 5 * 1024 * 1024
INFO_HASH_PATTERN = re.compile(r"^[0-9a-f]{40}$")
SIZE_PATTERN = re.compile(r"^([0-9]+(?:\.[0-9]+)?)\s*([KMGT]?i?B)$", re.I)
VOLUME_PATTERN = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:v|vol(?:ume)?)\.?\s*0*(\d+(?:\.\d+)?)"
    r"(?:\s*[-–]\s*(?:v|vol(?:ume)?)?\.?\s*0*(\d+(?:\.\d+)?))?"
    r"(?![a-z0-9])"
)
PACK_RANGE = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:v|vols?|volumes?|tpb|t)\.?\s*0*(\d+)\s*[-–~]\s*(?:v|vols?|volumes?|tpb|t)?\.?\s*0*(\d+)(?![a-z0-9])"
)
#: No indexer cuts an answer off below this many rows.
SHORTEST_PAGE = 10
#: The most books one pack is read as; "v01-72" is one series' whole run.
MAX_PACK_BOOKS = 300
# "c1100v2" is a second version of chapter 1100 and "ch10a" a part of chapter 10.
# The possessive quantifiers keep the number whole: a name that does not fit must
# not match with its last digit cut off. What follows a dot may belong to the next
# word instead: "Ch.10.1080p". "c2c" is how a book was scanned.
CHAPTER_PATTERN = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:ch(?:apter)?|c)\.?\s*(?!2c(?![a-z0-9]))"
    r"0*(?P<start>\d++(?:\.\d++)?)"
    r"(?:\s*[-–]\s*(?:ch(?:apter)?|c)?\.?\s*0*(?P<end>\d++(?:\.\d++)?))?"
    r"(?:v\d{1,2}|[a-f])?(?![a-z0-9])"
)
ANNUAL_ISSUE_PATTERN = re.compile(
    r"(?i)\bannual\s*(#?)\s*0*(\d+(?:\.\d+)?)(?![a-z0-9])"
)
ISSUE_PATTERN = re.compile(
    r"(?i)(?:^|[\s._\-[(])(?:#|issue\s*#?)\s*0*(\d+(?:\.\d+)?)"
    r"(?:\s*[-–]\s*#?0*(\d+(?:\.\d+)?))?"
    r"(?![a-z0-9])"
)
_YEAR_IN_NAME = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# Standard digital/scene comic naming: "Series Title 003 (2006)" or "Title 012 (2016)"
SCENE_COMIC_ISSUE_PATTERN = re.compile(
    r"(?:^|[\s._\-])0*(\d{1,3}(?:\.\d+)?)\s*(?:\((?:19|20)\d{2}\))"
)
# A repack marker, not a book: "One Piece - 1045 (v2)", "c012 (v2)", "c012v2".
# The number it revises must be a numbered release (a chapter marker, a dash,
# three or more digits before a bracket, or glued to the marker). In
# "Kaiju No. 8 v2" the 8 belongs to the title and v2 is the book.
REVISION_PATTERN = re.compile(
    r"(?i)("
    r"(?:^|[\s._\-\[(])(?:ch(?:apter)?|c|\#)\.?\s*\d+(?:\.\d+)?[\s._]*[\[(]?"
    r"|\s[-–]\s+\#?\d+(?:\.\d+)?(?:-\d+)?(?:\s*\((?:19|20)\d{2}\))?[\s._]*[\[(]?"
    r"|(?:^|\s)(?!(?:19|20)\d{2}\b)\d{4}\s+"
    r"|(?:^|\s)(?!(?:19|20)\d{2}\b)\d{3,4}(?:\.\d+)?\s*[\[(]"
    r"|(?:^|\s)\d{2,4}(?:\.\d+)?"
    r")v[2-9](?![\d.]*\d)(?![a-z])[\])]?"
)
# "(2015)", and "(2015, Panini Verlag)" for a publisher outside the English market.
TRAILING_YEAR_PATTERN = re.compile(r"\s*\((?:19|20)\d{2}(?:,[^()]*)?\)\s*$")
# What Add New puts in a title to tell two runs of one name and year apart.
_RUN_MARK = re.compile(r"\s*\((?:\d+ issues?|Comic Vine \d+)\)\s*$")


def bare_run_title(title: str) -> str:
    """The name of a comic run as releases carry it: "Spider-Gwen" for
    "Spider-Gwen (35 issues) (2015)"."""

    full = " ".join(str(title or "").split())
    name = TRAILING_YEAR_PATTERN.sub("", full) or full
    return _RUN_MARK.sub("", name) or name


def _text(element: ET.Element | None) -> str:
    return str(element.text or "").strip() if element is not None else ""


def _integer(value: object) -> int:
    try:
        return max(0, int(str(value or "0")))
    except ValueError:
        return 0


def parse_size_bytes(value: str) -> int:
    match = SIZE_PATTERN.fullmatch(value.strip())
    if match is None:
        return 0
    amount = float(match.group(1))
    unit = match.group(2).casefold()
    powers = {
        "b": 0,
        "kb": 1,
        "kib": 1,
        "mb": 2,
        "mib": 2,
        "gb": 3,
        "gib": 3,
        "tb": 4,
        "tib": 4,
    }
    base = 1024 if "i" in unit else 1000
    return int(amount * (base ** powers[unit]))


#: How far a run may be from an issue known to exist and still number one.
_NEAR_ISSUES = 100


def is_bare_year(
    number: Decimal, known: Iterable[Decimal] = (), *, rest: str = ""
) -> bool:
    """Whether a number without a marker is a year and not an issue.

    "Batman.Noel.2011.Digital" gives its year. "2000 AD 2011" is an issue: the
    run has others near it (``known``), or the ``rest`` of the name gives its
    year as well. Everything that reads an issue or a book from a name asks here.
    """

    if not 1900 <= number < 2100:
        return False
    others = list(known)
    if others:
        return all(abs(other - number) > _NEAR_ISSUES for other in others)
    return all(Decimal(year) == number for year in _YEAR_IN_NAME.findall(rest))


def _unpadded(number: str) -> str:
    """``010`` as ``10`` and ``00.5`` as ``0.5``."""

    return re.sub(r"^0+(?=\d)", "", number)


def book_range(title: str) -> tuple[int, int] | None:
    """The first and last book of a pack: "Volumes 1-23", "Vols. 01-23"."""

    span = PACK_RANGE.search(title)
    if span is None:
        return None
    first, last = int(span.group(1)), int(span.group(2))
    return (first, last) if 0 < first <= last < first + MAX_PACK_BOOKS else None


def release_number_hints(title: str) -> tuple[str | None, str | None]:
    """Return conservative volume/chapter (or comic issue/annual) hints."""

    title = REVISION_PATTERN.sub(r"\1", title)
    volume_match = VOLUME_PATTERN.search(title)
    chapter_match = CHAPTER_PATTERN.search(title)

    def value(match: re.Match[str] | None) -> str | None:
        # "Kingdom.Vol.10.2026" is volume 10 followed by a year, not 10.2026:
        # a fractional part of three or more digits is never a decimal number.
        if match is not None:
            raw = match.group(1)
            if "." in raw and len(raw.split(".", 1)[1]) >= 3:
                return _unpadded(raw.split(".", 1)[0])
        if match is None:
            return None
        start = _unpadded(match.group(1))
        end = match.group(2) if match.lastindex and match.lastindex >= 2 else None
        if end is None:
            return start
        normalized_end = _unpadded(end)
        return f"{start}-{normalized_end}"

    volume_hint = value(volume_match)
    if "-" not in (volume_hint or "") and (books := book_range(title)):
        # The job has to say which books it brings, or they are grabbed again.
        volume_hint = f"{books[0]}-{books[1]}"
    chapter_hint = value(chapter_match)
    if chapter_hint is None:
        annual_match = ANNUAL_ISSUE_PATTERN.search(title)
        if annual_match is not None and (
            annual_match.group(1)
            or not is_bare_year(
                Decimal(annual_match.group(2)), rest=title[annual_match.end() :]
            )
        ):
            num = _unpadded(annual_match.group(2))
            chapter_hint = f"Annual {num}"
        else:
            issue_match = ISSUE_PATTERN.search(title)
            if issue_match is not None:
                chapter_hint = value(issue_match)
            elif volume_hint is None:
                scene_match = SCENE_COMIC_ISSUE_PATTERN.search(title)
                if scene_match is not None:
                    chapter_hint = _unpadded(scene_match.group(1))
    return volume_hint, chapter_hint


def _format_padded_issue(number: str) -> str:
    raw = str(number or "").strip().lstrip("#").strip()
    if raw.isdigit():
        return f"{int(raw):03d}"
    return raw


def _two_digit_issue(number: str) -> str | None:
    """ "05" for issue 5: how the issues of a mini-series are often numbered.

    From issue 10 on the bare number of "#12" is that same word already.
    """

    return f"{int(number):02d}" if number.isdigit() and int(number) < 10 else None


def spelled_out(name: str) -> str:
    """A name with the multiplication sign as the letter people type for it.

    The catalogue writes "SPY×FAMILY" and releases write "Spy x Family".
    """

    return " ".join(str(name or "").replace("×", " x ").split())


_APOSTROPHE_IN_WORD = re.compile(r"(?<=\w)['’ʼ`´](?=\w)")


def identity_text(name: str) -> str:
    """A name as two spellings of one title compare: "Übel Blatt" and
    "Ubel Blatt", "JoJo's" and "JoJos", "Spice & Wolf" and "Spice and Wolf",
    "SPY×FAMILY" and "Spy x Family". For comparing names, not for queries."""

    text = unicodedata.normalize("NFKD", spelled_out(name))
    text = "".join(
        character for character in text if not unicodedata.combining(character)
    )
    text = _APOSTROPHE_IN_WORD.sub("", text)
    return " ".join(text.replace("&", " and ").split())


def book_queries(title: str, volume: int) -> list[str]:
    """One book by number, when the series queries buried it: "Mars" on a
    usenet indexer is seventy-five rows of Mars Attacks and Warlord of Mars
    before "MARS.Vol.14.2019.digital" ever shows; "Mars v14" is that row."""

    base = " ".join(str(title or "").split()).strip()
    number = int(volume)
    return [f"{base} v{number:02d}", f"{base} Vol {number}", f"{base} volume {number}"]


# Punctuation that releases leave out: "Ms Marvel", "Age of Ultron vs Marvel
# Zombies", "Dark Nights - Metal". Some indexers look for it literally.
_QUERY_PUNCTUATION = re.compile(r"(?<=\w)[:;,!?]+(?=\s|$)|(?<=\w\w)\.(?=\s|$)")
# A sign that stands alone is a word no release may have: "The Wicked + The
# Divine" is also "The Wicked & The Divine" and "The_Wicked___The_Divine".
_LONE_SIGN = re.compile(r"(?<!\S)[^\w\s]+(?!\S)")


def comic_search_title(title: str) -> str:
    """The words to ask an indexer for: "Immortal Hulk" for "The Immortal Hulk
    (2018)". Releases drop the article, and a search has to match every word."""

    base = _QUERY_PUNCTUATION.sub("", spelled_out(bare_run_title(title)))
    base = " ".join(_LONE_SIGN.sub(" ", base).split()) or base
    # "Batman: Noël" is released as "Batman Noel".
    base = "".join(
        character
        for character in unicodedata.normalize("NFKD", base)
        if not unicodedata.combining(character)
    )
    first, _, rest = base.partition(" ")
    # What is left of "The Flash" would find every flash there is.
    return rest if first.casefold() == "the" and " " in rest else base


def build_slot_search_queries(
    title: str,
    *,
    chapter: str | None = None,
    volume: str | None = None,
    is_comic: bool = False,
    aliases: Iterable[str] = (),
    collected: bool = False,
    years: Iterable[int] = (),
) -> tuple[str, list[str]]:
    """Return ``(primary_query, fallback_queries)`` for interactive slot search.

    ``aliases`` are other names of the work that releases may carry, and a
    ``collected`` comic run is numbered by book. ``years`` are those a release
    of this comic issue may name, the likeliest first.
    """

    clean_title = spelled_out(title)
    if not is_comic and chapter is None and str(volume or "").isdigit():
        # Most releases say "v01". The bare title finds what is numbered in
        # another way, so it comes before the rarer wordings.
        first, *rarer = book_queries(clean_title, int(str(volume)))
        queries = [first, clean_title, *rarer]
        for alias in map(spelled_out, aliases):
            queries += [book_queries(alias, int(str(volume)))[0], alias]
        unique: dict[str, str] = {}
        for query in queries:
            unique.setdefault(query.casefold(), query)
        primary, *fallbacks = unique.values()
        return primary, fallbacks
    if not is_comic:
        primary = " ".join(
            item
            for item in (
                clean_title,
                f"chapter {chapter}" if chapter else None,
                f"volume {volume}" if volume and chapter is None else None,
            )
            if item
        )
        fallbacks = [f"{clean_title} volume {volume}"] if chapter and volume else []
        return primary, fallbacks

    names = [comic_search_title(name) for name in (title, *aliases)]
    if names[0].casefold().startswith("the "):
        names.insert(1, names[0][4:])
    first, *others = (
        _collected_queries(name, str(chapter))
        if collected and chapter
        else _comic_queries(name, chapter, volume)
        for name in names
    )
    # An indexer answers with its newest hundred rows, and "Batman 001" has
    # thousands: the year brings the issue of the right run among them.
    dates = list(years) if chapter else []
    ordered = [first[0], *(f"{first[0]} {year}" for year in dates)]
    # Every name in its usual wording, then the rarer ones of the title itself.
    for queries in others:
        ordered += [queries[0], *(f"{queries[0]} {year}" for year in dates[:1])]
    ordered += first[1:]
    if chapter and " and " in names[0].casefold():
        # Releases write "&" as often, and an indexer looks for every word.
        ordered.append(re.sub(r"(?i) and ", " ", first[0]))
    if chapter:
        # A graphic novel has no number in its name.
        annual = re.match(r"(?i)\s*annual\b", str(chapter))
        ordered.append(f"{names[0]} Annual" if annual else names[0])
    primary, *fallbacks = {query.casefold(): query for query in ordered}.values()
    return primary, fallbacks


def is_complete(answer: Mapping[str, Any]) -> bool:
    """Whether a search answer holds everything there is for its query.

    The indexers' page sizes tell (``complete``). A source that does not know
    them is only trusted with fewer rows than any page has.
    """

    if answer.get("errors"):
        return False
    if answer.get("complete") is not None:
        return bool(answer["complete"])
    received = answer.get("received")
    return received is not None and int(received) < SHORTEST_PAGE


def already_answered(query: str, complete: Iterable[str]) -> bool:
    """Whether an earlier answer holds all that this query can find.

    ``complete`` are the queries that got a complete answer. Indexers look for
    every word, so "Saga 012 2013" finds nothing new after such a "Saga 012".
    """

    words = set(query.casefold().split())
    return any(set(earlier.casefold().split()) <= words for earlier in complete)


def _collected_queries(name: str, number: str) -> list[str]:
    padded = _two_digit_issue(number) or number
    return [f"{name} v{padded}", f"{name} Vol {number}", f"{name} TPB"]


def _comic_queries(name: str, chapter: str | None, volume: str | None) -> list[str]:
    """One comic slot in the wordings of releases, the usual one first."""

    if chapter:
        annual = re.match(r"(?i)^annual\s*#?\s*(.+)$", str(chapter).strip())
        if annual:
            name, chapter = f"{name} Annual", annual.group(1)
        number = str(chapter).strip().lstrip("#")
        number = number.lstrip("0") or ("1" if annual else "0")
        padded = _format_padded_issue(number)
        queries = [f"{name} {padded}"]
        if short := _two_digit_issue(number):
            queries.append(f"{name} {short}")
        if padded != number or not annual:
            queries.append(f"{name} #{number}")
        if volume and not annual:
            queries.append(f"{name} Vol. {volume}")
        return queries
    if volume:
        return [f"{name} Vol. {volume}", f"{name} TPB {volume}"]
    return [name]


def _normalized_words(value: str) -> set[str]:
    normalized = identity_text(value).casefold()
    words: set[str] = set()
    for token in re.findall(r"[a-z0-9]+", normalized):
        if token.isdigit():
            words.add(token.lstrip("0") or "0")
        elif len(token) > 1 and token not in {
            "the",
            "and",
            "vol",
            "volume",
            "chapter",
            "issue",
        }:
            words.add(token)
    return words


def release_match_score(query: str, title: str) -> int:
    wanted = _normalized_words(query)
    if not wanted:
        return 0
    found = _normalized_words(title)
    return round(100 * len(wanted & found) / len(wanted))


def cap_per_protocol(
    releases: list[dict[str, object]], limit: int
) -> list[dict[str, object]]:
    """Keep the first ``limit`` releases of each protocol, in order.

    Usenet has no seeders, so one shared cut after a seeder sort drops every
    NZB before anything has compared it with the torrents.
    """

    kept: list[dict[str, object]] = []
    counts: dict[str, int] = {}
    for release in releases:
        protocol = str(release.get("protocol") or "torrent")
        counts[protocol] = counts.get(protocol, 0) + 1
        if counts[protocol] <= limit:
            kept.append(release)
    return kept


def magnet_info_hash(value: str) -> str:
    """Return the canonical v1 hash from a bounded magnet URI."""

    raw = str(value or "").strip()
    if not raw or len(raw) > 65_535:
        raise ValueError("Invalid magnet URI")
    parsed = urlsplit(raw)
    if parsed.scheme.casefold() != "magnet" or parsed.netloc or parsed.fragment:
        raise ValueError("Invalid magnet URI")
    hashes = {
        item.removeprefix("urn:btih:").casefold()
        for key, item in parse_qsl(parsed.query, keep_blank_values=True)
        if key.casefold() == "xt" and item.casefold().startswith("urn:btih:")
    }
    if len(hashes) != 1:
        raise ValueError("Magnet URI must contain one BitTorrent v1 hash")
    info_hash = hashes.pop()
    if INFO_HASH_PATTERN.fullmatch(info_hash) is None:
        raise ValueError("Magnet URI has an unsupported info hash")
    return info_hash


class _BencodeScanner:
    def __init__(self, payload: bytes):
        self.payload = payload
        self.items = 0

    def skip(self, index: int, depth: int = 0) -> int:
        if depth > 64 or index >= len(self.payload):
            raise ValueError("Invalid bencoded torrent")
        self.items += 1
        if self.items > 1_000_000:
            raise ValueError("Torrent metadata is too complex")
        marker = self.payload[index : index + 1]
        if marker == b"i":
            end = self.payload.find(b"e", index + 1)
            if end < 0 or not re.fullmatch(
                b"-?(?:0|[1-9][0-9]*)", self.payload[index + 1 : end]
            ):
                raise ValueError("Invalid bencoded integer")
            return end + 1
        if marker in {b"l", b"d"}:
            cursor = index + 1
            while (
                cursor < len(self.payload) and self.payload[cursor : cursor + 1] != b"e"
            ):
                cursor = self.skip(cursor, depth + 1)
            if cursor >= len(self.payload):
                raise ValueError("Unterminated bencoded collection")
            return cursor + 1
        if marker.isdigit():
            colon = self.payload.find(b":", index)
            if colon < 0 or not self.payload[index:colon].isdigit():
                raise ValueError("Invalid bencoded byte string")
            size = int(self.payload[index:colon])
            end = colon + 1 + size
            if end > len(self.payload):
                raise ValueError("Truncated bencoded byte string")
            return end
        raise ValueError("Invalid bencoded marker")

    def bytes_value(self, index: int) -> tuple[bytes, int]:
        colon = self.payload.find(b":", index)
        if colon < 0 or not self.payload[index:colon].isdigit():
            raise ValueError("Invalid bencoded dictionary key")
        size = int(self.payload[index:colon])
        start = colon + 1
        end = start + size
        if end > len(self.payload):
            raise ValueError("Truncated bencoded dictionary key")
        return self.payload[start:end], end


def torrent_info_hash(payload: bytes) -> str:
    """Compute the BitTorrent v1 info hash from the exact encoded info value."""

    if not payload or len(payload) > MAX_TORRENT_BYTES or payload[:1] != b"d":
        raise ValueError("Invalid torrent payload")
    scanner = _BencodeScanner(payload)
    cursor = 1
    info_slice: tuple[int, int] | None = None
    while cursor < len(payload) and payload[cursor : cursor + 1] != b"e":
        key, cursor = scanner.bytes_value(cursor)
        value_start = cursor
        cursor = scanner.skip(cursor, 1)
        if key == b"info":
            if info_slice is not None:
                raise ValueError("Torrent contains more than one info dictionary")
            info_slice = (value_start, cursor)
    if cursor != len(payload) - 1 or info_slice is None:
        raise ValueError("Torrent has no canonical top-level info dictionary")
    start, end = info_slice
    return hashlib.sha1(payload[start:end], usedforsecurity=False).hexdigest()
