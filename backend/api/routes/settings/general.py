from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import PurePosixPath, PureWindowsPath
from typing import Annotated, Any, Literal, cast

from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from sqlalchemy import and_, func, or_, select, tuple_
from sqlalchemy.ext.asyncio.session import AsyncSession

from backend.core.auth import require_admin
from backend.core.logger import LOG
from backend.core.service_manager import service_manager
from backend.core.utils.filesystem import normalize_fpath
from backend.core.utils.image_handling import (
    COLLECTION_POSTER_BOUND,
    COLLECTION_THUMB_BOUND,
    delete_collection_poster,
    save_collection_poster_from_bytes,
)
from backend.database import get_db
from backend.database.models import (
    GeneralSettings,
    MediaFavorite,
    MediaWatchUser,
    Movie,
    MovieVersion,
    Series,
    SeriesServiceRef,
    ServiceConfig,
    User,
    WatchUserAlias,
)
from backend.enums import MediaType, Service
from backend.models.settings import (
    FavoritesMediaEntryResponse,
    FavoritesUserLookupResponse,
    GeneralSettingsResponse,
    PaginatedFavoritesMediaResponse,
    WatchUserLookupResponse,
)
from backend.services.media_favorites_cache import media_favorites_snapshot_cache
from backend.services.media_watch_snapshot_cache import media_watch_snapshot_cache
from backend.services.watch_identity import (
    merge_directory_accounts,
    pick_person_label,
)
from backend.tasks.cleanup import (
    LEAVING_SOON_MEDIA_SERVICES,
    normalize_leaving_soon_last_success_titles,
    push_leaving_soon_posters,
    push_leaving_soon_thumbs,
    request_leaving_soon_sync,
    serialize_leaving_soon_last_success_titles,
)
from backend.utils.helpers import (
    normalize_leaving_soon_movie_title,
    normalize_leaving_soon_series_title,
)

router = APIRouter(tags=["settings", "general"])


async def _cleanup_leaving_soon_collections_on_disable(
    db: AsyncSession,
    settings: GeneralSettings,
) -> None:
    normalized_titles = await normalize_leaving_soon_last_success_titles(
        db, settings.leaving_soon_last_success_titles
    )
    if not normalized_titles:
        return

    updated_titles = dict(normalized_titles)
    titles_changed = False
    configs = (
        (
            await db.execute(
                select(ServiceConfig).where(
                    ServiceConfig.service_type.in_(LEAVING_SOON_MEDIA_SERVICES),
                    ServiceConfig.enabled.is_(True),
                )
            )
        )
        .scalars()
        .all()
    )
    configs_by_id = {config.id: config for config in configs}

    for config_id, previous_titles in list(updated_titles.items()):
        if (config := configs_by_id.get(config_id)) is None:
            continue
        if (
            service_client := service_manager.get_media_server(
                config.service_type, config.id
            )
        ) is None:
            continue

        delete_method = getattr(service_client, "delete_leaving_soon_collections", None)
        if not callable(delete_method):
            LOG.warning(
                "Leaving Soon cleanup method missing for "
                f"{config.service_type.value} (config {config_id}); cannot remove "
                f"titles {previous_titles.movies!r} / {previous_titles.series!r} "
                "on disable"
            )
            continue
        delete_func = cast(Callable[..., Awaitable[Any]], delete_method)
        try:
            await delete_func(
                movie_title=previous_titles.movies,
                series_title=previous_titles.series,
            )
        except Exception as e:
            LOG.warning(
                "Failed cleaning Leaving Soon collections for "
                f"{config.service_type.value} (config {config_id}) on disable "
                f"(titles {previous_titles.movies!r} / "
                f"{previous_titles.series!r}): {e}"
            )
            continue

        del updated_titles[config_id]
        titles_changed = True

    if not titles_changed:
        return
    settings.leaving_soon_last_success_titles = (
        serialize_leaving_soon_last_success_titles(updated_titles)
    )


@router.get("/general")
async def get_general_settings(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GeneralSettingsResponse:
    """
    Get general settings.

    `updated_by` will be null if settings have never been updated since creation.
    """
    result = await db.execute(select(GeneralSettings))
    settings = result.scalars().first()
    # create default settings if not exist
    if not settings:
        settings = GeneralSettings()
        db.add(settings)
        await db.commit()
        await db.refresh(settings)
    return GeneralSettingsResponse.model_validate(settings)


@router.put("/general")
async def update_general_settings(
    request: GeneralSettingsResponse,
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> GeneralSettingsResponse:
    """Update general settings."""
    result = await db.execute(select(GeneralSettings))
    settings = result.scalars().first()

    # should always exist since we create default on get, but just in case
    if not settings:
        raise HTTPException(status_code=404, detail="General settings not found")

    current_leaving_soon_movie_title = normalize_leaving_soon_movie_title(
        request.leaving_soon_movie_collection_title
    )
    current_leaving_soon_series_title = normalize_leaving_soon_series_title(
        request.leaving_soon_series_collection_title
    )
    was_leaving_soon_enabled = bool(settings.leaving_soon_enabled)
    previous_membership = settings.leaving_soon_collection_membership

    # update fields
    settings.worker_poll_min_seconds = request.worker_poll_min_seconds
    settings.worker_poll_max_seconds = request.worker_poll_max_seconds
    settings.path_mappings = [m.model_dump() for m in request.path_mappings]
    settings.move_destination_movies = request.move_destination_movies or None
    settings.move_destination_series = request.move_destination_series or None
    settings.active_playback_protection_enabled = (
        request.active_playback_protection_enabled
    )
    settings.playback_unavailable_protection_enabled = (
        request.playback_unavailable_protection_enabled
    )
    if not request.active_playback_protection_enabled:
        from sqlalchemy import update

        from backend.database.models import ReclaimCandidate

        await db.execute(update(ReclaimCandidate).values(playback_deferral=None))
    settings.media_server_fallback_enabled = request.media_server_fallback_enabled
    settings.default_arr_delete_behavior = request.default_arr_delete_behavior
    settings.add_arr_import_exclusions_on_delete = (
        request.add_arr_import_exclusions_on_delete
    )
    settings.auto_delete_movie_delay_days = request.auto_delete_movie_delay_days
    settings.auto_delete_series_delay_days = request.auto_delete_series_delay_days
    settings.delete_request_grace_period_days = request.delete_request_grace_period_days
    settings.application_url = request.application_url
    settings.playback_movie_min_seconds = request.playback_movie_min_seconds
    settings.playback_episode_min_seconds = request.playback_episode_min_seconds
    settings.database_backup_retention = request.database_backup_retention
    settings.requester_warning_days = request.requester_warning_days
    settings.favorites_ignore_enabled = request.favorites_ignore_enabled
    settings.favorites_protect_all_users = request.favorites_protect_all_users
    settings.favorites_usernames = request.favorites_usernames
    settings.requester_watch_user_mappings = [
        mapping.model_dump(mode="json")
        for mapping in request.requester_watch_user_mappings
    ]
    settings.requester_watch_ignore_request_date = (
        request.requester_watch_ignore_request_date
    )
    settings.default_allowed_pages = [
        page.value for page in request.default_allowed_pages
    ]
    settings.leaving_soon_enabled = request.leaving_soon_enabled
    settings.leaving_soon_movie_collection_title = current_leaving_soon_movie_title
    settings.leaving_soon_series_collection_title = current_leaving_soon_series_title
    if "leaving_soon_collection_membership" in request.model_fields_set:
        settings.leaving_soon_collection_membership = (
            request.leaving_soon_collection_membership.value
        )
    settings.leaving_soon_collection_sort = request.leaving_soon_collection_sort.value
    settings.leaving_soon_visible_on_recommended = (
        request.leaving_soon_visible_on_recommended
    )
    settings.leaving_soon_visible_on_home = request.leaving_soon_visible_on_home
    settings.leaving_soon_emby_home_enabled = request.leaving_soon_emby_home_enabled
    # leaving_soon_*_poster_path and leaving_soon_*_thumb_path are deliberately
    # not copied from the request: the upload and delete endpoints own those
    # columns. A client that loaded this settings body before an upload would
    # otherwise save its way over an image it never knew about.
    if was_leaving_soon_enabled and not settings.leaving_soon_enabled:
        await _cleanup_leaving_soon_collections_on_disable(db, settings)

    # update metadata
    settings.updated_at = datetime.now(UTC)
    settings.updated_by_user_id = admin.id

    db.add(settings)
    await db.commit()
    await db.refresh(settings)
    if settings.leaving_soon_enabled and (
        previous_membership != settings.leaving_soon_collection_membership
        or not was_leaving_soon_enabled
    ):
        request_leaving_soon_sync()
    return GeneralSettingsResponse.model_validate(settings)


_POSTER_COLUMNS: dict[str, str] = {
    "movies": "leaving_soon_movie_poster_path",
    "series": "leaving_soon_series_poster_path",
}
# thumbs are Jellyfin and Emby only; a Plex collection's thumb is its poster
_THUMB_COLUMNS: dict[str, str] = {
    "movies": "leaving_soon_movie_thumb_path",
    "series": "leaving_soon_series_thumb_path",
}
# JPEG, PNG, and WebP only - an animated poster is not a thing on any of the
# three servers, and everything is re-encoded to JPEG anyway.
_POSTER_CONTENT_TYPES = {"image/jpeg", "image/png", "image/webp"}
_POSTER_MAX_SIZE = 5 * 1024 * 1024


async def _get_general_settings_row(db: AsyncSession) -> GeneralSettings:
    settings = (await db.execute(select(GeneralSettings))).scalars().first()
    if not settings:
        raise HTTPException(status_code=404, detail="General settings not found")
    return settings


async def _upload_leaving_soon_image(
    *,
    kind: str,
    label: str,
    column: str,
    bound: tuple[int, int],
    upload: UploadFile,
    admin: User,
    db: AsyncSession,
    push: Callable[[AsyncSession], Awaitable[None]],
) -> dict[str, str | None]:
    if not upload.content_type or upload.content_type not in _POSTER_CONTENT_TYPES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="File must be a JPEG, PNG, or WebP image",
        )

    contents = await upload.read()
    if len(contents) > _POSTER_MAX_SIZE:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Image file must be smaller than 5 MB",
        )

    settings = await _get_general_settings_row(db)
    old_filename = getattr(settings, column)

    # run CPU-bound image processing in thread pool to avoid blocking event loop
    try:
        filename = await asyncio.to_thread(
            save_collection_poster_from_bytes,
            contents,
            old_filename,
            bound,
        )
    except Exception as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Could not read that image: {e}",
        ) from e

    setattr(settings, column, filename)
    settings.updated_at = datetime.now(UTC)
    settings.updated_by_user_id = admin.id
    db.add(settings)
    await db.commit()

    LOG.info(f"User {admin.username} uploaded the {kind} Leaving Soon {label}")

    # push it now so the collection does not wear stale artwork until the next
    # scan; failures are logged per server rather than failing a saved upload
    await push(db)

    return {"message": f"{label.capitalize()} uploaded successfully", "path": filename}


async def _delete_leaving_soon_image(
    *,
    kind: str,
    label: str,
    column: str,
    admin: User,
    db: AsyncSession,
) -> dict[str, str | None]:
    settings = await _get_general_settings_row(db)
    if (old_filename := getattr(settings, column)) is None:
        return {"message": f"No {label} to remove", "path": None}

    try:
        delete_collection_poster(old_filename)
    except Exception:
        # the file is already unreachable or unremovable; dropping the reference
        # is still the right outcome, so do not strand the setting on it
        LOG.warning(f"Could not remove the {kind} Leaving Soon {label} from disk")

    setattr(settings, column, None)
    settings.updated_at = datetime.now(UTC)
    settings.updated_by_user_id = admin.id
    db.add(settings)
    await db.commit()

    LOG.info(f"User {admin.username} removed the {kind} Leaving Soon {label}")

    return {"message": f"{label.capitalize()} removed successfully", "path": None}


@router.post("/general/leaving-soon-poster/{kind}")
async def upload_leaving_soon_poster(
    kind: Literal["movies", "series"],
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    poster: UploadFile = File(...),
) -> dict[str, str | None]:
    """Upload the custom poster for one managed Leaving Soon collection."""
    return await _upload_leaving_soon_image(
        kind=kind,
        label="poster",
        column=_POSTER_COLUMNS[kind],
        bound=COLLECTION_POSTER_BOUND,
        upload=poster,
        admin=admin,
        db=db,
        push=push_leaving_soon_posters,
    )


@router.delete("/general/leaving-soon-poster/{kind}")
async def delete_leaving_soon_poster(
    kind: Literal["movies", "series"],
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str | None]:
    """Clear the custom poster for one managed Leaving Soon collection.

    The image on the media server is left as it is. On Plex it disappears on the
    next sync, which rebuilds the collection from scratch; on Jellyfin and Emby
    the last poster Reclaimerr pushed stays until it is changed there.
    """
    return await _delete_leaving_soon_image(
        kind=kind,
        label="poster",
        column=_POSTER_COLUMNS[kind],
        admin=admin,
        db=db,
    )


@router.post("/general/leaving-soon-thumb/{kind}")
async def upload_leaving_soon_thumb(
    kind: Literal["movies", "series"],
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    thumb: UploadFile = File(...),
) -> dict[str, str | None]:
    """Upload the custom landscape thumb for one managed Leaving Soon collection.

    Pushed to Jellyfin and Emby only; a Plex collection has no separate thumb.
    """
    return await _upload_leaving_soon_image(
        kind=kind,
        label="thumb",
        column=_THUMB_COLUMNS[kind],
        bound=COLLECTION_THUMB_BOUND,
        upload=thumb,
        admin=admin,
        db=db,
        push=push_leaving_soon_thumbs,
    )


@router.delete("/general/leaving-soon-thumb/{kind}")
async def delete_leaving_soon_thumb(
    kind: Literal["movies", "series"],
    admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict[str, str | None]:
    """Clear the custom thumb for one managed Leaving Soon collection.

    The last thumb Reclaimerr pushed stays on Jellyfin and Emby until it is
    changed there.
    """
    return await _delete_leaving_soon_image(
        kind=kind,
        label="thumb",
        column=_THUMB_COLUMNS[kind],
        admin=admin,
        db=db,
    )


@router.get(
    "/general/favorites-users", response_model=list[FavoritesUserLookupResponse]
)
async def get_favorites_users(
    _admin: Annotated[User, Depends(require_admin)],
    refresh: Annotated[bool, Query()] = False,
) -> list[FavoritesUserLookupResponse]:
    """Get users for media favorites settings."""
    users = await media_favorites_snapshot_cache.get_favorites_user_lookup(
        force_refresh=refresh
    )
    return [FavoritesUserLookupResponse.model_validate(item) for item in users]


@router.get("/general/watch-users", response_model=list[WatchUserLookupResponse])
async def get_watch_users(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    refresh: Annotated[bool, Query()] = False,
) -> list[WatchUserLookupResponse]:
    """Get every playback-user name a Seerr requester can be mapped to."""
    if refresh:
        ok, error = await media_watch_snapshot_cache.refresh_snapshot()
        if not ok:
            raise HTTPException(
                status_code=503,
                detail=error or "Failed to refresh watch snapshot",
            )

    # The alias registry knows every provider account, including Tautulli and
    # Tracearr users who never appear in the watch snapshot tables. Watch
    # snapshot keys are unioned in so accounts a provider no longer lists are
    # still selectable.
    alias_rows = (
        await db.execute(
            select(
                WatchUserAlias.observed_service,
                WatchUserAlias.source_service_config_id,
                WatchUserAlias.provider_user_id,
                WatchUserAlias.alias,
                WatchUserAlias.alias_normalized,
            ).distinct()
        )
    ).all()
    snapshot_rows = (
        await db.execute(
            select(
                MediaWatchUser.source_service,
                MediaWatchUser.watch_user_key,
                MediaWatchUser.watch_user_key_normalized,
            )
            .distinct()
            .order_by(
                func.lower(MediaWatchUser.watch_user_key_normalized).asc(),
                func.lower(MediaWatchUser.watch_user_key).asc(),
                MediaWatchUser.source_service.asc(),
            )
        )
    ).all()

    # One row per person, not per recorded string: a single Plex account can be
    # registered under a title, a username, an email, a numeric account id and a
    # Tracearr identity, and listing those separately makes the picker
    # unusable -- and invites mapping the same person twice.
    aliases_by_account: dict[Service, dict[tuple[int, str], set[str]]] = {}
    display_by_normalized: dict[str, str] = {}
    services_by_normalized: dict[str, set[Service]] = {}
    for (
        observed_service,
        config_id,
        provider_user_id,
        alias,
        alias_normalized,
    ) in alias_rows:
        normalized = str(alias_normalized or "").strip().lower()
        if not normalized:
            continue
        aliases_by_account.setdefault(observed_service, {}).setdefault(
            (int(config_id), str(provider_user_id)), set()
        ).add(normalized)
        display_by_normalized.setdefault(normalized, str(alias or "").strip())
        services_by_normalized.setdefault(normalized, set()).add(observed_service)

    for source_service, user_key, user_key_normalized in snapshot_rows:
        normalized = str(user_key_normalized or "").strip().lower()
        if not normalized:
            continue
        display_by_normalized.setdefault(normalized, str(user_key or "").strip())
        services_by_normalized.setdefault(normalized, set()).add(source_service)

    result: list[WatchUserLookupResponse] = []
    grouped: set[str] = set()
    for observed_service, accounts in aliases_by_account.items():
        provider_ids = {user_id.strip().lower() for _, user_id in accounts}
        for person in merge_directory_accounts(accounts):
            label = pick_person_label(person, provider_ids)
            services: set[Service] = {observed_service}
            for alias in person:
                services |= services_by_normalized.get(alias, set())
            grouped |= person
            result.append(
                WatchUserLookupResponse(
                    user_key=display_by_normalized.get(label) or label,
                    user_key_normalized=label,
                    source_services=sorted(services, key=lambda s: str(s.value)),
                    aliases=sorted(
                        display_by_normalized.get(alias) or alias
                        for alias in person
                        if alias != label
                    ),
                )
            )

    # Keys a provider no longer lists still need to be selectable.
    for normalized, display in display_by_normalized.items():
        if normalized in grouped:
            continue
        result.append(
            WatchUserLookupResponse(
                user_key=display or normalized,
                user_key_normalized=normalized,
                source_services=sorted(
                    services_by_normalized.get(normalized, set()),
                    key=lambda s: str(s.value),
                ),
            )
        )

    result.sort(key=lambda item: item.user_key.lower())
    return result


@router.get("/general/favorites-media", response_model=PaginatedFavoritesMediaResponse)
async def get_favorites_media(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
    page: Annotated[int, Query(ge=1)] = 1,
    per_page: Annotated[int, Query(ge=1, le=100)] = 25,
    search: Annotated[str | None, Query(max_length=200)] = None,
    media_type: Annotated[MediaType | None, Query()] = None,
    username: Annotated[str | None, Query(max_length=255)] = None,
    refresh: Annotated[bool, Query()] = False,
) -> PaginatedFavoritesMediaResponse:
    """Get paginated favorite media snapshot entries."""
    await media_favorites_snapshot_cache.ensure_fresh_snapshot(force=refresh)

    filters = []
    if media_type is not None:
        filters.append(MediaFavorite.media_type == media_type)

    username_filter = (username or "").strip().lower()
    if username_filter:
        filters.append(
            func.lower(MediaFavorite.username_normalized).contains(username_filter)
        )

    search_filter = (search or "").strip().lower()
    title_expr = func.coalesce(Movie.title, Series.title)
    if search_filter:
        filters.append(
            or_(
                func.lower(func.coalesce(Movie.title, "")).contains(search_filter),
                func.lower(func.coalesce(Series.title, "")).contains(search_filter),
            )
        )

    base_query = (
        select(
            MediaFavorite.media_type.label("media_type"),
            MediaFavorite.tmdb_id.label("tmdb_id"),
            Movie.title.label("movie_title"),
            Movie.year.label("movie_year"),
            Movie.poster_url.label("movie_poster_url"),
            Series.title.label("series_title"),
            Series.year.label("series_year"),
            Series.poster_url.label("series_poster_url"),
            func.count(func.distinct(MediaFavorite.username_normalized)).label(
                "favorite_user_count"
            ),
        )
        .outerjoin(
            Movie,
            and_(
                MediaFavorite.media_type == MediaType.MOVIE,
                MediaFavorite.tmdb_id == Movie.tmdb_id,
            ),
        )
        .outerjoin(
            Series,
            and_(
                MediaFavorite.media_type == MediaType.SERIES,
                MediaFavorite.tmdb_id == Series.tmdb_id,
            ),
        )
        .where(*filters)
        .group_by(
            MediaFavorite.media_type,
            MediaFavorite.tmdb_id,
            Movie.title,
            Movie.year,
            Movie.poster_url,
            Series.title,
            Series.year,
            Series.poster_url,
        )
    )

    total_result = await db.execute(
        select(func.count()).select_from(base_query.subquery())
    )
    total = int(total_result.scalar() or 0)

    offset = (page - 1) * per_page
    rows = (
        await db.execute(
            base_query.order_by(
                func.count(func.distinct(MediaFavorite.username_normalized)).desc(),
                func.lower(func.coalesce(title_expr, "")).asc(),
                MediaFavorite.tmdb_id.asc(),
            )
            .offset(offset)
            .limit(per_page)
        )
    ).all()

    key_pairs = [(row.media_type, row.tmdb_id) for row in rows]
    favorites_users_by_key: dict[tuple[MediaType, int], set[str]] = {}
    if key_pairs:
        username_rows = (
            await db.execute(
                select(
                    MediaFavorite.media_type,
                    MediaFavorite.tmdb_id,
                    MediaFavorite.username,
                ).where(
                    tuple_(MediaFavorite.media_type, MediaFavorite.tmdb_id).in_(
                        key_pairs
                    )
                )
            )
        ).all()

        for item_media_type, item_tmdb_id, item_username in username_rows:
            key = (item_media_type, int(item_tmdb_id))
            if key not in favorites_users_by_key:
                favorites_users_by_key[key] = set()
            if item_username:
                favorites_users_by_key[key].add(str(item_username).strip())

    items: list[FavoritesMediaEntryResponse] = []
    for row in rows:
        if row.media_type == MediaType.MOVIE:
            title = row.movie_title
            year = row.movie_year
            poster_url = row.movie_poster_url
        else:
            title = row.series_title
            year = row.series_year
            poster_url = row.series_poster_url

        is_missing_metadata = not bool(title)
        display_title = (
            str(title).strip() if title else f"Unknown Media (TMDB {int(row.tmdb_id)})"
        )
        key = (row.media_type, int(row.tmdb_id))
        favorite_users = sorted(
            favorites_users_by_key.get(key, set()),
            key=lambda value: value.lower(),
        )

        items.append(
            FavoritesMediaEntryResponse(
                media_type=row.media_type,
                tmdb_id=int(row.tmdb_id),
                title=display_title,
                year=year,
                poster_url=poster_url,
                favorite_user_count=int(row.favorite_user_count or 0),
                favorite_users=favorite_users,
                is_missing_metadata=is_missing_metadata,
            )
        )

    total_pages = (total + per_page - 1) // per_page if total else 0
    return PaginatedFavoritesMediaResponse(
        items=items,
        total=total,
        page=page,
        per_page=per_page,
        total_pages=total_pages,
    )


def _library_root(path: str) -> str | None:
    """Return the likely library-root prefix of a media file path.

    Movies/series are typically stored two levels deep inside a library:
      <library_root>/<Title (Year)>/<file.mkv>

    So we walk up two levels from the file.  Works for both POSIX and
    Windows-style paths; always normalizes the result to forward slashes.
    """
    # filter to prevent too short/empty results that aren't useful as suggestions
    NO_RETURN = {".", "/", ""}

    # detect path style and parse accordingly
    p_win = PureWindowsPath(path)
    p_pos = PurePosixPath(path)

    # prefer Windows if the path contains a drive letter or UNC prefix
    p: PureWindowsPath | PurePosixPath
    if p_win.drive:
        p = p_win
    elif path.startswith("/"):
        p = p_pos
    else:
        # try both, pick whichever has more parts
        p = p_win if len(p_win.parts) >= len(p_pos.parts) else p_pos

    parent = p.parent.parent  # strip filename + title folder
    result = normalize_fpath(parent)
    return result if result not in NO_RETURN else None


@router.get("/general/path-suggestions", response_model=list[str])
async def get_path_suggestions(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[str]:
    """Return a deduplicated list of likely library-root path prefixes
    derived from ingested MovieVersion and SeriesServiceRef paths.

    Designed to be cheap: fetches at most 100 distinct paths per table.
    """
    movie_result = await db.execute(
        select(MovieVersion.path)
        .where(MovieVersion.path.isnot(None))
        .distinct()
        .limit(100)
    )
    series_result = await db.execute(
        select(SeriesServiceRef.path)
        .where(SeriesServiceRef.path.isnot(None))
        .distinct()
        .limit(100)
    )

    raw_paths: list[str] = [r[0] for r in movie_result.all() if r[0]] + [
        r[0] for r in series_result.all() if r[0]
    ]

    suggestions: set[str] = set()
    for path in raw_paths:
        root = _library_root(path)
        if root:
            suggestions.add(root)

    return sorted(suggestions, key=lambda s: len(s))


@router.get("/general/path-mapping-scopes")
async def get_path_mapping_scopes(
    _admin: Annotated[User, Depends(require_admin)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> list[dict[str, Any]]:
    """Return service configs that path mappings can be scoped to."""
    result = await db.execute(
        select(
            ServiceConfig.id,
            ServiceConfig.service_type,
            ServiceConfig.name,
            ServiceConfig.enabled,
        ).order_by(ServiceConfig.service_type, ServiceConfig.name)
    )
    return [
        {
            "id": config_id,
            "service_type": service_type,
            "name": name,
            "enabled": enabled,
        }
        for config_id, service_type, name, enabled in result.all()
    ]
