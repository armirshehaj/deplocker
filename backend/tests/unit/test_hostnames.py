import pytest

from app.utils.domains.hostnames import ensure_hostname


@pytest.mark.parametrize(
    ("domain", "hostname"),
    [
        ("shop.example.com", "shop.example.com"),
        ("Shop.Example.COM", "shop.example.com"),
        ("shop.localhost", "shop.localhost"),
        ("my--shop2.example.com", "my--shop2.example.com"),
        # bücher.example, as DNS holds it
        ("xn--bcher-kva.example", "xn--bcher-kva.example"),
        (f"{'a' * 63}.com", f"{'a' * 63}.com"),
    ],
)
def test_hostname(domain: str, hostname: str) -> None:
    assert ensure_hostname(domain) == hostname


@pytest.mark.parametrize(
    "domain",
    [
        "",
        "shop",
        "*",
        "*.example.com",
        "{env.SECRET_KEY}",
        "https://shop.example.com",
        "shop.example.com:8000",
        "shop.example.com/cart",
        "shop example.com",
        "shop.example.com\n",
        "shop.example.com.",
        ".example.com",
        "shop..example.com",
        "-shop.example.com",
        "shop-.example.com",
        "my_shop.example.com",
        "bücher.example",
        "10.0.0.1",
        f"{'a' * 64}.com",
        ".".join(["a" * 63] * 4),
    ],
)
def test_malformed_hostname(domain: str) -> None:
    with pytest.raises(ValueError, match="full hostname"):
        ensure_hostname(domain)
