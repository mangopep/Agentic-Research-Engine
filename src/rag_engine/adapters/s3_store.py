"""Object storage over the S3 API: SeaweedFS locally; other S3 services are untested.

The client library blocks, so calls run in threads, a bounded number at a time. Uploads are
buffered to a temporary file to learn their digest, and downloads are streamed. Neither holds a
whole object in memory.
"""

import asyncio
import hashlib
import tempfile
from collections.abc import AsyncGenerator, AsyncIterable, Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager, suppress
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import boto3
from boto3.exceptions import S3UploadFailedError
from boto3.s3.transfer import TransferConfig
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from rag_engine.engine.core.errors import (
    DependencyFailedError,
    DependencyUnavailableError,
    EngineError,
    IntegrityError,
    InvalidInputError,
    NotFoundError,
    PayloadTooLargeError,
    PermissionDeniedError,
    StorageCapacityError,
)
from rag_engine.engine.core.storage import Capacity, ObjectRef, StoredObject, check_trust_group

CHUNK = 1024 * 1024
PART = 8 * CHUNK
ENCRYPTION = "AES256"  # server-side encryption, asked for on every upload
IN_MEMORY = CHUNK  # larger uploads spill to disk
_MISSING = {"404", "NoSuchKey", "NoSuchBucket", "NoSuchUpload", "NotFound"}
_BUSY = {"RequestTimeout", "SlowDown", "Throttling", "RequestTimeTooSkewed"}
_REFUSED = {"403", "AccessDenied", "InvalidAccessKeyId", "SignatureDoesNotMatch"}


class S3ObjectStore:
    name = "storage"

    def __init__(
        self,
        *,
        endpoint: str,
        bucket: str,
        access_key: str,
        secret_key: str,
        max_bytes: int = 100 * CHUNK,
        timeout: float = 10,
        max_attempts: int = 3,
        concurrency: int = 4,
        on_retry: Callable[[], None] = lambda: None,
        ca_file: Path | None = None,
        group: str | None = None,
        capacity: Callable[[], Awaitable[Capacity | None]] | None = None,
    ) -> None:
        self._capacity = capacity
        self._bucket = bucket
        # A trust group's objects live under its name, which is what its key is limited to.
        self._prefix = f"{check_trust_group(group)}/" if group is not None else ""
        self._max_bytes = max_bytes
        self._slots = asyncio.Semaphore(concurrency)
        self._client: Any = boto3.session.Session().client(
            "s3",
            endpoint_url=endpoint,
            verify=str(ca_file) if ca_file else True,  # certificates are always verified
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
            region_name="us-east-1",
            config=Config(
                connect_timeout=timeout,
                read_timeout=timeout,
                retries={"total_max_attempts": max_attempts, "mode": "standard"},
                max_pool_connections=concurrency * 2,
                s3={"addressing_style": "path"},
                # Integrity is checked against the digest in the name, which every service supports.
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

        def count_retry(request: Any, **_: Any) -> None:
            # Every attempt passes here; the header says which attempt it is.
            attempt = request.headers.get("amz-sdk-request", b"")
            text = attempt.decode() if isinstance(attempt, bytes) else attempt
            if text and not text.startswith("attempt=1"):
                on_retry()

        self._client.meta.events.register("before-send.s3", count_retry)
        self._transfer = TransferConfig(multipart_threshold=PART, multipart_chunksize=PART, max_concurrency=2)
        # The library otherwise holds up to ten parts per upload in memory.
        self._transfer.max_in_memory_upload_chunks = 2

    async def open(self) -> None:
        """Nothing to do: connections are made when first needed."""

    async def check(self) -> None:
        """Raise DependencyUnavailableError unless the bucket answers to these credentials."""
        try:
            if self._prefix:  # a group's key may not ask about the whole bucket
                await self._call(
                    self._client.list_objects_v2, Bucket=self._bucket, Prefix=self._prefix, MaxKeys=1
                )
            else:
                await self._head_bucket()
        except EngineError as error:
            # A wrong key, a missing bucket or a skewed clock all mean the store cannot be used.
            raise DependencyUnavailableError(f"object storage check failed: {error.detail}") from error

    async def _head_bucket(self) -> None:
        await self._call(self._client.head_bucket, Bucket=self._bucket)

    async def close(self) -> None:
        await asyncio.to_thread(self._client.close)

    async def create_bucket(self) -> None:
        """For setup, with credentials allowed to administer. Safe to repeat."""
        try:
            await self._head_bucket()
        except NotFoundError:
            await self._call(self._client.create_bucket, Bucket=self._bucket)
        # So that objects written by any other client are encrypted too.
        rule = {"ApplyServerSideEncryptionByDefault": {"SSEAlgorithm": ENCRYPTION}}
        await self._call(
            self._client.put_bucket_encryption,
            Bucket=self._bucket,
            ServerSideEncryptionConfiguration={"Rules": [rule]},
        )

    def _key(self, ref: ObjectRef) -> str:
        return self._prefix + ref.key

    async def put(
        self,
        collection_id: UUID,
        content: AsyncIterable[bytes],
        on_digest: Callable[[ObjectRef], Awaitable[None]] | None = None,
    ) -> StoredObject:
        digest = hashlib.sha256()
        size = 0
        with tempfile.SpooledTemporaryFile(max_size=IN_MEMORY) as spool:
            async for piece in content:
                size += len(piece)
                if size > self._max_bytes:
                    raise PayloadTooLargeError(f"the object exceeds {self._max_bytes} bytes")
                digest.update(piece)
                await _in_thread(spool.write, piece)
            spool.seek(0)
            ref = ObjectRef(collection_id, digest.hexdigest())
            if on_digest is not None:
                await on_digest(ref)
            # Written even if present: this refreshes its age and repairs a damaged copy.
            # The library aborts a multipart upload that fails.
            try:
                await self._call(
                    self._client.upload_fileobj,
                    spool,
                    self._bucket,
                    self._key(ref),
                    ExtraArgs={"ServerSideEncryption": ENCRYPTION},
                    Config=self._transfer,
                )
            except DependencyUnavailableError as error:
                await self._explain_refusal(error)
                raise
        head = await self._call(self._client.head_object, Bucket=self._bucket, Key=self._key(ref))
        if head.get("ServerSideEncryption") != ENCRYPTION:
            raise IntegrityError("the store did not encrypt the object")
        stored = StoredObject(ref, head["ContentLength"], head["LastModified"])
        if stored.size != size:
            raise IntegrityError("the stored object does not have the uploaded size")
        return stored

    async def _explain_refusal(self, error: DependencyUnavailableError) -> None:
        """A write the store refused is a full store, not an outage, if it cannot add a volume.

        The store gives the same answer for both, and being at its volume limit does not by itself
        mean writes fail, so this is asked only after a write has failed (after the client's own
        retries). Without readable metrics the failure stays what it looked like: temporary.
        """
        if self._capacity is None:
            return
        capacity = await self._capacity()
        if capacity and capacity.at_limit:
            raise StorageCapacityError(
                f"object storage is full ({capacity.volumes} of {capacity.max_volumes} volumes in use)"
            ) from error

    async def get(self, ref: ObjectRef) -> AsyncGenerator[bytes, None]:
        response = await self._call(
            self._client.get_object, Bucket=self._bucket, Key=self._key(ref), _abandon=_close_body
        )
        body = response["Body"]
        digest = hashlib.sha256()
        try:
            while True:
                with _translated():
                    # Awaited to the end even if cancelled, so the body is not closed mid-read.
                    piece = await _in_thread(body.read, CHUNK)
                if not piece:
                    break
                digest.update(piece)
                yield piece
        finally:
            body.close()
        if digest.hexdigest() != ref.sha256:
            raise IntegrityError("the stored content does not match its digest")

    async def stat(self, ref: ObjectRef) -> StoredObject | None:
        try:
            head = await self._call(self._client.head_object, Bucket=self._bucket, Key=self._key(ref))
        except NotFoundError:
            return None
        return StoredObject(ref, head["ContentLength"], head["LastModified"])

    async def delete(self, ref: ObjectRef) -> None:
        await self._call(self._client.delete_object, Bucket=self._bucket, Key=self._key(ref))

    async def delete_many(self, refs: Sequence[ObjectRef]) -> None:
        for start in range(0, len(refs), 1000):  # the most a batch may hold
            batch = [{"Key": self._key(ref)} for ref in refs[start : start + 1000]]
            answer = await self._call(
                self._client.delete_objects, Bucket=self._bucket, Delete={"Objects": batch, "Quiet": True}
            )
            # A batch answers 200 and reports each refused key inside the answer.
            if errors := answer.get("Errors"):
                codes = {str(error.get("Code")) for error in errors}
                if codes & _REFUSED:
                    raise PermissionDeniedError("object storage refused the request")
                raise DependencyFailedError("object storage could not delete every object")

    async def list(self, collection_id: UUID) -> AsyncGenerator[StoredObject, None]:
        arguments: dict[str, Any] = {"Bucket": self._bucket, "Prefix": f"{self._prefix}{collection_id}/"}
        while True:
            page = await self._call(self._client.list_objects_v2, **arguments)
            for item in page.get("Contents", []):
                name = item["Key"].removeprefix(arguments["Prefix"])
                with suppress(InvalidInputError):  # not written by us, so not ours to manage
                    yield StoredObject(ObjectRef(collection_id, name), item["Size"], item["LastModified"])
            if not page.get("IsTruncated"):
                return
            arguments["ContinuationToken"] = page["NextContinuationToken"]

    async def discard_partial_uploads(self, collection_id: UUID, before: datetime) -> int:
        """Remove unfinished uploads started before the given time, left by a killed process."""
        arguments: dict[str, Any] = {"Bucket": self._bucket, "Prefix": f"{self._prefix}{collection_id}/"}
        discarded = 0
        while True:
            page = await self._call(self._client.list_multipart_uploads, **arguments)
            for upload in page.get("Uploads", []):
                if upload["Initiated"] < before:
                    with suppress(NotFoundError):  # finished or removed meanwhile
                        await self._call(
                            self._client.abort_multipart_upload,
                            Bucket=self._bucket,
                            Key=upload["Key"],
                            UploadId=upload["UploadId"],
                        )
                        discarded += 1
            if not page.get("IsTruncated"):
                return discarded
            arguments["KeyMarker"] = page["NextKeyMarker"]
            arguments["UploadIdMarker"] = page["NextUploadIdMarker"]

    async def _call(
        self,
        function: Callable[..., Any],
        *arguments: Any,
        _abandon: Callable[[Any], None] = lambda result: None,
        **options: Any,
    ) -> Any:
        async with self._slots:
            with _translated():
                return await _in_thread(function, *arguments, _abandon=_abandon, **options)


async def _in_thread(
    function: Callable[..., Any],
    *arguments: Any,
    _abandon: Callable[[Any], None] = lambda result: None,
    **options: Any,
) -> Any:
    """Run a blocking call. A thread cannot be stopped, so on cancellation wait for it, within
    its own timeouts, before letting go of anything it is using; repeated cancellation included."""
    work = asyncio.ensure_future(asyncio.to_thread(function, *arguments, **options))
    try:
        return await asyncio.shield(work)
    except asyncio.CancelledError:
        while not work.done():
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.shield(work)
        if not work.cancelled() and work.exception() is None:
            _abandon(work.result())
        raise


def _close_body(response: Any) -> None:
    response["Body"].close()


@contextmanager
def _translated() -> Iterator[None]:
    """Turn library errors into engine errors. Messages carry no address or credential."""
    try:
        yield
    except ClientError as error:
        code = str(error.response.get("Error", {}).get("Code", ""))
        if code in _MISSING:
            raise NotFoundError("object not found") from error
        if code in _REFUSED:
            raise PermissionDeniedError("object storage refused the request") from error
        status = error.response.get("ResponseMetadata", {}).get("HTTPStatusCode", 500)
        if status >= 500 or status == 429 or code in _BUSY:
            raise DependencyUnavailableError("object storage failed") from error
        raise DependencyFailedError("object storage rejected the request") from error
    except (BotoCoreError, S3UploadFailedError, OSError) as error:
        raise DependencyUnavailableError("object storage is unavailable") from error
