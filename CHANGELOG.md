# Changelog

## [0.2.0](https://github.com/mangopep/Agentic-Research-Engine/compare/v0.1.0...v0.2.0) (2026-12-12)


### Features

* add a document source interface and a local directory source ([2d94d98](https://github.com/mangopep/Agentic-Research-Engine/commit/2d94d98c93ffa68f84bf842540a6c2e15492601c))
* add a PDF extractor comparison against JATS references ([3bd2d0e](https://github.com/mangopep/Agentic-Research-Engine/commit/3bd2d0e38633c796375240c3d1164b0b63eed533))
* add coordinated backup and restore for the database and documents ([a141ff3](https://github.com/mangopep/Agentic-Research-Engine/commit/a141ff3f28ff8bac3b2972ec91d72bf881f0c0be))
* add database schema, migrations and a durable job queue ([30f1eb9](https://github.com/mangopep/Agentic-Research-Engine/commit/30f1eb9d54a3ed1393135863d021f689b3968571))
* add object storage for raw documents on SeaweedFS ([391a73f](https://github.com/mangopep/Agentic-Research-Engine/commit/391a73ffc1da3dee94b4a097adb6a30a5c17bb93))
* decide what a document's rights allow, for any source ([cec7b4c](https://github.com/mangopep/Agentic-Research-Engine/commit/cec7b4cb3d0cfb31fcf1e40faf6abdffabc1fa64))
* delete unused objects under per-object locks ([2b6f2df](https://github.com/mangopep/Agentic-Research-Engine/commit/2b6f2df8943de42a568f5c3a37a7cd85cec4fbd4))
* discover and download arXiv papers securely ([5a7eb75](https://github.com/mangopep/Agentic-Research-Engine/commit/5a7eb75a57308cc4b429cbd8b3baa1cdb539f58a))
* embed chunks in bounded batches and refuse untrustworthy vectors ([e8ce0c6](https://github.com/mangopep/Agentic-Research-Engine/commit/e8ce0c66d87ed8c95ee88ba7c08f271d0506acc3))
* embed with a local Ollama server, with bounded calls ([58c8f7f](https://github.com/mangopep/Agentic-Research-Engine/commit/58c8f7ffacecf167f15758213c8ff796f654493d))
* enforce rights in stored documents and keep permitted metadata ([daa341e](https://github.com/mangopep/Agentic-Research-Engine/commit/daa341ecd3944c34693d3c62c4be4276948f8700))
* extract JATS articles into blocks that keep structure and numbers ([51d1038](https://github.com/mangopep/Agentic-Research-Engine/commit/51d10384feec28a81ce1a89a5a416d84e8785006))
* give each trust group its own storage keys and prefix ([b2fc56c](https://github.com/mangopep/Agentic-Research-Engine/commit/b2fc56cb2e3d4998f48324e5d83d05472f2dde9e))
* keep rights decisions and pending deletions in PostgreSQL ([0e8a794](https://github.com/mangopep/Agentic-Research-Engine/commit/0e8a794c30786df85d96d3a794aedc23656c1a17))
* let a reconciliation ask for a busy collection, for a bounded time ([cf851c2](https://github.com/mangopep/Agentic-Research-Engine/commit/cf851c28635b4837ef82bc1f811eadb9cca517b1))
* let a source's terms carry a notice and name PMC licences ([fe7e936](https://github.com/mangopep/Agentic-Research-Engine/commit/fe7e936d5865885f47943c2729008921391ed17a))
* read PMC open access articles under their own licences ([5376db7](https://github.com/mangopep/Agentic-Research-Engine/commit/5376db793f8ac418d7b96fb8a451bffbbe9f0cfa))
* record metrics, spans and logs for chunking and embedding ([2e9c7fa](https://github.com/mangopep/Agentic-Research-Engine/commit/2e9c7fa2b4ffd4109a485d4fd8dc7fe3d342414f))
* record which trust group each collection belongs to ([dc57100](https://github.com/mangopep/Agentic-Research-Engine/commit/dc57100ae95b7887d3a432a361ce2c2f4b02bf1d))
* require TLS and encrypt stored objects at rest ([f62e80d](https://github.com/mangopep/Agentic-Research-Engine/commit/f62e80dfecc680d7b521c868c1b4e1563d08b0aa))
* separate retraction from withdrawal ([6c7a5c6](https://github.com/mangopep/Agentic-Research-Engine/commit/6c7a5c681257babcf058154601174e279982600f))
* split extracted documents into section-aware, token-limited chunks ([8c579ef](https://github.com/mangopep/Agentic-Research-Engine/commit/8c579ef5d00e21561ef1d6731ab5ff4e73710aec))
* tell a full object store from an outage and alert on capacity ([7bc579e](https://github.com/mangopep/Agentic-Research-Engine/commit/7bc579e71b071ee3d698685ae24573366522c50d))
* turn discovery into jobs and run them behind the rights gate ([e01eb48](https://github.com/mangopep/Agentic-Research-Engine/commit/e01eb48bdd0833e117a409a72e9ac53679b0175a))
* use each group's own storage key in the application ([231db80](https://github.com/mangopep/Agentic-Research-Engine/commit/231db8080e16305e353eba8af72d678bc2ed8fd3))
* withdraw metadata and source links when their right ends ([577de8e](https://github.com/mangopep/Agentic-Research-Engine/commit/577de8ea56a6747230c762f6c6d949cbb5d54677))


### Bug Fixes

* ask for recorded keys a page at a time when reconciling ([bb3643d](https://github.com/mangopep/Agentic-Research-Engine/commit/bb3643dbc73e3eaf32ffefa36785b2bd27f8d187))
* build the object store credential file in memory ([117c25a](https://github.com/mangopep/Agentic-Research-Engine/commit/117c25a2eae4b0a6d0a092168dab3f0d19488812))
* cap the object store's Go heap at the value its memory run measured ([210f271](https://github.com/mangopep/Agentic-Research-Engine/commit/210f271b67c0cb3612328c5f3b4c94e62572ed96))
* check the store's port without opening a TLS connection ([6e5d7c3](https://github.com/mangopep/Agentic-Research-Engine/commit/6e5d7c300fa9e75ea21bcbbd7e8ccb82fb040651))
* correct storage reconciliation, failure handling and telemetry ([7864c80](https://github.com/mangopep/Agentic-Research-Engine/commit/7864c80d205eafe50ed8867b53feaa29cc6ed509))
* delete unused objects in one call under the lock ([367d177](https://github.com/mangopep/Agentic-Research-Engine/commit/367d177be1522e79d41a77974ac375ab0e3040b6))
* give maintenance locks their own connections ([349e738](https://github.com/mangopep/Agentic-Research-Engine/commit/349e7385dac177fcd58ea293688900eedcdd5fc7))
* keep a withdrawn version's object until it is deleted ([b766a37](https://github.com/mangopep/Agentic-Research-Engine/commit/b766a37175756410fb9d58e55bd61f1ba2ce9594))
* keep sentence splitting linear on very long texts ([19d5563](https://github.com/mangopep/Agentic-Research-Engine/commit/19d55635429956bce9ddd0913234eef7ab176dae))
* keep the worker running when reporting fails ([201a047](https://github.com/mangopep/Agentic-Research-Engine/commit/201a0473b40e4bf5ba75faf1e7cc020628205237))
* let arguments given to the groups command be added to it ([f36a81c](https://github.com/mangopep/Agentic-Research-Engine/commit/f36a81c1334b6992f18a730741f2e0af402b28ea))
* list a collection's objects before taking its exclusive lock ([bede747](https://github.com/mangopep/Agentic-Research-Engine/commit/bede747ea9dfbddb9638e59594727bace31673e2))
* list once and judge under the lock, retrying only the judging ([5d6b54b](https://github.com/mangopep/Agentic-Research-Engine/commit/5d6b54b9df27e3fc4bd0f8af647dc58b4df61016))
* lock only for objects that are old and unreferenced ([91bf7bc](https://github.com/mangopep/Agentic-Research-Engine/commit/91bf7bcaadaae9aacaf8112f3b29fe75b99bd689))
* make the .tools hook see a symbolic link ([ef7930c](https://github.com/mangopep/Agentic-Research-Engine/commit/ef7930ca2e563bfe4ea9bc6509e6d42444ca1d0f))
* make the object store start script's name checks locale-independent ([145bceb](https://github.com/mangopep/Agentic-Research-Engine/commit/145bceb7821980bc85108efec88aea0724e5616a))
* move Grafana to 13.3.3 for a zstd denial-of-service fix ([b3914ff](https://github.com/mangopep/Agentic-Research-Engine/commit/b3914ff209755897d60ea2b8bfc3f28d9238a11d))
* pass the profiling flag to the server command ([6bb8234](https://github.com/mangopep/Agentic-Research-Engine/commit/6bb823408f52f2c0358381ce0b0b678c8443cf4d))
* pause between pages when reconciling so saves are not slowed ([24b52bd](https://github.com/mangopep/Agentic-Research-Engine/commit/24b52bd39f09e7188fc6700b687e0ab0cf88c6ef))
* remove set-user-ID and set-group-ID bits from the image ([de6ff9b](https://github.com/mangopep/Agentic-Research-Engine/commit/de6ff9b1dd8ec4bae235fad474192d01ed919610))
* report a failure taking the collection lock as retryable ([30f4089](https://github.com/mangopep/Agentic-Research-Engine/commit/30f4089eb3f4bde32c41c3560424bca614f8b205))
* take the lock only to judge the objects old enough to delete ([0fbc5bd](https://github.com/mangopep/Agentic-Research-Engine/commit/0fbc5bd52abb71eb010d7238546ab61e7626515d))
* upgrade OpenSSL in the image until the base includes the fixes ([c9bf7b3](https://github.com/mangopep/Agentic-Research-Engine/commit/c9bf7b3f503236748057b769849cb55b17d26e89))
* upgrade the C library in the image until the base includes the fix ([eaa6c20](https://github.com/mangopep/Agentic-Research-Engine/commit/eaa6c206518ec6d86c4113b98e60641aabf909d2))
* wait briefly for the reconciliation request instead of trying once ([a64118c](https://github.com/mangopep/Agentic-Research-Engine/commit/a64118c221f1efee985ae697782ab418183a7396))

## 0.1.0 (2026-12-03)


### Features

* add API and worker runtime with PostgreSQL ([b3a00da](https://github.com/mangopep/Agentic-Research-Engine/commit/b3a00da96280303a583da8b9af450d248cdbe3dc))
* add metrics, traces, alerts and runbooks ([ace0302](https://github.com/mangopep/Agentic-Research-Engine/commit/ace0302eb572b2e6ff99315a181db5697c305e43))
* add shared runtime foundation ([314c3a0](https://github.com/mangopep/Agentic-Research-Engine/commit/314c3a0cdf6a0977bf51655434bec8195d5b8011))


### Bug Fixes

* close log redaction gaps ([8484ecf](https://github.com/mangopep/Agentic-Research-Engine/commit/8484ecff5448ce6b154afb78115daf3545d059a0))
* make Jaeger opt-in and isolate it from the application network ([1679b5a](https://github.com/mangopep/Agentic-Research-Engine/commit/1679b5a609259254dd02542728d57e8733c77ff1))
