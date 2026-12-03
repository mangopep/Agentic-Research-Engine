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

Diagrams are drawn in the browser by Mermaid, loaded from unpkg.com at the version pinned in `mkdocs.yml`.
