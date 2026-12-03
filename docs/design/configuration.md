# Configuration

!!! info "Status: target design"
    Not implemented.

## Sources, lowest to highest precedence

1. Defaults in code
2. The domain pack's `pack.yaml`
3. An operator configuration file
4. Environment variables

## Rules

- One typed schema, validated at startup. Unknown keys and invalid values stop the process with a message naming the key.
- Secrets come only from environment variables or mounted files, never from pack or committed files, and are masked in logs.
- There are no default passwords. A missing required secret stops startup.
- Limits (timeouts, sizes, budgets) are configuration with safe defaults; a pack may tighten them but not exceed the operator's maximums.
- The effective configuration, with secrets masked, can be printed for diagnosis.
- Settings that change stored data, such as the embedding model, are recorded with the index and checked at startup.
- No hot reload: change configuration and restart.
