from __future__ import annotations

from types import SimpleNamespace

import pytest
from PIL import Image

from tankarr import language_audit

ENGLISH = (
    "I don't know what you want from me. We were there when it happened, and "
    "you said it would be fine. Well, it was not fine, was it? Where do we go now?"
)


ENGLISH_2 = (
    "What are you doing here? I thought you went home when the others left us behind."
)
ENGLISH_3 = "We will have to ask the captain if there is another way to cross the river tonight."


def _fake_run(osd_script: str, text: str | list[str], *, confidence: float = 6.0):
    samples = iter(text) if isinstance(text, list) else None

    def run(command, **_kwargs):
        if "osd" in command:
            return SimpleNamespace(
                returncode=0,
                stdout=f"Script: {osd_script}\nScript confidence: {confidence}\n",
                stderr="",
            )
        return SimpleNamespace(
            returncode=0, stdout=next(samples) if samples else text, stderr=""
        )

    return run


def _pages(tmp_path, count=3):
    pages = []
    for index in range(count):
        page = tmp_path / f"p{index}.png"
        Image.new("L", (40, 60), color=255).save(page)
        pages.append(page)
    return pages


def test_english_dialogue_outranks_a_japanese_script_guess_about_the_artwork(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        language_audit.shutil, "which", lambda _name: "/usr/bin/tesseract"
    )
    monkeypatch.setattr(
        language_audit.subprocess,
        "run",
        _fake_run("Japanese", [ENGLISH, ENGLISH_2, ENGLISH_3]),
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["verdict"] == "confirmed"
    assert evidence["foreign_letter_count"] == 0
    assert evidence.get("foreign_script_detected") is False
    assert "artwork" in evidence["script_note"]


def test_a_script_guess_still_refuses_when_the_text_gives_no_english_signal(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        language_audit.shutil, "which", lambda _name: "/usr/bin/tesseract"
    )
    monkeypatch.setattr(
        language_audit.subprocess, "run", _fake_run("Japanese", "ka ta na")
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["verdict"] == "refused"
    assert evidence["reason"] == "Sampled pages use a non-Latin alphabet"


def test_weak_script_guess_with_noisy_all_caps_english_requires_review(
    tmp_path, monkeypatch
):
    dialogue = (
        "WE WERE OUT THERE AND NOW WE CAN SEE THE WAY HOME. "
        "YOU KNOW WHAT THEY WANT AND WHERE THEY WENT. "
    )
    noisy_artwork = " x y z " * 100

    def run(command, **_kwargs):
        if "osd" in command:
            return SimpleNamespace(
                returncode=0,
                stdout="Script: Cyrillic\nScript confidence: 3.33\n",
                stderr="",
            )
        page = int(command[1].rsplit("sample-", 1)[1].split(".", 1)[0])
        text = dialogue + noisy_artwork if page < 3 else noisy_artwork
        return SimpleNamespace(returncode=0, stdout=text, stderr="")

    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(language_audit.subprocess, "run", run)

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Example [English]"],
    )

    assert evidence["poor_english_signal"] is True
    assert evidence["foreign_letter_count"] == 0
    assert evidence["foreign_script_detected"] is False
    assert evidence["verdict"] == "review"
    assert "weak script guess" in evidence["script_note"]
    assert decision["verdict"] == "review"


def test_confident_script_guess_without_foreign_letters_stays_manual_review(
    tmp_path, monkeypatch
):
    # Stylized English lettering can produce a confident but wrong OSD script
    # guess. OCR fragments remain inconclusive and must still require review.
    noise = (
        "CT Wet MD A i ta Be NM aD whim x al a a ko I HT Fe SS d oa al Ne "
        "be ars RE wb ih hk held a BY hy zg be Ww i Ml VJ MI ial Xl bd Se "
        "Ser Wo AS xe LD WA ERS yuan A AN ne w wk We age WAN te t AN "
    ) * 3
    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(
        language_audit.subprocess,
        "run",
        _fake_run("Cyrillic", noise, confidence=6.41),
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["MangaDex English scanlation"],
    )

    assert evidence["foreign_letter_count"] == 0
    assert evidence["poor_english_signal"] is True
    assert evidence["foreign_script_detected"] is False
    assert evidence["verdict"] == "review"
    assert "manual review required" in evidence["script_note"]
    assert decision["verdict"] == "review"
    assert decision["basis"] == "ocr_noise"


def test_weak_script_guess_still_refuses_detected_foreign_letters(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(
        language_audit.subprocess,
        "run",
        _fake_run(
            "Cyrillic", "WE WERE THERE AND WE CAN SEE. Привет мир", confidence=3.33
        ),
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["foreign_letter_count"] >= 3
    assert evidence["foreign_script_detected"] is True
    assert evidence["verdict"] == "refused"


def test_a_script_guess_on_pages_the_ocr_could_not_read_refuses_nothing(
    tmp_path, monkeypatch
):
    """Ghost in the Shell 2 is painted: tesseract failed on every sampled
    page and a 7%-confidence "Cyrillic" guess about the artwork refused the
    only English edition that exists. With no text read, a person decides."""

    def run(command, **_kwargs):
        if "osd" in command:
            return SimpleNamespace(
                returncode=0,
                stdout="Script: Cyrillic\nScript confidence: 7.45\n",
                stderr="",
            )
        return SimpleNamespace(returncode=1, stdout="", stderr="read error")

    monkeypatch.setattr(
        language_audit.shutil, "which", lambda _name: "/usr/bin/tesseract"
    )
    monkeypatch.setattr(language_audit.subprocess, "run", run)

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["verdict"] == "review"
    assert evidence["reason"] == "OCR could not read any sampled page"
    assert evidence.get("foreign_script_detected") is False
    assert "could not read" in evidence["script_note"]


def test_japanese_ocr_fragments_cannot_confirm_english_by_metadata():
    # Representative output from Tesseract's English model on a Japanese
    # Demon Slayer page: short Latin fragments and incidental common words.
    noise = (
        "CT Wet MD A i ta Be NM aD whim x al a a ko I HT Fe SS d oa al Ne "
        "be ars RE wb ih hk held a BY hy zg be Ww i Ml VJ MI ial Xl bd Se "
        "Ser Wo AS xe LD WA eae oe AB ERS yuan A AN ne w wk We age WAN te t AN "
    ) * 3
    evidence = language_audit.classify_english_text([noise])

    assert evidence["word_count"] >= 100
    assert evidence["common_word_count"] >= 3
    assert evidence["poor_english_signal"] is True
    assert evidence["verdict"] == "review"
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Demon Slayer v17 [English]"],
    )
    assert decision["verdict"] == "review"
    assert decision["basis"] == "ocr_noise"


NOISE = (
    "CT Wet MD A i ta Be NM aD whim x al a a ko I HT Fe SS d oa al Ne "
    "be ars RE wb ih hk held a BY hy zg be Ww i Ml VJ MI ial Xl bd Se "
    "Ser Wo AS xe LD WA eae oe AB ERS yuan A AN ne w wk We age WAN te t AN "
)


def _guessing_run(guesses: list[tuple[str, float]], text: str):
    """One script guess per sampled page, in page order."""
    remaining = list(guesses)

    def run(command, **_kwargs):
        if "osd" in command:
            script, confidence = remaining.pop(0)
            return SimpleNamespace(
                returncode=0,
                stdout=f"Script: {script}\nScript confidence: {confidence}\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout=text, stderr="")

    return run


def test_one_page_guessing_a_script_does_not_refuse_the_book(tmp_path, monkeypatch):
    """Official English chapters came back "Arabic" 5.0, "Cyrillic" 15.0 and
    "Greek" 2.2 on one sampled page each, with no non-Latin letter read and
    the other pages disagreeing: Japanese book spines drawn into the art."""
    monkeypatch.setattr(
        language_audit.shutil, "which", lambda _name: "/usr/bin/tesseract"
    )
    guesses = [("Japanese", 0.67), ("Arabic", 5.0), ("Japanese", 0.29)]
    monkeypatch.setattr(
        language_audit.subprocess, "run", _guessing_run(guesses, NOISE * 3)
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["foreign_letter_count"] == 0
    assert evidence["poor_english_signal"] is True
    assert evidence["verdict"] == "review"
    assert evidence.get("foreign_script_detected") is False
    assert "single page" in evidence["script_note"]
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Series 168 (2024) (Digital)"],
    )
    assert decision["verdict"] == "review"
    assert decision["basis"] == "ocr_noise"


def test_the_same_script_on_two_pages_still_refuses_the_book(tmp_path, monkeypatch):
    monkeypatch.setattr(
        language_audit.shutil, "which", lambda _name: "/usr/bin/tesseract"
    )
    # No English dialogue: noisy English fragments remain reviewable under
    # the existing audit rules, covered by the dedicated test above.
    guesses = [("Japanese", 4.2), ("Arabic", 0.5), ("Japanese", 2.5)]
    monkeypatch.setattr(
        language_audit.subprocess, "run", _guessing_run(guesses, "ka ta na")
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)

    assert evidence["verdict"] == "refused"
    assert evidence["foreign_script_detected"] is True
    assert evidence["reason"] == "Sampled pages use a non-Latin alphabet"
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Series v01 (raw)"],
    )
    assert decision["verdict"] == "refused"
    assert decision["basis"] == "foreign_script"


def test_uncorroborated_script_with_sparse_ocr_requires_manual_confirmation(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(
        language_audit.subprocess,
        "run",
        _guessing_run(
            [("Japanese", 6.0), ("Latin", 3.0), ("Unknown", 0.0)], "ka ta na"
        ),
    )

    evidence = language_audit.audit_english_pages(_pages(tmp_path), detect_scripts=True)
    assert evidence["verdict"] == "review"
    assert not evidence["poor_english_signal"]
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Series v01 [English]"],
    )
    assert decision["verdict"] == "review"
    assert decision["basis"] == "script_uncertain"


def _book_run(texts_by_page):
    """Fake tesseract: OCR text chosen by the page a sample was prepared from."""
    sources = {}
    real_prepare = language_audit._prepare_sample

    def prepare(source, prepared):
        sources[str(prepared)] = int(source.stem[1:])
        real_prepare(source, prepared)

    def run(command, **_kwargs):
        if "osd" in command:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        page = sources[command[1]]
        return SimpleNamespace(
            returncode=0, stdout=texts_by_page.get(page, ""), stderr=""
        )

    return prepare, run


def _audit_book(tmp_path, monkeypatch, texts_by_page, count=20):
    prepare, run = _book_run(texts_by_page)
    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(language_audit, "_prepare_sample", prepare)
    monkeypatch.setattr(language_audit.subprocess, "run", run)
    evidence = language_audit.audit_english_pages(
        _pages(tmp_path, count), detect_scripts=True
    )
    decision = language_audit.automatic_english_decision(
        evidence,
        declared_language="en",
        expected_language="en",
        names=["Example v07 (Digital)"],
    )
    return evidence, decision


# 20 pages: first samples are 3, 10 and 16; widened pages are 6, 8, 11 and 13.
SFX = " ".join(["ka", "x", "do", "b", "on", "z", "a", "go"] * 20)


def test_silent_first_samples_widen_to_pages_with_dialogue(tmp_path, monkeypatch):
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {3: SFX, 10: "", 16: "", 6: ENGLISH, 11: ENGLISH_2},
    )

    assert evidence["initial_sample"]["poor_english_signal"] is True
    assert evidence["widened_sample"] == {
        "sampled_pages": 4,
        "confirmed_pages": 2,
        "dialogue_pages": 0,
    }
    assert evidence["verdict"] == "confirmed"
    assert evidence["poor_english_signal"] is False
    assert decision["verdict"] == "confirmed"


def test_one_widened_page_of_dialogue_still_requires_review(tmp_path, monkeypatch):
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {3: SFX, 6: ENGLISH, 8: SFX, 11: SFX, 13: SFX}
    )

    assert evidence["widened_sample"]["confirmed_pages"] == 1
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_foreign_letters_on_a_widened_page_keep_the_book_in_review(
    tmp_path, monkeypatch
):
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {3: SFX, 6: ENGLISH, 8: ENGLISH_2, 11: "Привет мир это"},
    )

    assert evidence["widened_sample"]["confirmed_pages"] == 2
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_a_book_whose_first_samples_confirm_reads_no_extra_pages(tmp_path, monkeypatch):
    evidence, _decision = _audit_book(
        tmp_path, monkeypatch, {3: ENGLISH, 10: ENGLISH_2, 16: ENGLISH_3}
    )

    assert evidence["verdict"] == "confirmed"
    assert "widened_sample" not in evidence


def test_foreign_letters_after_silent_pages_prevent_metadata_fallback(
    tmp_path, monkeypatch
):
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {6: ENGLISH, 8: ENGLISH_2, 11: "Привет мир это"}
    )
    assert decision["verdict"] == "review"
    assert evidence["foreign_letter_count"] > 0


def test_foreign_letters_on_extra_page_prevent_pack_confirmation(tmp_path, monkeypatch):
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {3: SFX, 6: ENGLISH, 8: ENGLISH_2, 13: "Привет мир это"}
    )
    other = {"automatic_decision": {"verdict": "confirmed", "basis": "ocr"}}
    pack = [other] * 4 + [{**evidence, "automatic_decision": decision}]
    checked = language_audit.corroborate_release_language(pack)
    assert checked[-1]["automatic_decision"]["verdict"] == "review"


# OCR of a low-resolution official page: real dialogue lines buried in art
# noise, so the page does not confirm English on its own.
NOISY_DIALOGUE = "I don't know what you want from me " + " ".join(
    ["a", "x", "ok", "b", "y"] * 16
)
NOISY_DIALOGUE_2 = "Where were you when they said that " + " ".join(
    ["a", "x", "ok", "b", "y"] * 16
)


def test_noisy_pages_with_dialogue_lines_confirm_the_book(tmp_path, monkeypatch):
    assert language_audit.classify_english_text([NOISY_DIALOGUE])["verdict"] == "review"

    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {3: NOISY_DIALOGUE, 10: SFX, 16: SFX, 8: NOISY_DIALOGUE_2},
    )

    assert evidence["widened_sample"]["confirmed_pages"] == 0
    assert evidence["widened_sample"]["dialogue_pages"] == 2
    assert evidence["verdict"] == "confirmed"
    assert decision["verdict"] == "confirmed"


def test_one_noisy_dialogue_page_still_requires_review(tmp_path, monkeypatch):
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {3: NOISY_DIALOGUE, 10: SFX, 16: SFX, 8: SFX}
    )

    assert evidence["widened_sample"]["dialogue_pages"] == 1
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_noisy_dialogue_with_foreign_letters_still_requires_review(
    tmp_path, monkeypatch
):
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {3: NOISY_DIALOGUE, 10: SFX, 8: NOISY_DIALOGUE_2, 11: "Привет мир это"},
    )

    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


# Synthetic OCR transcripts of noisy pages in other Latin-script languages.
# Each carries the English look-alikes its language has ("come", "was",
# "will", "her", "has", "for") on top of the same art noise.
_NOISE = " " + " ".join(["a", "x", "ok", "b", "y"] * 16)
NOISY_FOREIGN_LATIN = {
    "french": "Je ne sais pas ce que tu veux de moi, on était là quand",
    "spanish": "No sé qué quieres de mí. Ella come y se va, has visto",
    "italian": "Non so cosa vuoi da me. Come stai? Era lì quando è successo",
    "german": "Was willst du von mir? Er will her, was hat sie gesagt",
    "portuguese": "Não sei o que você quer de mim. Se for assim, ele come",
    "indonesian": "Aku tidak tahu apa yang kamu mau dariku. Kita ada di sana",
}

# A watermark the scanlation group stamps on every page of an untranslated
# raw. It holds four English function words of three letters or more.
WATERMARK = "Please support the author and buy the volume if you can"


@pytest.mark.parametrize("language", sorted(NOISY_FOREIGN_LATIN))
def test_noisy_non_english_latin_dialogue_is_not_english(
    tmp_path, monkeypatch, language
):
    page = NOISY_FOREIGN_LATIN[language] + _NOISE
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {index: page for index in (3, 6, 8, 10, 11, 13, 16)},
    )

    assert evidence["widened_sample"]["dialogue_pages"] == 0
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_repeated_english_watermark_on_raw_pages_is_not_dialogue(tmp_path, monkeypatch):
    raw = WATERMARK + "\n" + SFX
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {index: raw for index in (3, 6, 8, 10, 11, 13, 16)},
    )

    assert evidence["widened_sample"]["dialogue_pages"] == 0
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_one_word_line_on_two_pages_does_not_hide_dialogue(tmp_path, monkeypatch):
    """Sparse OCR splits balloons into one-word lines; "all" is on both pages."""
    pages = {
        3: "THAT\nABOUT\nWITH\nall\n" + _NOISE,
        8: "HOW\nARE\nYOU\nall\n" + _NOISE,
        10: SFX,
        16: SFX,
    }
    evidence, decision = _audit_book(tmp_path, monkeypatch, pages)

    assert evidence["widened_sample"]["dialogue_pages"] == 2
    assert evidence["verdict"] == "confirmed"
    assert decision["verdict"] == "confirmed"


def test_watermark_split_into_one_word_lines_is_not_dialogue(tmp_path, monkeypatch):
    raw = WATERMARK.replace(" ", "\n") + "\n" + SFX
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {index: raw for index in (3, 6, 8, 10, 11, 13, 16)},
    )

    assert evidence["widened_sample"]["dialogue_pages"] == 0
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_english_watermark_on_foreign_dialogue_is_not_dialogue(tmp_path, monkeypatch):
    pages = {
        index: NOISY_FOREIGN_LATIN[language] + "\n" + WATERMARK + _NOISE
        for index, language in zip(
            (3, 6, 8, 10, 11, 13, 16), sorted(NOISY_FOREIGN_LATIN) * 2, strict=False
        )
    }
    evidence, decision = _audit_book(tmp_path, monkeypatch, pages)

    assert evidence["widened_sample"]["dialogue_pages"] == 0
    assert decision["verdict"] == "review"


def test_silent_pages_stay_in_review(tmp_path, monkeypatch):
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {3: SFX, 6: "", 8: SFX, 10: "", 11: SFX, 16: SFX}
    )

    assert evidence["widened_sample"] == {
        "sampled_pages": 4,
        "confirmed_pages": 0,
        "dialogue_pages": 0,
    }
    assert evidence["verdict"] == "review"
    assert decision["verdict"] == "review"


def test_watermarked_raw_cannot_lift_a_pack_to_the_threshold(tmp_path, monkeypatch):
    """Four of five files at 80%: the fourth must not be the watermarked raw."""
    raw = WATERMARK + "\n" + SFX
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {index: raw for index in (3, 6, 8, 10, 11, 13, 16)},
    )
    english = {"automatic_decision": {"verdict": "confirmed", "basis": "ocr"}}
    noisy = {
        "successful_samples": 3,
        "foreign_letter_count": 0,
        "automatic_decision": {"verdict": "review", "basis": "ocr_noise"},
    }
    pack = [english] * 3 + [{**evidence, "automatic_decision": decision}, noisy]

    checked = language_audit.corroborate_release_language(pack)

    assert checked[3]["automatic_decision"]["verdict"] == "review"
    assert checked[4]["automatic_decision"]["verdict"] == "review"


def test_english_dialogue_still_confirms_under_a_repeated_watermark(
    tmp_path, monkeypatch
):
    evidence, decision = _audit_book(
        tmp_path,
        monkeypatch,
        {
            3: WATERMARK + "\n" + NOISY_DIALOGUE,
            10: WATERMARK + "\n" + SFX,
            16: WATERMARK + "\n" + SFX,
            8: WATERMARK + "\n" + NOISY_DIALOGUE_2,
        },
    )

    assert evidence["widened_sample"]["dialogue_pages"] == 2
    assert decision["verdict"] == "confirmed"


@pytest.mark.parametrize("indexes", [(3, 10, 16), (6, 8), (3, 8)])
def test_clean_repeated_credit_cannot_confirm_english(tmp_path, monkeypatch, indexes):
    credit = WATERMARK + " and visit our website for more releases"
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {i: f"{credit} {i}!" for i in indexes}
    )
    assert evidence["verdict"] == "review"
    assert evidence["widened_sample"]["confirmed_pages"] == 0
    assert decision["verdict"] == "review"
    english = {"automatic_decision": {"verdict": "confirmed", "basis": "ocr"}}
    pack = [english] * 4 + [{**evidence, "automatic_decision": decision}]
    assert (
        language_audit.corroborate_release_language(pack)[4]["automatic_decision"][
            "verdict"
        ]
        == "review"
    )


def test_repeated_credit_does_not_count_as_a_second_page(tmp_path, monkeypatch):
    credit = WATERMARK + " and visit our website for more releases"
    evidence, decision = _audit_book(
        tmp_path, monkeypatch, {3: NOISY_DIALOGUE, 6: credit, 8: credit}
    )
    assert evidence["widened_sample"]["confirmed_pages"] == 0
    assert evidence["widened_sample"]["dialogue_pages"] == 1
    assert decision["verdict"] == "review"


FRENCH_PAGES = [
    "Mais vous ne savez pas qui est dans la maison ? On me dit que les autres "
    "sont avec elle. Oh non, a plus tard !",
    "Je suis perdu, et mon ami est encore dans la foret. Il faut partir avec eux "
    "avant la nuit, on a peu de temps.",
    "Vous avez une idee ? Oui, mais elle est tres mauvaise. On y va, no ?",
]
# Shape of real English OCR of a Japanese chapter: short and long nonsense with
# a few accidental English words, and no word of another language.
JAPANESE_NOISE = [
    "Ae SRB is ta BEOR on KASS no eas RLT me TERS of WEAK do BOTY",
    "ENS at SHOR we i RAT as TOMS go FERS it LAE by NURS up a OBS",
    "TASH he KER so BAS my DONT TERY or LUD us i VAS an ROTS in EEL",
]


def _audit_with(tmp_path, monkeypatch, texts, guesses, *, pages=3):
    """Audit pages whose OCR text and (script, confidence) guess are given."""

    read = iter(texts)
    guessed = iter(guesses)

    def run(command, **_kwargs):
        if "osd" in command:
            script, confidence = next(guessed)
            out = f"Script: {script}\nScript confidence: {confidence}\n"
        else:
            out = next(read)
        return SimpleNamespace(returncode=0, stdout=out, stderr="")

    monkeypatch.setattr(language_audit.shutil, "which", lambda _name: "tesseract")
    monkeypatch.setattr(language_audit.subprocess, "run", run)
    audit = language_audit.audit_english_pages(
        _pages(tmp_path, pages), detect_scripts=True
    )
    decision = language_audit.automatic_english_decision(
        audit, declared_language="en", expected_language="en", names=["Example"]
    )
    return {**audit, "automatic_decision": decision}


def _pack_verdict(audit):
    """The verdict after a pack that is otherwise English vouches for its files."""

    english = {"automatic_decision": {"verdict": "confirmed", "basis": "ocr"}}
    audits = language_audit.accept_declared_english_release(
        language_audit.corroborate_release_language([audit, *[english] * 9])
    )
    return audits[0]["automatic_decision"]["verdict"]


def test_french_pages_with_short_english_words_are_not_english(tmp_path, monkeypatch):
    # The word counts alone call these pages English.
    assert language_audit.classify_english_text(FRENCH_PAGES)["verdict"] == "confirmed"

    audit = _audit_with(tmp_path, monkeypatch, FRENCH_PAGES, [("Latin", 6.0)] * 3)

    assert audit["other_language"] == "French"
    assert audit["automatic_decision"]["verdict"] == "review"
    assert audit["automatic_decision"]["basis"] == "other_language"
    assert _pack_verdict(audit) == "review"


def test_french_dialogue_found_only_on_extra_pages_is_not_english(
    tmp_path, monkeypatch
):
    audit = _audit_with(
        tmp_path,
        monkeypatch,
        ["", "", "", *FRENCH_PAGES, ""],
        [("Latin", 1.0)] * 3,
        pages=40,
    )

    assert audit["other_language"] == "French"
    assert _pack_verdict(audit) == "review"


def test_english_dialogue_with_french_phrases_stays_english(tmp_path, monkeypatch):
    texts = [f"{ENGLISH} Mais oui, elle est avec vous.", ENGLISH_2, ENGLISH_3]

    audit = _audit_with(tmp_path, monkeypatch, texts, [("Latin", 3.0)] * 3)

    assert "other_language" not in audit
    assert audit["automatic_decision"]["verdict"] == "confirmed"


def test_japanese_guessed_on_every_page_outweighs_accidental_english_words(
    tmp_path, monkeypatch
):
    assert (
        language_audit.classify_english_text(JAPANESE_NOISE)["verdict"] == "confirmed"
    )
    guesses = [("Japanese", 3.47), ("Japanese", 1.18), ("Japanese", 1.38)]

    audit = _audit_with(tmp_path, monkeypatch, JAPANESE_NOISE, guesses)

    assert audit["automatic_decision"]["verdict"] == "review"
    assert audit["automatic_decision"]["basis"] == "script_uncertain"
    assert _pack_verdict(audit) == "review"


@pytest.mark.parametrize(
    "guesses",
    [
        # Guesses about the artwork of official English books disagree...
        [("Cyrillic", 3.21), ("Cyrillic", 1.82), ("Japanese", 1.0)],
        # ...or have next to no confidence on some page.
        [("Cyrillic", 0.42), ("Cyrillic", 1.43), ("Cyrillic", 1.33)],
    ],
)
def test_uneven_script_guesses_do_not_question_the_text(tmp_path, monkeypatch, guesses):
    audit = _audit_with(tmp_path, monkeypatch, JAPANESE_NOISE, guesses)

    assert audit["automatic_decision"]["verdict"] == "confirmed"


def test_english_on_extra_pages_outweighs_a_script_on_every_first_page(
    tmp_path, monkeypatch
):
    audit = _audit_with(
        tmp_path,
        monkeypatch,
        [*JAPANESE_NOISE, ENGLISH, ENGLISH_2, ENGLISH_3, ""],
        [("Japanese", 1.5)] * 3,
        pages=40,
    )

    assert audit["automatic_decision"]["verdict"] == "confirmed"
