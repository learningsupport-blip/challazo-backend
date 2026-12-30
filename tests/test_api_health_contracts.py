"""Phase 0: characterize public app contracts that do not need Firebase."""

from unittest.mock import MagicMock, patch

import pytest

from fastapi.testclient import TestClient


def test_health_and_root_contracts():
    # Avoid real Firebase/GCS/seeder on lifespan by stubbing the DI container + seeder.
    fake_container = MagicMock()

    def fake_init(app):
        app.state.container = fake_container
        return fake_container

    with (
        patch("app.main.DatabaseSeeder") as seeder_cls,
        patch("app.dependencies.init_app_container", side_effect=fake_init),
    ):
        seeder_cls.return_value.seed_all.return_value = True
        from app.main import app

        client = TestClient(app)
        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "healthy"

        root = client.get("/")
        assert root.status_code == 200
        body = root.json()
        assert body["status"] == "success"
        assert body["docs"] == "/docs"


def _start_app(monkeypatch, url, secret):
    monkeypatch.setenv("AUTH_SERVICE_URL", url)
    monkeypatch.setenv("AUTH_SERVICE_INTERNAL_SECRET", secret)
    monkeypatch.setenv("SEED_ON_STARTUP", "false")
    with patch("app.dependencies.init_app_container"):
        from app.main import app

        with TestClient(app) as client:
            return client.get("/health").status_code


def test_startup_needs_the_auth_service_settings(monkeypatch):
    with pytest.raises(RuntimeError) as error:
        _start_app(monkeypatch, "", "")

    assert "AUTH_SERVICE_URL, AUTH_SERVICE_INTERNAL_SECRET" in str(error.value)


def test_startup_needs_the_internal_secret(monkeypatch):
    with pytest.raises(RuntimeError) as error:
        _start_app(monkeypatch, "http://auth.test", " ")

    assert "AUTH_SERVICE_URL" not in str(error.value)
    assert "AUTH_SERVICE_INTERNAL_SECRET" in str(error.value)


def test_startup_with_the_auth_service_settings(monkeypatch):
    assert _start_app(monkeypatch, "http://auth.test", "test-secret") == 200
