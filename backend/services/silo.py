from __future__ import annotations

from asyncio import gather
from pathlib import PurePosixPath

from backend.core.utils.request import format_http_failure, service_session
from backend.models.live_playback import LiveSession, PlaybackSnapshot
from backend.models.services.health import HealthResult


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
        self, path: str, params: dict[str, str] | None = None
    ) -> dict[str, object]:
        response = await self.session.get(
            f"{self.api_url}/{path}",
            headers=self._headers,
            params=params,
            timeout=self.timeout,
        )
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

    async def get_playback_history(self) -> list[dict[str, object]]:
        return await self._list("admin/playback-history")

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

    async def scan_item_path(self, path: str) -> None:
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
        response.raise_for_status()
