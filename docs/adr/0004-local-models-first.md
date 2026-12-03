# 0004. Local models behind ports

**Status:** Proposed

**Implementation:** Not started.

## Context

Core functions must not require a paid service or send data to a third party.

## Decision

Ollama is the default for generation and embeddings. Hosted providers are optional adapters.

## Alternatives

| Option | Why not |
|---|---|
| Hosted embedding or generation APIs by default | Cost, data leaves the machine, and offline use is impossible |
| Embedding models inside the application process | Couples application memory and dependencies to model runtimes |

## Consequences

Private and free to run. Quality and speed depend on local hardware.

**Revisit when:** Local models cannot meet a domain's evaluation thresholds.
