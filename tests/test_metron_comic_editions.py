from __future__ import annotations

import httpx
import pytest
import respx

from tankarr.comic_editions import (
    ANNUAL_KIND,
    REGULAR_KIND,
    ComicCollectedEdition,
    ComicIssueRef,
    build_comic_edition_map,
    canonical_issue_key,
)
from tankarr.config import Settings
from tankarr.metadata.correlations import correlation_url, normalize_correlation
from tankarr.metadata.metron import (
    MetronMetadataSource,
    metron_issues_to_edition_inputs,
)
from tankarr.metadata.service import MetadataService


def test_overlapping_tpbs_and_omnibus_with_annual_counts_each_issue_once():
    """Renzodef #213 validation cases 1 & 2:
    - Overlapping TPBs (#1-6, #7-12) and Omnibus (#1-12 + Annual #1).
    - Annual #1 shares number '1' with regular Issue #1 without collision.
    - Each issue is counted once per run and once per edition.
    """

    run = "batman-2016"
    regular_issues = [ComicIssueRef(run_id=run, number=str(n)) for n in range(1, 13)]
    annual_one = ComicIssueRef(
        run_id=run, number="1", kind=ANNUAL_KIND, title="Batman Annual #1"
    )
    assert canonical_issue_key(run, REGULAR_KIND, "1") != canonical_issue_key(
        run, ANNUAL_KIND, "1"
    )

    tpb1 = ComicCollectedEdition(
        edition_id="tpb-1",
        title="Batman Vol. 1: I Am Gotham",
        edition_format="tpb",
        language="en",
        publisher="DC Comics",
        volume="1",
        # Include a duplicate pointer to #1 to prove deduplication per edition.
        reprints=tuple(regular_issues[:6] + [regular_issues[0]]),
        owned=True,
    )
    tpb2 = ComicCollectedEdition(
        edition_id="tpb-2",
        title="Batman Vol. 2: I Am Suicide",
        edition_format="tpb",
        language="en",
        publisher="DC Comics",
        volume="2",
        reprints=tuple(regular_issues[6:12]),
        owned=False,
    )
    omnibus = ComicCollectedEdition(
        edition_id="omni-1",
        title="Batman by Tom King Omnibus Vol. 1",
        edition_format="omnibus",
        language="en",
        publisher="DC Comics",
        volume="1",
        reprints=tuple(regular_issues + [annual_one]),
        owned=True,
    )

    result = build_comic_edition_map(
        "Batman (2016)",
        [*regular_issues, annual_one],
        [tpb1, tpb2, omnibus],
    )

    assert result["read_only"] is True
    # 12 regular issues + 1 annual = 13 unique issues (never double-counted).
    assert result["counts"]["total_unique_issues"] == 13
    assert result["counts"]["covered_unique_issues"] == 13
    assert result["counts"]["owned_edition_covered_issues"] == 13
    assert result["counts"]["unique_issues_per_run"] == {run: 13}
    assert result["counts"]["unique_issues_per_run_and_edition"] == {
        run: {"tpb-1": 6, "tpb-2": 6, "omni-1": 13}
    }

    # All 12 regular issues overlap between a TPB and the Omnibus; Annual #1 does not.
    overlap_keys = {item["issue_key"] for item in result["overlaps"]}
    assert len(overlap_keys) == 12
    assert annual_one.key not in overlap_keys
    assert regular_issues[0].key in overlap_keys

    # Both Issue #1 and Annual #1 exist distinctly with separate labels.
    by_key = {item["key"]: item for item in result["issues"]}
    assert by_key[regular_issues[0].key]["label"] == "Issue #1"
    assert by_key[annual_one.key]["label"] == "Annual #1"
    assert by_key[annual_one.key]["covered_by_editions"] == ["omni-1"]


def test_european_collected_edition_counts_once_per_run_and_edition():
    """Renzodef #213 validation case 3:
    Franco-Belgian Intégrale collecting Tomes 1-3 alongside single albums.
    """

    run = "blacksad"
    albums = [
        ComicIssueRef(run_id=run, number="1", title="Quelque part entre les ombres"),
        ComicIssueRef(run_id=run, number="2", title="Arctic-Nation"),
        ComicIssueRef(run_id=run, number="3", title="Âme rouge"),
    ]
    integrale_fr = ComicCollectedEdition(
        edition_id="fr-integrale-1",
        title="Blacksad — L'Intégrale (Tomes 1 à 3)",
        edition_format="integrale",
        language="fr",
        publisher="Dargaud",
        volume="1",
        reprints=tuple(albums),
        owned=True,
    )
    album_en = ComicCollectedEdition(
        edition_id="en-album-1",
        title="Blacksad Vol. 1: Somewhere Within the Shadows",
        edition_format="european_album",
        language="en",
        publisher="Dark Horse Comics",
        volume="1",
        reprints=(albums[0],),
        owned=False,
    )

    result = build_comic_edition_map("Blacksad", albums, [integrale_fr, album_en])
    assert result["counts"]["total_unique_issues"] == 3
    assert result["counts"]["unique_issues_per_run"] == {run: 3}
    assert result["counts"]["unique_issues_per_run_and_edition"] == {
        run: {"fr-integrale-1": 3, "en-album-1": 1}
    }
    editions = {e["edition_id"]: e for e in result["editions"]}
    assert editions["fr-integrale-1"]["edition_format"] == "integrale"
    assert editions["fr-integrale-1"]["language"] == "fr"
    assert editions["en-album-1"]["edition_format"] == "european_album"
    assert len(result["overlaps"]) == 1
    assert result["overlaps"][0]["edition_ids"] == ["fr-integrale-1", "en-album-1"]


@pytest.mark.asyncio
async def test_metron_inactive_without_credentials_and_fetches_when_configured():
    unconfigured = MetronMetadataSource(Settings())
    assert unconfigured.configured is False
    assert "TANKARR_METRON_USERNAME" in (unconfigured.unavailable_reason or "")
    assert await unconfigured.search_series("Batman") == []
    await unconfigured.aclose()

    settings = Settings(metron_username="reader", metron_password="secret")
    source = MetronMetadataSource(settings)
    assert source.configured is True

    with respx.mock(assert_all_called=True) as mock:
        mock.get("https://metron.cloud/api/series/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": 42,
                            "series": "Marvel Zombies",
                            "year_began": 2005,
                            "volume": 1,
                            "issue_count": 5,
                            "publisher": {"name": "Marvel"},
                            "series_type": {"name": "Limited Series"},
                        }
                    ]
                },
            )
        )
        mock.get("https://metron.cloud/api/series/42/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 42,
                    "name": "Marvel Zombies",
                    "desc": "Earth-2149 outbreak.",
                    "year_began": 2005,
                    "year_end": 2006,
                    "issue_count": 5,
                    "cv_id": 18113,
                    "publisher": {"name": "Marvel"},
                    "series_type": {"name": "Limited Series"},
                    "genres": [{"name": "Horror"}],
                },
            )
        )
        mock.get("https://metron.cloud/api/series/42/issue_list/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "next": None,
                    "results": [
                        {
                            "id": 1001,
                            "number": "1",
                            "issue": "Marvel Zombies #1",
                            "cover_date": "2006-02-01",
                            "image": "https://static.metron.cloud/media/issue/mz1.jpg",
                        },
                        {
                            "id": 1002,
                            "number": "1",
                            "issue": "Marvel Zombies Annual #1",
                            "cover_date": "2006-08-01",
                            "image": "https://static.metron.cloud/media/issue/mza1.jpg",
                        },
                    ],
                },
            )
        )
        mock.get("https://metron.cloud/api/issue/2001/").mock(
            return_value=httpx.Response(
                200,
                json={
                    "id": 2001,
                    "number": "1",
                    "issue": "Marvel Zombies TPB #1",
                    "publisher": {"name": "Marvel"},
                    "reprints": [{"id": 1001, "issue": "Marvel Zombies #1"}],
                },
            )
        )

        found = await source.search_series("Marvel Zombies")
        detail = await source.get_series("42")
        issues = await source.list_volumes(detail)
        tpb = await source.get_issue("2001")
    await source.aclose()

    assert found[0]["external_id"] == "42"
    assert detail["content_kind"] == "comic"
    assert detail["status"] == "ended"
    assert detail["external_ids"] == {"metron": "42", "comicvine": "18113"}
    assert [item["issue_number"] for item in issues] == ["1", "Annual 1"]
    refs, editions = metron_issues_to_edition_inputs(
        "Marvel Zombies", [*issues, tpb], series_type="Trade Paperback"
    )
    assert len(refs) == 2
    assert len(editions) == 1
    assert editions[0].edition_format == "tpb"


def test_category_override_comic_classifies_content_kind_and_routes_metron():
    comic_manga = {
        "id": "comic-1",
        "provider": "local",
        "title": "Marvel Zombies (2005)",
        "category_override": "comic",
    }
    classification = MetadataService._classify_content(comic_manga, [])
    assert classification["kind"] == "comic"
    assert classification["source"] == "category_override"

    metron = MetronMetadataSource(Settings())
    applicable_comic, _ = MetadataService._source_applicability(comic_manga, [], metron)
    assert applicable_comic is True

    japanese_manga = {
        "id": "manga-1",
        "provider": "local",
        "title": "Chainsaw Man",
        "original_language": "ja",
    }
    applicable_manga, _ = MetadataService._source_applicability(
        japanese_manga, [], metron
    )
    assert applicable_manga is False


def test_metron_correlation_normalization():
    normalized = normalize_correlation("metron", "https://metron.cloud/series/42/")
    assert normalized["external_id"] == "42"
    assert normalized["url"] == "https://metron.cloud/series/42/"
    assert correlation_url("metron", "42") == "https://metron.cloud/series/42/"
