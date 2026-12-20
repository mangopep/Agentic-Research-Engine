# ruff: noqa: E501
"""Start the whole application on this machine, with real papers in it, and tell you where to open it.

    python scripts/demo.py up [--papers 36]     # make demo
    python scripts/demo.py status
    python scripts/demo.py down [--forget]      # stop; --forget also deletes the data

`up` is safe to repeat. It creates the local secrets and a storage key group (once), starts PostgreSQL, the object
store, the search index, the API and the pipeline in Docker, creates a collection called `papers`, reads the
first PAPERS open-access articles of the PubMed Central dataset into it (rights are checked for each: only
articles whose licence allows it are kept), and waits until they can be searched. It then prints the address and
where the access token is.

It needs Docker, a network connection to the public PMC bucket for the first run, and an Ollama server on this
machine (http://127.0.0.1:11434) with the embedding model and the answer model pulled:

    ollama pull nomic-embed-text && ollama pull qwen2.5:7b-instruct

Nothing here sends your questions or papers anywhere: answers are written by the local model.
"""

import argparse
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import trust_groups
from local_secrets import DIRECTORY, create
from rag_engine.adapters.postgres import Database, DocumentStore

ROOT = Path(__file__).resolve().parent.parent
GROUP, COLLECTION = "demo", "papers"
MODELS = ("nomic-embed-text", "qwen2.5:7b-instruct")
OLLAMA = os.environ.get("RAG_OLLAMA_HOST_URL", "http://127.0.0.1:11434")
API_PORT = os.environ.get("RAG_API_PUBLISHED_PORT", "8000")


def compose(*arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    command = ["docker", "compose", "--profile=app", "--profile=models", *arguments]  # models: the pipeline
    return subprocess.run(command, cwd=ROOT, check=check, text=True, timeout=3600)  # noqa: S603


def models_present() -> list[str]:
    try:
        with urllib.request.urlopen(f"{OLLAMA}/api/tags", timeout=5) as response:  # noqa: S310  # loopback
            names = {m["name"] for m in json.load(response)["models"]}
    except (urllib.error.URLError, OSError, ValueError):
        raise SystemExit(
            f"Ollama does not answer at {OLLAMA}. Start it (ollama serve) and run again."
        ) from None
    return [m for m in MODELS if m not in names and f"{m}:latest" not in names]


async def database() -> Database:
    password = (DIRECTORY / "rag_database_password").read_text().strip()
    db = Database(host="127.0.0.1", port=int(os.environ.get("RAG_POSTGRES_PUBLISHED_PORT", "5432")), database="rag",
                  user="rag", password=password, timeout=10)  # fmt: skip
    await db.open()
    return db


async def prepare_collection() -> None:
    db = await database()
    try:
        documents = DocumentStore(db)
        collection = await documents.ensure_collection(COLLECTION)
        await documents.assign_trust_group(collection, GROUP, "demo-script")
    finally:
        await db.close()


async def counts() -> tuple[int, int, int]:
    """(documents, searchable, failed) in the demo collection."""
    db = await database()
    try:
        async with db.transaction() as connection:
            row = await connection.fetchrow(
                "SELECT count(*) AS n, count(d.active_version_id) AS ok, "
                "count(*) FILTER (WHERE v.status = 'failed') AS failed "
                "FROM documents d JOIN collections c ON c.id = d.collection_id "
                "LEFT JOIN document_versions v ON v.id = d.latest_version_id "
                "WHERE c.name = $1 AND d.deleted_at IS NULL",
                COLLECTION,
            )
        return int(row["n"]), int(row["ok"]), int(row["failed"])
    finally:
        await db.close()


def up(papers: int) -> int:
    missing = models_present()
    if missing:
        print(
            f"Pull the missing model first: ollama pull {' && ollama pull '.join(missing)}", file=sys.stderr
        )
        return 2
    created = create(DIRECTORY)
    trust_groups.add(DIRECTORY, GROUP)
    if created:
        print(f"Created {len(created)} local secrets in {DIRECTORY}")
    print("Starting the stack (the first run builds the images and takes several minutes)…", flush=True)
    compose(
        "up", "--detach", "--build", "--wait", "--wait-timeout=900", "postgres", "objectstore", "opensearch"
    )
    # `migrate` runs once and exits. Waiting on it with `up --wait` can report a failure for a clean exit, so it is
    # run as its own command, whose exit status is the migration's.
    compose("run", "--rm", "--build", "migrate")  # --build: the image the app runs is built from this tree
    asyncio.run(prepare_collection())
    compose("up", "--detach", "--wait", "--wait-timeout=300", "api", "pipeline")
    n, ok, failed = asyncio.run(counts())
    if n < papers:
        print(
            f"Reading up to {papers} open-access articles from PubMed Central (rights are checked for each)…",
            flush=True,
        )
        compose("--profile=maintenance", "run", "--rm", "ingest", "discover", "--source", "pmc",
                "--collection", COLLECTION, "--max-documents", str(papers), "--actor", "demo-script")  # fmt: skip
        compose("--profile=maintenance", "run", "--rm", "ingest", "work", "--source", "pmc",
                "--collection", COLLECTION, "--max-jobs", str(papers * 2), "--seconds", "1800")  # fmt: skip
    print("Waiting for the pipeline to read, split, embed and index every paper…", flush=True)
    deadline = time.monotonic() + 45 * 60
    while time.monotonic() < deadline:
        n, ok, failed = asyncio.run(counts())
        print(f"  {ok} of {n} papers searchable ({failed} failed)", flush=True)
        if n and ok + failed >= n:
            break
        time.sleep(20)
    else:
        print(
            "Still working after 45 minutes; the application is up and the rest will appear as it finishes."
        )
    token = (DIRECTORY / "rag_api_token").read_text().strip()
    print(f"""
Ready: {ok} of {n} papers can be searched ({failed} failed).

  Open      http://127.0.0.1:{API_PORT}/
  Token     the contents of {DIRECTORY / "rag_api_token"}
            (this tab only needs it once; copy it with:  pbcopy < {DIRECTORY / "rag_api_token"} )

Stop with:  python scripts/demo.py down      (add --forget to delete the data)
""")
    del token
    return 0 if ok else 1


def down(forget: bool) -> int:
    compose("--profile=maintenance", "down", *(["--volumes"] if forget else []), "--timeout=30")
    return 0


def status() -> int:
    compose("ps", check=False)
    try:
        n, ok, failed = asyncio.run(counts())
        print(f"{ok} of {n} papers searchable, {failed} failed")
    except OSError:
        print("The database is not running.")
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=["up", "status", "down"])
    parser.add_argument("--papers", type=int, default=36)
    parser.add_argument("--forget", action="store_true", help="down: also delete the stored data")
    arguments = parser.parse_args(argv)
    if arguments.command == "up":
        return up(arguments.papers)
    if arguments.command == "down":
        return down(arguments.forget)
    return status()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
