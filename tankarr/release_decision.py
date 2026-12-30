"""One decision path: may this release fill this missing item, and why not?

The volume hunt, the chapter search and Interactive Search used to answer
that with rules of their own. ``decide`` is the single answer: accepted or
refused, a score to rank the accepted ones by, and the reason in words.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from tankarr.quality_profile import QualityProfile, indexer_kind, term_pattern
from tankarr.release_kind import (
    BOOK_MIN_PAGES,
    ReleaseKind,
    classify_release,
    title_matches_release,
    without_publisher_prefix,
    without_title,
)
from tankarr.torrent_utils import (
    TRAILING_YEAR_PATTERN,
    bare_run_title,
    identity_text,
    is_bare_year,
    release_match_score,
)

DIGITAL_MARKER = re.compile(r"\(digital\)|\bdigital\b", re.I)
IDENTITY_WORD = re.compile(r"[a-z0-9]+", re.I)
GENERIC_PUBLISHER_WORDS = frozenset(
    {"comic", "comics", "edition", "media", "press", "publishing", "usa"}
)
PUBLISHER_TAG_WORDS = frozenset(
    {"comics", "press", "publishing", "publisher", "studios", "books"}
)
RELEASE_TAG = re.compile(r"\[([^\]]+)\]|\(([^)]+)\)")
UNVERIFIED_PUBLISHER = "release names an unverified publisher"
_KIND_NAMES = {
    "chapter": "a chapter",
    "volume": "a book",
    "pack": "a pack of books",
    "issues": "a pack of issues or chapters",
    "unknown": "an unnumbered file",
}


def decimal_number(value: object) -> Decimal | None:
    text = str(value if value is not None else "").strip()
    if not text:
        return None
    try:
        number = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


@dataclass(frozen=True)
class TitleRules:
    """What the operator asks of an automatic grab, beyond the right book.

    The global title rules bind Prowlarr releases only; the quality profile of
    a series binds everything that is grabbed for it.
    """

    required: tuple[re.Pattern[str], ...] = ()
    blocked: tuple[re.Pattern[str], ...] = ()
    preferred: tuple[re.Pattern[str], ...] = ()
    profile: QualityProfile | None = None

    @classmethod
    def from_settings(
        cls, settings: Any, profile: QualityProfile | None = None
    ) -> TitleRules:
        def patterns(key: str) -> tuple[re.Pattern[str], ...]:
            raw = getattr(settings, key, "") or ""
            terms = dict.fromkeys(term.strip().casefold() for term in raw.split(","))
            return tuple(term_pattern(term) for term in terms if term)

        return cls(
            patterns("prowlarr_required_terms"),
            patterns("prowlarr_blocked_terms"),
            patterns("prowlarr_preferred_terms"),
            profile,
        )

    def refusal(self, release: dict[str, Any]) -> str | None:
        if self.profile and (refusal := self.profile.refusal(indexer_kind(release))):
            return refusal
        if release.get("provider") != "prowlarr":
            return None
        title = str(release.get("title") or "").casefold()
        if any(term.search(title) for term in self.blocked):
            return "the name contains a blocked term"
        if not all(term.search(title) for term in self.required):
            return "the name lacks a required term"
        return None

    def apply(self, release: dict[str, Any]) -> dict[str, Any]:
        """The release with the scores that the ranking reads."""

        scores: dict[str, int] = {}
        if release.get("provider") == "prowlarr" and (
            self.required or self.blocked or self.preferred
        ):
            title = str(release.get("title") or "").casefold()
            scores["_preferred_terms"] = sum(
                bool(term.search(title)) for term in self.preferred
            )
        if self.profile:
            scores["_source_rank"] = len(self.profile.sources) - self.profile.position(
                indexer_kind(release)
            )
            scores["_preferred_terms"] = scores.get(
                "_preferred_terms", 0
            ) + self.profile.term_score(release.get("title"))
        return {**release, **scores} if scores else release


def automatic_candidates(
    results: list[dict[str, Any]],
    settings: Any,
    profile: QualityProfile | None = None,
) -> Iterator[dict[str, Any]]:
    """The results an automatic grab may choose from, with their scores."""

    rules = TitleRules.from_settings(settings, profile)
    for release in results:
        if rules.refusal(release) is None:
            yield rules.apply(release)


def rank_release(
    release: dict[str, Any], publisher: str | None
) -> tuple[int, int, int, int, int]:
    title = str(release.get("title") or "")
    protocol = str(release.get("protocol") or "torrent")
    usenet = protocol == "usenet"
    direct = protocol == "http"
    digital = bool(DIGITAL_MARKER.search(title))
    from_publisher = bool(publisher and publisher.casefold() in title.casefold())
    seeders = int(release.get("seeders") or 0)
    if not usenet and not direct and seeders <= 0:
        return (-1, 0, 0, 0, 0)  # a dead torrent is never a candidate
    indexer_priority = int(release.get("indexer_priority") or 50)
    return (
        # A quality profile replaces the built-in preference for Usenet.
        int(release.get("_source_rank", 2 if usenet else 1)),
        int(release.get("_preferred_terms", 0)),
        int(digital) + int(from_publisher),
        -indexer_priority,
        seeders,
    )


def _undownloadable(release: dict[str, Any]) -> bool:
    """A torrent nobody seeds cannot be grabbed, so it is not a question."""

    if str(release.get("protocol") or "torrent") in {"usenet", "http"}:
        return False
    return int(release.get("seeders") or 0) <= 0


def _publisher_conflict_reason(release_title: str, publishers: list[str]) -> str | None:
    if not publishers:
        return None
    known_words = {
        word
        for publisher in publishers
        for word in IDENTITY_WORD.findall(publisher.casefold())
        if len(word) > 2 and word not in GENERIC_PUBLISHER_WORDS
    }
    for match in RELEASE_TAG.finditer(release_title):
        tag_words = set(IDENTITY_WORD.findall((match[1] or match[2]).casefold()))
        distinctive = tag_words - PUBLISHER_TAG_WORDS - GENERIC_PUBLISHER_WORDS
        if (
            tag_words & PUBLISHER_TAG_WORDS
            and distinctive
            and not tag_words & known_words
        ):
            return UNVERIFIED_PUBLISHER
    return None


def _identity_review_reason(
    title: str,
    release_title: str,
    publishers: list[str],
    creators: tuple[str, ...] | list[str] = (),
) -> str | None:
    words = IDENTITY_WORD.findall(identity_text(title).casefold())
    if not words:
        return "missing work title"
    # A book can lead with the correct title and still be a different work.
    # Bracketed publisher names are explicit edition evidence; a conflicting
    # one must not be overridden by a title match or a numbered family.
    conflict = _publisher_conflict_reason(release_title, publishers)
    if conflict:
        return conflict
    # A multiword title inside a different work's name can be a subtitle:
    # "The Witcher v08 - Wild Animals" is not the two-book Wild Animals.
    if len(words) > 1 and _title_leads(title, release_title):
        return None
    original = "".join(character for character in title if character.isalnum())
    if len(words) == 1 and original.isupper() and len(original) <= 5:
        return None
    release_words = set(IDENTITY_WORD.findall(identity_text(release_title).casefold()))
    # The author's name in the release is as good as the publisher's:
    # "Dominion Tank Police masamune shirow" is Shirow's Dominion.
    for creator in creators:
        evidence = {
            word
            for word in IDENTITY_WORD.findall(str(creator).casefold())
            if len(word) > 3
        }
        if evidence and evidence & release_words:
            return None
    for publisher in publishers:
        evidence = {
            word
            for word in IDENTITY_WORD.findall(publisher.casefold())
            if len(word) > 2 and word not in GENERIC_PUBLISHER_WORDS
        }
        if evidence & release_words:
            return None
    return (
        "single-word title without publisher corroboration"
        if len(words) == 1
        else "title occurs within another work without publisher or creator corroboration"
    )


def family_corroborates(
    title: str,
    results: list[dict[str, Any]],
    volume_count: int | None,
    publishers: list[str],
) -> bool:
    """Whether the indexers' own run of books vouches for a one-word title.

    "Mars v01 [2019] [Digital]" alone could be any Mars. Fifteen releases
    "Mars v01".."Mars v15" for a fifteen-volume work are the work: no other
    title produces a numbered family that fits the edition. Anything that
    merely contains the word never leads with it and is not counted.
    """

    if not volume_count or volume_count < 3:
        return False
    numbers: set[int] = set()
    for release in results:
        name = str(release.get("title") or "")
        if _publisher_conflict_reason(name, publishers):
            continue
        if not _title_leads(title, name) or not title_matches_release(
            title, name, book=True
        ):
            continue
        kind = classify_release(
            title=name, size_bytes=release.get("size_bytes"), work_title=title
        )
        if kind.kind == "pack":
            numbers.update(int(value) for value in kind.volumes)
        elif kind.kind == "volume" and str(kind.volume or "").isdigit():
            numbers.add(int(str(kind.volume)))
    numbers = {number for number in numbers if 1 <= number <= volume_count}
    return len(numbers) >= max(3, -(-volume_count * 6 // 10))


def _title_leads(title: str, release_title: str) -> bool:
    """Whether the release title begins with the work's title as a word."""

    words = IDENTITY_WORD.findall(identity_text(title).casefold())
    if not words:
        return False
    # Release names often open with a group tag ("[Group] And v01") or a
    # publisher ("BOOM.Studios-Series.Vol.03"); a title that itself ends in
    # "Comics" or "Press" is tried as it stands first.
    for name in dict.fromkeys([release_title, without_publisher_prefix(release_title)]):
        text = re.sub(
            r"^\s*(\[[^\]]*\]\s*|\([^)]*\)\s*)+",
            "",
            identity_text(name).casefold(),
        )
        if IDENTITY_WORD.findall(text)[: len(words)] == words:
            return True
    return False


@dataclass(frozen=True)
class Wanted:
    """One missing book or chapter of a work, and what is known of the work."""

    title: str
    volume: int | None = None
    chapter: str | None = None
    publishers: tuple[str, ...] = ()
    creators: tuple[str, ...] = ()
    single_volume: bool = False
    volume_count: int | None = None
    #: Every missing book, which is what tells a useful pack from a wasteful one.
    wanted_volumes: frozenset[int] = frozenset()
    #: Whether the pool this release came from vouches for the title.
    family_corroborated: bool = False
    #: A comic is numbered by issue, and the year the run began tells it from
    #: the other runs of the same title.
    comic: bool = False
    year: int | None = None
    #: What the other releases of the same search say of the run (run_clues).
    clues: RunClues = field(default_factory=lambda: RunClues(), hash=False)
    #: The date the catalogue gives the issues of exactly this run.
    issue_dates: Mapping[Decimal, str] = field(default_factory=dict, hash=False)
    #: The dates of the same issues in other runs of this title and year.
    rival_dates: Mapping[Decimal, tuple[str, ...]] = field(
        default_factory=dict, hash=False
    )
    #: Other names of a comic: "TMNT" beside "Teenage Mutant Ninja Turtles".
    aliases: tuple[str, ...] = ()
    #: The run is one issue, which releases often do not number.
    one_shot: bool = False
    #: The "issues" of the run are books that collect another run.
    collected: bool = False


@dataclass(frozen=True)
class Decision:
    """What the rules say of one release for one wanted item, and why."""

    accepted: bool
    reasons: tuple[str, ...]
    score: tuple[int, ...] = ()
    #: A near-miss: the note to file for it, and its answer when the rules
    #: already settle it.
    review: str | None = None
    resolution: str | None = None
    #: The issue a release numbered as a book ("Asterix v01") is to be filed as.
    issue: str | None = None


def _reject(reason: str) -> Decision:
    return Decision(False, (reason,))


def _review(release: dict[str, Any], reason: str) -> Decision:
    """A near-miss, answered here when it cannot be acted on."""

    if _undownloadable(release):
        reason = f"{reason}; no seeders"
        return Decision(False, (reason,), review=reason, resolution="rejected")
    return Decision(False, (reason,), review=reason)


def decide(release: dict[str, Any], wanted: Wanted) -> Decision:
    """The one answer to "may this release be taken for this slot?"

    Every automatic path asks here, so a release is accepted or refused for
    the same reasons wherever it came from. Nothing is changed or recorded.
    """

    if wanted.aliases:
        # The first title is the catalogue's own: its refusal reads best,
        # unless another name got as far as a near-miss.
        refusal: Decision | None = None
        for title in (wanted.title, *wanted.aliases):
            decision = decide(release, replace(wanted, title=title, aliases=()))
            if decision.accepted:
                return decision
            if refusal is None or (decision.review and not refusal.review):
                refusal = decision
        assert refusal is not None
        return refusal
    job = release.get("download")
    if job and not job.get("retryable"):
        return _reject("already grabbed or being grabbed")
    if release.get("blocklisted"):
        # Failed before; only the operator grabs it again.
        return _reject("blocklisted after an earlier failure")
    if release.get("dropped"):
        return _reject("dropped from the waiting releases")
    if wanted.chapter is not None:
        if wanted.comic and wanted.collected:
            return _decide_collected(release, wanted)
        if wanted.comic:
            return _decide_issue(release, wanted)
        return _decide_chapter(release, wanted)
    return _decide_volume(release, wanted)


def _decide_chapter(release: dict[str, Any], wanted: Wanted) -> Decision:
    number = decimal_number(wanted.chapter)
    if number is None:
        return _reject("the slot has no chapter number to search for")
    name = str(release.get("title") or "")
    kind = classify_release(
        title=name,
        pages=release.get("pages"),
        size_bytes=release.get("size_bytes"),
        work_title=wanted.title,
    )
    if kind.kind != "chapter":
        return _reject(_kind_refusal(kind, "a chapter"))
    offered = decimal_number(kind.chapter) or decimal_number(release.get("chapter"))
    if offered != number:
        return _reject(
            f"chapter {offered}, not chapter {number}"
            if offered is not None
            else "names no chapter number"
        )
    if not _names_the_work(wanted.title, name):
        return _reject("another work's name")
    identity = _identity_review_reason(wanted.title, name, list(wanted.publishers))
    if identity:
        return Decision(False, (identity,), review=identity)
    return _ranked(release, wanted, f"chapter {number}")


# What may follow the title in the name of a single issue: the year or volume
# of the run, then the number. A range or a second number is a pack, or a
# title that ends in a number ("Spider-Man 2099 001").
_ISSUE_AFTER_TITLE = re.compile(
    r"[\s._:-]*(?:\((?P<run>(?:19|20)\d{2})\)[\s._-]*)?"
    r"(?:v(?:ol(?:ume)?)?[\s._]*(?P<mark>\d+)[\s._-]+)?"
    # "No 5", "nr 5", "n.5" and "n°5", and the "prog 2100" of 2000 AD.
    r"(?P<sign>\#|issue[\s._]*\#?|(?:no|nr|prog)(?![^\W\d_])\.?|n[.°])?[\s._]*"
    r"(?P<number>\d{1,4}(?:\.\d{1,2})?)(?![\d])"
    r"(?!\s*(?:[-–&+,]|to\b)\s*\#?\d)(?![\s._]*and[\s._]+\#?\d)"
    # "100-Page Giant 001" counts pages; the issue is the other number.
    r"(?![-–]pages?\b)"
    r"(?![\s._]+pages?[\s._]+(?:giant|super|spectacular|special|annual)\b)"
    r"(?![\s._]+(?!(?:19|20)\d{2}(?!\d))\d)(?![a-z])",
    re.IGNORECASE,
)
_LEADING_TAGS = re.compile(r"^\s*(?:(?:\[[^\]]*\]|\([^)]*\))\s*)+")
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")
# From this size on a file without a number is a book. A numbered one is not:
# an anniversary issue of a hundred and fifty pages takes 230 MiB.
_BOOK_BYTES = 160 * 1024 * 1024
# Few single issues are larger than this, and an omnibus is. A raw scan of a
# thick old comic is as well, so the size alone only asks.
_MAX_ISSUE_BYTES = 400 * 1024 * 1024
_MAX_ISSUE_PAGES = 2 * BOOK_MIN_PAGES
# Below the first size nothing holds the pages of an issue. Below the second it
# is a cover, or an issue in a format that packs well (WebP, AVIF). Below the
# third a release named after a variant is a post of that one cover, and any
# other is a last resort: digital issues are several times as large.
_LEAST_BYTES = 1024 * 1024
_MIN_ISSUE_BYTES = 3 * 1024 * 1024
_SMALL_ISSUE_BYTES = 10 * 1024 * 1024
# "(Skottie Young Variant)", "(VC - Jim Lee)". A whole issue with its variant
# covers can say so as well; the size tells them apart.
_VARIANT_COVER = re.compile(r"\bvariants?\b|[\[(]\s*VC\b", re.IGNORECASE)
# "(15 covers)" on a whole issue counts them; on a tiny file they are all it has.
_COVERS = re.compile(r"\bcovers?\b", re.IGNORECASE)
_PREVIEW = re.compile(r"\b(?:previews?|ashcan|sampler)\b", re.IGNORECASE)
# The same issue in a version of its own: taken when nothing else is there.
_OTHER_VERSION = re.compile(
    r"\bdirectors?\s?(?:['’]?\s?s)?[\s._-]+cut\b|\b(?:facsimile|noir|unlettered"
    r"|sketch(?:book)?|annotated|mobile|sd)\b",
    re.IGNORECASE,
)


def _title_lead(title: str) -> re.Pattern[str] | None:
    """Matches the title at the start of a release name.

    Releases drop a "The", spell "&" as "and" or leave it out, and write "vs."
    in every way there is.
    """

    words = re.findall(
        r"[^\W_]+", identity_text(title.replace(" + ", " & ")).casefold()
    )
    plus = " + " in title
    if words[:1] == ["the"] and len(words) > 1:
        words = words[1:]
    if not words:
        return None
    parts = [
        # "The Wicked 2B The Divine": a "+" that was escaped for a link.
        f"(?:{'(?:and|2b|plus)' if plus and word == 'and' else word}[\\W_]*)?"
        if word in {"and", "the"} and 0 < place < len(words) - 1
        else ("(?:vs|versus)" if word in {"vs", "versus"} else re.escape(word))
        + (r"[\W_]*" if place < len(words) - 1 else "")
        for place, word in enumerate(words)
    ]
    return re.compile(
        r"\s*(?:the[\s._-]+)?" + "".join(parts) + r"(?![^\W_])", re.IGNORECASE
    )


def _after_title(title: str, name: str) -> Iterator[tuple[str, int]]:
    """The release name, and where in it the title that opens it ends."""

    lead = _title_lead(title)
    if lead is None:
        return
    for text in dict.fromkeys([name, without_publisher_prefix(name)]):
        text = _LEADING_TAGS.sub("", identity_text(text))
        if (opening := lead.match(text)) is not None:
            yield text, opening.end()


def _numbered(title: str, name: str) -> tuple[str, re.Match[str]] | None:
    """The release name that opens with the title, and its issue number."""

    for text, end in _after_title(title, name):
        if (found := _ISSUE_AFTER_TITLE.match(text, end)) is not None:
            return text, found
    return None


def _issue_of_release(
    title: str, name: str, known: Iterable[Decimal] = ()
) -> tuple[Decimal, int | None, int | None] | None:
    """(number, year of the run, year of the issue) named by a release.

    The title must open the name: "Absolute Batman 012" is not Batman, and
    "Batman Beyond 012" and "Batman Annual 001" are not either, because no
    number follows "Batman". A bare year is no number either; ``known`` are
    the issues of the run, for one that did get that far.
    """

    if (numbered := _numbered(title, name)) is None:
        return None
    name, found = numbered
    dated = _YEAR.search(name, found.end())
    number = Decimal(found["number"])
    if not found["sign"] and is_bare_year(number, known, rest=name[found.end() :]):
        return None
    return (
        number,
        int(found["run"]) if found["run"] else None,
        int(dated.group()) if dated else None,
    )


# What may follow the title of a one-shot that carries no number: a tag, a year,
# or nothing. "Batman - The Killing Joke - The Deluxe Edition" goes on.
_ONE_SHOT_AFTER_TITLE = re.compile(
    r"[\s._-]*(?:$|[\[(]|(?:19|20)\d{2}(?!\d)|(?:digital|c2c|webrip|one[\s._-]?shot)\b)",
    re.IGNORECASE,
)


def _one_shot_of_release(
    title: str, name: str
) -> tuple[Decimal, int | None, int | None] | None:
    """The same for a run of one issue, whose releases often give no number."""

    for text, end in _after_title(title, name):
        if _ONE_SHOT_AFTER_TITLE.match(text, end):
            dated = _YEAR.search(text, end)
            return Decimal(1), None, int(dated.group()) if dated else None
    return None


def _read_issue(
    title: str, name: str, *, one_shot: bool, known: Iterable[Decimal] = ()
) -> tuple[Decimal, int | None, int | None] | None:
    """The one reading of the issue that a release or file name gives.

    The search and the import both use it: a name read in two ways is grabbed
    for one issue and filed as another, and then grabbed again.
    """

    if one_shot:
        known = {Decimal(1), *known}
    found = _issue_of_release(title, name, known)
    if found is None and one_shot:
        # "The Killing Joke 1988" ends in its year, not in issue 1988.
        found = _one_shot_of_release(title, name)
    return found


def issue_number_in_name(
    titles: Iterable[str],
    year: int | None,
    name: str,
    *,
    one_shot: bool = False,
    known: Iterable[Decimal] = (),
) -> str | None:
    """The one issue a file or release name gives, read as the search reads it.

    "Jumbo Comics 105 November 1947" is issue 105 and "Jumbo Comics 091
    1946.09" issue 91: the date after the number is not a volume. A name that
    does not open with a title of the series, or that holds a range or only a
    year, is None. The only issue of a ``one_shot`` needs no number.
    """

    known = frozenset(known)
    for item in titles:
        title, _began = _run_of(str(item or ""), year)
        if not title.strip():
            continue
        found = _read_issue(title, name, one_shot=one_shot, known=known)
        if found is not None:
            # normalize() writes 100 as 1E+2; "f" spells it out again.
            return format(found[0].normalize(), "f")
    return None


def _decide_issue(release: dict[str, Any], wanted: Wanted) -> Decision:
    """Whether a release is this issue of this run of a comic.

    Runs restart: Batman #12 exists for 1942, 2012 and 2016 under one title.
    The year in the release name tells them apart. A year before the run began
    is another run. No year is a question. So is a year in which this issue did
    not come out: the date the catalogue gives it decides, because the next run
    can begin within months (Howard the Duck in 2015 and in 2016). Without a
    date the pace of a monthly comic is all there is to go by.
    """

    number = decimal_number(wanted.chapter)
    if number is None:
        return _reject("the slot has no issue number to search for")
    name = str(release.get("title") or "")
    kind = classify_release(title=name, work_title=wanted.title)
    if kind.kind in {"rejected", "pack", "issues"}:
        return _reject(_kind_refusal(kind, "an issue"))
    title, began = _run_of(wanted.title, wanted.year)
    found = _read_issue(
        title,
        name,
        one_shot=wanted.one_shot,
        known={number, *wanted.issue_dates},
    )
    if found is None:
        return _decide_album(release, wanted, title, began, number)
    offered, run, dated = found
    if offered != number:
        return _reject(f"issue {offered}, not issue {number}")
    if int(release.get("pages") or 0) >= _MAX_ISSUE_PAGES and not wanted.one_shot:
        return _reject("not an issue: book-sized")
    tags = without_title(name, title)
    if not wanted.one_shot and _COLLECTED_MARK.search(tags):
        return _reject("a collected edition, not a single issue")
    size = int(release.get("size_bytes") or 0)
    variant = bool(_VARIANT_COVER.search(tags))
    if _PREVIEW.search(tags):
        return _reject("a preview, not the whole issue")
    if (
        0
        < size
        < (
            _SMALL_ISSUE_BYTES
            if variant
            else _MIN_ISSUE_BYTES
            if _COVERS.search(tags)
            else 0
        )
    ):
        return _reject("only a cover, not the pages")
    if 0 < size < _LEAST_BYTES:
        return _reject(_TOO_SMALL)
    first = _sold_from(number, began, wanted)
    review: str | None
    if began is None:
        review = _identity_review_reason(title, name, list(wanted.publishers))
    elif run is None and dated is None:
        review = "release does not say which run of the title it belongs to"
    elif (
        run not in {None, began, _first_year(began, wanted)}
        or (dated or began) < min(began, first)
        or _marks_another_run(title, name, number, wanted)
    ):
        return _reject(f"another run of the title, not the one of {began}")
    else:
        # A year of a monthly is twelve numbers; a year of an annual is one.
        per_year = 1 if _is_annual(title) else 12
        review = _date_question(number, dated, began, wanted, per_year)
        if review is None and wanted.rival_dates:
            review = _rival_question(title, name, number, dated or began, wanted)
        if review is None:
            review = _publisher_conflict_reason(name, list(wanted.publishers))
    if 0 < size < _MIN_ISSUE_BYTES or size >= _MAX_ISSUE_BYTES:
        # Unusual, but the title, the number and the year fit: ask. With
        # another doubt on top it is the cover or the book that it looks like.
        unusual = _TOO_SMALL if size < _MIN_ISSUE_BYTES else "book-sized for an issue"
        if review or began is None:
            return _reject(unusual)
        review = unusual
    if review is None and not wanted.one_shot and _HARDCOVER.search(tags):
        review = "a hardcover with the number of this issue"
    if review:
        return _review(release, review)
    plain = not (
        variant or 0 < size < _SMALL_ISSUE_BYTES or _OTHER_VERSION.search(tags)
    )
    return _ranked(release, wanted, f"issue {number}", lead=(int(plain),))


# How a collected edition is numbered: "v01", "Vol. 1", "TPB 1", "Book One".
_BOOK_AFTER_TITLE = re.compile(
    r"[\s._:-]*(?:\((?P<run>(?:19|20)\d{2})\)[\s._-]*)?"
    r"(?:(?:v|vols?|volume|tpb|hc|book)[\s._]*\#?(?P<number>\d{1,3})(?!\d)"
    # "v04.2018" is book 4 of 2018, and "v04.5" is no book.
    r"(?!\.\d{1,3}(?!\d))"
    # "Hawkeye v4 001" is an issue of the fourth run, not its fourth book.
    r"(?!\s*[-–]\s*(?!(?:19|20)\d{2}(?!\d))(?:v|vol)?\.?\s*\d)(?![\s._-]+\#?\d{1,3}(?!\d))(?![a-z]))",
    re.IGNORECASE,
)
_BOOK_MARK = re.compile(
    r"\b(?:tpb|hc|hard\s?cover|trade paperback|collected)\b", re.IGNORECASE
)
# European albums are published in hardcover, one story to a book, and the
# catalogue lists them as issues. The other marks always mean a collection.
_HARDCOVER = re.compile(r"\b(?:hc|hard\s?cover)\b", re.IGNORECASE)
_COLLECTED_MARK = re.compile(r"\b(?:tpb|trade paperback|collected)\b", re.IGNORECASE)
_TOO_SMALL = "too small to hold the pages of an issue"
_BOOK_MARK_AFTER_TITLE = re.compile(rf"[\s._:-]*{_BOOK_MARK.pattern}", re.IGNORECASE)


def _book_in_name(title: str, name: str) -> tuple[re.Match[str], int | None] | None:
    """The book number after the title in a release name, and the year after it."""

    for text, end in _after_title(title, name):
        if (found := _BOOK_AFTER_TITLE.match(text, end)) is not None:
            year = _YEAR.search(text, found.end())
            return found, int(year.group()) if year else None
    return None


def _decide_album(
    release: dict[str, Any],
    wanted: Wanted,
    title: str,
    began: int | None,
    number: Decimal,
) -> Decision:
    """Whether a release numbered as a book is this issue all the same.

    "Asterix v01 - Asterix the Gaul" is what the catalogue lists as issue 1,
    and "Batman v01 - I Am Gotham" collects the first six. The name cannot tell
    them apart: the series has to look like a line of albums, and even then it
    is a question.
    """

    unnamed = "does not name one issue of this work"
    name = str(release.get("title") or "")
    book = _book_in_name(title, name)
    if book is None or not (
        wanted.clues.books_only or _published_as_albums(wanted.issue_dates)
    ):
        return _reject(unnamed)
    found, dated = book
    if Decimal(found["number"]) != number:
        return _reject(f"book {found['number']}, not issue {number}")
    tags = without_title(name, title)
    if _COLLECTED_MARK.search(tags) or _PREVIEW.search(tags):
        return _reject(unnamed)
    if 0 < int(release.get("size_bytes") or 0) < _MIN_ISSUE_BYTES:
        return _reject(_TOO_SMALL)
    run = int(found["run"]) if found["run"] else None
    if began is not None and (
        run not in {None, began, _first_year(began, wanted)}
        or (dated or began) < began - 1
    ):
        return _reject(f"another run of the title, not the one of {began}")
    decision = _review(
        release, "numbered as a book: the album of this number, or a collection"
    )
    return replace(decision, issue=wanted.chapter)


#: From this many days between two numbers on, a series is no periodical.
_ALBUM_DAYS = 150


def _published_as_albums(dates: Mapping[Decimal, str]) -> bool:
    """Whether the catalogue dates the issues as far apart as albums are.

    A new edition of a whole line can also be dated on one day.
    """

    known: dict[Decimal, date] = {}
    exact = True
    for number, text in dates.items():
        found = re.match(r"((?:19|20)\d{2})(?:-(\d{2}))?(?:-(\d{2}))?", str(text or ""))
        if found is None or number < 1:
            continue
        exact = exact and found[2] is not None
        try:
            known[number] = date(int(found[1]), int(found[2] or 7), int(found[3] or 1))
        except ValueError:
            continue
    if len(known) < 3:
        return False
    first, last = min(known), max(known)
    days = abs((known[last] - known[first]).days) / float(last - first)
    return days >= _ALBUM_DAYS or (exact and days < 3)


def _decide_collected(release: dict[str, Any], wanted: Wanted) -> Decision:
    """Whether a release is this book of a run that collects another one.

    "Absolute Batman" is a monthly from 2024 and a line of books from 2025. Its
    second book is "Absolute Batman v02", and never "Absolute Batman 002".
    """

    number = decimal_number(wanted.chapter)
    if number is None:
        return _reject("the slot has no book number to search for")
    name = str(release.get("title") or "")
    kind = classify_release(title=name, work_title=wanted.title)
    if kind.kind in {"rejected", "pack", "issues"}:
        return _reject(_kind_refusal(kind, "a book"))
    title, began = _run_of(wanted.title, wanted.year)
    size = int(release.get("size_bytes") or 0)
    for text, end in _after_title(title, name):
        if (found := _BOOK_AFTER_TITLE.match(text, end)) is not None:
            offered = Decimal(found["number"])
            run = int(found["run"]) if found["run"] else None
            end = found.end()
            break
        # A single collected edition has no number, but says what it is.
        if (
            wanted.one_shot
            and (
                _ONE_SHOT_AFTER_TITLE.match(text, end)
                or _BOOK_MARK_AFTER_TITLE.match(text, end)
            )
            and (_BOOK_MARK.search(text, end) or size >= _BOOK_BYTES)
        ):
            offered, run = Decimal(1), None
            break
    else:
        if _issue_of_release(title, name) is not None:
            return _reject("a single issue, not the collected edition")
        return _reject("does not name a book of this work")
    if offered != number:
        return _reject(f"book {offered}, not book {number}")
    if 0 < size < _SMALL_ISSUE_BYTES:
        return _reject("too small to hold the pages of a book")
    year = _YEAR.search(text, end)
    dated = int(year.group()) if year else None
    review: str | None = None
    if run is None and dated is None:
        review = "release does not say which run of the title it belongs to"
    elif began is not None:
        if run not in {None, began, _first_year(began, wanted)}:
            return _reject(f"another run of the title, not the one of {began}")
        # Books come out about twice a year. A first book can be dated before
        # the year the catalogue gives the run.
        review = _date_question(number, dated, began, wanted, 2)
        if review is None and dated is not None and dated < began - 1:
            return _reject(f"another run of the title, not the one of {began}")
    review = review or _publisher_conflict_reason(name, list(wanted.publishers))
    if review:
        return _review(release, review)
    return _ranked(release, wanted, f"book {number}")


def _date_question(
    number: Decimal, dated: int | None, began: int, wanted: Wanted, per_year: int
) -> str | None:
    """Why the year in the release name may be that of another run, if so."""

    if dated is None:
        return None  # the year of the run itself is in the name
    first, last = _release_years(wanted.issue_dates.get(number))
    listed = last is not None
    after: int | None = last
    if last is None:
        # An issue without a date of its own came out between its neighbours.
        first, last = _neighbour_years(number, wanted.issue_dates)
        after = last
        listed = first is not None and last is not None
    if first is not None and dated < first:
        return "release is dated before this issue came out"
    if not listed:
        if number in wanted.clues.slow:
            per_year = min(per_year, 4)
        due = began + 1 + int(number) // per_year
        last = due if last is None else min(due, last)
        later_run = wanted.clues.later_run
        if (
            later_run is not None
            and dated >= later_run
            or dated > wanted.clues.first_dated.get(number, dated)
        ):
            return "a later run of the title had begun when this release came out"
    if dated > max(last or began, began) and not (
        after is None and _in_slow_run(number, dated, began, wanted)
    ):
        return "release is dated long after this issue was due"
    return None


#: How many years of a run have to be seen before its pace is believed.
_PACE_YEARS = 4


def _in_slow_run(number: Decimal, dated: int, began: int, wanted: Wanted) -> bool:
    """Whether the issues before this one show a run slow enough to reach it now.

    Issue 12 of "Optic Nerve" came sixteen years after the first. The earlier
    numbers say so, in the catalogue or in the names of the releases: they
    start with the run, go up year by year without a hole, and are few to a
    year. A relaunch does not look like that: its numbers begin again, or come
    after a silence longer than any before.
    """

    years = {
        key: year for key, year in wanted.clues.first_dated.items() if key < number
    }
    for key, listed in wanted.issue_dates.items():
        if key < number and (year := _release_years(listed)[1]) is not None:
            years[key] = year
    seen = [(key, years[key]) for key in sorted(years) if key >= 1]
    if len({year for _key, year in seen}) < _PACE_YEARS:
        return False
    if len(seen) * 3 < (int(number) - 1) * 2 or seen[0][1] > began + 1:
        return False
    steps = [later[1] - earlier[1] for earlier, later in zip(seen, seen[1:])]
    last, year = seen[-1]
    return (
        min(steps) >= 0
        and (year - began) * 3 >= last
        and 0 <= dated - year <= max(steps) + 1
    )


def _sold_from(number: Decimal, began: int | None, wanted: Wanted) -> int:
    """The first year that a release of this issue of the run may name.

    Comic Vine gives a run the year of its first cover, and that can be the
    year after: "Batman: Noel" of 2012 and the "Venom" of 2017 were both on
    sale in the year before. The date of the issue itself says so.
    """

    date = wanted.issue_dates.get(number)
    found = re.match(r"(?:19|20)\d{2}", str(date or ""))
    if began is None or found is None:
        return began or 0
    year = int(found.group())
    if wanted.one_shot and not _is_annual(wanted.title):
        year = _release_years(date)[0] or year
    # A run that is years older has a wrong date, or is another one.
    return year if year == began - 1 else began


def _first_year(began: int, wanted: Wanted) -> int:
    """The year the first issue was on sale, as "Venom (2016) 003" has it."""

    return min(
        (_sold_from(number, began, wanted) for number in wanted.issue_dates),
        default=began,
    )


def _is_annual(title: str) -> bool:
    return bare_run_title(title).casefold().endswith(" annual")


def _run_mark(title: str, name: str) -> int | None:
    """2 for "Spider-Gwen v2 001": the second run of the title."""

    numbered = _numbered(title, name)
    mark = numbered[1]["mark"] if numbered else None
    return int(mark) if mark else None


def _rival_order(number: Decimal, wanted: Wanted) -> str | None:
    """Whether this run is the "first" or the "last" of its name and year."""

    ours = str(wanted.issue_dates.get(number) or "")
    rivals = [str(date) for date in wanted.rival_dates.get(number, ())]
    if not rivals or not all(len(date) >= 7 for date in (ours, *rivals)):
        return None
    if ours < min(rivals):
        return "first"
    return "last" if ours > max(rivals) else None


def _marks_another_run(title: str, name: str, number: Decimal, wanted: Wanted) -> bool:
    """Whether "v2" in the name is a later run than this one of the same year."""

    return (_run_mark(title, name) or 1) > 1 and _rival_order(number, wanted) == "first"


def search_years(
    chapter: str | None,
    title: str,
    year: int | None,
    issue_dates: Mapping[Decimal, str],
) -> tuple[int, ...]:
    """The years a release of this issue may name, the likeliest first."""

    number = decimal_number(chapter)
    if number is None:
        return ()
    if (date := issue_dates.get(number)) and (found := _YEAR.search(str(date))):
        sold = int(found.group())
        return tuple(dict.fromkeys([sold, *filter(None, _release_years(date))]))
    first, last = _neighbour_years(number, issue_dates)
    if first is not None and last is not None and 0 <= last - first <= 1:
        return tuple(dict.fromkeys([first, last]))
    _name, began = _run_of(title, year)
    if began is None:
        return ()
    # Without dates: a run comes out once or twice a month.
    issues = max(int(number) - 1, 0)
    return tuple(dict.fromkeys([began + issues // 12, began + issues // 24]))


def _rival_question(
    title: str, name: str, number: Decimal, dated: int, wanted: Wanted
) -> str | None:
    if (_run_mark(title, name) or 1) > 1 and _rival_order(number, wanted) == "last":
        return None  # "v2" is the later run
    for rival in wanted.rival_dates.get(number, ()):
        first, last = _release_years(rival)
        if first is None or last is None or first <= dated <= last:
            return "two runs of the title have this issue in that year"
    return None


def _neighbour_years(
    number: Decimal, dates: Mapping[Decimal, str]
) -> tuple[int | None, int | None]:
    """The years between which the issues before and after this one lie."""

    before = [_release_years(date)[0] for key, date in dates.items() if key < number]
    after = [_release_years(date)[1] for key, date in dates.items() if key > number]
    return (
        max((year for year in before if year is not None), default=None),
        min((year for year in after if year is not None), default=None),
    )


def _release_years(date: str | None) -> tuple[int | None, int | None]:
    """The years a release of an issue with this catalogue date may name.

    The cover date runs about two months ahead of the day of sale, and the
    catalogue gives one or the other. So an issue sold in the last quarter is
    often named after the next year, and one with a cover date in the first
    quarter after the year before.
    """

    found = re.match(r"((?:19|20)\d{2})(?:-(\d{2}))?", str(date or ""))
    if found is None:
        return None, None
    year, month = int(found[1]), int(found[2] or 0)
    return year - (month <= 3), year + (month >= 10)


def _run_of(title: str, year: int | None) -> tuple[str, int | None]:
    """The title without its year and its mark, and the year the run began."""

    full_title = " ".join(title.split())
    named_year = TRAILING_YEAR_PATTERN.search(full_title)
    return (
        bare_run_title(full_title),
        int(_YEAR.search(named_year.group()).group()) if named_year else year,
    )


#: The longest finished run that counts as a mini-series.
MINI_SERIES_ISSUES = 6


@dataclass(frozen=True)
class RunClues:
    """What the releases of one search tell about the runs of a title.

    They only matter for an issue the catalogue does not date.
    """

    #: The issues of a finished mini-series that may have come out late.
    slow: frozenset[Decimal] = frozenset()
    #: The year in which a later run of the title is seen to begin.
    later_run: int | None = None
    #: The first year that a release gives each issue of the run.
    first_dated: Mapping[Decimal, int] = field(default_factory=dict, hash=False)
    #: The search holds several numbered books of the title and no single issue.
    books_only: bool = False


def run_clues(
    results: list[dict[str, Any]],
    titles: Iterable[str],
    year: int | None,
    issue_count: int | None = None,
) -> RunClues:
    """Read the runs of a title from the numbers and years of its releases.

    "The Last Ronin" took from 2020 to 2022 for five issues, so a finished
    mini-series may be slow. A longer title is more often restarted within
    that time (Black Cat in 2019 and in 2020), and where the search also holds
    the number dated in time, a later one is the next run.

    Numbers only go up within a run. A search that holds "Harbor 002 (2015)"
    and "Harbor 001 (2016)" shows that the title was restarted in 2016.
    """

    titles = list(titles)
    seen: set[tuple[Decimal, int]] = set()
    in_time: set[Decimal] = set()
    for title, began in {_run_of(item, year) for item in titles}:
        if began is None:
            continue
        for release in results:
            found = _issue_of_release(title, str(release.get("title") or ""))
            if found is None:
                continue
            number, run, dated = found
            if (run or began) == began and (dated or 0) >= began:
                seen.add((number, int(dated or 0)))
                if (dated or 0) <= began + 1:
                    in_time.add(number)
    first_dated: dict[Decimal, int] = {}
    for number, dated in seen:
        first_dated[number] = min(dated, first_dated.get(number, dated))
    later_run: int | None = None
    highest: dict[int, Decimal] = {}
    for number, dated in seen:
        highest[dated] = max(number, highest.get(dated, number))
    for number, dated in seen:
        if any(top > number for when, top in highest.items() if when < dated):
            later_run = min(dated, later_run or dated)
    slow: frozenset[Decimal] = frozenset()
    if issue_count is not None and 0 < issue_count <= MINI_SERIES_ISSUES:
        slow = frozenset(map(Decimal, range(issue_count + 1))) - in_time
    names = {_run_of(item, year)[0] for item in titles}
    return RunClues(slow, later_run, first_dated, _only_books(results, names))


def _only_books(results: list[dict[str, Any]], titles: Iterable[str]) -> bool:
    books: set[str] = set()
    for title in titles:
        for release in results:
            name = str(release.get("title") or "")
            if (found := _book_in_name(title, name)) is not None:
                books.add(found[0]["number"].lstrip("0"))
            elif _issue_of_release(title, name) and not _BOOK_MARK.search(name):
                return False
    return len(books) > 1


def _decide_volume(release: dict[str, Any], wanted: Wanted) -> Decision:
    volume = wanted.volume
    name = str(release.get("title") or "")
    identity = _identity_review_reason(
        wanted.title, name, list(wanted.publishers), wanted.creators
    )
    if identity and not _title_leads(wanted.title, name):
        # "And": every release on earth contains the word. Without the
        # publisher, only a release that *starts* with the title can be
        # the work; the rest ("Queen of Mars", "Biker Mice from Mars")
        # are other works and not even a question, family or no family.
        return _reject(identity)
    kind = classify_release(
        title=name, size_bytes=release.get("size_bytes"), work_title=wanted.title
    )
    if kind.kind in {"rejected", "chapter", "issues"}:
        return _reject(_kind_refusal(kind, "a book"))
    if kind.kind == "pack":
        if volume not in kind.volumes:
            return _reject(
                f"volumes {kind.volumes[0]}-{kind.volumes[-1]}, not volume {volume}"
            )
        # A pack is safe when it stays inside the work and is mostly what
        # the library is missing. One that runs past the work's last
        # volume, or that would mostly re-download owned books, is a
        # human's call.
        covered = set(kind.volumes)
        if wanted.volume_count is not None and any(
            number > wanted.volume_count for number in covered
        ):
            # Books past the work's last volume mean this is another work
            # (or several bundled together), not a doubtful match. Keep it
            # as history and never spend the operator's attention on it.
            reason = (
                f"pack of {len(covered)} volumes beyond the work's "
                f"{wanted.volume_count}"
            )
            return Decision(False, (reason,), review=reason, resolution="rejected")
        if not wanted.wanted_volumes:
            reason = f"pack of {len(covered)} volumes, none of them missing"
            return Decision(False, (reason,), review=reason, resolution="rejected")
        missing = covered & wanted.wanted_volumes
        if len(missing) / len(covered) < 0.5:
            # Inside the work, but mostly books already owned: whether that
            # is worth the download is a judgement, so it is offered.
            return _review(
                release,
                f"pack of {len(covered)} volumes, {len(missing)} of them missing",
            )
    else:
        hinted = str(kind.volume or release.get("volume") or "")
        # A one-book work is released without a volume number
        # ("Grass (2019) (Drawn&Quarterly) (Digital)"): no hint is fine
        # for volume 1, any other number is not.
        if hinted != str(volume) and not (
            wanted.single_volume
            and volume == 1
            and not hinted
            and not release.get("chapter")
        ):
            return _reject(
                f"volume {hinted}, not volume {volume}"
                if hinted
                else "names no volume number"
            )
    if not _names_the_work(wanted.title, name, wanted.creators, book=True):
        return _reject("another work's name")
    if identity and not (
        wanted.family_corroborated and identity != UNVERIFIED_PUBLISHER
    ):
        return _review(release, identity)
    # A single book beats a pack that happens to contain it.
    return _ranked(
        release,
        wanted,
        kind.evidence[0] if kind.kind == "pack" else f"volume {volume}",
        lead=(0 if kind.kind == "pack" else 1,),
    )


def _names_the_work(
    title: str, name: str, creators: tuple[str, ...] = (), *, book: bool = False
) -> bool:
    return release_match_score(title, name) >= 100 and title_matches_release(
        title, name, creators, book=book
    )


def _kind_refusal(kind: ReleaseKind, expected: str) -> str:
    evidence = f" ({kind.evidence[0]})" if kind.evidence else ""
    if kind.kind == "rejected":
        return kind.evidence[0]
    return f"not {expected}: looks like {_KIND_NAMES[kind.kind]}{evidence}"


def _ranked(
    release: dict[str, Any], wanted: Wanted, match: str, *, lead: tuple[int, ...] = ()
) -> Decision:
    score = max(
        (rank_release(release, name) for name in wanted.publishers),
        default=rank_release(release, None),
    )
    if score[0] < 0:
        return _reject("no seeders")
    return Decision(True, (f"matches {match}",), score=(*lead, *score))


def best_release(
    results: list[dict[str, Any]], wanted: Wanted
) -> tuple[dict[str, Any] | None, list[Decision]]:
    """The best accepted release; near-misses are noted on the results."""

    decisions = [decide(release, wanted) for release in results]
    best: tuple[tuple[int, ...], dict[str, Any]] | None = None
    for release, decision in zip(results, decisions, strict=True):
        if decision.review is not None:
            release["_review"] = decision.review
            if decision.issue is not None:
                release["_review_issue"] = decision.issue
            if decision.resolution is not None:
                release["_review_resolution"] = decision.resolution
        if decision.accepted and (best is None or decision.score > best[0]):
            best = (decision.score, release)
    return (best[1] if best else None), decisions


@dataclass(frozen=True)
class SeriesWanted:
    """Everything one series is missing, in the terms a release is judged by."""

    manga_id: str
    titles: tuple[str, ...]
    volumes: frozenset[int] = frozenset()
    chapters: frozenset[str] = frozenset()
    publishers: tuple[str, ...] = ()
    creators: tuple[str, ...] = ()
    volume_count: int | None = None
    #: The Complete volumes only setting: no chapter is taken on its own.
    volumes_only: bool = False
    profile: QualityProfile | None = None
    comic: bool = False
    year: int | None = None
    #: How many issues a comic has, once it has ended.
    issue_count: int | None = None
    #: The date the catalogue gives each issue of the run, by number.
    issue_dates: Mapping[Decimal, str] = field(default_factory=dict, hash=False)
    #: The dates of the same issues in other runs of this title and year.
    rival_dates: Mapping[Decimal, tuple[str, ...]] = field(
        default_factory=dict, hash=False
    )
    #: The run is one issue, which releases often do not number.
    one_shot: bool = False
    #: The "issues" of the run are books that collect another run.
    collected: bool = False

    def clues(self, results: list[dict[str, Any]]) -> RunClues:
        """What these releases tell about the runs of a comic."""

        if not self.comic:
            return RunClues()
        return run_clues(results, self.titles, self.year, self.issue_count)


def corroborated_titles(
    results: list[dict[str, Any]], series: SeriesWanted
) -> frozenset[str]:
    """The titles for which these results hold the work's own run of books."""

    return frozenset(
        title
        for title in series.titles
        if family_corroborates(
            title, results, series.volume_count, list(series.publishers)
        )
    )


def decide_slot(
    release: dict[str, Any],
    series: SeriesWanted,
    *,
    volume: int | None = None,
    chapter: str | None = None,
    corroborated: frozenset[str] = frozenset(),
    clues: RunClues | None = None,
) -> Decision:
    """Judge a release for one slot, by every title the series goes by."""

    if chapter is not None and series.volumes_only:
        return _reject("only complete volumes are downloaded")
    refusal: Decision | None = None
    for title in series.titles:
        decision = decide(
            release,
            Wanted(
                title=title,
                volume=volume,
                chapter=chapter,
                publishers=series.publishers,
                creators=series.creators,
                single_volume=series.volume_count == 1,
                volume_count=series.volume_count,
                wanted_volumes=series.volumes,
                family_corroborated=title in corroborated,
                comic=series.comic,
                year=series.year,
                clues=clues or RunClues(),
                issue_dates=series.issue_dates,
                rival_dates=series.rival_dates,
                one_shot=series.one_shot,
                collected=series.collected,
            ),
        )
        if decision.accepted:
            return decision
        # The first title is the catalogue's own: its refusal reads best,
        # unless another name got as far as a near-miss.
        if refusal is None or (decision.review and not refusal.review):
            refusal = decision
    return refusal or _reject("the series has no title")


_OTHER_NUMBER = re.compile(r"(?:issue|book) [\d.E+]+, not ")


# Every number a name can give, "012" and "12.5" and the "12" in it.
_NUMBERS_IN_NAME = re.compile(r"(?<!\d)(?=(\d+)(\.\d{1,2}(?!\d))?)")


def _chapters_to_judge(release: dict[str, Any], series: SeriesWanted) -> list[str]:
    """The missing issues whose answer can differ from that of all the others.

    A release is refused for every issue it does not number in the same words.
    One of those stands for the rest: a series can miss a thousand issues, and
    judging each of them for each result of a search took half a minute.
    """

    numbers = {Decimal(1)} if series.one_shot else set()
    for whole, part in _NUMBERS_IN_NAME.findall(
        identity_text(str(release.get("title") or ""))
    ):
        numbers.update((Decimal(whole), Decimal(whole + part)))
    chosen: list[str] = []
    stands_for: set[bool] = set()
    for chapter in series.chapters:
        number = decimal_number(chapter)
        if number not in numbers:
            if (number is None) in stands_for:
                continue
            stands_for.add(number is None)
        chosen.append(chapter)
    return chosen


def decide_for_series(
    release: dict[str, Any],
    series: SeriesWanted,
    *,
    corroborated: frozenset[str] = frozenset(),
    clues: RunClues | None = None,
) -> tuple[Decision, tuple[int, ...], str | None]:
    """Judge a release against every missing item of a series.

    Returns the decision, and the books or the chapter it was accepted for.
    """

    kind = classify_release(
        title=str(release.get("title") or ""),
        pages=release.get("pages"),
        size_bytes=release.get("size_bytes"),
        work_title=series.titles[0] if series.titles else None,
    )
    if series.comic:
        # An issue names no unit, so its kind cannot be read from the name.
        refusals: list[Decision] = []
        for chapter in _chapters_to_judge(release, series):
            decision = decide_slot(release, series, chapter=chapter, clues=clues)
            if decision.accepted:
                return decision, (), chapter
            refusals.append(decision)
        for decision in refusals:
            # Another number says nothing; a near-miss is a question to ask.
            if decision.review:
                return decision, (), None
        for decision in refusals:
            if _OTHER_NUMBER.match(decision.reasons[0]) is None:
                return decision, (), None
        if refusals and not series.volumes:
            offered = refusals[0].reasons[0].partition(",")[0]
            return _reject(f"{offered} is not missing"), (), None
    if kind.kind == "issues":
        return _reject(_kind_refusal(kind, "one book or chapter")), (), None
    if kind.kind == "chapter":
        offered = decimal_number(kind.chapter) or decimal_number(release.get("chapter"))
        if offered is None:
            return _reject("names no chapter number"), (), None
        for chapter in series.chapters:
            if decimal_number(chapter) == offered:
                decision = decide_slot(
                    release, series, chapter=chapter, corroborated=corroborated
                )
                return decision, (), chapter if decision.accepted else None
        return _reject(f"chapter {offered} is not missing"), (), None
    hinted = str(kind.volume or release.get("volume") or "")
    if kind.kind == "pack":
        volumes = sorted(series.volumes.intersection(kind.volumes))
    elif hinted and kind.kind != "rejected":
        volumes = [volume for volume in series.volumes if str(volume) == hinted]
    else:
        # Nothing names a book: any missing one gives the same answer.
        volumes = sorted(series.volumes)[:1]
    if not volumes:
        return _reject("holds no missing volume"), (), None
    decisions = [
        decide_slot(release, series, volume=volume, corroborated=corroborated)
        for volume in volumes
    ]
    books = tuple(
        volume
        for volume, decision in zip(volumes, decisions, strict=True)
        if decision.accepted
    )
    best = next((item for item in decisions if item.accepted), decisions[0])
    return best, books, None


def judge_slots(
    releases: list[dict[str, Any]], series: SeriesWanted
) -> list[dict[str, Any]]:
    """What the rules make of each release for each missing slot it names.

    Only releases of this work: a list of everything else an indexer returned
    says nothing about the slot.
    """

    corroborated = corroborated_titles(releases, series)
    clues = series.clues(releases)
    rows: list[dict[str, Any]] = []
    for release in releases:
        name = str(release.get("title") or "")
        if not any(
            _names_the_work(title, name, series.creators) for title in series.titles
        ):
            continue
        for volume, chapter in _missing_slots(release, series):
            decision = decide_slot(
                release,
                series,
                volume=volume,
                chapter=chapter,
                corroborated=corroborated,
                clues=clues,
            )
            rows.append(
                {
                    "volume": None if volume is None else str(volume),
                    "chapter": chapter,
                    "title": name,
                    "source": release.get("indexer") or release.get("provider") or "",
                    "accepted": decision.accepted,
                    "reason": decision.reasons[0],
                }
            )
    return rows


def _missing_slots(
    release: dict[str, Any], series: SeriesWanted
) -> list[tuple[int | None, str | None]]:
    """The missing books, or the missing chapter, this release says it is."""

    kind = classify_release(
        title=str(release.get("title") or ""),
        pages=release.get("pages"),
        size_bytes=release.get("size_bytes"),
        work_title=series.titles[0] if series.titles else None,
    )
    if kind.kind == "issues":
        return []
    if kind.kind == "pack":
        return [(item, None) for item in sorted(series.volumes & set(kind.volumes))]
    number = decimal_number(kind.chapter) or decimal_number(release.get("chapter"))
    if number is not None:
        return [
            (None, item) for item in series.chapters if decimal_number(item) == number
        ]
    hinted = str(kind.volume or release.get("volume") or "")
    return [(item, None) for item in series.volumes if str(item) == hinted]


def explain_results(
    results: list[dict[str, Any]],
    series: SeriesWanted,
    settings: Any,
    *,
    chapter: str | None = None,
    volume: str | None = None,
) -> None:
    """Attach to each search result what an automatic search makes of it.

    With a ``chapter`` or ``volume`` the results are judged for that slot,
    otherwise for everything the series is missing.
    """

    rules = TitleRules.from_settings(settings, series.profile)
    book: int | None = None
    if chapter is None and volume is not None:
        number = decimal_number(volume)
        if number is not None and number == number.to_integral_value():
            book = int(number)
            series = replace(series, volumes=series.volumes | {book})
    corroborated = corroborated_titles(results, series)
    clues = series.clues(results)
    for release in results:
        candidate = rules.apply(release)
        if refusal := rules.refusal(release):
            decision = _reject(refusal)
        elif chapter is None and volume is None:
            decision = decide_for_series(
                candidate, series, corroborated=corroborated, clues=clues
            )[0]
        elif chapter is None and book is None:
            decision = _reject("automatic search only asks for whole volume numbers")
        else:
            decision = decide_slot(
                candidate,
                series,
                volume=book,
                chapter=chapter,
                corroborated=corroborated,
                clues=clues,
            )
        release["decision"] = {
            "accepted": decision.accepted,
            "reasons": list(decision.reasons),
        }
        if decision.issue is not None:
            release["decision"]["issue"] = decision.issue
