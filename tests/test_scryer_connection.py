import asyncio
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from backend.api.routes.settings import services
from backend.enums import Service
from backend.models.settings import ServiceConfigUpdate
from backend.services.scryer import ScryerClient

CONNECTION = {
    "scryerVersion": "0.23.3",
    "libraries": [{"id": "movie-library", "name": "Movies", "facet": "MOVIE"}],
}


@pytest.fixture
def request_graphql(monkeypatch):
    post = AsyncMock()
    transport = AsyncMock()
    transport.__aenter__.return_value.post = post
    monkeypatch.setattr(
        "backend.services.scryer.niquests.AsyncSession", lambda: transport
    )
    return post


def test_settings_connection_probes_prefixed_graphql(request_graphql):
    request_graphql.return_value = Mock(
        status_code=200, json=Mock(return_value={"data": CONNECTION})
    )
    result = asyncio.run(
        services.test_service_settings(
            ServiceConfigUpdate(
                service_type=Service.SCRYER,
                base_url="https://media.example.test/scryer/",
                api_key="key",
                enabled=True,
            ),
            Mock(),
            Mock(),
        )
    )

    assert result["data"]["scryer"] == {
        "version": "0.23.3",
        "libraries": CONNECTION["libraries"],
    }
    assert "api_key" not in result["data"]
    request_graphql.assert_awaited_once()
    args, kwargs = request_graphql.call_args
    assert args == ("https://media.example.test/scryer/graphql",)
    assert kwargs["headers"] == {"Authorization": "Bearer key"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["json"]["query"].lstrip().startswith("query ")


@pytest.mark.parametrize(
    ("status", "payload"),
    [
        (401, None),
        (302, None),
        (200, {"data": CONNECTION, "errors": [{"message": "key"}]}),
        (200, {"data": {"scryerVersion": "0.23.3"}}),
        (200, {"data": {"scryerVersion": "0.23.3", "libraries": [{"id": 42}]}}),
    ],
)
def test_settings_connection_rejects_unverified_responses(
    request_graphql, status, payload
):
    request_graphql.return_value = Mock(
        status_code=status, json=Mock(return_value=payload)
    )
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            services.test_service_settings(
                ServiceConfigUpdate(
                    service_type=Service.SCRYER,
                    base_url="https://media.example.test",
                    api_key="key",
                    enabled=True,
                ),
                Mock(),
                Mock(),
            )
        )
    assert error.value.status_code == 400
    assert error.value.detail != "key"


def test_connection_rejects_credentials_embedded_in_url(request_graphql):
    health = asyncio.run(ScryerClient("https://user:secret@local.test", "key").health())
    assert not health
    request_graphql.assert_not_awaited()
