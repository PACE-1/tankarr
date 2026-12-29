"""Conservative indexer fallback for individually numbered foreign books."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import shutil
from pathlib import Path

from tankarr.archive import package_cbz_validated
from tankarr.chapter_mapping import canonical_number
from tankarr.importer import ARCHIVE_SUFFIXES
from tankarr.languages import SUPPORTED_LANGUAGES
from tankarr.release_kind import classify_release, title_matches_release
from tankarr.translation_policy import matches_slot, slot_key, source_rank
from tankarr.volume_hunt import automatic_candidates

logger = logging.getLogger(__name__)

# An unreachable download client fails every grab: do not use up all candidates.
MAX_FAILED_GRABS = 3


_BRACKETED = re.compile(r"[\[(]([^)\]]+)[\])]")
# Short codes count only inside brackets. A bare "it" is an English word,
# not a request to collect Italian as a library language.
_TOKEN_LANGUAGE = {
    "ja": "ja",
    "jp": "ja",
    "jpn": "ja",
    "jap": "ja",
    "japanese": "ja",
    "raw": "ja",
    "raws": "ja",
    "zh": "zh",
    "cn": "zh",
    "chi": "zh",
    "chs": "zh",
    "zho": "zh",
    "chinese": "zh",
    "zh-hk": "zh-hk",
    "cht": "zh-hk",
    "ko": "ko",
    "kr": "ko",
    "kor": "ko",
    "korean": "ko",
    "fr": "fr",
    "fre": "fr",
    "fra": "fr",
    "french": "fr",
    "it": "it",
    "ita": "it",
    "italian": "it",
    "italiano": "it",
    "es": "es",
    "spa": "es",
    "spanish": "es",
    "de": "de",
    "ger": "de",
    "deu": "de",
    "german": "de",
    "pt": "pt",
    "por": "pt",
    "portuguese": "pt",
    "pt-br": "pt-br",
    "ru": "ru",
    "rus": "ru",
    "russian": "ru",
    "en": "en",
    "eng": "en",
    "english": "en",
}
_NAME_LANGUAGE = (
    ("japanese", "ja"),
    ("chinese", "zh"),
    ("korean", "ko"),
    ("french", "fr"),
    ("italian", "it"),
    ("italiano", "it"),
    ("spanish", "es"),
    ("german", "de"),
    ("portuguese", "pt"),
    ("russian", "ru"),
    ("english", "en"),
)
_JAPANESE_VOLUME = re.compile(r"第\s*\d+(?:\s*[-~]\s*\d+)?\s*巻|全\s*\d+\s*巻")
_CHINESE_VOLUME = re.compile(r"第\s*\d+(?:\s*[-~]\s*\d+)?\s*卷")


def claimed_source_language(title: str) -> str | None:
    """The one source language a release name actually claims.

    A name that claims nothing, or that claims two languages, is not given
    the series language. The caller leaves it for the preferred-language
    search, which has its own evidence rules.
    """

    folded = str(title or "").casefold()
    found: list[str] = []

    def add(code: str | None) -> None:
        if code and code not in found:
            found.append(code)

    for match in _BRACKETED.finditer(folded):
        for token in re.split(r"[,;/\s]+", match.group(1)):
            add(_TOKEN_LANGUAGE.get(token))
    for name, code in _NAME_LANGUAGE:
        if re.search(r"(?<![a-z])" + re.escape(name) + r"(?![a-z])", folded):
            add(code)
    if len(found) == 1:
        return found[0]
    if found:
        return None
    if _JAPANESE_VOLUME.search(title or ""):
        add("ja")
    if _CHINESE_VOLUME.search(title or ""):
        add("zh")
    if len(found) == 1:
        return found[0]
    return None


def release_language(title: str, language: str) -> bool:
    """A search language is not evidence. Require an explicit name marker too.

    The processor must subsequently verify the language of the actual OCR text.
    This only avoids downloading obviously unrelated language editions.
    """
    labels = dict(SUPPORTED_LANGUAGES)
    names = [language, labels.get(language, "").split(" (")[0]]
    if language == "ja":
        names += ["jpn", "jap", "raw"]
    return any(
        name
        and re.search(
            r"(?<![a-z])" + re.escape(name.casefold()) + r"(?![a-z])", title.casefold()
        )
        for name in names
    )


def _single_number(value: object) -> str | None:
    number = canonical_number(value)
    return number if number and re.fullmatch(r"\d+(?:\.\d+)?", number) else None


def _slot_keys(items: list[dict]) -> set[str]:
    """Slot keys of missing items: books and, for series followed in
    chapters or issues, single chapters."""

    keys = set()
    for item in items:
        try:
            keys.add(slot_key(item))
        except ValueError:
            continue
    return keys


def release_slots(kind) -> set[str]:
    """The slots one classified release can fill.

    A book or a pack fills books. A single numbered chapter or issue
    ("Series 004 (Italian)") fills that chapter; a chapter range does not
    name one slot and is left alone.
    """

    if kind.kind == "pack":
        numbers = [_single_number(volume) for volume in kind.volumes]
        return {f"volume:{number}" for number in numbers if number is not None}
    if kind.kind == "volume":
        number = _single_number(kind.volume)
        return {f"volume:{number}"} if number is not None else set()
    if kind.kind == "chapter":
        number = _single_number(kind.chapter)
        return {f"chapter:{number}"} if number is not None else set()
    return set()


def _item_slot(item: dict, job: dict, planned: set[str], *, single: bool) -> str:
    chapter = canonical_number(item.get("chapter"))
    if chapter is not None:
        return f"chapter:{chapter}"
    volume = canonical_number(item.get("volume"))
    if volume is not None:
        # A bare number ("Series 004") names an issue or a chapter as often
        # as a book: the slot the request planned from the release name
        # decides for a single archive.
        if (
            (single or item.get("bare_number"))
            and not item.get("explicit_volume")
            and f"chapter:{volume}" in planned
            and f"volume:{volume}" not in planned
        ):
            return f"chapter:{volume}"
        return f"volume:{volume}"
    if not single:
        return ""
    # One archive without a number inside: the release name decided the slot.
    for unit, hint in (("chapter", "chapter_hint"), ("volume", "volume_hint")):
        number = canonical_number(job.get(hint))
        if number is not None and f"{unit}:{number}" in planned:
            return f"{unit}:{number}"
    return ""


class TranslationAcquisition:
    def __init__(self, manager, torrents):
        self.manager = manager
        self.torrents = torrents
        self.database = manager.database

    def can_finish_source(self, job: dict) -> bool:
        evidence = job.get("language_evidence") or {}
        if "translation_jobs" not in evidence:
            return False
        try:
            return all(
                self.manager.store.get(identifier)["status"] == "completed"
                for identifier in evidence["translation_jobs"]
            )
        except KeyError:
            return False

    async def finish_sources(self):
        if self.torrents.completed_action != "remove_after_import":
            return
        for job in self.database.iter_torrent_cleanup():
            if (
                (job.get("language_evidence") or {}).get("translation_request")
                and job.get("qbit_state") != "removed"
                and self.can_finish_source(job)
            ):
                try:
                    await self.torrents._remove_from_client(
                        job,
                        "translation imported; source removed according to download policy",
                    )
                except Exception:  # noqa: BLE001 - retry client cleanup independently of completed translation
                    self.database.update_torrent_download(
                        job["id"],
                        message="Translation imported; waiting to apply download retention policy",
                    )

    async def hunt(
        self,
        manga_id: str,
        languages: list[str],
    ) -> int:
        manga = self.database.get_manga(manga_id)
        if (
            not self.manager.enabled(manga)
            or manga.get("edition_book_count") is not None
        ):
            # A differently sized edition requires explicit book/chapter assignment.
            return 0
        known = self.manager.store.slots(manga_id, manga["preferred_language"])
        pending = self.database.list_torrent_downloads(manga_id=manga_id, limit=500)
        taken = {
            key
            for job in pending
            if job["status"] != "failed"
            for key in (job.get("language_evidence") or {})
            .get("translation_request", {})
            .get("slots", [])
        }
        missing = _slot_keys(self.manager._missing(manga_id)) - known - taken
        if not missing:
            return 0
        target = self.manager.release_sources._target(manga_id)
        titles = list(
            dict.fromkeys([manga["title"], *target.get("alternate_titles", [])])
        )[:3]
        candidates = {}
        archive = getattr(self.torrents, "internet_archive", None)
        if archive is not None and archive.enabled:
            # Localised editions may only be listed under the translated
            # title. Search each known title once, across all languages.
            for title in titles:
                try:
                    releases = await archive.search_translation(title, limit=50)
                except Exception as error:  # noqa: BLE001 - keep results from the other titles and indexers
                    logger.warning(
                        "Translation Archive search unavailable (%s)",
                        type(error).__name__,
                    )
                    continue
                for release in releases:
                    if release.get("language") in languages and title_matches_release(
                        title, release["title"]
                    ):
                        candidates[(release["provider"], str(release["id"]))] = dict(
                            release
                        )
        if self.manager.settings.prowlarr_enabled:
            # One search, not one search per library language. The language
            # argument is not a filter: a release is eligible only when its
            # name claims a source language translation can read.
            for title in titles:
                try:
                    releases = await self.torrents.prowlarr.search(
                        title, language="*", limit=50
                    )
                except Exception as error:  # noqa: BLE001 - retain working direct-download candidates
                    logger.warning(
                        "Translation indexer search unavailable (%s)",
                        type(error).__name__,
                    )
                    continue
                for release in releases:
                    claimed = claimed_source_language(str(release.get("title") or ""))
                    if claimed in languages and title_matches_release(
                        title, release["title"]
                    ):
                        candidates[
                            (
                                str(release.get("provider") or "prowlarr"),
                                str(release["id"]),
                            )
                        ] = {"provider": "prowlarr", **release, "language": claimed}
        # The same rules as every other automatic grab: the operator's terms, the
        # blocklist, and no second download of a release that already has one.
        allowed = list(
            automatic_candidates(list(candidates.values()), self.manager.settings)
        )
        history = self.database.torrent_search_history(
            manga_id, [str(release["info_hash"]) for release in allowed]
        )
        # A local fault or an outage says nothing about the release, so it may
        # be taken again; a blocklisted one never is.
        seen = {
            info_hash for info_hash, job in history.items() if not job.get("retryable")
        } | set(self.database.failed_release_blocks(allowed))
        grabbed = failed = 0
        for release in sorted(allowed, key=lambda item: source_rank(item, manga)):
            if str(release["info_hash"]).casefold() in seen:
                continue
            language = release["language"]
            current = self.database.get_manga(manga_id)
            if (
                not self.manager.enabled(current)
                or current["preferred_language"] != manga["preferred_language"]
                or current.get("edition_book_count") is not None
            ):
                return grabbed
            self.manager.service.assert_mutations_allowed()
            kind = classify_release(title=release["title"], language=language)
            selected = release_slots(kind) & missing
            selected &= _slot_keys(
                self.manager._missing(manga_id)
            ) - self.manager.store.slots(manga_id, manga["preferred_language"])
            if not selected:
                continue
            if (
                release.get("protocol", "torrent") == "torrent"
                and int(release.get("seeders") or 0) <= 0
            ):
                continue
            request = {
                "source_language": language,
                "target_language": manga["preferred_language"],
                "slots": sorted(selected),
            }
            provider = str(release.get("provider") or "prowlarr")
            self.torrents._release_cache[(manga_id, provider, str(release["id"]))] = (
                asyncio.get_running_loop().time(),
                dict(release),
            )
            try:
                await self.torrents.grab(
                    manga_id, provider, str(release["id"]), translation=request
                )
            except Exception as error:  # noqa: BLE001 - the next candidate may work
                logger.warning(
                    "Translation source could not be grabbed (%s)",
                    type(error).__name__,
                )
                failed += 1
                if failed >= MAX_FAILED_GRABS:
                    return grabbed
                continue
            missing -= selected
            grabbed += 1
            if not missing or grabbed >= 2:
                return grabbed
        return grabbed

    async def stage_torrent(self, job: dict, content: Path) -> dict:
        request = job["language_evidence"]["translation_request"]
        manga = self.database.get_manga(job["manga_id"])
        if not self.manager.enabled(manga):
            return self.database.update_torrent_download(
                job["id"],
                status="completed",
                message="Source downloaded; waiting for translation fallback to be enabled",
            )
        if manga["preferred_language"] != request["target_language"]:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                message="Translation target changed; source archive preserved",
            )
        if manga.get("edition_book_count") is not None:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                message="Managed edition changed; explicit source assignment is required",
            )
        self.manager.service.assert_mutations_allowed()
        scan = await asyncio.to_thread(
            self.manager.importer.scan_torrent_content,
            content,
            release_title=str(job.get("title") or ""),
            manga_id=manga["id"],
        )
        owned = self.database.list_chapters(manga["id"], request["target_language"])
        planned = {
            key
            for key in request["slots"]
            if not any(
                item.get("downloaded") and matches_slot(item, key) for item in owned
            )
        }
        staged = []
        for item in scan["items"]:
            path = (scan["root"] / item["path"]).resolve()
            if (
                not path.is_relative_to(scan["root"].resolve())
                or path.is_symlink()
                or path.suffix.casefold() not in ARCHIVE_SUFFIXES
            ):
                continue
            key = _item_slot(item, job, planned, single=len(scan["items"]) == 1)
            if key not in planned:
                continue
            unit, number = key.split(":", 1)
            source = {
                "id": f"torrent:{job['id']}:{hashlib.sha256(item['path'].encode()).hexdigest()[:16]}",
                "provider": "upload",
                "language": request["source_language"],
                "chapter": number if unit == "chapter" else None,
                "volume": number if unit == "volume" else None,
                "release_unit": unit,
                "title": job["title"],
                "source_url": job.get("source_url", ""),
                "source_name": job.get("indexer"),
            }
            async with self.manager.service._mutation_lock:
                self.manager.service.assert_mutations_allowed()
                current = self.database.get_manga(manga["id"])
                if (
                    not self.manager.enabled(current)
                    or current["preferred_language"] != request["target_language"]
                ):
                    return self.database.update_torrent_download(
                        job["id"],
                        status="completed",
                        message="Translation settings changed; source archive preserved",
                    )
                translated = self.manager.store.create(
                    manga["id"], source, request["target_language"]
                )
                if translated["source"]["id"] != source["id"]:
                    continue
                directory = self.manager.directory(translated)
                directory.mkdir(parents=True, exist_ok=True)
                if not (directory / "source.cbz").exists():
                    pages = await self.manager.service._finish_import_thread(
                        self.manager.importer._extract_pages,
                        path,
                        directory / "source-pages",
                    )
                    await self.manager.service._finish_import_thread(
                        package_cbz_validated,
                        directory / "source.cbz",
                        pages,
                        manga,
                        source,
                    )
                    await asyncio.to_thread(
                        shutil.rmtree, directory / "source-pages", True
                    )
                staged.append(translated["id"])
        if planned and not staged:
            return self.database.update_torrent_download(
                job["id"],
                status="failed",
                message="No unambiguous source CBZ matched the missing books; source preserved",
            )
        return self.database.update_torrent_download(
            job["id"],
            status="imported",
            progress=1,
            content_path=content,
            language_evidence={**job["language_evidence"], "translation_jobs": staged},
            message=f"Source staged for {len(staged)} translation job(s); no foreign file imported into the library",
        )
