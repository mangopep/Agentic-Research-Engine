# Continuous Integration and Supply-Chain Security

!!! success "Status: implemented"
    These workflows run on GitHub.

Workflows call the same `make` targets that contributors run, so a failure can be reproduced locally.

## Workflows

| Workflow | Runs on | Does |
|---|---|---|
| [CI](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/ci.yml) | Pull requests, pushes to `main` | `make bootstrap`, then `make check`, on Linux x86_64, Linux ARM64 and macOS ARM64 |
| [CodeQL](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/codeql.yml) | Pull requests and pushes to `main`, weekly | Static security analysis of Python code and workflows |
| [Dependency audit](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/audit.yml) | Weekly, or on demand | `make audit`, to catch advisories published after a change merged |

`make check` covers formatting, linting, types, architecture rules, tests, secret scanning of the full history, vulnerability and license checks, workflow linting, the documentation build, commit messages and sign-off, and the pre-commit hooks.

A container job on native Linux x86_64 and ARM64 runners builds the image (`make image`), scans it and the Dockerfile with a checksum-pinned Trivy (`make scan`), and tests the running stack (`make test-stack`). The scan fails on high or critical findings that have a fix.

On Linux x86_64, CI also runs `make diagrams`, which audits the diagram tool's npm packages and parses every Mermaid block.

## Workflow safeguards

- Actions are pinned to full commit hashes.
- Workflows start with no permissions; each job requests what it needs. Only CodeQL can write, and only security results.
- Checkouts do not keep credentials, and no workflow uses repository secrets or `pull_request_target`.
- Only runs on `main` write the dependency cache.
- Every job has a timeout. Superseded pull request runs are cancelled.
- `actionlint` and `zizmor` check these files as part of `make check`. `make check` runs them offline. When `GH_TOKEN` is set, `zizmor` also looks up advisories about the actions themselves; CI does this in a separate step on one runner. Shell scripts inside workflows are not linted.

## Dependabot and sign-off

Dependabot signs off with a different email from the one it authors with. The commit check accepts that exact pair, and lets its generated subjects exceed the length limit. All other rules apply, and other authors get no exception. Commit author addresses can be forged, so this check never replaces review.

## Not included

Trivy does not analyse Compose files. The PostgreSQL image is the official one with Alpine security updates applied and its `gosu` helper removed; it is built and scanned like the application image.
