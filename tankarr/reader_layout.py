"""Chapter openings of a volume, worked out from the text printed on its pages.

Input is what an OCR engine sees: for every page its size and its text lines, each as
``[text, confidence, left, bottom, width, height]`` with positions from 0 to 1 and the
origin in the lower left corner. No engine, network or database is used here.

Three independent hints are weighed for every chapter: the heading on the page, the
closing note of the previous chapter and the page number in the printed contents. An
index is ``certain`` only when they agree on every opening. The volume is otherwise
left to a person, with a suggestion when enough headings were actually seen.
"""

from __future__ import annotations

import difflib
import re
import statistics
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any

_WORD = (
    r"chapter|chapitre|chap|ch|capitolo|cap|act|atto|episode|episodio|ep|stage|scene|"
    r"scena|story|storia|file|page|night|day|mission|round|lesson|phase|track|case|step|"
    r"part|parte|tale|number|vol\.?\s*\d+\s*ch|kapitel|quest|trial|verse|song|lap|game|"
    r"match|shot|play|level|turn|dish|order|bout|battle|hole|room|gate|scoop|report|"
    r"record|note|memory|dream|trip|line|sequence|tune|beat|score|act\.|no|nr"
)
_UNITS = {
    name: value
    for value, name in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split(),
        1,
    )
}
_TENS = {
    name: value * 10
    for value, name in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2
    )
}
_HEADING = re.compile(
    rf"(?<![a-z])(?P<w>{_WORD})\s*[.:#\-–—~_*]*\s*(?P<n>[0-9OolI|]{{1,4}}(?:[.,]\d)?)(?![\d])"
    r"(?:(?<=\d)|(?![a-z]))",  # The first letter of a glued title is no digit.
    re.I,
)
_SPELLED = re.compile(
    rf"(?<![a-z])(?:{_WORD})[\s.:#\-–—]*"
    rf"((?:{'|'.join(_TENS)})?[\s-]*(?:{'|'.join(_UNITS)})?)(?![a-z])",
    re.I,
)
_ROMAN_HEADING = re.compile(
    r"^\W*(chapter|capitolo|act|part|episode|book)\s*(?:[.:\-]\s*)?([IVXL]{1,7})"
    r"(?![A-Za-z0-9])",
    re.I,
)
_ONLY_WORD = re.compile(rf"\W*(?:{_WORD})\W*", re.I)
_CLOSING = re.compile(
    r"(?i)\b(?:the\s*end|end\b|fine\b|fin\b|to be cont|continued|"
    r"next (?:chapter|vol|issue)|prossimo)"
)
# «Chapter» as OCR engines misread it on decorated lettering.
_MISREAD = re.compile(r"(?i)\b(?:[a-z(]?[hn]ap[ti][eo]r|chapt.r|chap[a-z]er|c.apter)\b")
_ROMAN = re.compile(r"^\W*([ivxlшхm1|]{1,8})\s*\.\s*(?:[\[(|]\s*)?[A-Za-z]{3}", re.I)
_ROMAN_PAGE = re.compile(r"^\W*[ivxlшхmuc1|]{1,8}\s*\.\s*(?:[\[(|]\s*)?\w{3}", re.I)
_LAST = re.compile(
    r"(?i)^\W*((?:final|last)\s+(?:chapter|episode|stage|act|story|page)|epilogue)\b"
)
_EXTRA = re.compile(
    r"(?i)\b(extra|bonus|special|omake|epilog|prolog|side|interlude|gaiden|afterword|"
    r"final|last|short|one.?shot)"
)
_SERVICE = re.compile(
    r"(?i)contents|volume|vol\.|isbn|copyright|translat|afterword|about the|preview|"
    r"glossary|staff|honorific"
)
_NOT_A_TITLE = re.compile(
    r"(?:vol|volume|tome|book|contents?|index|page|cover|credits?|colophon)\d*"
)
_LABEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9 ._-]{0,31}")
_NUMBER = re.compile(r"\d+(\.\d+)?")
_LOOKALIKE = str.maketrans("SOlIB", "50118")
CONTENTS_PAGES = 16

# --- Text clean-up -----------------------------------------------------------------

_LEADER = r"(?:[.\-–—·•…_~=]\s*){2,}"
_ENTRY = re.compile(rf"^(?P<t>.*[^\W\d_].*?)\s*{_LEADER}(?P<n>\d{{1,4}})\s*$")
_LEADER_NUMBER = re.compile(r"^\s*(?:[.\-–—·•…_~=]\s*)+(?P<n>\d{1,4})\s*$")
_LEADER_TAIL = re.compile(rf"\s*{_LEADER}$")
_NUMBERED = re.compile(
    rf"(?i)(?<![a-z])({_WORD}|report)(\s*[.:#\-–—]*\s*)(\d[0-9A-Za-z|]{{1,3}})(?![\w])"
)
_DIGITS = dict(zip("OoDGbSsBIl|Z", "000665581112"))


def _repair_digits(match):
    number = match[3]
    if number.isdigit():
        return match[0]
    fixed = "".join(_DIGITS.get(c, c) for c in number)
    # An unreadable digit is better missing than wrong.
    return match[1] + match[2] + (fixed if fixed.isdigit() else "?")


# Long dotted lines carry no information and make the patterns above very slow.
_RUN = re.compile(r"[\W_]{9,}")


def _shorten(match):
    run = re.sub(r"\s+", " ", match[0])
    return run if len(run) < 9 else run[:7] + run[-1]


def tidy(rows):
    """Split contents entries from their page number and repair obvious digits."""
    out = []
    for text, sure, x, y, w, h in rows:
        text = _RUN.sub(_shorten, text)
        text = _NUMBERED.sub(_repair_digits, text)
        if entry := _ENTRY.match(text):
            part = min(0.05, w / 4)
            title = _LEADER_TAIL.sub("", entry["t"])
            out.append([title, sure, x, y, round(w - part, 3), h])
            out.append([entry["n"], sure, round(x + w - part, 3), y, round(part, 3), h])
            continue
        if number := _LEADER_NUMBER.match(text):
            text = number["n"]
        elif (
            re.search(r"[^\W\d_]{3}", text)
            and _LEADER_TAIL.search(text)
            and not text.rstrip().endswith("...")
        ):
            text = _LEADER_TAIL.sub("", text)
        out.append([text, sure, x, y, w, h])
    return out


_CONTENTS_TITLE = re.compile(
    r"(?i)\b(?:contents?|index|indice|sommario|sommaire|summary|chapters)\b|目次"
)
_CONTENTS_ROW = re.compile(
    r"[A-Za-z].*[\s.·•…_\-–—]\d{1,3}\W*$|(?i:chapter|chap|ch|capitolo|episode|act|stage|"
    r"scene|story|file|page|night|lesson)[\s.:#-]*\d"
)


def contents_candidates(pages, limit=3):
    """Front pages worth reading again at a larger size, for their small numbers."""
    found = []
    for index, page in enumerate(pages[:CONTENTS_PAGES]):
        texts = [row[0] for row in page["rows"]]
        entries = sum(bool(_CONTENTS_ROW.search(t)) for t in texts)
        numbers = sum(bool(re.fullmatch(r"^\W*\d{1,3}\W*$", t)) for t in texts)
        titled = any(_CONTENTS_TITLE.search(t) and len(t) < 24 for t in texts)
        score = 5 * titled + entries + min(numbers, entries + 3)
        if score >= 4:
            found.append((score, index))
    return sorted(index for _, index in sorted(found, reverse=True)[:limit])


def _contents_value(page):
    _, numbered = _numbered_contents([page])
    _, titled = _titled_contents([page])
    known = sum(q is not None for q in numbered.values())
    return 2 * known + len(numbered) + 2 * len(titled)


def prepare(pages, enlarged=None):
    """Clean every page and keep the better reading of the enlarged ones."""
    pages = [{**page, "rows": tidy(page["rows"])} for page in pages]
    for index, rows in (enlarged or {}).items():
        index = int(index)
        if 0 <= index < len(pages):
            again = {**pages[index], "rows": tidy(rows)}
            if _contents_value(again) >= _contents_value(pages[index]):
                pages[index] = again
    return pages


# --- Headings ----------------------------------------------------------------------


def _number(text):
    text = re.sub(r"[lI|]", "1", re.sub(r"[Oo]", "0", text.replace(",", ".")))
    try:
        return f"{float(text):g}"
    except ValueError:
        return None


def _roman_value(text):
    values = {"i": 1, "v": 5, "x": 10, "l": 50}
    if not text or not re.fullmatch(r"(xl|l?x{0,3})(ix|iv|v?i{0,3})", text):
        return None
    total = 0
    for a, b in zip(text, text[1:] + " "):
        total += -values[a] if values.get(b, 0) > values[a] else values[a]
    return str(total)


def _romans(text):
    """Possible readings of a leading roman numeral. A lowercase l may be an i."""
    match = _ROMAN.match(text)
    if not match:
        return []
    numeral = match[1].lower().replace("ш", "ii").replace("х", "x")
    numeral = numeral.replace("1", "i").replace("|", "i")
    found = []
    for reading in (numeral.replace("l", "i"), numeral):
        value = _roman_value(reading)
        if value and value not in found:
            found.append(value)
    return found


def _bare(page):
    """A title page that only carries its roman number."""
    rows = page["rows"]
    return len(rows) <= 2 and any(_ROMAN_PAGE.match(row[0]) for row in rows)


def _roman_pages(pages, lists):
    """Badly read roman title pages count in order when nearly all of them match."""
    openings = [i for i, page in enumerate(pages) if page["rows"] and _bare(page)]
    for labels in lists:
        if len(labels) != len(openings) or len(labels) < 4:
            continue
        seen = sum(
            any(label in _romans(row[0]) for row in pages[i]["rows"])
            for i, label in zip(openings, labels)
        )
        if seen > 0.5 * len(labels):
            return dict(zip(openings, labels))
    return {}


def _headings(page):
    """Numbered headings of a page: [(number, word, height, bottom, text, weight)]."""
    found = []
    rows = [[_MISREAD.sub("Chapter", row[0]), *row[1:]] for row in page["rows"]]

    def add(raw, word, height, y, text):
        number = _number(raw)
        if not number:
            return
        found.append((number, word, height, y, text, 1.0))
        digits = re.sub(r"\D", "", raw)
        # A colon is easily read as one more digit.
        if len(digits) >= 2 and digits[-1] in "1358" and "." not in number:
            found.append((f"{float(digits[:-1]):g}", word, height, y, text, 0.3))

    for text, _, x, y, w, h in rows:
        if _CLOSING.search(text) or any(
            _CLOSING.search(t)
            and len(t) < 14
            and abs(b - y) < 0.05
            and abs(a - x) < 0.3
            for t, _, a, b, _, _ in rows
        ):
            continue
        match = _ROMAN_HEADING.match(text)
        if match and _roman_value(match[2].lower()):
            word = re.sub(r"\W", "", match[1].lower())[:4]
            found.append((_roman_value(match[2].lower()), word, h, y, text, 1.0))
            if re.fullmatch("[Il]{2,3}", match[2]):  # Also how 11 and 111 are misread.
                found.append(("1" * len(match[2]), word, h, y, text, 0.7))
            continue
        match = _HEADING.search(text)
        if (
            match
            and re.search(r"[\dOolI|]", match["n"])
            and (match.start() <= 3 or len(text) < 34)
        ):
            add(match["n"], re.sub(r"\W", "", match["w"].lower())[:4], h, y, text)
            continue
        match = _SPELLED.search(text)
        if match and match[1].strip():
            words = re.findall("[a-z]+", match[1].lower())
            value = sum(_TENS.get(a, 0) + _UNITS.get(a, 0) for a in words)
            if value:
                word = re.match("[a-z]+", match[0].lower())[0][:4]
                found.append((f"{value:g}", word, h, y, text, 1.0))
        if _ONLY_WORD.fullmatch(text) and len(text) > 2:
            for t, _, a, b, c, d in rows:
                if (
                    re.fullmatch(r"^\W*[0-9OolI|]{1,4}(?:\.\d)?\W*$", t)
                    and abs((x + w / 2) - (a + c / 2)) < 0.15
                    and abs((y + h / 2) - (b + d / 2)) < 0.14
                ):
                    word = re.sub(r"\W", "", text.lower())[:4]
                    raw = re.sub(r"[^0-9OolI|.]", "", t)
                    add(raw, word, max(h, d), y, f"{text} {t}")
    if not found and len(rows) <= 2:
        for text, _, _, y, _, h in rows:
            if romans := _romans(text):
                found.append((romans[0], "roman", h, y, text, 1.0))
    return found


def _closings(pages):
    """Pages that carry the closing note of a chapter: {page: number}."""
    found = {}
    for index, page in enumerate(pages):
        for row in page["rows"]:
            text = _MISREAD.sub("Chapter", row[0])
            match = _HEADING.search(text)
            if (
                not match
                or not _CLOSING.search(text)
                or re.match(r"(?i)page|file|vol", match["w"])
            ):
                continue
            # «Episode 127: Night of the End» is a title, not a closing note.
            rest = text[: match.start()] + " " + text[match.end() :]
            if len(_plain(_CLOSING.sub(" ", rest))) <= 4:
                found[index] = _number(match["n"])
    return found


# --- Printed contents --------------------------------------------------------------


def _plain(text):
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def label_from_title(text):
    """A title reduced to what the reader accepts, cut at a word within 32 characters."""
    text = unicodedata.normalize("NFKD", re.sub(r"['’‘`´]", "", text))
    text = re.sub(r"[^A-Za-z0-9 ._-]", " ", text.encode("ascii", "ignore").decode())
    text = re.sub(r"\s+", " ", text).strip(" ._-")
    if text.isupper() or text.islower():
        text = text.title()
    if len(text) > 32:
        text = text[:33].rsplit(" ", 1)[0] if " " in text[:33] else text[:32]
    return text.strip(" ._-")


def _from_top(page):
    return sorted(page["rows"], key=lambda row: -(row[3] + row[5] / 2))


def _numbered_contents(pages):
    """Contents that list chapter numbers: its page and {number: printed page or None}."""
    best: tuple[int | None, dict] = (None, {})
    for index, page in enumerate(pages[:CONTENTS_PAGES]):
        rows = _from_top(page)
        entries = []
        for row in rows:
            text = _MISREAD.sub("Chapter", row[0])
            match = _HEADING.search(text)
            if (
                match
                and match.start() <= 3
                and re.search(r"\d", match["n"])
                and _number(match["n"])
                and not _CLOSING.search(text)
            ):
                middle = row[3] + row[5] / 2
                entries.append(
                    [_number(match["n"]), None, middle, row[5], text[match.end() :]]
                )
        if len({entry[0] for entry in entries}) < 2:
            continue
        for j, entry in enumerate(entries):
            floor = entries[j + 1][2] if j + 1 < len(entries) else entry[2] - 0.075
            choices = []
            if match := re.search(r"(?:[^\d]|^)(\d{1,3})\W*$", entry[4]):
                choices.append((int(match[1]), 0))
            for row in rows:
                middle = row[3] + row[5] / 2
                if not entry[2] + entry[3] * 0.6 > middle > (floor + entry[3] * 0.45):
                    continue
                text = row[0]
                if re.fullmatch(r"\W*[0-9SOlIB]{2,3}\W*", text) and re.search(
                    r"\d", text
                ):
                    text = text.translate(_LOOKALIKE)
                match = re.search(r"(?:[.\s·•…_\-–—oO]|^)(\d{1,3})\W*$", text)
                if match and not _HEADING.search(_MISREAD.sub("Chapter", row[0])):
                    choices.append((int(match[1]), abs(middle - entry[2])))
            if choices:
                entry[1] = min(choices, key=lambda choice: choice[1])[0]
        found: dict[str, int | None] = {}
        for number, printed, *_ in entries:
            found.setdefault(number, printed)
        if len(found) > len(best[1]):
            best = (index, found)
    return best


def _titled_contents(pages):
    """Contents with titles: its page and [(number or None, title, printed page)]."""
    best: tuple[int | None, list] = (None, [])
    for index, page in enumerate(pages[:CONTENTS_PAGES]):
        rows = _from_top(page)
        entries, used, pending = [], set(), None
        for j, row in enumerate(rows):
            if j in used:
                continue
            middle = row[3] + row[5] / 2
            line = sorted(
                (other[2], k)
                for k, other in enumerate(rows)
                if k not in used
                and abs(other[3] + other[5] / 2 - middle)
                < max(0.009, min(row[5], other[5]) * 0.5)
            )
            used |= {k for _, k in line}
            text = _MISREAD.sub(
                "Chapter", " ".join(rows[k][0] for _, k in line).strip()
            )
            match = re.search(
                r"^(.*?[A-Za-z].*?)[\s.·•…_\-–—oO°]*?[\s.·•…_\-–—](\d{1,3})\W*$", text
            )
            if match:
                # The first line of a title on two lines has no page number.
                near = pending and pending[1] - middle < row[5] * 2.2
                entries.append(
                    ((pending[0] + " " if near else "") + match[1], int(match[2]))
                )
                pending = None
                continue
            if match := re.match(r"^\W*0*(\d{1,3})[\s.·•…_\-–—]+([A-Za-z].*)$", text):
                entries.append((match[2], int(match[1])))
            wrapped = re.match(
                rf"(?i)\W*(?:{_WORD}|bonus|extra|special|side)\b", text
            ) and not re.search(r"(?i)contents|volume", text)
            pending = (text, middle) if wrapped else None
        entries = [
            (title, printed)
            for title, printed in entries
            if len(_plain(title)) >= 3 and not _SERVICE.search(title)
        ]
        for order in (entries, entries[::-1]):
            rising: list[tuple[str, int]] = []
            for title, printed in order:
                if not rising or printed > rising[-1][1]:
                    rising.append((title, printed))
            if len(rising) >= 3 and len(rising) > len(best[1]):
                best = (index, [_split_title(*entry) for entry in rising])
    return best


def _split_title(title, printed):
    match = re.match(
        rf"^\W*(?:(?:{_WORD})\W*)?0*(\d{{1,3}}(?:\.\d)?)\W+(\S.*)$", title, re.I
    ) or re.match(rf"^\W*(?:(?:{_WORD})\W*)0*(\d{{1,3}}(?:\.\d)?)()\W*$", title, re.I)
    name = (match[2] if match else title).strip(" ._·•…-–—:")
    return (match[1] if match else None, name, printed)


def _is_furniture(title, series):
    """A contents line that opens no chapter: a service word or the series name."""
    a, b = _plain(title), _plain(series)
    if _NOT_A_TITLE.fullmatch(a):
        return True
    return (
        len(b) >= 4
        and len(a) >= 4
        and (
            difflib.SequenceMatcher(None, a, b).ratio() >= 0.85
            or (len(a) >= 8 and a in b)
        )
    )


def _contents_labels(entries):
    """The printed numbers when they form a series, otherwise the titles."""
    numbers = [float(n) for n, _, _ in entries if n]
    if len(numbers) == len(entries) and all(
        0 < b - a <= 2 for a, b in zip(numbers, numbers[1:])
    ):
        return [f"{n:g}" for n in numbers]
    shifts = Counter(float(n) - j for j, (n, _, _) in enumerate(entries) if n)
    if shifts:
        base, votes = shifts.most_common(1)[0]
        if (
            votes >= 2
            and votes >= len(entries) * 0.4
            and base >= 0
            and base == int(base)
        ):
            return [
                f"{base + j:g}"
                if (n and float(n) == base + j) or not _EXTRA.search(title)
                else label_from_title(title)
                for j, (n, title, _) in enumerate(entries)
            ]
    return [
        label_from_title(re.sub(r"^\W*\d?[\dOo]\s+", "", title))
        for _, title, _ in entries
    ]


def _title_pages(pages, contents, entries):
    """For every contents line, the pages where its title stands alone: [{page: weight}]."""
    count = len(pages)
    lines = []
    for page in pages:
        rows = [(_plain(row[0]), row[5]) for row in page["rows"]]
        joined = [a[0] + b[0] for a, b in zip(rows, rows[1:])]
        lines.append([t for t in [r[0] for r in rows] + joined if len(t) >= 4])
    found = []
    for number, title, printed in entries:
        name, places = _plain(title), {}
        if len(name) >= 4:
            for p in range(count):
                if p == contents or abs(p - printed) > max(16, count * 0.1):
                    continue
                if any(
                    abs(len(text) - len(name)) <= max(2, len(name) * 0.3)
                    and difflib.SequenceMatcher(None, name, text).ratio() >= 0.82
                    for text in lines[p]
                ):
                    places[p] = 0.9 if len(name) >= 6 else 0.6
                elif number and any(
                    re.match(rf"^\W*0*{re.escape(number)}\W+[A-Za-z]", row[0])
                    and difflib.SequenceMatcher(
                        None, name, _plain(re.sub(r"^\W*\d+", "", row[0]))
                    ).ratio()
                    >= 0.6
                    for row in pages[p]["rows"]
                ):
                    places[p] = 0.9
        found.append(places)
    return found


def _final_chapter(pages, contents):
    """A last chapter listed without a number: (label, printed page, {page: weight})."""
    if contents is None:
        return None
    texts = [row[0] for row in pages[contents]["rows"]]
    for k, text in enumerate(texts):
        match = _LAST.match(text)
        if not match:
            continue
        numbers = [
            int(re.sub(r"\D", "", t))
            for t in texts[k + 1 : k + 4]
            if re.fullmatch(r"^\W*\d{1,3}\W*$", t)
        ]
        places = {
            i: 1.0
            for i, page in enumerate(pages)
            if i != contents
            and i > len(pages) * 0.4
            and any(_LAST.match(row[0]) for row in page["rows"])
        }
        label = label_from_title(match[1].title())
        return label, (numbers[0] if numbers else None), places
    return None


# --- Whole volume ------------------------------------------------------------------


def _backwards(pages):
    """Whether the pages run in reverse: the printed numbers fall as the file goes on."""
    rising, falling = Counter(), Counter()
    for index, page in enumerate(pages):
        numbers = set()
        for row in page["rows"]:
            match = re.fullmatch(r"\D{0,3}(\d{1,3})\D{0,3}", row[0])
            if match and row[5] < 0.045 and (row[3] < 0.09 or row[3] > 0.91):
                numbers.add(int(match[1]))
        for number in numbers:
            rising[number - index] += 1
            falling[number + index] += 1
    forward = rising.most_common(1)[0][1] if rising else 0
    total, votes = falling.most_common(1)[0] if falling else (0, 0)
    closed = [int(float(n)) for _, n in sorted(_closings(pages).items()) if n]
    if len(closed) >= 3 and all(b < a for a, b in zip(closed, closed[1:])):
        return True
    contents = [
        i
        for i, page in enumerate(pages)
        if any(
            re.fullmatch(r"^\W*(?:table of )?contents\W*$", row[0], re.I)
            for row in page["rows"]
        )
    ]
    if contents and min(contents) >= len(pages) * 0.85:
        return True
    return (
        votes >= 5
        and votes >= 2.5 * max(forward, 1)
        and abs(total - len(pages)) <= max(12, len(pages) * 0.1)
    )


def _repeated(pages, series):
    """Pages that open chapters with the same words: [[pages], ...], most regular first."""
    count, places, name = len(pages), defaultdict(set), _plain(series)
    for index, page in enumerate(pages):
        if index < 2 or index >= count - 3:
            continue  # Neither the cover nor the back matter opens a chapter.
        for row in page["rows"]:
            text = _plain(row[0])
            if len(text) < 4 or text.isdigit():
                continue
            if (
                len(name) >= 4
                and row[5] >= 0.012
                and (
                    text == name
                    or (
                        abs(len(text) - len(name)) <= 2
                        and difflib.SequenceMatcher(None, text, name).ratio() >= 0.8
                    )
                )
            ):
                places["*series"].add(index)
            places[text].add(index)
    found: list[list[int]] = []
    for where in places.values():
        where = sorted(where)
        starts: list[int] = []
        for index in where:
            if not starts or index - starts[-1] > 4:
                starts.append(index)
        if len(where) > len(starts) * 1.7 or not 2 <= len(starts) <= max(3, count / 9):
            continue  # A running title that stands on almost every page.
        gaps = [b - a for a, b in zip(starts, starts[1:])]
        middle = statistics.median(gaps)
        if min(gaps) < 6 or (
            len(gaps) > 1 and (max(gaps) > 2.4 * middle or min(gaps) < 0.45 * middle)
        ):
            continue
        for group in (starts, starts[1:] if starts[0] < 4 else None):
            if group and len(group) >= 2 and group not in found:
                found.append(group)
    return sorted(found, key=len, reverse=True)[:12]


@dataclass
class _Trial:
    """One way to explain the volume."""

    source: str
    labels: list[str]
    openings: list[int]
    margins: list[float]
    hints: list[int]
    shifts: list[int | None]
    cost: float
    titles: list[bool]
    missing: int
    announced: list[bool]
    doubt: str | None = None

    @property
    def sections(self):
        return [[label, page] for label, page in zip(self.labels, self.openings)]


def _place(wanted, closings, pages, contents):
    """Choose the opening of every chapter by reconciling the three hints.

    ``wanted`` is [(label, printed page or None, {page: heading weight})]. Double pages
    count twice in the printed numbering. Returns openings, margins over the best choice
    more than one page away, hints per chapter, shifts from the printed page, cost and
    whether the pages themselves announce each opening.
    """
    count, printed_at, position = len(pages), [], 0
    for page in pages:
        printed_at.append(position)
        wide = page.get("w") and page["w"] / max(page["h"], 1) > 1.12
        position += 2 if wide else 1
    where = {x: i for i, x in enumerate(printed_at)}
    for i, x in enumerate(printed_at):
        where.setdefault(x + 1, i)
    votes: Counter = Counter()
    for _, printed, places in wanted:
        if printed is None:
            continue
        for page, weight in places.items():
            for back in range(4):
                if page - back >= 0:
                    votes[printed_at[page - back] - printed] += weight * (
                        1 - 0.2 * back
                    )
        for end in closings:
            if end + 1 < count and abs(printed_at[end + 1] - printed) <= 12:
                votes[printed_at[end + 1] - printed] += 0.3
    shifts = [d for d, _ in votes.most_common(9)] or [0]
    steps = []
    for j, (_, printed, places) in enumerate(wanted):
        ends = [e for e, n in closings.items() if j and n == wanted[j - 1][0]]
        end = ends[-1] if ends else None
        choices = {page - back for page in places for back in range(5)}
        if end is not None:
            choices |= {end + 1, end + 2, end + 3}
        if printed is not None:
            choices |= {where[printed + d] for d in shifts if printed + d in where}
        choices = {s for s in choices if 0 <= s < count and s != contents}
        if not choices:
            return None
        step = {}
        for s in choices:
            heading = min(
                (
                    ((1.0 if _bare(pages[u]) else 0.3) * (u - s) if u >= s else 5.0)
                    + (1 - weight) * 0.8
                    for u, weight in places.items()
                ),
                default=1.5,
            )
            heading = min(heading, 2.5)
            closing = 0.0
            if end is not None:
                closing = 6.0 if s <= end else 0.4 * (s - end - 1)
            else:
                following = min((u for u in places if u >= s), default=s)
                if any(s <= e < following for e in closings):
                    closing = 2.0  # Another chapter ends between opening and heading.
            early = 1.0 if contents is not None and s < contents else 0.0
            step[s] = (
                heading + closing + early,
                None if printed is None else printed_at[s] - printed,
                (heading <= 1.6) + (end is not None and s == end + 1),
                bool(places and heading <= 1.6) or (end is not None and s == end + 1),
            )
        steps.append(step)

    def link(a, b):
        if a is None or b is None or a == b:
            return 0
        return 1.3 + 0.12 * (abs(a - b) - 1)

    forward: list[dict[int, float]] = []
    for j, step in enumerate(steps):
        reached = {}
        for s, (cost, shift, _, _) in step.items():
            if j == 0:
                reached[s] = cost
                continue
            before = min(
                (
                    value + link(steps[j - 1][t][1], shift)
                    for t, value in forward[-1].items()
                    if t + 2 <= s
                ),
                default=None,
            )
            if before is not None:
                reached[s] = cost + before
        if not reached:
            return None
        forward.append(reached)
    last = len(wanted) - 1
    backward: list[dict[int, float]] = [{} for _ in wanted]
    for j in range(last, -1, -1):
        for s in steps[j]:
            backward[j][s] = (
                0
                if j == last
                else min(
                    (
                        steps[j + 1][t][0]
                        + backward[j + 1][t]
                        + link(steps[j][s][1], steps[j + 1][t][1])
                        for t in steps[j + 1]
                        if t in backward[j + 1] and s + 2 <= t
                    ),
                    default=1e9,
                )
            )
    openings, margins = [], []
    for j in range(len(wanted)):
        ranked = sorted((forward[j][s] + backward[j][s], -s) for s in forward[j])
        best, chosen = ranked[0][0], -ranked[0][1]
        # A rival one page away is no doubt about the chapter.
        rivals = [cost for cost, s in ranked[1:] if abs(-s - chosen) > 1]
        openings.append(chosen)
        margins.append(round((rivals[0] if rivals else 99) - best, 2))
    used = [steps[j][s][1] for j, s in enumerate(openings)]
    hints = []
    for j, s in enumerate(openings):
        beside = [used[z] for z in (j - 1, j + 1) if 0 <= z < len(wanted)]
        hints.append(steps[j][s][2] + (used[j] is not None and used[j] in beside))
    cost = round(min(forward[-1].values()) / len(wanted), 2)
    announced = [steps[j][s][3] for j, s in enumerate(openings)]
    return openings, margins, hints, used, cost, announced


@dataclass
class Evidence:
    """What Tankarr already knows about a volume, independently of its pages."""

    series: str = ""
    volume: str | None = None
    # Chapter lists the catalogue assigns to this volume.
    expected: list[list[str]] = field(default_factory=list)
    # First and last chapter of the indexed volumes around it, by volume number.
    neighbours: dict[str, tuple[str, str]] = field(default_factory=dict)
    # Lists that would exactly fill the hole between those volumes.
    between: list[list[str]] = field(default_factory=list)
    # Declared page counts per chapter, one mapping per source.
    lengths: list[dict[str, int]] = field(default_factory=list)


@dataclass
class Result:
    outcome: str  # certain | estimated | none
    sections: list[list[Any]]
    source: str | None
    reason: str


_ORDER = {
    "contents": 0,
    "contents titles": 1,
    "title pages": 2,
    "lengths": 2,
    "expected": 3,
    "neighbours": 4,
    "headings": 5,
}


def _agrees(trial):
    """The printed contents and the pages agree everywhere, with one constant shift."""
    return (
        trial.source in ("contents", "contents titles")
        and len(trial.labels) >= 3
        and all(hint >= 2 for hint in trial.hints)
        and None not in trial.shifts
        and len(set(trial.shifts)) == 1
        and sum(trial.titles) >= max(2, len(trial.titles) * 0.5)
    )


def _shape(trial, count):
    starts = trial.openings
    lengths = [b - a for a, b in zip(starts, starts[1:])] + [count - starts[-1]]
    if _agrees(trial):
        # Chapters of very different length are fine once both sides agree.
        return (
            min(lengths[:-1]) >= 2
            and lengths[-1] >= 1
            and starts[0] <= max(16, count * 0.12)
        )
    return (
        len(starts) >= 2
        and min(lengths[:-1]) >= 5
        and lengths[-1] >= 3
        and starts[0] <= max(16, count * 0.09)
        and (len(lengths) < 3 or max(lengths) <= 2.7 * statistics.median(lengths))
    )


def _doubt(trial, evidence, contents, closings, count):
    """None when every opening is certain, otherwise the reason it is not."""
    labels = trial.labels
    numbers = [n for n in labels if _NUMBER.fullmatch(n)]
    if trial.missing:
        return "missing expected chapters"
    if len(set(labels)) != len(labels) or not all(map(_LABEL.fullmatch, labels)):
        return "invalid labels"
    if numbers:
        first, last = float(numbers[0]), float(numbers[-1]) + 1
        ended = [n for n in closings.values() if n and first <= float(n) <= last]
        if any(n not in labels for n in {*contents, *ended}):
            return "seen chapters left out"
    if not _shape(trial, count):
        return "implausible lengths"
    if any(not 0 < float(b) - float(a) <= 1 for a, b in zip(numbers, numbers[1:])):
        return "numbers not consecutive"
    if trial.cost > 1.3:
        return "conflicting hints"
    if min(trial.margins) < 0.9:
        return "uncertain opening"
    if any(hint == 0 for hint in trial.hints):
        return "unsupported opening"
    if sum(hint >= 2 for hint in trial.hints) < len(labels) * 0.6:
        return "too few double hints"
    if trial.source == "lengths" and not all(trial.announced):
        # Declared lengths drift: they place a chapter, they do not prove it.
        return "openings not seen on the pages"
    if trial.source == "headings" and not _continues(numbers, evidence):
        return "unconfirmed chapter list"
    known = {d for d in trial.shifts if d is not None}
    printed = trial.source in ("contents", "contents titles")
    if printed and known and max(known) - min(known) > 3:
        # A few unnumbered pages are normal, a jump means wrong openings.
        return "uneven page shift"
    if (
        printed
        and trial.shifts[-1] is not None
        and trial.hints[-1] < 2
        and len(known) > 1
    ):
        return "uncertain last opening"
    return None


def _continues(numbers, evidence):
    """Whether an indexed neighbour ends or starts right where this volume does."""
    try:
        volume = float(evidence.volume)
    except (TypeError, ValueError):
        return False
    for name, (first, last) in evidence.neighbours.items():
        try:
            if float(name) == volume - 1 and float(last) + 1 == float(numbers[0]):
                return True
            if float(name) == volume + 1 and float(first) - 1 == float(numbers[-1]):
                return True
        except (ValueError, IndexError):
            continue
    return False


def analyse(pages, evidence, enlarged=None) -> Result:
    """Chapter openings of one volume, with how far they can be trusted."""
    pages = prepare(pages, enlarged)
    count = len(pages)
    if _backwards(pages):
        return Result("none", [], None, "pages in reverse order")
    headings = [_headings(page) for page in pages]
    closings = _closings(pages)
    contents_page, contents = _numbered_contents(pages)
    titled_page, titled = _titled_contents(pages)
    titled = [e for e in titled if e[0] or not _is_furniture(e[1], evidence.series)]
    known = [(n, q) for n, q in contents.items() if q is not None]
    for (_, a), (n, q), (_, b) in zip(known, known[1:], known[2:]):
        if a < b and not a < q < b:
            contents[n] = None  # A misread printed page is no hint.
    skip = {
        i for i, h in enumerate(headings) if len({x[0] for x in h if x[5] == 1}) >= 3
    }
    skip |= {p for p in (contents_page, titled_page if len(titled) >= 3 else None)} - {
        None
    }
    summary = contents_page
    if summary is None and len(titled) >= 3:
        summary = titled_page
    expected = evidence.expected
    whole = [
        [n for n in labels if "." not in n]
        for labels in expected
        if any("." in n for n in labels)
    ]
    for page, number in _roman_pages(pages, expected + whole).items():
        headings[page] = [(number, "roman", 0.05, 0, number, 1.0)]
    words = list(
        Counter(
            word
            for i, h in enumerate(headings)
            if i not in skip
            for word in dict.fromkeys(x[1] for x in h)
        )
    ) or [""]

    by_label: dict[tuple[str, str], dict[int, float]] = defaultdict(dict)
    for i, found in enumerate(headings):
        if i in skip:
            continue
        for number, word, _, _, text, weight in found:
            value = weight * (1.0 if len(text) < 40 else 0.7)
            seen = by_label[number, word]
            seen[i] = max(seen.get(i, 0), value)

    trials: list[_Trial] = []

    def attempt(labels, word, source, printed=None, extra=None):
        printed, extra = printed or {}, extra or {}
        if len(labels) < 2:
            return
        wanted = [
            (n, printed.get(n), {**extra.get(n, {}), **by_label.get((n, word), {})})
            for n in labels
        ]
        empty = sum(not places and page is None for _, page, places in wanted)
        if source != "lengths" and (
            empty > max(0, len(wanted) * 0.34)
            or (
                sum(bool(places) for _, _, places in wanted) < 2
                and not any(n in labels for n in closings.values())
            )
        ):
            return
        ended = set(closings.values())
        wanted = [
            item
            for z, item in enumerate(wanted)
            if item[2] or item[1] is not None or (z and wanted[z - 1][0] in ended)
        ]
        if len(wanted) < 2:
            return
        placed = _place(wanted, closings, pages, summary)
        if not placed:
            return
        openings, margins, hints, shifts, cost, announced = placed
        if source != "headings":  # An expected number on a title page of its own.
            hints = [
                hint + (page in places and _bare(pages[page]))
                for hint, page, (_, _, places) in zip(hints, openings, wanted)
            ]
        trials.append(
            _Trial(
                source,
                [n for n, _, _ in wanted],
                openings,
                margins,
                hints,
                shifts,
                cost,
                [bool(places) for _, _, places in wanted],
                len(labels) - len(wanted),
                announced,
            )
        )

    places = _title_pages(pages, titled_page, titled) if len(titled) >= 2 else []
    order = list(contents)
    if len(order) > 1 and all(float(b) > float(a) for a, b in zip(order, order[1:])):
        printed, labels, extra = dict(contents), list(order), {}
        # Lines without a number, such as bonus stories, keep their title.
        for (number, title, page), where in zip(titled, places):
            same = next(
                (a for a, b in contents.items() if b == page or a == number), None
            )
            if same:
                extra[same] = where
                continue
            if any(b is not None and abs(b - page) < 3 for b in contents.values()):
                continue
            label = label_from_title(title)
            if re.fullmatch(rf"\W*(?:{_WORD})\W*\d*", label, re.I) or _is_furniture(
                label, evidence.series
            ):
                continue
            if label and label not in printed:
                printed[label], extra[label] = page, where
                labels.append(label)
        final = _final_chapter(pages, contents_page)
        if final and final[0] not in printed:
            printed[final[0]], extra[final[0]] = final[1], final[2]
            labels.append(final[0])
        if all(printed[n] is not None for n in labels):
            labels.sort(key=lambda n: printed[n])
        for word in words:
            attempt(labels, word, "contents", printed, extra)
    if len(titled) >= 3:
        labels = _contents_labels(titled)
        if len(set(labels)) == len(labels) and all(labels):
            printed = {n: page for n, (_, _, page) in zip(labels, titled)}
            for word in words[:1] + [
                w for w in words[1:] if any(by_label.get((n, w)) for n in labels)
            ]:
                attempt(
                    labels, word, "contents titles", printed, dict(zip(labels, places))
                )
    for labels in expected + whole:
        for word in words:
            attempt(labels, word, "expected")
    lists = expected + whole + evidence.between
    repeated = _repeated(pages, evidence.series)
    for labels in lists:
        for group in repeated:
            if len(group) == len(labels) >= 2:
                chosen = labels
            elif len(group) == len(labels) - 1 >= 3 and group[0] > count * 0.09:
                chosen = labels[1:]  # At most the first opening is missing.
            else:
                continue
            title_pages = {n: {page: 0.95} for n, page in zip(chosen, group)}
            for word in words:
                attempt(chosen, word, "title pages", {}, title_pages)
    for labels in evidence.between:
        if labels not in expected:
            for word in words:
                attempt(labels, word, "neighbours")
    for labels in lists:
        for lengths in evidence.lengths:
            if not all(n in lengths for n in labels[:-1]):
                continue
            for more in (0, -1, 1, -2):
                printed, start = {}, 0
                for n in labels:
                    printed[n] = start
                    start += max(lengths.get(n, 0) + more, 1)
                if start <= count * 1.15:
                    for word in words:
                        attempt(labels, word, "lengths", printed)
    for word in words:
        seen = {
            x[0]
            for i, h in enumerate(headings)
            if i not in skip
            for x in h
            if x[1] == word and x[5] == 1
        }
        attempt(sorted(seen, key=float), word, "headings")
    if not trials:
        return Result("none", [], None, "no readable headings")

    def vote(trial):
        strong = sum(hint >= 2 for hint in trial.hints)
        weak = sum(hint == 1 for hint in trial.hints)
        score = (
            strong + 0.4 * weak - trial.cost * len(trial.hints) * 0.3 - trial.missing
        )
        return trial.doubt is None, score, -_ORDER[trial.source]

    for trial in trials:
        trial.doubt = _doubt(trial, evidence, contents, closings, count)
    # The same reading with fewer titles is not more certain than the one that saw them.
    informed = [t for t in trials if t.doubt]
    for trial in trials:
        if trial.doubt is None:
            trial.doubt = next(
                (
                    other.doubt
                    for other in informed
                    if (other.source, other.labels) == (trial.source, trial.labels)
                    and sum(other.titles) > sum(trial.titles)
                ),
                None,
            )
    best = max(trials, key=vote)
    outcome = "certain" if best.doubt is None else _estimate(best, evidence)
    return Result(
        outcome,
        best.sections if outcome != "none" else [],
        best.source,
        best.doubt or "all hints agree",
    )


def _estimate(trial, evidence):
    """Whether an uncertain result is still worth suggesting to a person."""
    size, seen = len(trial.labels), sum(trial.titles)
    if size < 2 or trial.doubt in (
        "implausible lengths",
        "invalid labels",
        "numbers not consecutive",
        "unsupported opening",
        "unconfirmed chapter list",
    ):
        return "none"
    if trial.source == "title pages":
        double = sum(hint >= 2 for hint in trial.hints)
        return "estimated" if evidence.expected and double >= size * 0.6 else "none"
    if trial.source == "contents titles" and trial.doubt == "conflicting hints":
        return "none"
    if trial.source == "lengths" and trial.doubt in (
        "conflicting hints",
        "seen chapters left out",
    ):
        return "none"  # The catalogue alone, contradicted by the pages.
    if trial.source in ("headings", "expected", "neighbours") and seen < size * 0.6:
        return "none"
    return "estimated"
