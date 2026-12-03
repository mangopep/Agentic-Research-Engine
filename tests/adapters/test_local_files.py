"""The local directory source, against a real file system."""

import asyncio
import hashlib
import os
from pathlib import Path

import pytest

from rag_engine.adapters.local_files import LocalFileSource
from rag_engine.engine.core.errors import InvalidInputError, NotFoundError, PayloadTooLargeError
from rag_engine.engine.core.sources import DocumentRef, DocumentSource, FetchedDocument


@pytest.fixture
def root(tmp_path: Path) -> Path:
    directory = tmp_path / "documents"
    (directory / "nested").mkdir(parents=True)
    (directory / "b.txt").write_text("second")
    (directory / "nested" / "a.md").write_text("# first")
    (directory / "paper.PDF").write_bytes(b"%PDF-1.7 body")
    (tmp_path / "secret.txt").write_text("outside")
    return directory


def discover(source: DocumentSource) -> list[DocumentRef]:
    async def collect() -> list[DocumentRef]:
        return [ref async for ref in source.discover()]

    return asyncio.run(collect())


def fetch(source: DocumentSource, external_id: str) -> FetchedDocument:
    return asyncio.run(source.fetch(external_id))


def test_lists_supported_files_in_a_stable_order(root: Path) -> None:
    (root / "image.png").write_bytes(b"x")
    (root / ".hidden.txt").write_text("x")
    (root / ".git").mkdir()
    (root / ".git" / "config.txt").write_text("x")
    assert [ref.external_id for ref in discover(LocalFileSource(root))] == [
        "b.txt",
        "nested/a.md",
        "paper.PDF",
    ]


def test_fetches_content_with_its_identity(root: Path) -> None:
    document = fetch(LocalFileSource(root), "nested/a.md")
    assert document.content == b"# first"
    assert document.content_hash == hashlib.sha256(b"# first").hexdigest()
    assert document.ref == DocumentRef("nested/a.md", "a", "text/markdown")
    assert document.observed_at.tzinfo is not None


@pytest.mark.parametrize(
    "external_id",
    [
        "../secret.txt",
        "/etc/passwd.txt",
        "nested/../../secret.txt",
        "",
        "nested//a.md",
        ".hidden.txt",
        "b.txt\0.md",
        "b.exe",
    ],
)
def test_refuses_identifiers_that_are_not_plain_document_paths(root: Path, external_id: str) -> None:
    with pytest.raises(InvalidInputError):
        fetch(LocalFileSource(root), external_id)


def test_links_are_neither_listed_nor_followed(root: Path) -> None:
    (root / "link.txt").symlink_to(root.parent / "secret.txt")
    (root / "outside").symlink_to(root.parent, target_is_directory=True)
    source = LocalFileSource(root)
    listed = [ref.external_id for ref in discover(source)]
    assert "link.txt" not in listed
    assert not any(name.startswith("outside/") for name in listed)
    for external_id in ("link.txt", "outside/secret.txt"):
        with pytest.raises(NotFoundError):
            fetch(source, external_id)


def test_a_named_pipe_does_not_hang_the_reader(root: Path) -> None:
    os.mkfifo(root / "pipe.txt")
    source = LocalFileSource(root)
    assert "pipe.txt" not in [ref.external_id for ref in discover(source)]
    with pytest.raises(InvalidInputError):
        fetch(source, "pipe.txt")


def test_size_is_limited(root: Path) -> None:
    source = LocalFileSource(root, max_bytes=6)
    assert [ref.external_id for ref in discover(source)] == ["b.txt"]
    with pytest.raises(PayloadTooLargeError):
        fetch(source, "nested/a.md")


def test_too_many_files_fail_instead_of_listing_a_part(root: Path) -> None:
    with pytest.raises(PayloadTooLargeError):
        discover(LocalFileSource(root, max_documents=2))


def test_a_file_named_pdf_must_be_a_pdf(root: Path) -> None:
    (root / "fake.pdf").write_text("<html>")
    with pytest.raises(InvalidInputError):
        fetch(LocalFileSource(root), "fake.pdf")


def test_missing_things_are_reported(root: Path) -> None:
    with pytest.raises(NotFoundError):
        fetch(LocalFileSource(root), "gone.txt")
    with pytest.raises(NotFoundError):
        discover(LocalFileSource(root / "gone"))


def test_an_unreadable_folder_is_an_error_not_an_empty_one(root: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root can read everything")
    (root / "nested").chmod(0)
    try:
        with pytest.raises(PermissionError):
            discover(LocalFileSource(root))
    finally:
        (root / "nested").chmod(0o755)
