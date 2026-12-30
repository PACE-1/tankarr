"""The language of a book's pages, kept as a report.

An import records what its OCR sample showed. The page-text pass that builds
chapter indexes records a better answer, because it reads every page. Nothing
acts on either: a book in doubt is listed for a person and stays readable.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from typing import Any

from tankarr.language_audit import COMMON_ENGLISH_WORDS

CONFIRMED = "confirmed"
DIFFERENT = "different"
UNCONFIRMED = "unconfirmed"

MAX_SAMPLE_PAGES = 12
# A cover, a colophon or drawn sound effects in another language are normal, so
# the pages vote and one language needs a clear majority of them.
MIN_PAGES = 3
MIN_SHARE = 0.6
MIN_WORDS = 3

_SCRIPT_LANGUAGES = {
    "Japanese": "ja",
    "Hiragana": "ja",
    "Katakana": "ja",
    "Hangul": "ko",
    "Korean": "ko",
    "Han": "zh",
    "HanS": "zh",
    "HanT": "zh",
}

# Function words of three or more letters that the other languages do not use.
_WORDS: dict[str, frozenset[str]] = {
    "en": frozenset(word for word in COMMON_ENGLISH_WORDS if len(word) >= 3)
    - {"come", "her", "him", "his", "one", "our", "out", "she", "was", "will"},
    "it": frozenset(
        "che non sono questo questa della delle degli anche perché perche più "
        "cosa come hai abbiamo siamo quello quella nella sei sta può puo gli".split()
    ),
    "fr": frozenset(
        "les des est une pas vous nous mais dans qui pour avec c'est j'ai être "
        "etre suis ça sur tout elle sont cette comme quoi".split()
    ),
    "es": frozenset(
        "los las que una por pero para está esta eso esto muy cuando tiene "
        "estoy eres soy más mas todo aquí aqui usted ella".split()
    ),
    "de": frozenset(
        "der die das und ist nicht ich sie wir ein eine mit auch auf aber war "
        "wie den dem mir dich mich haben sind".split()
    ),
    "pt": frozenset(
        "não nao que uma você voce por mas isso esta está ele ela para com "
        "eu muito aqui meu minha são sao foi".split()
    ),
}


def page_language(text: str, original: str = "") -> str | None:
    """The language one page is written in, or None when it does not say."""

    latin = 0
    scripts: Counter[str] = Counter()
    for character in text:
        if not character.isalpha():
            continue
        name = unicodedata.name(character, "")
        if "LATIN" in name:
            latin += 1
        elif "HIRAGANA" in name or "KATAKANA" in name:
            scripts["ja"] += 1
        elif "HANGUL" in name:
            scripts["ko"] += 1
        elif "CJK" in name:
            scripts["han"] += 1
    foreign = sum(scripts.values())
    if foreign >= 5 and foreign > latin:
        if scripts["ko"] > foreign / 2:
            return "ko"
        # Japanese text always carries kana, but this reader may drop them.
        if scripts["ja"] >= foreign / 20:
            return "ja"
        return original if original in ("ja", "zh") else "zh"
    words = set(re.findall(r"[^\W\d_]+(?:'[^\W\d_]+)?", text.casefold()))
    hits = Counter({code: len(words & known) for code, known in _WORDS.items()})
    (best, first), (_, second) = hits.most_common(2)
    return best if first >= MIN_WORDS and first > second else None


def _check(
    expected: str,
    detected: str | None,
    confidence: float,
    *,
    verdict: str,
    source: str,
    pages: list[int],
    pages_read: int,
    reason: str,
) -> dict[str, Any]:
    return {
        "expected": expected,
        "detected": detected,
        "confidence": round(confidence, 2),
        "verdict": verdict,
        "source": source,
        "sample_pages": pages[:MAX_SAMPLE_PAGES],
        "pages_read": pages_read,
        "reason": reason,
    }


def from_page_text(
    pages: list[dict[str, Any]], *, expected: str, original: str = ""
) -> dict[str, Any]:
    """Judge a book by the text of all its pages, as the page readers send it."""

    votes: dict[str, list[int]] = {}
    for number, page in enumerate(pages, start=1):
        text = " ".join(str(row[0]) for row in page.get("rows") or [])
        if language := page_language(text, original):
            votes.setdefault(language, []).append(number)
    total = sum(map(len, votes.values()))
    best = max(votes, key=lambda code: len(votes[code]), default=None)
    share = len(votes[best]) / total if best else 0.0
    if total < MIN_PAGES or share < MIN_SHARE:
        return _check(
            expected,
            None,
            share,
            verdict=UNCONFIRMED,
            source="pages",
            pages=[],
            pages_read=len(pages),
            reason=(
                "Too few pages carry readable dialogue"
                if total < MIN_PAGES
                else "The pages are in more than one language"
            ),
        )
    found = votes[best]
    step = max(1, len(found) // MAX_SAMPLE_PAGES)
    return _check(
        expected,
        best,
        share,
        verdict=CONFIRMED if best == expected else DIFFERENT,
        source="pages",
        pages=found[::step],
        pages_read=len(pages),
        reason=f"{len(found)} of {total} pages with dialogue are in this language",
    )


def from_import(
    audit: dict[str, Any],
    decision: dict[str, Any],
    *,
    expected: str,
    confirmed_by_hand: bool = False,
) -> dict[str, Any]:
    """Turn the OCR sample taken at import into the same kind of report."""

    read = int(audit.get("successful_samples") or 0)
    agree = int(audit.get("dialogue_pages") or 0)
    widened = audit.get("widened_sample") or {}
    if widened:
        read += int(widened.get("sampled_pages") or 0)
        agree = int(widened.get("confirmed_pages") or 0) + int(
            widened.get("dialogue_pages") or 0
        )
    detected, confidence = None, 0.0
    verdict = UNCONFIRMED
    if decision.get("verdict") == "confirmed":
        # A release that comes in on its label alone was not read: keep the doubt.
        if decision.get("basis") in ("ocr", "release_ocr"):
            verdict = CONFIRMED
            detected = "en"
            confidence = max(agree, 1) / max(read, 1)
    elif decision.get("basis") == "foreign_script":
        samples = audit.get("script_samples") or []
        guesses = Counter(
            language
            for sample in samples
            if float(sample.get("confidence") or 0) >= 2
            and (language := _SCRIPT_LANGUAGES.get(str(sample.get("script"))))
        )
        if guesses:
            detected, seen = guesses.most_common(1)[0]
            confidence = seen / len(samples)
            verdict = DIFFERENT
    # The English check tells alphabets apart, not Portuguese from English.
    if "page_languages" in audit and decision.get("basis") != "foreign_script":
        votes = Counter(audit["page_languages"])
        (best, seen), (_, second) = [*votes.most_common(2), (None, 0), (None, 0)][:2]
        if seen >= 2 and seen > second:
            detected, confidence = best, seen / votes.total()
            verdict = CONFIRMED if best == expected else DIFFERENT
        elif not votes[expected]:
            detected, confidence, verdict = None, 0.0, UNCONFIRMED
    if confirmed_by_hand:
        verdict = CONFIRMED
    return _check(
        expected,
        detected,
        min(confidence, 1.0),
        verdict=verdict,
        source="manual" if confirmed_by_hand else "import",
        pages=[int(number) for number in audit.get("sample_pages") or []],
        pages_read=read,
        reason=str(decision.get("reason") or audit.get("reason") or ""),
    )


def language_findings(
    database: Any, manga_id: str | None = None
) -> dict[str, list[dict[str, Any]]]:
    """One finding per series with books whose language is in doubt."""

    doubts: dict[str, list[dict[str, Any]]] = {}
    for check in database.language_checks(manga_id):
        if check["verdict"] != CONFIRMED:
            doubts.setdefault(str(check["manga_id"]), []).append(check)

    def order(book: dict[str, Any]) -> tuple:
        try:
            return (book["unit"] != "volume", 0, float(book["number"]), "")
        except (TypeError, ValueError):
            return (book["unit"] != "volume", 1, 0.0, str(book["number"] or ""))

    findings = {}
    for mid, checks in doubts.items():
        books = sorted(
            (
                {
                    "chapter_id": check["chapter_id"],
                    "number": check["number"],
                    "unit": check["unit"],
                    "detected_language": check["detected"],
                    "confidence": check["confidence"],
                    "verdict": check["verdict"],
                }
                for check in checks
            ),
            key=order,
        )
        findings[mid] = [
            {
                "code": "book_language",
                "label": "Books whose language is not confirmed: "
                + ", ".join(
                    f"{book['number'] or '?'} ({book['detected_language'] or 'unclear'})"
                    for book in books
                ),
                "series_language": checks[0]["expected"],
                "books": books,
            }
        ]
    return findings
