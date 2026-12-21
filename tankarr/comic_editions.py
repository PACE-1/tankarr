"""Read-only Western and European comic issue-to-edition mapping.

Validates three tricky comic-catalogue patterns without altering Wanted,
assembly, or duplicate retirement semantics:
1. Overlapping TPBs and an omnibus collecting the same run issues.
2. Annuals/specials sharing a number (e.g. ``Annual #1`` vs regular ``#1``).
3. European collected editions (e.g. Franco-Belgian *Intégrale* / albums)
   with their own edition identity and language.

Each issue is counted at most once per ``(run_id, edition_key)``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

REGULAR_KIND = "regular"
ANNUAL_KIND = "annual"
SPECIAL_KIND = "special"

VALID_ISSUE_KINDS = frozenset({REGULAR_KIND, ANNUAL_KIND, SPECIAL_KIND})

VALID_EDITION_FORMATS = frozenset(
    {
        "single",
        "tpb",
        "hardcover",
        "omnibus",
        "european_album",
        "integrale",
        "collection",
    }
)


def normalize_issue_number(value: object) -> str:
    """Normalize an issue token like ``'#01'`` or ``'1.0'`` to ``'1'``."""

    raw = str(value or "").strip().lstrip("#").strip()
    if not raw:
        return ""
    # Strip trailing .0 from decimal strings while keeping real decimals like 1.5
    if re.fullmatch(r"\d+(?:\.0+)?", raw):
        return str(int(float(raw)))
    if re.fullmatch(r"\d+\.\d+", raw):
        return f"{float(raw):g}"
    return raw


def classify_issue_kind(
    raw_kind: object = None,
    *,
    title: object = None,
    series_type: object = None,
) -> str:
    """Classify an issue into ``regular``, ``annual``, or ``special``."""

    kind_text = str(raw_kind or "").strip().casefold()
    if kind_text in VALID_ISSUE_KINDS:
        return kind_text
    combined = " ".join(
        str(part or "").casefold() for part in (raw_kind, title, series_type)
    )
    if "annual" in combined:
        return ANNUAL_KIND
    if any(
        marker in combined
        for marker in ("special", "one-shot", "oneshot", "giant-size", "holiday")
    ):
        return SPECIAL_KIND
    return REGULAR_KIND


def canonical_issue_key(run_id: str, issue_kind: str, number: str) -> str:
    """Build a collision-free canonical key distinguishing annuals from regular issues."""

    clean_run = str(run_id or "").strip().casefold() or "default"
    clean_kind = classify_issue_kind(issue_kind)
    clean_num = normalize_issue_number(number)
    return f"{clean_run}:{clean_kind}:{clean_num}"


def format_issue_label(issue_kind: str, number: str) -> str:
    """Human-readable label for a comic issue or annual."""

    clean_kind = classify_issue_kind(issue_kind)
    clean_num = normalize_issue_number(number)
    if clean_kind == ANNUAL_KIND:
        return f"Annual #{clean_num}" if clean_num else "Annual"
    if clean_kind == SPECIAL_KIND:
        return f"Special #{clean_num}" if clean_num else "Special"
    return f"Issue #{clean_num}" if clean_num else "Issue"


@dataclass(frozen=True)
class ComicIssueRef:
    """One distinct issue within a comic run (regular, annual, or special)."""

    run_id: str
    number: str
    kind: str = REGULAR_KIND
    title: str = ""
    external_id: str | None = None
    release_date: str | None = None

    @property
    def key(self) -> str:
        return canonical_issue_key(self.run_id, self.kind, self.number)

    @property
    def label(self) -> str:
        return format_issue_label(self.kind, self.number)

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "run_id": self.run_id,
            "kind": classify_issue_kind(self.kind),
            "number": normalize_issue_number(self.number),
            "label": self.label,
            "title": self.title,
            "external_id": self.external_id,
            "release_date": self.release_date,
        }


@dataclass(frozen=True)
class ComicCollectedEdition:
    """A TPB, hardcover, omnibus, or European album/intégrale covering issues."""

    edition_id: str
    title: str
    edition_format: str = "tpb"
    language: str = "en"
    publisher: str | None = None
    volume: str | None = None
    reprints: tuple[ComicIssueRef, ...] = field(default_factory=tuple)
    owned: bool = False

    def normalized_format(self) -> str:
        fmt = str(self.edition_format or "collection").strip().casefold()
        return fmt if fmt in VALID_EDITION_FORMATS else "collection"


def _issue_sort_key(issue: ComicIssueRef) -> tuple[str, int, float, str]:
    kind_order = {REGULAR_KIND: 0, ANNUAL_KIND: 1, SPECIAL_KIND: 2}
    norm = normalize_issue_number(issue.number)
    try:
        numeric = float(norm)
    except ValueError:
        numeric = 999999.0
    return (
        issue.run_id.casefold(),
        kind_order.get(classify_issue_kind(issue.kind), 3),
        numeric,
        norm,
    )


def build_comic_edition_map(
    series_title: str,
    issues: list[ComicIssueRef],
    editions: list[ComicCollectedEdition],
) -> dict[str, Any]:
    """Build a strictly read-only coverage and overlap map for a comic series.

    Invariants:
    - Annuals and regular issues with identical numbers keep distinct keys
      (``run:regular:1`` vs ``run:annual:1``) and never collide.
    - Each issue is counted once per run and once per edition (deduplicated
      even if an edition lists duplicate reprint pointers).
    - Overlapping TPBs and omnibuses surface shared coverage explicitly under
      ``overlaps`` without double-counting unique run coverage.
    - European editions track their own ``edition_id``/``language``/``format``
      and count each issue once per ``(run_id, edition_id)``.
    """

    # Deduplicate catalogued issues by canonical key (count once per run).
    unique_issues_by_key: dict[str, ComicIssueRef] = {}
    for issue in issues:
        unique_issues_by_key.setdefault(issue.key, issue)

    edition_rows: list[dict[str, Any]] = []
    editions_by_issue_key: dict[str, list[str]] = {}
    unique_per_run_and_edition: dict[str, dict[str, int]] = {}
    covered_keys_all: set[str] = set()
    covered_keys_owned: set[str] = set()

    for edition in editions:
        dedup_reprints: dict[str, ComicIssueRef] = {}
        for ref in edition.reprints:
            dedup_reprints.setdefault(ref.key, ref)
            unique_issues_by_key.setdefault(ref.key, ref)

        ordered_refs = sorted(dedup_reprints.values(), key=_issue_sort_key)
        covered_keys = [ref.key for ref in ordered_refs]
        for ref in ordered_refs:
            editions_by_issue_key.setdefault(ref.key, []).append(edition.edition_id)
            covered_keys_all.add(ref.key)
            if edition.owned:
                covered_keys_owned.add(ref.key)
            run_counts = unique_per_run_and_edition.setdefault(ref.run_id, {})
            run_counts[edition.edition_id] = run_counts.get(edition.edition_id, 0) + 1

        edition_rows.append(
            {
                "edition_id": edition.edition_id,
                "title": edition.title,
                "edition_format": edition.normalized_format(),
                "language": str(edition.language or "en").casefold(),
                "publisher": edition.publisher,
                "volume": edition.volume,
                "owned": bool(edition.owned),
                "unique_issue_count": len(ordered_refs),
                "covered_issue_keys": covered_keys,
                "covered_issues": [ref.to_dict() for ref in ordered_refs],
            }
        )

    ordered_issues = sorted(unique_issues_by_key.values(), key=_issue_sort_key)

    # Count unique issues per run (each issue counted once per run).
    unique_per_run: dict[str, int] = {}
    for issue in ordered_issues:
        unique_per_run[issue.run_id] = unique_per_run.get(issue.run_id, 0) + 1

    # Overlap report: every issue covered by 2+ collected editions.
    overlaps = [
        {
            "issue_key": issue.key,
            "label": issue.label,
            "run_id": issue.run_id,
            "kind": classify_issue_kind(issue.kind),
            "number": normalize_issue_number(issue.number),
            "edition_ids": editions_by_issue_key[issue.key],
        }
        for issue in ordered_issues
        if len(editions_by_issue_key.get(issue.key, ())) > 1
    ]

    issue_rows = [
        {
            **issue.to_dict(),
            "covered_by_editions": editions_by_issue_key.get(issue.key, []),
            "covered_by_owned_edition": issue.key in covered_keys_owned,
        }
        for issue in ordered_issues
    ]

    return {
        "read_only": True,
        "series_title": series_title,
        "issues": issue_rows,
        "editions": edition_rows,
        "overlaps": overlaps,
        "counts": {
            "total_unique_issues": len(ordered_issues),
            "covered_unique_issues": len(covered_keys_all),
            "owned_edition_covered_issues": len(covered_keys_owned),
            "unique_issues_per_run": unique_per_run,
            "unique_issues_per_run_and_edition": unique_per_run_and_edition,
        },
    }


__all__ = [
    "ANNUAL_KIND",
    "REGULAR_KIND",
    "SPECIAL_KIND",
    "ComicCollectedEdition",
    "ComicIssueRef",
    "build_comic_edition_map",
    "canonical_issue_key",
    "classify_issue_kind",
    "format_issue_label",
    "normalize_issue_number",
]
