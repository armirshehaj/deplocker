import pytest

from app.core.conf import settings
from app.utils.domains.urls import application_url


@pytest.mark.parametrize(
    ("environment", "url"),
    [
        ("production", "https://shop.example.com"),
        ("dev", "http://shop.example.com:8082"),
    ],
)
def test_application_url(
    monkeypatch: pytest.MonkeyPatch, environment: str, url: str
) -> None:
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)

    assert application_url("shop.example.com") == url
