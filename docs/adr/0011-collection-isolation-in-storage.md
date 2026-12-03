# 0011. Collection isolation inside object storage

**Status:** Proposed

**Implementation:** Not started. Collections are separated by the application only.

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

## Recommendation

Option B: it uses a mechanism that was verified, adds no service, and matches how access is likely to be granted. Use E where tenants must not trust each other. This is not decided: it changes how the worker holds credentials and needs the owner's approval.

On AWS S3, option C is the usual answer; the engine's contract allows it without change.

**Revisit when:** The approval is given, or ingestion introduces more than one trust group.
