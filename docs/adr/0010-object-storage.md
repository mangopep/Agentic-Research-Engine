# 0010. SeaweedFS for local object storage

**Status:** Accepted

Approved with conditions; see the [known gaps](../design/storage.md#known-gaps).

**Implementation:** Implemented for a single node. Distributed and cloud storage are not tested.

## Context

Raw documents need durable storage outside PostgreSQL, reachable from several processes, that can later be replaced by a cloud service. MinIO was the first choice, but its repository is archived.

## Decision

Run SeaweedFS locally and reach it only through its S3 API. The engine depends on its own `ObjectStore` contract, so S3 stays in one adapter. The image holds only the pinned upstream binary and a small start script on Alpine.

## Alternatives

Facts checked on 3 December 2026.

| Option | Why not |
|---|---|
| MinIO | Repository archived; last release October 2025; AGPL-3.0 |
| RustFS | Apache-2.0 and active, but its first stable line is recent. Not tested here |
| Local filesystem | No network access control or shared access across hosts, and a different interface from cloud storage |
| PostgreSQL large values | Grows backups and the database with data that never changes |

## Consequences

SeaweedFS has a long history of security advisories (57 published), so its version is pinned, its features are mostly switched off, and each upgrade needs the [advisory review](../design/storage.md#security-advisories). A single node is a single point of failure.

**Revisit when:** More than one machine is needed, a cloud store is added, or an advisory cannot be mitigated.
