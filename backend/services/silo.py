from __future__ import annotations

from asyncio import gather, sleep
from datetime import datetime
from pathlib import PurePosixPath
from urllib.parse import quote

from pydantic import BaseModel

from backend.core.utils.request import format_http_failure, service_session
from backend.enums import MediaType
from backend.models.live_playback import LiveSession, PlaybackSnapshot
from backend.models.services.health import HealthResult
from backend.services.episode_ordering import normalize_episode_order

# Silo returns the stored type, which can use the aliases its scanner accepts.
_LIBRARY_TYPES = {
    "movies": {"movies", "movie"},
    "series": {"series", "tv", "show", "tvshows"},
}


class _Library(BaseModel):
    id: str
    name: str
    type: str


class SiloClient:
    """Read catalog and playback data from Silo's native administrator API."""

    def __init__(self, api_key: str, base_url: str, timeout: int = 30) -> None:
        self.api_url = f"{base_url.rstrip('/')}/api/v2"
        self.timeout = timeout
        self.session = service_session()
        self._headers = {"Authorization": f"Bearer {api_key}"}

    async def close(self) -> None:
        await self.session.close()

    async def _get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        *,
        profile_id: str | None = None,
    ) -> dict[str, object]:
        headers = (
            {**self._headers, "X-Profile-Id": profile_id}
            if profile_id is not None
            else self._headers
        )
        for delay in (1, 2, 4, None):
            response = await self.session.get(
                f"{self.api_url}/{path}",
                headers=headers,
                params=params,
                timeout=self.timeout,
            )
            if response.status_code != 429 or delay is None:
                break
            retry_after = response.headers.get("Retry-After", "")
            wait = (
                int(retry_after)
                if retry_after.isascii() and retry_after.isdigit()
                else delay
            )
            if wait > self.timeout:
                break
            await sleep(max(wait, delay))
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise ValueError(f"Silo returned an invalid response for {path}")
        return payload

    async def _list(self, path: str, **filters: str) -> list[dict[str, object]]:
        rows: list[dict[str, object]] = []
        seen_cursors: set[str] = set()
        params = {"limit": "200", **filters}
        while True:
            payload = await self._get(path, params)
            items = payload.get("items")
            page = payload.get("page")
            if (
                not isinstance(items, list)
                or any(not isinstance(item, dict) for item in items)
                or not isinstance(page, dict)
                or not isinstance(page.get("has_more"), bool)
            ):
                raise ValueError(f"Silo returned an invalid page for {path}")
            rows.extend(items)
            if not page["has_more"]:
                return rows
            cursor = page.get("next_cursor")
            if not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise ValueError(f"Silo returned an invalid page cursor for {path}")
            seen_cursors.add(cursor)
            params = {**params, "cursor": cursor}

    async def get_catalog_capabilities(self) -> dict[str, object]:
        return await self._get("admin/catalog/capabilities")

    async def health(self) -> HealthResult:
        try:
            capabilities = await self.get_catalog_capabilities()
            if capabilities.get("item_file_paths") is not True:
                return HealthResult.failed(
                    "Silo must expose catalog file paths to this API key."
                )
            await self.get_libraries()
            await self._get("admin/sessions/capabilities")
            await self._get("admin/playback-history/capabilities")
            await self._get("admin/collections/capabilities")
            await self._get("scan/capabilities")
        except Exception as exc:
            message = format_http_failure(action="Silo connection check", exception=exc)
            return HealthResult.failed(message)
        return HealthResult.healthy()

    async def get_catalog(self, **filters: str) -> list[dict[str, object]]:
        return await self._list(
            "admin/catalog/items", include_file_paths="true", **filters
        )

    async def get_libraries(self) -> list[dict[str, object]]:
        items = (await self._get("user/libraries")).get("items")
        if not isinstance(items, list) or any(
            not isinstance(row, dict) for row in items
        ):
            raise ValueError("Silo returned an invalid library list")
        return items

    async def _libraries(self, kind: str) -> list[_Library]:
        accepted_types = _LIBRARY_TYPES[kind]
        libraries = [_Library.model_validate(row) for row in await self.get_libraries()]
        return [
            library
            for library in libraries
            if library.type.strip().lower() in accepted_types
        ]

    async def get_accounts(self) -> list[dict[str, object]]:
        return await self._list("admin/users")

    async def get_admin_users_capabilities(self) -> dict[str, object]:
        return await self._get("admin/users/capabilities")

    async def get_account_profiles(self, user_id: str) -> list[dict[str, object]]:
        items = (
            await self._get(f"admin/users/{quote(user_id, safe='')}/profiles")
        ).get("items")
        if not isinstance(items, list) or any(
            not isinstance(row, dict) for row in items
        ):
            raise ValueError("Silo returned an invalid account profile list")
        return items

    async def get_account_profile_catalog(
        self,
        user_id: str,
        profile_id: str,
        *,
        source: str,
    ) -> list[dict[str, object]]:
        return await self._list(
            f"admin/users/{quote(user_id, safe='')}/profiles/{quote(profile_id, safe='')}/catalog",
            source=source,
            type="video",
            skip_total="true",
        )

    @staticmethod
    def _parse_tmdb_id(value: object) -> int | None:
        if isinstance(value, bool):
            return None
        if isinstance(value, int):
            return value if value > 0 else None
        if isinstance(value, str):
            cleaned = value.strip()
            if cleaned.isascii() and cleaned.isdigit():
                parsed = int(cleaned)
                return parsed if parsed > 0 else None
        return None

    async def get_account_favorite_and_watchlist_tmdb_ids(
        self,
        user_id: str,
    ) -> tuple[dict[MediaType, set[int]], int]:
        """Fetch favorites and watchlist TMDb IDs across all profiles of a Silo account.

        Returns ``(ids_by_type, profile_count)`` so callers can distinguish an
        account with zero profiles from one whose catalog endpoints were queried.
        """
        profiles = await self.get_account_profiles(user_id)
        ids_by_type: dict[MediaType, set[int]] = {
            MediaType.MOVIE: set(),
            MediaType.SERIES: set(),
        }
        profile_count = 0
        for profile in profiles:
            raw_id = profile.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            profile_id = raw_id.strip()
            profile_count += 1
            for source in ("favorites", "watchlist"):
                items = await self.get_account_profile_catalog(
                    user_id,
                    profile_id,
                    source=source,
                )
                for item in items:
                    media_type_raw = str(item.get("type") or "").strip().lower()
                    if media_type_raw == "movie":
                        media_type = MediaType.MOVIE
                    elif media_type_raw in {"series", "show"}:
                        media_type = MediaType.SERIES
                    else:
                        continue
                    tmdb_id = self._parse_tmdb_id(item.get("tmdb_id"))
                    if tmdb_id is not None:
                        ids_by_type[media_type].add(tmdb_id)
        return ids_by_type, profile_count

    async def get_playback_history(
        self, *, since: datetime | None = None
    ) -> list[dict[str, object]]:
        filters = {"ended_after": since.isoformat()} if since is not None else {}
        return await self._list("admin/playback-history", **filters)

    async def get_file_ranges(
        self, item_ids: set[str]
    ) -> dict[str, tuple[int, int] | None]:
        """Resolve the covered episode numbers by each file's native ID."""
        if not item_ids:
            return {}
        profiles = (await self._get("profiles")).get("items")
        if not isinstance(profiles, list):
            raise ValueError("Silo returned an invalid profile list")
        profile = next(
            (
                row
                for row in profiles
                if isinstance(row, dict) and row.get("is_primary") is True
            ),
            profiles[0] if len(profiles) == 1 else None,
        )
        if not isinstance(profile, dict) or not isinstance(profile.get("id"), str):
            raise ValueError(
                "The Silo administrator needs a primary profile to read file versions"
            )
        ranges: dict[str, tuple[int, int] | None] = {}
        ids = sorted(item_ids)
        for index in range(0, len(ids), 8):
            results = await gather(
                *(
                    self._get(
                        f"catalog/items/{quote(item_id, safe='')}/versions",
                        profile_id=profile["id"],
                    )
                    for item_id in ids[index : index + 8]
                )
            )
            for result in results:
                rows = result.get("items")
                if not isinstance(rows, list):
                    raise ValueError("Silo returned an invalid version list")
                for row in rows:
                    if not isinstance(row, dict) or not isinstance(
                        row.get("file_id"), str
                    ):
                        raise ValueError("Silo returned a version without a file ID")
                    start = row.get("multi_episode_start")
                    end = row.get("multi_episode_end")
                    if start is None and end is None:
                        ranges.setdefault(row["file_id"], None)
                        continue
                    if (
                        type(start) is not int
                        or type(end) is not int
                        or start < 0
                        or not 0 <= end - start < 1000
                    ):
                        raise ValueError("Silo returned an invalid multi-episode range")
                    ranges[row["file_id"]] = (start, end)
        return ranges

    async def get_series_episode_order(
        self, item_id: str, *, library_orders: dict[str, str | None] | None = None
    ) -> str | None:
        path = f"admin/items/{quote(item_id, safe='')}/episode-order"
        payload = await self._get(path, {"orders": "false"})
        choice = payload.get("choice")
        if not isinstance(choice, dict) or choice.get("layout") not in {
            "seasons",
            "absolute",
        }:
            return None
        provider = choice.get("provider") or payload.get("library_provider")
        if provider not in {"tvdb", "tmdb"}:
            return None
        order_id = choice.get("order_id")
        if not order_id:
            return "absolute" if choice["layout"] == "absolute" else "aired"
        if choice["layout"] != "seasons":
            return None
        providers = (await self._get(path, {"orders": "true"})).get("providers")
        if not isinstance(providers, list):
            return None
        for row in providers:
            if (
                not isinstance(row, dict)
                or row.get("provider") != provider
                or row.get("failed")
            ):
                continue
            orders = row.get("orders")
            if isinstance(orders, list):
                for order in orders:
                    if isinstance(order, dict) and order.get("id") == order_id:
                        return normalize_episode_order(order.get("kind"))
        return None

    async def get_live_sessions(self) -> PlaybackSnapshot:
        active: list[tuple[str, str | None]] = []
        for row in await self._list("admin/sessions"):
            raw_item_id = row.get("media_item_id")
            raw_file_id = row.get("media_file_id")
            item_id = (
                raw_item_id if isinstance(raw_item_id, str) and raw_item_id else None
            )
            file_id = (
                raw_file_id if isinstance(raw_file_id, str) and raw_file_id else None
            )
            if row.get("media_type") in {"audiobook", "ebook", "podcast"}:
                continue
            if item_id is None:
                return PlaybackSnapshot(
                    available=False,
                    unavailable_reason="Silo reported playback without a catalog ID",
                )
            active.append((item_id, file_id))

        ids = sorted({item_id for item_id, _ in active})
        results = await gather(
            *(self.get_catalog(content_ids=item_id) for item_id in ids)
        )
        catalog = {
            row["content_id"]: row
            for result in results
            for row in result
            if isinstance(row.get("content_id"), str)
        }
        sessions: list[LiveSession] = []
        for item_id, file_id in active:
            item = catalog.get(item_id, {})
            versions = item.get("versions")
            paths = {
                path
                for version in (versions if isinstance(versions, list) else [])
                if isinstance(version, dict)
                and (file_id is None or version.get("file_id") == file_id)
                and isinstance(path := version.get("file_path"), str)
                and path
            }
            if not paths:
                return PlaybackSnapshot(
                    available=False,
                    unavailable_reason="Silo did not expose the active file in its catalog",
                )
            series_id = item.get("series_id")
            sessions.append(
                LiveSession(
                    item_id=item_id,
                    media_id=file_id,
                    paths=tuple(sorted(paths)),
                    parent_ids=(series_id,)
                    if isinstance(series_id, str) and series_id
                    else (),
                )
            )
        return PlaybackSnapshot(sessions=tuple(sessions))

    async def scan_item_path(self, path: str, *, warn_unmatched: bool = True) -> None:
        """Ask Silo to recheck the parent of a file that Reclaimerr removed."""
        folder = PurePosixPath(path.replace("\\", "/")).parent
        if not folder.is_absolute() or folder == PurePosixPath("/"):
            raise ValueError("A Silo library path is required for a targeted rescan")
        response = await self.session.post(
            f"{self.api_url}/scan",
            headers=self._headers,
            json={"path": folder.as_posix()},
            timeout=self.timeout,
        )
        if response.status_code == 404 and not warn_unmatched:
            return
        response.raise_for_status()

    async def delete_item(self, item_id: str) -> None:
        raise ValueError(
            "Silo has no source media deletion API. Use an Arr-managed delete."
        )

    async def delete_movie_version(self, item_id: str, media_id: str) -> None:
        raise ValueError("Silo has no API for deleting an individual source file.")
