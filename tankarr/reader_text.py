"""Printed text of comic pages, read on the CPU with RapidOCR.

RapidOCR is optional (``pip install 'tankarr[ocr]'``) and ships its models, so nothing is
downloaded and no page leaves the machine. The server reads a volume in a separate low
priority process, which also gives its memory back afterwards::

    python -m tankarr.reader_text < request.json

The request holds the archive path and its page names. The answer is one JSON line per
page followed by one line with the contents pages read again at a larger size.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import zipfile
from contextlib import suppress
from io import BytesIO
from pathlib import Path

from tankarr.reader_layout import contents_candidates, prepare

# Bump to read volumes again after a change to the engine or to the rules.
METHOD = "rapidocr-1"
PAGE_SIDE = 960
CONTENTS_SIDE = 1920
PAGE_LIMIT = 48 * 1024 * 1024
PIXEL_LIMIT = 80_000_000
THREADS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "VECLIB_MAXIMUM_THREADS",
)


def installed() -> bool:
    return all(importlib.util.find_spec(n) for n in ("rapidocr", "onnxruntime"))


class PageReader:
    """One engine on one thread. A single size stays loaded, to halve the memory."""

    def __init__(self):
        self.side = None
        self.engine = None

    def _engine(self, side):
        if self.side != side:
            import logging

            import cv2
            from rapidocr import RapidOCR

            logging.getLogger("RapidOCR").setLevel(logging.CRITICAL)
            cv2.setNumThreads(1)
            self.engine = None
            self.engine = RapidOCR(
                params={
                    "Global.use_cls": False,
                    "Global.log_level": "critical",
                    "Global.max_side_len": side,
                    "Det.limit_side_len": side,
                    "Det.limit_type": "max",
                    "EngineConfig.onnxruntime.intra_op_num_threads": 1,
                    "EngineConfig.onnxruntime.inter_op_num_threads": 1,
                }
            )
            self.side = side
        return self.engine

    def read(self, data: bytes, side: int = PAGE_SIDE) -> dict:
        import numpy
        from PIL import Image

        if len(data) > PAGE_LIMIT:
            raise ValueError("Oversized image")
        with Image.open(BytesIO(data)) as image:
            if image.width * image.height > PIXEL_LIMIT:
                raise ValueError("Oversized image")
            image.draft("RGB", (side, side))
            image = image.convert("RGB")
        width, height = image.size
        scale = side / max(width, height)
        if scale < 1 or side == CONTENTS_SIDE:
            size = (max(1, round(width * scale)), max(1, round(height * scale)))
            image = image.resize(size, Image.Resampling.LANCZOS)
        pixels = numpy.asarray(image)[:, :, ::-1]
        found = self._engine(side)(pixels, use_det=True, use_cls=False, use_rec=True)
        rows = []
        if found.boxes is not None:
            high, wide = pixels.shape[:2]
            for box, text, score in zip(found.boxes, found.txts, found.scores):
                (left, top), (right, bottom) = box.min(0), box.max(0)
                if text.strip():
                    rows.append(
                        [
                            text[:300],
                            round(float(score), 2),
                            round(float(left) / wide, 3),
                            round(1 - float(bottom) / high, 3),
                            round(float(right - left) / wide, 3),
                            round(float(bottom - top) / high, 3),
                        ]
                    )
        return {"w": width, "h": height, "rows": rows}

    def page(self, data: bytes) -> dict:
        """A damaged page is an empty page: the others can still settle the index."""
        try:
            return self.read(data)
        except (OSError, ValueError, SyntaxError):
            return {"w": 1, "h": 1, "rows": []}


def enlarge(pages, read) -> dict[str, list]:
    """Small numbers of the contents pages. ``read`` reads one again at a larger size."""
    found = {}
    for index in contents_candidates(prepare(pages)):
        try:
            found[str(index)] = read(index)["rows"]
        except (OSError, ValueError, SyntaxError):
            continue
    return found


def valid(pages, enlarged, count) -> bool:
    """Whether text sent by another machine has the expected shape and size."""

    def rows_ok(rows):
        return (
            isinstance(rows, list)
            and len(rows) <= 2000
            and all(
                isinstance(row, list)
                and len(row) == 6
                and isinstance(row[0], str)
                and len(row[0]) <= 300
                and all(type(v) in (int, float) and -1 <= v <= 2 for v in row[1:])
                for row in rows
            )
        )

    return (
        isinstance(pages, list)
        and len(pages) == count
        and all(
            isinstance(page, dict)
            and all(
                type(page.get(k)) is int and 0 < page[k] <= 200_000 for k in ("w", "h")
            )
            and rows_ok(page.get("rows"))
            for page in pages
        )
        and isinstance(enlarged, dict)
        and len(enlarged) <= 3
        and all(
            isinstance(k, str) and k.isdecimal() and int(k) < count and rows_ok(rows)
            for k, rows in enlarged.items()
        )
    )


def main():
    # When memory runs out in a container, lose this process and not the server.
    with suppress(OSError):
        Path("/proc/self/oom_score_adj").write_text("1000")
    request = json.load(sys.stdin)
    reader = PageReader()
    with zipfile.ZipFile(request["path"]) as archive:

        def fetch(index):
            item = archive.getinfo(request["names"][index])
            if item.file_size > PAGE_LIMIT:
                raise ValueError("Oversized image")
            return archive.read(item)

        pages = []
        for index in range(len(request["names"])):
            try:
                data = fetch(index)
            except (ValueError, zipfile.BadZipFile):
                data = b""
            pages.append(reader.page(data))
            print(json.dumps(pages[-1], ensure_ascii=False), flush=True)

        def again(index):
            return reader.read(fetch(index), CONTENTS_SIDE)

        print(json.dumps({"enlarged": enlarge(pages, again)}), flush=True)


if __name__ == "__main__":
    for name in THREADS:
        os.environ[name] = "1"
    main()
