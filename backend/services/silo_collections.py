from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256
from urllib.parse import quote

from backend.enums import LeavingSoonCollectionSort
from backend.utils.helpers import LeavingSoonVisibility, order_leaving_soon_item_ids

from .silo import SiloClient

_COLLECTIONS = "admin/collections"
_DESCRIPTION = "Managed by Reclaimerr."
_MEMBERSHIP_PATCH_LIMIT = 1000


class SiloCollectionClient(SiloClient):
    """Manage native Silo collections identified by their Reclaimerr slug."""

    async def _managed_collection(
        self, kind: str, title: str
    ) -> tuple[str, str | None]:
        digest = sha256(title.encode()).hexdigest()[:20]
        slug = f"reclaimerr-leaving-soon-{kind}-{digest}"
        rows = (await self._get(_COLLECTIONS)).get("items")
        if not isinstance(rows, list):
            raise ValueError("Silo returned an invalid collection list")
        matching = [
            row for row in rows if isinstance(row, dict) and row.get("slug") == slug
        ]
        if not matching:
            return slug, None
        if len(matching) != 1 or matching[0].get("description") != _DESCRIPTION:
            raise ValueError(
                "Silo collection slug is already used by another collection"
            )
        row_id = matching[0].get("id")
        if not isinstance(row_id, str) or not row_id:
            raise ValueError("Silo returned an invalid collection ID")
        return slug, f"{_COLLECTIONS}/{quote(row_id, safe='')}"

    async def _collection_etag(self, path: str, *, require_owned: bool = False) -> str:
        response = await self.session.get(
            f"{self.api_url}/{path}", headers=self._headers, timeout=self.timeout
        )
        response.raise_for_status()
        if require_owned and response.json().get("description") != _DESCRIPTION:
            raise ValueError("Silo collection ownership changed")
        etag = response.headers.get("ETag")
        if not etag or not etag.startswith('"') or not etag.endswith('"'):
            raise ValueError("Silo did not return a strong collection validator")
        return etag

    async def _remove_managed_collection(self, path: str) -> None:
        response = await self.session.delete(
            f"{self.api_url}/{path}",
            headers={
                **self._headers,
                "If-Match": await self._collection_etag(path, require_owned=True),
            },
            timeout=self.timeout,
        )
        response.raise_for_status()

    async def _upload_collection_art(
        self, path: str, image_type: str, image: bytes | None
    ) -> None:
        if image is None:
            return
        response = await self.session.put(
            f"{self.api_url}/{path}/{image_type}",
            headers=self._headers,
            files={"image": ("artwork", image)},
            timeout=self.timeout,
        )
        response.raise_for_status()

    async def _sync_collection(
        self,
        *,
        kind: str,
        title: str | None,
        item_ids: list[str],
        poster: bytes | None,
        backdrop: bytes | None,
        featured: bool,
    ) -> None:
        if not title:
            return
        slug, path = await self._managed_collection(kind, title)
        if not item_ids:
            if path:
                await self._remove_managed_collection(path)
            return
        library_kind = "series" if kind == "tvshows" else kind
        library_ids = sorted(
            {library.id for library in await self._libraries(library_kind)}
        )
        if not library_ids:
            raise ValueError(
                f"Silo key cannot see any {kind} libraries for Leaving Soon"
            )
        definition = {"library_ids": library_ids, "featured": featured}
        if path is None:
            response = await self.session.post(
                f"{self.api_url}/{_COLLECTIONS}",
                headers=self._headers,
                json={
                    **definition,
                    "title": title,
                    "slug": slug,
                    "description": _DESCRIPTION,
                    "collection_type": "manual",
                    "visibility": "visible",
                },
                timeout=self.timeout,
            )
            response.raise_for_status()
            row_id = response.json().get("id")
            if not isinstance(row_id, str) or not row_id:
                raise ValueError("Silo returned no ID for the created collection")
            path = f"{_COLLECTIONS}/{quote(row_id, safe='')}"
        else:
            response = await self.session.patch(
                f"{self.api_url}/{path}",
                headers={
                    **self._headers,
                    "If-Match": await self._collection_etag(path, require_owned=True),
                },
                json=definition,
                timeout=self.timeout,
            )
            response.raise_for_status()

        order_etag = await self._collection_etag(f"{path}/items/order")
        response = await self.session.put(
            f"{self.api_url}/{path}/items",
            headers={**self._headers, "If-Match": order_etag},
            json={"items": [{"content_id": item_id} for item_id in item_ids]},
            timeout=self.timeout,
        )
        response.raise_for_status()
        await self._upload_collection_art(path, "poster", poster)
        await self._upload_collection_art(path, "backdrop", backdrop)

    async def sync_leaving_soon_collections(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = LeavingSoonCollectionSort.DEFAULT,
        item_deadlines: Mapping[str, datetime] | None = None,
        movie_poster: bytes | None = None,
        series_poster: bytes | None = None,
        movie_thumb: bytes | None = None,
        series_thumb: bytes | None = None,
        collection_visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        for kind, title, ids, poster, backdrop in (
            ("movies", movie_title, movie_item_ids, movie_poster, movie_thumb),
            ("tvshows", series_title, series_item_ids, series_poster, series_thumb),
        ):
            await self._sync_collection(
                kind=kind,
                title=title,
                item_ids=order_leaving_soon_item_ids(
                    ids, collection_sort=collection_sort, item_deadlines=item_deadlines
                ),
                poster=poster,
                backdrop=backdrop,
                featured=collection_visibility.home
                or collection_visibility.recommended,
            )

    async def delete_leaving_soon_collections(
        self, *, movie_title: str | None, series_title: str | None
    ) -> None:
        for kind, title in (("movies", movie_title), ("tvshows", series_title)):
            if title and (path := (await self._managed_collection(kind, title))[1]):
                await self._remove_managed_collection(path)

    async def prune_leaving_soon_items(
        self,
        *,
        movie_title: str | None,
        series_title: str | None,
        movie_item_ids: set[str],
        series_item_ids: set[str],
        collection_sort: LeavingSoonCollectionSort = LeavingSoonCollectionSort.DEFAULT,
        movie_poster: bytes | None = None,
        series_poster: bytes | None = None,
        collection_visibility: LeavingSoonVisibility = LeavingSoonVisibility(),
    ) -> None:
        """Remove content IDs in place, preserving artwork and remaining order."""
        for kind, title, ids in (
            ("movies", movie_title, movie_item_ids),
            ("tvshows", series_title, series_item_ids),
        ):
            if not title or not ids:
                continue
            _, path = await self._managed_collection(kind, title)
            if path is None:
                continue
            ordered_ids = sorted(ids)
            for start in range(0, len(ordered_ids), _MEMBERSHIP_PATCH_LIMIT):
                batch = ordered_ids[start : start + _MEMBERSHIP_PATCH_LIMIT]
                response = await self.session.patch(
                    f"{self.api_url}/{path}/items",
                    headers=self._headers,
                    json={"remove": [{"content_id": item_id} for item_id in batch]},
                    timeout=self.timeout,
                )
                response.raise_for_status()

    async def apply_leaving_soon_collection_posters(
        self,
        *,
        movie_title: str,
        series_title: str,
        movie_poster: bytes | None,
        series_poster: bytes | None,
    ) -> None:
        for kind, title, image in (
            ("movies", movie_title, movie_poster),
            ("tvshows", series_title, series_poster),
        ):
            if image and (path := (await self._managed_collection(kind, title))[1]):
                await self._upload_collection_art(path, "poster", image)

    async def apply_leaving_soon_collection_thumbs(
        self,
        *,
        movie_title: str,
        series_title: str,
        movie_thumb: bytes | None,
        series_thumb: bytes | None,
    ) -> None:
        for kind, title, image in (
            ("movies", movie_title, movie_thumb),
            ("tvshows", series_title, series_thumb),
        ):
            if image and (path := (await self._managed_collection(kind, title))[1]):
                await self._upload_collection_art(path, "backdrop", image)
