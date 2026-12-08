"""Keeping requests on arXiv and off everything else.

Two independent barriers, because each alone has a gap:

* `UrlPolicy` decides, for the first request and for every redirect, whether the URL may be
  fetched at all: https only, an allow-listed host, the default port, no credentials.
* `PublicOnlyBackend` resolves the name itself, refuses any address that is not publicly
  routable (loopback, private, link-local including cloud metadata, multicast, reserved) and
  connects to the address it checked. The connection is therefore made to what was validated, so a
  name that changes its answer between check and use (DNS rebinding) gains nothing. TLS still
  verifies the certificate against the original host name.
"""

import asyncio
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpcore
import httpx

from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError

DEFAULT_HOSTS = frozenset({"export.arxiv.org", "arxiv.org", "oaipmh.arxiv.org"})

Resolver = Callable[[str, int], Awaitable[list[str]]]
IpCheck = Callable[[str], bool]


class ForbiddenDestinationError(DependencyFailedError):
    """The request would leave arXiv or reach a non-public address. Retrying cannot help."""

    code = "forbidden-destination"
    title = "Forbidden destination"


@dataclass(frozen=True)
class UrlPolicy:
    hosts: frozenset[str] = DEFAULT_HOSTS
    ports: frozenset[int] = frozenset({443})  # tests point it at a local server; production keeps 443

    def check(self, url: str) -> httpx.URL:
        if any(ord(c) < 0x21 or ord(c) > 0x7E for c in url):
            raise ForbiddenDestinationError("the URL has characters that are not allowed")
        parts = urlsplit(url)
        try:
            port = parts.port
        except ValueError:
            raise ForbiddenDestinationError("the URL has an invalid port") from None
        if parts.scheme != "https":
            raise ForbiddenDestinationError("only https URLs are fetched")
        if parts.username is not None or parts.password is not None or "@" in parts.netloc:
            raise ForbiddenDestinationError("URLs with credentials are refused")
        if (parts.hostname or "") not in self.hosts:
            raise ForbiddenDestinationError("the host is not an allowed arXiv host")
        if (port or 443) not in self.ports:
            raise ForbiddenDestinationError("only the default https port is used")
        return httpx.URL(url)


def is_public(address: str) -> bool:
    """True only for a globally routable unicast address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped  # ::ffff:127.0.0.1 is loopback
    if isinstance(ip, ipaddress.IPv6Address) and ip.sixtofour is not None:
        ip = ip.sixtofour  # 2002:7f00:1:: embeds 127.0.0.1
    return ip.is_global and not ip.is_multicast


async def system_resolver(host: str, port: int) -> list[str]:
    try:
        found = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as error:
        raise DependencyUnavailableError("the host name could not be resolved") from error
    return list(dict.fromkeys(str(item[4][0]) for item in found))


class PublicOnlyBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, resolver: Resolver = system_resolver, allowed: IpCheck = is_public) -> None:
        self._resolver = resolver
        self._allowed = allowed
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,  # noqa: ASYNC109  the interface's signature
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore.AsyncNetworkStream:
        addresses = await self._resolver(host, port)
        # Every answer must be public: a mixed answer is how a rebinding attack starts.
        if not addresses or not all(self._allowed(a) for a in addresses):
            raise ForbiddenDestinationError("the host does not resolve to a public address")
        last: Exception | None = None
        for address in addresses:
            try:
                return await self._inner.connect_tcp(address, port, timeout, local_address, socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout) as error:
                last = error
        raise last or httpcore.ConnectError("no address could be reached")

    async def connect_unix_socket(self, *_: Any, **__: Any) -> httpcore.AsyncNetworkStream:
        raise ForbiddenDestinationError("unix sockets are never used")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def safe_transport(
    backend: httpcore.AsyncNetworkBackend | None = None, ssl_context: ssl.SSLContext | None = None
) -> httpx.AsyncHTTPTransport:
    """A transport that connects only through `backend`, one connection at a time, with
    certificate verification (and no HTTP/2, no proxies, no environment settings)."""
    context = ssl_context or ssl.create_default_context()
    transport = httpx.AsyncHTTPTransport(verify=context, trust_env=False, retries=0)
    # httpx offers no way to choose the network backend; replace the pool it built.
    transport._pool = httpcore.AsyncConnectionPool(
        ssl_context=context,
        max_connections=1,
        max_keepalive_connections=1,
        keepalive_expiry=30,
        http1=True,
        http2=False,
        retries=0,
        network_backend=backend or PublicOnlyBackend(),
    )
    return transport
