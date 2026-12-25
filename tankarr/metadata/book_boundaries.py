"""Automatic tankobon volume-to-chapter boundary discovery.

Pulls verified volume-to-chapter boundary tables during series metadata
refresh from two structured sources:

1. English Wikipedia ``{{Graphic novel list}}`` tables (primary), which cite
   official publisher ISBNs and exact chapter spans per tankobon volume
   (including transcluded sublists for long-running series such as Bleach or
   One Piece).
2. MangaDex ``/manga/{id}/aggregate`` (fallback), matched strictly by verified
   cross-catalogue IDs (never unverified title guesses).

Every candidate map must pass strict monotonicity, non-overlap, density, and
completed-edition cardinality checks before being persisted. A map that skips
chapters, or that contradicts the publisher or the catalogue's chapter total,
is kept as a hint (``exact=False``). Operator-saved boundaries and explicit book
readings always take priority over automatic boundaries.

Identity is strict: a page, sub-page or section belongs to a work only when its
name equals one of the work's titles after normalisation. "Tokyo Ghoul" is not
"Tokyo Ghoul:re", although one name contains the other.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import unicodedata
from collections.abc import Awaitable, Iterable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx

from tankarr import USER_AGENT
from tankarr.chapter_map import MapEntry, canonical_label
from tankarr.config import Settings

logger = logging.getLogger(__name__)

# Raise this when the rules that accept an automatic map change: every stored
# automatic map is then rebuilt once, including those of completed works.
BOUNDARY_POLICY_VERSION = 2

FOUND = "found"  # an exact map
HINT = "hint"  # a map with gaps or a conflict: kept, never exact
NONE = "none"  # the source answered and has no usable map
ERROR = "error"  # the source did not answer: nothing can be concluded
SKIPPED = "skipped"  # not asked

WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"
MANGADEX_API_URL = "https://api.mangadex.org"
MAX_SUBPAGES = 8
MAX_RANGE_EXPANSION = 200

_ALTERNATE_EDITION_HEADING_RE = re.compile(
    r"^\s*={2,4}\s*(?:"
    r"3-in-1|2-in-1|omnibus|collector'?s?|kanzenban|bunkoban|aizoban|"
    r"deluxe|master|perfect|full\s+color|remix|box\s+set|light\s+novel|"
    r"spin-?off|anthology|guidebook|data\s*book"
    r")\b",
    re.IGNORECASE | re.MULTILINE,
)

_GNL_START_RE = re.compile(r"\{\{\s*Graphic novel list\s*(?=\|)", re.IGNORECASE)
_NUMBERED_LIST_RE = re.compile(
    r"\{\{\s*(?:Numbered|Ordered)\s+list\s*\|", re.IGNORECASE
)
_OL_RE = re.compile(r"<ol\b([^>]*)>(.*?)</ol>", re.IGNORECASE | re.DOTALL)
_LI_RE = re.compile(r"<li\b([^>]*)>", re.IGNORECASE)
_TRANSCLUSION_RE = re.compile(
    r"\{\{\s*:(Lists?\s+of\s+[^}|]+)(?:\|[^}]*)?\}\}", re.IGNORECASE
)
_HEADING_RE = re.compile(r"^[ \t]*(={2,6})[ \t]*(.+?)[ \t]*\1[ \t]*$", re.MULTILINE)
# "(manga)", "(1–186)", "(Part II, volumes 28–48)" qualify a page of the same
# work; "(TV series)" or "(novel)" names something else.
_PAGE_QUALIFIER_RE = re.compile(
    r"\s*\((?:manga|manhwa|manhua|comics?|(?:(?:parts?|volumes?|vols?\.?|chapters?|"
    r"seasons?|to|and|current|present|onwards?|[ivx]+|\d+)[\s,\-\u2013\u2014]*)+)\)\s*$",
    re.IGNORECASE,
)
_LIST_SUFFIX_RE = re.compile(
    r"\s+(?:manga\s+)?(?:chapters?|volumes?)(?:\s+(?:and|&)\s+(?:chapters?|volumes?))?$",
    re.IGNORECASE,
)
# Headings that structure one work's list without naming another work.
_GENERIC_HEADING_WORDS = frozenset(
    "a and chapter chapters collected current format in list lists main manga media "
    "not of part publication published release releases season serialization series "
    "tankobon the to volume volumes yet i ii iii iv v vi vii viii ix x".split()
)
_BOLD_RE = re.compile(r"'''(.+?)'''")
_SUBLINK_RE = re.compile(
    r"(?:\{\{\s*(?:Main|Further|See also)\s*\|([^}]+)\}\}"
    r"|\[\[(List[s]?\s+of\s+[^\]|#]+))",
    re.IGNORECASE,
)

_CHAPTER_UNIT_PREFIX = (
    r"(?:Chapters?|Ch\.?|Episodes?|Ep\.?|Missions?|Pages?|Days?|Tales?|"
    r"Stories|Story|Acts?|Spells?|Cases?|Files?|Logs?|Rounds?|Stages?|"
    r"Turns?|Verses?|Parts?|Lessons?|Tracks?|Tracks?|No\.?)"
)

_RANGE_LINE_RE = re.compile(
    rf"^(?:{_CHAPTER_UNIT_PREFIX}\s*[:#]?\s*)?0*(\d+)\s*[-\u2013\u2014~]\s*0*(\d+)\b",
    re.IGNORECASE,
)
_NUMBERED_LINE_RE = re.compile(
    rf"^(?:{_CHAPTER_UNIT_PREFIX}\s*[:#]?\s*)?0*(\d+(?:\.\d+)?)"
    r"(?:\s*[.:\-\u2013\u2014\"'\u201c(]|$)",
    re.IGNORECASE,
)
_NEGATIVE_LINE_RE = re.compile(r"^-\d+\s*[.:\-\u2013\u2014\"'\u201c(]")


def _norm_text(value: str) -> str:
    folded = "".join(
        char
        for char in unicodedata.normalize("NFKD", value)
        if not unicodedata.combining(char)
    )
    cleaned = (
        folded.replace("&", " and ")
        .replace("\u2019", "'")
        .replace("\u2018", "'")
        .replace("\u00d7", " ")
        .replace("\u2013", "-")
        .replace("\u2014", "-")
    )
    return re.sub(r"[^a-z0-9]+", " ", cleaned.casefold()).strip()


def page_identity(title: str) -> str:
    """The normalised name of the work a list page or section heading is about."""
    text = re.sub(r"'{2,}", "", title).strip()
    while (stripped := _PAGE_QUALIFIER_RE.sub("", text)) != text:
        text = stripped
    if prefix := re.match(r"lists?\s+of\s+", text, re.IGNORECASE):
        text = text[prefix.end() :]
    return _norm_text(_LIST_SUFFIX_RE.sub("", text))


def _is_generic_heading(heading: str) -> bool:
    words = _norm_text(heading).split()
    return all(word in _GENERIC_HEADING_WORDS or word.isdigit() for word in words)


def select_series_section(
    wikitext: str, titles: Iterable[str], *, require_section: bool = False
) -> str:
    """The volume templates of one work, from a page that may list several.

    ``titles`` are normalised names. Volume numbers that repeat with different
    contents mean several works (or editions) share the page. The sections
    named after this work are then used, else those under headings that name no
    work at all; when that still leaves a repeated volume, nothing is returned.
    With ``require_section`` the page is about a parent work, so only a section
    named after this one counts.
    """
    names = set(titles)
    text = _strip_alternate_edition_sections(wikitext)
    headings = [
        (match.start(), len(match.group(1)), match.group(2))
        for match in _HEADING_RE.finditer(text)
    ]
    named: list[str] = []
    generic: list[str] = []
    every: list[str] = []
    path: list[tuple[int, str]] = []
    cursor = 0
    for match in _GNL_START_RE.finditer(text):
        while cursor < len(headings) and headings[cursor][0] < match.start():
            _, level, heading = headings[cursor]
            path = [item for item in path if item[0] < level]
            path.append((level, heading))
            cursor += 1
        block = _extract_balanced_template(text, match.start())
        every.append(block)
        specific = [
            heading
            for _, heading in path
            if page_identity(heading) in names or not _is_generic_heading(heading)
        ]
        if not specific:
            generic.append(block)
        elif page_identity(specific[-1]) in names:
            named.append(block)
    if require_section:
        candidates = [named]
    else:
        candidates = [every, named, generic]
    for blocks in candidates:
        if blocks and not _repeats_a_volume(blocks):
            return "\n".join(blocks)
    return ""


def _repeats_a_volume(blocks: list[str]) -> bool:
    seen: dict[int, list[str]] = {}
    for block in blocks:
        for volume, chapters in parse_wikipedia_graphic_novel_lists(block).items():
            if seen.setdefault(volume, chapters) != chapters:
                return True
    return False


def _base36_to_decimal(value: str) -> str | None:
    raw = value.strip()
    if not raw or raw.isdigit():
        return raw or None
    if re.fullmatch(r"[0-9a-zA-Z]+", raw):
        try:
            return str(int(raw, 36))
        except ValueError:
            return None
    return None


def _extract_balanced_template(text: str, start: int) -> str:
    depth = 0
    index = start
    length = len(text)
    while index < length - 1:
        pair = text[index : index + 2]
        if pair == "{{":
            depth += 1
            index += 2
        elif pair == "}}":
            depth -= 1
            index += 2
            if depth == 0:
                return text[start:index]
        else:
            index += 1
    return text[start:]


def _split_top_level_pipes(body: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    brace_depth = 0
    bracket_depth = 0
    index = 0
    length = len(body)
    while index < length:
        pair = body[index : index + 2]
        if pair == "{{":
            brace_depth += 1
            buf.append(pair)
            index += 2
            continue
        if pair == "}}":
            brace_depth = max(0, brace_depth - 1)
            buf.append(pair)
            index += 2
            continue
        if pair == "[[":
            bracket_depth += 1
            buf.append(pair)
            index += 2
            continue
        if pair == "]]":
            bracket_depth = max(0, bracket_depth - 1)
            buf.append(pair)
            index += 2
            continue
        char = body[index]
        if char == "|" and brace_depth == 0 and bracket_depth == 0:
            parts.append("".join(buf))
            buf = []
            index += 1
            continue
        buf.append(char)
        index += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _strip_alternate_edition_sections(wikitext: str) -> str:
    """Drop omnibus / 3-in-1 / kanzenban sections so they never mix with tankobon."""
    lines = wikitext.splitlines()
    kept: list[str] = []
    skip_level: int | None = None
    for line in lines:
        heading_match = re.match(r"^\s*(={2,5})\s*(.*?)\s*\1\s*$", line)
        if heading_match:
            level = len(heading_match.group(1))
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if _ALTERNATE_EDITION_HEADING_RE.match(line):
                skip_level = level
                continue
        if skip_level is None:
            kept.append(line)
    return "\n".join(kept)


def _parse_chapter_list_segment(
    segment: str,
    *,
    default_hash_start: int | None = None,
) -> tuple[list[str], int]:
    """Extract canonical positive/zero chapter labels from one ChapterList field.

    Returns ``(chapters, bare_hash_count)`` where ``bare_hash_count`` records
    how many unnumbered MediaWiki ``#`` list items were seen when no explicit
    chapter numbers were extracted.
    """
    chapters: list[str] = []

    # 1. {{Numbered list|start=N|...}} / {{Ordered list|start=N|...}}
    for match in _NUMBERED_LIST_RE.finditer(segment):
        block = _extract_balanced_template(segment, match.start())
        inner = block[match.end() - match.start() : -2]
        start_num = 1
        item_count = 0
        for part in _split_top_level_pipes(inner):
            item = part.strip()
            if not item:
                continue
            start_match = re.match(r"start\s*=\s*0*(\d+)$", item, re.IGNORECASE)
            if start_match:
                start_num = int(start_match.group(1))
            elif re.match(r"[a-zA-Z0-9_-]+\s*=", item):
                continue
            else:
                item_count += 1
        for offset in range(item_count):
            chapters.append(str(start_num + offset))

    # 2. HTML <ol start="N"><li>...</li></ol>
    for match in _OL_RE.finditer(segment):
        start_match = re.search(
            r'start\s*=\s*["\']?0*(\d+)', match.group(1), re.IGNORECASE
        )
        current = int(start_match.group(1)) if start_match else 1
        for li_match in _LI_RE.finditer(match.group(2)):
            val_match = re.search(
                r'value\s*=\s*["\']?0*(\d+)', li_match.group(1), re.IGNORECASE
            )
            if val_match:
                current = int(val_match.group(1))
            chapters.append(str(current))
            current += 1

    if chapters:
        return chapters, 0

    # 3. Wiki bullet/numbered lines (* Chapters 1–8, * 001. Title, # Item)
    bare_hashes = 0
    for raw_line in segment.splitlines():
        line = raw_line.strip()
        bullet_match = re.match(r"^([*#:;]+)\s*(.+)$", line)
        if not bullet_match:
            continue
        marker, body = bullet_match.group(1), bullet_match.group(2).strip()
        if marker.startswith("#") and not marker.startswith("#:"):
            bare_hashes += 1
        cleaned = re.sub(r"^['\"]+", "", body)
        if _NEGATIVE_LINE_RE.match(cleaned):
            continue
        range_match = _RANGE_LINE_RE.match(cleaned)
        if range_match:
            first, last = int(range_match.group(1)), int(range_match.group(2))
            if 0 <= first <= last and last - first <= MAX_RANGE_EXPANSION:
                chapters.extend(str(n) for n in range(first, last + 1))
                continue
        num_match = _NUMBERED_LINE_RE.match(cleaned)
        if num_match:
            label = canonical_label(num_match.group(1))
            if label is not None:
                chapters.append(label)

    if not chapters and bare_hashes > 0 and default_hash_start is not None:
        chapters.extend(
            str(default_hash_start + offset) for offset in range(bare_hashes)
        )
        return chapters, 0
    return chapters, bare_hashes


def parse_wikipedia_graphic_novel_lists(wikitext: str) -> dict[int, list[str]]:
    """Parse ``{{Graphic novel list}}`` templates into ``{volume: [chapters]}``."""
    cleaned = _strip_alternate_edition_sections(wikitext)
    raw_volumes: dict[int, list[str]] = {}
    pending_hashes: list[tuple[int, int]] = []

    for match in _GNL_START_RE.finditer(cleaned):
        block = _extract_balanced_template(cleaned, match.start())
        inner = block[2:-2]
        fields: dict[str, str] = {}
        for part in _split_top_level_pipes(inner)[1:]:
            if "=" not in part:
                continue
            key, val = part.split("=", 1)
            fields[key.strip().casefold()] = val.strip()
        vol_raw = fields.get("volumenumber", "")
        vol_match = re.match(r"0*(\d+)$", vol_raw)
        if not vol_match:
            continue
        volume = int(vol_match.group(1))
        if volume <= 0 or volume in raw_volumes:
            continue

        col1 = fields.get("chapterlist") or fields.get("chapterlistcol1") or ""
        col2 = fields.get("chapterlistcol2") or ""
        ch2, _ = _parse_chapter_list_segment(col2) if col2 else ([], 0)
        ch1, hash_count1 = _parse_chapter_list_segment(
            col1,
            default_hash_start=1 if volume == 1 else None,
        )
        if not ch1 and hash_count1 > 0 and ch2:
            # e.g. Black Clover Vol 1: 4 `#` items in ChapterList, then
            # ChapterListCol2 starts at 5.
            try:
                col2_first = int(Decimal(ch2[0]))
                inferred_start = col2_first - hash_count1
                if inferred_start >= 1:
                    ch1 = [str(inferred_start + i) for i in range(hash_count1)]
                    hash_count1 = 0
            except (ValueError, ArithmeticError):
                pass

        combined = list(dict.fromkeys([*ch1, *ch2]))
        if combined:
            raw_volumes[volume] = sorted(combined, key=Decimal)
        elif hash_count1 > 0:
            pending_hashes.append((volume, hash_count1))

    # Resolve any remaining bare `#` ordered lists from the previous volume's end.
    for volume, count in sorted(pending_hashes):
        prev = raw_volumes.get(volume - 1)
        if prev:
            try:
                start_num = int(Decimal(prev[-1])) + 1
                raw_volumes[volume] = [str(start_num + i) for i in range(count)]
            except (ValueError, ArithmeticError):
                continue

    return raw_volumes


def _skips_chapters(entries: Iterable[MapEntry]) -> bool:
    """Whether the whole chapters from 1 to the last one are not all mapped.

    Works numbered in parts ("5.3", "6.1") count by their whole number.
    """
    numbers = {int(Decimal(label)) for entry in entries for label in entry.chapters}
    return bool(numbers) and not numbers.issuperset(range(1, max(numbers) + 1))


def _as_hint(entries: Iterable[MapEntry]) -> list[MapEntry]:
    return [replace(entry, exact=False) for entry in entries]


def _is_exact(entries: list[MapEntry]) -> bool:
    return bool(entries) and all(entry.exact for entry in entries)


def _settled_publisher_books(volumes: dict[int, list[str]]) -> dict[int, list[str]]:
    """The publisher's books without a newest one that is still a catch-all.

    VIZ lists the chapters of a finished work that no English book collects yet
    under the newest book: Chainsaw Man's volume 22 held 34 chapters instead of
    12. A newest book much longer than every other one says where the published
    books end, not what that book contains.
    """
    if len(volumes) < 2:
        return volumes
    newest = max(volumes)
    settled = {volume: rows for volume, rows in volumes.items() if volume != newest}
    longest = max(len(rows) for rows in settled.values())
    # Short books vary by a few chapters, so a small excess proves nothing.
    limit = max(longest * 3 // 2, longest + 4)
    return settled if len(volumes[newest]) > limit else volumes


def _contradicts_publisher(
    entries: Iterable[MapEntry], publisher: dict[int, list[str]]
) -> bool:
    """Whether the publisher puts a chapter in another book, or a book holds
    none of the chapters the publisher lists for it.

    The publisher's newest book may also list chapters of books it has not
    released, so a later book may claim those.
    """
    newest = max(publisher, default=0)
    volume_of = {
        label: volume for volume, labels in publisher.items() for label in labels
    }
    for entry in entries:
        volume = int(entry.volumes[0])
        listed = publisher.get(volume)
        if listed and not set(listed) & set(entry.chapters):
            return True
        for label in entry.chapters:
            placed = volume_of.get(label, volume)
            if placed != volume and not (placed == newest and volume > newest):
                return True
    return False


def _contradicts_total(entries: list[MapEntry], total: int, volumes: int) -> bool:
    """Whether a completed work's map ends far from its catalogued length.

    Catalogues count extras and split chapters differently, so a tenth (at
    least three chapters) is tolerated, and either the last number or the count
    of labels may agree. A map still lacking books may only be too long.
    """
    last = max(int(Decimal(label)) for entry in entries for label in entry.chapters)
    count = sum(len(entry.chapters) for entry in entries)
    tolerance = max(3, total // 10)
    if min(last, count) > total + tolerance:
        return True
    complete = max(int(entry.volumes[0]) for entry in entries) >= volumes
    return complete and max(last, count) < total - tolerance


def validate_volume_chapter_map(
    volume_chapters: dict[int, list[str]],
    *,
    source: str,
    expected_volumes: int | None = None,
    completed: bool = False,
) -> list[MapEntry]:
    """Validate and convert ``{volume: [chapters]}`` into ``MapEntry`` rows.

    Rejects sparse, out-of-order, overlapping, or truncated edition maps. The
    rows are exact unless chapters are missing between the first and the last.
    """
    if not volume_chapters:
        return []

    cleaned: dict[int, list[str]] = {}
    for vol, raw_labels in sorted(volume_chapters.items()):
        if not isinstance(vol, int) or vol <= 0:
            continue
        labels = sorted(
            {
                label
                for raw in raw_labels
                if (label := canonical_label(raw)) is not None
            },
            key=Decimal,
        )
        if labels:
            cleaned[vol] = labels

    if not cleaned:
        return []

    if len(cleaned) < 2 and expected_volumes != 1:
        return []

    volumes = sorted(cleaned)
    max_volume = volumes[-1]

    # Must start near volume 1 and cover at least 75% of 1..max_volume
    # (allows rare flashback-only volumes such as Bleach Vol 36).
    if volumes[0] > 2:
        return []
    if len(cleaned) * 4 < max_volume * 3:
        return []

    if expected_volumes is not None and expected_volumes > 0:
        if completed and len(cleaned) * 4 < expected_volumes * 3:
            return []
        if max_volume > expected_volumes + 2 and completed:
            return []

    # Check strictly increasing first chapters and non-overlapping chapter sets.
    seen_chapters: set[str] = set()
    previous_first: Decimal | None = None
    previous_last: Decimal | None = None
    entries: list[MapEntry] = []

    for vol in volumes:
        labels = cleaned[vol]
        # Drop any single duplicate boundary chapter already owned by prev vol
        # (common on MangaDex when one chapter is tagged in two adjacent vols).
        filtered = [label for label in labels if label not in seen_chapters]
        if not filtered:
            return []
        whole_filtered = [
            Decimal(label)
            for label in filtered
            if Decimal(label) >= 1
            and Decimal(label) == Decimal(label).to_integral_value()
        ]
        # Bonus omake / prologue labels (e.g. Bleach Vol. 12 chapter 0.8 alongside
        # 99..107) must not break whole-chapter monotonicity checks.
        anchor_first = whole_filtered[0] if whole_filtered else Decimal(filtered[0])
        anchor_last = whole_filtered[-1] if whole_filtered else Decimal(filtered[-1])
        if previous_first is not None and anchor_first <= previous_first:
            return []
        if previous_last is not None and anchor_first < previous_last:
            return []
        seen_chapters.update(filtered)
        previous_first = anchor_first
        previous_last = anchor_last
        entries.append(
            MapEntry(
                volumes=(str(vol),),
                chapters=tuple(filtered),
                exact=True,
                source=source,
            )
        )

    return _as_hint(entries) if _skips_chapters(entries) else entries


_VIZ_VOL_CONTAINER_RE = re.compile(
    r'<div[^>]*class="[^"]*\bo_chapter-vol-container\b[^"]*"[^>]*>',
    re.IGNORECASE,
)
_VIZ_VOL_NUMBER_RE = re.compile(r"\bVol\.\s*0*(\d+)\b", re.IGNORECASE)
_VIZ_UNCOLLECTED_ANCHOR_RE = re.compile(
    r'<a[^>]*\bid="ch-[^"]*"[^>]*\bname="(\d+(?:\.\d+)?)"',
    re.IGNORECASE,
)
_VIZ_CH_LABEL_RE = re.compile(
    r"(?:\bCh\.|Chapter)(?:\s|&nbsp;|\xa0)+0*(\d+(?:\.\d+)?)",
    re.IGNORECASE,
)
_VIZ_BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def viz_chapters_url(canonical: dict[str, Any]) -> str | None:
    """Return the official English VIZ chapters page URL if linked."""
    for link in canonical.get("official_links") or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        parsed = urlsplit(url)
        host = (parsed.hostname or "").casefold().removeprefix("www.")
        path = parsed.path.casefold()
        if host == "viz.com" and "/chapters/" in path:
            lang = str(link.get("language") or "").strip().casefold()
            if lang in {"", "en", "unknown"}:
                return url
    return None


def parse_viz_chapters_html(html: str) -> dict[str, Any]:
    """Parse VIZ chapters page HTML into volume boundaries and live chapters.

    VIZ renders uncollected chapters at the top of ``#chpt_rows`` followed by
    one ``.o_chapter-vol-container`` block per released English tankobon volume
    listing every chapter contained in that volume.
    """
    if not html:
        return {
            "volumes": {},
            "uncollected_chapters": [],
            "latest_chapter": None,
            "volume_count": None,
        }
    idx = html.find('id="chpt_rows"')
    chunk = html[idx:] if idx != -1 else html
    end = chunk.find("</section>")
    if end != -1:
        chunk = chunk[:end]

    parts = _VIZ_VOL_CONTAINER_RE.split(chunk)

    raw_uncollected = _VIZ_UNCOLLECTED_ANCHOR_RE.findall(parts[0])
    if not raw_uncollected:
        raw_uncollected = _VIZ_CH_LABEL_RE.findall(parts[0])

    volumes: dict[int, list[str]] = {}
    collected_labels: set[str] = set()
    for block in parts[1:]:
        vol_match = _VIZ_VOL_NUMBER_RE.search(block)
        if not vol_match:
            continue
        volume = int(vol_match.group(1))
        if volume <= 0 or volume in volumes:
            continue
        labels = sorted(
            {
                label
                for raw in _VIZ_CH_LABEL_RE.findall(block)
                if (label := canonical_label(raw)) is not None
            },
            key=Decimal,
        )
        if labels:
            volumes[volume] = labels
            collected_labels.update(labels)

    uncollected = sorted(
        {
            label
            for raw in raw_uncollected
            if (label := canonical_label(raw)) is not None
            and label not in collected_labels
        },
        key=Decimal,
    )

    all_labels = sorted(collected_labels | set(uncollected), key=Decimal)
    latest_chapter = all_labels[-1] if all_labels else None
    volume_count = max(volumes) if volumes else None

    return {
        "volumes": volumes,
        "uncollected_chapters": uncollected,
        "latest_chapter": latest_chapter,
        "volume_count": volume_count,
    }


@dataclass
class BoundaryReport:
    """What every source answered, and the one map worth storing."""

    source: str | None = None
    entries: list[MapEntry] = field(default_factory=list)
    tracker: dict[str, Any] | None = None
    outcomes: dict[str, str] = field(default_factory=dict)

    @property
    def failed(self) -> bool:
        return ERROR in self.outcomes.values()


class BookBoundaryFetcher:
    """Fetches authoritative tankobon volume-to-chapter boundaries."""

    def __init__(
        self,
        settings: Settings,
        *,
        wikipedia_client: httpx.AsyncClient | None = None,
        mangadex_client: httpx.AsyncClient | None = None,
        viz_client: httpx.AsyncClient | None = None,
        viz_min_interval: float = 1.5,
    ) -> None:
        self.settings = settings
        self._owns_wiki = wikipedia_client is None
        self._owns_md = mangadex_client is None
        self._owns_viz = viz_client is None
        self._wiki_client = wikipedia_client
        self._md_client = mangadex_client
        self._viz_client = viz_client
        self._viz_min_interval = max(0.0, float(viz_min_interval))
        self._viz_last_request_at = 0.0
        self._viz_lock = asyncio.Lock()

    def _wiki(self) -> httpx.AsyncClient:
        if self._wiki_client is None:
            self._wiki_client = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=15.0,
                follow_redirects=True,
            )
        return self._wiki_client

    def _md(self) -> httpx.AsyncClient:
        if self._md_client is None:
            self._md_client = httpx.AsyncClient(
                headers={"User-Agent": USER_AGENT},
                timeout=15.0,
                follow_redirects=True,
            )
        return self._md_client

    def _viz(self) -> httpx.AsyncClient:
        if self._viz_client is None:
            self._viz_client = httpx.AsyncClient(
                headers={"User-Agent": _VIZ_BROWSER_UA},
                timeout=20.0,
                follow_redirects=True,
            )
        return self._viz_client

    async def aclose(self) -> None:
        if self._owns_wiki and self._wiki_client is not None:
            await self._wiki_client.aclose()
            self._wiki_client = None
        if self._owns_md and self._md_client is not None:
            await self._md_client.aclose()
            self._md_client = None
        if self._owns_viz and self._viz_client is not None:
            await self._viz_client.aclose()
            self._viz_client = None

    async def fetch_viz_snapshot(
        self, canonical: dict[str, Any]
    ) -> dict[str, Any] | None:
        """Fetch official English volumes and uncollected chapters from VIZ."""
        url = viz_chapters_url(canonical)
        if not url:
            return None
        async with self._viz_lock:
            if self._viz_min_interval > 0:
                elapsed = time.monotonic() - self._viz_last_request_at
                if elapsed < self._viz_min_interval:
                    await asyncio.sleep(self._viz_min_interval - elapsed)
            self._viz_last_request_at = time.monotonic()
            resp = await self._viz().get(url)
            if resp.status_code == 429:
                retry_raw = resp.headers.get("Retry-After")
                try:
                    delay = min(5.0, max(1.0, float(retry_raw))) if retry_raw else 2.5
                except ValueError:
                    delay = 2.5
                await asyncio.sleep(delay)
                self._viz_last_request_at = time.monotonic()
                resp = await self._viz().get(url)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        parsed = parse_viz_chapters_html(resp.text)
        if not parsed["volumes"] and not parsed["uncollected_chapters"]:
            return None
        parsed["url"] = url
        parsed["source"] = "viz"
        parsed["language"] = "en"
        return parsed

    async def fetch_report(self, canonical: dict[str, Any]) -> BoundaryReport:
        """Ask every source on its own and choose one map.

        A failing source is recorded and never costs the others' answers. The
        first exact map wins in order of authority; a hint is returned only
        when no source has an exact map.
        """
        report = BoundaryReport(
            outcomes=dict.fromkeys(("wikipedia", "viz", "mangadex_aggregate"), SKIPPED)
        )
        if str(canonical.get("content_kind") or "").casefold() == "comic":
            return report

        def count(key: str) -> int | None:
            try:
                return int(canonical[key]) if canonical.get(key) is not None else None
            except (TypeError, ValueError):
                return None

        volumes, chapters = count("volume_count"), count("chapter_count")
        status = str(canonical.get("status") or "").casefold()
        completed = status in {"completed", "finished", "ended", "cancelled"}
        publisher: dict[int, list[str]] = {}
        maps: dict[str, list[MapEntry]] = {}

        def judge(source: str, entries: list[MapEntry]) -> None:
            conflict = _is_exact(entries) and (
                _contradicts_publisher(entries, publisher)
                or bool(
                    completed
                    and chapters
                    and _contradicts_total(entries, chapters, volumes or 0)
                )
            )
            if conflict:
                entries = _as_hint(entries)
            maps[source] = entries
            report.outcomes[source] = (
                NONE if not entries else FOUND if _is_exact(entries) else HINT
            )

        async def ask(source: str, request: Awaitable[Any]) -> Any:
            try:
                return await request
            except Exception as exc:  # noqa: BLE001 - one source must not cost the rest
                logger.info("Book boundaries: %s did not answer: %s", source, exc)
                report.outcomes[source] = ERROR
                return None

        if self.settings.viz_enabled and viz_chapters_url(canonical):
            report.tracker = await ask("viz", self.fetch_viz_snapshot(canonical))
            publisher = _settled_publisher_books(
                (report.tracker or {}).get("volumes") or {}
            )
            if report.outcomes["viz"] != ERROR:
                report.outcomes["viz"] = NONE
        if volumes == 1:
            return report
        if publisher:
            judge(
                "viz",
                validate_volume_chapter_map(
                    publisher,
                    source="viz",
                    expected_volumes=volumes,
                    completed=completed,
                ),
            )
        for source, fetch_map in (
            ("wikipedia", self._fetch_wikipedia),
            ("mangadex_aggregate", self._fetch_mangadex),
        ):
            if any(_is_exact(entries) for entries in maps.values()) and (
                source == "mangadex_aggregate"
            ):
                break
            entries = await ask(
                source,
                fetch_map(canonical, expected_volumes=volumes, completed=completed),
            )
            if entries is not None:
                judge(source, entries)

        ranked = [source for source in report.outcomes if maps.get(source)]
        ranked.sort(key=lambda source: not _is_exact(maps[source]))
        if ranked:
            report.source, report.entries = ranked[0], maps[ranked[0]]
        return report

    async def fetch_with_tracker(
        self, canonical: dict[str, Any]
    ) -> tuple[str | None, list[MapEntry], dict[str, Any] | None]:
        """Return ``(boundary_source, entries, official_tracker_snapshot)``."""
        report = await self.fetch_report(canonical)
        return report.source, report.entries, report.tracker

    async def fetch(
        self, canonical: dict[str, Any]
    ) -> tuple[str | None, list[MapEntry]]:
        """Return ``(source_name, entries)`` from Wikipedia, VIZ, or MangaDex."""
        source, entries, _tracker = await self.fetch_with_tracker(canonical)
        return source, entries

    async def _wiki_fetch_page(self, title: str) -> tuple[str | None, str]:
        resp = await self._wiki().get(
            WIKIPEDIA_API_URL,
            params={
                "action": "query",
                "titles": title,
                "prop": "revisions",
                "rvprop": "content",
                "rvslots": "main",
                "format": "json",
                "redirects": 1,
            },
        )
        resp.raise_for_status()
        pages = (resp.json().get("query") or {}).get("pages") or {}
        for page in pages.values():
            revs = page.get("revisions") or []
            if revs:
                content = ((revs[0].get("slots") or {}).get("main") or {}).get(
                    "*"
                ) or ""
                return str(page.get("title") or title), str(content)
        return None, ""

    async def _wiki_search(self, query: str, limit: int = 5) -> list[str]:
        resp = await self._wiki().get(
            WIKIPEDIA_API_URL,
            params={
                "action": "query",
                "list": "search",
                "srsearch": query,
                "srlimit": limit,
                "format": "json",
            },
        )
        resp.raise_for_status()
        hits = (resp.json().get("query") or {}).get("search") or []
        return [str(hit.get("title") or "") for hit in hits if hit.get("title")]

    @staticmethod
    def _titles(canonical: dict[str, Any]) -> tuple[list[str], str | None]:
        """The work's own titles, and the shorter name before its subtitle.

        That shorter name ("Tokyo Ghoul" for "Tokyo Ghoul:re") may be the parent
        work or just the short form of this one, so it is never an identity by
        itself, not even when a catalogue lists it as an alternate title.
        """
        primary = str(canonical.get("title") or "").strip()
        primary = primary.replace("\u2019", "'").replace("\u2018", "'")
        own: dict[str, str] = {}
        for raw in [primary, *(canonical.get("alternate_titles") or [])]:
            text = str(raw or "").strip()
            text = text.replace("\u2019", "'").replace("\u2018", "'")
            norm = _norm_text(text)
            if (
                len(norm) >= 3
                and re.search(r"[A-Za-z]", text)
                and not _norm_text(primary).startswith(f"{norm} ")
            ):
                own.setdefault(norm, text)
        short = primary.split(":", 1)[0].strip() if ":" in primary else ""
        return list(own.values()), short if len(_norm_text(short)) >= 3 else None

    async def _wiki_expand(self, text: str, identity: set[str]) -> str:
        """Put this work's transcluded sub-lists where the page includes them."""
        bodies: dict[str, str] = {}
        for sub in dict.fromkeys(_TRANSCLUSION_RE.findall(text)):
            if page_identity(sub) in identity and len(bodies) < MAX_SUBPAGES:
                _, bodies[sub] = await self._wiki_fetch_page(sub.strip())
        return _TRANSCLUSION_RE.sub(
            lambda match: f"\n{bodies.get(match.group(1), '')}\n", text
        )

    async def _fetch_wikipedia(
        self,
        canonical: dict[str, Any],
        *,
        expected_volumes: int | None,
        completed: bool,
    ) -> list[MapEntry]:
        titles, short = self._titles(canonical)
        if not titles:
            return []
        names = {_norm_text(title) for title in titles}
        short_name = _norm_text(short) if short else None

        candidate_pages: list[str] = []
        for variant in ([titles[0], short] if short else titles)[:2]:
            for query in (
                f'intitle:"List of {variant}" chapters OR volumes',
                f'"{variant}" manga volumes chapters',
            ):
                for hit in await self._wiki_search(query, limit=5):
                    if hit not in candidate_pages:
                        candidate_pages.append(hit)

        def reading_order(page_title: str) -> int:
            own = page_identity(page_title) in names
            is_list = bool(re.match(r"lists?\s+of\s", page_title, re.IGNORECASE))
            if is_list and re.search(r"\(.*\d.*\)|\(part\b", page_title, re.IGNORECASE):
                return 2 if own else 5  # one slice of a longer list
            # The article itself says whether the short name is this work's, so
            # it is read before a list that only carries the short name.
            return (0 if is_list else 1) if own else (4 if is_list else 3)

        ranked = sorted(
            (
                page
                for page in candidate_pages
                if page_identity(page) in names or page_identity(page) == short_name
            ),
            key=reading_order,
        )
        hint: list[MapEntry] = []
        short_is_own = False
        for page in ranked[:4]:
            resolved, text = await self._wiki_fetch_page(page)
            if not text or not resolved:
                continue
            identity = page_identity(resolved)
            if identity == short_name and identity not in names:
                lead = _BOLD_RE.search(text)
                if lead and _norm_text(lead.group(1)) in names:
                    short_is_own = True
            elif identity not in names:
                continue  # a redirect to another work
            accepted = names | ({short_name} if short_is_own and short_name else set())
            own_page = identity in accepted
            readable = accepted | {identity}
            text = await self._wiki_expand(text, readable)
            section = select_series_section(
                text, accepted, require_section=not own_page
            )
            if not section and not _GNL_START_RE.search(text):
                section = await self._wiki_linked_lists(text, readable, accepted)
            validated = validate_volume_chapter_map(
                parse_wikipedia_graphic_novel_lists(section),
                source="wikipedia",
                expected_volumes=expected_volumes,
                completed=completed,
            )
            if _is_exact(validated):
                return validated
            hint = hint or validated
        return hint

    async def _wiki_linked_lists(
        self, text: str, readable: set[str], accepted: set[str]
    ) -> str:
        """The work's volumes from the list pages an article links to."""
        links: list[str] = []
        for main_arg, bracket_link in _SUBLINK_RE.findall(text):
            for item in main_arg.split("|") if main_arg else [bracket_link]:
                link = item.split("{{!")[0].split("#")[0].strip()
                if (
                    re.match(r"lists?\s+of\s", link, re.IGNORECASE)
                    and _LIST_SUFFIX_RE.search(_PAGE_QUALIFIER_RE.sub("", link))
                    and page_identity(link) in readable
                ):
                    links.append(link)
        pages: dict[str, str] = {}
        for link in list(dict.fromkeys(links))[:MAX_SUBPAGES]:
            resolved, body = await self._wiki_fetch_page(link)
            if resolved and page_identity(resolved) in readable:
                pages[resolved] = await self._wiki_expand(body, readable)
        own = all(page_identity(page) in accepted for page in pages)
        return select_series_section(
            "\n".join(pages.values()), accepted, require_section=not own
        )

    async def _resolve_mangadex_id(self, canonical: dict[str, Any]) -> str | None:
        external_ids = canonical.get("external_ids") or {}
        direct = str(external_ids.get("mangadex") or "").strip()
        if direct:
            return direct

        target_al = str(external_ids.get("anilist") or "").strip()
        target_mal = str(external_ids.get("myanimelist") or "").strip()
        target_kt = str(external_ids.get("kitsu") or "").strip()
        target_mu_raw = str(external_ids.get("mangaupdates") or "").strip()
        target_mu_dec = _base36_to_decimal(target_mu_raw) if target_mu_raw else None
        if not any((target_al, target_mal, target_kt, target_mu_raw)):
            return None

        title = str(canonical.get("title") or "").strip()
        if not title:
            return None

        resp = await self._md().get(
            f"{MANGADEX_API_URL}/manga",
            params={"title": title, "limit": 10},
        )
        resp.raise_for_status()
        for item in resp.json().get("data") or []:
            links = (item.get("attributes") or {}).get("links") or {}
            if target_al and str(links.get("al") or "").strip() == target_al:
                return str(item["id"])
            if target_mal and str(links.get("mal") or "").strip() == target_mal:
                return str(item["id"])
            if target_kt and str(links.get("kt") or "").strip() == target_kt:
                return str(item["id"])
            md_mu = str(links.get("mu") or "").strip()
            if md_mu and target_mu_raw:
                if md_mu == target_mu_raw or (
                    target_mu_dec and _base36_to_decimal(md_mu) == target_mu_dec
                ):
                    return str(item["id"])
        return None

    async def _fetch_mangadex(
        self,
        canonical: dict[str, Any],
        *,
        expected_volumes: int | None,
        completed: bool,
    ) -> list[MapEntry]:
        md_id = await self._resolve_mangadex_id(canonical)
        if not md_id:
            return []
        resp = await self._md().get(f"{MANGADEX_API_URL}/manga/{md_id}/aggregate")
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        volumes_payload = resp.json().get("volumes")
        if not isinstance(volumes_payload, dict):
            return []

        parsed: dict[int, list[str]] = {}
        for vol_key, vol_data in volumes_payload.items():
            if not str(vol_key).isdigit():
                continue
            volume = int(vol_key)
            if volume <= 0 or not isinstance(vol_data, dict):
                continue
            chapters_map = vol_data.get("chapters")
            if not isinstance(chapters_map, dict):
                continue
            labels = [
                label
                for ch_key in chapters_map
                if (label := canonical_label(ch_key)) is not None
            ]
            if labels:
                parsed[volume] = sorted(set(labels), key=Decimal)

        return validate_volume_chapter_map(
            parsed,
            source="mangadex_aggregate",
            expected_volumes=expected_volumes,
            completed=completed,
        )
