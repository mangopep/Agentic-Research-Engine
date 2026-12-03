# Releases, Images and Rollback

!!! info "Status: target design"
    Nothing has been released or published. The rules for version numbers are in the [versioning policy](https://github.com/mangopep/Agentic-Research-Engine/blob/main/VERSIONING.md).

## Release flow

```mermaid
flowchart TB
    pr[Merged pull requests] --> rp[Release pull request<br/>version and changelog]
    rp -->|merge| build[Build amd64 and arm64]
    build --> stage[Push by digest,<br/>no public tag]
    stage --> scan[Scan, SBOM, smoke test]
    scan --> gate{Maintainer<br/>approval}
    gate -->|approve| tag[Tag the same digest<br/>in GHCR]
    tag --> attest[Attest and publish<br/>release notes]
```

- Release Please proposes the version and changelog from commit messages, and keeps `pyproject.toml` and `uv.lock` in step.
- **Build once.** The digest that was scanned and tested is the digest that is tagged. Images are never rebuilt between those steps.
- Published tags are never overwritten. Deployments reference digests.
- Provenance and SBOM attestations let users verify where an image came from.
- A tag must point to a commit on `main` that passed all checks.
- Publishing permissions exist only in the publishing job.

A tag created with a workflow's own token does not start other workflows, so the release workflow must run these steps itself or use a narrowly scoped app token.

## Rollback

| Layer | Rollback |
|---|---|
| Application | Redeploy the previous digest |
| Database | Migrations are backward compatible for one release: add first, remove later. Restore from backup only as a last resort |
| Search index | Point the alias back to the previous index |
| Prompts and packs | Versioned with the release |

A faulty release is never replaced. It is marked and followed by a new version.

## Documentation publishing

The site will be published with GitHub Pages. Nothing is deployed yet.

**Blocker:** the served Mermaid bundle contains KaTeX 0.16.47, with advisory [GHSA-238p-pmpm-9mq7](https://github.com/advisories/GHSA-238p-pmpm-9mq7). It must be resolved before the first deployment.

1. Pull requests build and check the site, with read-only permissions.
2. After a merge to `main` passes checks, a build job uploads the site as a Pages artifact.
3. A separate deploy job, in a protected `github-pages` environment, is the only one allowed to publish.
4. Rollback is re-running the deployment for an earlier commit.

Until releases exist the site describes `main`. Versioned documentation is added only if users need several releases at once.
