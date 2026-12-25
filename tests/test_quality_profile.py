"""Quality profiles: allowed sources, their order, and terms, per series."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from tankarr.config import Settings
from tankarr.database import Database
from tankarr.quality_profile import QualityProfile
from tankarr.release_decision import (
    SeriesWanted,
    Wanted,
    automatic_candidates,
    best_release,
    explain_results,
)
from tankarr.source_ranking import SourceRanking
from tests.test_end_to_end_chain import TITLE, Chain, catalogue_work
from tests.test_monitor import chapter, seed_orphan


def profile(*sources: str, **values) -> QualityProfile:
    """``~torrent`` is a temporary source."""

    return QualityProfile(
        name="Fixture",
        sources=[
            {"kind": item.lstrip("~"), "temporary": item.startswith("~")}
            for item in sources
        ],
        **values,
    )


def offer(title: str, protocol: str = "torrent", seeders: int = 5) -> dict:
    return {
        "id": f"{protocol}:{title}",
        "provider": "prowlarr",
        "protocol": protocol,
        "title": title,
        "seeders": seeders,
    }


def choice(offers: list[dict], chosen: QualityProfile | None) -> str | None:
    pool = list(automatic_candidates(offers, Settings(), chosen))
    best = best_release(pool, Wanted(title="River Birds", volume=3))[0]
    return best and best["id"]


def test_the_profile_decides_between_sources_and_the_default_stays():
    usenet = offer("River Birds v03 (Digital)", "usenet")
    torrent = offer("River Birds v03 (Digital)")
    offers = [torrent, usenet]
    assert choice(offers, None) == usenet["id"]
    assert choice(offers, profile("torrent", "usenet")) == torrent["id"]
    # A permanent source is better than a temporary one listed before it.
    assert choice(offers, profile("~torrent", "usenet")) == usenet["id"]
    assert choice([torrent], profile("~torrent", "usenet")) == torrent["id"]
    assert choice([torrent], profile("usenet")) is None


def test_terms_order_releases_of_one_source_but_never_change_the_book():
    plain = offer("River Birds v03")
    group = offer("River Birds v03 (Good_Group)", seeders=1)
    wrong = offer("River Birds v04 (Good Group)")
    scored = profile("torrent", terms=[{"term": "Good Group", "score": 10}])
    named = offer("River Birds v03 (Good Group)", seeders=1)
    assert choice([plain, named, wrong], scored) == named["id"]
    assert choice([plain, group], scored) == plain["id"]  # not the same phrase
    assert choice([wrong], scored) is None
    disliked = profile("torrent", terms=[{"term": "Good Group", "score": -10}])
    assert choice([plain, named], disliked) == plain["id"]
    assert choice([named], disliked) == named["id"]


def test_a_refusal_names_the_profile():
    results = [offer("River Birds v03 (Digital)")]
    explain_results(
        results,
        SeriesWanted("m", ("River Birds",), profile=profile("usenet")),
        Settings(),
        volume="3",
    )
    assert results[0]["decision"] == {
        "accepted": False,
        "reasons": ["the quality profile Fixture does not allow torrents"],
    }


def test_a_profile_lists_each_source_once_and_at_least_one():
    with pytest.raises(ValidationError):
        profile()
    with pytest.raises(ValidationError):
        profile("usenet", "~usenet")


def page_source(name: str, number: str, key: str) -> dict:
    return {
        **chapter(f"{name}-{number}", number),
        "volume": None,
        "provider": "suwayomi",
        "source_key": f"suwayomi:{key}",
        "source_name": key,
    }


@pytest.fixture
def database(tmp_path: Path) -> Database:
    result = Database(tmp_path / "tankarr.sqlite3")
    result.initialize()
    seed_orphan(result, "m")
    result.upsert_chapters(
        "m",
        [
            page_source("site", "1", "mangafire"),
            page_source("curated", "1", "weebcentral"),
            page_source("site", "2", "mangafire"),
        ],
    )
    return result


def preferred(database: Database) -> dict[str, tuple[str, str | None]]:
    return {
        row["chapter"]: (row["id"], row["block_reason"])
        for row in database.preferred_missing_releases("m")
    }


def test_pages_follow_the_profile_and_refused_ones_stay_wanted(database):
    before = preferred(database)
    assert before == {"1": ("curated-1", None), "2": ("site-2", None)}

    ident = database.save_quality_profile(profile("aggregator", "scan_hq"))
    database.update_manga("m", {"quality_profile_id": ident})
    assert preferred(database)["1"] == ("site-1", None)

    database.save_quality_profile(profile("scan_hq"), ident)
    reason = "the quality profile Fixture does not allow aggregators"
    # Still listed, so indexers and later releases are searched for it.
    assert preferred(database) == {
        "1": ("curated-1", None),
        "2": ("site-2", reason),
    }

    database.delete_quality_profile(ident)
    assert database.get_manga("m")["quality_profile_id"] is None
    assert preferred(database) == before


def test_a_file_of_ones_own_is_never_refused():
    ranking = SourceRanking(profile=profile("usenet"))
    own = [
        {"id": provider, "provider": provider}
        for provider in ("manual", "local", "assembled", "prowlarr")
    ]
    assert ranking.refusals(own) == {}


def test_a_series_without_an_allowed_release_waits_until_the_profile_changes(
    tmp_path: Path,
):
    release = f"{TITLE} v01 (2021) (Digital)"
    chain = Chain(tmp_path, catalogue_work(final_volume=1))
    with chain.running():
        chain.add()
        chain.wait_until_wanted(("1", None))
        body = {"name": "Usenet only", "sources": [{"kind": "usenet"}]}
        created = chain.client.post("/api/quality-profiles", json=body)
        assert created.status_code == 201, created.text
        ident = created.json()["id"]
        assert chain.client.post("/api/quality-profiles", json=body).status_code == 409
        path = f"/api/manga/{chain.manga_id}"
        assert (
            chain.client.patch(path, json={"quality_profile_id": 999}).status_code
            == 409
        )
        updated = chain.client.patch(path, json={"quality_profile_id": ident})
        assert updated.json()["quality_profile_id"] == ident
        assert chain.get("/api/quality-profiles")[0]["series_count"] == 1

        chain.network.release(release, seeders=5)
        asked = len(chain.network.queries)
        chain.let_a_week_pass()
        chain.wait("a later search", lambda: len(chain.network.queries) > asked)
        results = chain.get(f"{path}/torrent-search")["results"]
        assert results[0]["decision"]["reasons"] == [
            "the quality profile Usenet only does not allow torrents"
        ]
        assert chain.network.grabs == []

        body["sources"].append({"kind": "torrent", "temporary": True})
        changed = chain.client.put(f"/api/quality-profiles/{ident}", json=body)
        assert changed.status_code == 200, changed.text
        chain.wait_for_a_later_search(release, "imported")

        assert chain.client.delete(f"/api/quality-profiles/{ident}").status_code == 204
        assert chain.get(path)["quality_profile_id"] is None
