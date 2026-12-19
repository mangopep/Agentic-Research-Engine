# Configuration

!!! info "Status: partly implemented"
    The API and worker load these settings. Domain pack files are not built.

## Sources, highest precedence first

1. Environment variables, prefixed `RAG_`
2. An env file, only when its path is given
3. A directory of secret files, one per setting, only when its path is given
4. Defaults in code

A `.env` file in the working directory is **not** read automatically. A domain pack's settings will sit between the secret files and the defaults.

## Settings

| Variable | Default | Rule |
|---|---|---|
| `RAG_ENVIRONMENT` | `production` | `development`, `test` or `production` |
| `RAG_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING` or `ERROR` |
| `RAG_BIND_HOST` | `127.0.0.1` | |
| `RAG_PORT` | `8000` | 1 to 65535 |
| `RAG_API_TOKEN` | none | At least 32 characters; required when the bind host is not loopback |
| `RAG_DATABASE_HOST` | `127.0.0.1` | |
| `RAG_DATABASE_PORT` | `5432` | 1 to 65535 |
| `RAG_DATABASE_NAME` | `rag` | |
| `RAG_DATABASE_USER` | `rag` | |
| `RAG_DATABASE_PASSWORD` | none | Secret |
| `RAG_S3_ENDPOINT` | none | URL without a path, `https` required in production; no object storage without it |
| `RAG_S3_BUCKET` | `rag-documents` | S3 bucket name |
| `RAG_S3_GROUP_KEYS_DIR` | none | Directory of `<role>/<group>` key files (`rw`, `maint`, `ro`). Required with an endpoint. There is no bucket-wide application key |
| `RAG_OPENSEARCH_URL` | none | `https://host:port` without a path. No indexing or search without it; the index command exits 2 |
| `RAG_OPENSEARCH_CA_FILE` | none | Trust only this authority for the search server's certificate |
| `RAG_OPENSEARCH_INDEXER_PASSWORD` | none | Secret of the account `rag-indexer`, which writes and creates `rag-chunks*` indexes. Credentials are refused over plain HTTP to a non-loopback host |
| `RAG_OPENSEARCH_SEARCHER_PASSWORD` | none | Secret of the read-only account `rag-searcher` |
| `RAG_S3_ADMIN_ACCESS_KEY` | `rag-admin` | Used only by the migration command |
| `RAG_S3_ADMIN_SECRET_KEY` | none | Secret, at least 16 characters |
| `RAG_S3_CA_FILE` | none | Certificate authority for the store; system authorities without it. Verification cannot be disabled |
| `RAG_OTLP_ENDPOINT` | none | `http` or `https` URL of an OTLP collector; nothing is exported without it |
| `RAG_BUILD_COMMIT` | `unknown` | Set by the container build |

Both processes accept `--env-file` and `--secrets-dir`. The API checks the token on every request except health checks. It does not provide TLS.

## Limits

Set with `RAG_LIMITS__<NAME>`, for example `RAG_LIMITS__MAX_REQUEST_BYTES`. The API enforces the request size, time and concurrency limits. The connect timeout bounds database calls, and the shutdown timeout bounds the API's wait for running requests. The model call limit is **not enforced**: nothing calls a model yet.

| Name | Default | Maximum |
|---|---|---|
| `MAX_REQUEST_BYTES` | 1 MiB | 100 MiB |
| `REQUEST_TIMEOUT_SECONDS` | 60 | 3600 |
| `CONNECT_TIMEOUT_SECONDS` | 5 | 60, and not above the request timeout |
| `SHUTDOWN_TIMEOUT_SECONDS` | 30 | 600 |
| `MAX_CONCURRENT_REQUESTS` | 16 | 1000 |
| `MAX_CONCURRENT_MODEL_CALLS` | 2 | 64, and not above concurrent requests |

## Rules

- An invalid value or unknown `RAG_` name stops loading with a message naming it. Rejected values are not repeated in the message.
- Secrets are masked when settings are printed. Never commit them.
- Settings are read once and cannot change afterwards.
