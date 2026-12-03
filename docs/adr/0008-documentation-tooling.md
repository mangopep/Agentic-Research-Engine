# 0008. MkDocs Material for documentation

**Status:** Accepted

**Implementation:** Implemented.

## Context

The site needs search, navigation, Mermaid, API reference and a build that fails on mistakes. Material for MkDocs is in maintenance: critical bug and security fixes continue until 2027-05-05. Zensical is its successor from the same authors.

## Decision

Use MkDocs 1.x with Material and mkdocstrings for now. Validate Mermaid separately.

## What the test showed

The same small project was built with both, in strict mode.

| Broken input | Zensical 0.1.5 | MkDocs with Material |
|---|---|---|
| Missing page, anchor or API object | Failed the build | Failed the build |
| Link to a file outside the documentation | Passed | Failed |
| Missing image | Passed | Failed |
| Navigation entry with no file | Passed | Failed |
| Page missing from navigation | Passed | Failed |
| Invalid Mermaid | Passed | Passed |

**Zensical showed no validation advantage in this test; it caught less.** Its advantage is its future: it is actively developed, while MkDocs and Material are winding down. We chose today's stronger checks and accept a migration with a deadline. The result covers only that version and this configuration.

## Alternatives

| Option | Why not |
|---|---|
| Zensical now, with our own scripts for the four gaps | We would write and maintain a checker for a tool still at 0.1 |
| A community continuation of Material | Not evaluated; adds uncertainty about its maintenance |

## Consequences

Reliable checks today, and a tool that must be replaced. `mkdocs` is held below 2.0.

**Revisit when:** a Zensical release fails on all four cases, and in any case by January 2027, leaving time to migrate before May 2027.
