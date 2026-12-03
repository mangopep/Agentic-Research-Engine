# Contributing

Thank you for helping. This guide covers setup, testing, commits and pull requests. For questions see [SUPPORT.md](SUPPORT.md). Report vulnerabilities as described in [SECURITY.md](SECURITY.md), never in a public issue.

## Before you start

- Open an [issue](https://github.com/mangopep/Agentic-Research-Engine/issues) before a substantial change, so the approach can be agreed first. Small fixes can go straight to a pull request.
- Read the [architecture](README.md#architecture), and the [dependency rules](docs/architecture/modules.md), which are checked automatically.

## Set up

You need:

- macOS on Apple silicon, or Linux on x86_64 or ARM64
- Git 2.30 or later
- GNU Make
- [uv](https://docs.astral.sh/uv/getting-started/installation/), in the version range set by `required-version` in [pyproject.toml](pyproject.toml)

Fork the repository, clone your fork, then run:

```sh
git config user.name "Your Name"
git config user.email "you@example.com"
make bootstrap
```

`make bootstrap` is safe to rerun. It installs the locked Python dependencies into `.venv`, a pinned secret scanner and workflow linter into `.tools` and the Git hooks into your clone. If the required Python version is missing, `uv` installs it in your user directory. Docker is needed only to run the local stack and the container tests.

If something fails, run `make doctor`. It changes nothing and prints a suggested fix for each problem. The two `git config` commands above apply to this clone only.

## Make changes

Create a short-lived branch from `main`. Keep each pull request to one concern.

| Command | Purpose |
|---|---|
| `make help` | List all commands |
| `make format` | Rewrite files to the standard format |
| `make lint` | Report lint errors |
| `make typecheck` | Type-check in strict mode |
| `make architecture` | Check dependency direction between packages |
| `make test` | Run the tests that need no network, after setup |
| `make test-network` | Run the tests that need the package index |
| `make secrets` | Scan for secrets, including untracked files |
| `make audit` | Check dependencies for known vulnerabilities (needs network) |
| `make licenses` | Check dependency licenses against the policy |
| `make workflows` | Check the GitHub Actions configuration |
| `make docs` | Preview the [documentation](docs/development/documentation.md) |
| `make docs-check` | Build the documentation strictly and check links |
| `make check` | Run every local quality gate (needs network) |

Run `make check` before opening a pull request. [Continuous integration](docs/development/ci.md) runs the same command.

## Testing

- Add or update tests with every behaviour change. A bug fix includes a test that fails without the fix.
- Tests live in `tests/`. To run one file: `uv run --locked pytest path/to/test_file.py`
- Tests must not depend on paid services or real credentials. Never commit private or non-redistributable data as a fixture.
- Warnings are treated as errors.

## Dependencies

Follow the [dependency and licensing policy](docs/development/dependencies.md). After editing dependencies in `pyproject.toml`, run `make lock` and commit `uv.lock` in the same change.

## Commit messages

Commits follow [Conventional Commits](https://www.conventionalcommits.org/):

```text
type(optional-scope): summary

Optional body explaining why.

Signed-off-by: Your Name <you@example.com>
```

- Types: `build`, `chore`, `ci`, `docs`, `feat`, `fix`, `perf`, `refactor`, `revert`, `style`, `test`
- The subject line is at most 72 characters, followed by a blank line before any body.
- Mark a breaking change with `!` after the type or scope, and describe it in the body.
- Git's default `Revert "..."` subject is rejected. Use `revert: summary`.

## Developer Certificate of Origin

Every commit must be signed off. By signing off you certify the [Developer Certificate of Origin](https://developercertificate.org/): in short, that you have the right to submit the work under this project's license. No separate contributor agreement is required.

```sh
git commit -s
```

The sign-off email must match the commit author's email. It becomes part of the public history, so you may prefer your GitHub `noreply` address.

To add a missing sign-off:

```sh
git commit --amend -s --no-edit       # latest commit
git rebase --signoff origin/main      # every commit on your branch
```

Only rewrite commits that are your own. A branch you already pushed then needs `git push --force-with-lease`.

A Git hook checks each message. To check a whole branch: `make commits RANGE=origin/main..HEAD`

## Pull requests

- Fill in the pull request template, explaining what changed and why.
- Include tests and documentation in the same pull request.
- State what you verified and what you could not.
- Update your branch if `main` has moved in a way that conflicts.

Review is done on a best-effort basis.

## Licensing of contributions

Contributions are accepted under the [Apache License 2.0](LICENSE). Do not submit code, data or documents you are not entitled to license that way.
