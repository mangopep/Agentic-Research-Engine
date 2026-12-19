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

## Access control and the browser interface

**Who may do what.** The API knows clients by name. One token (`RAG_API_TOKEN`) is an administrator of every collection, as before. For more than one person, `scripts/principals.py add NAME ROLE --collections A,B` writes a file of **token hashes** (the token is shown once and never stored); point `RAG_PRINCIPALS_PATH` at it and restart the API. Roles: `viewer` (search, ask, compare, read passages, rate answers), `editor` (also add documents), `admin` (also read everyone's feedback). A client with a list of collections never sees the others: they are missing from listings, searches and answers are scoped to the allowed ones, a passage of another collection is "not found", and a request for one looks the same as a request for one that does not exist. Tested in `tests/runtime/test_research_api.py`.

**How often.** Each client has a request budget (default 300 a minute) and a smaller one for questions that wait for a model (12 a minute); beyond it the answer is `429` with `Retry-After`. Failed sign-ins are counted per address (20 a minute), after which the address is paused whatever token it presents. These counters are in the API process; a second API process would need a shared store (not built, see [0019](../adr/0019-no-redis-cache-yet.md)).

**What the interface does with untrusted text.** Everything that comes from a model, a paper, a file name or a citation label is put on the page as text, never as markup: no file under `src/rag_engine/apps/ui` may use `innerHTML`, `insertAdjacentHTML`, `document.write` or `eval` (a test reads every file). The page loads nothing from another host and allows no inline script or style (`script-src 'self'; style-src 'self'; default-src 'none'; frame-ancestors 'none'`, plus `Permissions-Policy`, a same-origin opener and resource policy, and `no-store` on every API response). Hostile markup arriving over the event stream is shown as text and does not run (browser test with a controlled stream).

**Known limits.** The access token is kept in `sessionStorage` (this tab only, never `localStorage`), which a script on the page could read; the policy above is what keeps scripts off the page. An HttpOnly cookie session with CSRF protection and per-user sign-in is not built, and is a significant change (REQ-36, REQ-76); until then this is a single-organisation, trusted-network design. Answers and questions are kept in the browser's `localStorage` history, in clear, on that device.

## Baseline for local use

- Services listen on `127.0.0.1`. Only the API may be exposed, deliberately.
- Datastores require authentication, including locally. Search-engine security is not disabled.
- Containers run as non-root with read-only filesystems where possible.
- Exposure beyond one machine requires TLS and authentication in front of the API.

## Out of scope

Protection from a malicious operator or host administrator, and multi-tenant isolation strong enough for mutually hostile tenants.

## Object storage

Controls, remaining risks and the SeaweedFS advisory review are on the [object storage page](../design/storage.md#security).

### Storage trust groups: review

Reviewed 8 December 2026 against the implementation and its real-service tests. See [Trust groups](../design/storage.md#trust-groups).

| Threat | Control | Evidence | Residual |
|---|---|---|---|
| A stolen worker key reads every collection | One key per group and role, limited by the store to `bucket/<group>/*`; no bucket-wide application identity | Cross-group get, head, delete, put, list, batch delete, multipart and copy refused with 403 | Everything inside the group |
| A collection reaches storage it was not given | No group means no access; no default or fallback key; group read from the collection row inside the lock; assignment checks the key works | Unassigned, unknown-group and revoked-key tests | A defect in the application's choice of group |
| Reconciliation or backup used to write or delete | Separate roles; each Compose service mounts only its role's files; export uses the read-only key | Read-only key refused put and delete | `rw` and `maint` have equal power in SeaweedFS |
| A key stays valid after rotation or revocation | Applications re-read files on every request; the store must restart | Old key refused after restart | Old keys work until the store restarts |
| Unrecorded privileged change | Key changes are refused unless recorded first; assignment and reassignment are audited | Unit and integration tests | The audit table is not tamper-proof against a database administrator |
| Content lost or exposed while moving a collection | Copy, verify digest, switch, then delete; old copy kept unless the new one holds the object; exclusive lock | Failure injection before and after the switch; concurrent save and reassign refused | A failed rollback leaves an abandoned copy until the move is repeated |
| Backup directory read by others | Directory 0700, files 0600 | Not encrypted by the engine | Operator must encrypt it |

Not covered: the object store's operator, the administrator's key, a compromised application process or database, side channels, and tenant isolation (see decision record 0011).

### Content rights

| Threat | Control | Residual |
|---|---|---|
| Storing or serving content without the right to | Deny by default; separate answer per use; arXiv content denied without a recorded arrangement; checked before download | The licence table is an engineering reading, not legal advice |
| A licence misread from damaged or hostile data | Evidence statuses; strict URI normalisation; unrecognised means denied; damaged stored decisions are errors | An arXiv record that is wrong is trusted as sent |
| A licence for one revision applied to another | Decisions are per revision; evidence for another revision denies | Older revisions rely on what was verified earlier |
| Rights removed but copies remain | Pending actions recorded with the decision, applied idempotently, cleared after | Answers already given cannot be recalled; the sink is M04's |
| Source unreachable, so rights unknown | Error propagates; stored decision keeps governing; nothing is allowed on failure | A long outage blocks ingestion |

## Findings without a fix

The application image is built on Debian. At release 0.1.0 it had 13 distinct HIGH CVEs with no fixed package. The release gate blocks only findings that have a fix. Each was [assessed](vulnerabilities.md).

## The search index

OpenSearch runs with TLS and accounts, on a network without outside access, with its HTTPS port published on the loopback address only in the test setup. The indexing job uses an account that can write and create only `rag-chunks*` indexes; the question-answering path will use an account that can only read them (a write, a delete, another index, cluster settings and the security index are all refused, tested). The administrator's password is stored in the secrets directory and given to nothing. Only the security and k-NN plugins are installed. Collection isolation is enforced by the code (every write, delete and, later, search carries the collection) and not by document-level security in OpenSearch. See [Search index](../design/search-index.md#access-control).

## Accepted image findings

`make scan`, run in CI, fails on any high or critical finding that has a fix, except those listed per image in `deploy/accepted/`. The entries expire on 2027-01-15, after which the scan fails until they are reviewed.

These remain in the newest upstream releases, in components built into their binaries or, for Grafana, in an image this project deliberately leaves unmodified. All belong to the optional `observability` and `traces` profiles. The assessment rests on how the Compose file configures the services. It has not been tested by attempting exploitation.

| Image | Findings | Exposure here |
|---|---|---|
| Jaeger | GHSA-vf52-ppm4-c35w: memory exhaustion before authentication in the gRPC receiver | No fixed Jaeger release exists yet. Jaeger runs only with the opt-in `traces` profile, on a network shared with the collector alone, so the application and database containers cannot reach it. The receiver port is not published to the host and memory is limited to 512 MiB. A compromised collector or the host could still reach it. Impact: loss of traces |
| Jaeger | CVE-2026-97044, CVE-2026-97047, CVE-2026-97048, CVE-2026-97049, CVE-2026-97050, CVE-2026-97053: denial of service and request-parsing flaws in Go's `net/http` and `golang.org/x/net`, built into the Jaeger 2.23.0 binary (Go 1.27.3). CVE-2026-124747 and CVE-2026-38754: BusyBox | Jaeger 2.23.0 is the newest release and was built before the fixes (Go 1.27.5, x/net 0.64.0). The BusyBox fixes are not yet in any Alpine repository, so `apk upgrade` cannot apply them. Accepted by the owner on 18 December 2026 until 2027-01-15 or the first fixed Jaeger release. Jaeger runs only with the opt-in `traces` profile, on a network shared with the collector alone, with its ports unpublished and memory limited to 512 MiB; no untrusted client can reach it. Impact: loss of traces |
| PostgreSQL (Alpine base) | CVE-2026-124747: heap overflow in BusyBox `wget` resuming an FTP download. CVE-2026-38754: heap overflow in the BusyBox shell's word splitting | BusyBox 1.37.0-r32 is the newest package in Alpine 3.24; the advisories name fixes (r33, r35) that are not yet published, so `apk upgrade` cannot apply them. `wget` and FTP are never used, and the shell runs only the official image's start script. The database listens on the internal network only and its port is published on loopback. Moving to Debian was rejected: glibc and musl collate differently, which could break existing database volumes. Accepted by the owner on 18 December 2026 until 2027-01-15; remove the entries as soon as Alpine publishes the packages |
| OpenTelemetry collector, Prometheus, Alertmanager, Grafana (and Jaeger, above) | CVE-2026-97044, CVE-2026-97047, CVE-2026-97048, CVE-2026-97049, CVE-2026-97050, CVE-2026-97053: denial of service and request-parsing flaws in Go's `net/http` and `golang.org/x/net`, published on 18 December 2026 | Built into the Go binaries of the newest upstream releases (Go 1.27.3 and earlier; the fixes are in Go 1.27.5 and `x/net` 0.64.0), including each Grafana bundled plugin. None can be rebuilt reasonably, and Grafana 13.4.0 has them too. Accepted by the owner on 18 December 2026 until 2027-01-15 or the first rebuilt release. All run in the optional `observability` and `traces` profiles; the web ports are on loopback and the collector and Alertmanager listen on internal networks only |
| Grafana | CVE-2026-124747, CVE-2026-38754: BusyBox `wget` and shell | No fixed Alpine package is published yet. Neither is used by Grafana. Same acceptance and expiry |
| Jaeger, Prometheus, Alertmanager, Grafana | CVE-2026-78661: denial of service parsing crafted HTML | These services are not given untrusted HTML to parse. Alertmanager (v0.35.1, the newest release, has no fixed version yet) only receives alerts from this project's own Prometheus, its port is on loopback only, and by default it sends nothing |
| Grafana | CVE-2026-78667, CVE-2026-78669, CVE-2026-97031: denial of service in HTTP and TLS handling | The web port is published on loopback only, without TLS |
| Grafana | CVE-2026-111943: certificate verification flaw. CVE-2026-137181: authorization flaw in bundled OpenFGA | The only data source is local Prometheus over HTTP, and the only account is the administrator |
| Grafana | CVE-2026-21728, CVE-2026-28377: flaws in bundled Tempo code | No Tempo server or data source is configured |
| Grafana | CVE-2026-107494, CVE-2026-124709, CVE-2026-140044: OpenSSL QUIC and the BusyBox web server | Neither is used |

Do not expose these services beyond the local machine.
