"""Shared by the browser tests: where the application is, who may use it, and where screenshots go."""

import os
from pathlib import Path

import pytest
from playwright.sync_api import Page

ROOT = Path(__file__).resolve().parents[2]
SHOTS = Path(os.environ.get("RAG_E2E_SHOTS", ROOT.parent / "test-logs" / "e2e-screenshots"))
URL = os.environ.get("RAG_E2E_URL", "http://127.0.0.1:8000")
THEMES = ["aurora", "pearl", "obsidian", "midnight", "rosequartz", "emerald", "paper", "cosmic"]
WIDTHS = [320, 375, 390, 430, 768, 1024, 1440, 1920, 2560]


def token() -> str:
    if os.environ.get("RAG_E2E_TOKEN"):
        return os.environ["RAG_E2E_TOKEN"]
    for candidate in (ROOT / ".secrets" / "rag_api_token", ROOT.parent / "acc-secrets" / "rag_api_token"):
        if candidate.exists():
            return candidate.read_text().strip()
    pytest.skip("no access token: set RAG_E2E_TOKEN")


def sign_in(page: Page) -> None:
    page.goto(f"{URL}/ui/")
    page.fill("#token", token())
    page.click("button[type=submit]")
    page.wait_for_selector(".composer")


def shot(page: Page, name: str) -> Path:
    SHOTS.mkdir(parents=True, exist_ok=True)
    path = SHOTS / f"{name}.png"
    page.screenshot(path=str(path), full_page=False)
    return path
