import pytest


@pytest.fixture(autouse=True)
def isolate_images(tmp_path, monkeypatch):
    """Keep every test's photo files out of the real server/static/recipe-images."""
    monkeypatch.setenv("IMAGES_DIR", str(tmp_path / "recipe-images"))


@pytest.fixture(autouse=True)
def no_app_login(monkeypatch):
    for name in ("APP_EMAIL", "APP_PASSWORD", "APP_ACCOUNT"):
        monkeypatch.delenv(name, raising=False)
