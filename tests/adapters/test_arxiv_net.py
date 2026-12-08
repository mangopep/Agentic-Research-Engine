"""Keeping requests on arXiv: URL policy, address classification, pinned connections."""

import asyncio
import ipaddress

import httpcore
import pytest
from hypothesis import given
from hypothesis import strategies as st

from rag_engine.adapters.arxiv.net import (
    ForbiddenDestinationError,
    PublicOnlyBackend,
    Resolver,
    UrlPolicy,
    is_public,
    safe_transport,
)

POLICY = UrlPolicy()


@pytest.mark.parametrize("url", ["https://export.arxiv.org/api/query", "https://arxiv.org/pdf/2412.00001v1"])
def test_arxiv_urls_are_allowed(url: str) -> None:
    assert str(POLICY.check(url)) == url


@pytest.mark.parametrize(
    "url",
    [
        "http://arxiv.org/pdf/2412.00001v1",  # not https
        "ftp://arxiv.org/x",
        "file:///etc/passwd",
        "https://evil.example/pdf/x",
        "https://arxiv.org.evil.example/pdf/x",
        "https://evilarxiv.org/pdf/x",
        "https://sub.arxiv.org/x",  # only the named hosts
        "https://arxiv.org@evil.example/x",
        "https://user:pw@arxiv.org/x",
        "https://arxiv.org:8443/x",
        "https://arxiv.org:99999/x",
        "https://127.0.0.1/x",
        "https://[::1]/x",
        "https://169.254.169.254/latest/meta-data/",
        "https://arxiv.org/x\r\nHost: evil",
        "https://arxiv.org/x y",
        "https://\u0430rxiv.org/x",  # a Cyrillic "a"
        "",
    ],
)
def test_everything_else_is_refused(url: str) -> None:
    with pytest.raises(ForbiddenDestinationError):
        POLICY.check(url)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "127.255.255.254", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
        "100.64.0.1", "0.0.0.0",  # noqa: S104
        "224.0.0.1", "255.255.255.255", "192.0.0.1", "198.18.0.1",
        "::1", "::", "fe80::1", "fc00::1", "fd00:ec2::254", "ff02::1", "::ffff:127.0.0.1",
        "::ffff:10.0.0.1", "2002:7f00:1::", "2002:a9fe:a9fe::", "not an address", "",
    ],
)  # fmt: skip
def test_non_public_addresses_are_refused(address: str) -> None:
    assert not is_public(address)


@pytest.mark.parametrize("address", ["151.101.1.42", "2a04:4e42::1", "8.8.8.8", "128.84.21.199"])
def test_public_addresses_are_allowed(address: str) -> None:
    assert is_public(address)


@given(
    st.ip_addresses(network="10.0.0.0/8")
    | st.ip_addresses(network="127.0.0.0/8")
    | st.ip_addresses(network="192.168.0.0/16")
    | st.ip_addresses(network="169.254.0.0/16")
    | st.ip_addresses(network="172.16.0.0/12")
)
def test_no_private_range_is_ever_public(address: ipaddress.IPv4Address) -> None:
    assert not is_public(str(address))
    assert not is_public(f"::ffff:{address}")  # the same address written as IPv6


@given(
    st.ip_addresses(v=6, network="fc00::/7")
    | st.ip_addresses(v=6, network="fe80::/10")
    | st.ip_addresses(v=6, network="::1/128")
)
def test_no_private_ipv6_is_ever_public(address: ipaddress.IPv6Address) -> None:
    assert not is_public(str(address))


@given(st.text(max_size=60))
def test_arbitrary_text_never_passes_the_policy_unless_it_is_an_arxiv_url(text: str) -> None:
    try:
        url = POLICY.check(text)
    except ForbiddenDestinationError:
        return
    assert url.host in {"arxiv.org", "export.arxiv.org"}
    assert url.scheme == "https"


def resolver(*addresses: str) -> Resolver:
    async def resolve(host: str, port: int) -> list[str]:
        return list(addresses)

    return resolve


@pytest.mark.parametrize(
    "answer",
    [["127.0.0.1"], ["10.1.2.3"], ["169.254.169.254"], ["151.101.1.42", "127.0.0.1"], []],
)
def test_a_name_resolving_anywhere_private_is_not_connected_to(answer: list[str]) -> None:
    backend = PublicOnlyBackend(resolver(*answer))
    with pytest.raises(ForbiddenDestinationError):
        asyncio.run(backend.connect_tcp("arxiv.org", 443))


def test_the_connection_goes_to_the_address_that_was_checked() -> None:
    connected: list[str] = []

    class Recorder(httpcore.AsyncNetworkBackend):
        async def connect_tcp(  # type: ignore[no-untyped-def]
            self,
            host,
            port,
            timeout=None,  # noqa: ASYNC109
            local_address=None,
            socket_options=None,
        ):
            connected.append(host)
            raise httpcore.ConnectError("stop here")

        async def connect_unix_socket(self, *a, **k):  # type: ignore[no-untyped-def]
            raise NotImplementedError

        async def sleep(self, seconds: float) -> None: ...

    backend = PublicOnlyBackend(resolver("151.101.1.42", "151.101.65.42"))
    backend._inner = Recorder()  # type: ignore[assignment]
    with pytest.raises(httpcore.ConnectError):
        asyncio.run(backend.connect_tcp("arxiv.org", 443))
    assert connected == ["151.101.1.42", "151.101.65.42"]  # the validated IPs, never the name


def test_unix_sockets_are_never_used() -> None:
    with pytest.raises(ForbiddenDestinationError):
        asyncio.run(PublicOnlyBackend().connect_unix_socket("/var/run/docker.sock"))


def test_the_transport_really_uses_the_safe_backend() -> None:
    """Guards the one place that reaches into httpx: an upgrade that ignores it must fail here."""
    transport = safe_transport()
    pool = transport._pool
    assert isinstance(pool._network_backend, PublicOnlyBackend)
    assert pool._max_connections == 1
