"""The Ollama adapter and the embedder against a real Ollama server and a real model.

Each test starts its own server on a spare port, so nothing else on the machine is touched. They need the
`ollama` program and the model `nomic-embed-text` (`ollama pull nomic-embed-text`); without them they are
skipped. Run with `make test-models`.

Criteria, fixed before the first run:

* A text the model refuses (more tokens than its context, though our estimate says it fits) is skipped with
  the code `rejected`; every other text in the same batch is embedded, in order, with the right vectors.
* A model name the server does not have is refused with a non-retryable error; a server that is not there
  is a retryable one, and quickly.
* A read timeout is reported as unavailable, not as a hang.
* A model replaced under the same name has a different identity, so its vectors are never mixed with the old.
* A server that is killed gives a retryable error while it is down, and the same call works once it is back.
"""

import asyncio
import os
import shutil
import signal
import socket
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from rag_engine.adapters.ollama import OllamaEmbeddings
from rag_engine.engine.core.chunking import Chunk
from rag_engine.engine.core.embedding import InputKind, norm
from rag_engine.engine.core.errors import DependencyFailedError, DependencyUnavailableError
from rag_engine.engine.services.embedder import Embedder

MODEL = "nomic-embed-text"
OLLAMA = shutil.which("ollama")

pytestmark = [
    pytest.mark.model,
    pytest.mark.skipif(OLLAMA is None, reason="the ollama program is not installed"),
]


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


class Server:
    def __init__(self, port: int) -> None:
        self.port = port
        self.url = f"http://127.0.0.1:{port}"
        self.process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        assert OLLAMA
        self.process = subprocess.Popen(
            [OLLAMA, "serve"],
            env=os.environ | {"OLLAMA_HOST": f"127.0.0.1:{self.port}", "OLLAMA_KEEP_ALIVE": "2m"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with socket.socket() as probe:
                probe.settimeout(0.3)
                if probe.connect_ex(("127.0.0.1", self.port)) == 0:
                    return
            time.sleep(0.2)
        raise AssertionError("the ollama server did not start")

    def kill(self) -> None:
        if self.process and self.process.poll() is None:
            self.process.send_signal(signal.SIGKILL)
            self.process.wait(timeout=10)

    def command(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        assert OLLAMA
        return subprocess.run(
            [OLLAMA, *arguments],
            env=os.environ | {"OLLAMA_HOST": f"127.0.0.1:{self.port}"},
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )


@pytest.fixture
def server() -> Iterator[Server]:
    instance = Server(free_port())
    instance.start()
    try:
        if MODEL not in instance.command("list").stdout:
            pytest.skip(f"the model {MODEL} is not pulled")
        yield instance
    finally:
        instance.kill()


def chunk(n: int, text: str) -> Chunk:
    return Chunk(f"ch_{n}", n, text, text, (), (), (), len(text) // 3, "h")


async def connect(url: str, **options: object) -> OllamaEmbeddings:
    return await OllamaEmbeddings.connect(url, MODEL, document_prefix="search_document: ", **options)  # type: ignore[arg-type]


def test_a_text_the_model_refuses_is_skipped_and_the_rest_of_its_batch_is_embedded(server: Server) -> None:
    async def scenario() -> None:
        provider = await connect(server.url)
        try:
            # Digits and spaces are about a token every two characters; the estimate says three.
            numbers = " ".join(str(n) for n in range(1, 1400))
            assert len(numbers) // 3 < provider.model.max_input_tokens  # our estimate says it fits
            with pytest.raises(Exception, match="longer than the embedding model accepts"):
                await provider.embed([numbers], InputKind.DOCUMENT)  # the real server refuses it

            ordinary = [
                f"Patients received {n} mg daily for twelve weeks and were reviewed monthly."
                for n in range(5)
            ]
            chunks = [
                chunk(0, ordinary[0]),
                chunk(1, ordinary[1]),
                chunk(2, numbers),
                chunk(3, ordinary[2]),
                chunk(4, ordinary[3]),
            ]
            result = await Embedder(provider).embed_chunks(chunks)
            assert [e.item_id for e in result.embedded] == [
                "ch_0",
                "ch_1",
                "ch_3",
                "ch_4",
            ]  # in order, none lost
            assert [(s.item_id, s.code) for s in result.skipped] == [("ch_2", "rejected")]
            assert all(
                len(e.vector) == provider.model.dimension and abs(norm(e.vector) - 1) < 1e-6
                for e in result.embedded
            )
            # The texts alone give the same vectors as inside the batch.
            alone = await Embedder(provider).embed_chunks([chunks[3]])
            assert (
                max(
                    abs(a - b)
                    for a, b in zip(alone.embedded[0].vector, result.embedded[2].vector, strict=True)
                )
                < 1e-3
            )
        finally:
            await provider.aclose()

    asyncio.run(scenario())


def test_a_model_the_server_does_not_have_is_not_retryable_and_a_missing_server_is(server: Server) -> None:
    async def scenario() -> None:
        with pytest.raises(DependencyFailedError, match="not on the server"):
            await OllamaEmbeddings.connect(server.url, f"no-such-model-{uuid4().hex[:6]}")
        started = time.monotonic()
        with pytest.raises(DependencyUnavailableError):
            await OllamaEmbeddings.connect(f"http://127.0.0.1:{free_port()}", MODEL, connect_timeout=2.0)
        assert time.monotonic() - started < 5  # refused quickly, not after a long wait

    asyncio.run(scenario())


def test_a_read_timeout_is_unavailable_not_a_hang(server: Server) -> None:
    async def scenario() -> None:
        provider = await connect(server.url)  # looks the model up with ordinary timeouts
        impatient = OllamaEmbeddings(
            provider.model,
            httpx.AsyncClient(base_url=server.url, timeout=httpx.Timeout(0.001, connect=2.0)),
            document_prefix="search_document: ",
        )
        try:
            started = time.monotonic()
            with pytest.raises(DependencyUnavailableError, match="did not answer"):
                await impatient.embed(["a text the model cannot answer in a millisecond"], InputKind.DOCUMENT)
            assert time.monotonic() - started < 5  # an error, not a hang
        finally:
            await impatient.aclose()
            await provider.aclose()

    asyncio.run(scenario())


def test_a_model_replaced_under_the_same_name_has_a_different_identity(
    server: Server, tmp_path: Path
) -> None:
    name = f"rag-test-embed-{uuid4().hex[:8]}"

    def create(context: int) -> None:
        modelfile = tmp_path / "Modelfile"
        modelfile.write_text(f"FROM {MODEL}\nPARAMETER num_ctx {context}\n")
        done = server.command("create", name, "-f", str(modelfile))
        assert done.returncode == 0, done.stderr

    async def identity() -> tuple[str, str]:
        provider = await OllamaEmbeddings.connect(server.url, name)
        try:
            return provider.model.revision, provider.model.identity
        finally:
            await provider.aclose()

    try:
        create(1024)
        first = asyncio.run(identity())
        create(512)  # the same name, a different model
        second = asyncio.run(identity())
        assert first[0] != second[0]  # the digest is the revision
        assert first[1] != second[1]  # so the identity, which every stored vector carries, differs
        assert asyncio.run(identity()) == second  # and it is stable while the model does not change
    finally:
        server.command("rm", name)


def test_a_server_that_is_killed_gives_a_retryable_error_and_works_again_when_it_is_back(
    server: Server,
) -> None:
    async def scenario() -> None:
        provider = await connect(server.url, connect_timeout=2.0, read_timeout=30.0)
        try:
            texts = ["Mortality fell by 38 percent in the treated group."]
            assert len(await provider.embed(texts, InputKind.DOCUMENT)) == 1
            server.kill()
            with pytest.raises(DependencyUnavailableError):  # a job retries this one
                await provider.embed(texts, InputKind.DOCUMENT)
            server.start()
            await asyncio.sleep(1)
            vectors = await provider.embed(texts, InputKind.DOCUMENT)  # the same call, the same provider
            assert len(vectors) == 1
            assert len(vectors[0]) == provider.model.dimension
        finally:
            await provider.aclose()

    asyncio.run(scenario())
