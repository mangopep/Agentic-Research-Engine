# Security Architecture and Threat Model

!!! info "Status: target design"
    Runtime controls are not implemented. Secret scanning, dependency auditing and pinned workflows are; see [continuous integration](../development/ci.md).

To report a vulnerability, follow the [security policy](https://github.com/mangopep/Agentic-Research-Engine/blob/main/SECURITY.md).

## Trust boundaries

```mermaid
flowchart LR
    subgraph untrusted[Untrusted]
        client([Clients])
        content[(Source content)]
        output[Model output]
    end
    subgraph trusted[Trusted application and data]
        api[API]
        worker[Worker]
        parser[Parser process<br/>restricted]
        stores[(PostgreSQL, files, index)]
    end
    client -->|authenticated| api
    content -->|size and type limits| worker
    worker --> parser
    output -->|validated| api
    api --> stores
    worker --> stores
```

Model output is untrusted: it can be steered by anything in its prompt. Domain packs and operator configuration are trusted.

## Assets

Documents and their access rules, questions and conversations, credentials, the integrity of answers, and the build and release pipeline.

## Threats and controls

| Threat | Controls | What remains |
|---|---|---|
| Prompt injection from documents | Delimited data, no authority from content, tool allow-list checked in code, read-only default, citation check | The model may still produce misleading text |
| Reading another collection's data | Filters inside search and again against PostgreSQL | Mislabelled data at ingestion |
| Server-side request forgery | Source host allow-list, blocked private ranges, redirect and DNS rechecks | Misconfigured allow-list |
| Malicious documents | Separate parser process, no network, resource limits, patched libraries | Parser vulnerabilities |
| Stolen API key | Hashed at rest, scoped, revocable, rate limited | Use until revoked |
| Resource exhaustion | Request, token, step and time budgets; concurrency limits | A single host has finite capacity |
| Leaks through logs or traces | Content off by default, secret masking | Operator-enabled capture |
| Injection into stores | Parameterised queries; structured search queries, never string-built | Library defects |
| Compromised dependency or action | Lockfiles, hashes, audits, pinned actions, minimal permissions | Zero-day or trusted-maintainer compromise |
| Tampered release image | Signed provenance and SBOM attestations, deploy by digest | Compromise of the build platform |

## Baseline for local use

- Services listen on `127.0.0.1`. Only the API may be exposed, deliberately.
- Datastores require authentication, including locally. Search-engine security is not disabled.
- Containers run as non-root with read-only filesystems where possible.
- Exposure beyond one machine requires TLS and authentication in front of the API.

## Out of scope

Protection from a malicious operator or host administrator, and multi-tenant isolation strong enough for mutually hostile tenants.
