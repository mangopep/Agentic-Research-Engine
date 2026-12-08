"""PDF downloads: bounds, validation, integrity and the one request line."""

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime

import httpx
import pytest
from arxiv_support import PDF, FakeArxiv, Paper, make_client

from rag_engine.adapters.arxiv.source import ArxivConfig, ArxivSource
from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    IntegrityError,
    InvalidInputError,
    PayloadTooLargeError,
)


def make(fake: FakeArxiv, **config: object) -> ArxivSource:
    return ArxivSource(ArxivConfig(categories=("cs.AI",), **config), make_client(fake))  # type: ignore[arg-type]


async def read(download) -> bytes:  # type: ignore[no-untyped-def]
    return b"".join([piece async for piece in download])


def download(
    fake: FakeArxiv, external_id: str = "2412.00001", revision: str | None = "v1", **config: object
) -> bytes:
    async def go() -> bytes:
        async with await make(fake, **config).open(external_id, revision) as stream:
            return await read(stream)

    return asyncio.run(go())


def test_a_pdf_streams_with_its_checksum_and_size() -> None:
    fake = FakeArxiv([Paper("2412.00001")])

    async def go() -> None:
        before = datetime.now(UTC)
        async with await make(fake).open("2412.00001", "v1") as stream:
            assert stream.observed_at >= before  # taken before reading
            assert stream.media_type == "application/pdf"
            assert await read(stream) == PDF
            assert stream.sha256 == hashlib.sha256(PDF).hexdigest()
            assert stream.size == len(PDF)

    asyncio.run(go())
    assert str(fake.calls[0].url) == "https://arxiv.org/pdf/2412.00001v1"  # built from the identifier


def test_the_newest_revision_is_requested_when_none_is_named() -> None:
    fake = FakeArxiv(
        [Paper("2412.00001")],
        intercept=lambda n, r: httpx.Response(200, content=PDF, headers={"content-type": "application/pdf"}),
    )
    download(fake, revision=None)
    assert str(fake.calls[0].url) == "https://arxiv.org/pdf/2412.00001"


@pytest.mark.parametrize(
    ("identifier", "revision"),
    [
        ("../../etc/passwd", "v1"), ("2412.00001/../x", "v1"), ("2412.00001", "v1/../../x"),
        ("2412.00001?x=1", "v1"), ("https://evil.example/x", "v1"), ("2412.00001", "1"),
        ("2412.00001", "v0"), ("2412.00001", "v1 "), ("", "v1"), ("2412.00001\n", "v1"), ("2412.1", "v1"),
    ],
)  # fmt: skip
def test_only_identifier_shapes_are_ever_turned_into_a_url(identifier: str, revision: str) -> None:
    fake = FakeArxiv([Paper("2412.00001")])
    with pytest.raises(InvalidInputError):
        download(fake, identifier, revision)
    assert fake.calls == []


def test_the_wrong_content_type_is_refused() -> None:
    fake = FakeArxiv(
        intercept=lambda n, r: httpx.Response(200, content=PDF, headers={"content-type": "text/html"})
    )
    with pytest.raises(InvalidInputError, match="not a PDF"):
        download(fake)


@pytest.mark.parametrize("body", [b"<html>Rate limit</html>", b"%PD", b"PK\x03\x04zip", b"", b"\x00%PDF-1.7"])
def test_content_that_does_not_start_like_a_pdf_is_refused(body: bytes) -> None:
    fake = FakeArxiv(
        intercept=lambda n, r: httpx.Response(200, content=body, headers={"content-type": "application/pdf"})
    )
    with pytest.raises(InvalidInputError, match="not a PDF"):
        download(fake)


def test_the_signature_is_checked_even_when_it_arrives_in_tiny_pieces() -> None:
    async def pieces() -> AsyncIterator[bytes]:
        for byte in b"%PDF-1.7 rest of the file":
            yield bytes([byte])

    fake = FakeArxiv(
        intercept=lambda n, r: httpx.Response(
            200, content=pieces(), headers={"content-type": "application/pdf"}
        )
    )
    assert download(fake).startswith(b"%PDF-1.7")

    async def bad() -> AsyncIterator[bytes]:
        for byte in b"%PXF-1.7 rest":
            yield bytes([byte])

    fake.intercept = lambda n, r: httpx.Response(
        200, content=bad(), headers={"content-type": "application/pdf"}
    )
    with pytest.raises(InvalidInputError, match="not a PDF"):
        download(fake)


def test_a_declared_size_over_the_limit_is_refused_before_any_byte_is_read() -> None:
    fake = FakeArxiv([Paper("2412.00001")])
    with pytest.raises(PayloadTooLargeError):
        download(fake, max_pdf_bytes=100)


def test_an_undeclared_size_is_still_bounded_while_streaming() -> None:
    sent = 0

    async def endless() -> AsyncIterator[bytes]:
        nonlocal sent
        yield b"%PDF-1.7\n"
        while True:
            sent += 1
            yield b"x" * 1000

    fake = FakeArxiv(
        intercept=lambda n, r: httpx.Response(
            200, content=endless(), headers={"content-type": "application/pdf"}
        )
    )
    with pytest.raises(PayloadTooLargeError):
        download(fake, max_pdf_bytes=10_000)
    assert sent < 50  # it stopped reading shortly after the limit


def test_a_stream_shorter_than_announced_fails_at_its_end() -> None:
    headers = {"content-type": "application/pdf", "content-length": str(len(PDF) + 500)}
    fake = FakeArxiv(intercept=lambda n, r: httpx.Response(200, content=PDF, headers=headers))
    with pytest.raises(IntegrityError, match="shorter"):
        download(fake)


def test_an_interrupted_stream_is_a_transient_failure() -> None:
    async def breaks() -> AsyncIterator[bytes]:
        yield b"%PDF-1.7\n" + b"x" * 100
        raise httpx.ReadError("connection reset")

    fake = FakeArxiv(
        intercept=lambda n, r: httpx.Response(
            200, content=breaks(), headers={"content-type": "application/pdf"}
        )
    )
    with pytest.raises(DependencyUnavailableError):
        download(fake)


def test_a_missing_paper_is_permanent() -> None:
    with pytest.raises(DependencyFailedError, match="404"):
        download(FakeArxiv(), "2412.00009")


def test_a_download_can_be_read_once_and_closing_frees_the_request_line() -> None:
    fake = FakeArxiv([Paper("2412.00001")])

    async def go() -> None:
        source = make(fake)
        stream = await source.open("2412.00001", "v1")
        await read(stream)
        with pytest.raises(InvalidInputError):
            aiter(stream)
        # The line is free again: the next request is not stuck behind the finished one.
        async with asyncio.timeout(2):
            async with await source.open("2412.00001", "v1") as second:
                await read(second)

    asyncio.run(go())


def test_abandoning_a_download_midway_frees_the_line_when_it_is_closed() -> None:
    fake = FakeArxiv([Paper("2412.00001", pdf=b"%PDF-1.7\n" + b"x" * 200_000)])

    async def go() -> None:
        source = make(fake)
        async with await source.open("2412.00001", "v1") as stream:
            iterator = aiter(stream)
            await anext(iterator)  # read a piece, then give up
        async with asyncio.timeout(2):
            async with await source.open("2412.00001", "v1") as again:
                await read(again)

    asyncio.run(go())


def test_cancellation_releases_the_line() -> None:
    async def slow() -> AsyncIterator[bytes]:
        yield b"%PDF-1.7\n"
        await asyncio.sleep(30)
        yield b"never"

    fake = FakeArxiv(
        [Paper("2412.00001")],
        intercept=lambda n, r: (
            httpx.Response(200, content=slow(), headers={"content-type": "application/pdf"})
            if n == 1
            else None
        ),
    )

    async def go() -> None:
        source = make(fake)
        stream = await source.open("2412.00001", "v1")
        task = asyncio.create_task(read(stream))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        async with asyncio.timeout(2):
            async with await source.open("2412.00001", "v1") as again:
                await read(again)

    asyncio.run(go())
