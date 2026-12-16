"""Tests for HardlinkResolver and the media.hardlink_count rule field."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from backend.core.rule_engine import (
    TARGET_EPISODE,
    TARGET_MOVIE_VERSION,
    TARGET_SEASON,
    TARGET_SERIES,
    HardlinkResolver,
    evaluate_advanced_rule,
    evaluate_advanced_rule_state,
    validate_rule_definition,
)
from backend.database import Base
from backend.database.models import (
    Episode,
    EpisodeVersion,
    Movie,
    MovieVersion,
    ReclaimCandidate,
    ReclaimRule,
    Season,
    Series,
    SeriesServiceRef,
)
from backend.enums import MediaType, Service
from backend.tasks import cleanup


def _make_rule(operator: str, value: int, target_scope: str) -> ReclaimRule:
    media_type = (
        MediaType.MOVIE if target_scope == TARGET_MOVIE_VERSION else MediaType.SERIES
    )
    return ReclaimRule(
        name="Hardlink test",
        media_type=media_type,
        enabled=True,
        target_scope=target_scope,
        definition={
            "version": 1,
            "root": {
                "type": "group",
                "op": "and",
                "children": [
                    {
                        "type": "condition",
                        "field": "media.hardlink_count",
                        "operator": operator,
                        "value": value,
                    }
                ],
            },
        },
        action={"outcome": "candidate"},
    )


def _movie_and_version(path: str) -> tuple[Movie, MovieVersion]:
    movie = Movie(title="Test Movie", year=2024, tmdb_id=123, size=1024, view_count=0)
    movie.id = 1
    version = MovieVersion(
        movie_id=1,
        service=Service.PLEX,
        service_item_id="item-1",
        service_media_id="media-1",
        library_id="lib-1",
        library_name="Movies",
        path=path,
        file_name=Path(path).name,
        size=1024,
        container="mkv",
    )
    version.id = 10
    movie.versions = [version]
    return movie, version


def _series_with_episodes(
    paths: list[str | None],
) -> tuple[Series, Season, list[Episode]]:
    episodes = []
    for idx, ep_path in enumerate(paths):
        ep = Episode(
            season_id=10,
            episode_number=idx + 1,
            path=ep_path,
            size=512,
            view_count=0,
        )
        ep.id = 100 + idx
        episodes.append(ep)
    season = Season(
        series_id=1,
        season_number=1,
        path=str(Path(paths[0]).parent) if paths and paths[0] else None,
        size=sum(ep.size for ep in episodes),
        view_count=0,
        episode_count=len(episodes),
    )
    season.id = 10
    season.episodes = episodes
    ref = SeriesServiceRef(
        series_id=1,
        service=Service.PLEX,
        service_id="series-1",
        library_id="lib-tv",
        library_name="TV",
        path=str(Path(paths[0]).parent.parent) if paths and paths[0] else None,
    )
    series = Series(
        title="Test Show",
        year=2024,
        tmdb_id=456,
        status="ended",
        size=season.size,
        view_count=0,
    )
    series.id = 1
    series.seasons = [season]
    series.service_refs = [ref]
    return series, season, episodes


def test_resolver_single_and_hardlinked_files(tmp_path: Path) -> None:
    media_file = tmp_path / "movie.mkv"
    media_file.write_bytes(b"data")

    resolver = HardlinkResolver()
    assert resolver.resolve(str(media_file)) == 1

    # Add a hardlink and verify the previous resolver kept its cached value
    os.link(media_file, tmp_path / "seed.mkv")
    assert resolver.resolve(str(media_file)) == 1

    fresh = HardlinkResolver()
    assert fresh.resolve(str(media_file)) == 2


def test_resolver_path_mapping_and_fail_closed_cases(tmp_path: Path) -> None:
    local_dir = tmp_path / "local"
    local_dir.mkdir()
    media_file = local_dir / "movie.mkv"
    media_file.write_bytes(b"data")
    os.link(media_file, tmp_path / "seed.mkv")

    resolver = HardlinkResolver(
        path_mappings=[
            {
                "source_prefix": "/remote/movies",
                "local_prefix": str(local_dir),
                "service_type": "plex",
            }
        ]
    )
    assert resolver.resolve("/remote/movies/movie.mkv", media_service_type="plex") == 2
    assert (
        resolver.resolve("/remote/movies/missing.mkv", media_service_type="plex")
        is None
    )
    assert resolver.resolve(str(local_dir)) is None

    fake_stat = os.stat_result((0o100644, 0, 1, 1, 0, 0, 4, 0, 0, 0))
    fresh = HardlinkResolver()
    with patch("os.stat", return_value=fake_stat):
        assert fresh.resolve(str(media_file)) is None


def test_evaluate_movie_version_and_fail_closed_without_resolver(
    tmp_path: Path,
) -> None:
    media_file = tmp_path / "movie.mkv"
    media_file.write_bytes(b"data")
    movie, version = _movie_and_version(str(media_file))

    cleanup_rule = _make_rule("less_than_or_equal", 1, TARGET_MOVIE_VERSION)
    protect_rule = _make_rule("greater_than_or_equal", 2, TARGET_MOVIE_VERSION)

    token = HardlinkResolver._ctx.set(None)
    try:
        assert (
            evaluate_advanced_rule(
                cleanup_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is False
        )
        assert (
            evaluate_advanced_rule(
                protect_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is False
        )
    finally:
        HardlinkResolver._ctx.reset(token)

    token = HardlinkResolver._ctx.set(HardlinkResolver())
    try:
        assert (
            evaluate_advanced_rule(
                cleanup_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is True
        )
        assert (
            evaluate_advanced_rule(
                protect_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is False
        )
    finally:
        HardlinkResolver._ctx.reset(token)

    os.link(media_file, tmp_path / "seed.mkv")
    token = HardlinkResolver._ctx.set(HardlinkResolver())
    try:
        assert (
            evaluate_advanced_rule(
                cleanup_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is False
        )
        assert (
            evaluate_advanced_rule(
                protect_rule,
                target_scope=TARGET_MOVIE_VERSION,
                movie=movie,
                version=version,
            )[0]
            is True
        )
    finally:
        HardlinkResolver._ctx.reset(token)


def test_evaluate_episode_season_and_series_aggregation(tmp_path: Path) -> None:
    show_dir = tmp_path / "Show" / "Season 1"
    show_dir.mkdir(parents=True)
    ep1 = show_dir / "ep1.mkv"
    ep2 = show_dir / "ep2.mkv"
    ep1.write_bytes(b"1")
    ep2.write_bytes(b"2")
    os.link(ep2, tmp_path / "ep2-seed.mkv")

    series, season, episodes = _series_with_episodes([str(ep1), str(ep2)])

    token = HardlinkResolver._ctx.set(HardlinkResolver())
    try:
        ep_protect = _make_rule("greater_than_or_equal", 2, TARGET_EPISODE)
        assert (
            evaluate_advanced_rule(
                ep_protect,
                target_scope=TARGET_EPISODE,
                series=series,
                season=season,
                episode=episodes[0],
            )[0]
            is False
        )
        assert (
            evaluate_advanced_rule(
                ep_protect,
                target_scope=TARGET_EPISODE,
                series=series,
                season=season,
                episode=episodes[1],
            )[0]
            is True
        )

        season_protect = _make_rule("greater_than_or_equal", 2, TARGET_SEASON)
        series_cleanup = _make_rule("less_than_or_equal", 1, TARGET_SERIES)
        assert (
            evaluate_advanced_rule(
                season_protect, target_scope=TARGET_SEASON, series=series, season=season
            )[0]
            is True
        )
        assert (
            evaluate_advanced_rule(
                series_cleanup, target_scope=TARGET_SERIES, series=series
            )[0]
            is False
        )
    finally:
        HardlinkResolver._ctx.reset(token)

    ep1.unlink()
    token = HardlinkResolver._ctx.set(HardlinkResolver())
    try:
        season_cleanup = _make_rule("less_than_or_equal", 1, TARGET_SEASON)
        assert (
            evaluate_advanced_rule(
                season_cleanup, target_scope=TARGET_SEASON, series=series, season=season
            )[0]
            is False
        )
    finally:
        HardlinkResolver._ctx.reset(token)


def test_validation_bounds() -> None:
    for scope in (TARGET_MOVIE_VERSION, TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE):
        valid = _make_rule("greater_than_or_equal", 2, scope).definition
        validate_rule_definition(valid, target_scope=scope)


def test_unavailable_count_does_not_match_not_exists(tmp_path: Path) -> None:
    movie, version = _movie_and_version(str(tmp_path / "unmounted.mkv"))
    rule = _make_rule("not_exists", 1, TARGET_MOVIE_VERSION)
    token = HardlinkResolver._ctx.set(HardlinkResolver())
    try:
        assert (
            evaluate_advanced_rule_state(
                rule, target_scope=TARGET_MOVIE_VERSION, movie=movie, version=version
            )
            is None
        )
        assert not evaluate_advanced_rule(
            rule, target_scope=TARGET_MOVIE_VERSION, movie=movie, version=version
        )[0]
    finally:
        HardlinkResolver._ctx.reset(token)


def test_cleanup_rechecks_count_after_review(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", sessions)

            media_file = tmp_path / "movie.mkv"
            media_file.write_bytes(b"data")
            movie, version = _movie_and_version(str(media_file))
            rule = _make_rule("equals", 1, TARGET_MOVIE_VERSION)
            rule.action = {"outcome": "candidate", "auto_delete_enabled": True}
            async with sessions() as db:
                db.add_all([movie, rule])
                await db.flush()
                candidate = ReclaimCandidate(
                    media_type=MediaType.MOVIE,
                    movie_id=movie.id,
                    movie_version_id=version.id,
                    matched_rule_ids=[rule.id],
                    matched_criteria={"media.hardlink_count": 1},
                    reason="Matched during the original scan",
                )
                db.add(candidate)
                await db.commit()

            result = await cleanup._revalidate_auto_delete_candidate_ids([candidate.id])
            assert result.candidate_ids == [candidate.id]

            os.link(media_file, tmp_path / "seed.mkv")
            result = await cleanup._revalidate_auto_delete_candidate_ids([candidate.id])
            assert result.candidate_ids == []
            assert result.revalidated_out == 1

            media_file.unlink()
            result = await cleanup._revalidate_auto_delete_candidate_ids([candidate.id])
            assert result.candidate_ids == []
            assert result.unavailable_ids == {candidate.id}
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_tv_protection_uses_alternate_files_and_survives_missing_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def run() -> None:
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            monkeypatch.setattr(cleanup, "async_db", sessions)
            show_dir = tmp_path / "Show" / "Season 1"
            show_dir.mkdir(parents=True)
            primary = show_dir / "primary.mkv"
            alternate = show_dir / "alternate.mkv"
            primary.write_bytes(b"primary")
            alternate.write_bytes(b"alternate")
            seed = tmp_path / "seed.mkv"
            os.link(alternate, seed)

            series, season, [episode] = _series_with_episodes([str(primary)])
            rules = [
                _make_rule("greater_than_or_equal", 2, scope)
                for scope in (TARGET_SERIES, TARGET_SEASON, TARGET_EPISODE)
            ]
            for rule in rules:
                rule.action = {"outcome": "protect"}
            async with sessions() as db:
                db.add_all([series, *rules])
                await db.flush()
                db.add(
                    EpisodeVersion(
                        episode_id=episode.id,
                        service=Service.PLEX,
                        service_item_id="episode",
                        service_media_id="alternate",
                        library_id="lib-tv",
                        library_name="TV",
                        path=str(alternate),
                    )
                )
                await db.commit()
                targets = {
                    TARGET_SERIES: {series.id},
                    TARGET_SEASON: {season.id},
                    TARGET_EPISODE: {episode.id},
                }
                preview = await cleanup.collect_rule_preview_matches_with_metadata(
                    db, rules, target_ids_by_scope=targets
                )
                assert len(preview.matches) == 3
                assert await cleanup._reconcile_rule_managed_protections(db, rules) == (
                    3,
                    0,
                    0,
                )

                alternate.unlink()
                await cleanup._activate_hardlink_resolver(db, rules, [])
                assert await cleanup._reconcile_rule_managed_protections(db, rules) == (
                    0,
                    0,
                    0,
                )

                alternate.write_bytes(b"new unlinked copy")
                await cleanup._activate_hardlink_resolver(db, rules, [])
                assert await cleanup._reconcile_rule_managed_protections(db, rules) == (
                    0,
                    0,
                    3,
                )
        finally:
            await engine.dispose()

    asyncio.run(run())
