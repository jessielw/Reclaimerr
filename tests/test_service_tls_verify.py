from __future__ import annotations

import pytest

from backend.core.settings import settings
from backend.core.utils.request import service_session
from backend.services.radarr import RadarrClient


@pytest.mark.parametrize("verify", [True, False])
def test_service_session_follows_service_tls_verify(verify, monkeypatch):
    monkeypatch.setattr(settings, "service_tls_verify", verify)

    assert service_session().verify is verify
    # service clients build their long-lived session through the same helper
    assert RadarrClient(api_key="x", base_url="https://radarr").session.verify is verify


def test_service_tls_verify_defaults_to_on():
    assert type(settings).model_fields["service_tls_verify"].default is True
