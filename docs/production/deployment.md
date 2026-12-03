# Deployment

!!! info "Status: target design"
    No container images, Compose files or cloud templates exist. Cloud mappings are unverified designs that depend on provider versions and features.

## Local and self-hosted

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
