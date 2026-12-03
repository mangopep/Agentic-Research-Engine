# Agentic Research Engine

A free, self-hostable engine for answering questions from your documents with cited evidence. Research papers are the first use. The engine is not tied to them.

**Documentation:** <https://mangopep.github.io/Agentic-Research-Engine/>

## Status

| Works today | Planned, not built |
|---|---|
| API with health and version endpoints, token authentication, request limits | Document ingestion |
| Worker process and PostgreSQL connection | Keyword and vector search |
| Redacted JSON logs, metrics, alerts, dashboard, opt-in traces | Answers with checked citations |
| Local Docker Compose stack | Agents and a user interface |
| CI on three platforms, scanned and attested release pipeline | Cloud deployment |

## Quick start

Needs Git, Make, [uv](https://docs.astral.sh/uv/getting-started/installation/) and Docker.

```sh
git clone https://github.com/mangopep/Agentic-Research-Engine.git
cd Agentic-Research-Engine
make bootstrap && make local-secrets
docker compose --profile app up -d --build --wait
curl http://127.0.0.1:8000/health/ready
```

Full steps: [getting started](docs/getting-started.md). Released images and packages: [install](docs/production/install.md).

## Architecture

The **planned** system. Only the API, worker, database and telemetry exist today.

```mermaid
flowchart LR
    user([Client]) --> api[API]
    sources[(Sources)] --> worker[Worker]
    api --> pg[(PostgreSQL)]
    worker --> pg
    worker --> files[(File store)]
    api --> os[(Search index)]
    worker --> os
    api --> models[Models]
    worker --> models
```

| Read | For |
|---|---|
| [How it works](docs/how-it-works.md) | What runs today, repository layout, troubleshooting |
| [Architecture](docs/architecture/index.md) | The planned design |
| [Decision records](docs/adr/index.md) | Why choices were made |
| [Security](docs/production/security.md) | Protections, limits and known findings |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for setup, testing, commit and pull request guidelines, and [SUPPORT.md](SUPPORT.md) for help. Related policies: [versioning and changelog](VERSIONING.md), [dependencies and licensing](docs/development/dependencies.md).

## Code of Conduct

Be respectful, assume good faith and keep criticism about the work. A formal policy based on the [Contributor Covenant](https://www.contributor-covenant.org/) will be published with a reporting contact.

## Security policy

Do not report vulnerabilities in public. See [SECURITY.md](SECURITY.md) for private reporting.

## License

Licensed under the [Apache License 2.0](LICENSE).

## Acknowledgments

Built on the work of the FastAPI, PostgreSQL, OpenSearch, Docling, Ollama, LangGraph and OpenTelemetry communities.

Thank you to arXiv for use of its open access interoperability. This project is not affiliated with or endorsed by arXiv. Use of arXiv must follow its terms, including rate limits and each paper's license.
