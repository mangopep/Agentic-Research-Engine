# Changelog

## [0.2.0](https://github.com/mangopep/Agentic-Research-Engine/compare/v0.1.0...v0.2.0) (2026-12-03)


### Features

* add a document source interface and a local directory source ([2d94d98](https://github.com/mangopep/Agentic-Research-Engine/commit/2d94d98c93ffa68f84bf842540a6c2e15492601c))
* add coordinated backup and restore for the database and documents ([a141ff3](https://github.com/mangopep/Agentic-Research-Engine/commit/a141ff3f28ff8bac3b2972ec91d72bf881f0c0be))
* add database schema, migrations and a durable job queue ([30f1eb9](https://github.com/mangopep/Agentic-Research-Engine/commit/30f1eb9d54a3ed1393135863d021f689b3968571))
* add object storage for raw documents on SeaweedFS ([391a73f](https://github.com/mangopep/Agentic-Research-Engine/commit/391a73ffc1da3dee94b4a097adb6a30a5c17bb93))
* require TLS and encrypt stored objects at rest ([f62e80d](https://github.com/mangopep/Agentic-Research-Engine/commit/f62e80dfecc680d7b521c868c1b4e1563d08b0aa))


### Bug Fixes

* build the object store credential file in memory ([117c25a](https://github.com/mangopep/Agentic-Research-Engine/commit/117c25a2eae4b0a6d0a092168dab3f0d19488812))
* check the store's port without opening a TLS connection ([6e5d7c3](https://github.com/mangopep/Agentic-Research-Engine/commit/6e5d7c300fa9e75ea21bcbbd7e8ccb82fb040651))
* correct storage reconciliation, failure handling and telemetry ([7864c80](https://github.com/mangopep/Agentic-Research-Engine/commit/7864c80d205eafe50ed8867b53feaa29cc6ed509))
* keep the worker running when reporting fails ([201a047](https://github.com/mangopep/Agentic-Research-Engine/commit/201a0473b40e4bf5ba75faf1e7cc020628205237))
* remove set-user-ID and set-group-ID bits from the image ([de6ff9b](https://github.com/mangopep/Agentic-Research-Engine/commit/de6ff9b1dd8ec4bae235fad474192d01ed919610))

## 0.1.0 (2026-12-03)


### Features

* add API and worker runtime with PostgreSQL ([b3a00da](https://github.com/mangopep/Agentic-Research-Engine/commit/b3a00da96280303a583da8b9af450d248cdbe3dc))
* add metrics, traces, alerts and runbooks ([ace0302](https://github.com/mangopep/Agentic-Research-Engine/commit/ace0302eb572b2e6ff99315a181db5697c305e43))
* add shared runtime foundation ([314c3a0](https://github.com/mangopep/Agentic-Research-Engine/commit/314c3a0cdf6a0977bf51655434bec8195d5b8011))


### Bug Fixes

* close log redaction gaps ([8484ecf](https://github.com/mangopep/Agentic-Research-Engine/commit/8484ecff5448ce6b154afb78115daf3545d059a0))
* make Jaeger opt-in and isolate it from the application network ([1679b5a](https://github.com/mangopep/Agentic-Research-Engine/commit/1679b5a609259254dd02542728d57e8733c77ff1))
