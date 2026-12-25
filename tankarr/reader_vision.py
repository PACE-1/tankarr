"""Chapter indexes read by a vision model on the local network.

The model answers one question per page. :mod:`tankarr.reader_headings` turns the
answers into chapter openings. Only a result that independent evidence confirms
can be published without a review.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import zipfile
from collections import Counter
from io import BytesIO
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from PIL import Image

from tankarr.http import async_client
from tankarr.reader_headings import PROMPT, resolve
from tankarr.reader_index import indexes, navigation
from tankarr.reader_scan import inventory, persist

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "qwen3-vl:4b-instruct"
# The first model is the one the acceptance rules were measured with.
MODELS = (
    (DEFAULT_MODEL, True),
    ("qwen3-vl:8b-instruct", False),
    ("qwen3-vl:2b-instruct", False),
    ("gemma3:4b", False),
)
# Bump to read unresolved volumes again after a change to the prompt or rules.
METHOD = 1
PAGE_HEIGHT = 896
PAGE_LIMIT = 48 * 1024 * 1024
PAGE_ATTEMPTS = 3
SKIP_SECONDS = 3600
# Stands in for a page the model server keeps refusing. Rules out certainty.
UNREAD = "UNREAD"

_MODEL_NAME = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,63})?"
    r"(?::[A-Za-z0-9][A-Za-z0-9._-]{0,63})?"
)


def validate_model(value: str) -> str:
    """Accept registry names only. Hosted variants would send pages elsewhere."""
    value = value.strip()
    if value and (
        not _MODEL_NAME.fullmatch(value) or re.search(r"[:-]cloud$", value, re.I)
    ):
        raise ValueError("Use the name of a vision model that runs locally")
    return value


def _page(path, index):
    """One page as a small JPEG. Reads the archive only, never the page cache."""
    from tankarr.native_reader import archive_page_names

    with zipfile.ZipFile(path) as archive:
        item = archive.getinfo(archive_page_names(archive)[index])
        if item.file_size > PAGE_LIMIT:
            raise ValueError("Oversized image")
        with Image.open(BytesIO(archive.read(item))) as image:
            image.draft("RGB", (PAGE_HEIGHT * 2, PAGE_HEIGHT))
            image = image.convert("RGB")
            image.thumbnail((PAGE_HEIGHT * 2, PAGE_HEIGHT))
            out = BytesIO()
            image.save(out, "JPEG", quality=85)
            return out.getvalue()


def _known_lists(database, row):
    """Chapter lists that the catalogue assigns to this volume, one per source."""
    lists: dict[tuple, set[str]] = {}
    for chapter in database.list_all_chapters(row["manga_id"]):
        label = chapter.get("canonical_chapter") or chapter.get("chapter")
        if (
            chapter.get("release_unit") == "volume"
            or not re.fullmatch(r"\d{1,5}(?:\.0+)?", str(label))
            or _volume(chapter.get("volume")) != _volume(row["volume"])
        ):
            continue
        source = (chapter.get("source_key") or chapter["provider"], chapter["language"])
        lists.setdefault(source, set()).add(f"{float(label):g}")
    ranked = Counter(tuple(sorted(labels, key=int)) for labels in lists.values())
    return [list(labels) for labels, _ in ranked.most_common(4) if len(labels) > 1]


def _volume(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


class ReaderVision:
    """Reads unresolved volumes one page at a time and manages the local model."""

    def __init__(self, settings, database):
        self.settings = settings
        self.database = database
        self.download: dict[str, Any] | None = None
        self.task: asyncio.Task | None = None
        # Survives a model server that goes away halfway through a volume.
        self.partial: tuple[str, dict[int, str]] = ("", {})
        self.refusals: Counter[tuple[str, int]] = Counter()
        # Books that could not be opened, for example with the library offline.
        self.skipped: dict[str, float] = {}

    def _client(self, timeout):
        # Never through a proxy: pages stay between this host and the model server.
        return async_client(
            base_url=self.settings.reader_vision_url,
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
        )

    @property
    def signature(self):
        return f"{self.settings.reader_vision_model}@{METHOD}"

    def enabled(self):
        return bool(
            not self.settings.restored_safe_mode
            and self.settings.reader_auto_index
            and self.settings.reader_vision_url
            and self.settings.reader_vision_model
        )

    async def installed(self):
        async with self._client(10) as client:
            response = await client.get("/api/tags")
            response.raise_for_status()
            names = [str(item.get("name")) for item in response.json()["models"]]
        return {name.removesuffix(":latest") for name in names}

    async def status(self):
        model = self.settings.reader_vision_model
        installed: set[str] = set()
        reachable = False
        if self.settings.reader_vision_url:
            try:
                installed = await self.installed()
                reachable = True
            except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
                pass
        return {
            "configured": bool(self.settings.reader_vision_url),
            "reachable": reachable,
            "model": model,
            "installed": bool(model) and model.removesuffix(":latest") in installed,
            "models": [
                {"model": name, "tested": tested, "installed": name in installed}
                for name, tested in MODELS
            ],
            "download": self.download,
        }

    def start_download(self, model):
        if self.settings.restored_safe_mode:
            raise HTTPException(409, "Read-only recovery")
        if not self.settings.reader_vision_url:
            raise HTTPException(409, "Set the address of the model server first")
        if self.task and not self.task.done():
            raise HTTPException(409, "Another model is being downloaded")
        try:
            model = validate_model(model) if isinstance(model, str) else ""
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        if not model:
            raise HTTPException(422, "Unknown model")
        self.download = {
            "model": model,
            "status": "downloading",
            "completed": 0,
            "total": 0,
        }
        self.task = asyncio.create_task(
            self._pull(self.download), name="tankarr-reader-model"
        )

    async def _pull(self, state):
        layers: dict[str, tuple[int, int]] = {}
        outcome = "failed"
        try:
            async with (
                self._client(httpx.Timeout(30, read=600)) as client,
                client.stream(
                    "POST", "/api/pull", json={"model": state["model"]}
                ) as response,
            ):
                response.raise_for_status()
                async for line in response.aiter_lines():
                    event = json.loads(line) if line.strip() else {}
                    if event.get("error"):
                        break
                    if event.get("status") == "success":
                        outcome = "done"
                    if event.get("digest") and event.get("total"):
                        layers[event["digest"]] = (
                            int(event.get("completed") or 0),
                            int(event["total"]),
                        )
                        state["completed"] = sum(done for done, _ in layers.values())
                        state["total"] = sum(total for _, total in layers.values())
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            logger.warning("Vision model download failed")
        finally:
            state["status"] = outcome

    async def stop(self):
        if self.task and not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)

    def next_volume(self):
        records = indexes(self.settings.data_dir)
        for row in inventory(self.database):
            item = records.get(row["library_sha256"])
            if (
                isinstance(item, dict)
                and item.get("source") == "review"
                and item.get("release_id") == row["id"]
                and type(item.get("pages")) is int
                and item["pages"] > 1
                and item.get("vision") != self.signature
                and self.skipped.get(row["library_sha256"], 0) < time.monotonic()
            ):
                return row, item
        return None

    async def ask(self, client, image):
        response = await client.post(
            "/api/generate",
            json={
                "model": self.settings.reader_vision_model,
                "prompt": PROMPT,
                "images": [base64.b64encode(image).decode("ascii")],
                "stream": False,
                "options": {"temperature": 0, "num_predict": 48, "num_ctx": 4096},
                "keep_alive": "5m",
            },
        )
        response.raise_for_status()
        try:
            return str(response.json()["response"])[:400]
        except (ValueError, KeyError, TypeError) as exc:
            raise httpx.DecodingError("Unexpected model server reply") from exc

    async def read(self, row, item):
        """Every page of one volume, or None when the pass was switched off."""
        from tankarr.native_reader import _book_path

        digest, signature = row["library_sha256"], self.signature
        key = f"{digest}/{signature}"
        if self.partial[0] != key:
            self.partial = (key, {})
        answers = self.partial[1]
        release = self.database.get_chapter(row["id"])
        path = await asyncio.to_thread(
            _book_path, self.settings, release, self.database
        )
        async with self._client(180) as client:
            for index in range(item["pages"]):
                if index in answers:
                    continue
                if not self.enabled() or self.signature != signature:
                    return None
                image = await asyncio.to_thread(_page, path, index)
                try:
                    answers[index] = await self.ask(client, image)
                except httpx.HTTPStatusError:
                    self.refusals[key, index] += 1
                    if self.refusals[key, index] < PAGE_ATTEMPTS:
                        raise
                    answers[index] = UNREAD
        return answers

    def neighbours(self, row):
        """Last chapter of the volume before and first chapter of the one after."""
        records = indexes(self.settings.data_dir)
        volume = _volume(row["volume"])
        found: dict[float, str] = {}
        for other in inventory(self.database):
            distance = (_volume(other["volume"]) or 0) - (volume or 0)
            if (
                volume is None
                or other["manga_id"] != row["manga_id"]
                or other["language"] != row["language"]
                or distance not in (-1, 1)
            ):
                continue
            labels = [
                marker["number"]
                for marker in navigation(other, records).get("chapter_markers", [])
                if re.fullmatch(r"\d{1,6}(?:\.\d{1,5})?", marker["number"])
            ]
            if labels:
                found[distance] = labels[-1] if distance < 0 else labels[0]
        return found.get(-1), found.get(1)

    def save(self, row, item, answers):
        previous, following = self.neighbours(row)
        expected = _known_lists(self.database, row)
        printed = [label for label, _ in item.get("suggested") or []]
        # An earlier vision suggestion is the same kind of evidence, not a second one.
        if (
            len(printed) > 2
            and item.get("worker") != "vision"
            and printed not in expected
        ):
            expected.append(printed)
        sections, certain = resolve(
            item["pages"],
            answers,
            series=row["series"],
            expected=expected,
            previous=previous,
            following=following,
            volume=_volume(row["volume"]),
        )
        # A changed file, a manual index or another worker makes this result late.
        if (
            self.database.get_chapter(row["id"]).get("library_sha256")
            != row["library_sha256"]
        ):
            return False
        proposal = {**item, "worker": "vision", "vision": self.signature}
        if (
            certain
            and self.settings.reader_confirm_vision
            and UNREAD not in answers.values()
        ):
            proposal = {
                "source": "vision",
                "sections": sections,
                "worker": "vision",
                "vision": self.signature,
            }
            if item.get("alternates"):
                proposal["alternates"] = item["alternates"]
        elif len(sections) >= len(item.get("suggested") or []) and sections:
            proposal["suggested"] = sections
        row["pages"] = item["pages"]
        return persist(self.settings.data_dir, row, proposal, expected_review=item)

    async def run(self, initialization):
        await asyncio.shield(initialization)
        while True:
            await asyncio.sleep(60)
            try:
                while self.enabled() and (
                    task := await asyncio.to_thread(self.next_volume)
                ):
                    if (
                        self.settings.reader_vision_model.removesuffix(":latest")
                        not in await self.installed()
                    ):
                        break
                    try:
                        answers = await self.read(*task)
                    except (HTTPException, OSError, ValueError, zipfile.BadZipFile):
                        # A damaged book must not hold back the ones after it.
                        logger.warning("Vision index unavailable for %s", task[0]["id"])
                        self.skipped[task[0]["library_sha256"]] = (
                            time.monotonic() + SKIP_SECONDS
                        )
                        continue
                    if answers is None:
                        break
                    await asyncio.to_thread(self.save, *task, answers)
            except (httpx.HTTPError, KeyError, TypeError, AttributeError):
                logger.info("Vision indexing deferred: model server unavailable")
                await asyncio.sleep(240)
            except Exception:
                logger.warning("Vision indexing deferred", exc_info=True)
                await asyncio.sleep(240)


def register_reader_vision_routes(app: FastAPI, vision: ReaderVision) -> None:
    @app.get("/api/reader/vision")
    async def vision_status():
        return await vision.status()

    @app.post("/api/reader/vision/download")
    async def download_vision_model(payload: dict):
        vision.start_download(payload.get("model"))
        return await vision.status()
