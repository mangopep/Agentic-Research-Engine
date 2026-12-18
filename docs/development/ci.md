# Continuous Integration and Supply-Chain Security

!!! info "Status: partly implemented"
    CI, CodeQL and the dependency audit run on GitHub. Release Please runs on `main`. The release workflow runs when a release pull request merges. Documentation is published by hand.

Workflows call the same `make` targets that contributors run, so a failure can be reproduced locally.

## Workflows

| Workflow | Runs on | Does |
|---|---|---|
| [CI](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/ci.yml) | Pull requests, pushes to `main` | `make bootstrap`, then `make check`, on Linux x86_64, Linux ARM64 and macOS ARM64 |
| [CodeQL](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/codeql.yml) | Pull requests and pushes to `main`, weekly | Static security analysis of Python code and workflows |
| [Dependency audit](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/audit.yml) | Weekly, or on demand | `make audit`, to catch advisories published after a change merged |
| [Release pull request](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/release-please.yml) | Pushes to `main`, or on demand | Proposes the next version and changelog |
| [Release](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/release.yml) | Pushes to `main` that change the release manifest | Builds, scans and, after approval, [publishes](../production/release.md) |

`make check` covers formatting, linting, types, architecture rules, tests, secret scanning of the full history, vulnerability and license checks, workflow linting, the documentation build, distribution build and install, commit messages and sign-off, and the pre-commit hooks.

`make test` also measures which lines the tests leave unrun (`pytest-cov`, branch coverage of `src/rag_engine`) and prints the files that are not fully covered with their missing lines. On the Linux x86_64 runner the same data is written to the job summary as a Markdown table (`make coverage-summary`). **It is a report, not a gate: there is no minimum.** It counts only the tests that need no Docker and no network, so lines that only the stack tests reach appear as missed. A threshold will be set from what the numbers show over time. That runner also audits the lockfile of the diagram tooling with `npm audit` (`make audit-node`); high and critical advisories fail the job, lower ones are listed in its log. Python dependencies are audited by `make audit`.

A container job on native Linux x86_64 and ARM64 runners builds the image (`make image`), scans it and the Dockerfile with a checksum-pinned Trivy (`make scan`), starts it and checks its version (`make smoke`), and tests the running stack (`make test-stack`). The scan fails on high or critical findings that have a fix.

On Linux x86_64, CI also runs `make diagrams`, which audits the diagram tool's npm packages and parses every Mermaid block.

## Workflow safeguards

- Actions are pinned to full commit hashes.
- Workflows start with no permissions; each job requests what it needs. CodeQL writes security results. The release pull request job writes a branch, labels and the pull request. In the release workflow, build jobs can write packages, and only the approved publish job can write tags, releases and attestations.
- Checkouts do not keep credentials, and no workflow uses repository secrets or `pull_request_target`.
- Only runs on `main` write the dependency cache. Release builds use no cache.
- Every job has a timeout. Superseded pull request runs are cancelled.
- `actionlint` and `zizmor` check these files as part of `make check`. `make check` runs them offline. When `GH_TOKEN` is set, `zizmor` also looks up advisories about the actions themselves; CI does this in a separate step on one runner. Shell scripts inside workflows are not linted.

## Dependabot and sign-off

Dependabot signs off with a different email from the one it authors with. The commit check accepts that exact pair, and lets its generated subjects exceed the length limit. All other rules apply, and other authors get no exception. Commit author addresses can be forged, so this check never replaces review.

## Image scanning

The release workflow scans images with Trivy. `scripts/install_tools.py trivy` downloads the version pinned in that script and checks its SHA-256. No Trivy GitHub Action or container image is used.

Trivy 0.69.4 and several action tags were [compromised in 2026](https://github.com/aquasecurity/trivy/security/advisories/GHSA-69fq-xp46-6x23). Before changing the pin, verify the signature of each platform's archive, then copy its checksum into the script:

```sh
uvx sigstore verify identity --bundle <archive>.sigstore.json \
  --cert-identity https://github.com/aquasecurity/trivy/.github/workflows/reusable-release.yaml@refs/tags/v<version> \
  --cert-oidc-issuer https://token.actions.githubusercontent.com <archive>
```

The BuildKit image is pinned by digest in the release workflow. Dependabot updates neither pin.

## Not included

CI scans the images on pull requests, and the release workflow scans the images it is about to publish. Published images are not rescanned. Trivy does not analyse Compose files. The PostgreSQL image is the official one with Alpine security updates applied and its `gosu` helper removed; it is built and scanned like the application image. The Jaeger image gets the same updates. The remaining third-party images are scanned as published, with [documented exceptions](../production/security.md#accepted-image-findings) that expire.
