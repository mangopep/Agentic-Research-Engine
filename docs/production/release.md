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

A manual workflow, [`pages.yml`](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/pages.yml), publishes the site with GitHub Pages. The site has not been deployed.

- Pull requests build and check the site in continuous integration, with read-only permissions. They never publish.
- The workflow starts only by hand and runs only from `main`. A push or merge deploys nothing.
- Its build job has read-only access. It checks the diagrams, builds and checks the site, and uploads it as a Pages artifact.
- A separate deploy job, in the `github-pages` environment, is the only job that may publish.

Before the first deployment, a maintainer must:

1. In the repository's Pages settings, set the source to **GitHub Actions**.
2. In the `github-pages` environment, allow deployments from `main` only and require a reviewer's approval. The workflow file cannot enforce either rule, and an environment created by its first use has no protection.

To publish, run **Publish documentation** from the Actions tab on `main`, then approve the deployment. Check the published pages in both colour schemes.

To roll back, revert the faulty change on `main` and run the workflow again. Re-running an earlier run also rebuilds its commit, while GitHub still permits the re-run.

Until releases exist the site describes `main`. Versioned documentation is added only if users need several releases at once.
