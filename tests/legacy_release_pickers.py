"""The two release pickers as they were before the shared decision path.

Frozen on purpose: tests/test_release_decision.py compares the current
pickers with these to prove the merge changed no choice and no review note.
"""

from decimal import Decimal

from tankarr.release_decision import (
    _identity_review_reason,
    _title_leads,
    _undownloadable,
    rank_release,
)
from tankarr.release_decision import decimal_number as _decimal
from tankarr.release_decision import family_corroborates as _family_corroborates
from tankarr.release_kind import classify_release, title_matches_release
from tankarr.torrent_utils import release_match_score


def _ask_or_decide(release: dict, reason: str) -> None:
    """Record a near-miss, and answer it here when it cannot be acted on."""

    release["_review"] = reason
    if _undownloadable(release):
        release["_review"] = f"{reason}; no seeders"
        release["_review_resolution"] = "rejected"


def pick_release(
    results: list[dict],
    *,
    title: str,
    volume: int,
    publisher: str | list[str] | None,
    single_volume: bool = False,
    volume_count: int | None = None,
    wanted_volumes: set[int] | None = None,
    family_corroborated: bool | None = None,
    creators: tuple[str, ...] | list[str] = (),
) -> dict | None:
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    # The planner asks about one release at a time: the family it belongs
    # to was judged on the whole pool and is handed down, not recomputed.
    corroborated = (
        _family_corroborates(title, results, volume_count, publishers)
        if family_corroborated is None
        else family_corroborated
    )
    candidates = []
    for release in results:
        job = release.get("download")
        if job and not job.get("retryable"):
            continue  # already grabbed or being grabbed
        if release.get("blocklisted"):
            continue  # failed before; only the operator grabs it again
        release_title = str(release.get("title") or "")
        if _identity_review_reason(
            title, release_title, publishers, creators
        ) and not _title_leads(title, release_title):
            # "And": every release on earth contains the word. Without the
            # publisher, only a release that *starts* with the title can be
            # the work; the rest ("Queen of Mars", "Biker Mice from Mars")
            # are other works and not even a question, family or no family.
            continue
        kind = classify_release(
            title=str(release.get("title") or ""), size_bytes=release.get("size_bytes")
        )
        if kind.kind == "rejected" or kind.kind == "chapter":
            continue
        if kind.kind == "pack":
            if volume not in kind.volumes:
                continue
            # A pack is safe when it stays inside the work and is mostly what
            # the library is missing. One that runs past the work's last
            # volume, or that would mostly re-download owned books, is a
            # human's call.
            covered = set(kind.volumes)
            overruns = volume_count is not None and any(
                number > volume_count for number in covered
            )
            wanted = set(wanted_volumes or ())
            useful = len(covered & wanted) / len(covered) if wanted else 0.0
            if overruns:
                # Books past the work's last volume mean this is another work
                # (or several bundled together), not a doubtful match. Keep it
                # as history and never spend the operator's attention on it.
                release["_review"] = (
                    f"pack of {len(covered)} volumes beyond the work's {volume_count}"
                )
                release["_review_resolution"] = "rejected"
                continue
            if not wanted:
                release["_review"] = (
                    f"pack of {len(covered)} volumes, none of them missing"
                )
                release["_review_resolution"] = "rejected"
                continue
            if useful < 0.5:
                # Inside the work, but mostly books already owned: whether that
                # is worth the download is a judgement, so it is offered.
                _ask_or_decide(
                    release,
                    f"pack of {len(covered)} volumes, "
                    f"{len(covered & wanted)} of them missing",
                )
                continue
        else:
            hinted = str(kind.volume or release.get("volume") or "")
            if hinted != str(volume):
                # A one-book work is released without a volume number
                # ("Grass (2019) (Drawn&Quarterly) (Digital)"): no hint is fine
                # for volume 1, any other number is not.
                if not (
                    single_volume
                    and volume == 1
                    and not hinted
                    and not release.get("chapter")
                ):
                    continue
        if release_match_score(
            title, str(release.get("title") or "")
        ) < 100 or not title_matches_release(
            title, str(release.get("title") or ""), creators
        ):
            continue
        identity_review = _identity_review_reason(
            title, str(release.get("title") or ""), publishers, creators
        )
        if corroborated and identity_review != "release names an unverified publisher":
            identity_review = None
        if identity_review:
            _ask_or_decide(release, identity_review)
            continue
        score = max(
            (rank_release(release, name) for name in publishers),
            default=rank_release(release, None),
        )
        if score[0] < 0:
            continue
        # A single book beats a pack that happens to contain it.
        candidates.append(((0 if kind.kind == "pack" else 1, *score), release))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def _release_chapter(release: dict, kind) -> Decimal | None:
    return _decimal(kind.chapter) or _decimal(release.get("chapter"))


def pick_chapter_release(
    results: list[dict],
    *,
    title: str,
    chapter: str,
    publisher: str | list[str] | None = None,
) -> tuple[dict | None, str]:
    """The one indexer result that is unmistakably this chapter of this work.

    Several releases of the same chapter are a choice, not an ambiguity: the
    ranking picks among them exactly as the volume hunt does. What is never
    resolved here is a *different work* - a rival result whose name is not
    this work's title - and a chapter number that has to be guessed.
    """

    wanted = _decimal(chapter)
    if wanted is None:
        return None, "the slot has no chapter number to search for"
    publishers = [publisher] if isinstance(publisher, str) else list(publisher or [])
    candidates: list[tuple[tuple[int, ...], dict]] = []
    reviewed = 0
    for release in results:
        job = release.get("download")
        if job and not job.get("retryable"):
            continue  # already grabbed or being grabbed
        if release.get("blocklisted"):
            continue  # failed before; only the operator grabs it again
        name = str(release.get("title") or "")
        kind = classify_release(
            title=name,
            pages=release.get("pages"),
            size_bytes=release.get("size_bytes"),
        )
        if kind.kind != "chapter":
            continue
        if _release_chapter(release, kind) != wanted:
            continue
        if release_match_score(title, name) < 100 or not title_matches_release(
            title, name
        ):
            continue
        identity_review = _identity_review_reason(title, name, publishers)
        if identity_review:
            release["_review"] = identity_review
            reviewed += 1
            continue
        score = max(
            (rank_release(release, name) for name in publishers),
            default=rank_release(release, None),
        )
        if score[0] < 0:
            continue  # a dead torrent is not a candidate
        candidates.append((score, release))
    if not candidates:
        if reviewed:
            return None, f"{reviewed} result(s) name the work too loosely to take"
        return None, "no indexer result is this chapter of this work"
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1], ""
