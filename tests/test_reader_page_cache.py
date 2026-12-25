from __future__ import annotations

import asyncio
import os
import zipfile
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFile

from tankarr import reader_page_cache
from tankarr.archive import sha256
from tankarr.config import Settings
from tankarr.reader_page_cache import (
    ReaderPageCache,
    render,
    target_size,
    worth_converting,
)
from tankarr.settings_store import coerce_setting
from tests.test_native_reader import seed_reader

PAGE = "/api/reader/books/book-1/pages/0"


def picture(size, *, mode="RGB", form="PNG", **options) -> bytes:
    """Noise, so that a scaled copy is always smaller than the page."""
    output = BytesIO()
    noise = Image.effect_noise(size, 80).convert(mode)
    noise.save(output, format=form, **options)
    return output.getvalue()


def opened(content: bytes) -> Image.Image:
    return Image.open(BytesIO(content))


def seed(tmp_path, content=None, *, width=400):
    app, database = seed_reader(tmp_path)
    path = Path(database.get_chapter("book-1")["library_path"])
    write_book(database, path, content or picture((1000, 1500)))
    app.state.settings.reader_page_max_width = width
    return app, database, path


def write_book(database, path: Path, content: bytes) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("page-1.png", content)
        archive.writestr("page-2.png", picture((300, 450)))
    database.mark_chapter_downloaded("book-1", path, sha256(path))


def cached(tmp_path) -> list[Path]:
    return sorted((tmp_path / "data" / "cache" / "reader-pages").glob("*.webp"))


@pytest.fixture
def renders(monkeypatch):
    """Count the conversions that really run."""
    calls = []
    original = reader_page_cache.run_decoder

    def counted(*args, **kwargs):
        calls.append(args)
        return original(*args, **kwargs)

    monkeypatch.setattr(reader_page_cache, "run_decoder", counted)
    return calls


def test_the_original_page_is_sent_by_default(tmp_path, renders):
    content = picture((1000, 1500))
    app, _database, _path = seed(tmp_path, content, width=0)
    assert Settings(data_dir=tmp_path).reader_page_max_width == 0
    with TestClient(app) as client:
        page = client.get(PAGE)
        assert "-w" not in client.get("/api/reader/books/book-1").json()["page_version"]
    assert page.content == content
    assert page.headers["content-type"] == "image/png"
    assert not renders and not cached(tmp_path)


def test_a_large_page_is_scaled_once_and_the_book_is_unchanged(tmp_path, renders):
    app, database, path = seed(tmp_path)
    before = path.read_bytes()
    with TestClient(app) as client:
        manifest = client.get("/api/reader/books/book-1").json()
        first = client.get(PAGE)
        second = client.get(PAGE)
        unchanged = client.get(PAGE, headers={"If-None-Match": first.headers["etag"]})
        small = client.get(PAGE.replace("pages/0", "pages/1"))
    assert manifest["page_version"].endswith("-w400")
    assert first.headers["content-type"] == "image/webp"
    assert opened(first.content).size == (400, 600)
    assert second.content == first.content
    assert unchanged.status_code == 304 and not unchanged.content
    assert small.headers["content-type"] == "image/png"
    assert opened(small.content).size == (300, 450)
    assert len(renders) == 1 and len(cached(tmp_path)) == 1
    # Tankarr gives the file its standard name at startup.
    path = Path(database.get_chapter("book-1")["library_path"])
    assert path.read_bytes() == before
    assert database.get_chapter("book-1")["library_sha256"] == sha256(path)


def test_a_changed_book_or_width_gets_new_copies(tmp_path, renders):
    app, database, _path = seed(tmp_path)
    with TestClient(app) as client:
        first = client.get(PAGE)
        path = Path(database.get_chapter("book-1")["library_path"])
        write_book(database, path, picture((1000, 1200)))
        changed = client.get(PAGE, headers={"If-None-Match": first.headers["etag"]})
        app.state.settings.reader_page_max_width = 500
        wider = client.get(PAGE)
    assert opened(changed.content).size == (400, 480)
    assert opened(wider.content).size == (500, 600)
    assert len(renders) == 3


@pytest.mark.parametrize("failure", ["damaged", "bomb", "child", "disk"])
def test_any_failure_sends_the_original(tmp_path, monkeypatch, renders, failure):
    content = picture((1000, 1500))
    if failure == "damaged":
        content = content[: len(content) // 2]
    elif failure == "bomb":
        # 100 megapixels in a file of a few kilobytes.
        output = BytesIO()
        Image.new("1", (10_000, 10_000)).save(output, format="PNG")
        content = output.getvalue()
    app, _database, _path = seed(tmp_path, content)
    if failure == "child":
        monkeypatch.setattr(reader_page_cache, "RENDER_SECONDS", 0)
    elif failure == "disk":
        monkeypatch.setattr(
            app.state.settings, "import_disk_reserve_bytes", 1024**4 * 1024
        )
    with TestClient(app) as client:
        pages = [client.get(PAGE) for _ in range(2)]
    assert all(page.status_code == 200 for page in pages)
    assert all(page.content == content for page in pages)
    # A page that failed is not tried again; a bomb never reaches the decoder.
    assert len(renders) == (1 if failure in {"damaged", "child"} else 0)
    assert not cached(tmp_path)


async def test_one_conversion_at_a_time_and_a_short_queue(tmp_path, monkeypatch):
    app, _database, _path = seed(tmp_path)
    active = []
    peak = []
    original = ReaderPageCache._convert

    def counted(self, *args):
        active.append(1)
        peak.append(len(active))
        try:
            return original(self, *args)
        finally:
            active.pop()

    monkeypatch.setattr(ReaderPageCache, "_convert", counted)
    monkeypatch.setattr(reader_page_cache, "MAX_WAITING", 3)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        pages = await asyncio.gather(*(client.get(PAGE) for _ in range(8)))
    assert all(page.status_code == 200 for page in pages)
    kinds = [page.headers["content-type"] for page in pages]
    assert "image/webp" in kinds and set(kinds) <= {"image/webp", "image/png"}
    assert max(peak) == 1 and len(cached(tmp_path)) == 1


async def test_the_cache_drops_the_pages_not_shown_for_the_longest_time(tmp_path):
    settings = Settings(data_dir=tmp_path, reader_page_max_width=400)
    pages = [picture((800, 1000 + index)) for index in range(4)]
    root = tmp_path / "pages"
    (root / ".render-left").mkdir(parents=True)
    probe = ReaderPageCache(root, settings)
    size = len(await probe.convert("0" * 64, pages[0], 400))
    assert not (root / ".render-left").exists()

    cache = ReaderPageCache(root, settings, max_bytes=int(size * 3.5))
    for index in (1, 2):
        assert await cache.convert(str(index) * 64, pages[index], 400)
    for index in range(3):
        os.utime(root / f"{str(index) * 64}.webp", (1000 + index, 1000 + index))
    assert cache.find("0" * 64)  # Shown again, so now the newest.
    assert await cache.convert("3" * 64, pages[3], 400)

    assert cache.find("0" * 64) and cache.find("3" * 64)
    assert cache.find("1" * 64) is None
    total = sum(path.stat().st_size for path in root.glob("*.webp"))
    assert total <= cache.max_bytes
    assert not list(root.glob(".render-*"))


def test_a_damaged_copy_is_not_sent(tmp_path, renders):
    app, _database, _path = seed(tmp_path)
    with TestClient(app) as client:
        first = client.get(PAGE)
        copy = cached(tmp_path)[0]
        copy.write_bytes(first.content[:-10])
        again = client.get(PAGE)
    assert again.content == first.content and len(renders) == 2


def test_page_shapes_and_colours(tmp_path):
    assert target_size((3000, 2000), 1000) == (2000, 1333)  # Two-page spread
    assert target_size((900, 2000), 1000) == (900, 2000)
    source, output = tmp_path / "source", tmp_path / "page.webp"
    turned = Image.Exif()
    turned[0x0112] = 6
    for content, size, mode in (
        (picture((1000, 1500), mode="L"), (400, 600), "RGB"),
        (picture((1000, 1500), mode="P"), (400, 600), "RGB"),
        (picture((1000, 1500), mode="RGBA"), (400, 600), None),
        (picture((1500, 1000), form="JPEG", exif=turned), (400, 600), "RGB"),
    ):
        source.write_bytes(content)
        render(source, output, 400)
        with Image.open(output) as image:
            assert image.size == size
            assert mode is None or image.mode == mode


@pytest.mark.parametrize("form", ["PNG", "JPEG", "WEBP"])
def test_the_header_check_decodes_no_pixel(monkeypatch, form):
    content = picture((1000, 1500), form=form)
    monkeypatch.setattr(
        ImageFile.ImageFile, "load", lambda _self: pytest.fail("decoded the page")
    )
    assert worth_converting(content, 400)
    assert not worth_converting(content[:1000], 1000)


def test_width_is_zero_or_a_usable_size():
    assert coerce_setting("reader_page_max_width", "0") == 0
    assert coerce_setting("reader_page_max_width", "1600") == 1600
    for value in ("100", "-1", "8001"):
        with pytest.raises(ValueError, match="reader_page_max_width"):
            coerce_setting("reader_page_max_width", value)
    with pytest.raises(ValueError, match="at least 320"):
        Settings(reader_page_max_width=100)
