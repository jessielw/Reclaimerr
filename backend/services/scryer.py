from __future__ import annotations

from urllib.parse import urlsplit

import niquests
from pydantic import BaseModel, ConfigDict, Field

from backend.core.utils.request import service_session
from backend.models.services.health import HealthResult

_CONNECTION_QUERY = """
query ReclaimerrConnection {
  scryerVersion
  libraries { id name facet }
}
"""


class ScryerLibrary(BaseModel):
    model_config = ConfigDict(strict=True)

    id: str = Field(min_length=1)
    name: str
    facet: str = Field(min_length=1)


class ScryerConnection(BaseModel):
    model_config = ConfigDict(strict=True)

    version: str = Field(min_length=1, validation_alias="scryerVersion")
    libraries: list[ScryerLibrary]


class ScryerConnectionError(RuntimeError):
    pass


class ScryerClient:
    """Read-only access to the Scryer GraphQL API."""

    def __init__(self, base_url: str, api_key: str) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key

    async def inspect_connection(self) -> ScryerConnection:
        if not self._api_key:
            raise ScryerConnectionError("Enter a Scryer API key.")

        try:
            url = urlsplit(self.base_url)
            valid_url = (
                url.scheme in {"http", "https"}
                and bool(url.hostname)
                and url.username is None
                and url.query == ""
                and url.fragment == ""
            )
        except ValueError:
            valid_url = False
        if not valid_url:
            raise ScryerConnectionError(
                "Enter Scryer's HTTP or HTTPS base URL, including its proxy prefix."
            )

        try:
            async with service_session() as session:
                response = await session.post(
                    f"{self.base_url}/graphql",
                    json={"query": _CONNECTION_QUERY},
                    headers={"Authorization": f"Bearer {self._api_key}"},
                    allow_redirects=False,
                    timeout=15,
                )
        except niquests.exceptions.Timeout:
            raise ScryerConnectionError("The Scryer connection timed out.") from None
        except niquests.exceptions.RequestException:
            raise ScryerConnectionError(
                "Could not connect to Scryer. Check the base URL and network."
            ) from None

        if response.status_code in {401, 403}:
            raise ScryerConnectionError(
                "Scryer rejected the API key or its permissions."
            )
        if response.status_code != 200:
            raise ScryerConnectionError(
                f"Scryer returned HTTP {response.status_code}. Check the base URL and proxy prefix."
            )

        try:
            payload = response.json()
            if isinstance(payload, dict) and not payload.get("errors"):
                return ScryerConnection.model_validate(payload.get("data"))
        except ValueError:
            pass
        # A proxy login page or a partial GraphQL result does not verify access.
        raise ScryerConnectionError("Scryer did not return its version and libraries.")

    async def health(self) -> HealthResult:
        try:
            await self.inspect_connection()
        except ScryerConnectionError as exc:
            return HealthResult.failed(exc)
        return HealthResult.healthy()
