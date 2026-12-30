from __future__ import annotations

import re
import shutil
import subprocess
import tempfile
import unicodedata
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from PIL import Image, ImageOps, UnidentifiedImageError

COMMON_ENGLISH_WORDS = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "and",
        "are",
        "as",
        "at",
        "be",
        "because",
        "but",
        "can",
        "come",
        "could",
        "did",
        "do",
        "for",
        "from",
        "get",
        "go",
        "good",
        "had",
        "has",
        "have",
        "he",
        "her",
        "here",
        "him",
        "his",
        "how",
        "i",
        "if",
        "in",
        "is",
        "it",
        "just",
        "know",
        "like",
        "me",
        "my",
        "no",
        "not",
        "now",
        "of",
        "oh",
        "on",
        "one",
        "or",
        "our",
        "out",
        "right",
        "said",
        "see",
        "she",
        "so",
        "some",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "they",
        "this",
        "time",
        "to",
        "up",
        "want",
        "was",
        "we",
        "well",
        "were",
        "what",
        "when",
        "where",
        "who",
        "why",
        "will",
        "with",
        "would",
        "yes",
        "you",
        "your",
    }
)


# Frequent words the English OCR model still reads on pages in other languages.
# Words that are also English ("die", "war", "pour", "son") are left out.
_OTHER_LANGUAGE_WORDS = {
    language: frozenset(words.split())
    for language, words in {
        "French": "alors avec avoir bien cette dans des donc elle encore est faire "
        "ils les leur mais mes moi mon nous pas peut que qui quoi rien ses sont suis "
        "sur toi tout une votre vous",
        "German": "aber auch auf das dem der dich dir doch ein eine einen haben hier "
        "ich ihr ist jetzt kein mich mir mit nicht noch nur schon sie sind und von "
        "wenn wie wir zum",
        "Italian": "alla anche che come cosa della essere gli hai hanno mio nel non "
        "perche questa questo qui sei sono sta suo tuo tutto una",
        "Portuguese": "agora aqui com das ele ela esse foi isso mais mas meu minha "
        "muito nao para por porque quando que sao sem seu tem tudo uma voce",
        "Spanish": "ahora aqui cuando del ella ellos ese esta este esto hacer hay las "
        "los muy para pero por porque que quien ser tiene todo una",
    }.items()
}


def _other_latin_language(texts: list[str]) -> str | None:
    """The language of pages that clearly are not English, though in Latin script.

    English OCR of a French page finds enough short "English" words ("on", "a",
    "me") to look like dialogue. Such a page holds many different function words
    of its own language and hardly any longer English ones; in 64 official
    English books no other language came near this.
    """
    words = {
        word.casefold() for text in texts for word in re.findall(r"[A-Za-z]+", text)
    }
    english = sum(len(word) >= 3 for word in words & COMMON_ENGLISH_WORDS)
    language, found = max(
        (
            (name, len(words & vocabulary))
            for name, vocabulary in _OTHER_LANGUAGE_WORDS.items()
        ),
        key=lambda item: item[1],
    )
    return language if found >= 5 and found >= 2 * english else None


def _mark_other_language(evidence: dict[str, Any], language: str) -> None:
    evidence.update(
        verdict="review",
        other_language=language,
        reason=f"The sampled pages read as {language}, not English",
    )


def classify_english_text(texts: list[str]) -> dict[str, Any]:
    foreign_letters = sum(
        character.isalpha() and "LATIN" not in unicodedata.name(character, "")
        for text in texts
        for character in text
    )
    words = [
        word.casefold()
        for text in texts
        for word in re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)
    ]
    common = [word for word in words if word in COMMON_ENGLISH_WORDS]
    dialogue_words = {word for word in common if len(word) >= 2}
    long_words = [word for word in words if len(word) >= 3]
    long_word_ratio = len(long_words) / len(words) if words else 0.0
    # OCR of Japanese panels can hallucinate hundreds of isolated Latin
    # syllables, including common one-letter English words. Those fragments
    # must not become proof of English dialogue or a metadata fallback.
    poor_english_signal = len(words) >= 50 and long_word_ratio < 0.30
    confirmed = (
        len(words) >= 15
        and len(dialogue_words) >= 3
        and len(long_words) >= 6
        and not poor_english_signal
    )
    return {
        "verdict": "refused"
        if foreign_letters >= 3
        else "confirmed"
        if confirmed
        else "review",
        "foreign_script_detected": foreign_letters >= 3,
        "foreign_letter_count": foreign_letters,
        "word_count": len(words),
        "common_word_count": len(common),
        "dialogue_word_count": len(dialogue_words),
        "long_word_count": len(long_words),
        "long_word_ratio": round(long_word_ratio, 3),
        "poor_english_signal": poor_english_signal,
        "reason": (
            "OCR found text in a non-Latin alphabet"
            if foreign_letters >= 3
            else "OCR found repeated English-language dialogue signals"
            if confirmed
            else "OCR found mostly short fragments, not English dialogue"
            if poor_english_signal
            else "OCR did not find enough English-language dialogue evidence"
        ),
    }


def _sample_indexes(page_count: int) -> list[int]:
    if page_count <= 0:
        return []
    candidates = {
        min(page_count - 1, max(0, round((page_count - 1) * ratio)))
        for ratio in (0.18, 0.5, 0.82)
    }
    return sorted(candidates)


def _english_dialogue_pages(texts: list[str], *, words: int = 4) -> int:
    """Count pages with several distinct, multi-letter English function words."""
    return sum(
        len(
            {
                word.casefold()
                for word in re.findall(r"[A-Za-z]+(?:'[A-Za-z]+)?", text)
                if len(word) >= 3 and word.casefold() in COMMON_ENGLISH_WORDS
            }
        )
        >= words
        for text in texts
    )


def _shows_english(texts: list[str]) -> bool:
    """Whether some sampled page holds English words that OCR noise does not.

    The English model reads letters into any page. Four Arabic pages of a
    Batman comic came back with 541 "words", among them "a", "is", "we", "see",
    "his" and "and", but never two words of three letters on one page.
    """

    return (
        _english_dialogue_pages(texts) >= 1
        or _english_dialogue_pages(texts, words=3) >= 2
    )


def _page_languages(texts: list[str]) -> dict[str, int]:
    """How many sampled pages read as each language, for the report on the book."""

    from tankarr.book_language import page_language

    return dict(Counter(found for text in texts if (found := page_language(text))))


def _without_repeated_lines(texts: list[str], *, one_word_pages: int = 2) -> list[str]:
    """Drop lines that recur on several sampled pages.

    Scanlation credits and watermarks are stamped on every page, often in
    English on an untranslated raw ("Please support the author and buy the
    volume if you can"). Dialogue does not repeat word for word across pages
    taken far apart, so a line seen on two sampled pages is not dialogue.

    Sparse OCR also puts single words on lines of their own, and a word such
    as "all" does recur in dialogue. ``one_word_pages`` is the number of pages
    a one-word line must be on before it counts as a stamp.
    """

    def key(line: str) -> str:
        return " ".join(re.findall(r"[^\W\d_]+", line.casefold()))

    seen: dict[str, int] = {}
    for text in texts:
        for line_key in {key(line) for line in text.splitlines()} - {""}:
            seen[line_key] = seen.get(line_key, 0) + 1

    def is_stamp(line: str) -> bool:
        line_key = key(line)
        needed = 2 if " " in line_key else one_word_pages
        return seen.get(line_key, 0) >= needed

    return [
        "\n".join(line for line in text.splitlines() if not is_stamp(line))
        for text in texts
    ]


# "(En Sabah Nur Variant)" is no language, and "[Non-English]" is not this one.
_ENGLISH_TAG = re.compile(
    r"[\[(]\s*(?:en|eng)\s*[\])]|(?<!non)(?<!non.)\benglish\b", re.IGNORECASE
)
_ENGLISH_CATEGORY = re.compile(r"\benglish[\s-]+translated\b", re.IGNORECASE)


def declares_english(names: list[str], publishers: Iterable[str] = ()) -> bool:
    """Whether a name says by itself that the release is English.

    A tag ("[English]"), the category of the indexer, or the publisher of the
    English edition. That Tankarr searched for English says nothing.
    """

    for name in map(unquote, names):
        if _ENGLISH_CATEGORY.search(name):
            return True
        for tag in re.findall(r"[\[(][^\])]{1,120}[\])]", name):
            if _ENGLISH_TAG.search(tag) or any(
                publisher.casefold() in tag.casefold()
                for publisher in publishers
                if len(publisher) > 2
            ):
                return True
    return False


def automatic_english_decision(
    audit: dict[str, Any],
    *,
    declared_language: str,
    expected_language: str,
    names: list[str],
    english_publishers: Iterable[str] = (),
) -> dict[str, Any]:
    """Keep inconclusive OCR distinct from an allowed metadata fallback.

    Inconclusive OCR needs some evidence of English: a page that shows English
    words, or a release that says so itself. Without any the file waits for a
    person. An Arabic scan from an item without a language was imported as
    English because nothing contradicted it.
    """
    contradiction = re.compile(
        r"\b(?:French|Spanish|Italian|Japanese|Chinese|Korean|Russian|German|Portuguese|Polish|Arabic|Hebrew|Thai|Vietnamese|Indonesian)\b"
        r"|[\[(]\s*(?:raw|fr|fra|es|spa|it|ita|ja|jpn|jp|zh|chi|cn|ko|kor|ru|rus|de|ger|pt|por|pl|ar|he|th|vi|id)\s*[\])]",
        re.IGNORECASE,
    )
    if audit.get("foreign_script_detected") or audit.get("verdict") == "refused":
        return {
            "verdict": "refused",
            "basis": "foreign_script",
            "reason": "Sampled pages contain another alphabet",
        }
    if declared_language != expected_language or expected_language != "en":
        return {
            "verdict": "refused",
            "basis": "release_language",
            "reason": "Release language does not match the series language",
        }
    # A series title may legitimately contain "Japanese" or "Italian". Only
    # explicit release tags make a language claim that contradicts metadata.
    tags = [
        tag
        for name in names
        for tag in re.findall(r"[\[(][^\])]{1,120}[\])]", unquote(name))
    ]
    if any(contradiction.search(tag) for tag in tags):
        return {
            "verdict": "refused",
            "basis": "filename_language",
            "reason": "Release or file name declares another language",
        }
    if audit.get("widened_sample") and audit.get("foreign_letter_count"):
        return {
            "verdict": "review",
            "basis": "script_uncertain",
            "reason": "Additional OCR samples contain non-Latin letters. Confirm the page language manually.",
        }
    if audit.get("other_language"):
        return {
            "verdict": "review",
            "basis": "other_language",
            "reason": f"The sampled pages read as {audit['other_language']}; "
            "confirm the page language manually",
        }
    if audit.get("repeated_text_review_required"):
        return {
            "verdict": "review",
            "basis": "repeated_text",
            "reason": "Repeated credits cannot establish the language of the dialogue",
        }
    english_evidence = (
        "pages"
        if audit.get("english_words") or audit.get("dialogue_pages")
        else "release"
        if declares_english(names, english_publishers)
        else None
    )
    if audit.get("poor_english_signal"):
        return {
            "english_evidence": english_evidence,
            "verdict": "review",
            "basis": "ocr_noise",
            "reason": "OCR found mostly short fragments; confirm the page language manually",
        }
    if audit.get("verdict") == "confirmed":
        return {
            "verdict": "confirmed",
            "basis": "ocr",
            "reason": "OCR confirmed English dialogue",
        }
    if audit.get("script_review_required"):
        return {
            "english_evidence": english_evidence,
            "verdict": "review",
            "basis": "script_uncertain",
            "reason": "A script guess conflicts with inconclusive OCR; confirm the page language manually",
        }
    if english_evidence is None:
        return {
            "verdict": "review",
            "basis": "no_english_evidence",
            "reason": "No sampled page reads as English and the release does not "
            "state its language; confirm the page language manually",
        }
    return {
        "english_evidence": english_evidence,
        "verdict": "confirmed",
        "basis": "metadata_fallback",
        "reason": "The release is marked English or shows English words; OCR is "
        "inconclusive and names do not contradict it",
    }


def corroborate_release_language(audits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Share strong English OCR evidence only with inconclusive files in one pack.

    Contradictory files never inherit a verdict. At least two books and 80%
    of the sampled pack must independently confirm English dialogue.
    """
    decisions = [item.get("automatic_decision") or {} for item in audits]
    if any(decision.get("verdict") == "refused" for decision in decisions):
        return audits
    confirmed = sum(
        decision.get("verdict") == "confirmed" and decision.get("basis") == "ocr"
        for decision in decisions
    )
    if confirmed < 2 or confirmed * 5 < len(audits) * 4:
        return audits
    result = []
    for audit, decision in zip(audits, decisions, strict=True):
        if (
            decision.get("verdict") == "review"
            and decision.get("basis")
            in {"ocr_noise", "script_uncertain", "no_english_evidence"}
            and not audit.get("script_on_every_page")
            and not audit.get("foreign_letter_count")
            and not audit.get("foreign_script_detected")
            and audit.get("successful_samples", 0) > 0
        ):
            result.append(
                {
                    **audit,
                    "automatic_decision": {
                        "verdict": "confirmed",
                        "basis": "release_ocr",
                        "reason": "English dialogue confirmed in at least 80% of this release",
                        "confirmed_files": confirmed,
                        "total_files": len(audits),
                        "previous_decision": decision,
                    },
                }
            )
        else:
            result.append(audit)
    return result


def _corroborated_script_guess(audit: dict[str, Any]) -> bool:
    """A non-Latin script guessed with confidence on two or more sampled pages."""
    guesses = [
        sample.get("script")
        for sample in audit.get("script_samples") or []
        if sample.get("script") not in {"Latin", "Common", "Unknown"}
        and float(sample.get("confidence") or 0) >= 2
    ]
    return any(guesses.count(script) >= 2 for script in set(guesses))


def accept_declared_english_release(
    audits: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Accept weak OCR on a release already declared English.

    Speech balloons hold short lines, so OCR of a genuine English book often
    reads mostly one- and two-letter fragments: Gantz v03 and v06 (Dark
    Horse), Kaze to Ki no Uta v04 and Have a Great Trip After the End
    Credits (Oak) were refused as a language conflict and recycled while
    their pages were English. Weak OCR is the absence of evidence, not a
    contradiction. A file reaches the ocr_noise or script_uncertain basis
    only after the release and series language matched and no file name
    declared another language, so it is accepted on that declaration when
    OCR read no non-Latin letter and no non-Latin script was guessed on two
    sampled pages, or on every one. The declaration has to be real: a tag, a
    category or a publisher of the release, or English words on its pages. Foreign letters, corroborated script guesses
    and repeated credits still need a person.
    """
    result = []
    for audit in audits:
        decision = audit.get("automatic_decision") or {}
        if (
            decision.get("verdict") == "review"
            and decision.get("basis") in {"ocr_noise", "script_uncertain"}
            and decision.get("english_evidence")
            and not audit.get("foreign_script_detected")
            and not int(audit.get("foreign_letter_count") or 0)
            and not audit.get("script_on_every_page")
            and not _corroborated_script_guess(audit)
        ):
            result.append(
                {
                    **audit,
                    "automatic_decision": {
                        "verdict": "confirmed",
                        "basis": "declared_release",
                        "reason": (
                            "English release matches the series; OCR is weak "
                            "and found no other alphabet"
                        ),
                        "previous_decision": decision,
                    },
                }
            )
        else:
            result.append(audit)
    return result


def _script_on_every_page(scripts: list[dict[str, Any]]) -> str | None:
    """One non-Latin script guessed on all of at least three sampled pages.

    Each guess may be too weak alone, but artwork makes the guesses of an
    English book disagree or drop to almost no confidence on some page.
    """
    found = {sample["script"] for sample in scripts}
    if (
        len(scripts) < 3
        or len(found) != 1
        or found & {"Latin", "Common", "Unknown"}
        or min(sample["confidence"] for sample in scripts) < 1
    ):
        return None
    return found.pop()


# Fallback pages OCR'd only when the first three samples are inconclusive.
# They sit between the first samples, so a book of action spreads or
# silent pages gets a second look at its dialogue before a person must.
_WIDENED_SAMPLE_RATIOS = (0.3, 0.4, 0.6, 0.7)


def _widened_indexes(page_count: int, sampled: list[int]) -> list[int]:
    candidates = {
        min(page_count - 1, max(0, round((page_count - 1) * ratio)))
        for ratio in _WIDENED_SAMPLE_RATIOS
    }
    return sorted(candidates - set(sampled)) if page_count > 0 else []


def _prepare_sample(source: Path, prepared: Path) -> None:
    with Image.open(source) as image:
        image = ImageOps.exif_transpose(image).convert("L")
        image.thumbnail((1800, 1800))
        image = ImageOps.autocontrast(image)
        image.save(prepared, format="PNG", optimize=True)


def _ocr_english(executable: str, prepared: Path) -> str | None:
    result = subprocess.run(
        [executable, str(prepared), "stdout", "-l", "eng", "--psm", "11"],
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    return result.stdout[:200_000] if result.returncode == 0 else None


# A page whose format is recognised but whose contents are damaged raises
# SyntaxError/ValueError from the decoder. One unreadable page is evidence
# this sample failed, never a reason to abandon the whole import.
_SAMPLE_ERRORS = (
    OSError,
    subprocess.TimeoutExpired,
    UnidentifiedImageError,
    SyntaxError,
    ValueError,
)


def _confirms_english_alone(text: str) -> bool:
    """One page that would confirm English by itself, with no foreign letters."""
    alone = classify_english_text([text])
    return (
        alone["verdict"] == "confirmed"
        and alone["foreign_letter_count"] == 0
        and _english_dialogue_pages([text]) == 1
    )


def _widen_inconclusive_sample(
    evidence: dict[str, Any],
    pages: list[Path],
    indexes: list[int],
    executable: str,
    texts: list[str] = (),
) -> None:
    """Read more pages when the first samples hold no usable dialogue.

    Three samples can all land on action spreads or silent pages: Chainsaw
    Man v07 (VIZ digital) sampled pages 35, 98 and 161, read 180 OCR words of
    which 74% were one- and two-letter fragments, and was refused, while six
    of ten other pages each confirmed English on their own. Each extra page
    must confirm English alone, so noise on one page cannot pool with another
    page into a verdict, and two such pages are required.

    Low-resolution official scans add art noise to every page: Chainsaw Man
    chapters 181-186 (1r0n, 784x1145) read lines such as "I don't know what
    you want" while 70-90% of their OCR words were fragments, so no page
    confirmed alone. Two sampled pages, first or widened, that each hold four
    distinct English function words of three or more letters count as the
    same evidence. Every sampled page must still be free of non-Latin letters,
    and a line repeated on several sampled pages, such as a scanlation
    watermark, never counts towards those words.
    """
    if (
        evidence.get("verdict") != "review"
        or evidence.get("foreign_script_detected")
        or evidence.get("other_language")
        or int(evidence.get("foreign_letter_count") or 0) > 0
    ):
        return
    extra = _widened_indexes(len(pages), indexes)
    if not extra:
        return
    confirmed = 0
    foreign_letters = 0
    sampled = list(texts)
    with tempfile.TemporaryDirectory(prefix="tankarr-ocr-") as temporary:
        for number, index in enumerate(extra, start=1):
            prepared = Path(temporary) / f"widened-{number}.png"
            try:
                _prepare_sample(pages[index], prepared)
                text = _ocr_english(executable, prepared)
            except _SAMPLE_ERRORS:
                continue
            if text is None:
                continue
            sampled.append(text)
            foreign_letters += classify_english_text([text])["foreign_letter_count"]
    # Filter across both batches before counting even clean, full-page text.
    # Two pages out of this many share a one-word line by chance: Chainsaw Man
    # chapter 216 (1r0n) stayed in review over a single "all" on two pages.
    unique = _without_repeated_lines(sampled, one_word_pages=3)
    noisy = list(unique[: len(texts)])
    for text in unique[len(texts) :]:
        if _confirms_english_alone(text):
            confirmed += 1
        else:
            noisy.append(text)
    dialogue = _english_dialogue_pages(noisy)
    if _english_dialogue_pages(sampled) > _english_dialogue_pages(unique):
        evidence["repeated_text_review_required"] = True
    evidence["sample_pages"] = [index + 1 for index in sorted([*indexes, *extra])]
    evidence["page_languages"] = _page_languages(unique)
    evidence["english_words"] = _shows_english(unique)
    evidence["widened_sample"] = {
        "sampled_pages": len(extra),
        "confirmed_pages": confirmed,
        "dialogue_pages": dialogue,
    }
    if foreign_letters:
        # Keep contradictory evidence visible to both the metadata fallback
        # and the release-level corroboration check.
        evidence["foreign_letter_count"] = foreign_letters
        evidence["script_review_required"] = True
        evidence["reason"] = "Additional OCR samples contain non-Latin letters"
        return
    if language := _other_latin_language(sampled):
        _mark_other_language(evidence, language)
        return
    if confirmed + dialogue < 2:
        return
    evidence.pop("repeated_text_review_required", None)
    evidence["initial_sample"] = {
        key: evidence.get(key)
        for key in ("verdict", "reason", "poor_english_signal", "word_count")
    }
    evidence.update(
        {
            "verdict": "confirmed",
            "poor_english_signal": False,
            "script_review_required": False,
            "reason": (
                f"OCR confirmed English dialogue on {confirmed} of "
                f"{len(extra)} additional pages"
                if confirmed >= 2
                else "OCR found English dialogue lines on "
                f"{confirmed + dialogue} sampled pages"
            ),
        }
    )


def audit_english_pages(
    pages: list[Path], *, detect_scripts: bool = False
) -> dict[str, Any]:
    """OCR three representative pages, more when they are inconclusive, and
    retain only aggregate evidence."""

    executable = shutil.which("tesseract")
    indexes = _sample_indexes(len(pages))
    if executable is None:
        return {
            "verdict": "review",
            "sampled_pages": len(indexes),
            "word_count": 0,
            "common_word_count": 0,
            "long_word_count": 0,
            "reason": "Tesseract is unavailable; OCR cannot confirm the page language",
        }
    texts: list[str] = []
    failures = 0
    scripts: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="tankarr-ocr-") as temporary:
        temporary_root = Path(temporary)
        for sample_number, index in enumerate(indexes, start=1):
            prepared = temporary_root / f"sample-{sample_number}.png"
            try:
                _prepare_sample(pages[index], prepared)
                if detect_scripts:
                    try:
                        orientation = subprocess.run(
                            [
                                executable,
                                str(prepared),
                                "stdout",
                                "-l",
                                "osd",
                                "--psm",
                                "0",
                            ],
                            capture_output=True,
                            text=True,
                            timeout=15,
                            check=False,
                        )
                        script = re.search(
                            r"^Script:\s*(\w+)", orientation.stdout, re.MULTILINE
                        )
                        confidence = re.search(
                            r"^Script confidence:\s*([\d.]+)",
                            orientation.stdout,
                            re.MULTILINE,
                        )
                        if orientation.returncode == 0 and script and confidence:
                            scripts.append(
                                {
                                    "script": script[1],
                                    "confidence": float(confidence[1]),
                                }
                            )
                    except (OSError, subprocess.TimeoutExpired, ValueError):
                        pass
                text = _ocr_english(executable, prepared)
                if text is not None:
                    texts.append(text)
                else:
                    failures += 1
            except _SAMPLE_ERRORS:
                failures += 1
    # Keep raw script and noise evidence. Only independent lines can prove
    # English, even when the unfiltered first pass would already confirm it.
    evidence = classify_english_text(texts)
    unique = _without_repeated_lines(texts)
    if not evidence["foreign_letter_count"]:
        filtered = classify_english_text(unique)
        if evidence["verdict"] == "confirmed":
            evidence = filtered
            if filtered["verdict"] != "confirmed":
                evidence["repeated_text_review_required"] = True
            elif sum(bool(t.strip()) for t in unique) == 1 and _widened_indexes(
                len(pages), indexes
            ):
                # One page of clean text may be a credit on otherwise silent pages.
                evidence.update(verdict="review", reason="Only one page contains text")
        elif _english_dialogue_pages(texts) > _english_dialogue_pages(unique):
            evidence["repeated_text_review_required"] = True
    evidence.update(
        {
            "sampled_pages": len(indexes),
            "sample_pages": [index + 1 for index in indexes],
            "dialogue_pages": _english_dialogue_pages(unique),
            "page_languages": _page_languages(unique),
            "english_words": _shows_english(unique),
            "successful_samples": len(texts),
            "failed_samples": failures,
            "engine": "tesseract-eng",
        }
    )
    if not texts:
        evidence["verdict"] = "review"
        evidence["reason"] = "OCR could not read any sampled page"
    if detect_scripts:
        evidence["script_samples"] = scripts
        foreign_confidences = [
            sample["confidence"]
            for sample in scripts
            if sample["script"] not in {"Latin", "Common", "Unknown"}
        ]
        guesses = [
            sample["script"]
            for sample in scripts
            if sample["script"] not in {"Latin", "Common", "Unknown"}
            and sample["confidence"] >= 2
        ]
        # One page's guess is not evidence of a language: official English
        # chapters came back "Arabic" (5.0), "Cyrillic" (15.0) and "Greek"
        # (2.2) on a single sampled page each, with 0 non-Latin letters read
        # and the other pages of the same book disagreeing with it (Japanese
        # book spines and sound effects drawn into the art). A raw is
        # Japanese on page after page, so the same script must be seen on
        # at least two sampled pages. A book whose only script sample is that
        # guess has no other page to confirm or contradict it.
        foreign_script = any(guesses.count(script) >= 2 for script in set(guesses)) or (
            len(guesses) == 1 and len(scripts) == 1
        )
        # Script detection reads the whole page, and an official English
        # digital edition keeps the Japanese sound effects drawn into the
        # art: Mars v12 (XRA-Empire) came back "Japanese" with 180 words of
        # OCR'd English dialogue and not one non-Latin letter. Dialogue the
        # OCR actually read outranks a script guess about the artwork; the
        # guess only decides when the text itself gives no English signal.
        # A page the OCR could not read says nothing about its alphabet
        # either. Ghost in the Shell 2 is painted throughout: tesseract
        # failed on all three sampled pages and a 7%-confidence "Cyrillic"
        # guess about the artwork refused the only English edition there is.
        # With no text read at all the guess decides nothing; a person does.
        if foreign_script and not texts:
            evidence["script_note"] = (
                "a script guess on pages the OCR could not read is not evidence"
            )
        elif (
            foreign_script
            and evidence.get("verdict") == "review"
            and int(evidence.get("foreign_letter_count") or 0) == 0
            and max(foreign_confidences) < 4
            and _english_dialogue_pages(texts) >= 2
        ):
            evidence["script_note"] = (
                "weak script guess conflicts with English dialogue on multiple pages"
            )
        elif (
            foreign_script
            and evidence.get("verdict") == "review"
            and int(evidence.get("foreign_letter_count") or 0) == 0
            and evidence.get("poor_english_signal")
            and int(evidence.get("common_word_count") or 0) >= 15
        ):
            # Stylized English lettering can make OSD confidently guess a
            # different script even when its OCR found no non-Latin letters.
            # Keep noisy text at manual review; the script guess alone must
            # not turn ambiguous OCR into a hard language rejection.
            evidence["script_note"] = (
                "script guess conflicts with OCR fragments; manual review required"
            )
        elif foreign_script and not (
            evidence.get("verdict") == "confirmed"
            and int(evidence.get("foreign_letter_count") or 0) < 3
        ):
            evidence["verdict"] = "refused"
            evidence["foreign_script_detected"] = True
            evidence["reason"] = "Sampled pages use a non-Latin alphabet"
        elif foreign_script:
            evidence["script_note"] = (
                "non-Latin script seen in the artwork, dialogue is English"
            )
        elif guesses:
            evidence["script_review_required"] = evidence.get("verdict") == "review"
            evidence["script_note"] = (
                "a script guess on a single page is not corroborated by another page"
            )
        script = _script_on_every_page(scripts)
        if (
            script
            and texts
            and not evidence.get("foreign_script_detected")
            and not _english_dialogue_pages(texts)
        ):
            # OCR noise on a Japanese page can hold enough short words to look
            # like English. More pages may still confirm the book below.
            evidence.update(
                verdict="review",
                script_review_required=True,
                script_on_every_page=script,
                reason=f"Every sampled page looks {script}, none has clear English "
                "dialogue",
            )
    language = _other_latin_language(texts)
    if language and not evidence.get("foreign_script_detected"):
        _mark_other_language(evidence, language)
    _widen_inconclusive_sample(evidence, pages, indexes, executable, texts)
    return evidence
