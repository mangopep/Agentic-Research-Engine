# Getting Started

Run the system on your computer in about five minutes.

## What you get today

A browser workspace and an API over your own collection of papers: add papers, ask a question, read an answer whose citations open the passage they come from, compare papers, and see how each answer was checked. Everything runs on this machine; questions and papers are never sent to an outside service. The answers come from a 7-billion-parameter local model, so they are a guide to the passages, not a substitute for reading them ([how accuracy is measured](adr/0020-answer-accuracy.md)).

`make demo` starts everything and reads a dozen open-access papers into a collection called `papers`. Some of those are 1867 scans with no text; they are listed as failed with that reason, which is the system working as intended.

## You need

| Tool | Notes |
|---|---|
| macOS on Apple silicon, or Linux x86_64 or ARM64 | Windows is not supported |
| Git and GNU Make | |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13 | Installs Python 3.12 if needed |
| Docker with Compose | Docker Desktop or Docker Engine |
| [Ollama](https://ollama.com) | `ollama pull nomic-embed-text` and `ollama pull qwen2.5:7b-instruct` |
| OpenSSL | Issues the local certificate; present on macOS and most Linux |

## Run it

```sh
git clone https://github.com/mangopep/Agentic-Research-Engine.git
cd Agentic-Research-Engine
make bootstrap       # tools and dependencies, inside the clone
make demo            # builds and starts the application, reads real papers, prints the address and token file
```

## Check it

```sh
curl http://127.0.0.1:8000/health/live
```

```json
{"status":"ok"}
```

```sh
curl http://127.0.0.1:8000/health/ready
```

```json
{"status":"ok","checks":{"database":"ok"}}
```

The version needs your token:

```sh
curl -H "Authorization: Bearer $(cat .secrets/rag_api_token)" http://127.0.0.1:8000/version
```

```json
{"version":"<version>","commit":"<commit>"}
```

`commit` is `unknown` unless you build with `BUILD_COMMIT=$(git rev-parse HEAD)` set.

## Turn uploaded papers into searchable passages

The `pipeline` service reads, splits and embeds stored documents and keeps the search index equal to the database.
It needs a model server when it starts, so it is not part of the `app` profile. With Ollama running on the host and
the embedding model pulled (`ollama pull nomic-embed-text`):

```sh
docker compose --profile app --profile models up -d --build --wait
```

Without a model server the service waits and reports itself unhealthy, which is the truth about it: nothing can be
embedded.

## Stop it

```sh
docker compose --profile app --profile models down   # keeps your data
```

`docker compose down --volumes` deletes the database and stored documents. Use it only if you mean to.

## Next

- [How it works](how-it-works.md)
- [Settings](design/configuration.md)
- [Dashboards and traces](production/runbooks.md)
- [Something is wrong](how-it-works.md#troubleshooting)
