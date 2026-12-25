"""Quality profiles: which sources a series takes files from, best first.

See ``docs/design-quality-profiles.md``. A profile never decides whether a
release is the right book; ``release_decision`` does, and asks the profile
only whether its source is allowed and how good it is.
"""

from __future__ import annotations

import re
from functools import cached_property
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

SourceKind = Literal[
    "usenet",
    "torrent",
    "direct",
    "official",
    "origin",
    "scan_hq",
    "aggregator",
    "unknown",
]
_KIND_NAMES = {
    "usenet": "Usenet releases",
    "torrent": "torrents",
    "direct": "direct downloads",
    "official": "official platforms",
    "origin": "original scanlation groups",
    "scan_hq": "scanlation catalogues",
    "aggregator": "aggregators",
    "unknown": "unclassified sources",
}

QUALITY_PROFILE_TABLE = """
CREATE TABLE IF NOT EXISTS quality_profile (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL COLLATE NOCASE UNIQUE,
    config TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class ProfileSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: SourceKind
    #: Better than nothing, but not good enough to keep.
    temporary: bool = False


class ProfileTerm(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    term: str = Field(min_length=1, max_length=100)
    score: int = Field(ge=-1000, le=1000)


class QualityProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    sources: tuple[ProfileSource, ...] = Field(min_length=1, max_length=8)
    terms: tuple[ProfileTerm, ...] = Field(default=(), max_length=50)

    @field_validator("sources")
    @classmethod
    def permanent_first(
        cls, value: tuple[ProfileSource, ...]
    ) -> tuple[ProfileSource, ...]:
        if len({item.kind for item in value}) != len(value):
            raise ValueError("A source can be listed only once")
        return tuple(sorted(value, key=lambda item: item.temporary))

    @cached_property
    def _positions(self) -> dict[str, int]:
        return {item.kind: index for index, item in enumerate(self.sources)}

    @cached_property
    def _patterns(self) -> tuple[tuple[re.Pattern[str], int], ...]:
        return tuple((term_pattern(item.term), item.score) for item in self.terms)

    def refusal(self, kind: str) -> str | None:
        if kind in self._positions:
            return None
        return (
            f"the quality profile {self.name} does not allow "
            f"{_KIND_NAMES.get(kind, kind)}"
        )

    def position(self, kind: str) -> int:
        """Lower is better; a kind that is not listed comes last."""

        return self._positions.get(kind, len(self.sources))

    def term_score(self, title: object) -> int:
        text = str(title or "").casefold()
        return sum(score for pattern, score in self._patterns if pattern.search(text))


def term_pattern(term: str) -> re.Pattern[str]:
    """A whole literal phrase. Underscores separate words, like spaces."""

    return re.compile(r"(?<![^\W_])" + re.escape(term.casefold()) + r"(?![^\W_])")


def indexer_kind(release: dict[str, Any]) -> str:
    """The source kind of a release found through an indexer or a library."""

    protocol = str(release.get("protocol") or "torrent")
    return "direct" if protocol == "http" else protocol
