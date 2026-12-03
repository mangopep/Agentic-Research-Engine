# Dependency and Licensing Policy

!!! success "Status: implemented"
    This policy is in force.

The project is licensed under the [Apache License 2.0](https://github.com/mangopep/Agentic-Research-Engine/blob/main/LICENSE). This policy covers the third-party software, models and data it relies on.

## Adding a dependency

Explain in the pull request:

- why it is needed, and why the standard library or an existing dependency is not enough
- its license, including the licenses of what it pulls in
- whether it is maintained and has unresolved security advisories
- its effect on installation size and supported platforms

`uv tree --locked` shows what a dependency brings with it. `make licenses` fails on any installed package whose declared license is not allowed outright. It trusts package metadata and does not inspect source files, so reviewers still check new dependencies.

## Versions and locking

- Direct dependencies are declared in `pyproject.toml`, and exact versions are recorded in `uv.lock`.
- Add a runtime dependency in the change that first imports it. Keep development tools in dependency groups.
- Run `make lock` after editing dependencies and commit both files together.
- Every dependency must be installable on all platforms listed in `pyproject.toml`.
- Downloaded tools and third-party automation are pinned to an exact version, with a checksum or commit hash.

`make audit` checks the locked versions for known vulnerabilities. Dependabot proposes updates to Python dependencies and GitHub Actions. The versions of `uv`, Gitleaks, actionlint, Trivy, the BuildKit image and the pre-commit hooks are updated by hand.

Security updates take priority over other upgrades.

## JavaScript tooling

`tools/mermaid` validates diagrams. Its versions are locked in `package-lock.json`. `make licenses` does not cover it: licenses there are reviewed by hand, and `npm audit` checks vulnerabilities. One transitive package, `khroma` 2.1.0, omits the license field in its metadata; its [license file](https://github.com/fabiospampinato/khroma/blob/master/license) is MIT. The Mermaid bundle served by the documentation site is distributed with Mermaid's MIT license beside it.

## Licenses

| Category | Examples | Rule |
|---|---|---|
| Permissive | MIT, BSD, Apache-2.0, ISC, PSF-2.0 | Allowed |
| File-level copyleft | MPL-2.0 | Allowed, subject to its obligations; changes to MPL-licensed files need review |
| Library copyleft | LGPL | Needs explicit maintainer review, with a recorded reason |
| Strong or network copyleft, and SSPL | GPL, AGPL, SSPL | Excluded from distributed dependencies by project policy |
| Other restricted or unclear | Non-commercial terms, no license | Needs explicit maintainer review before any use |

Permissive licenses are preferred. A development tool that is only run, and never distributed with the project, may be approved as an exception with a recorded reason. Record reviewed exceptions in `scripts/check_licenses.py`.

## Copied code

Prefer a dependency to copying. If copying is necessary, confirm the license permits it, keep the copyright and license notices, and record the source.

## Models and data

Model weights, datasets and documents have their own terms, separate from this project's license. Do not commit them unless redistribution is clearly permitted. Operators are responsible for the terms of whatever they download or index.

## Grafana

Grafana is licensed [AGPL-3.0](https://github.com/grafana/grafana/blob/main/LICENSE). It is accepted as an optional service under these conditions:

- The Compose file refers to the official image by digest. Whoever runs it downloads it from its publisher.
- It is not modified, rebuilt, linked into the application or included in any image or package this project distributes.
- The project supplies only configuration and a dashboard definition.

Anyone who modifies Grafana and lets others use it over a network, or who redistributes it, takes on AGPL obligations, including offering the corresponding source. This is a summary, not legal advice.
