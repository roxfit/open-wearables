import pytest

from app.config import settings
from app.utils.config_utils import EnvironmentType


@pytest.fixture
def oura_overnight_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "environment", EnvironmentType.TEST)
    monkeypatch.setattr(settings, "oura_overnight_sleep_enabled", True)
