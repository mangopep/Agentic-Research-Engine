# 0011. Collection isolation inside object storage

**Status:** Accepted

Option B was approved by the owner on 4 December 2026.

**Implementation:** Done and tested against a real SeaweedFS and PostgreSQL; see [Trust groups](../design/storage.md#trust-groups). It separates trust groups, **not tenants**.

## Context

One storage key reads every collection. A defect or a stolen worker key therefore exposes all of them. A second barrier outside the application is required.

SeaweedFS 4.56 was probed on 4 December 2026: an identity limited to `bucket/<prefix>/*` was refused reading, writing, listing, deleting and copying another prefix. Its identities come from a file read at start, its IAM and token services are switched off here, and its "write" permission includes delete.

## Options

| Option | Barrier | Cost |
|---|---|---|
| A. Identity per collection | Enforced by the store | A key per collection, provisioning and restarts when collections change, a credential broker in the application |
| B. Identity per trust group (a fixed, configured set of collections) | Enforced by the store between groups, not inside one | Groups declared before use; one worker per group, or several keys in one process |
| C. Short-lived credentials with a session policy | Enforced by the store, per request | Needs the token service, which has an unfixed advisory (GHSA-p983-2j86-34vj) |
| D. Encryption key per collection in the application | Stored bytes useless without the collection's key | The same process holds the keys; key management and rotation to build |
| E. Separate store or bucket per tenant deployment | Complete | Infrastructure per tenant |

## Decision

Option B. A **trust group** is a set of collections that may see each other's documents. The object store enforces the barrier between groups; inside a group only the application does.

- **Separate by default.** A collection has no storage access until an operator assigns it a group whose keys exist and work. There is no default group, no shared key and no fallback to the administrator's key. A missing assignment or key raises `storage-not-configured`, which is not retried.
- **Resolved on the server.** The group is read from the collection's row. No caller names a group or a key.
- **Least privilege, by role.** Each group has three keys, each limited to `bucket/<group>/*`: `rw` (the application), `maint` (reconciliation and reassignment) and `ro` (backup export). A process is given only its role's files. No application identity covers the whole bucket; the administrator's key is used only to create the bucket.
- **Auditable.** Group creation, key rotation and revocation, assignment, reassignment and cleanup are recorded in `storage_audit` with who made them. A key change is refused if it cannot be recorded first.
- **Backward compatible.** The migration grants nothing: existing collections have no group until assigned.

## Consequences

- Objects live under `<group>/<collection>/<sha256>`.
- A collection moves between groups by copy, verify, switch and remove, under its exclusive lock. A failure before the switch removes the copies; after it, reconciliation finishes the removal.
- Keys are read from files on each request, so rotation and revocation need no application restart. The object store reads its identities at start and must be restarted for a change to take effect there; until then old keys still work.
- **Blast radius.** A stolen `rw` key reads, writes and deletes in its own group only. A stolen `ro` key reads one group. Neither reaches another group. Compromise of the application process, the database or the administrator's key defeats the barrier.
- SeaweedFS's "write" permission includes delete, so `rw` and `maint` have the same power in the store; the roles differ in which process holds them.
- Inside a group, and for the object store's operator, there is no isolation. Use option E where tenants must not trust each other. This is not tenant isolation and must not be described as such.

On AWS S3, option C is the usual answer; the engine's contract allows it without change.
