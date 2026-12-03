# Getting Started

Run the system on your computer in about five minutes.

## What you get today

An API and a worker connected to PostgreSQL. The API answers health and version requests. There is **no** document ingestion, search or answering yet.

## You need

| Tool | Notes |
|---|---|
| macOS on Apple silicon, or Linux x86_64 or ARM64 | Windows is not supported |
| Git and GNU Make | |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) 0.13 | Installs Python 3.12 if needed |
| Docker with Compose | Docker Desktop or Docker Engine |
| OpenSSL | Issues the local certificate; present on macOS and most Linux |

## Run it

```sh
git clone https://github.com/mangopep/Agentic-Research-Engine.git
cd Agentic-Research-Engine
make bootstrap       # tools and dependencies, inside the clone
make local-secrets   # passwords and token in .secrets/, never overwritten
docker compose --profile app up -d --build --wait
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

## Stop it

```sh
docker compose --profile app down   # keeps your data
```

`docker compose down --volumes` deletes the database and stored documents. Use it only if you mean to.

## Next

- [How it works](how-it-works.md)
- [Settings](design/configuration.md)
- [Dashboards and traces](production/runbooks.md)
- [Something is wrong](how-it-works.md#troubleshooting)
