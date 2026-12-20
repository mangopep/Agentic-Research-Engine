# Agentic Research Engine

A free, self-hostable engine for answering questions from your documents with cited evidence. Research papers are the first use. The engine is not tied to them.

**Documentation:** <https://mangopep.github.io/Agentic-Research-Engine/>

## Status

| Works today (measured on real papers) | Not built, or not finished |
|---|---|
| Ingestion of PubMed Central papers and of your own PDF or PMC XML files, with a rights check, extraction, chunking, embeddings and a secured search index | Agents (Phase 3); a cloud deployment |
| Keyword, vector and hybrid search, with Quick and Careful reranking | Sign-in per person with sessions (clients have roles and tokens, see [security](docs/production/security.md)) |
| Cited answers from a local model, checked by rules for citations, numbers and words, and by a model for meaning; every answer says which checks ran | An answer cache (measured, not justified yet) |
| Comparison of two to six papers; abstention when the papers do not say | Physical-device testing of the phone layout (browser emulation only) |
| A browser workspace with eight themes, a source inspector and a command palette | Accuracy at the 95 % target: see [how it is measured and where it stands](docs/adr/0020-answer-accuracy.md) |
| Logs, metrics, traces and a dashboard for the whole path; backups with a restore drill | |

Answers are written by a 7-billion-parameter local model. Treat them as a guide to the passages they cite, and read the passage: it is one click from every citation.

## Quick start

Needs Git, Make, [uv](https://docs.astral.sh/uv/getting-started/installation/), Docker and [Ollama](https://ollama.com) with `nomic-embed-text` and `qwen2.5:7b-instruct` pulled.

```sh
git clone https://github.com/mangopep/Agentic-Research-Engine.git
cd Agentic-Research-Engine
make bootstrap
make demo          # the whole application, with real papers; prints where to open it and where the token is
```

The first run builds the images and downloads a small reranking model. To check only that the services start: `make local-secrets && docker compose --profile app up -d --build --wait && curl http://127.0.0.1:8000/health/ready`.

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
