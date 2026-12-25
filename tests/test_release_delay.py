"""Delays, the releases that wait for them, and v2 or repack replacements."""

from __future__ import annotations

from pathlib import Path

import pytest

from tankarr import pending_releases
from tankarr.release_decision import SeriesWanted
from tankarr.release_upgrade import (
    Held,
    decide_upgrade,
    release_group,
    release_revision,
)
from tests.test_end_to_end_chain import TITLE, Chain, catalogue_work
from tests.test_quality_upgrades import other_book

FIRST = f"{TITLE} v01 (2021) (Group)"
BETTER = f"{TITLE} v01 (2021) (Digital) (Group)"


@pytest.fixture(autouse=True)
def look_often(monkeypatch):
    monkeypatch.setattr(pending_releases, "CHECK_SECONDS", 0.2)


def delayed(tmp_path: Path) -> Chain:
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {
        "torrent_delay_minutes": 60,
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
    }
    return chain


def waiting(chain: Chain) -> list[str]:
    return sorted(item["title"] for item in chain.get("/api/pending-releases"))


def an_hour_passes(chain: Chain, title: str) -> None:
    """For this release only: found one hour earlier than it was."""

    with chain.database.connect() as connection:
        connection.execute(
            "UPDATE pending_release SET release_json=json_set(release_json, "
            "'$.found_at', '2000-01-01T00:00:00+00:00') "
            "WHERE json_extract(release_json, '$.title')=?",
            (title,),
        )


def test_the_best_waiting_release_is_taken_when_the_first_is_due(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("the first release", lambda: waiting(chain) == [FIRST])
        listed = chain.client.get("/api/pending-releases")
        assert listed.json()[0]["volumes"] == [1]
        # The reference that downloads it stays on the server.
        assert "download?link" not in listed.text and "magnet" not in listed.text
        chain.wait_until_wanted(("1", None))

    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.wait("both", lambda: waiting(chain) == sorted([FIRST, BETTER]))
        assert chain.network.grabs == []
        an_hour_passes(chain, FIRST)
        chain.wait_for_status(BETTER, "imported")
        chain.wait("an empty list", lambda: not waiting(chain))
        assert chain.network.grabs == [BETTER]


def test_a_waiting_release_can_be_dropped_or_grabbed_by_hand(tmp_path: Path):
    chain = delayed(tmp_path)
    chain.network.release(FIRST, seeders=5)
    chain.network.release(BETTER, seeders=5)
    with chain.running():
        chain.add()
        chain.wait("a release", lambda: waiting(chain))
        rows = {
            item["title"]: item["id"] for item in chain.get("/api/pending-releases")
        }
        # Only the best of one search waits, not everything it found.
        assert list(rows) == [BETTER]
        path = f"/api/pending-releases/{rows[BETTER]}"
        assert chain.client.delete(path).status_code == 204
        assert chain.client.delete(path).status_code == 404
        assert chain.client.post(f"{path}/grab").status_code == 404

        # Later reads of the feed still find it. It is not taken again.
        asked = len(chain.network.queries)
        chain.wait("later reads", lambda: len(chain.network.queries) > asked + 2)
        assert BETTER not in waiting(chain) and chain.network.grabs == []

        chain.network.releases = [
            item for item in chain.network.releases if item["name"] != BETTER
        ]
        chain.wait("the other one", lambda: waiting(chain) == [FIRST])
        (row,) = chain.get("/api/pending-releases")
        grabbed = chain.client.post(f"/api/pending-releases/{row['id']}/grab")
        assert grabbed.status_code == 200, grabbed.text
        chain.wait_for_status(FIRST, "imported")
        assert waiting(chain) == []


def test_a_release_older_than_the_delay_does_not_wait(tmp_path: Path):
    chain = delayed(tmp_path)
    with chain.running():
        pending = chain.client.app.state.torrents.pending
        now = "2026-01-01T12:00:00+00:00"
        old = {"found_at": now, "publish_at": "2026-01-01T08:00:00Z"}
        new = {"found_at": now, "publish_at": "2026-01-01T11:30:00Z"}
        wrong_clock = {"found_at": now, "publish_at": "2027-01-01T00:00:00Z"}

        def due(release: dict, protocol: str = "torrent") -> str:
            return pending.due_at({**release, "protocol": protocol}).isoformat()

        assert due(old) == "2026-01-01T09:00:00+00:00"
        assert due(new) == "2026-01-01T12:30:00+00:00"
        assert due(wrong_clock) == "2026-01-01T13:00:00+00:00"
        assert due(new, "usenet") == "2026-01-01T11:30:00+00:00"


@pytest.mark.parametrize(
    ("title", "revision", "group"),
    [
        ("Harbor Lantern v02 (2021) (Digital) (Group)", 1, "group"),
        ("Harbor Lantern v03 (2021) (Digital) (Group) (v2)", 2, "group"),
        ("Harbor Lantern v03 (2021) (Digital-Repack) (Group)", 2, "group"),
        ("[Group] Harbor Lantern c012v2 [1080p]", 2, "group"),
        ("Harbor Lantern c012 (v3) (Group)", 3, "group"),
        ("Harbor Lantern v2", 1, None),
        ("Harbor Lantern v03 (2021) (Digital)", 1, None),
    ],
)
def test_revision_and_group_are_read_from_the_name(title, revision, group):
    assert (release_revision(title), release_group(title)) == (revision, group)


def test_only_a_later_version_of_the_same_group_replaces():
    owned = f"{TITLE} v01 (2021) (Digital) (Group)"

    def replaces(title: str, held: str = owned, **values) -> bool:
        decision, found = decide_upgrade(
            {"title": title, "provider": "prowlarr", "seeders": 5},
            SeriesWanted("m", (TITLE,), volume_count=2),
            [Held("c", "0" * 64, "torrent", held, volume=1)],
            **{"revisions": True, **values},
        )
        assert decision.accepted == (found is not None)
        return decision.accepted

    second = f"{owned} (v2)"
    assert replaces(second)
    assert not replaces(second, revisions=False)
    assert not replaces(second, held=second)
    assert not replaces(owned, held=second)
    assert not replaces(f"{TITLE} v01 (2021) (Digital) (Rival) (v2)")
    assert not replaces(f"{TITLE} v01 (2021) (Digital) (v2)")
    assert not replaces(f"{TITLE} v02 (2021) (Digital) (Group) (v2)")


def test_a_repack_replaces_the_owned_book(tmp_path: Path):
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    chain.settings = {
        "wanted_search_enabled": False,
        "feed_sync_enabled": True,
        "feed_sync_interval_seconds": 1,
        "release_revision_upgrades_enabled": True,
    }
    repack = f"{TITLE} v01 (2021) (Repack) (Group)"
    chain.network.release(FIRST, seeders=5)
    with chain.running():
        chain.add()
        chain.wait_for_status(FIRST, "imported")
        before = chain.read_only_book()
        chain.network.release(
            f"{TITLE} v01 (2021) (Repack) (Rival)", seeders=50, content=other_book
        )
        chain.network.release(repack, seeders=1, content=other_book)
        chain.wait_for_status(repack, "imported")
        opened = chain.get(f"/api/reader/books/{before['id']}")
        assert opened["page_count"] == 4
        assert chain.network.grabs == [FIRST, repack]
