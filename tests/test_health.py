"""Infrastructure smoke tests for the application skeleton.

These verify the app boots and the config loads — not workflow behaviour,
which other tests cover.
"""

from fastapi.testclient import TestClient

from gtaf_factory.api.main import app
from gtaf_factory.database.config import Settings


def test_health_endpoint_returns_ok() -> None:
    client = TestClient(app)
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_settings_load_with_defaults() -> None:
    settings = Settings(_env_file=None)
    assert settings.database_url.startswith("postgresql")
    assert not hasattr(settings, "max_correction_iterations")  # the limit is in the policy file
