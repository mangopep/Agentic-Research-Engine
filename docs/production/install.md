# Install a Release

!!! info "Status: implemented"
    Releases are on the [releases page](https://github.com/mangopep/Agentic-Research-Engine/releases). To run from source instead, see [getting started](../getting-started.md).

Replace `0.1.0` with the release you want.

## Container image

Linux x86_64 and ARM64. No sign-in needed.

```sh
docker pull ghcr.io/mangopep/agentic-research-engine:0.1.0
```

Deploy by digest. The digest is in `image-digest.txt` on the release.

```sh
gh release download v0.1.0 --repo mangopep/Agentic-Research-Engine --pattern image-digest.txt
gh attestation verify "oci://$(cat image-digest.txt)" --repo mangopep/Agentic-Research-Engine
```

The image needs a PostgreSQL database and two secrets. It runs the API by default.

| Setting | Value |
|---|---|
| `RAG_BIND_HOST` | `0.0.0.0` |
| `RAG_API_TOKEN` | At least 32 characters |
| `RAG_DATABASE_HOST`, `RAG_DATABASE_PASSWORD` | Your database |

Object storage is optional and not yet used to ingest documents; see [configuration](../design/configuration.md). It is not part of release 0.1.0.

For the worker, run `python -m rag_engine.apps.worker`.

## Python package

Python 3.12 on macOS (Apple silicon) or Linux. The package is not on PyPI.

```sh
gh release download v0.1.0 --repo mangopep/Agentic-Research-Engine \
  --pattern '*.whl' --pattern '*.tar.gz' --pattern SHA256SUMS
shasum -a 256 -c SHA256SUMS
gh attestation verify agentic_research_engine-0.1.0-py3-none-any.whl --repo mangopep/Agentic-Research-Engine

uv venv --python 3.12 .venv
uv pip install --python .venv/bin/python agentic_research_engine-0.1.0-py3-none-any.whl
.venv/bin/python -m rag_engine.apps.api --help
```

Dependency versions are chosen at install time. The image holds the exact tested versions.
