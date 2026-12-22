"""Read-only adopted book cover extraction tests."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image

from tankarr.app import create_app
from tankarr.config import Settings
from tests.test_importer import provision_library_identity, wait_until_ready
from tests.test_readonly_libraries import make_read_only, make_writable, snapshot


def _portrait_png(
    color: tuple[int, int, int], size: tuple[int, int] = (400, 600)
) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


def _make_cbz(path: Path, pages: dict[str, bytes]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for name, payload in pages.items():
            archive.writestr(name, payload)
    return path


def _settings(tmp_path: Path) -> Settings:
    settings = Settings(
        data_dir=tmp_path / "data",
        library_dir=tmp_path / "library",
        monitor_enabled=False,
        auth_enabled=False,
        metadata_enabled=True,
        catalog_search_enabled=False,
        metadata_sources="",
    )
    provision_library_identity(settings)
    return settings


def test_adopted_cbz_extracts_volume_and_series_covers_without_writing_to_root(
    tmp_path: Path,
):
    collection = tmp_path / "collection"
    red = _portrait_png((210, 30, 30))
    green = _portrait_png((30, 190, 50))
    blue = _portrait_png((30, 60, 210))
    # Volume 1 declares page index 1 (green) as FrontCover in ComicInfo.xml.
    comic_info = b"""<?xml version="1.0" encoding="UTF-8"?>
<ComicInfo>
  <Pages>
    <Page Image="0" Type="InnerCover" />
    <Page Image="1" Type="FrontCover" />
  </Pages>
</ComicInfo>"""
    _make_cbz(
        collection / "Adopted Saga" / "Adopted Saga v01.cbz",
        {
            "0001.png": red,
            "0002.png": green,
            "ComicInfo.xml": comic_info,
        },
    )
    _make_cbz(
        collection / "Adopted Saga" / "Adopted Saga v02.cbz",
        {"0001.png": blue},
    )
    make_read_only(collection)
    before = snapshot(collection)
    try:
        settings = _settings(tmp_path)
        with TestClient(create_app(settings)) as client:
            wait_until_ready(client)
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            scan = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            group = scan["groups"][0]
            adopted = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": group["key"],
                            "new_series": {"title": "Adopted Saga", "language": "en"},
                        }
                    ]
                },
            ).json()
            manga_id = adopted["series"][0]["manga_id"]

            refreshed = client.post(
                f"/api/manga/{manga_id}/metadata/refresh", json={"force": True}
            )
            assert refreshed.status_code == 200, refreshed.text
            meta = refreshed.json()
            # Series got a fallback local cover from Volume 1.
            assert meta["metadata"]["artwork_sha256"]
            assert meta["metadata"]["data"]["artwork_source"] == "local"
            # Both adopted volumes got extracted covers in Tankarr's cache.
            volumes = {row["volume_key"]: row for row in meta["volumes"]}
            assert sorted(volumes) == ["1", "2"]
            assert volumes["1"]["artwork_sha256"]
            assert volumes["2"]["artwork_sha256"]
            assert volumes["1"]["artwork_sha256"] != volumes["2"]["artwork_sha256"]

            # Verify Volume 1 selected ComicInfo FrontCover (green), not page 0 (red).
            cover_resp = client.get(volumes["1"]["data"]["cover_url"])
            assert cover_resp.status_code == 200
            with Image.open(io.BytesIO(cover_resp.content)) as img:
                pixel = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
            assert pixel[1] > pixel[0] and pixel[1] > pixel[2]

            # Series cover endpoint also serves a valid image.
            series_cover = client.get(meta["metadata"]["data"]["cover_url"])
            assert series_cover.status_code == 200
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before


def test_adopted_sidecar_and_folder_book_covers_are_cached_read_only(tmp_path: Path):
    collection = tmp_path / "collection"
    cbz_page = _portrait_png((180, 40, 40))
    sidecar_cover = _portrait_png((40, 60, 220))
    folder_page = _portrait_png((200, 180, 30))

    _make_cbz(
        collection / "Sidecar Tale" / "Sidecar Tale v01.cbz",
        {"0001.png": cbz_page},
    )
    (collection / "Sidecar Tale" / "Sidecar Tale v01.jpg").write_bytes(sidecar_cover)

    folder_vol = collection / "Folder Tale" / "Vol 01"
    folder_vol.mkdir(parents=True)
    for page in range(1, 4):
        (folder_vol / f"{page:03d}.png").write_bytes(folder_page)

    make_read_only(collection)
    before = snapshot(collection)
    try:
        settings = _settings(tmp_path)
        with TestClient(create_app(settings)) as client:
            wait_until_ready(client)
            root = client.post(
                "/api/readonly-libraries", json={"path": str(collection)}
            ).json()
            scan = client.get(f"/api/readonly-libraries/{root['id']}/scan").json()
            by_title = {g["title"]: g for g in scan["groups"]}
            adopted = client.post(
                f"/api/readonly-libraries/{root['id']}/adopt",
                json={
                    "groups": [
                        {
                            "key": by_title["Sidecar Tale"]["key"],
                            "new_series": {"title": "Sidecar Tale", "language": "en"},
                        },
                        {
                            "key": by_title["Folder Tale"]["key"],
                            "new_series": {"title": "Folder Tale", "language": "en"},
                        },
                    ]
                },
            ).json()
            ids = {item["title"]: item["manga_id"] for item in adopted["series"]}

            # Sidecar Tale prefers the blue sidecar cover over the red archive page.
            sidecar_meta = client.post(
                f"/api/manga/{ids['Sidecar Tale']}/metadata/refresh",
                json={"force": True},
            ).json()
            assert sidecar_meta["volumes"][0]["data"]["artwork_source"] == "sidecar"
            resp = client.get(sidecar_meta["volumes"][0]["data"]["cover_url"])
            assert resp.status_code == 200
            with Image.open(io.BytesIO(resp.content)) as img:
                pixel = img.convert("RGB").getpixel((img.width // 2, img.height // 2))
            assert pixel[2] > pixel[0] and pixel[2] > pixel[1]

            # Folder Tale extracts page 001.png from the read-only folder book.
            folder_meta = client.post(
                f"/api/manga/{ids['Folder Tale']}/metadata/refresh",
                json={"force": True},
            ).json()
            assert folder_meta["metadata"]["artwork_sha256"]
            assert folder_meta["volumes"][0]["artwork_sha256"]
            assert folder_meta["volumes"][0]["data"]["artwork_source"] == "local"
        after = snapshot(collection)
    finally:
        make_writable(collection)
    assert after == before
