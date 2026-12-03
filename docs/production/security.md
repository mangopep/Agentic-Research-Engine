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

## Object storage

Controls, remaining risks and the SeaweedFS advisory review are on the [object storage page](../design/storage.md#security).

## Findings without a fix

The application image is built on Debian. At release 0.1.0 it had 13 distinct HIGH CVEs with no fixed package. The release gate blocks only findings that have a fix. Each was [assessed](vulnerabilities.md).

## Accepted image findings

`make scan`, run in CI, fails on any high or critical finding that has a fix, except those listed per image in `deploy/accepted/`. The entries expire on 2027-01-15, after which the scan fails until they are reviewed.

These remain in the newest upstream releases, in components built into their binaries or, for Grafana, in an image this project deliberately leaves unmodified. All belong to the optional `observability` and `traces` profiles. The assessment rests on how the Compose file configures the services. It has not been tested by attempting exploitation.

| Image | Findings | Exposure here |
|---|---|---|
| Jaeger | GHSA-vf52-ppm4-c35w: memory exhaustion before authentication in the gRPC receiver | No fixed Jaeger release exists yet. Jaeger runs only with the opt-in `traces` profile, on a network shared with the collector alone, so the application and database containers cannot reach it. The receiver port is not published to the host and memory is limited to 512 MiB. A compromised collector or the host could still reach it. Impact: loss of traces |
| Jaeger, Prometheus, Grafana | CVE-2026-78661: denial of service parsing crafted HTML | These services are not given untrusted HTML to parse |
| Grafana | CVE-2026-78667, CVE-2026-78669, CVE-2026-97031: denial of service in HTTP and TLS handling | The web port is published on loopback only, without TLS |
| Grafana | CVE-2026-111943: certificate verification flaw. CVE-2026-137181: authorization flaw in bundled OpenFGA | The only data source is local Prometheus over HTTP, and the only account is the administrator |
| Grafana | CVE-2026-21728, CVE-2026-28377: flaws in bundled Tempo code | No Tempo server or data source is configured |
| Grafana | CVE-2026-107494, CVE-2026-124709, CVE-2026-140044: OpenSSL QUIC and the BusyBox web server | Neither is used |

Do not expose these services beyond the local machine.
