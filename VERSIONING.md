# Versioning and Changelog

No release has been published yet. This policy applies from the first release, which will be `0.1.0`.

## Version numbers

Releases follow [Semantic Versioning](https://semver.org/), `MAJOR.MINOR.PATCH`, with one version for the whole repository. Release tags are written `vMAJOR.MINOR.PATCH`.

| Change | From 1.0.0 | Before 1.0.0 |
|---|---|---|
| Breaking | Major | Minor |
| New, compatible functionality | Minor | Minor |
| Compatible fix | Patch | Patch |

Before 1.0.0, treat any minor upgrade as potentially breaking and read the changelog first.

## What counts as breaking

A change is breaking if users must change their own code, configuration or stored data to keep working. This covers documented interfaces: the HTTP API, command line, configuration, extension interfaces and persisted data formats. Anything undocumented is internal and can change in any release.

Deprecations are announced in the changelog before removal. From 1.0.0, removal happens only in a major release, except where a security fix requires otherwise.

## Changelog

The changelog is kept in `CHANGELOG.md`, which first appears with the first release. [Release Please](https://github.com/googleapis/release-please) derives the version and entries from [Conventional Commit](CONTRIBUTING.md#commit-messages) messages, in a pull request that a maintainer reviews (see [releases](docs/production/release.md)). Entries are grouped by version:

- `feat` and `fix` changes are listed, as are performance improvements.
- Reverts are listed. Other commit types are omitted unless they are breaking.
- Breaking changes are called out with migration steps.
- Security fixes are identified once they can be disclosed.

Write commit summaries that make sense to a user of the project.

A published version is never replaced or reused. A faulty release is superseded by a new version.
