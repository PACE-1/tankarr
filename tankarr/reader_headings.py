"""Turn per-page answers of a vision model into the chapter openings of a volume.

The model answers :data:`PROMPT` for every page. :func:`resolve` joins repeated
headings, puts the numbers in order and looks for independent evidence. Pure
functions: no network, no storage.
"""

from __future__ import annotations

import difflib
import re
import statistics
from typing import Any

PROMPT = (
    "One page of a comic. If it is a table of contents (a list of several "
    "chapters), answer exactly: CONTENTS. Otherwise: is a chapter heading printed "
    "on it (chapter number and/or chapter title, as where a chapter starts)? "
    'Ignore dialogue, sound effects, page numbers, "the end" and previews. '
    "If there is none, answer exactly: NO. If there is one, answer exactly: "
    "YES | number or - | title or -"
)

_WORD = (
    r"(?:chapter|chapitre|chap|ch|capitolo|cap|kapitel|act|atto|episode|episodio|ep"
    r"|story|storia|tale|part|parte|scene|stage|night|day|mission|round|lesson"
    r"|phase|track|case|step|page|file|quest|level|no|nr)"
)
_UNITS = {
    word: value
    for value, word in enumerate(
        "one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split(),
        1,
    )
}
_TENS = {
    word: value * 10
    for value, word in enumerate(
        "twenty thirty forty fifty sixty seventy eighty ninety".split(), 2
    )
}
_SPELLED = r"(?:(?:{t})(?:[\s-]+(?:{u}))?|(?:{u}))".format(
    t="|".join(_TENS), u="|".join(sorted(_UNITS, key=len, reverse=True))
)
_DIGITS = re.compile(
    rf"^\W*(?:(?P<word>{_WORD})\b\W*|(?P<hash>#)\s*)?(?P<n>\d{{1,4}}(?:\.\d)?)(?!\d)\W*(?P<title>.*)$",
    re.I,
)
_WORDS = re.compile(
    rf"^\W*(?:(?P<word>{_WORD})\b\W*)?(?P<n>{_SPELLED})\b(?P<stop>\s*[-–—:•·.]|\s*$)?\W*(?P<title>.*)$",
    re.I,
)
_FINAL = re.compile(rf"^\W*(?:final|last)\s+{_WORD}\b\W*(?P<title>.*)$", re.I)
_CLOSING = re.compile(
    r"\bthe end\b|\bend\b\W*$|\bfine?\b\W*$|to be cont|continued", re.I
)
_NOT_A_CHAPTER = re.compile(
    r"^\W*(?:vol(?:ume)?\b.*|(?:table of )?contents?|story (?:thus|so) far|previously.*"
    r"|characters?|cast.*|next.*|preview.*|afterword.*|postscript.*|bonus.*"
    r"|special thanks.*|staff|credits?|yes|none|chapter heading.*)\W*$",
    re.I,
)
_RANGE = re.compile(r"\W*\d+\s*[-–~]\s*\d+\W*")


def _spelled(text):
    parts = re.findall("[a-z]+", text.lower())
    return str(sum(_TENS.get(p, 0) + _UNITS.get(p, 0) for p in parts))


def _plain(text):
    return re.sub(r"[^a-z0-9]", "", text.casefold())


def _same(a, b):
    a, b = _plain(a), _plain(b)
    if min(len(a), len(b)) < 4:
        return a == b != ""
    if min(len(a), len(b)) >= 8 and (a in b or b in a):
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.82


def parse(answer: str) -> dict[str, Any] | None:
    """One model answer as {number, title, bare, final, closing}, or None."""
    answer = " ".join(answer.split())
    if not answer.upper().startswith("YES"):
        return None
    text = " ".join(
        part.strip() for part in answer.split("|")[1:] if part.strip(" -")
    ).strip()
    if (
        not text
        or re.search(r"\bvol(?:ume)?\b\.?\s*\d", text, re.I)
        or _RANGE.fullmatch(text)
    ):
        return None
    closing = bool(_CLOSING.search(text))
    if closing:
        text = _CLOSING.sub(" ", text)
    number, final, bare = None, False, False
    if match := _DIGITS.match(text):
        number, title = f"{float(match['n']):g}", match["title"]
        bare = not (match["word"] or match["hash"] or title.strip(" -|"))
    elif (match := _WORDS.match(text)) and (match["word"] or match["stop"] is not None):
        number, title = _spelled(match["n"]), match["title"]
        bare = not (match["word"] or title.strip(" -|"))
    elif match := _FINAL.match(text):
        final, title = True, match["title"]
    elif match := re.search(r"#\s*(\d{1,4})\b", text):
        number, title = str(int(match[1])), text[: match.start()]
    else:
        title = text
    title = title.strip(" '\"“”‘’.:;,-–—•·*|()[]")
    if _NOT_A_CHAPTER.match(title):
        title = ""
    if number is None and not final and len(re.findall("[A-Za-z]", title)) < 3:
        return None
    return {
        "number": number,
        "title": title,
        "bare": bare,
        "final": final,
        "closing": closing,
    }


def _groups(pages, gap=3):
    """Neighbouring pages belong to one opening: title page, heading, running title."""
    result: list[list[int]] = []
    for page in sorted(pages):
        if result and page - result[-1][-1] <= gap:
            result[-1].append(page)
        else:
            result.append([page])
    return result


def _front(count):
    """The last page where the first chapter of a volume normally opens."""
    return max(16, count * 0.09)


def _plausible(sections, count):
    pages = [page for _, page in sections]
    lengths = [b - a for a, b in zip(pages, pages[1:])]
    if len(sections) < 2 or min(lengths) < 5 or count - pages[-1] < 3:
        return False
    if pages[0] > _front(count):
        return False
    lengths.append(count - pages[-1])
    return len(lengths) < 3 or max(lengths) <= 2.7 * statistics.median(lengths)


def _chain(labels, starts, titled):
    """The longest ordered choice of one opening per label. Ties take earlier pages."""
    best = {-1: (0.0, 0, [])}
    for label in labels:
        updated = dict(best)
        for page in starts.get(label, []):
            score, total, path = max(
                (v for k, v in best.items() if k < page), key=lambda v: (v[0], v[1])
            )
            option = (
                score + 1 + 0.2 * (page in titled),
                total - page,
                [*path, [label, page]],
            )
            if page not in updated or option[:2] > updated[page][:2]:
                updated[page] = option
        best = updated
    return max(best.values(), key=lambda v: (round(v[0], 3), v[1]))[2]


def _without_volume_number(headings, count, volume, previous):
    """Drop the volume number where a front page prints it like a chapter number."""
    if volume is None or volume == 1:
        return headings
    result = {}
    for page, heading in headings.items():
        if heading["number"] == f"{volume:g}" and page <= _front(count):
            later = next(
                (
                    float(h["number"])
                    for p, h in sorted(headings.items())
                    if p > page and h["number"] not in (None, heading["number"])
                ),
                volume,
            )
            # Numbers that restart, or a chapter that an earlier volume already has.
            if later < volume or (
                later > volume
                and (
                    volume <= int(float(previous))
                    if previous is not None
                    else later > volume + 2
                )
            ):
                if not heading["title"]:
                    continue
                heading = {**heading, "number": None}
        result[page] = heading
    return result


def _runs(labels, previous):
    """Chapter lists worth trying when nothing says which chapters to expect."""
    runs: list[list[int]] = []
    for label in sorted(int(x) for x in labels if "." not in x):
        if runs and label == runs[-1][-1] + 1:
            runs[-1].append(label)
        else:
            runs.append([label])
    # One unread number must not cut off the chapters on its other side.
    joined: list[list[int]] = []
    for run in runs:
        if joined and run[0] == joined[-1][-1] + 2:
            joined[-1] += [run[0] - 1, *run]
        else:
            joined.append([*run])
    read = {label for run in runs for label in run}
    joined = [
        run
        for run in joined
        if len(run) > 3 and len(read.intersection(run)) > 2 * len(set(run) - read)
    ]
    result = [
        run
        for group in (runs, joined)
        for run in sorted(group, key=len, reverse=True)[:2]
        if len(run) > 1
    ]
    # The first chapters may show a title without a number.
    for run in [*result]:
        first = 1 if previous is None else int(float(previous)) + 1
        if first > run[0]:
            first = 1
        if 0 < run[0] - first <= 3:
            result.append([*range(first, run[0]), *run])
    return [[str(label) for label in run] for run in result]


def _fill_front(labels, found, headings, count):
    """Place first chapters whose heading has a title but no number."""
    missing = next((i for i, label in enumerate(labels) if label in found), 0)
    if not missing:
        return False
    openings = _groups(
        page
        for page, h in headings.items()
        if 0 < page < found[labels[missing]] - 3
        and h["number"] is None
        and not h["final"]
        and not h["closing"]
    )
    if len(openings) != missing or openings[0][0] > _front(count):
        return False
    found.update(zip(labels, (group[0] for group in openings)))
    return True


def _fill(labels, found, headings):
    """Place chapters whose heading has a title but no number.

    Returns whether a title alone decided. It may belong to an extra instead.
    """
    guessed = False
    finals = _groups(p for p, h in headings.items() if h["final"])
    if labels[-1] not in found and finals and found:
        if finals[-1][0] > max(found.values()):
            found[labels[-1]] = finals[-1][0]
    loose = [
        p
        for p, h in headings.items()
        if h["number"] is None and not h["final"] and not h["closing"]
    ]
    i = 0
    while i < len(labels):
        end = i
        while end < len(labels) and labels[end] not in found:
            end += 1
        if 0 < i < end < len(labels):
            low, high = found[labels[i - 1]] + 3, found[labels[end]] - 3
            openings: list[int] = []
            for group in _groups(p for p in loose if low < p < high):
                if not openings or not _same(
                    headings[openings[-1]]["title"], headings[group[0]]["title"]
                ):
                    openings.append(group[0])
            if len(openings) == end - i:
                found.update(zip(labels[i:end], openings))
                guessed = True
        i = end + 1
    return guessed


def _unexplained(sections, headings, count):
    """Headings that belong to no chosen chapter. One of them may be a missed opening."""
    starts = [page for _, page in sections]
    titles: dict[str, str] = {}
    for label, page in sections:
        for near in range(page, page + 4):
            if near in headings and headings[near]["title"]:
                titles.setdefault(label, headings[near]["title"])
    result = []
    for page, heading in sorted(headings.items()):
        current = next((n for n, p in reversed(sections) if p <= page), None)
        running = [
            q
            for q in range(page - 4, page + 5)
            if q != page and headings.get(q, {}).get("number") == current
        ]
        if (
            heading["bare"]
            or heading["closing"]
            or any(0 <= page - start <= 3 for start in starts)
            or (page < starts[0] and page <= _front(count))
            or (heading["number"] is not None and heading["number"] == current)
            or (current is not None and len(running) >= 2)
            or (
                heading["number"] is None
                and current in titles
                and _same(titles[current], heading["title"])
            )
        ):
            continue
        result.append(page)
    return result


def _hole(sections, known, previous, following):
    """Whether a chapter is known to exist just outside the ones found."""
    first, last = int(float(sections[0][0])), int(float(sections[-1][0]))
    return (
        (previous is not None and first - int(float(previous)) > 1)
        or (following is not None and int(float(following)) - last > 1)
        or any(str(n) in labels for labels in known for n in (first - 1, last + 1))
    )


def _continues(sections, count, previous, following, volume):
    """Whether the neighbouring volumes leave no room for a missed first or last chapter."""
    first, last = float(sections[0][0]), float(sections[-1][0])
    before = previous is not None and int(float(previous)) + 1 == first
    after = following is not None and int(float(following)) - 1 == last
    if (previous is not None and not before) or (following is not None and not after):
        return False
    # The next volume says nothing about a missed first chapter.
    if not before and first != 1:
        return False
    if after:
        return True
    # Nothing vouches for the last chapter. A long tail may hide another opening.
    pages = [page for _, page in sections]
    typical = statistics.median(b - a for a, b in zip(pages, pages[1:]))
    return (
        (before or volume == 1)
        and len(sections) > 2
        and count - pages[-1] <= typical * 1.6
    )


def resolve(
    count: int,
    answers: dict[int, str],
    *,
    series: str = "",
    expected: list[list[str]] | None = None,
    previous: str | None = None,
    following: str | None = None,
    volume: float | None = None,
) -> tuple[list[list], bool]:
    """Chapter openings, and whether independent evidence confirms every one.

    ``expected`` holds chapter lists from the catalogue or the printed contents.
    ``previous`` and ``following`` are the last and first chapters of the
    neighbouring volumes. Consecutive numbers alone cannot show that the first
    or last chapter was not missed. A chapter placed by its title alone is
    proposed, never certain.
    """
    headings = {
        page: heading
        for page, answer in answers.items()
        if 0 <= page < count and (heading := parse(answer))
    }
    # The number on a cover is the volume.
    if volume is not None and headings.get(0, {}).get("number") == f"{volume:g}":
        del headings[0]
    headings = _without_volume_number(headings, count, volume, previous)
    # Facing front pages with different numbers list chapters. They do not open any.
    listed = {
        q
        for page, heading in headings.items()
        for q in (page, page + 1)
        if page < 10
        and heading["number"] is not None
        and headings.get(page + 1, {}).get("number") not in (None, heading["number"])
    }
    headings = {p: h for p, h in headings.items() if p not in listed}
    # A series title or a slogan printed throughout the book is not a chapter.
    repeated: list[tuple[str, list[int]]] = []
    for page, heading in sorted(headings.items()):
        if heading["number"] is None and not heading["final"]:
            for title, pages in repeated:
                if _same(title, heading["title"]):
                    pages.append(page)
                    break
            else:
                repeated.append((heading["title"], [page]))
    name = _plain(series)
    for title, pages in repeated:
        plain = _plain(title)
        if (len(name) >= 4 and plain and (plain in name or name in plain)) or (
            len(pages) >= 6 and pages[-1] - pages[0] > count * 0.4
        ):
            for page in pages:
                del headings[page]

    numbered: dict[str, list[int]] = {}
    for page, heading in headings.items():
        if heading["number"] is not None and not heading["closing"]:
            numbered.setdefault(heading["number"], []).append(page)
    starts = {n: [g[0] for g in _groups(pages)] for n, pages in numbered.items()}
    titled = {p for p, h in headings.items() if h["title"]}

    known = [labels for labels in expected or [] if len(labels) > 1]
    best: tuple[tuple, list[list], bool] = ((-(10.0**6),), [], False)
    for labels in [*known, *(r for r in _runs(starts, previous) if r not in known)]:
        found = dict(_chain(labels, starts, titled))
        if not found:
            continue
        guessed = _fill_front(labels, found, headings, count)
        guessed |= _fill(labels, found, headings)
        sections = [[n, found[n]] for n in labels if n in found]
        if len(sections) < 2 or any(
            b[1] <= a[1] for a, b in zip(sections, sections[1:])
        ):
            continue
        missing = len(labels) - len(sections)
        stray = _unexplained(sections, headings, count)
        ambiguous = False
        for i, (label, page) in enumerate(sections):
            low = sections[i - 1][1] if i else -1
            high = sections[i + 1][1] if i + 1 < len(sections) else count
            ambiguous |= any(
                low < other < high
                and abs(other - page) > 3
                and not headings[other]["bare"]
                for other in starts.get(label, [])
            )
        numbers = [float(n) for n, _ in sections]
        consecutive = all(b - a == 1 for a, b in zip(numbers, numbers[1:]))
        confirmed = not _hole(sections, known, previous, following) and (
            labels in known or _continues(sections, count, previous, following, volume)
        )
        certain = (
            not missing
            and not guessed
            and not stray
            and not ambiguous
            and consecutive
            and confirmed
            and _plausible(sections, count)
        )
        # A listed chapter is known to exist. A number missing from a run is not.
        penalty = (2 if labels in known else 0.5) * missing
        score = (len(sections) - penalty - len(stray), labels in known)
        if (certain, score) > (best[2], best[0]):
            best = (score, sections, certain)
    return best[1], best[2]
