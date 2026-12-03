# Releases, Images and Rollback

!!! info "Status: partly implemented"
    The release workflows are written and their decision logic is tested. Release Please runs and proposes versions. The publishing steps have never run: nothing has been released and no image or documentation site has been published. The repository settings below are in place.

Version numbers follow the [versioning policy](https://github.com/mangopep/Agentic-Research-Engine/blob/main/VERSIONING.md).

## Release flow

```mermaid
flowchart TB
    pr[Merged pull requests] --> rp[Release pull request<br/>version and changelog]
    rp -->|merge| dist[Build and install<br/>wheel and sdist]
    rp -->|merge| build[Build amd64 and arm64<br/>on native runners]
    build --> stage[Push to the private<br/>staging package]
    stage --> scan[Smoke test, scan,<br/>SBOM, non-root check]
    dist --> gate
    scan --> gate{Maintainer<br/>approval}
    gate -->|approve| attest[Attest and verify]
    attest --> tag[Copy the same digests<br/>to the public package and tag]
    tag --> release[Git tag and<br/>GitHub release]
```

| Workflow | Does |
|---|---|
| [release-please.yml](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/release-please.yml) | After each push to `main`, [Release Please](https://github.com/googleapis/release-please) updates one pull request holding the next version, `CHANGELOG.md`, `pyproject.toml` and `uv.lock`. It publishes nothing |
| [release.yml](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/release.yml) | When a push to `main` raises the version in `.release-please-manifest.json`, builds, verifies and, after approval, publishes |

Neither workflow runs for pull requests.

### What happens in a release

1. **Preflight.** Stops unless there is a root `Dockerfile` declaring `ARG BUILD_COMMIT`, and the `release` environment requires reviewers and restricts deployment branches. GitHub creates a missing environment with no protection, so this check matters.
2. **Build.** `linux/amd64` and `linux/arm64` are built without a build cache, each on a runner of that architecture, with `BUILD_COMMIT` set to the commit hash. Each is pushed by digest, with BuildKit provenance, to `agentic-research-engine-staging`. The wheel and source distribution are built, installed into new environments and checksummed (`make dist`).
3. **Verify.** Each staged image is started and must report ready, the right version and commit, and stop cleanly (`make smoke`). It is then scanned by digest with [Trivy](https://github.com/aquasecurity/trivy). It must set a non-root `USER`. A CycloneDX SBOM is generated.
4. **Approve.** The publish job waits for a reviewer. Read the scan reports (`scan-amd64` and `scan-arm64` artifacts) first.
5. **Publish.** Requires successful CI and CodeQL checks on the commit. Signs provenance and SBOM attestations for the images and distributions and verifies them. Copies the verified images, unchanged, to `ghcr.io/mangopep/agentic-research-engine:X.Y.Z`. Then creates the `vX.Y.Z` tag and a GitHub release with the wheel, source distribution, `SHA256SUMS`, SBOMs, scan reports and image digest. Nothing is uploaded to PyPI.

**Before approval**, images exist only in the staging package. Keep that package private: nothing in it is a release. Images from rejected or failed runs stay there until a maintainer deletes them.

The workflow refuses to move an existing image tag. GHCR itself does not make tags immutable, so deploy by digest. No `latest` tag is published.

### Vulnerability policy

A release fails on a HIGH or CRITICAL vulnerability that has a fix, on a detected HIGH or CRITICAL secret, or on a base system that no longer receives updates. Vulnerabilities without a fix do not block; they appear in the attached report. To accept a finding, add it to a `.trivyignore` file at the repository root, with the reason, through a reviewed pull request.

The vulnerability database is downloaded at scan time, so a later scan of the same image can report more.

## Repository settings

The workflows need these settings, made by hand.

| Setting | Value | Why |
|---|---|---|
| Actions, General: allow GitHub Actions to create and approve pull requests | On | Release Please cannot open its pull request without it |
| Environment `release`: required reviewers | At least one maintainer. With a single maintainer, leave "prevent self-review" off | The approval gate |
| Environment `release`: deployment branches | `main` only | Other branches cannot publish |
| Release immutability | On | Published release files and tags cannot be altered |
| Tag ruleset for `v*`: block updates and deletion | Active | Protects tags of draft releases too |
| Visibility of `agentic-research-engine`, after the first release | Public | GHCR creates packages as private |
| Visibility of `agentic-research-engine-staging` | Private | It holds unapproved images |

No repository secrets or personal access tokens are used.

## Making a release

1. Review the release pull request. CI runs on it only after a maintainer selects **Approve workflows to run**, because it was opened with the workflow token.
2. If a security fix can now be disclosed, add it to the changelog in this pull request just before merging; later pushes to `main` regenerate the text.
3. Merge it.
4. Wait for CI and CodeQL on `main`, then review the scan reports and approve the `release` deployment.
5. Check the result:

```sh
gh attestation verify oci://ghcr.io/mangopep/agentic-research-engine@sha256:<digest> \
  --repo mangopep/Agentic-Research-Engine
```

The same command with `--predicate-type https://cyclonedx.org/bom` checks the SBOM of a single-platform image digest. The released two-platform digest carries provenance only.

### When a release run fails

| Situation | Action |
|---|---|
| Temporary failure | Re-run the failed jobs. Publishing steps accept what an earlier attempt already completed |
| A required check was cancelled, or failed for a passing reason | Re-run the check, then re-run the publish job |
| The code or image must change, or approval is refused | Do not re-run. Remove the `autorelease: pending` label from the merged release pull request, then fix forward. That version number is skipped. While the label remains, no new release pull request is opened |
| The release exists but the pull request still says `autorelease: pending` | Replace the label with `autorelease: tagged` |

## Rollback

A published version is never replaced, re-tagged or reused.

1. **Redeploy the previous release by digest.** Its `image-digest.txt` is attached to the GitHub release. Verify it with the command above.
2. **Mark the faulty release.** Put a warning at the top of its notes, and make the previous release the latest with `gh release edit v<previous> --latest`.
3. **Fix forward.** Merge a fix or a `revert:` commit and release a new patch version. Reverting the release commit itself does not unpublish anything.
4. **Only for a leaked secret or a harmful image:** revoke any secret first. Deleting a package version in GHCR breaks every deployment that references it.

Data and configuration need their own rollback once they exist:

| Layer | Rollback |
|---|---|
| Database | Migrations are backward compatible for one release: add first, remove later. Restore from backup only as a last resort |
| Search index | Point the alias back to the previous index |
| Prompts and packs | Versioned with the release |

## Documentation publishing

A manual workflow, [`pages.yml`](https://github.com/mangopep/Agentic-Research-Engine/blob/main/.github/workflows/pages.yml), publishes the site with GitHub Pages. The site has not been deployed.

- Pull requests build and check the site in continuous integration, with read-only permissions. They never publish.
- The workflow starts only by hand and runs only from `main`. A push or merge deploys nothing.
- Its build job has read-only access. It checks the diagrams, builds and checks the site, and uploads it as a Pages artifact.
- A separate deploy job, in the `github-pages` environment, is the only job that may publish.

Both settings are in place. A fork or a new repository needs:

1. In the repository's Pages settings, set the source to **GitHub Actions**.
2. In the `github-pages` environment, allow deployments from `main` only and require a reviewer's approval. The workflow file cannot enforce either rule, and an environment created by its first use has no protection.

To publish, run **Publish documentation** from the Actions tab on `main`, then approve the deployment. Check the published pages in both colour schemes.

To roll back, revert the faulty change on `main` and run the workflow again. Re-running an earlier run also rebuilds its commit, while GitHub still permits the re-run.

Until releases exist the site describes `main`. Versioned documentation is added only if users need several releases at once.
