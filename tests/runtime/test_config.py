import os
import string
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from rag_engine.apps.config import ConfigurationError, Settings, load_settings

TOKEN = "".join(string.ascii_letters[(i * 11) % 52] for i in range(40))  # varied, but not a secret


def test_defaults_are_safe() -> None:
    settings = load_settings()
    assert (settings.environment, settings.bind_host, settings.api_token) == ("production", "127.0.0.1", None)
    assert settings.limits.max_request_bytes == 1024 * 1024


@pytest.mark.parametrize("empty", ["", "   "])
def test_an_empty_arxiv_arrangement_means_none_is_recorded(
    monkeypatch: pytest.MonkeyPatch, empty: str
) -> None:
    """Compose passes `${RAG_ARXIV_ARRANGEMENT:-}`; the first real Airflow run failed on every task
    with "String should have at least 1 character" until empty counted as unset."""
    monkeypatch.setenv("RAG_ARXIV_ARRANGEMENT", empty)
    assert load_settings().arxiv_arrangement is None
    monkeypatch.setenv("RAG_ARXIV_ARRANGEMENT", "agreement-2026-12")
    assert load_settings().arxiv_arrangement == "agreement-2026-12"


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.10", "example.org"])  # noqa: S104
def test_token_is_required_beyond_this_machine(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    monkeypatch.setenv("RAG_BIND_HOST", host)
    with pytest.raises(ConfigurationError, match="RAG_API_TOKEN is required"):
        load_settings()
    monkeypatch.setenv("RAG_API_TOKEN", TOKEN)
    assert load_settings().bind_host == host


@pytest.mark.parametrize(
    ("name", "value", "expected"),
    [
        ("RAG_PORT", "0", "port"),
        ("RAG_PORT", "eighty", "port"),
        ("RAG_LOG_LEVEL", "LOUD", "log_level"),
        ("RAG_API_TOKEN", "short", "api_token"),
        ("RAG_LIMITS__REQUEST_TIMEOUT_SECONDS", "0", "request_timeout_seconds"),
        ("RAG_LIMITS__MAX_CONCURRENT_MODEL_CALLS", "99", "max_concurrent_model_calls"),
        ("RAG_LIMITS__CONNECT_TIMEOUT_SECONDS", "61", "connect_timeout_seconds"),
        ("RAG_LIMITS__MAX_REQUEST_BYTE", "10", "limits"),
        ("RAG_LIMITS", "not json", "limits"),
        ("RAG_PROT", "80", "unknown settings: RAG_PROT"),
    ],
)
def test_invalid_value_is_reported_by_name(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, expected: str
) -> None:
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError, match=expected):
        load_settings()


def test_rejected_secret_is_not_repeated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_API_TOKEN", "hunter2-short")
    with pytest.raises(ConfigurationError) as raised:
        load_settings()
    assert "hunter2" not in str(raised.value)


def test_secret_is_masked_when_settings_are_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RAG_API_TOKEN", TOKEN)
    settings = load_settings()
    assert TOKEN not in repr(settings)
    assert TOKEN not in settings.model_dump_json()
    assert settings.secret_values() == (TOKEN,)


def test_precedence_is_environment_then_env_file_then_secret_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    (secrets / "RAG_PORT").write_text("1001")
    (secrets / "RAG_LOG_LEVEL").write_text("ERROR")
    (secrets / "RAG_ENVIRONMENT").write_text("development")
    env_file = tmp_path / "settings.env"
    env_file.write_text("RAG_PORT=1002\nRAG_LOG_LEVEL=WARNING\n")
    monkeypatch.setenv("RAG_PORT", "1003")
    settings = load_settings(env_file=env_file, secrets_dir=secrets)
    assert (settings.port, settings.log_level, settings.environment) == (1003, "WARNING", "development")


def test_dotenv_in_the_working_directory_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    (tmp_path / ".env").write_text("RAG_PORT=1234\n")
    monkeypatch.chdir(tmp_path)
    assert load_settings().port == 8000


def test_developer_variables_are_removed_for_tests() -> None:
    assert not [name for name in os.environ if name.upper().startswith("RAG_")]


def test_unknown_key_in_env_file_is_rejected(tmp_path: Path) -> None:
    env_file = tmp_path / "settings.env"
    env_file.write_text("RAG_PROT=80\n")
    with pytest.raises(ConfigurationError, match=r"rag_prot|prot"):
        load_settings(env_file=env_file)


def test_named_file_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigurationError, match="does not exist"):
        load_settings(env_file=tmp_path / "missing.env")


def test_settings_cannot_be_changed_after_loading() -> None:
    settings: Settings = load_settings()
    with pytest.raises(ValueError, match="frozen"):
        settings.port = 1  # type: ignore[misc]


@pytest.mark.parametrize(
    "name", ["RAG_PORT", "RAG_LOG_LEVEL", "RAG_ENVIRONMENT", "RAG_LIMITS", "RAG_LIMITS__MAX_REQUEST_BYTES"]
)
def test_secret_pasted_into_the_wrong_setting_is_not_repeated(
    monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    monkeypatch.setenv(name, TOKEN)
    with pytest.raises(ConfigurationError) as raised:
        load_settings()
    assert TOKEN not in str(raised.value)


def test_production_refuses_unencrypted_storage() -> None:
    with pytest.raises(ValidationError, match="https"):
        Settings(s3_endpoint="http://objectstore:8333")
    assert Settings(s3_endpoint="https://objectstore:8333").s3_endpoint
    assert Settings(environment="development", s3_endpoint="http://localhost:8333").s3_endpoint


def test_a_hand_typed_api_token_that_is_obviously_guessable_is_refused() -> None:
    """The token is an unsalted SHA-256 in memory (apps/principals.py): fine for 256 random bits, which the
    tools generate, and meaningless for `aaaa...`. Only obvious mistakes are caught."""
    import secrets

    from rag_engine.apps.config import token_weakness

    for bad in ("a" * 40, "abcd" * 10, "0123456789" * 4, "password" * 5):
        assert token_weakness(bad), bad
    for good in (secrets.token_urlsafe(32), secrets.token_hex(16), secrets.token_hex(32)):
        assert token_weakness(good) == "", good
    with pytest.raises(Exception, match="too guessable"):
        Settings(api_token=SecretStr("a" * 40))
