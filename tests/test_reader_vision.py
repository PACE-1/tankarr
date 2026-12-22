from __future__ import annotations

import asyncio
import json

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from tankarr import reader_vision
from tankarr.config import Settings
from tankarr.reader_headings import parse, resolve
from tankarr.reader_vision import validate_model
from tests.test_native_reader import seed_reader, wait_for_library

SERVER = "http://192.0.2.10:11434"
TESTED = "qwen3-vl:4b-instruct"


def book(openings, count=100):
    """Answers for a whole volume: NO everywhere except on the given pages."""
    return {page: openings.get(page, "NO") for page in range(count)}


@pytest.mark.parametrize(
    ("answer", "number", "title"),
    [
        ("YES | 12 | The Bridge", "12", "The Bridge"),
        ("YES | Chapter 31: Tradition (Part 2)", "31", "Tradition (Part 2"),
        ("YES | CHAPTER TWENTY-ONE - Rain", "21", "Rain"),
        ("YES | CALAMITY #3 Rise", "3", "CALAMITY"),
        ("YES | 7.5 | -", "7.5", ""),
        ("YES | - | A New Dawn", None, "A New Dawn"),
        ("YES | One Day | -", None, "One Day"),
    ],
)
def test_parse_reads_numbers_and_titles(answer, number, title):
    heading = parse(answer)
    assert (heading["number"], heading["title"]) == (number, title)


@pytest.mark.parametrize(
    "answer",
    ["NO", "CONTENTS", "", "YES", "YES | - | -", "YES | Vol. 3", "YES | 40-47"]
    + ["YES | - | Afterword", "YES | - | Characters", "maybe | 4"],
)
def test_parse_ignores_pages_without_a_chapter(answer):
    assert parse(answer) is None


def test_final_and_closing_headings_are_told_apart():
    assert parse("YES | Final Chapter | Home")["final"]
    assert parse("YES | Chapter 4 - The End")["closing"]


FOUR = {5: "YES | 9 | A", 28: "YES | 10 | B", 52: "YES | 11 | C", 77: "YES | 12 | D"}


def test_consecutive_numbers_need_independent_evidence():
    sections = [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    assert resolve(100, book(FOUR)) == (sections, False)
    assert resolve(100, book(FOUR), previous="8") == (sections, True)
    # The next volume vouches for the last chapter, never for the first one.
    assert resolve(100, book(FOUR), following="13") == (sections, False)
    assert resolve(100, book(FOUR), previous="8", following="13") == (sections, True)
    assert resolve(100, book(FOUR), previous="7") == (sections, False)
    assert resolve(100, book(FOUR), previous="8", following="15")[1] is False
    listed = [["9", "10", "11", "12"]]
    assert resolve(100, book(FOUR), expected=listed) == (sections, True)


def test_missing_listed_chapter_is_never_certain():
    listed = [["9", "10", "11", "12", "13"]]
    sections, certain = resolve(100, book(FOUR), expected=listed)
    assert not certain and sections[0] == ["9", 5]


def test_long_tail_may_hide_a_missed_last_chapter():
    assert resolve(130, book(FOUR, 130), previous="8")[1] is False
    assert resolve(130, book(FOUR, 130), previous="8", following="13")[1] is True


def test_volume_number_on_the_cover_is_not_a_chapter():
    pages = {0: "YES | 1 | -", 3: "YES | 1 | A", 28: "YES | 2 | B", 52: "YES | 3 | C"}
    pages[77] = "YES | 4 | D"
    sections, certain = resolve(100, book(pages), volume=1)
    assert sections[0] == ["1", 3] and certain


def test_unexplained_heading_and_second_opening_block_certainty():
    extra = {**FOUR, 40: "YES | - | Something Else Entirely"}
    assert resolve(100, book(extra), previous="8")[1] is False
    twice = {**FOUR, 41: "YES | 10 | B"}
    # A repeated running title keeps its chapter, but the start is no longer certain.
    assert resolve(100, book(twice), previous="8") == (
        [["9", 5], ["10", 28], ["11", 52], ["12", 77]],
        False,
    )


def test_running_titles_start_at_their_first_page():
    pages = {p: "YES | Chapter 1 | North" for p in range(4, 40, 2)}
    pages |= {p: "YES | Chapter 2 | South" for p in range(40, 70, 2)}
    pages |= {p: "YES | Chapter 3 | East" for p in range(70, 100, 2)}
    sections, certain = resolve(100, book(pages), volume=1)
    assert sections == [["1", 4], ["2", 40], ["3", 70]] and certain


def test_contents_series_title_and_end_pages_are_not_openings():
    pages = {
        2: "YES | 1 | A",
        3: "YES | 4 | D",
        6: "YES | CHAPTER ONE",
        27: "YES | Chapter 1 - End",
        28: "YES | CHAPTER TWO",
        52: "YES | CHAPTER THREE",
        60: "YES | - | Reader Example",
        77: "YES | CHAPTER FOUR",
    }
    sections, certain = resolve(100, book(pages), series="Reader Example", volume=1)
    assert sections == [["1", 6], ["2", 28], ["3", 52], ["4", 77]] and certain


def test_titles_without_a_number_fill_gaps_between_known_chapters():
    listed = [["9", "10", "11", "12"]]
    complete = [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    pages = {**FOUR, 77: "YES | Final Chapter"}
    assert resolve(100, book(pages), expected=listed) == (complete, True)
    # The title could belong to an extra: a proposal, never a certain result.
    pages[52] = "YES | - | Lighthouse"
    assert resolve(100, book(pages), expected=listed) == (complete, False)
    # Two titles for one missing number: nothing says which one it is.
    pages[62] = "YES | - | Harbour"
    sections, certain = resolve(100, book(pages), expected=listed)
    assert ["11", 52] not in sections and not certain


def test_volume_number_on_a_front_page_does_not_hide_the_first_chapter():
    pages = {
        0: "YES | 7 | -",
        1: "YES | 7 | -",
        3: "YES | 7 | King of the Hill",
        28: "YES | Chapter 2 | B",
        52: "YES | Chapter 3 | C",
        77: "YES | 4 | D",
    }
    sections, certain = resolve(100, book(pages), volume=7, previous="3")
    assert sections == [["1", 3], ["2", 28], ["3", 52], ["4", 77]]
    # Its number was worked out, not read.
    assert not certain


def test_volume_number_beside_the_first_chapter_is_not_a_contents_page():
    pages = {4: "YES | 3 | -", 5: "YES | 9 | A", 28: "YES | 10 | B"}
    pages |= {52: "YES | 11 | C", 77: "YES | 12 | D"}
    sections = [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    assert resolve(100, book(pages), volume=3, previous="8") == (sections, True)


def test_first_chapters_numbered_like_the_volume_are_kept():
    pages = {5: "YES | 9 | A", 52: "YES | 11 | C", 77: "YES | 12 | D"}
    pages[28] = "YES | - | Bridge"
    sections, _ = resolve(100, book(pages), volume=9, previous="8")
    assert sections == [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    pages = {
        5: "YES | 1 | A",
        28: "YES | - | Bridge",
        52: "YES | 3 | C",
        77: "YES | 4 | D",
    }
    sections, certain = resolve(100, book(pages), volume=1)
    assert sections == [["1", 5], ["2", 28], ["3", 52], ["4", 77]] and not certain


def test_missing_number_does_not_drop_the_chapters_before_it():
    pages = {5: "YES | 9 | A", 52: "YES | 11 | C", 77: "YES | 12 | D"}
    sections, certain = resolve(100, book(pages), previous="8")
    assert sections == [["9", 5], ["11", 52], ["12", 77]] and not certain


def test_first_title_without_a_number_is_only_proposed():
    pages = {5: "YES | - | A Long Road", 28: "YES | 10 | B"}
    pages |= {52: "YES | 11 | C", 77: "YES | 12 | D"}
    complete = [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    assert resolve(100, book(pages), previous="8") == (complete, False)
    assert resolve(100, book(pages), previous="8", following="13") == (complete, False)
    listed = [["9", "10", "11", "12"]]
    assert resolve(100, book(pages), expected=listed) == (complete, False)
    # Two titles for one missing number: nothing says which one it is.
    pages[14] = "YES | - | Harbour"
    assert resolve(100, book(pages), previous="8")[0] == complete[1:]
    # Far more chapters missing than titles found.
    del pages[14]
    assert resolve(100, book(pages), previous="2")[0] == complete[1:]


def test_missing_first_chapter_is_never_certain():
    for start in (28, 12):
        pages = {start: "YES | 2 | B", 52: "YES | 3 | C", 77: "YES | 4 | D"}
        assert resolve(100, book(pages), volume=1, following="5")[1] is False


def test_short_chapter_list_does_not_hide_a_first_or_last_chapter():
    sections = [["9", 5], ["10", 28], ["11", 52], ["12", 77]]
    short = ["9", "10", "11", "12"]
    assert resolve(100, book(FOUR), expected=[short]) == (sections, True)
    # Another source or a neighbouring volume knows of one more chapter.
    for longer in (["8", *short], [*short, "13"]):
        assert resolve(100, book(FOUR), expected=[short, longer])[1] is False
    assert resolve(100, book(FOUR), expected=[short], previous="7")[1] is False
    assert resolve(100, book(FOUR), expected=[short], following="14")[1] is False
    # Numbers that restart in every volume leave no such hole.
    assert resolve(100, book(FOUR), expected=[short], following="1")[1] is True


def test_implausible_lengths_stay_in_review():
    late = {60: "YES | 1 | A", 70: "YES | 2 | B", 80: "YES | 3 | C"}
    assert resolve(100, book(late), volume=1)[1] is False
    assert resolve(100, book({}), previous="3") == ([], False)


@pytest.mark.parametrize(
    "name", ["qwen3-vl:235b-cloud", "model:cloud", "../x", "http://x/y", "a b"]
)
def test_hosted_or_malformed_models_are_rejected(name):
    with pytest.raises(ValueError):
        validate_model(name)


def test_server_address_must_be_local():
    assert Settings(reader_vision_url=SERVER + "/").reader_vision_url == SERVER
    assert Settings(reader_vision_url="").reader_vision_url is None
    for url in ("https://models.example.com", "http://user:x@nas.local", "ftp://nas"):
        with pytest.raises(ValueError):
            Settings(reader_vision_url=url)


def prepare(app, database, tmp_path, **changes):
    """One unresolved two-page volume, as the automatic scan leaves it."""
    import hashlib
    from pathlib import Path

    row = database.get_chapter("book-1")
    digest = hashlib.sha256(Path(row["library_path"]).read_bytes()).hexdigest()
    database.mark_chapter_downloaded("book-1", Path(row["library_path"]), digest)
    entry = {"release_id": "book-1", "pages": 2, "source": "review"}
    scans = tmp_path / "data" / "reader-scans.json"
    scans.write_text(json.dumps({digest: entry}))
    vision = app.state.reader_vision
    values = {"reader_auto_index": True, "reader_vision_url": SERVER, **changes}
    for name, value in values.items():
        setattr(vision.settings, name, value)
    return vision, digest, lambda: json.loads(scans.read_text())[digest]


def answering(*texts):
    replies = iter(texts)
    return lambda request: httpx.Response(200, json={"response": next(replies)})


@respx.mock
def test_volume_is_read_once_and_only_suggested_by_default(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    vision, _, entry = prepare(app, database, tmp_path)
    calls = respx.post(SERVER + "/api/generate").mock(
        side_effect=answering("YES | 1 | A", "YES | 2 | B")
    )
    monkeypatch.setattr(
        reader_vision, "resolve", lambda *a, **k: ([["1", 0], ["2", 1]], True)
    )
    task = vision.next_volume()
    answers = asyncio.run(vision.read(*task))
    assert vision.save(*task, answers)
    sent = json.loads(calls.calls[0].request.content)
    assert sent["model"] == TESTED and len(sent["images"]) == 1
    assert "Reader Example" not in json.dumps(sent)
    assert entry()["source"] == "review" and entry()["worker"] == "vision"
    assert entry()["suggested"] == [["1", 0], ["2", 1]]
    assert vision.next_volume() is None
    vision.settings.reader_vision_model = "qwen3-vl:8b-instruct"
    assert vision.next_volume() is not None


@pytest.mark.parametrize("certain", [True, False])
def test_publishes_only_certain_results_when_enabled(tmp_path, monkeypatch, certain):
    app, database = seed_reader(tmp_path)
    vision, digest, entry = prepare(app, database, tmp_path, reader_confirm_vision=True)
    monkeypatch.setattr(
        reader_vision, "resolve", lambda *a, **k: ([["1", 0], ["2", 1]], certain)
    )
    assert vision.save(*vision.next_volume(), {})
    assert ("sections" in entry()) is certain
    with TestClient(app) as client:
        wait_for_library(client)
        markers = client.get("/api/reader/books/book-1").json().get("chapter_markers")
    assert bool(markers) is certain


def test_manual_index_wins_over_a_late_result(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    vision, digest, entry = prepare(app, database, tmp_path, reader_confirm_vision=True)
    task = vision.next_volume()
    scans = tmp_path / "data" / "reader-scans.json"
    manual = {"release_id": "book-1", "pages": 2, "source": "manual"}
    scans.write_text(json.dumps({digest: {**manual, "sections": [["5", 0]]}}))
    monkeypatch.setattr(
        reader_vision, "resolve", lambda *a, **k: ([["1", 0], ["2", 1]], True)
    )
    assert not vision.save(*task, {})
    assert entry()["source"] == "manual"


@respx.mock
def test_interrupted_reading_resumes_from_the_same_page(tmp_path):
    app, database = seed_reader(tmp_path)
    vision, _, _ = prepare(app, database, tmp_path)
    route = respx.post(SERVER + "/api/generate").mock(
        side_effect=[
            httpx.Response(200, json={"response": "YES | 1 | A"}),
            httpx.ConnectError("gone"),
            httpx.Response(200, json={"response": "NO"}),
        ]
    )
    task = vision.next_volume()
    with pytest.raises(httpx.ConnectError):
        asyncio.run(vision.read(*task))
    assert asyncio.run(vision.read(*task)) == {0: "YES | 1 | A", 1: "NO"}
    assert route.call_count == 3
    vision.settings.reader_auto_index = False
    vision.partial = ("", {})
    assert asyncio.run(vision.read(*task)) is None


def test_status_and_download_through_the_api(tmp_path):
    app, _ = seed_reader(tmp_path)
    root = "/api/reader/vision"
    pull = b"\n".join(
        json.dumps(event).encode()
        for event in (
            {"status": "pulling", "digest": "a", "total": 90, "completed": 90},
            {"status": "pulling", "digest": "b", "total": 10, "completed": 10},
            {"status": "success"},
        )
    )
    with TestClient(app) as client, respx.mock(assert_all_called=False) as mock:
        wait_for_library(client)
        assert client.get(root).json()["configured"] is False
        assert (
            client.post(root + "/download", json={"model": TESTED}).status_code == 409
        )
        saved = client.put(
            "/api/settings", json={"reader_vision_url": "http://models.example.com"}
        )
        assert saved.status_code in (400, 422)
        assert client.put(
            "/api/settings", json={"reader_vision_url": SERVER}
        ).is_success
        tags = mock.get(SERVER + "/api/tags").mock(side_effect=httpx.ConnectError)
        assert client.get(root).json()["reachable"] is False
        tags.mock(return_value=httpx.Response(200, json={"models": []}))
        body = client.get(root).json()
        assert body["reachable"] and not body["installed"]
        assert body["models"][0] == {
            "model": TESTED,
            "tested": True,
            "installed": False,
        }
        for bad in ("qwen3-vl:235b-cloud", "", None, 4):
            reply = client.post(root + "/download", json={"model": bad})
            assert reply.status_code == 422
        route = mock.post(SERVER + "/api/pull").mock(
            return_value=httpx.Response(200, content=pull)
        )
        assert client.post(root + "/download", json={"model": TESTED}).is_success
        for _ in range(100):
            state = client.get(root).json()["download"]
            if state["status"] != "downloading":
                break
        assert state == {
            "model": TESTED,
            "status": "done",
            "completed": 100,
            "total": 100,
        }
        assert json.loads(route.calls[0].request.content) == {"model": TESTED}
        route.mock(
            return_value=httpx.Response(200, content=b'{"error":"no space left"}')
        )
        assert client.post(root + "/download", json={"model": TESTED}).is_success
        for _ in range(100):
            state = client.get(root).json()["download"]
            if state["status"] != "downloading":
                break
        assert state["status"] == "failed"


@respx.mock
def test_refused_page_does_not_block_the_queue_or_get_published(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    vision, _, entry = prepare(app, database, tmp_path, reader_confirm_vision=True)
    respx.post(SERVER + "/api/generate").mock(return_value=httpx.Response(500))
    task = vision.next_volume()
    vision.partial = (f"{task[0]['library_sha256']}/{vision.signature}", {1: "NO"})
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(vision.read(*task))
    answers = asyncio.run(vision.read(*task))
    assert answers == {0: reader_vision.UNREAD, 1: "NO"}
    monkeypatch.setattr(
        reader_vision, "resolve", lambda *a, **k: ([["1", 0], ["2", 1]], True)
    )
    assert vision.save(*task, answers)
    assert entry()["source"] == "review"


def test_earlier_vision_suggestion_is_not_independent_evidence(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    vision, _, _ = prepare(app, database, tmp_path)
    seen = []
    monkeypatch.setattr(
        reader_vision,
        "resolve",
        lambda *a, **k: seen.append(k["expected"]) or ([], False),
    )
    row, item = vision.next_volume()
    printed = {"suggested": [["1", 0], ["2", 1], ["3", 1]]}
    vision.save(row, {**item, **printed}, {})
    vision.save(row, {**item, **printed, "worker": "vision"}, {})
    assert seen[0][-1:] == [["1", "2", "3"]] and ["1", "2", "3"] not in seen[1]


def test_unreadable_book_is_skipped_without_marking_it_read(tmp_path, monkeypatch):
    app, database = seed_reader(tmp_path)
    vision, digest, entry = prepare(app, database, tmp_path)

    async def missing(row, item):
        raise OSError("library offline")

    async def installed():
        return {TESTED}

    async def scenario():
        ready = asyncio.get_running_loop().create_future()
        ready.set_result(None)
        monkeypatch.setattr(vision, "read", missing)
        monkeypatch.setattr(vision, "installed", installed)
        waits = iter([None])

        async def pause(_):
            next(waits)

        monkeypatch.setattr(reader_vision.asyncio, "sleep", pause)
        with pytest.raises((StopIteration, RuntimeError)):
            await vision.run(ready)

    asyncio.run(scenario())
    assert digest in vision.skipped and vision.next_volume() is None
    assert entry() == {"release_id": "book-1", "pages": 2, "source": "review"}
