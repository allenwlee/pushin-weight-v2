"""Untrusted X-post and README URLs may only reach routable public addresses (CWE-918)."""

import pytest

from core.staff_assets.public_fetch import is_public_destination, public_addresses


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "10.0.0.1", "169.254.169.254", "224.0.0.1", "192.88.99.1", "0.0.0.0",
        "::1", "fe80::1", "fec0::1", "ff02::1",
        "64:ff9b::169.254.169.254", "64:ff9b::127.0.0.1", "64:ff9b::10.0.0.1", "64:ff9b:1::a00:1",
        "::ffff:10.0.0.1", "2002:0a00:0001::1", "2001:0:4136:e378:8000:63bf:3fff:fdd2",
    ],
)
def test_non_public_destinations_are_rejected(address):
    assert is_public_destination(address) is False


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111", "2001:4860:4860::8888"])
def test_public_destinations_are_accepted(address):
    assert is_public_destination(address) is True


def test_nat64_embedding_of_a_metadata_host_is_rejected(monkeypatch):
    import socket

    from core.staff_assets import public_fetch

    monkeypatch.setattr(
        public_fetch.socket, "getaddrinfo",
        lambda host, port, type=None: [(socket.AF_INET6, type, 6, "", ("64:ff9b::169.254.169.254", port, 0, 0))],
    )
    with pytest.raises(ValueError, match="Non-public"):
        public_addresses("https://example.invalid/readme")
