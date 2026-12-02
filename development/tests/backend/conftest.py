import pytest

from backend.vehicle_registry import config


@pytest.fixture(autouse=True)
def isolate_registry_configuration(monkeypatch, tmp_path):
    monkeypatch.setattr(config, 'ENV_FILE', tmp_path / '.env')
    monkeypatch.setenv('VEHICLE_API_ENABLED', 'false')
    monkeypatch.setenv('DB_ENGINE', 'sqlite')
    monkeypatch.setenv('LOG_IMAGE_UPLOADS_ENABLED', 'false')
