# Working on Documentation

!!! success "Status: implemented"
    Publishing is not set up; see [releases](../production/release.md#documentation-publishing).

| Command | Purpose |
|---|---|
| `make docs` | Preview at `http://127.0.0.1:8000` with reload |
| `make docs-build` | Build into `site/` |
| `make docs-check` | Strict build and link tests |
| `make diagrams` | Check Mermaid syntax (needs Node.js 20 or later) |

`make check` includes `docs-check`. Continuous integration also runs `make diagrams`.

## What is checked

- Broken internal links and anchors, missing images, pages left out of the navigation, and unknown API references fail the build.
- Relative links in all Markdown files, and links to files on GitHub `main`, must point to files that exist.
- Design pages must declare an implementation status.
- Every Mermaid block must parse. This checks syntax, not how the diagram looks.

External links are not checked automatically.

## Writing rules

- Start each design page with its status. Never describe a target design as working.
- Keep pages short. Prefer a table or diagram to long prose.
- Link to files outside `docs/` with their full GitHub address.
- Record a significant decision as an [ADR](../adr/index.md).

The theme is overridden in `overrides/` so that pages do not fetch repository statistics from `api.github.com`.

## Diagram script

The site serves Mermaid itself. `make docs-assets` (run by `make setup` and the build targets) downloads the version locked in `tools/mermaid`, checks it against the locked SHA-512 and writes it to `docs/assets/vendor`, which is not committed. After that, building and previewing need no network, and readers load no third-party script.

Mermaid's ready-built bundle contains KaTeX 0.16.47, which has a low-severity advisory ([GHSA-238p-pmpm-9mq7](https://github.com/advisories/GHSA-238p-pmpm-9mq7)). The override in `tools/mermaid` protects only the validator. It is tolerated while the site is only built and previewed locally, because every diagram is written and reviewed in this repository. It must be resolved [before the site is published](../production/release.md#documentation-publishing). Do not render untrusted diagrams with it.
