"""Object storage against a real SeaweedFS and PostgreSQL.

Its own Compose project and ports. The volumes it creates are removed afterwards.
Run with `make test-stack`.
"""

import asyncio
import contextlib
import hashlib
import os
import ssl
import subprocess
import sys
import time
import tracemalloc
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.parsers import ResponseParserError

import trust_groups
from local_secrets import create
from rag_engine.adapters.postgres import Database, DocumentStore
from rag_engine.adapters.postgres.migrate import migrate
from rag_engine.adapters.s3_store import S3ObjectStore
from rag_engine.apps.config import Settings
from rag_engine.apps.storage import GroupStores
from rag_engine.engine.core import errors
from rag_engine.engine.core.documents import NewVersion
from rag_engine.engine.core.storage import ObjectRef, ObjectStore, StoreRole
from rag_engine.engine.services.vault import DocumentVault

pytestmark = pytest.mark.stack

ROOT = Path(__file__).resolve().parents[2]
PROJECT = "rag-engine-storage-test"
S3_PORT, DATABASE_PORT = 38333, 35433
ENDPOINT = f"https://127.0.0.1:{S3_PORT}"
BUCKET = "rag-documents"
MIB = 1024 * 1024
# Set before measuring: moving a 200 MiB object may add this much Python memory.
MEMORY_LIMIT = 80 * MIB
COMPOSE = (
    "docker",
    "compose",
    f"--project-name={PROJECT}",
    "--file=compose.yaml",
    "--file=tests/integration/compose.test.yaml",
    "--profile=app",
)


class Services:
    def __init__(self, directory: Path) -> None:
        create(directory)
        for group in ("red", "redder"):  # one name begins with the other
            trust_groups.add(directory, group)
        self.directory = directory
        self.environment = os.environ | {
            "COMPOSE_SECRETS_DIR": str(directory),
            "RAG_S3_PUBLISHED_PORT": str(S3_PORT),
            "RAG_POSTGRES_PUBLISHED_PORT": str(DATABASE_PORT),
        }

    def secret(self, name: str) -> str:
        return (self.directory / name).read_text()

    def compose(self, *arguments: str, expect: tuple[int, ...] = (0,)) -> str:
        done = subprocess.run(
            [*COMPOSE, *arguments],
            cwd=ROOT,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=600,
        )
        assert done.returncode in expect, done.stderr
        return done.stdout

    def store(self, **changes: Any) -> S3ObjectStore:
        """The default store belongs to the group `red`: no store has a bucket-wide key."""
        options: dict[str, Any] = {
            "endpoint": ENDPOINT,
            "bucket": BUCKET,
            "access_key": "red-rw",
            "secret_key": (self.directory / "groups" / "rw" / "red").read_text(),
            "group": "red",
            "max_bytes": 300 * MIB,
            "timeout": 10,
            "ca_file": self.directory / "objectstore_ca",
        }
        return S3ObjectStore(**(options | changes))

    def group_store(self, group: str, role: str = "rw") -> S3ObjectStore:
        secret = (self.directory / "groups" / role / group).read_text()
        return self.store(access_key=f"{group}-{role}", secret_key=secret, group=group)

    def settings(self) -> Settings:
        return Settings(
            environment="test",
            s3_endpoint=ENDPOINT,
            s3_bucket=BUCKET,
            s3_ca_file=self.directory / "objectstore_ca",
            s3_group_keys_dir=self.directory / "groups",
        )

    def stores(self, documents: DocumentStore, **options: Any) -> GroupStores:
        """What the application uses: a store for each collection's group, from its key files."""
        return GroupStores(self.settings(), documents, **options)

    def admin(self) -> S3ObjectStore:
        return self.store(access_key="rag-admin", secret_key=self.secret("rag_s3_admin_secret_key"))

    def database(self) -> dict[str, Any]:
        return {
            "host": "127.0.0.1",
            "port": DATABASE_PORT,
            "database": "rag",
            "user": "rag",
            "password": self.secret("rag_database_password"),
        }


@pytest.fixture(scope="module")
def services(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Services]:
    running = Services(tmp_path_factory.mktemp("storage") / "secrets")
    try:
        running.compose(
            "up", "--detach", "--build", "--wait", "--wait-timeout=180", "postgres", "objectstore"
        )
        asyncio.run(migrate(**running.database()))
        wait_until(lambda: asyncio.run(running.admin().create_bucket()))
        yield running
    finally:
        running.compose("down", "--volumes", "--timeout=30")  # only what this project created


def wait_until(action: Callable[[], object], seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while True:
        try:
            action()
        except (errors.EngineError, OSError):
            if time.monotonic() > deadline:
                raise
            time.sleep(1)
        else:
            return


async def pieces(data: bytes, size: int = 64 * 1024) -> AsyncIterator[bytes]:
    for start in range(0, len(data), size):
        yield data[start : start + size]


async def read(store: ObjectStore, ref: ObjectRef) -> bytes:
    return b"".join([piece async for piece in store.get(ref)])


def run(work: Awaitable[Any]) -> Any:
    async def main() -> Any:
        return await work

    return asyncio.run(main())


def test_round_trip_for_empty_small_and_multipart_objects(services: Services) -> None:
    async def scenario() -> None:
        store, collection = services.store(), uuid4()
        for data in (b"", b"\x00\xff binary", os.urandom(20 * MIB + 7)):
            stored = await store.put(collection, pieces(data))
            assert stored.ref.sha256 == hashlib.sha256(data).hexdigest()
            assert stored.size == len(data)
            assert await read(store, stored.ref) == data
        listed = [item async for item in store.list(collection)]
        assert len(listed) == 3
        await store.delete(listed[0].ref)
        await store.delete(listed[0].ref)  # deleting again succeeds
        assert await store.stat(listed[0].ref) is None
        with pytest.raises(errors.NotFoundError):
            await read(store, listed[0].ref)

    run(scenario())


def test_repeated_and_concurrent_uploads_leave_one_intact_object(services: Services) -> None:
    async def scenario() -> None:
        store, collection, data = services.store(), uuid4(), os.urandom(9 * MIB)
        results = await asyncio.gather(*(store.put(collection, pieces(data)) for _ in range(8)))
        assert len({r.ref for r in results}) == 1
        assert [i.ref async for i in store.list(collection)] == [results[0].ref]
        copies = await asyncio.gather(*(read(store, results[0].ref) for _ in range(8)))
        assert all(copy == data for copy in copies)

    run(scenario())


def test_damaged_content_is_detected_and_repaired_by_storing_again(services: Services) -> None:
    async def scenario() -> None:
        store, collection = services.store(), uuid4()
        stored = await store.put(collection, pieces(b"the real content"))
        store._client.put_object(Bucket=BUCKET, Key=store._key(stored.ref), Body=b"something else!!")
        with pytest.raises(errors.IntegrityError):
            await read(store, stored.ref)
        await store.put(collection, pieces(b"the real content"))
        assert await read(store, stored.ref) == b"the real content"

    run(scenario())


def test_interrupted_cancelled_and_oversized_uploads_leave_nothing(services: Services) -> None:
    async def scenario() -> None:
        store, collection = services.store(max_bytes=12 * MIB), uuid4()

        async def breaks() -> AsyncIterator[bytes]:
            yield os.urandom(9 * MIB)
            raise ConnectionResetError("source went away")

        async def stalls() -> AsyncIterator[bytes]:
            yield os.urandom(MIB)
            await asyncio.sleep(60)

        with pytest.raises(ConnectionResetError):
            await store.put(collection, breaks())
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.5):
                await store.put(collection, stalls())
        with pytest.raises(errors.PayloadTooLargeError):
            await store.put(collection, pieces(os.urandom(13 * MIB), MIB))
        assert [i async for i in store.list(collection)] == []

    run(scenario())


def test_a_process_killed_while_uploading_leaves_no_object_and_its_parts_are_freed(
    services: Services,
) -> None:
    collection = uuid4()
    program = f"""
import asyncio, os, pathlib, uuid
from rag_engine.adapters.s3_store import S3ObjectStore
async def main():
    store = S3ObjectStore(endpoint={ENDPOINT!r}, bucket={BUCKET!r}, access_key="red-rw",
                          secret_key=os.environ["KEY"], max_bytes=2**30, group="red",
                          ca_file=pathlib.Path(os.environ["CA"]))
    async def content():
        for _ in range(300):
            yield os.urandom(1024 * 1024)
    await store.put(uuid.UUID({str(collection)!r}), content())
asyncio.run(main())
"""
    store = services.store()

    def unfinished() -> list[Any]:
        found = store._client.list_multipart_uploads(Bucket=BUCKET, Prefix=f"red/{collection}/")
        return list(found.get("Uploads", []))

    with subprocess.Popen(
        [sys.executable, "-c", program],
        env=os.environ
        | {
            "KEY": (services.directory / "groups" / "rw" / "red").read_text(),
            "CA": str(services.directory / "objectstore_ca"),
        },
    ) as child:
        deadline = time.monotonic() + 60
        while not unfinished():  # kill only once an upload is under way on the server
            assert child.poll() is None, "the upload finished or failed before it could be killed"
            assert time.monotonic() < deadline
            time.sleep(0.01)
        child.kill()

    async def listed() -> list[Any]:
        return [item async for item in store.list(collection)]

    assert run(listed()) == []
    assert unfinished()
    assert run(store.discard_partial_uploads(collection, datetime.now(UTC) - timedelta(hours=1))) == 0
    assert run(store.discard_partial_uploads(collection, datetime.now(UTC) + timedelta(hours=1))) >= 1
    assert unfinished() == []


def test_large_objects_are_streamed_in_bounded_memory(services: Services) -> None:
    async def scenario() -> None:
        store, collection = services.store(), uuid4()
        block = os.urandom(MIB)

        async def content() -> AsyncIterator[bytes]:
            for _ in range(200):
                yield block

        tracemalloc.start()
        stored = await store.put(collection, content())
        received = 0
        async for piece in store.get(stored.ref):
            received += len(piece)
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
        assert received == 200 * MIB
        assert peak < MEMORY_LIMIT, f"peak {peak / MIB:.0f} MiB"
        await store.delete(stored.ref)

    run(scenario())


def test_access_is_limited_to_what_the_engine_needs(services: Services) -> None:
    async def scenario() -> None:
        for wrong in (services.store(secret_key="x" * 32), services.store(access_key="nobody")):
            with pytest.raises(errors.DependencyUnavailableError):
                await wrong.check()
            with pytest.raises(errors.PermissionDeniedError):
                await wrong.stat(ObjectRef(uuid4(), "a" * 64))
        engine, admin = services.store(), services.admin()
        await admin._call(admin._client.create_bucket, Bucket="someone-elses")
        await admin._call(admin._client.put_object, Bucket="someone-elses", Key="k", Body=b"private")
        other = services.store(bucket="someone-elses")
        client = engine._client
        refused: tuple[Callable[[], Awaitable[Any]], ...] = (
            lambda: other._call(other._client.get_object, Bucket="someone-elses", Key="k"),
            lambda: other._call(other._client.list_objects_v2, Bucket="someone-elses"),
            lambda: other._call(other._client.put_object, Bucket="someone-elses", Key="w", Body=b"x"),
            lambda: engine._call(
                client.copy_object,
                Bucket=BUCKET,
                Key="taken",
                CopySource={"Bucket": "someone-elses", "Key": "k"},
            ),
            lambda: engine._call(client.create_bucket, Bucket="new-bucket"),
            lambda: engine._call(client.delete_bucket, Bucket=BUCKET),
            lambda: engine._call(client.put_bucket_policy, Bucket=BUCKET, Policy="{}"),
            lambda: engine._call(client.put_bucket_acl, Bucket=BUCKET, ACL="public-read"),
            lambda: engine._call(
                client.put_bucket_versioning,
                Bucket=BUCKET,
                VersioningConfiguration={"Status": "Enabled"},
            ),
        )
        for forbidden in refused:
            with pytest.raises(errors.PermissionDeniedError):
                await forbidden()
        # A group's key is not even allowed to ask for the bucket policy.
        with pytest.raises(ClientError, match="AccessDenied"):
            client.get_bucket_policy(Bucket=BUCKET)
        assert client.list_buckets()["Buckets"] == []  # it cannot even see the bucket's name
        await engine.check()

    run(scenario())


def status(
    services: Services, url: str, data: bytes | None = None, headers: dict[str, str] | None = None
) -> int:
    trust = ssl.create_default_context(cafile=services.directory / "objectstore_ca")
    request = urllib.request.Request(url, data=data, headers=headers or {})  # noqa: S310  fixed local URL
    try:
        with urllib.request.urlopen(request, timeout=10, context=trust) as response:  # noqa: S310
            return int(response.status)
    except urllib.error.HTTPError as error:
        return error.code


def test_features_named_in_open_advisories_are_closed(services: Services) -> None:
    """Anonymous access, token issuing and the table catalog; see docs/adr/0010-object-storage.md."""
    assert status(services, f"{ENDPOINT}/") == 403
    assert status(services, f"{ENDPOINT}/{BUCKET}") == 403
    sts = b"Action=AssumeRole&Version=2011-06-15&RoleArn=arn:aws:iam::0:role/x&RoleSessionName=x"
    assert status(services, f"{ENDPOINT}/", sts, {"Content-Type": "application/x-www-form-urlencoded"}) >= 400
    tables = {"X-Amz-Target": "S3Tables.ListTableBuckets", "Content-Type": "application/x-amz-json-1.1"}
    assert status(services, f"{ENDPOINT}/", b"{}", tables) in {401, 403, 404, 405, 501}
    assert status(services, f"{ENDPOINT}/buckets") in {401, 403, 404}
    engine = services.store()
    with pytest.raises(ClientError):
        engine._client.get_object_lock_configuration(Bucket=BUCKET)


def test_only_the_s3_ports_listen_beyond_the_container_and_nothing_runs_as_root(services: Services) -> None:
    # The kernel's own table of listeners, read inside the container. A line is `sl local rem state ...`,
    # state 0A is listening, and an address is hexadecimal, each four bytes reversed (127.0.0.1 is 0100007F).
    listening = services.compose("exec", "-T", "objectstore", "cat", "/proc/net/tcp", "/proc/net/tcp6")
    mapped = "0000000000000000FFFF0000"  # an IPv4 address seen on an IPv6 socket

    def loopback(address: str) -> bool:
        if len(address) == 8:
            return address.endswith("7F")  # 127.x.y.z
        return address == "00000000000000000000000001000000" or (
            address.startswith(mapped) and address.endswith("7F")
        )

    exposed = set()
    for line in listening.splitlines():
        fields = line.split()
        if len(fields) >= 4 and fields[3] == "0A":
            address, port = fields[1].rsplit(":", 1)
            if not loopback(address):
                exposed.add(str(int(port, 16)))
    # S3, its gRPC port (which requires the signing key), and the metrics the application reads to
    # tell a full store from an outage. The metrics port is never published and carries no secret.
    assert exposed == {"8333", "18333", "9327"}
    assert services.compose("port", "objectstore", "9327", expect=(0, 1)).strip() == ""
    request = "exec 3<>/dev/tcp/127.0.0.1/9327; printf 'GET /metrics HTTP/1.0\\r\\n\\r\\n' >&3; cat <&3"
    metrics = services.compose("exec", "-T", "objectstore", "bash", "-c", request)
    assert "rag_" in metrics or "SeaweedFS" in metrics or "# HELP" in metrics, "no metrics were served"
    for name in ("rag_s3_admin_secret_key", "objectstore_signing_key", "objectstore_encryption_key"):
        assert services.secret(name) not in metrics
    for role in ("rw", "maint", "ro"):
        assert (services.directory / "groups" / role / "red").read_text() not in metrics
    assert services.compose("exec", "-T", "objectstore", "id", "-u").strip() == "10002"
    search = "find / -xdev -type f -perm /6000 2>/dev/null; true"
    assert services.compose("exec", "-T", "objectstore", "sh", "-c", search) == ""
    logs = services.compose("logs", "--no-color", "objectstore")
    for name in ("rag_s3_admin_secret_key", "objectstore_signing_key"):
        assert services.secret(name) not in logs
    for role in ("rw", "maint", "ro"):
        assert (services.directory / "groups" / role / "red").read_text() not in logs


def test_an_outage_fails_in_bounded_time_and_content_survives_a_restart(services: Services) -> None:
    async def put(data: bytes) -> ObjectRef:
        return (await services.store().put(collection, pieces(data))).ref

    collection = uuid4()
    ref = run(put(b"survives"))
    retries: list[None] = []
    quick = services.store(timeout=1, max_attempts=2, on_retry=lambda: retries.append(None))
    for break_it, mend_it in (("pause", "unpause"), ("stop", "start")):
        services.compose(break_it, "objectstore")
        try:
            retries.clear()
            started = time.monotonic()
            with pytest.raises(errors.DependencyUnavailableError):
                run(quick.check())
            assert time.monotonic() - started < 15
            assert len(retries) == 1  # two attempts were allowed
        finally:
            services.compose(mend_it, "objectstore")
        wait_until(lambda: run(services.store(timeout=2).check()))
        assert run(read(services.store(), ref)) == b"survives"
    services.compose("restart", "--timeout=1", "objectstore")  # an unclean stop
    wait_until(lambda: run(read(services.store(), ref)))
    assert run(read(services.store(), ref)) == b"survives"


def test_storage_and_database_stay_consistent_through_failures(services: Services) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=3)
        await database.open()
        documents = DocumentStore(database)
        store = services.store()
        stores = services.stores(documents)
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "test")
        later = DocumentVault(stores, documents, now=lambda: datetime.now(UTC) + timedelta(days=2))
        vault = DocumentVault(stores, documents)

        def describe(ref: ObjectRef) -> NewVersion:
            return NewVersion(
                collection, "test", "paper", ref.sha256, "p", "c", datetime.now(UTC), object_key=ref.key
            )

        # Saved twice, as a duplicated job would: one document, one object.
        first = await vault.save(collection, pieces(b"kept"), describe)
        again = await vault.save(collection, pieces(b"kept"), describe)
        assert first == again

        # Stored, then recording fails.
        def broken(ref: ObjectRef) -> NewVersion:
            raise errors.DependencyUnavailableError("database is unavailable")

        with pytest.raises(errors.DependencyUnavailableError):
            await vault.save(collection, pieces(b"orphan"), broken)
        assert (await vault.reconcile(collection)).removed == ()  # still within the grace period
        result = await later.reconcile(collection)
        assert (len(result.removed), result.missing) == (1, ())
        assert await read(store, first[0]) == b"kept"

        # The database is down: nothing is stored without a lock.
        services.compose("pause", "postgres")
        try:
            with pytest.raises(errors.DependencyUnavailableError):
                await vault.save(collection, pieces(b"nowhere"), describe)
        finally:
            services.compose("unpause", "postgres")
        for _ in range(30):
            with contextlib.suppress(errors.DependencyUnavailableError):
                await database.check()
                break
            await asyncio.sleep(1)
        assert [i.ref async for i in store.list(collection)] == [first[0]]

        # Reconciliation does not wait for a save in flight and does not queue behind it (ADR 0015; before
        # it, reconciliation was refused for a busy collection). It must still do its work: an old,
        # unrecorded object is removed while the save is in flight, and only that one. The save then
        # completes with its content intact.
        orphan = await store.put(collection, pieces(os.urandom(2048)))
        gate = asyncio.Event()

        async def slow() -> AsyncIterator[bytes]:
            yield b"in flight"
            await gate.wait()

        saving = asyncio.create_task(vault.save(collection, slow(), describe))
        await asyncio.sleep(0.5)
        assert not saving.done()  # the save really is between its steps
        assert (await later.reconcile(collection)).removed == (orphan.ref.key,)
        assert await store.stat(orphan.ref) is None
        gate.set()
        ref, _ = await saving
        assert (await later.reconcile(collection)).removed == ()
        assert await read(store, ref) == b"in flight"

        # A recorded object that has vanished is reported, not hidden.
        await store.delete(ref)
        assert (await later.reconcile(collection)).missing == (ref.key,)
        await stores.close()
        await database.close()

    run(scenario())


def test_a_group_key_cannot_mint_tokens_or_reach_the_table_catalog(services: Services) -> None:
    """GHSA-p983-2j86-34vj needs a session token to exist; GHSA-f27v-hgj3-g9xg a catalog lookup."""
    session = boto3.session.Session(
        aws_access_key_id="red-rw",
        aws_secret_access_key=(services.directory / "groups" / "rw" / "red").read_text(),
        region_name="us-east-1",
    )
    sts: Any = session.client("sts", endpoint_url=ENDPOINT, verify=str(services.directory / "objectstore_ca"))
    role = "arn:aws:iam::000000000000:role/any"
    statuses: list[int] = []
    sts.meta.events.register(
        "before-parse.sts", lambda response_dict, **_: statuses.append(response_dict["status_code"])
    )
    for issue in (
        lambda: sts.assume_role(RoleArn=role, RoleSessionName="probe"),
        sts.get_session_token,
        lambda: sts.get_federation_token(Name="probe"),
    ):
        statuses.clear()
        with pytest.raises(ResponseParserError):  # refused with an empty body: no credentials
            issue()
        assert set(statuses) == {405}
    catalog: Any = session.client(
        "s3tables", endpoint_url=ENDPOINT, verify=str(services.directory / "objectstore_ca")
    )
    answers = []
    for name in (BUCKET, "never-created"):
        with pytest.raises(ClientError) as refused:
            catalog.get_table_bucket(tableBucketARN=f"arn:aws:s3tables:us-east-1:000000000000:bucket/{name}")
        answers.append(refused.value.response["ResponseMetadata"]["HTTPStatusCode"])
    assert answers == [404, 404]  # no table bucket exists, and none can be made:
    with pytest.raises(ClientError, match="AccessDenied"):
        catalog.create_table_bucket(name="probe-tables")


def test_as_many_saves_as_there_are_connections_do_not_starve_each_other(services: Services) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=3)
        await database.open()
        documents = DocumentStore(database)
        vault = DocumentVault(services.stores(documents), documents)
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "test")
        gate = asyncio.Event()

        async def content(number: int) -> AsyncIterator[bytes]:
            yield f"document {number}".encode()
            await gate.wait()  # every save now holds its lock at once

        def describe(ref: ObjectRef) -> NewVersion:
            return NewVersion(
                collection, "test", ref.sha256, ref.sha256, "p", "c", datetime.now(UTC), object_key=ref.key
            )

        saves = [asyncio.create_task(vault.save(collection, content(n), describe)) for n in range(5)]
        await asyncio.sleep(1)
        await database.check()  # other work still gets a connection
        gate.set()
        assert len(await asyncio.gather(*saves)) == 5
        await database.close()

    run(scenario())


def test_losing_the_lock_connection_is_noticed_before_anything_is_deleted(services: Services) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=3)
        await database.open()
        documents = DocumentStore(database)
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        noticed = False
        with contextlib.suppress(errors.DependencyUnavailableError):  # the commit fails as well
            async with documents.collection_lock(collection, exclusive=True) as still_held:
                await still_held()
                async with database.transaction() as connection:
                    assert await connection.fetchval(
                        "SELECT count(pg_terminate_backend(pid)) FROM pg_locks WHERE locktype = 'advisory'"
                    )
                await asyncio.sleep(0.5)
                with pytest.raises(errors.DependencyUnavailableError, match="lock was lost"):
                    await still_held()
                noticed = True
        assert noticed
        await database.close()

    run(scenario())


def test_errors_from_the_content_are_not_blamed_on_the_database(services: Services) -> None:
    async def scenario() -> None:
        database = Database(**services.database(), timeout=3)
        await database.open()
        documents = DocumentStore(database)
        vault = DocumentVault(services.stores(documents), documents)
        collection = await documents.ensure_collection(f"c-{uuid4()}")
        await documents.assign_trust_group(collection, "red", "test")

        async def breaks() -> AsyncIterator[bytes]:
            yield b"partial"
            raise ConnectionResetError("source went away")

        with pytest.raises(ConnectionResetError):
            await vault.save(collection, breaks(), lambda ref: pytest.fail("never reached"))
        await database.close()

    run(scenario())


def test_the_documented_reconcile_command_runs_and_records_its_result(services: Services) -> None:
    services.compose("build", "worker")
    # Exit 2 is right here if an earlier test left a record without content on purpose.
    output = services.compose("run", "--rm", "--no-deps", "reconcile", expect=(0, 2))

    async def latest() -> Any:
        database = Database(**services.database(), timeout=3)
        await database.open()
        found = await DocumentStore(database).latest_reconciliation()
        await database.close()
        return found

    found = run(latest())
    assert found is not None, output
    assert found.failed == 0, output


def test_the_documented_groups_command_assigns_and_shows_a_trust_group(services: Services) -> None:
    """`docker compose run --rm groups assign COLLECTION GROUP --actor NAME`, exactly as the runbook says.

    The arguments given to `run` must be added to the command, not replace it: once they replaced it, the
    container tried to execute the word `assign` and failed, and no test noticed because the tests used
    the code directly."""
    services.compose("build", "worker")

    async def make() -> Any:
        database = Database(**services.database(), timeout=3)
        await database.open()
        collection = await DocumentStore(database).ensure_collection(f"groups-cli-{uuid4()}")
        await database.close()
        return collection

    collection = run(make())
    services.compose("run", "--rm", "--no-deps", "groups", "show", str(collection))
    services.compose(
        "run", "--rm", "--no-deps", "groups", "assign", str(collection), "red", "--actor", "cli-test"
    )
    shown = services.compose("run", "--rm", "--no-deps", "groups", "show", str(collection))
    assert "red" in shown


def test_only_verified_tls_is_accepted(services: Services, tmp_path: Path) -> None:
    other = tmp_path / "other"
    create(other)  # a second, unrelated authority

    async def scenario() -> None:
        await services.store().check()
        for refused in (
            services.store(ca_file=other / "objectstore_ca"),
            services.store(ca_file=None),  # the system's authorities did not issue it
            services.store(endpoint=ENDPOINT.replace("https", "http")),
        ):
            with pytest.raises(errors.DependencyUnavailableError):
                await refused.check()

    run(scenario())


def test_content_is_encrypted_on_the_volume_even_if_the_client_does_not_ask(services: Services) -> None:
    marker = f"PLAINTEXT-MARKER-{uuid4()}".encode()

    async def scenario() -> None:
        store = services.store()
        stored = await store.put(uuid4(), pieces(marker * 3000))
        assert await read(store, stored.ref) == marker * 3000
        key = f"red/{uuid4()}/{'b' * 64}"
        store._client.put_object(Bucket=BUCKET, Key=key, Body=marker * 3000)  # no encryption asked
        assert store._client.head_object(Bucket=BUCKET, Key=key)["ServerSideEncryption"] == "AES256"

    run(scenario())
    found = services.compose(
        "exec", "-T", "objectstore", "sh", "-c", f"grep -rl {marker.decode()} /data /tmp; true"
    )
    assert found == ""


def restart_with(services: Services, name: str, value: str) -> None:
    (services.directory / name).write_text(value)
    services.compose("restart", "--timeout=10", "objectstore")


def restart_store(services: Services, group: str = "red") -> None:
    """Restart the store and wait until it can write: it answers a listing before it can place data."""
    services.compose("restart", "--timeout=10", "objectstore")

    async def write() -> None:
        store = services.group_store(group)
        try:
            await store.put(uuid4(), _content(b"ready"))
        finally:
            await store.close()

    wait_until(lambda: run(write()), seconds=120)


def test_keys_can_be_rotated_and_the_wrong_encryption_key_reveals_nothing(services: Services) -> None:
    async def put() -> ObjectRef:
        return (await services.store().put(collection, pieces(b"rotate me"))).ref

    collection = uuid4()
    ref = run(put())
    old_key = (services.directory / "groups" / "rw" / "red").read_text()
    trust_groups.rotate(services.directory, "red", ("rw",))
    restart_store(services)
    wait_until(lambda: run(services.store().check()))  # reads the new key file
    with pytest.raises(errors.DependencyUnavailableError):
        run(services.store(secret_key=old_key).check())  # the old key no longer works
    assert run(read(services.store(), ref)) == b"rotate me"  # content, and the group, are unchanged

    master = services.secret("objectstore_encryption_key")
    try:
        restart_with(services, "objectstore_encryption_key", "0" * 64)
        wait_until(lambda: run(services.store().check()))
        with pytest.raises(errors.EngineError):
            run(read(services.store(), ref))
    finally:
        restart_with(services, "objectstore_encryption_key", master)
    wait_until(lambda: run(services.store().check()))
    assert run(read(services.store(), ref)) == b"rotate me"


async def _content(data: bytes) -> AsyncIterator[bytes]:
    yield data


def test_a_group_key_reaches_only_its_own_group(services: Services) -> None:
    async def scenario() -> None:
        own, other = services.group_store("red"), services.group_store("redder")
        collection = uuid4()
        data = f"group {collection}".encode()
        await own.check()
        mine = (await own.put(collection, _content(data))).ref
        theirs = (await other.put(collection, _content(data))).ref
        assert [item.ref async for item in own.list(collection)] == [mine]

        # The same key and bucket, pointed at the other group: the store itself must refuse.
        secret = (services.directory / "groups" / "rw" / "red").read_text()
        crossing = services.store(access_key="red-rw", secret_key=secret, group="redder")
        for attempt in (
            crossing.put(collection, _content(b"intruder")),
            crossing.delete(theirs),
            anext(crossing.get(theirs)),
            anext(crossing.list(collection)),
        ):
            with pytest.raises(errors.PermissionDeniedError):
                await attempt
        with pytest.raises((errors.PermissionDeniedError, errors.NotFoundError)):
            assert await crossing.stat(theirs) is None
        with pytest.raises(errors.DependencyUnavailableError):
            await crossing.check()
        assert await other.stat(theirs) is not None

        reader = services.group_store("red", "ro")
        assert b"".join([piece async for piece in reader.get(mine)]) == data
        for change in (reader.put(collection, _content(b"new")), reader.delete(mine)):
            with pytest.raises(errors.PermissionDeniedError):
                await change

        maintenance = services.group_store("red", "maint")
        await maintenance.delete(mine)
        await other.delete(theirs)
        for store in (own, other, crossing, reader, maintenance):
            await store.close()

    asyncio.run(scenario())


# --- Application-level isolation: the stores the application itself uses -------------------


class Flaky:
    """Wraps a store and fails the named operation while armed, as an outage would."""

    def __init__(self, store: Any, fail: str, after: int = 0) -> None:
        self.store, self.fail, self.after = store, fail, after

    def __getattr__(self, name: str) -> Any:
        target = getattr(self.store, name)
        if name != self.fail:
            return target

        async def failing(*arguments: Any, **options: Any) -> Any:
            if self.after > 0:
                self.after -= 1
                return await target(*arguments, **options)
            raise errors.DependencyUnavailableError("injected outage")

        return failing


class FlakyStores(GroupStores):
    """The application's stores, with one group's role failing one operation on demand."""

    arm: tuple[str, StoreRole, str, int] | None = None

    async def for_group(self, group: str, role: StoreRole) -> Any:
        store = await super().for_group(group, role)
        if self.arm and self.arm[:2] == (group, role):
            return Flaky(store, self.arm[2], self.arm[3])
        return store


class Deployment:
    """A database connection and the application's stores, for one scenario."""

    def __init__(self, services: Services, flaky: bool = False) -> None:
        self.services = services
        self.database = Database(**services.database(), timeout=5)
        self.documents = DocumentStore(self.database)
        cls = FlakyStores if flaky else GroupStores
        self.stores: Any = cls(services.settings(), self.documents)
        self.vault = DocumentVault(self.stores, self.documents)
        self.admin = services.admin()

    async def __aenter__(self) -> "Deployment":
        await self.database.open()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.stores.close()
        await self.database.close()
        await self.admin.close()

    async def collection(self, group: str | None) -> UUID:
        collection = await self.documents.ensure_collection(f"c-{uuid4()}")
        if group:
            await self.documents.assign_trust_group(collection, group, "test")
        return collection

    async def save(self, collection: UUID, data: bytes) -> ObjectRef:
        def describe(ref: ObjectRef) -> NewVersion:
            return NewVersion(
                collection, "test", ref.sha256, ref.sha256, "p", "c", datetime.now(UTC), object_key=ref.key
            )

        return (await self.vault.save(collection, pieces(data), describe))[0]

    async def where(self, collection: UUID) -> dict[str, int]:
        """How many objects each group holds for the collection, seen with the administrator's key."""
        client = self.admin._client
        found = {}
        for group in ("red", "redder", "temp"):
            page = await asyncio.to_thread(
                client.list_objects_v2, Bucket=BUCKET, Prefix=f"{group}/{collection}/"
            )
            found[group] = page.get("KeyCount", 0)
        return found

    async def audit(self, collection: UUID) -> list[tuple[str, str, str | None]]:
        async with self.database.transaction() as connection:
            rows = await connection.fetch(
                "SELECT action, trust_group, previous_trust_group FROM storage_audit "
                "WHERE collection_id = $1 ORDER BY id",
                collection,
            )
        return [(r["action"], r["trust_group"], r["previous_trust_group"]) for r in rows]


def test_collections_reach_only_the_group_they_are_assigned(services: Services) -> None:
    async def scenario() -> None:
        async with Deployment(services) as app:
            a, b, unassigned = (
                await app.collection("red"),
                await app.collection("redder"),
                await app.collection(None),
            )
            ref_a, ref_b = await app.save(a, b"alpha"), await app.save(b, b"bravo")
            assert await app.where(a) == {"red": 1, "redder": 0, "temp": 0}
            assert await app.where(b) == {"red": 0, "redder": 1, "temp": 0}

            # No group: nothing is stored, with no fallback to any other key, and no retry.
            with pytest.raises(errors.StorageNotConfiguredError):
                await app.save(unassigned, b"nowhere")
            with pytest.raises(errors.StorageNotConfiguredError):
                await app.vault.require_storage(unassigned)
            assert await app.where(unassigned) == {"red": 0, "redder": 0, "temp": 0}
            # A group without keys cannot be assigned, so a collection cannot reach into it.
            with pytest.raises(errors.StorageNotConfiguredError):
                await app.vault.assign(unassigned, "ghost")
            await app.vault.require_storage(a)

            # The credential the application holds for A's group is refused outside it.
            mine = await app.stores.for_collection(a, StoreRole.READ_WRITE)
            client, theirs = mine._client, f"redder/{b}/{ref_b.sha256}"
            attempts = {
                "get": lambda: client.get_object(Bucket=BUCKET, Key=theirs),
                "head": lambda: client.head_object(Bucket=BUCKET, Key=theirs),
                "delete": lambda: client.delete_object(Bucket=BUCKET, Key=theirs),
                "put": lambda: client.put_object(Bucket=BUCKET, Key=f"redder/{a}/x", Body=b"x"),
                "list their prefix": lambda: client.list_objects_v2(Bucket=BUCKET, Prefix=f"redder/{b}/"),
                "list the bucket": lambda: client.list_objects_v2(Bucket=BUCKET),
                "batch delete": lambda: client.delete_objects(
                    Bucket=BUCKET, Delete={"Objects": [{"Key": theirs}]}
                ),
                "multipart": lambda: client.create_multipart_upload(Bucket=BUCKET, Key=f"redder/{a}/big"),
                "copy out": lambda: client.copy_object(
                    Bucket=BUCKET, Key=f"red/{a}/stolen", CopySource={"Bucket": BUCKET, "Key": theirs}
                ),
                "copy in": lambda: client.copy_object(
                    Bucket=BUCKET,
                    Key=f"redder/{a}/planted",
                    CopySource={"Bucket": BUCKET, "Key": f"red/{a}/{ref_a.sha256}"},
                ),
            }
            for name, attempt in attempts.items():
                status = None
                try:
                    answer = await asyncio.to_thread(attempt)
                except ClientError as refused:
                    status = refused.response["ResponseMetadata"]["HTTPStatusCode"]
                else:
                    # A batch delete answers 200 and refuses each key inside the answer.
                    refused_inside = name == "batch delete" and not answer.get("Deleted")
                    refused_inside = refused_inside and {e["Code"] for e in answer["Errors"]} == {
                        "AccessDenied"
                    }
                    assert refused_inside, f"{name} was allowed: {answer}"
                    status = 403
                assert status == 403, name
            assert await app.where(b) == {"red": 0, "redder": 1, "temp": 0}
            assert await read(await app.stores.for_collection(b, StoreRole.READ_ONLY), ref_b) == b"bravo"

            # Roles: backup can read but not write or delete; reconciliation can delete.
            reader = await app.stores.for_collection(a, StoreRole.READ_ONLY)
            assert await read(reader, ref_a) == b"alpha"
            for change in (reader.put(a, _content(b"x")), reader.delete(ref_a)):
                with pytest.raises(errors.PermissionDeniedError):
                    await change

    run(scenario())


def test_reassignment_moves_content_between_groups_and_is_audited(services: Services) -> None:
    async def scenario() -> None:
        async with Deployment(services) as app:
            c = await app.collection("red")
            refs = [await app.save(c, os.urandom(1000) + bytes([n])) for n in range(3)]
            refs.append(await app.save(c, os.urandom(9 * MIB)))  # a multipart object
            assert await app.where(c) == {"red": 4, "redder": 0, "temp": 0}

            with pytest.raises(errors.StorageNotConfiguredError):  # no keys: refused, nothing moved
                await app.vault.reassign(c, "ghost", "tester")
            assert await app.where(c) == {"red": 4, "redder": 0, "temp": 0}

            await app.vault.reassign(c, "redder", "tester")
            assert await app.where(c) == {"red": 0, "redder": 4, "temp": 0}
            assert await app.documents.trust_group(c) == "redder"
            assert await app.documents.pending_cleanup_group(c) is None
            moved = await app.stores.for_collection(c, StoreRole.READ_ONLY)
            for ref in refs:
                assert hashlib.sha256(await read(moved, ref)).hexdigest() == ref.sha256
            await app.save(c, b"saved after the move")
            assert await app.where(c) == {"red": 0, "redder": 5, "temp": 0}
            assert [(a, g, p) for a, g, p in await app.audit(c)] == [
                ("assign", "red", None),
                ("reassign", "redder", "red"),
                ("cleanup", "redder", None),
            ]
            await app.vault.reassign(c, "redder", "tester")  # already there: nothing happens
            assert len(await app.audit(c)) == 3

    run(scenario())


def test_reassignment_failures_leave_one_consistent_copy(services: Services) -> None:
    async def scenario() -> None:
        async with Deployment(services, flaky=True) as app:
            stores: FlakyStores = app.stores
            c = await app.collection("red")
            refs = [await app.save(c, f"object {n}".encode()) for n in range(3)]

            # Fails while copying: the copies made so far are removed and nothing changed.
            stores.arm = ("redder", StoreRole.READ_WRITE, "put", 1)
            with pytest.raises(errors.DependencyUnavailableError):
                await app.vault.reassign(c, "redder", "tester")
            stores.arm = None
            assert await app.where(c) == {"red": 3, "redder": 0, "temp": 0}
            assert await app.documents.trust_group(c) == "red"

            # Fails removing the old copy after the switch: both exist, the new group is live,
            # and the old group is remembered until it has been cleaned.
            stores.arm = ("red", StoreRole.MAINTENANCE, "delete", 1)
            with pytest.raises(errors.DependencyUnavailableError):
                await app.vault.reassign(c, "redder", "tester")
            stores.arm = None
            assert await app.documents.trust_group(c) == "redder"
            assert await app.documents.pending_cleanup_group(c) == "red"
            both = await app.where(c)
            assert both["redder"] == 3
            assert both["red"] >= 1
            with pytest.raises(errors.ConflictError):  # no second move on top of an unfinished one
                await app.vault.reassign(c, "red", "tester")
            for ref in refs:
                assert await read(await app.stores.for_collection(c, StoreRole.READ_ONLY), ref)

            # Reconciliation finishes the cleanup without touching the live copy.
            await app.vault.reconcile(c)
            assert await app.where(c) == {"red": 0, "redder": 3, "temp": 0}
            assert await app.documents.pending_cleanup_group(c) is None
            assert [a for a, *_ in await app.audit(c)] == ["assign", "reassign", "cleanup"]

    run(scenario())


def test_a_reassignment_cannot_overlap_a_save_or_another_reassignment(services: Services) -> None:
    async def scenario() -> None:
        async with Deployment(services) as app:
            c = await app.collection("red")
            await app.save(c, b"already here")
            gate = asyncio.Event()

            async def slow() -> AsyncIterator[bytes]:
                yield b"in flight"
                await gate.wait()

            def describe(ref: ObjectRef) -> NewVersion:
                return NewVersion(
                    c, "test", ref.sha256, ref.sha256, "p", "c", datetime.now(UTC), object_key=ref.key
                )

            saving = asyncio.create_task(app.vault.save(c, slow(), describe))
            await asyncio.sleep(0.5)
            with pytest.raises(errors.ConflictError):
                await app.vault.reassign(c, "redder", "tester")
            gate.set()
            await saving
            assert await app.documents.trust_group(c) == "red"

            # Two at once: exactly one moves it, the other is told the collection is in use.
            outcomes = await asyncio.gather(
                app.vault.reassign(c, "redder", "one"),
                app.vault.reassign(c, "redder", "two"),
                return_exceptions=True,
            )
            assert sum(isinstance(o, errors.ConflictError) for o in outcomes) <= 1
            assert all(o is None or isinstance(o, errors.ConflictError) for o in outcomes)
            assert await app.documents.trust_group(c) == "redder"
            assert await app.where(c) == {"red": 0, "redder": 2, "temp": 0}
            assert sum(1 for a, *_ in await app.audit(c) if a == "reassign") == 1

    run(scenario())


def test_a_revoked_group_key_stops_working_at_once_and_the_group_is_isolated(services: Services) -> None:
    async def scenario() -> None:
        async with Deployment(services) as app:
            c = await app.collection(None)
            trust_groups.add(services.directory, "temp")
            await asyncio.to_thread(restart_store, services, "temp")
            await app.documents.assign_trust_group(c, "temp", "tester")
            try:
                ref = await app.save(c, b"temporary")
            except errors.EngineError as error:
                chain = []
                link: BaseException | None = error
                while link is not None:
                    chain.append(repr(link)[:400])
                    link = link.__cause__ or link.__context__
                pytest.fail("first save failed: " + " <- ".join(chain))
            old_secret = (services.directory / "groups" / "rw" / "temp").read_text()

            trust_groups.revoke(services.directory, "temp")
            with pytest.raises(errors.StorageNotConfiguredError):  # nothing falls back to another key
                await app.save(c, b"after revocation")
            with pytest.raises(errors.StorageNotConfiguredError):
                await app.vault.require_storage(c)
            await app.stores.close()  # a restarted process has no memory of the old key

            # The object store takes the revocation on its next start.
            await asyncio.to_thread(restart_store, services)
            await asyncio.to_thread(wait_until, lambda: run(services.store().check()))
            old = services.store(access_key="temp-rw", secret_key=old_secret, group="temp")
            with pytest.raises(errors.DependencyUnavailableError):
                await old.check()
            with pytest.raises(errors.PermissionDeniedError):
                await old.stat(ref)
            await old.close()
            await services.store().check()  # other groups are unaffected
            assert (await app.where(c))["temp"] == 1  # the content stays for an operator to deal with

    run(scenario())
