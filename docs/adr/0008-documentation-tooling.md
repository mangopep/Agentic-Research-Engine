# 0008. MkDocs Material for documentation

**Status:** Accepted

## Context

The site needs search, navigation, Mermaid, API reference and a build that fails on mistakes. Material for MkDocs has announced end of life on 2027-05-05, so its successor Zensical was tested too.

## Decision

Use MkDocs 1.x with Material and mkdocstrings. Validate Mermaid separately.

## Alternatives

| Option | Why not |
|---|---|
| Zensical 0.1.5 | Built the test site, but its strict mode accepted a link outside the documentation, a missing image, a navigation entry with no file and a page missing from navigation. MkDocs failed all four |

## Consequences

Reliable checks today. The tool will need replacing, and `mkdocs` is held below 2.0.

**Revisit when:** By January 2027, or when Zensical fails on those four cases. Content is plain Markdown, which keeps migration small.
