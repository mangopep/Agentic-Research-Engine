# Modules and Boundaries

!!! success "Status: implemented"
    The boundaries and their checks exist. Apart from the shared runtime (errors, request context and limits in `engine.core`; settings, logging and error responses in `apps`), the packages contain no functionality yet.

The code is one installable package, `rag_engine`. For the system design, see the [architecture overview](index.md).

## Dependency direction

```mermaid
flowchart TB
    apps[apps] --> adapters[adapters]
    apps --> domains[domains]
    apps --> services[engine.services]
    domains --> services
    domains --> core[engine.core]
    adapters --> core
    services --> core
```

An arrow means "may import". Imports may skip layers downwards, so `apps` may also import `engine.core`.

| Package | Contains | May import from `rag_engine` |
|---|---|---|
| `engine.core` | Document model, ports, policy interfaces | `engine.core` |
| `engine.services` | Use cases and agent runtime | `engine.core`, `engine.services` |
| `adapters.<name>` | One provider implementation | `engine.core`, itself |
| `domains.<name>` | One domain's configuration, schemas, prompts, policies and tools | `engine`, itself |
| `apps` | Shared runtime: settings, logging, error responses | `engine` |
| `apps.<name>` | One entry point; chooses the domain pack and adapters | Anything above |

## Why

- **Domain independence.** The engine cannot import a domain pack, so nothing specific to one subject, such as research papers, can leak into shared code.
- **Dependency inversion.** Services depend on ports defined in `engine.core`; adapters implement them. Replacing a provider does not change the engine.
- **Low coupling.** Adapters do not import each other, and neither do domain packs, so each can be added, tested or removed alone.
- **One place for wiring.** Only `apps` knows which implementations are in use.

## Third-party imports

The engine may import itself, the standard library (except database modules such as `sqlite3`) and explicitly approved libraries. None is approved yet.

A library can be approved when all of these hold:

- It is useful in any domain, and knows nothing about a particular one.
- It performs no network, database or other infrastructure access on the engine's behalf, and is not a framework or vendor SDK.
- An adapter would be the wrong place for it, because the engine's own types or logic depend on it. Data validation is the expected example.
- Its license and maintenance satisfy the [dependency policy](../development/dependencies.md).

To approve one, add its import name and reason to `APPROVED_THIRD_PARTY` in `tests/architecture/test_engine_imports.py`, in the change that first imports it. The maintainer judges the criteria in review; the test only enforces the list. Everything else that talks to the outside world belongs in `adapters` or `apps`.

## Enforcement

| Rule | Checked by |
|---|---|
| Direction and independence between packages | Import Linter contracts in `pyproject.toml` (`make architecture`) |
| Third-party imports in the engine | `tests/architecture/test_engine_imports.py` (`make test`) |
| The contracts reject forbidden imports | `tests/architecture/test_import_contracts.py` (`make test`) |
| Packaging and import behaviour | `tests/architecture/test_packaging.py` (`make test`) |

The contracts also run as a pre-commit hook.

## What enforcement cannot see

Both checks read source code without running it. They do **not** detect:

- `importlib.import_module()` or `__import__()`, even with a literal module name
- modules named in configuration, environment variables or package entry points and loaded at run time
- code run through `exec`, `eval` or `runpy`
- access to another layer without an import, such as starting a subprocess or opening a service connection with the standard library

Loading domain packs and adapters by configured name belongs in `apps`. Reviewers must check that the engine does not do it.

## Changing the structure

A new top-level package under `rag_engine` fails the check until it is given a place in the layer contract. Change a contract only together with this document and the reason for it. Add further subpackages only when there is code to put in them.
