# Configuration

!!! info "Status: partly implemented"
    Typed settings, validation, precedence and secret masking exist. No process loads them yet, and domain pack files are not built.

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

Nothing checks the token on requests yet, because there is no API. Do not expose a service on the strength of this setting.

## Limits

Set with `RAG_LIMITS__<NAME>`, for example `RAG_LIMITS__MAX_REQUEST_BYTES`. These are the contract every entry point must apply; **nothing enforces them yet**.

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
