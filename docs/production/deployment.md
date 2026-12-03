# Deployment

!!! info "Status: partly implemented"
    A local Compose stack with the API, worker, PostgreSQL and object storage exists. An optional observability profile exists ([runbooks](runbooks.md)). Released images are described in [install](install.md). Everything else on this page is target design; cloud mappings are unverified.

## Run the local stack, implemented

```sh
make local-secrets                  # once; writes .secrets/, never overwrites
docker compose up -d                # PostgreSQL only, for running code on the host
docker compose --profile app up -d --build --wait   # plus API, worker and object storage
curl http://127.0.0.1:8000/health/ready
curl -H "Authorization: Bearer $(cat .secrets/rag_api_token)" http://127.0.0.1:8000/version
docker compose --profile app down   # keeps the data volumes
```

A `migrate` container applies the [database schema](../design/data.md) and exits before the API and worker start. If it fails, they do not start: read `docker compose logs migrate`.

Ports are published on `127.0.0.1` only. API and worker containers run as an unprivileged user, with a read-only filesystem and no Linux capabilities. `.env.example` lists optional overrides. How the parts connect: [how it works](../how-it-works.md).

`make local-secrets` adds any secrets, certificate and encryption key introduced by an upgrade and never changes existing ones; it needs `openssl`. Changing the password file does not change the password of an existing database. `docker compose down --volumes` deletes the database and stored documents. The [object storage page](../design/storage.md) describes the store.

| Symptom | Check |
|---|---|
| `/health/ready` returns 503 | `docker compose ps postgres`, then `docker compose logs api` |
| Password authentication fails | The volume was created with a different password |
| Worker unhealthy | It cannot reach the database: `docker compose logs worker` |
| Port already in use | Set `RAG_API_PUBLISHED_PORT` or `RAG_POSTGRES_PUBLISHED_PORT` |

`make test-stack` builds the containers and verifies startup, access control, database outage and hang, recovery and shutdown. It uses its own project and no volume.

## Target local and self-hosted design

```mermaid
flowchart TB
    user([Local client]) -->|127.0.0.1| api
    subgraph host[One host, Docker Compose]
        api[API container]
        worker[Worker container]
        migrate[Migration job]
        pg[(PostgreSQL)]
        os[(OpenSearch)]
        ollama[Ollama]
        vol[(Volumes: database, index, files, models)]
        obs[Optional telemetry profile]
    end
    api --> pg
    api --> os
    api --> ollama
    worker --> pg
    worker --> os
    worker --> ollama
    migrate --> pg
    pg --- vol
```

- The default profile runs only what is needed to ingest and ask. Dashboards and telemetry are optional profiles.
- Ollama may run outside Compose to use the host GPU, which containers on macOS cannot.
- OpenSearch and the models dominate memory use. Minimum hardware will be published from measurements.
- A self-hosted server adds a reverse proxy with TLS, off-host backups and monitoring.

## Cloud mapping

| Need | AWS | Azure |
|---|---|---|
| API and worker | ECS or EKS | Container Apps or AKS |
| PostgreSQL | RDS for PostgreSQL | Database for PostgreSQL |
| Search | OpenSearch Service | Self-managed OpenSearch on AKS |
| Raw files | S3, needs an adapter | Blob Storage, needs an adapter |
| Models | Ollama on GPU compute | Ollama on GPU compute |
| Secrets | Secrets Manager | Key Vault |
| Telemetry | Collector to a chosen backend | Collector to a chosen backend |

Cloud resources can incur charges. GPU compute is usually the largest cost.

The same images and configuration schema are used everywhere. Orchestrators such as Kubernetes are not required for local or single-host use.
