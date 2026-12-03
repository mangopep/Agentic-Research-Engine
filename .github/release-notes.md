## What this release contains

The production foundation: an API with health and version endpoints, a worker, PostgreSQL connectivity, authentication and request limits, redacted logs, metrics, traces and alerts, and a local Docker Compose stack.

## What it does not contain

No document ingestion, search, answer generation or agents. The worker has no job types yet.

## Known limitations

- One shared API token. No user accounts or per-collection permissions.
- The optional trace viewer has a known vulnerability with no upstream fix. It is off by default.
- Not tested for production load. No cloud deployment is provided.
- Python packages are attached here. They are not on PyPI.

## Install and verify

<https://mangopep.github.io/Agentic-Research-Engine/production/install/>
