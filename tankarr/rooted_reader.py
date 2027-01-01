"""One reader, several library folders.

The reader clients (Komga, Stump, Grimmory) know one library and paths relative
to it. With additional library folders the callers name files with
``library_roots.reader_key``; this class sorts those names by folder and asks
one client per folder. A folder without a reader mapping, or whose disk is not
mounted, is left out: the reader must never be told that its books are gone.
An unused main library is left out too, so it needs no library in the reader.

The service only builds this when additional folders exist.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Iterable
from typing import Any

from tankarr.library_roots import (
    LibraryRoot,
    LibraryRoots,
    reader_key,
    split_reader_key,
)

# A merged report is ready, purged or configured only when every part is.
_ALL_OF = {"ready", "purged", "configured"}


def merge_reports(reports: list[dict[str, Any]]) -> dict[str, Any]:
    """One report for several libraries: counts add up, one problem is a problem."""

    merged = dict(reports[0])
    for report in reports[1:]:
        for key, value in report.items():
            current = merged.get(key)
            if current is None:
                merged[key] = value
            elif isinstance(value, bool) and isinstance(current, bool):
                merged[key] = current and value if key in _ALL_OF else current or value
            elif key == "retry_in_seconds":
                merged[key] = max(current, value)
            elif isinstance(value, int) and isinstance(current, int):
                merged[key] = current + value
            elif isinstance(value, list) and isinstance(current, list):
                merged[key] = [*current, *value]
    return merged


class RootedReader:
    def __init__(self, reader: Any, roots: LibraryRoots):
        self._reader = reader
        self._roots = roots

    def __getattr__(self, name: str) -> Any:
        # A reader without a method keeps lacking it: callers ask for that.
        value = getattr(self._reader, name)
        fan = type(self).__dict__.get(f"_fan_{name}")
        if fan is None or getattr(self._reader, "standalone", False):
            return value
        return fan.__get__(self)

    def _client(self, root: LibraryRoot) -> Any:
        client = type(self._reader)(root.scoped_settings(self._roots.settings))
        # A folder mapped to a library the reader does not have must fail, not
        # fall back to the reader's only library.
        client.exact_library = True
        lock = getattr(self._reader, "_operation_lock", None)
        if lock is not None:
            client._operation_lock = lock
        return client

    def _mapped(self) -> list[LibraryRoot]:
        return [
            root
            for root in self._roots.additional()
            if root.reader_library and self._roots.available(root)
        ]

    def _targets(
        self, keys: Iterable[str]
    ) -> tuple[list[str], list[tuple[LibraryRoot, list[str]]]]:
        """The main library's paths, and the paths of each mapped folder."""

        grouped: dict[str | None, list[str]] = defaultdict(list)
        for key in keys:
            root_id, relative = split_reader_key(str(key))
            grouped[root_id].append(relative)
        main = grouped.pop(None, [])
        return main, [(root, grouped.get(root.id, [])) for root in self._mapped()]

    def _skips_main(self, main: list[str]) -> bool:
        """Whether the reader's main library has nothing to be asked about."""

        return not main and bool(self._mapped()) and self._roots.main_unused()

    async def _audit(self, name: str, keys: Iterable[str]) -> dict[str, Any]:
        main, others = self._targets(keys)
        reports = []
        if not self._skips_main(main):
            reports.append(await getattr(self._reader, name)(main))
        for root, paths in others:
            reports.append(await getattr(self._client(root), name)(paths))
        return merge_reports(reports)

    async def _fan_scan(self, relative_paths: Iterable[str] = ()) -> dict[str, Any]:
        return await self._audit("scan", relative_paths)

    async def _fan_force_scan(
        self, relative_paths: Iterable[str] = ()
    ) -> dict[str, Any]:
        return await self._audit("force_scan", relative_paths)

    async def _fan_ensure_present(
        self, relative_paths: Iterable[str]
    ) -> dict[str, Any]:
        return await self._audit("ensure_present", relative_paths)

    async def _fan_prepare_for_moves(self) -> dict[str, Any]:
        reports = []
        if not self._skips_main([]):
            reports.append(await self._reader.prepare_for_moves())
        for root in self._mapped():
            reports.append(await self._client(root).prepare_for_moves())
        return merge_reports(reports)

    async def _fan_sync_imported_path(self, relative_path: str) -> dict[str, Any]:
        root_id, relative = split_reader_key(str(relative_path))
        if root_id is None:
            return await self._reader.sync_imported_path(relative)
        root = next((item for item in self._mapped() if item.id == root_id), None)
        if root is None:
            return {
                "configured": False,
                "triggered": False,
                "reader_independent": True,
                "reason": "The reader does not see this library folder",
                "path": relative_path,
            }
        return await self._client(root).sync_imported_path(relative)

    async def _fan_catalogue_for_paths(self, relative_paths: Iterable[str]) -> dict:
        main, others = self._targets(relative_paths)
        if self._skips_main(main):
            catalogue: dict[str, Any] = {"configured": True}
        else:
            catalogue = await self._reader.catalogue_for_paths(main)
        if not catalogue.get("configured"):
            return catalogue
        books = dict(catalogue.get("books") or {})
        series = dict(catalogue.get("series") or {})
        for root, paths in others:
            if not paths:
                continue
            part = await self._client(root).catalogue_for_paths(paths)
            books.update(
                (reader_key(root, relative), book)
                for relative, book in (part.get("books") or {}).items()
            )
            series.update(part.get("series") or {})
        return {**catalogue, "books": books, "series": series}

    async def _fan_purge_stale_trash(
        self,
        expected_relative_paths: Iterable[str],
        *,
        path_exists: Callable[[str], bool],
    ) -> dict[str, Any]:
        main, others = self._targets(expected_relative_paths)
        reports = []
        if not self._skips_main(main):
            reports.append(
                await self._reader.purge_stale_trash(main, path_exists=path_exists)
            )
        for root, paths in others:
            reports.append(
                await self._client(root).purge_stale_trash(
                    paths,
                    path_exists=lambda relative, root=root: path_exists(
                        reader_key(root, relative)
                    ),
                )
            )
        return merge_reports(reports)

    async def _fan_reconcile_deleted(
        self,
        relative_paths: Iterable[str],
        *,
        safety_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        main, others = self._targets(relative_paths)
        used = [(root, paths) for root, paths in others if paths]
        reports = []
        if not used and self._skips_main(main):
            used = others
        if main or not used:
            reports.append(
                await self._reader.reconcile_deleted(main, safety_check=safety_check)
            )
        for root, paths in used:
            reports.append(
                await self._client(root).reconcile_deleted(
                    paths, safety_check=safety_check
                )
            )
        return merge_reports(reports)
