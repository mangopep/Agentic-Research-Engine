"""Shared by the browser tests: where the application is, who may use it, and where screenshots go."""

import os
from pathlib import Path
from typing import Any, cast

import pytest
from playwright.sync_api import Page

ROOT = Path(__file__).resolve().parents[2]
SHOTS = Path(os.environ.get("E2E_SHOTS", ROOT.parent / "test-logs" / "e2e-screenshots"))
URL = os.environ.get("E2E_URL", "http://127.0.0.1:8000")
THEMES = ["aurora", "pearl", "obsidian", "midnight", "rosequartz", "emerald", "paper", "cosmic"]
WIDTHS = [320, 375, 390, 430, 768, 1024, 1440, 1920, 2560]


def token() -> str:
    if os.environ.get("E2E_TOKEN"):
        return os.environ["E2E_TOKEN"]
    for candidate in (ROOT / ".secrets" / "rag_api_token", ROOT.parent / "acc-secrets" / "rag_api_token"):
        if candidate.exists():
            return candidate.read_text().strip()
    pytest.skip("no access token: set E2E_TOKEN")


def sign_in(page: Page) -> None:
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer")


def shot(page: Page, name: str) -> Path:
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{name}.png"
    page.screenshot(path=str(path), full_page=False)
    cast(Any, page).screenshotted = True  # WebKit reports the style Playwright adds to take it (see conftest)
    return path


def forget_uploaded(title: str, collection_id: str, headers: dict[str, str]) -> None:
    """Remove the document a test uploaded, through the application's own soft delete, so that a test does not
    leave its fixture in the corpus a person will test by hand. Best effort: it needs the local database, and an
    installation the tests can only reach over HTTP is left as it is."""
    import asyncio
    import sys
    from concurrent.futures import ThreadPoolExecutor
    from uuid import UUID

    import httpx

    try:
        listed = httpx.get(
            f"{URL}/v1/collections/{collection_id}/documents?limit=200", headers=headers, timeout=30
        )
        ids = [d["id"] for d in listed.json()["documents"] if d["title"] == title]

        async def delete() -> None:
            import demo  # scripts/demo.py: where the local database's address and password are
            from rag_engine.adapters.postgres import DocumentStore

            database = await demo.database()
            try:
                for each in ids:
                    await DocumentStore(database).delete(UUID(each))
            finally:
                await database.close()

        # The browser tests run inside an event loop (Playwright's synchronous API), where asyncio.run refuses to
        # start; a thread of its own has none. Called here directly, its failure was swallowed and nothing was
        # ever deleted.
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(asyncio.run, delete()).result(timeout=60)
    except Exception as error:  # cleanup must never turn a result into an error, but it must say so
        print(f"could not remove {title!r} after the test: {type(error).__name__}: {error}", file=sys.stderr)
