from __future__ import annotations

from tankarr.config import Settings
from tankarr.metadata.anilist import AniListMetadataSource
from tankarr.metadata.base import MetadataSource
from tankarr.metadata.comicvine import ComicVineMetadataSource
from tankarr.metadata.kitsu import KitsuMetadataSource
from tankarr.metadata.mangabaka import MangaBakaMetadataSource
from tankarr.metadata.mangadex import MangaDexMetadataSource
from tankarr.metadata.mangaupdates import MangaUpdatesMetadataSource
from tankarr.metadata.metron import MetronMetadataSource
from tankarr.metadata.myanimelist import MyAnimeListMetadataSource
from tankarr.metadata.openlibrary import OpenLibraryMetadataSource


def build_metadata_sources(settings: Settings) -> list[MetadataSource]:
    """Build the metadata catalogues Tankarr queries.

    MangaBaka is the whole spine: identity, counts, description, official
    links - and the identifiers of the same work on MangaUpdates, AniList,
    Kitsu and MyAnimeList. Those four are followers: they are never searched
    by title, only read by the id MangaBaka hands over, so each record is
    the same work by construction. What they add is a second, third and
    fourth opinion on the numbers, which is what lets the canonical record
    tell a corroborated count from a lone claim.

    MangaDex and Open Library are volume-only catalogues: they never affect
    series identity, and supply official volume covers and edition metadata
    (ISBN, page count, publication year) for owned and catalogue volumes.
    """

    spine: MetadataSource = MangaBakaMetadataSource(settings)
    followers: list[MetadataSource] = [
        MangaUpdatesMetadataSource(settings),
        AniListMetadataSource(settings),
        KitsuMetadataSource(settings),
        MyAnimeListMetadataSource(settings),
    ]
    for source in followers:
        # Exact identifier only. A follower that could also search by title
        # would reintroduce the ambiguity MangaBaka exists to remove.
        source.automatic_matching = False
    comic_sources: list[MetadataSource] = [
        MetronMetadataSource(settings),
        ComicVineMetadataSource(settings),
    ]
    volume_catalogues: list[MetadataSource] = [
        MangaDexMetadataSource(settings),
        OpenLibraryMetadataSource(settings),
    ]
    return [spine, *followers, *comic_sources, *volume_catalogues]


__all__ = ["MetadataSource", "build_metadata_sources"]
