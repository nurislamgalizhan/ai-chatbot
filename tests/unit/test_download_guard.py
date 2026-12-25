"""SSRF guard for media download URLs.

The URL arrives inside an untrusted provider payload and the worker sits
on the internal Docker network next to PostgreSQL and Redis, so a
crafted payload must not be able to make us fetch them.
"""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from app.config import Settings
from app.whatsapp.download_guard import (
    DownloadNotAllowedError,
    check_download_url,
    host_is_allowed,
)


def shipped_allowlist() -> tuple[str, ...]:
    """The default the worker actually runs with."""
    return Settings(
        app_env="test",
        database_url="postgresql+asyncpg://u:p@localhost/db",
        redis_url="redis://localhost:6379/0",
        encryption_key=Fernet.generate_key().decode(),
        cors_origins="",
        _env_file=None,
    ).media_download_host_list


HOSTS = ("green-api.com", "greenapi.com")

#: Real provider urls. Not one of them appeared in this suite before:
#: every test invented a `media.green-api.com` that happened to satisfy
#: whatever the allowlist was, so the suite proved only that the guard
#: matches strings it was handed — and voice notes failed in production.
#:
#: The FIRST entry is the one that matters. It was taken off a live
#: instance, not out of the documentation: GREEN-API stores media in
#: DigitalOcean Spaces, while their docs show Yandex storage. A list
#: built from the docs still refused every voice note.
REAL_PROVIDER_URLS = (
    # Observed in production — where voice notes actually come from.
    "https://do-media-7107.fra1.digitaloceanspaces.com/9901742665/39c20293-eb8d.oga",
    # From the documentation; kept because other instances may use them.
    "https://api.greenapi.com/waInstance7103000000/downloadFile/19136A974392FA8CF584D70DD0E1AEDF",
    "https://api.green-api.com/444444/892c70.mp4",
    "https://sw-media.storage.greenapi.net/9901742665/39c20293-eb8d-abdd-5fdd1b83820a.mpga",
)


def test_the_real_provider_hosts_are_allowed_by_the_default_list() -> None:
    """Checked against the shipped default, not a list retyped here:
    a test that declares its own allowlist proves nothing about what
    the worker actually runs with.

    Only the suffix rule is exercised, so this needs no DNS — the point
    is the configuration, not the network.
    """
    allowed = shipped_allowlist()
    for url in REAL_PROVIDER_URLS:
        host = url.split("/")[2]
        assert host_is_allowed(host, allowed), f"provider host refused: {host}"


def test_the_allowlist_still_refuses_everything_else() -> None:
    """The fix widened the list, so the denial it exists for is asserted
    right next to it — including the whole of Yandex object storage,
    which `yandexcloud.net` as a SUFFIX would have opened."""
    allowed = shipped_allowlist()
    for host in (
        "postgres",
        "redis",
        "169.254.169.254",
        "evil.example",
        "greenapi.net.evil.example",
        "sw-media.storage.greenapi.net.evil.example",
        "digitaloceanspaces.com.evil.example",
        # Yandex storage is allowed as ONE exact host, never as a
        # suffix: these are other tenants' buckets.
        "attacker.storage.yandexcloud.net",
        "storage.yandexcloud.net",
    ):
        assert not host_is_allowed(host, allowed), f"host must be refused: {host}"


def test_provider_url_is_allowed() -> None:
    assert check_download_url("https://media.green-api.com/file/x.ogg", HOSTS) == (
        "media.green-api.com"
    )
    # The apex domain itself is fine too.
    assert check_download_url("https://green-api.com/x.ogg", HOSTS) == "green-api.com"


@pytest.mark.parametrize(
    ("url", "reason"),
    [
        ("http://media.green-api.com/x.ogg", "scheme"),  # plaintext
        ("file:///etc/passwd", "scheme"),
        ("https://evil.example.com/x.ogg", "host"),
        # The classic near-miss: a lookalike domain that merely CONTAINS
        # the allowed one.
        ("https://green-api.com.evil.example/x.ogg", "host"),
        ("https://notgreen-api.com/x.ogg", "host"),
    ],
)
def test_rejected_urls(url: str, reason: str) -> None:
    with pytest.raises(DownloadNotAllowedError) as excinfo:
        check_download_url(url, HOSTS)
    assert reason in str(excinfo.value)


def test_internal_services_are_unreachable_even_if_allowlisted() -> None:
    """If an attacker could get a private address past the allowlist, the
    resolved-address check is the second wall: postgres:5432 and
    redis:6379 live on the same network as the worker."""
    with pytest.raises(DownloadNotAllowedError) as excinfo:
        check_download_url("https://localhost/x.ogg", ("localhost",))
    assert "private_address" in str(excinfo.value)

    with pytest.raises(DownloadNotAllowedError) as excinfo:
        check_download_url("https://127.0.0.1/x.ogg", ("127.0.0.1",))
    assert "private_address" in str(excinfo.value)


def test_error_never_leaks_the_url() -> None:
    """A signed provider URL is a credential: it must not reach logs or
    error messages (same rule as the GREEN-API token)."""
    secret = "https://evil.example.com/file?token=super-secret-value"
    with pytest.raises(DownloadNotAllowedError) as excinfo:
        check_download_url(secret, HOSTS)
    assert "super-secret-value" not in str(excinfo.value)
    assert "evil.example.com" not in str(excinfo.value)
