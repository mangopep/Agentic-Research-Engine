"""The adapter over real sockets and real TLS, against a controlled server on this machine.

The only seam is the address check: the name `arxiv.org` is pointed at 127.0.0.1, which the
production check would refuse (that refusal is tested in test_arxiv_net). Everything else, the
TLS handshake, certificate verification, HTTP parsing, streaming and failure behaviour, is real.
"""

import asyncio
import contextlib
import hashlib
import ssl
import subprocess
import tracemalloc
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest

from rag_engine.adapters.arxiv.client import ArxivClient, ClientConfig, RateLimiter
from rag_engine.adapters.arxiv.net import PublicOnlyBackend, UrlPolicy, safe_transport
from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource, Endpoints
from rag_engine.engine.core.errors import (
    DeadlineExceededError,
    DependencyFailedError,
    DependencyUnavailableError,
    PayloadTooLargeError,
)

MIB = 1024 * 1024
PDF_HEADERS = "Content-Type: application/pdf\r\n"


def make_authority(directory: Path, name: str) -> tuple[Path, Path, Path]:
    """A throwaway CA and a certificate for arxiv.org issued by it."""

    def openssl(*arguments: str) -> None:
        subprocess.run(["openssl", *arguments], cwd=directory, check=True, capture_output=True)

    (directory / f"{name}.ext").write_text("subjectAltName=DNS:arxiv.org\nbasicConstraints=CA:FALSE\n")
    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        f"/CN={name}",
        "-keyout",
        f"{name}-ca.key",
        "-out",
        f"{name}-ca.crt",
        "-days",
        "2",
    )
    openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-subj",
        "/CN=arxiv.org",
        "-keyout",
        f"{name}.key",
        "-out",
        f"{name}.csr",
    )
    issue = ["x509", "-req", "-in", f"{name}.csr", "-CA", f"{name}-ca.crt", "-CAkey", f"{name}-ca.key"]
    openssl(*issue, "-CAcreateserial", "-out", f"{name}.crt", "-extfile", f"{name}.ext", "-days", "2")
    return directory / f"{name}-ca.crt", directory / f"{name}.crt", directory / f"{name}.key"


Behaviour = Callable[[asyncio.StreamReader, asyncio.StreamWriter, str], Awaitable[None]]


class Server:
    def __init__(self, certificate: Path, key: Path) -> None:
        self.behaviours: dict[str, Behaviour] = {}
        self.connections = 0
        self._writers: set[asyncio.StreamWriter] = set()
        self.requests: list[str] = []
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certificate, key)
        self._context = context
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0, ssl=self._context)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        assert self._server is not None
        self._server.close()
        for writer in list(self._writers):  # a client's idle keep-alive connection must not hold us
            writer.transport.abort()  # no TLS shutdown handshake: the peer may never answer it
        with contextlib.suppress(TimeoutError, ConnectionError, ssl.SSLError):
            await self._server.wait_closed()

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        self._writers.add(writer)
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                path = head.split(b" ", 2)[1].decode()
                self.requests.append(path)
                behaviour = self.behaviours.get(path.split("?")[0], not_found)
                await behaviour(reader, writer, path)
                await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, ssl.SSLError):
            pass
        finally:
            self._writers.discard(writer)
            writer.close()


async def not_found(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
    writer.write(b"HTTP/1.1 404 Not Found\r\nContent-Length: 0\r\n\r\n")


def respond(body: bytes, headers: str = PDF_HEADERS) -> Behaviour:
    async def behave(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        writer.write(f"HTTP/1.1 200 OK\r\n{headers}Content-Length: {len(body)}\r\n\r\n".encode() + body)

    return behave


@pytest.fixture
def authority(tmp_path: Path) -> tuple[Path, Path, Path]:
    return make_authority(tmp_path, "good")


class Rig:
    def __init__(self, server: Server, ca: Path) -> None:
        self.server = server
        context = ssl.create_default_context(cafile=str(ca))

        async def resolve(host: str, port: int) -> list[str]:
            return ["127.0.0.1"]

        backend = PublicOnlyBackend(resolve, allowed=lambda ip: ip == "127.0.0.1")
        self.transport = safe_transport(backend, context)
        self.clients: list[ArxivClient] = []
        self.policy = UrlPolicy(ports=frozenset({server.port}))

    def client(self, **config: object) -> ArxivClient:
        settings: dict[str, Any] = {
            "min_interval_seconds": 0.0,
            "backoff_base_seconds": 0.01,
            "backoff_cap_seconds": 0.02,
            "read_timeout_seconds": 1.0,
        } | config
        client = ArxivClient(
            ClientConfig(**settings), policy=self.policy, transport=self.transport, limiter=RateLimiter(0)
        )
        self.clients.append(client)
        return client

    @property
    def endpoints(self) -> Endpoints:
        return Endpoints(self.url("/api/query"), self.url("/pdf/"))

    def url(self, path: str) -> str:
        return f"https://arxiv.org:{self.server.port}{path}"


async def with_rig(
    authority: tuple[Path, Path, Path], work: Callable[[Rig], Awaitable[None]], trust: Path | None = None
) -> None:
    ca, certificate, key = authority
    server = Server(certificate, key)
    await server.start()
    rig = Rig(server, trust or ca)
    try:
        await work(rig)
    finally:
        for client in rig.clients:
            await client.close()
        await server.stop()


def test_a_real_https_exchange_through_the_safe_transport(authority: tuple[Path, Path, Path]) -> None:
    async def work(rig: Rig) -> None:
        rig.server.behaviours["/api/query"] = respond(b"<feed/>", "Content-Type: application/atom+xml\r\n")
        client = rig.client()
        assert await client.get_bytes(rig.url("/api/query"), {"search_query": "cat:cs.AI"}) == b"<feed/>"
        assert rig.server.requests == ["/api/query?search_query=cat%3Acs.AI"]
        await client.close()

    asyncio.run(with_rig(authority, work))


def test_a_certificate_from_an_untrusted_authority_is_refused_and_not_retried(
    tmp_path: Path, authority: tuple[Path, Path, Path]
) -> None:
    other_ca, _, _ = make_authority(tmp_path, "other")

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/api/query"] = respond(b"secret")
        with pytest.raises(DependencyFailedError, match="certificate"):
            await rig.client(attempts=4).get_bytes(rig.url("/api/query"))
        assert rig.server.requests == []  # nothing was sent over the unverified connection

    asyncio.run(with_rig(authority, work, trust=other_ca))


def test_a_server_that_stalls_is_given_up_on_within_the_deadline(authority: tuple[Path, Path, Path]) -> None:
    async def stall(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        await asyncio.sleep(30)

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/api/query"] = stall
        started = asyncio.get_running_loop().time()
        with pytest.raises((DeadlineExceededError, DependencyUnavailableError)):
            await rig.client(deadline_seconds=1.5, attempts=2).get_bytes(rig.url("/api/query"))
        assert asyncio.get_running_loop().time() - started < 5

    asyncio.run(with_rig(authority, work))


def test_a_body_that_stops_midway_is_not_accepted_as_complete(authority: tuple[Path, Path, Path]) -> None:
    async def truncated(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nContent-Length: 100000\r\n\r\n%PDF-1.7\n"
            + b"x" * 500
        )
        await writer.drain()
        writer.close()

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/pdf/2412.00001v1"] = truncated
        source = ArxivSource(ArxivConfig(categories=("cs.AI",)), rig.client(), rig.endpoints)
        with pytest.raises(DependencyUnavailableError):
            async with await source.open("2412.00001", "v1") as stream:
                _ = [piece async for piece in stream]

    asyncio.run(with_rig(authority, work))


def test_a_connection_reset_during_the_body_is_transient(authority: tuple[Path, Path, Path]) -> None:
    async def reset(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\n"
            b"Transfer-Encoding: chunked\r\n\r\n5\r\n%PDF-\r\n"
        )
        await writer.drain()
        writer.transport.abort()

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/pdf/2412.00001v1"] = reset
        source = ArxivSource(ArxivConfig(categories=("cs.AI",)), rig.client(), rig.endpoints)
        with pytest.raises(DependencyUnavailableError):
            async with await source.open("2412.00001", "v1") as stream:
                _ = [piece async for piece in stream]

    asyncio.run(with_rig(authority, work))


def test_a_retry_after_from_a_real_server_is_honoured(authority: tuple[Path, Path, Path]) -> None:
    calls: list[float] = []

    async def limited(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        calls.append(asyncio.get_running_loop().time())
        if len(calls) == 1:
            writer.write(b"HTTP/1.1 429 Too Many Requests\r\nRetry-After: 1\r\nContent-Length: 0\r\n\r\n")
        else:
            await respond(b"ok")(reader, writer, path)

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/api/query"] = limited
        assert await rig.client(deadline_seconds=10).get_bytes(rig.url("/api/query")) == b"ok"
        assert calls[1] - calls[0] >= 0.95

    asyncio.run(with_rig(authority, work))


def test_a_large_pdf_streams_in_bounded_memory_with_the_right_checksum(
    authority: tuple[Path, Path, Path],
) -> None:
    size = 64 * MIB
    block = b"%PDF-1.7\n" + bytes(range(256)) * 4096  # 1 MiB blocks after the first

    async def big(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        writer.write(
            f"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nContent-Length: {size}\r\n\r\n".encode()
        )
        sent = 0
        first = True
        while sent < size:
            piece = (block if first else block[9:])[: size - sent]
            first = False
            writer.write(piece)
            sent += len(piece)
            await writer.drain()

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/pdf/2412.00001v1"] = big
        source = ArxivSource(
            ArxivConfig(categories=("cs.AI",), max_pdf_bytes=200 * MIB),
            rig.client(read_timeout_seconds=30, deadline_seconds=120),
            rig.endpoints,
        )
        digest = hashlib.sha256()
        tracemalloc.start()
        async with await source.open("2412.00001", "v1") as stream:
            async for piece in stream:
                digest.update(piece)
            peak = tracemalloc.get_traced_memory()[1]
            tracemalloc.stop()
            assert stream.size == size
            assert stream.sha256 == digest.hexdigest()
        assert peak < 30 * MIB, f"peak {peak / MIB:.0f} MiB for a {size // MIB} MiB document"

    asyncio.run(with_rig(authority, work))


def test_an_oversized_document_stops_the_transfer_early(authority: tuple[Path, Path, Path]) -> None:
    sent = 0

    async def endless(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, path: str) -> None:
        nonlocal sent
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/pdf\r\nTransfer-Encoding: chunked\r\n\r\n"
        )
        chunk = b"%PDF-1.7\n" + b"x" * (MIB - 9)
        while True:
            writer.write(f"{len(chunk):x}\r\n".encode() + chunk + b"\r\n")
            sent += 1
            await writer.drain()

    async def work(rig: Rig) -> None:
        rig.server.behaviours["/pdf/2412.00001v1"] = endless
        source = ArxivSource(
            ArxivConfig(categories=("cs.AI",), max_pdf_bytes=5 * MIB), rig.client(), rig.endpoints
        )
        with pytest.raises(PayloadTooLargeError):
            async with await source.open("2412.00001", "v1") as stream:
                _ = [piece async for piece in stream]
        assert sent < 60  # the sender was cut off; it was not allowed to run on

    asyncio.run(with_rig(authority, work))
