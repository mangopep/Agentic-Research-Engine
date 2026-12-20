"""Typed settings shared by the entry points.

Precedence, highest first: environment variables, an env file, a directory of secret files, defaults.
No file is read unless the caller names it, so a `.env` in the working directory has no effect.
"""

import ipaddress
import math
import os
import zlib
from collections import Counter
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, ValidationError, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict, SettingsError

from rag_engine.adapters.crossencoder import pinned
from rag_engine.engine.core.errors import EngineError
from rag_engine.engine.core.limits import Limits

PREFIX = "RAG_"
MIN_TOKEN_LENGTH = 32
MIN_TOKEN_DISTINCT = 10  # a token made of a few repeated characters is a password in disguise
MIN_TOKEN_BITS_PER_CHARACTER = 3.0  # Shannon entropy of its characters; generated tokens measure about 5
MIN_TOKEN_COMPRESSED_SHARE = 0.75  # a token that repeats itself shrinks; a random one does not


def token_weakness(token: str) -> str:
    """Why an operator-chosen token is guessable, or "" when it looks random enough.

    The supported way to get a token is `scripts/local_secrets.py` or `scripts/principals.py add`, which draw
    256 random bits. This only stops the obvious mistakes of a hand-typed one (`aaaa...`, `abcabc...`):
    a floor, not a proof of randomness.
    """
    if len(set(token)) < MIN_TOKEN_DISTINCT:
        return f"it uses only {len(set(token))} different characters"
    counts = Counter(token)
    bits = -sum(n / len(token) * math.log2(n / len(token)) for n in counts.values())
    if bits < MIN_TOKEN_BITS_PER_CHARACTER:
        return f"its characters carry {bits:.1f} bits each, too regular for a secret"
    if len(zlib.compress(token.encode(), 9)) / len(token) < MIN_TOKEN_COMPRESSED_SHARE:
        return "it repeats itself"
    return ""


class ConfigurationError(EngineError):
    code = "configuration-error"
    title = "Invalid configuration"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix=PREFIX,
        env_nested_delimiter="__",
        extra="forbid",
        frozen=True,
        # Error messages must not repeat a rejected value: it may be a secret.
        hide_input_in_errors=True,
    )

    environment: Literal["development", "test", "production"] = "production"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    bind_host: str = "127.0.0.1"
    port: int = Field(default=8000, ge=1, le=65535)
    api_token: SecretStr | None = Field(default=None, min_length=MIN_TOKEN_LENGTH)
    # Named clients with roles and collections (token hashes only); see apps/principals.py.
    principals_file: Path | None = None
    database_host: str = "127.0.0.1"
    database_port: int = Field(default=5432, ge=1, le=65535)
    database_name: str = "rag"
    database_user: str = "rag"
    database_password: SecretStr | None = Field(default=None, min_length=1)
    s3_endpoint: str | None = Field(default=None, pattern=r"^(https?://[^\s@/]+)?$")
    s3_bucket: str = Field(default="rag-documents", pattern=r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
    # Keys of the trust groups, as `<role>/<group>` files (see scripts/trust_groups.py). The
    # application has no bucket-wide key: each collection uses its own group's key.
    s3_group_keys_dir: Path | None = None
    s3_admin_access_key: str = "rag-admin"  # used only to create the bucket
    s3_admin_secret_key: SecretStr | None = Field(default=None, min_length=16)
    # The store's metrics address, used to tell a full store from an outage and to report capacity.
    s3_capacity_url: str | None = Field(default=None, pattern=r"^(https?://[^\s@]+)?$")
    s3_ca_file: Path | None = None  # trust only this authority for the store's certificate
    # Rights. An arrangement with arXiv is a human step: this stays empty until one is recorded, and
    # then arXiv content is allowed only for papers whose licence permits each use.
    arxiv_arrangement: str | None = Field(default=None, min_length=1, max_length=200)
    # A commercial deployment also needs the commercial right for everything it ingests.
    commercial_deployment: bool = False
    otlp_endpoint: str | None = Field(default=None, pattern=r"^(https?://[^\s@]+)?$")
    # The Ollama server that makes embeddings. Without it the processing stage does not run. The prefixes
    # are the model's own convention (nomic-embed-text wants these two); other models want none.
    ollama_url: str | None = Field(default=None, pattern=r"^(https?://[^\s@/]+)?$")
    embedding_model: str = Field(default="nomic-embed-text", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,100}$")
    embedding_document_prefix: str = Field(default="search_document: ", max_length=64)
    embedding_query_prefix: str = Field(default="search_query: ", max_length=64)
    # The search index. Without an address nothing is indexed and nothing is searched. Two accounts, so
    # that the question-answering path can only read: the indexing job writes (opensearch_indexer_password),
    # the API reads (opensearch_searcher_password). The administrator's password is never given to the
    # application.
    opensearch_url: str | None = Field(default=None, pattern=r"^(https?://[^\s@/]+)?$")
    opensearch_ca_file: Path | None = None
    opensearch_indexer_user: str = "rag-indexer"
    opensearch_indexer_password: SecretStr | None = Field(default=None, min_length=1)
    opensearch_searcher_user: str = "rag-searcher"
    opensearch_searcher_password: SecretStr | None = Field(default=None, min_length=1)
    # The model that writes answers (and judges passages when reranking is on), and where the versioned
    # prompts are. Answers need the Ollama server and the search index above.
    chat_model: str = Field(default="qwen2.5:7b-instruct", pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,100}$")
    # Reranking, asked for per request as "fast" or "precise" (ADR 0018). Fast is a small cross-encoder on the
    # CPU; it needs the `rerank` extra and is simply unavailable without it. Precise asks the chat model about
    # each passage. Each reads at most `pool` fused candidates and is cut off after `timeout` seconds, when
    # the fused order is kept and the response says so.
    rerank_fast_model: str = Field(
        default="Xenova/ms-marco-MiniLM-L-6-v2", pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,100}$"
    )
    rerank_fast_pool: int = Field(default=20, ge=1, le=50)
    rerank_fast_timeout_seconds: float = Field(default=3.0, gt=0, le=60)
    rerank_precise_pool: int = Field(default=20, ge=1, le=50)
    rerank_precise_timeout_seconds: float = Field(default=120.0, gt=0, le=600)
    rerank_cache_dir: Path | None = None
    # Optional: also show model calls in a Langfuse that you run. Without all three nothing is sent.
    langfuse_url: str | None = Field(default=None, pattern=r"^(https?://[^\s@/]+)?$")
    langfuse_public_key: SecretStr | None = Field(default=None, min_length=1)
    langfuse_secret_key: SecretStr | None = Field(default=None, min_length=1)
    # A model also checks that each sentence follows from the passages it cites, and an answer says whether
    # that was done. Off, answers say only that numbers and citations were checked.
    check_support: bool = True
    support_threshold: float = Field(default=0.5, gt=0, lt=1)
    answer_prompt_version: int | None = Field(
        default=None, ge=1, le=99
    )  # pin an answer prompt; none: the newest
    prompts_dir: Path = Path("prompts")
    build_commit: str = "unknown"  # set by the container build
    limits: Limits = Limits()

    @field_validator(
        "opensearch_url", "langfuse_url", "langfuse_public_key", "langfuse_secret_key", mode="before"
    )
    @classmethod
    def empty_search_address_is_none(cls, value: object) -> object:
        """Compose passes an empty address when no search index is configured."""
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("api_token")
    @classmethod
    def api_token_is_not_obviously_guessable(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and (weak := token_weakness(value.get_secret_value())):
            raise ValueError(
                f"RAG_API_TOKEN is too guessable: {weak}; make one with scripts/local_secrets.py"
            )
        return value

    @field_validator("rerank_fast_model")
    @classmethod
    def rerank_model_is_a_pinned_one(cls, value: str) -> str:
        known = pinned.known_models()
        if value not in known:
            raise ValueError(
                f"RAG_RERANK_FAST_MODEL {value!r} is not a pinned model ({', '.join(known)}); "
                "add one to rerankers.json with scripts/pin_reranker.py after review"
            )
        return value

    @field_validator("arxiv_arrangement", mode="before")
    @classmethod
    def empty_arrangement_is_none(cls, value: object) -> object:
        """Compose passes `${RAG_ARXIV_ARRANGEMENT:-}`, which is empty until an arrangement is recorded.
        Empty means unset, as for the other optional settings; it must not stop every command."""
        return None if isinstance(value, str) and not value.strip() else value

    @model_validator(mode="after")
    def require_token_beyond_this_machine(self) -> "Settings":
        if not is_loopback(self.bind_host) and self.api_token is None and self.principals_file is None:
            raise ValueError(
                f"{PREFIX}API_TOKEN is required (or {PREFIX}PRINCIPALS_FILE) when "
                f"{PREFIX}BIND_HOST is not a loopback address"
            )
        return self

    @model_validator(mode="after")
    def require_encrypted_storage_in_production(self) -> "Settings":
        if self.environment == "production" and (self.s3_endpoint or "").startswith("http://"):
            raise ValueError(f"{PREFIX}S3_ENDPOINT must use https in production")
        return self

    def secret_values(self) -> tuple[str, ...]:
        """Values the log redactor must never let through."""
        secrets = (
            self.api_token,
            self.database_password,
            self.s3_admin_secret_key,
            self.opensearch_indexer_password,
            self.opensearch_searcher_password,
            self.langfuse_public_key,
            self.langfuse_secret_key,
        )
        values = [s.get_secret_value() for s in secrets if s]
        if self.s3_group_keys_dir and self.s3_group_keys_dir.is_dir():
            values += [
                path.read_text().strip() for path in self.s3_group_keys_dir.glob("*/*") if path.is_file()
            ]
        return tuple(v for v in values if v)


def is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def unknown_variables(environ: Mapping[str, str]) -> list[str]:
    """Prefixed variables that match no setting, which are almost always typing mistakes."""
    known = set(Settings.model_fields)
    return sorted(
        name
        for name in environ
        if name.upper().startswith(PREFIX) and name[len(PREFIX) :].lower().split("__")[0] not in known
    )


def load_settings(env_file: Path | None = None, secrets_dir: Path | None = None) -> Settings:
    """Build and validate settings, or raise ConfigurationError naming every problem."""
    if unknown := unknown_variables(os.environ):
        raise ConfigurationError(f"unknown settings: {', '.join(unknown)}")
    for path in (env_file, secrets_dir):
        if path is not None and not path.exists():
            raise ConfigurationError(f"configuration path does not exist: {path}")
    try:
        return Settings(_env_file=env_file, _secrets_dir=secrets_dir)
    except ValidationError as error:
        problems = (
            f"{'.'.join(map(str, item['loc'])) or 'settings'}: {item['msg']}"
            for item in error.errors(include_input=False)
        )
        raise ConfigurationError("; ".join(problems)) from None
    except SettingsError as error:
        raise ConfigurationError(str(error)) from None
