"""Documents from one directory on this machine.

The directory is the boundary. Identifiers are relative paths, opened one component at a time
without following symbolic links, so neither a crafted identifier nor a link placed inside the
directory, even while it is being read, can reach a file outside it.
"""

import asyncio
import logging
import os
import stat
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath

from rag_engine.engine.core.errors import InvalidInputError, NotFoundError, PayloadTooLargeError
from rag_engine.engine.core.sources import DocumentRef, FetchedDocument

log = logging.getLogger("rag_engine.sources.local")

MEDIA_TYPES = {".pdf": "application/pdf", ".md": "text/markdown", ".txt": "text/plain"}
PDF_SIGNATURE = b"%PDF-"
DEFAULT_MAX_BYTES = 50 * 1024 * 1024
DEFAULT_MAX_DOCUMENTS = 10_000


class LocalFileSource:
    name = "local"

    def __init__(
        self, root: Path, *, max_bytes: int = DEFAULT_MAX_BYTES, max_documents: int = DEFAULT_MAX_DOCUMENTS
    ) -> None:
        self._root = root
        self._max_bytes = max_bytes
        self._max_documents = max_documents

    async def discover(self) -> AsyncIterator[DocumentRef]:
        for ref in await asyncio.to_thread(self._scan):
            yield ref

    async def fetch(self, external_id: str) -> FetchedDocument:
        parts = _safe_parts(external_id)
        observed_at = datetime.now(UTC)
        content = await asyncio.to_thread(self._read, parts)
        media_type = MEDIA_TYPES[PurePosixPath(external_id).suffix.lower()]
        if media_type == "application/pdf" and not content.startswith(PDF_SIGNATURE):
            raise InvalidInputError("the file is not a PDF")
        return FetchedDocument(_ref(external_id, media_type), content, observed_at)

    def _scan(self) -> list[DocumentRef]:
        if not self._root.is_dir():
            raise NotFoundError("the source directory does not exist")
        found: list[str] = []
        skipped = 0
        for directory, folders, files in os.walk(self._root, followlinks=False, onerror=_raise):
            folders[:] = [name for name in folders if not name.startswith(".")]
            for name in files:
                path = Path(directory) / name
                if name.startswith(".") or path.suffix.lower() not in MEDIA_TYPES:
                    continue
                details = path.lstat()
                if not stat.S_ISREG(details.st_mode) or details.st_size > self._max_bytes:
                    skipped += 1
                    continue
                found.append(path.relative_to(self._root).as_posix())
                if len(found) > self._max_documents:
                    # A partial list would look like deletions to whoever compares lists.
                    raise PayloadTooLargeError(f"the directory holds more than {self._max_documents} files")
        if skipped:
            log.warning("skipped links, special or oversized files", extra={"count": skipped})
        return [_ref(name, MEDIA_TYPES[PurePosixPath(name).suffix.lower()]) for name in sorted(found)]

    def _read(self, parts: tuple[str, ...]) -> bytes:
        descriptor = self._open(parts)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise InvalidInputError("not a regular file")
            with os.fdopen(descriptor, "rb", closefd=False) as stream:
                content = stream.read(self._max_bytes + 1)  # the size can change after any check
        finally:
            os.close(descriptor)
        if len(content) > self._max_bytes:
            raise PayloadTooLargeError(f"the file exceeds {self._max_bytes} bytes")
        return content

    def _open(self, parts: tuple[str, ...]) -> int:
        flags = os.O_RDONLY | os.O_NOFOLLOW
        try:
            current = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                for folder in parts[:-1]:
                    deeper = os.open(folder, flags | os.O_DIRECTORY, dir_fd=current)
                    os.close(current)
                    current = deeper
                # Non-blocking, so that opening a named pipe cannot hang.
                return os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=current)
            finally:
                os.close(current)
        except OSError as error:  # missing, a link, or not readable: all the same to a caller
            raise NotFoundError("document not found") from error


def _safe_parts(external_id: str) -> tuple[str, ...]:
    """Split an identifier, refusing anything that is not a plain relative path to a document."""
    parts = tuple(external_id.split("/"))
    if "\0" in external_id or any(not part or part.startswith(".") for part in parts):
        raise InvalidInputError("not a document identifier")
    if PurePosixPath(parts[-1]).suffix.lower() not in MEDIA_TYPES:
        raise InvalidInputError("unsupported file type")
    return parts


def _ref(external_id: str, media_type: str) -> DocumentRef:
    return DocumentRef(external_id, PurePosixPath(external_id).stem, media_type)


def _raise(error: OSError) -> None:
    raise error  # an unreadable folder must not look like an empty one
