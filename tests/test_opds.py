"""The OPDS catalogue: what an app gets, and what it does not."""

from __future__ import annotations

import re
import zipfile
from io import BytesIO
from pathlib import Path
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from test_access import rate
from test_api_keys import KEYS, Unlimited, new_key
from test_users import LOGIN, READER, add_reader, app, sign_in  # noqa: F401

from tankarr.opds import ACQUISITION, NAVIGATION, SEARCH, _file_name
from tankarr.reader_page_cache import JpegPageCache

A = "{http://www.w3.org/2005/Atom}"
COUNT = "{http://vaemendis.net/opds-pse/ns}count"
STREAM = "http://vaemendis.net/opds-pse/stream"
GET_BOOK = "http://opds-spec.org/acquisition"


def in_app(app, key: str, user: str = "reader") -> TestClient:  # noqa: F811
    client = TestClient(app, raise_server_exceptions=False)
    client.auth = (user, key)
    return client


@pytest.fixture
def reader(app) -> TestClient:  # noqa: F811
    app.state.authentication.throttle = Unlimited()
    admin = sign_in(app, LOGIN)
    add_reader(admin)
    return in_app(app, new_key(sign_in(app, READER), "reading"))


def parse(answer) -> ElementTree.Element:
    assert answer.status_code == 200, answer.text
    return ElementTree.fromstring(answer.content)


def links(element: ElementTree.Element) -> dict[str, ElementTree.Element]:
    return {link.get("rel"): link for link in element.findall(f"{A}link")}


def add_series(database, manga_id: str, title: str, file: Path | None = None) -> None:
    database.upsert_manga(
        {
            "id": manga_id,
            "provider": "local",
            "title": title,
            "description": "",
            "authors": ["A & B"],
            "available_languages": ["en"],
        },
        "en",
        "none",
    )
    database.upsert_chapters(
        manga_id,
        [
            {
                "id": f"{manga_id}-book",
                "volume": "1",
                "chapter": None,
                "release_unit": "volume",
                "title": "",
                "language": "en",
                "provider": "local",
                "groups": [],
                "publish_at": None,
                "source_url": "",
                "pages": 2,
                "version": 1,
            }
        ],
    )
    if file is not None:
        database.mark_chapter_downloaded(f"{manga_id}-book", file)


def test_an_app_goes_from_the_catalogue_to_a_page(app, reader):  # noqa: F811
    answer = reader.get("/opds")
    assert answer.headers["content-type"] == NAVIGATION
    assert "private" in answer.headers["cache-control"]
    # Plain names: some apps do not read namespaces.
    assert b"<feed xmlns=" in answer.content and b"<entry>" in answer.content
    [series] = parse(answer).findall(f"{A}entry")
    assert series.findtext(f"{A}title") == "Reader Example"

    answer = reader.get(links(series)["subsection"].get("href"))
    assert answer.headers["content-type"] == ACQUISITION
    books = parse(answer).findall(f"{A}entry")
    assert [book.findtext(f"{A}title") for book in books] == [
        "Reader Example - Volume 1",
        "Reader Example - Volume 2",
    ]
    assert str(app.state.settings.library_dir) not in answer.text
    book = links(books[0])
    stream = book[STREAM]
    assert (stream.get(COUNT), stream.get("type")) == ("2", "image/jpeg")
    for index, status in (("0", 200), ("1", 200), ("2", 404), ("-1", 404)):
        page = reader.get(stream.get("href").replace("{pageNumber}", index))
        assert page.status_code == status
    for rel in ("http://opds-spec.org/image", "http://opds-spec.org/image/thumbnail"):
        for entry in (series, books[0]):
            cover = reader.get(links(entry)[rel].get("href"))
            assert cover.headers["content-type"] == "image/jpeg"
            assert Image.open(BytesIO(cover.content)).width == 320
    known = {"If-None-Match": cover.headers["etag"]}
    assert (
        reader.get(links(books[0])[rel].get("href"), headers=known).status_code == 304
    )


def test_a_download_is_the_book_and_can_be_resumed(app, reader):  # noqa: F811
    feed = parse(reader.get("/opds/series/series-1"))
    link = links(feed.find(f"{A}entry"))[GET_BOOK]
    whole = reader.get(link.get("href"), headers={"Accept-Encoding": "gzip"})
    assert whole.headers["content-type"] == "application/vnd.comicbook+zip"
    assert len(whole.content) == int(link.get("length"))
    assert int(whole.headers["content-length"]) == len(whole.content)
    assert zipfile.ZipFile(BytesIO(whole.content)).testzip() is None
    assert "Reader%20Example" in whole.headers["content-disposition"]

    part = reader.get(link.get("href"), headers={"Range": "bytes=10-19"})
    assert (part.status_code, part.content) == (206, whole.content[10:20])
    assert part.headers["content-range"] == f"bytes 10-19/{len(whole.content)}"
    rest = reader.get(link.get("href"), headers={"Range": "bytes=100-"})
    assert rest.content == whole.content[100:]
    beyond = reader.get(link.get("href"), headers={"Range": "bytes=99999999-"})
    assert beyond.status_code == 416
    # The size alone, for whoever may read the book.
    size = reader.head(link.get("href"))
    assert (size.status_code, size.content) == (200, b"")
    assert size.headers["content-length"] == whole.headers["content-length"]
    assert TestClient(app).head(link.get("href")).status_code == 401
    # Whatever name the app asks for, it gets this book.
    odd = reader.get("/opds/books/book-1/file/..%5C..%5Capi-key")
    assert odd.content == whole.content


def test_a_file_outside_the_library_is_never_sent(app, reader, tmp_path):  # noqa: F811
    outside = tmp_path / "outside.cbz"
    with zipfile.ZipFile(outside, "w") as archive:
        archive.writestr("1.jpg", b"secret")
    database = app.state.database
    root = Path(app.state.settings.library_dir)
    link = root / "Reader Example" / "link.cbz"
    link.symlink_to(outside)
    for path in (outside, link):
        with database.connect() as connection:
            connection.execute(
                "UPDATE chapter_release SET library_path=? WHERE id='book-1'",
                (str(path),),
            )
        for address in ("file/x.cbz", "pages/0", "cover"):
            answer = reader.get(f"/opds/books/book-1/{address}")
            assert answer.status_code in {403, 404}, address
            assert b"secret" not in answer.content
            assert str(tmp_path) not in answer.text
        # The book that can be read is still there.
        feed = parse(reader.get("/opds/series/series-1"))
        assert len(feed.findall(f"{A}entry")) == 1


def test_an_unsafe_adopted_book_names_no_path(app, reader, tmp_path):  # noqa: F811
    root = tmp_path / "adopted"
    (root / "Private name").mkdir(parents=True)
    (root / "Private name" / "book.zip").symlink_to(tmp_path / "elsewhere")
    with app.state.database.connect() as connection:
        connection.execute(
            "INSERT INTO readonly_library_root (id, path, label, created_at) "
            "VALUES ('root', ?, 'Shelf', '')",
            (str(root),),
        )
        connection.execute(
            "UPDATE chapter_release SET provider='adopted' WHERE id='book-1'"
        )
        connection.execute(
            "INSERT INTO adopted_file (chapter_id, root_id, relative_path, kind, "
            "format, size, mtime_ns, adopted_at, checked_at) VALUES ('book-1', "
            "'root', 'Private name/book.zip', 'volume', 'zip', 1, 1, '', '')"
        )
    answer = reader.get("/opds/books/book-1/file/x.cbz")
    assert answer.status_code == 403
    assert "Private name" not in answer.text and str(tmp_path) not in answer.text


def test_only_a_key_for_reading_signs_in(app, reader, caplog):  # noqa: F811
    anonymous = TestClient(app)
    for path in ("/opds", "/opds/search.xml", "/opds/books/book-1/file/x.cbz"):
        answer = anonymous.get(path)
        assert answer.status_code == 401
        # Apps wait for this before they send a name and password.
        assert answer.headers["www-authenticate"].startswith("Basic ")
    assert "www-authenticate" not in anonymous.get("/api/manga").headers

    # The password of an account opens nothing here, nor does a wrong key.
    for name, password in (
        tuple(LOGIN.values()),
        tuple(READER.values()),
        ("reader", "tk_" + "a" * 32),
    ):
        assert in_app(app, password, name).get("/opds").status_code == 401
    # The key as a password is for apps only.
    assert reader.get("/api/manga").status_code == 401
    requests = new_key(sign_in(app, READER), "requests")
    assert in_app(app, requests).get("/opds").status_code == 403
    assert requests not in caplog.text

    [key] = [
        item
        for item in sign_in(app, LOGIN).get(KEYS).json()["keys"]
        if item["scopes"] == ["reading"]
    ]
    assert reader.get("/opds").status_code == 200
    sign_in(app, LOGIN).delete(f"{KEYS}/{key['id']}")
    assert reader.get("/opds").status_code == 401


def test_wrong_passwords_of_an_app_count_in_the_login_throttle(app):  # noqa: F811
    client = in_app(app, "wrong")
    codes = [client.get("/opds").status_code for _ in range(6)]
    assert codes == [401] * 5 + [429]


def test_the_content_limit_holds_in_every_address(app, reader):  # noqa: F811
    paths = [
        "/opds/series/series-1",
        "/opds/series/series-1/cover",
        "/opds/books/book-1/cover",
        "/opds/books/book-1/pages/0",
        "/opds/books/book-1/file/x.cbz",
    ]
    assert [reader.get(path).status_code for path in paths] == [200] * 5
    admin = sign_in(app, LOGIN)
    admin.patch("/api/users/2", json={"content_limit": "safe"})
    rate(app, "series-1", "mangabaka", "erotica")
    assert [reader.get(path).status_code for path in paths] == [404] * 5
    assert reader.head(paths[-1]).status_code == 404
    for path in ("/opds", "/opds?q=example"):
        assert not parse(reader.get(path)).findall(f"{A}entry")
        assert "Reader Example" not in reader.get(path).text
    rate(app, "series-1", "mangabaka", "safe")
    assert [reader.get(path).status_code for path in paths] == [200] * 5


def test_titles_are_escaped_and_found(app, reader):  # noqa: F811
    database = app.state.database
    [path] = Path(app.state.settings.library_dir).glob("*/*v1.cbz")
    title = 'Tom & "Jerry" <b>]]>\x0b\ud800 Ünï'.encode("utf-8", "ignore").decode()
    add_series(database, "odd/../id?&", title, path)
    # Without a file there is nothing to read, so it is not listed.
    add_series(database, "wanted", "Not here yet")
    root = parse(reader.get("/opds"))
    assert [e.findtext(f"{A}title") for e in root.findall(f"{A}entry")] == [
        "Reader Example",
        'Tom & "Jerry" <b>]]> Ünï',
    ]
    search = links(root)["search"]
    assert search.get("type") == SEARCH
    description = reader.get(search.get("href"))
    template = re.search(r'template="([^"]+)"', description.text).group(1)
    assert b"<OpenSearchDescription xmlns=" in description.content
    found = parse(reader.get(template.replace("{searchTerms}", "%C3%BCn%C3%AF%20tom")))
    assert len(found.findall(f"{A}entry")) == 1
    odd = parse(reader.get("/opds", params={"q": "<&>\x00"}))
    assert odd.findtext(f"{A}title") == "Search: <&>"
    assert _file_name('a/b\\c:"\r\nx: y') == "a b c x y"


def test_a_large_library_is_paged(app, reader, monkeypatch):  # noqa: F811
    [path] = Path(app.state.settings.library_dir).glob("*/*v1.cbz")
    for number in range(4):
        add_series(app.state.database, f"more-{number}", f"More {number}", path)
    monkeypatch.setattr("tankarr.opds.SERIES_PER_PAGE", 2)
    titles, href = [], "/opds"
    while href:
        root = parse(reader.get(href))
        titles += [e.findtext(f"{A}title") for e in root.findall(f"{A}entry")]
        assert len(titles) <= 5
        following = links(root).get("next")
        href = following.get("href") if following is not None else None
    assert titles == ["More 0", "More 1", "More 2", "More 3", "Reader Example"]
    assert "previous" in links(root) and links(root)["last"].get("href").endswith("3")
    assert not parse(reader.get("/opds?page=99")).findall(f"{A}entry")
    assert reader.get("/opds?page=0").status_code == 422
    monkeypatch.setattr("tankarr.opds.BOOKS_PER_PAGE", 1)
    second = parse(reader.get("/opds/series/series-1?page=2"))
    [book] = second.findall(f"{A}entry")
    assert book.findtext(f"{A}title").endswith("Volume 2")


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "P"])
def test_a_page_that_apps_may_not_know_is_sent_as_jpeg(app, reader, mode):  # noqa: F811
    [path] = Path(app.state.settings.library_dir).glob("*/*v1.cbz")
    image = BytesIO()
    colour = (0, 0, 0, 0) if mode == "RGBA" else "red"
    Image.new("RGBA" if mode == "RGBA" else "RGB", (60, 90), colour).save(
        image, format="WEBP", lossless=True
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("1.webp", image.getvalue())
    answer = reader.get("/opds/books/book-1/pages/0")
    assert answer.headers["content-type"] == "image/jpeg"
    shown = Image.open(BytesIO(answer.content))
    assert (shown.format, shown.size) == ("JPEG", (60, 90))
    if mode == "RGBA":
        assert min(shown.convert("RGB").getpixel((5, 5))) > 250
    # The built-in reader keeps the page as it is.
    admin = sign_in(app, LOGIN)
    page = admin.get("/api/reader/books/book-1/pages/0")
    assert page.headers["content-type"] == "image/webp"


def test_a_failed_copy_sends_the_page_itself(app, reader, monkeypatch):  # noqa: F811
    async def fails(*_arguments):
        return None

    monkeypatch.setattr(JpegPageCache, "convert", fails)
    answer = reader.get("/opds/books/book-1/cover")
    assert (answer.status_code, answer.headers["content-type"]) == (200, "image/jpeg")
    assert "no-cache" in answer.headers["cache-control"]


def test_addresses_carry_the_url_base(app, reader):  # noqa: F811
    app.state.settings.url_base = "/comics"
    root = parse(reader.get("/opds"))
    assert all(
        link.get("href").startswith("/comics/opds") for link in root.iter(f"{A}link")
    )
    assert (
        'template="/comics/opds?q={searchTerms}"' in reader.get("/opds/search.xml").text
    )


def test_an_unknown_path_is_not_the_web_page(reader):
    for path in ("/opds/", "/opds/nothing", "/opds/v2"):
        assert reader.get(path).json() == {"detail": "Not Found"}
