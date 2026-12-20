# Developer commands. Run `make help`. CI calls these same targets.
# Compatible with GNU Make 3.81 (macOS) and later.

UV_RUN := uv run --locked
PYTHON_PATHS := src scripts tests
GITLEAKS := .tools/gitleaks
PYTHON_VERSION := $(shell cat .python-version)
# Standard library only and no project sync, so it runs even when setup is broken.
# Downloads are off so that diagnosing never installs anything.
DOCTOR := UV_PYTHON_DOWNLOADS=never uv run --no-project --python $(PYTHON_VERSION) python scripts/doctor.py
REQUIRE_UV := command -v uv >/dev/null || \
	{ echo "uv is missing: https://docs.astral.sh/uv/getting-started/installation/" >&2; exit 1; }
# Commits checked by `make commits`.
RANGE ?= HEAD

.DEFAULT_GOAL := help
.PHONY: demo demo-down help bootstrap doctor setup lock lock-check format format-check lint lint-fix typecheck test coverage-summary audit-node test-network architecture \
	audit licenses workflows dist smoke bench-database docs-assets docs docs-build docs-check diagrams \
	architecture secrets commits hooks build check clean

##@ Setup
help: ## Show this help
	@awk 'BEGIN {FS = ":.*## "} \
		/^##@ / {printf "\n%s\n", substr($$0, 5)} \
		/^[a-z-]+:.*## / {printf "  %-14s %s\n", $$1, $$2}' $(MAKEFILE_LIST)

bootstrap: ## Check prerequisites, set up, then verify (safe to rerun)
	@$(REQUIRE_UV)
	@uv python find $(PYTHON_VERSION) >/dev/null 2>&1 || { \
		echo "Installing Python $(PYTHON_VERSION) with uv, in your user directory only"; \
		uv python install --no-bin $(PYTHON_VERSION); }
	$(DOCTOR) --prerequisites
	$(MAKE) setup
	$(DOCTOR)

doctor: ## Diagnose the environment without changing it
	@$(REQUIRE_UV)
	@uv python find $(PYTHON_VERSION) >/dev/null 2>&1 || \
		{ echo "Python $(PYTHON_VERSION) is missing: run 'make bootstrap'" >&2; exit 1; }
	@$(DOCTOR)

setup: ## Install locked dependencies, Gitleaks and git hooks
	uv sync --locked
	$(UV_RUN) python scripts/install_tools.py
	$(UV_RUN) pre-commit install
	$(UV_RUN) python scripts/fetch_docs_assets.py

lock: ## Update uv.lock after editing dependencies
	uv lock

lock-check: ## Fail if uv.lock is out of date
	uv lock --check

##@ Quality
format: ## Rewrite files to the standard format
	$(UV_RUN) ruff format $(PYTHON_PATHS)

format-check: ## Fail if any file needs formatting
	$(UV_RUN) ruff format --check $(PYTHON_PATHS)

lint: ## Report lint errors
	$(UV_RUN) ruff check $(PYTHON_PATHS)

lint-fix: ## Apply safe lint fixes
	$(UV_RUN) ruff check --fix $(PYTHON_PATHS)

typecheck: ## Run MyPy in strict mode
	$(UV_RUN) mypy

architecture: ## Check dependency direction between packages
	$(UV_RUN) lint-imports --no-cache

test: ## Run tests that need no network, and report which lines they leave unrun
	$(UV_RUN) pytest -m "not network and not stack and not e2e" --cov --cov-report=term:skip-covered

coverage-summary: ## The coverage of the last `make test`, as a Markdown table (for the CI job summary)
	$(UV_RUN) coverage report --format=markdown --skip-covered

test-network: ## Run tests that need the package index
	$(UV_RUN) pytest -m network

##@ Security and history
audit: ## Check locked dependencies for known vulnerabilities (needs network)
	@mkdir -p .tools
	uv export --locked --all-groups --no-emit-project --quiet -o .tools/audit-requirements.txt
	$(UV_RUN) pip-audit --require-hashes --disable-pip -r .tools/audit-requirements.txt

audit-node: ## Check the Mermaid tooling's lockfile for known vulnerabilities (needs npm and network)
	cd tools/mermaid && npm audit --package-lock-only --audit-level=high

licenses: ## Check dependency licenses against the policy
	$(UV_RUN) python scripts/check_licenses.py

workflows: ## Lint and security-check the GitHub Actions configuration
	.tools/actionlint -shellcheck= -pyflakes=
	$(UV_RUN) zizmor $(if $(GH_TOKEN),,--offline) .github

secrets: ## Scan history, uncommitted changes and untracked files for secrets
	@test -x $(GITLEAKS) || { echo "gitleaks is missing: run 'make bootstrap'" >&2; exit 1; }
	$(GITLEAKS) git --redact --verbose --no-banner .
	$(GITLEAKS) git --redact --verbose --no-banner --pre-commit .
	$(GITLEAKS) git --redact --verbose --no-banner --pre-commit --staged .
	$(UV_RUN) python scripts/scan_untracked.py

commits: ## Check commit messages and sign-off (RANGE=origin/main..HEAD)
	$(UV_RUN) python scripts/check_commits.py --range "$(RANGE)"

##@ Local stack
local-secrets: ## Create missing secret files for Docker Compose (never overwrites)
	$(UV_RUN) python scripts/local_secrets.py

test-models: ## Test the Ollama adapter against a real local server and model (needs ollama and nomic-embed-text)
	$(UV_RUN) pytest -m "model and not stack"

test-security: ## Real-stack security: clients, isolation, hostile uploads, injection (needs Docker, ollama, the benchmark papers)
	$(UV_RUN) pytest tests/integration/test_security_stack.py -m "stack and model"

test-e2e: ## Real-browser acceptance against the running application (make demo first; needs uv sync --group e2e)
	$(UV_RUN) pytest -m e2e tests/e2e

test-stack: ## Build the containers and test startup, failure and recovery (needs Docker)
	$(UV_RUN) pytest -m "stack and not benchmark and not model"

bench-reconcile: ## Measure save latency during reconciliation on a quiet host, about 40 minutes (needs Docker)
	$(UV_RUN) pytest -m benchmark tests/integration/test_reconcile_diagnostic.py

bench-storage: ## Load object storage and compare with targets (needs Docker)
	$(UV_RUN) python scripts/bench_storage.py

soak-storage: ## Run mixed storage load with injected faults for MINUTES (default 30; needs Docker)
	$(UV_RUN) python scripts/soak_storage.py $(MINUTES)

memory-storage: ## Measure the object store's memory over repeating load (needs Docker; about 30 minutes)
	$(UV_RUN) python scripts/memory_trend_storage.py
demo: ## Start the whole application with real papers and print where to open it (Docker, network, ollama)
	$(UV_RUN) python scripts/demo.py up $(if $(PAPERS),--papers $(PAPERS),)

demo-down: ## Stop the demo (FORGET=1 also deletes its data)
	$(UV_RUN) python scripts/demo.py down $(if $(FORGET),--forget,)

live-ingest: ## Ingest real PMC articles into the real stack (needs Docker and network)
	$(UV_RUN) python scripts/live_ingest.py $(MAX)

live-pipeline: ## One run of the whole pipeline on real PMC articles with a real Ollama model (needs Docker, network, ollama)
	$(UV_RUN) python scripts/live_pipeline.py $(MAX)

image: ## Build the project images for this machine
	docker build --build-arg BUILD_COMMIT=$$(git rev-parse HEAD) --tag rag-engine:local .
	docker build --pull --tag rag-engine-postgres:local deploy/postgres
	docker build --pull --tag rag-engine-jaeger:local deploy/jaeger
	docker build --pull --tag rag-engine-objectstore:local deploy/objectstore
	docker build --pull --tag rag-engine-opensearch:local deploy/opensearch

scan: ## Scan the built images and Dockerfiles with Trivy (needs Docker and network)
	$(UV_RUN) python scripts/install_tools.py trivy
	.tools/trivy config --exit-code 1 --severity HIGH,CRITICAL Dockerfile
	.tools/trivy config --exit-code 1 --severity HIGH,CRITICAL deploy/postgres
	.tools/trivy image --scanners vuln,secret --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 rag-engine:local
	.tools/trivy image --scanners vuln,secret --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --ignorefile deploy/accepted/postgres.yaml rag-engine-postgres:local
	.tools/trivy config --exit-code 1 --severity HIGH,CRITICAL deploy/jaeger
	.tools/trivy config --exit-code 1 --severity HIGH,CRITICAL deploy/objectstore
	.tools/trivy config --exit-code 1 --severity HIGH,CRITICAL deploy/opensearch
	.tools/trivy image --scanners vuln,secret --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 rag-engine-opensearch:local
	.tools/trivy image --scanners vuln,secret --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 rag-engine-objectstore:local
	.tools/trivy image --scanners vuln --severity HIGH,CRITICAL --ignore-unfixed --exit-code 1 --ignorefile deploy/accepted/jaeger.yaml rag-engine-jaeger:local
	$(UV_RUN) python scripts/scan_images.py linux/$$(docker version --format '{{.Server.Arch}}')

smoke: ## Start the built image, check health and version, stop it (after make image)
	$(UV_RUN) python scripts/smoke_image.py $$(git rev-parse HEAD)

bench-database: ## Load-test the database layer against its targets (needs Docker)
	$(UV_RUN) python scripts/bench_database.py

##@ Documentation
docs-assets: ## Fetch the pinned Mermaid bundle the site serves
	$(UV_RUN) python scripts/fetch_docs_assets.py

docs: docs-assets ## Preview the documentation site
	$(UV_RUN) mkdocs serve

docs-build: docs-assets ## Build the site into site/, failing on any warning
	$(UV_RUN) mkdocs build --strict

docs-check: docs-build ## Strict build and link tests
	$(UV_RUN) pytest tests/docs -q

diagrams: ## Check Mermaid syntax (needs the Node.js version in .node-version)
	@command -v npm >/dev/null || { echo "Node.js 24 is needed (see .node-version): https://nodejs.org/" >&2; exit 1; }
	npm ci --prefix tools/mermaid --ignore-scripts --no-audit --no-fund --silent
	npm audit --prefix tools/mermaid
	node tools/mermaid/validate.mjs $$(git ls-files '*.md')

##@ Everything
hooks: ## Run all pre-commit hooks on tracked files
	$(UV_RUN) pre-commit run --all-files

check: lock-check format-check lint typecheck architecture test test-network secrets audit licenses workflows docs-check dist commits hooks ## Run every gate, as CI will

build: ## Build the wheel and source distribution
	uv build

dist: ## Build the distributions, install each in a new environment, write checksums
	$(UV_RUN) python scripts/check_dist.py

clean: ## Remove caches and build output (keeps .venv, .tools and all data)
	rm -rf .mypy_cache .pytest_cache .ruff_cache dist site
	find $(PYTHON_PATHS) -type d -name __pycache__ -prune -exec rm -rf {} +
