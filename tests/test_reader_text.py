from __future__ import annotations

import asyncio
import json
import sys
import textwrap
import time
import zipfile
from io import BytesIO

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw, ImageFont

from tankarr import index_worker, reader_text, reader_text_index
from tankarr.index_audit import index_findings
from tankarr.reader_index import indexes
from tankarr.reader_layout import Evidence, analyse, contents_candidates, tidy
from tankarr.reader_scan import inventory
from tankarr.reader_text_index import ReaderText, _between, save
from tests.test_native_reader import seed_reader, setup_review, wait_for_library

ROOT = "/api/reader/index"


def row(text, x=0.3, y=0.5, w=0.3, h=0.03):
    return [text, 0.9, x, y, w, h]


def volume(count, texts):
    """Pages of a volume. ``texts`` maps a page to its lines, top to bottom."""
    return [
        {
            "w": 800,
            "h": 1200,
            "rows": [
                line if isinstance(line, list) else row(line, y=0.8 - 0.06 * k)
                for k, line in enumerate(texts.get(page, ["HEY!"]))
            ],
        }
        for page in range(count)
    ]


def contents(entries):
    return ["Contents", *[f"Chapter {n} ........ {page}" for n, page in entries]]


FOUR = {2: contents([(9, 5), (10, 29), (11, 53), (12, 78)])}
HEADINGS = {
    5: ["Chapter 9"],
    29: ["Chapter 10"],
    53: ["Chapter 11"],
    78: ["Chapter 12"],
}
OPENINGS = [["9", 5], ["10", 29], ["11", 53], ["12", 78]]


def test_contents_and_headings_together_are_certain():
    result = analyse(volume(100, {**FOUR, **HEADINGS}), Evidence())
    assert (result.outcome, result.sections) == ("certain", OPENINGS)


def test_constant_shift_between_printed_and_file_pages():
    shifted = {page + 4: text for page, text in HEADINGS.items()}
    result = analyse(volume(104, {**FOUR, **shifted}), Evidence())
    assert result.outcome == "certain"
    assert result.sections == [[n, page + 4] for n, page in OPENINGS]


def test_overlooked_titles_do_not_make_a_result_certain():
    # The printed contents are some pages early and the titles say «File», not «Chapter».
    # Reading them as chapters misses two titles and used to look more certain.
    names = {10: "Monster", 11: "Change", 12: "Inside", 13: "Memoirs", 14: "Future"}
    printed = {10: 3, 11: 35, 12: 75, 13: 107, 14: 147}
    opened = {10: 9, 11: 39, 12: 78, 13: 111, 14: 151}
    lines = [row("SOMMAIRE", y=0.6)]
    for k, n in enumerate(names):
        y = 0.56 - 0.02 * k
        lines.append(row(f"FILE {n} {names[n]}", 0.4, y, 0.2, 0.02))
        lines.append(row(str(printed[n]), 0.7, y, 0.02, 0.02))
    texts = {4: lines, 50: ["Chapter 10"], 190: ["Chapter 3"]}
    for n, page in opened.items():
        texts[page] = (
            [f"FILE {n} {names[n]}"] if n in (10, 14) else [names[n], f"FILE {n}"]
        )
    result = analyse(volume(196, texts), Evidence())
    near = all(abs(page - opened[int(n)]) <= 2 for n, page in result.sections)
    assert result.outcome != "certain" or near


def test_a_jump_from_the_printed_pages_is_never_certain():
    # Speech that looks like a title must not drag the last chapters along.
    numbers = [(28, 3), (29, 23), (30, 41), (31, 60), (32, 78), (33, 96)]
    late = [(34, 114, 123), (35, 132, 141), (36, 150, 159), (37, 167, 176)]
    entries = numbers + [(n, printed) for n, printed, _ in late]
    texts = {2: contents(entries)}
    texts |= {page: [f"Chapter {n}"] for n, page in numbers}
    texts |= {page: [f"Chapter {n}"] for n, _, page in late}
    assert analyse(volume(189, texts), Evidence()).outcome != "certain"


def test_headings_alone_need_a_neighbour_to_be_certain():
    pages = volume(100, HEADINGS)
    assert analyse(pages, Evidence(volume="2")).outcome != "certain"
    evidence = Evidence(volume="2", neighbours={"1": ("1", "8")})
    result = analyse(pages, evidence)
    assert result.outcome != "certain" or result.sections == OPENINGS


def test_missing_listed_chapter_is_never_published():
    headings = {k: v for k, v in HEADINGS.items() if k != 53}
    listed = Evidence(expected=[["9", "10", "11", "12"]])
    assert analyse(volume(100, headings), listed).outcome != "certain"


def test_irregular_lengths_are_accepted_only_when_both_sides_agree():
    entries = [(1, 5), (2, 12), (3, 90), (4, 96)]
    headings = {page: [f"Chapter {n}"] for n, page in entries}
    pages = volume(120, {2: contents(entries), **headings})
    assert analyse(pages, Evidence()).outcome == "certain"
    assert analyse(volume(120, headings), Evidence()).outcome == "none"


def test_catalogue_lengths_contradicted_by_the_pages_are_no_suggestion():
    evidence = Evidence(
        expected=[["1", "2", "3"]], lengths=[{"1": 60, "2": 60, "3": 60}]
    )
    pages = volume(180, {20: ["Chapter 2"], 40: ["Chapter 3"], 5: ["Chapter 1"]})
    assert analyse(pages, evidence).outcome != "certain"


FABLE = dict(
    zip(range(108, 119), (4, 22, 40, 58, 75, 90, 108, 126, 144, 161, 179), strict=True)
)
DECLARED = (21, 18, 18, 17, 15, 18, 18, 18, 17, 18, 20)
FABLE_CATALOGUE = Evidence(
    expected=[[str(n) for n in FABLE]],
    lengths=[dict(zip(map(str, FABLE), DECLARED, strict=True))],
)


def test_catalogue_lengths_do_not_replace_unread_titles():
    # Two titles fit the declared lengths minus two pages, the other nine do not.
    texts = {FABLE[n]: [f"Chapter {n} /"] for n in (108, 109)}
    assert analyse(volume(199, texts), FABLE_CATALOGUE).outcome != "certain"


def test_ones_read_as_letters_are_not_roman_numbers():
    read = "108 109 IIo III II2 II3 II4 II5 II6 II7 II8".split()
    texts = {p: [f"Chapter {t} /"] for p, t in zip(FABLE.values(), read, strict=True)}
    result = analyse(volume(199, texts), FABLE_CATALOGUE)
    # The catalogue pulls the first opening a little towards the cover.
    assert result.sections[1:] == [[str(n), p] for n, p in FABLE.items()][1:]


def test_roman_titles_are_still_read():
    opened = {"I": 5, "II": 29, "III": 53, "IV": 78}
    texts = {page: [f"Chapter {n}"] for n, page in opened.items()}
    listed = Evidence(expected=[["1", "2", "3", "4"]])
    result = analyse(volume(100, texts), listed)
    assert result.sections == [["1", 5], ["2", 29], ["3", 53], ["4", 78]]


def test_title_glued_to_its_number_keeps_the_number():
    listed = ["Contents"]
    listed += ["Lesson 104 Moonlight ... 5", "LeSSon105LOVE LOVE ... 29"]
    listed += ["Lesson106 Great Teacher ... 53", "Lesson 107 Onizuka ... 78"]
    headings = {5: ["Lesson 104"], 29: ["Lesson 105"], 53: ["Lesson 106"]}
    result = analyse(
        volume(100, {2: listed, **headings, 78: ["Lesson 107"]}), Evidence()
    )
    assert result.sections == [["104", 5], ["105", 29], ["106", 53], ["107", 78]]


def test_unreadable_number_in_the_contents_is_skipped():
    listed = [line.replace("Chapter 10", "Chapter L0") for line in FOUR[2]]
    result = analyse(volume(100, {2: listed, **HEADINGS}), Evidence())
    assert {page for _, page in result.sections} <= {5, 29, 53, 78}


def test_title_with_the_end_does_not_close_a_chapter():
    entries = [(127, 5), (128, 51), (129, 97)]
    texts = {page: [f"Episode {n}: Plain"] for n, page in entries}
    texts[5] = ["Episode 127: Night of The End"]
    texts[2] = ["Contents", *[f"Episode {n} ...... {page}" for n, page in entries]]
    result = analyse(volume(140, texts), Evidence())
    assert result.sections == [["127", 5], ["128", 51], ["129", 97]]


def test_series_name_and_volume_line_are_not_chapters():
    titles = [("Prologue", 5), ("Harbour", 35), ("Lanterns", 67), ("Return", 95)]
    lines = ["Contents", "Vol ....... 3", "Quiet Island ....... 4"]
    lines += [f"{name} ........ {page}" for name, page in titles]
    pages = volume(130, {2: lines, **{page: [name] for name, page in titles}})
    result = analyse(pages, Evidence(series="Quiet Island"))
    assert result.sections == [list(entry) for entry in titles]
    assert result.outcome == "certain"


def test_reversed_archives_are_left_alone():
    pages = volume(100, {**FOUR, **HEADINGS})
    for number, page in enumerate(pages):
        page["rows"].append(row(str(number), y=0.03, h=0.02))
    assert analyse(pages[::-1], Evidence()).outcome == "none"


def test_tidy_splits_leaders_and_repairs_digits():
    rows = tidy([row("The Bridge ..... 47"), row("Chapter 5G"), row("Chapter 1Q")])
    assert [r[0] for r in rows] == ["The Bridge", "47", "Chapter 56", "Chapter ?"]


def test_long_dotted_lines_do_not_block_the_analysis():
    lines = ["Chapter 5 " + ". " * 145, "a" + "." * 298 + "x", "chapter" + " " * 290]
    started = time.monotonic()
    pages = volume(40, dict.fromkeys(range(40), lines))
    assert analyse(pages, Evidence()).outcome != "certain"
    assert time.monotonic() - started < 10
    assert [r[0] for r in tidy([row("The Bridge " + "." * 90 + " 47")])] == [
        "The Bridge",
        "47",
    ]


def test_only_contents_pages_are_read_again():
    pages = volume(60, {**FOUR, 5: ["Chapter 9"], 40: contents([(1, 2), (2, 9)])})
    assert contents_candidates(pages) == [2]


def test_enlarged_contents_replace_a_worse_reading():
    blurred = {2: ["Contents", "Chapter 9", "Chapter 10", "Chapter 11", "Chapter 12"]}
    pages = volume(100, {**blurred, 5: ["Chapter 9"], 53: ["Chapter 11"]})
    clear = volume(100, FOUR)[2]["rows"]
    assert analyse(pages, Evidence()).outcome != "certain"
    assert analyse(pages, Evidence(), {"2": clear}).sections == OPENINGS


def test_lists_between_neighbours():
    around = {"1": ("1", "8"), "3": ("13", "20")}
    assert _between(2.0, around, {9.0, 10.0, 10.5, 11.0, 12.0}) == [
        ["9", "10", "11", "12"],
        ["9", "10", "10.5", "11", "12"],
    ]
    assert ["9", "10", "11"] in _between(2.0, {"0": ("1", "4"), "1": ("5", "8")}, set())


@pytest.mark.parametrize(
    "pages",
    [
        None,
        [],
        [{"w": 0, "h": 1, "rows": []}] * 2,
        [{"w": 1, "h": 1, "rows": [["x", 1, 1, 1, 1]]}] * 2,
        [{"w": 1, "h": 1, "rows": [["x" * 301, 1, 0, 0, 0, 0]]}] * 2,
        [{"w": 1, "h": 1, "rows": [["x", float("inf"), 0, 0, 0, 0]]}] * 2,
    ],
)
def test_malformed_page_text_is_refused(pages):
    assert not reader_text.valid(pages, {}, 2)


def long_review(app, db, client, count=100):
    """The seeded book as a volume of ``count`` pages that waits in review."""
    setup_review(app, db, client)
    settings = app.state.settings
    with db.connect() as conn:
        conn.execute("UPDATE chapter_release SET pages=? WHERE id='book-1'", (count,))
    with db.connect() as conn:
        digest = conn.execute(
            "SELECT library_sha256 FROM chapter_release WHERE id='book-1'"
        ).fetchone()[0]
    record = {"source": "review", "release_id": "book-1", "pages": count}
    (settings.data_dir / "reader-scans.json").write_text(json.dumps({digest: record}))
    return digest


@pytest.mark.parametrize("confirmed", [True, False])
def test_worker_text_is_published_only_when_allowed(tmp_path, confirmed):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        digest = long_review(app, db, client)
        app.state.settings.reader_confirm_ocr = confirmed
        job = client.post(ROOT + "/claim", json={"engine": "text"}).json()
        assert (job["id"], job["pages"]) == ("book-1", 100)
        assert app.state.reader_workers.holds(digest)
        assert app.state.reader_workers.seen("text", 900)
        bad = client.post(ROOT + "/proposal", json={**job, "pages": []})
        assert bad.status_code == 422
        text = {"pages": volume(100, {**FOUR, **HEADINGS}), "enlarged": {}}
        done = client.post(ROOT + "/proposal", json={**job, **text})
        answer = done.json()
        language = answer.pop("language")
        assert answer == {"review": not confirmed, "suggested": not confirmed}
        assert (language["series"], language["number"]) == ("Reader Example", "1")
        assert (language["expected"], language["verdict"]) == ("en", "unconfirmed")
        entry = indexes(app.state.settings.data_dir)[digest]
        found = ("ocr", "sections") if confirmed else ("review", "suggested")
        assert (entry["source"], entry[found[1]]) == (found[0], OPENINGS)
        if confirmed:
            assert client.post(ROOT + "/claim", json={"engine": "text"}).json() is None
        else:
            # An estimate may be read again while its reads last, then it leaves the queue.
            for _ in range(2):
                again = client.post(ROOT + "/claim", json={"engine": "text"}).json()
                assert again and again["id"] == "book-1"
                client.post(ROOT + "/proposal", json={**again, **text})
            assert client.post(ROOT + "/claim", json={"engine": "text"}).json() is None
            entry = indexes(app.state.settings.data_dir)[digest]
            assert entry["text_reads"] == 3
            # The last read publishes the best index there is: no review waits.
            assert entry["source"] == "ocr" and entry["sections"] == OPENINGS
            assert entry["estimated"] is True


def test_unresolved_text_publishes_single_when_reads_run_out(tmp_path):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        digest = long_review(app, db, client)
        job = client.post(ROOT + "/claim", json={"engine": "text"}).json()
        done = client.post(
            ROOT + "/proposal", json={**job, "pages": volume(100, {}), "enlarged": {}}
        )
        assert done.json()["review"] is True and done.json()["suggested"] is False
        entry = indexes(app.state.settings.data_dir)[digest]
        assert entry["source"] == "review" and "worker" not in entry
        # The text pass may retry while its reads last; the last one
        # publishes instead of answering with another review round.
        for last in (False, True):
            job = client.post(ROOT + "/claim", json={"engine": "text"}).json()
            assert job and job["id"] == "book-1"
            done = client.post(
                ROOT + "/proposal",
                json={**job, "pages": volume(100, {}), "enlarged": {}},
            )
            assert done.json()["review"] is True and done.json()["suggested"] is last
        # No pass found any chapter structure: the book leaves review as a
        # single-chapter volume, flagged for the supervisor, and no pass
        # claims it again.
        entry = indexes(app.state.settings.data_dir)[digest]
        assert entry["source"] == "single" and entry["estimated"] is True
        assert entry["text_reads"] == 3
        assert client.post(ROOT + "/claim", json={"engine": "text"}).json() is None
        assert client.post(ROOT + "/claim", json={"engine": "vision"}).json() is None


def test_late_text_never_replaces_a_manual_index(tmp_path):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        digest = long_review(app, db, client)
        settings = app.state.settings
        pass_ = ReaderText(settings, db)
        found = pass_.next_volume()
        assert found["library_sha256"] == digest
        record = {
            "source": "manual",
            "sections": [["1", 0]],
            "release_id": "book-1",
            "pages": 100,
        }
        (settings.data_dir / "reader-scans.json").write_text(
            json.dumps({digest: record})
        )
        pages = volume(100, {**FOUR, **HEADINGS})
        assert save(settings, db, found, pages, {}) is None
        assert indexes(settings.data_dir)[digest] == record


def test_server_waits_for_workers_and_never_shares_a_volume(tmp_path):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        digest = long_review(app, db, client)
        settings, queue = app.state.settings, app.state.reader_workers
        local = ReaderText(settings, db)
        local.queue, queue.local = queue, local
        local.reading = digest
        assert client.post(ROOT + "/claim", json={"engine": "text"}).json() is None
        local.reading = None
        assert client.post(ROOT + "/claim", json={"engine": "text"}).json()
        assert local.next_volume() is None
        settings.reader_index_workers = False
        assert not queue.seen("text", 900)


def test_page_reader_process(tmp_path, monkeypatch):
    """Protocol with the separate process, without the optional OCR package."""
    app, db = seed_reader(tmp_path)
    fake = tmp_path / "fake.py"
    fake.write_text(
        textwrap.dedent(
            """
            import json, sys, zipfile
            request = json.load(sys.stdin)
            assert len(zipfile.ZipFile(request["path"]).namelist()) >= 2
            for name in request["names"]:
                print(json.dumps({"w": 8, "h": 12, "rows": []}), flush=True)
            print(json.dumps({"enlarged": {}}), flush=True)
            """
        )
    )
    with TestClient(app) as client:
        wait_for_library(client)
        setup_review(app, db, client)
        settings = app.state.settings
        pass_ = ReaderText(settings, db)
        found = pass_.next_volume()
        real = asyncio.create_subprocess_exec

        def start(*command, **options):
            assert command[-2:] == ("-m", "tankarr.reader_text")
            assert options["env"]["OMP_NUM_THREADS"] == "1"
            return real(sys.executable, str(fake), **options)

        monkeypatch.setattr(reader_text_index.asyncio, "create_subprocess_exec", start)
        pages, enlarged = asyncio.run(pass_.read(found))
        assert (len(pages), enlarged) == (2, {})
        settings.reader_page_ocr = False
        assert asyncio.run(pass_.read(found)) is None


@pytest.mark.parametrize("mark", ["single", "excluded"])
def test_audit_skips_books_marked_as_having_no_chapters(tmp_path, mark):
    app, db = seed_reader(tmp_path)
    with TestClient(app) as client:
        wait_for_library(client)
        with db.connect() as conn:
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-1'",
                ("a" * 64,),
            )
            conn.execute(
                "UPDATE chapter_release SET library_sha256=? WHERE id='book-2'",
                ("b" * 64,),
            )
        # Without any scan the library does not use chapter indexes at all.
        assert index_findings(db) == {}
        path = "/api/reader/books/book-1/index"
        payload = {"revision": "a" * 64, "sections": []}
        assert client.put(path, json=payload).status_code == 422
        assert client.put(path, json={**payload, mark: True}).status_code == 200
        found = index_findings(db)["series-1"][0]
        assert (found["code"], found["book_numbers"]) == (
            "missing_chapter_index",
            ["2"],
        )
        # One series reads only that series' books, with the same verdict.
        assert index_findings(db, "series-1") == index_findings(db)
        assert index_findings(db, "no-such-series") == {}
        assert {row["manga_id"] for row in inventory(db, "series-1")} == {"series-1"}
        assert inventory(db, "no-such-series") == []
        report = client.get("/api/metadata/audit").json()
        assert report["counts"]["missing_chapter_index"] == 1
        status = client.get(ROOT).json()
        assert (status["single"], status["pending"]) == (1, 1)
        # A marked book is never read again by any pass.
        app.state.settings.reader_auto_index = True
        assert ReaderText(app.state.settings, db).next_volume() is None
        payload = {"revision": "b" * 64, "sections": [["1", 0]]}
        path = "/api/reader/books/book-2/index"
        # An unknown page count is no reason to refuse (it was a 500).
        with db.connect() as conn:
            conn.execute("UPDATE chapter_release SET pages=NULL WHERE id='book-2'")
        assert client.put(path, json=payload).status_code == 200
        assert index_findings(db) == {}


class Now:
    """A pool that runs at once."""

    def submit(self, call, *args):
        value = call(*args)
        return type("Done", (), {"result": lambda self: value})()


def test_worker_keeps_page_order_and_reads_contents_again(monkeypatch):
    texts = volume(30, FOUR)
    monkeypatch.setattr(index_worker, "_read_page", lambda data: texts[int(data)])
    monkeypatch.setattr(
        index_worker, "_read_contents", lambda data: {"rows": [row(f"big {data}")]}
    )
    beats = []
    text = index_worker.read_volume(Now(), 2, 30, str, lambda: beats.append(1))
    assert text["pages"] == texts
    assert text["enlarged"] == {"2": [row("big 2")]}
    assert len(beats) >= 30


@pytest.mark.skipif(not reader_text.installed(), reason="needs the ocr extra")
def test_real_engine_reads_a_volume(tmp_path):
    def page(lines):
        image = Image.new("RGB", (900, 1300), "white")
        draw = ImageDraw.Draw(image)
        for k, line in enumerate(lines):
            draw.text((90, 150 + 110 * k), line, "black", ImageFont.load_default(52))
        out = BytesIO()
        image.save(out, "PNG")
        return out.getvalue()

    texts = {2: contents([(1, 6), (2, 14), (3, 22)])}
    texts |= {6: ["Chapter 1"], 14: ["Chapter 2"], 22: ["Chapter 3"]}
    reader = reader_text.PageReader()
    data = [page(texts.get(i, [])) for i in range(30)]
    path = tmp_path / "book.cbz"
    with zipfile.ZipFile(path, "w") as archive:
        for i, raw in enumerate(data):
            archive.writestr(f"{i:03}.png", raw)
    pages = [reader.page(raw) for raw in data]
    enlarged = reader_text.enlarge(
        pages, lambda i: reader.read(data[i], reader_text.CONTENTS_SIDE)
    )
    assert reader_text.valid(pages, enlarged, 30)
    result = analyse(pages, Evidence(), enlarged)
    assert result.sections == [["1", 6], ["2", 14], ["3", 22]]
    assert result.outcome == "certain"
    assert reader.page(b"broken") == {"w": 1, "h": 1, "rows": []}
