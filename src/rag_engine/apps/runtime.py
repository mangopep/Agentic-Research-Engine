"""What the API and worker processes share: arguments, settings, logging and wiring."""

import argparse
import logging
import sys
from importlib.metadata import version
from pathlib import Path
from typing import Protocol

from rag_engine.adapters.postgres import Database
from rag_engine.apps.config import ConfigurationError, Settings, load_settings
from rag_engine.apps.logs import configure_logging

log = logging.getLogger("rag_engine.runtime")

VERSION = version("agentic-research-engine")


class Dependency(Protocol):
    """Something a process needs before it can do useful work."""

    name: str

    async def open(self) -> None: ...

    async def check(self) -> None: ...

    async def close(self) -> None: ...


def database_from(settings: Settings) -> Database:
    password = settings.database_password
    return Database(
        host=settings.database_host,
        port=settings.database_port,
        database=settings.database_name,
        user=settings.database_user,
        password=password.get_secret_value() if password else None,
        timeout=settings.limits.connect_timeout_seconds,
    )


def argument_parser(description: str) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--env-file", type=Path, help="read settings from this env file")
    parser.add_argument("--secrets-dir", type=Path, help="read secrets from files in this directory")
    parser.add_argument(
        "--correlation-id", help="the caller's identifier (letters, digits . _ -), shared by logs and spans"
    )
    return parser


def start(arguments: argparse.Namespace) -> Settings:
    """Load settings and configure logging, or exit with status 2 naming the problem."""
    try:
        settings = load_settings(arguments.env_file, arguments.secrets_dir)
    except ConfigurationError as error:
        sys.stderr.write(f"configuration error: {error.detail}\n")
        raise SystemExit(2) from None
    configure_logging(settings.log_level, settings.secret_values())
    return settings
