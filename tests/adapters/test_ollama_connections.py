"""The model server is on this machine and may be restarted; a connection kept from before the restart can
swallow the next request until the read timeout. Every call therefore uses a connection of its own."""

import asyncio

import httpx

from rag_engine.adapters.ollama import _request, limits_for
from rag_engine.adapters.ollama.chat import OllamaChat


def test_no_connection_is_kept_for_reuse() -> None:
    assert limits_for(2).max_keepalive_connections == 0
    chat = OllamaChat("http://127.0.0.1:1", max_concurrent=2)
    pool = chat._client._transport._pool  # type: ignore[attr-defined]
    assert pool._max_keepalive_connections == 0


def test_two_calls_open_two_connections() -> None:
    asyncio.run(two_calls())


async def two_calls() -> None:
    opened = 0

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal opened
        opened += 1
        await reader.readuntil(b"\r\n\r\n")
        body = b'{"models": []}'
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 14\r\n\r\n" + body
        )
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", limits=limits_for(1)) as client:
        await _request(client, "GET", "/api/tags", None)
        await _request(client, "GET", "/api/tags", None)
    server.close()
    assert opened == 2
