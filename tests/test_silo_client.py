import asyncio
from unittest.mock import AsyncMock

import pytest

from backend.enums import MediaType
from backend.services.silo import SiloClient
from backend.services.silo_inventory import SiloService


@pytest.mark.parametrize("library_type", ["series", "tvshows", " TV ", "show"])
def test_silo_counts_a_shared_episode_file_once(monkeypatch, library_type):
    async def run():
        client = SiloService("test", "http://silo")
        fields = {"added_at": "2026-12-20T00:00:00Z", "library_ids": ["1"]}
        monkeypatch.setattr(
            client,
            "_get",
            AsyncMock(
                return_value={
                    "items": [
                        {"id": "1", "name": "Shows", "type": library_type},
                        {"id": "2", "name": "Movies", "type": "movies"},
                        {"id": "3", "name": "Books", "type": "audiobooks"},
                    ]
                }
            ),
        )
        monkeypatch.setattr(
            client,
            "get_catalog",
            AsyncMock(
                return_value=[
                    dict(
                        fields,
                        content_id="show",
                        type="series",
                        title="Show",
                        versions=[],
                    ),
                    dict(
                        fields,
                        content_id="one",
                        type="episode",
                        title="Pilot",
                        series_id="show",
                        season_number=1,
                        episode_number=1,
                        versions=[
                            {
                                "file_id": "file",
                                "file_path": "/tv/Show/S01E01-E02.mkv",
                                "library_id": "1",
                                "file_size": 42,
                            }
                        ],
                    ),
                ]
            ),
        )
        monkeypatch.setattr(client, "get_playback_history", AsyncMock(return_value=[]))
        monkeypatch.setattr(
            client, "get_file_ranges", AsyncMock(return_value={"file": (1, 2)})
        )
        try:
            assert await client.get_series_libraries() == [{"id": "1", "name": "Shows"}]
            assert await client.get_movie_libraries() == [{"id": "2", "name": "Movies"}]
            assert not await client.is_inventory_empty(MediaType.SERIES, ["1"])
            [show] = await client.get_aggregated_series(["1"])
            [season] = show.season_data
            assert season.episode_count == 2
            assert [ep.episode_number for ep in season.episode_data] == [1, 2]
            assert {ep.versions[0].service_media_id for ep in season.episode_data} == {
                "file"
            }
            assert season.size == show.size == 42
        finally:
            await client.close()

    asyncio.run(run())


def test_silo_catalog_follows_cursor_after_empty_page(monkeypatch):
    async def run():
        client = SiloClient("test", "http://silo")
        request = AsyncMock(
            side_effect=[
                {"items": [], "page": {"has_more": True, "next_cursor": "next"}},
                {"items": [{"content_id": "movie"}], "page": {"has_more": False}},
            ]
        )
        monkeypatch.setattr(client, "_get", request)
        try:
            assert await client.get_catalog() == [{"content_id": "movie"}]
            request.assert_awaited_with(
                "admin/catalog/items",
                {"include_file_paths": "true", "limit": "200", "cursor": "next"},
            )
        finally:
            await client.close()

    asyncio.run(run())


def test_silo_movie_uses_selected_files_and_distinct_profile_plays(monkeypatch):
    async def run():
        client = SiloService("test", "http://silo")
        movie = {
            "content_id": "movie-tmdb-12",
            "type": "movie",
            "title": "Test Movie",
            "tmdb_id": "12",
            "library_ids": ["1", "2"],
            "added_at": "2026-12-20T00:00:00Z",
            "versions": [
                {
                    "file_id": library_id,
                    "library_id": library_id,
                    "file_path": f"/media/{library_id}/movie.mkv",
                    "file_size": 12,
                }
                for library_id in ("1", "2")
            ],
        }
        play = {
            "media_item_id": movie["content_id"],
            "media_type": "movie",
            "user_id": "1",
            "profile_name": "Viewer",
            "completed": True,
            "ended_at": "2026-12-24T00:00:00Z",
        }
        monkeypatch.setattr(
            client,
            "get_libraries",
            AsyncMock(return_value=[{"id": "1", "name": "Movies", "type": "movies"}]),
        )
        monkeypatch.setattr(client, "get_catalog", AsyncMock(return_value=[movie]))
        plays = [
            dict(play, session_id="session-a", profile_id="a"),
            dict(play, session_id="session-b", profile_id="b"),
            dict(play, session_id="session-c", profile_id="b", completed=False),
        ]
        monkeypatch.setattr(
            client, "get_playback_history", AsyncMock(return_value=[*plays, plays[0]])
        )
        try:
            [result] = await client.get_aggregated_movies(["1"])
            assert result.external_ids.tmdb == 12
            assert [version.path for version in result.versions] == [
                "/media/1/movie.mkv"
            ]
            assert result.view_count == result.played_by_user_count == 2
            assert not result.watch_history_complete
            with pytest.raises(ValueError, match="cannot see every selected library"):
                await client.get_aggregated_movies(["2"])
        finally:
            await client.close()

    asyncio.run(run())


def test_silo_catalog_rejects_repeated_cursor(monkeypatch):
    async def run():
        client = SiloClient("test", "http://silo")
        monkeypatch.setattr(
            client,
            "_get",
            AsyncMock(
                return_value={
                    "items": [],
                    "page": {"has_more": True, "next_cursor": "repeated"},
                }
            ),
        )
        try:
            with pytest.raises(ValueError, match="invalid page cursor"):
                await client.get_catalog()
        finally:
            await client.close()

    asyncio.run(run())


def test_silo_unidentified_playback_is_unavailable(monkeypatch):
    async def run():
        client = SiloClient("test", "http://silo")
        monkeypatch.setattr(client, "_list", AsyncMock(return_value=[{}]))
        try:
            snapshot = await client.get_live_sessions()
            assert not snapshot.available
        finally:
            await client.close()

    asyncio.run(run())


def test_silo_playback_resolves_only_selected_version(monkeypatch):
    async def run():
        client = SiloClient("test", "http://silo")
        monkeypatch.setattr(
            client,
            "_list",
            AsyncMock(
                return_value=[{"media_item_id": "episode", "media_file_id": "2"}]
            ),
        )
        monkeypatch.setattr(
            client,
            "get_catalog",
            AsyncMock(
                return_value=[
                    {
                        "content_id": "episode",
                        "series_id": "series",
                        "versions": [
                            {"file_id": "1", "file_path": "/media/other.mkv"},
                            {"file_id": "2", "file_path": "/media/current.mkv"},
                        ],
                    }
                ]
            ),
        )
        try:
            snapshot = await client.get_live_sessions()
            assert snapshot.available
            [active] = snapshot.sessions
            assert active.paths == ("/media/current.mkv",)
            assert active.parent_ids == ("series",)
            assert active.media_id == "2"
        finally:
            await client.close()

    asyncio.run(run())
