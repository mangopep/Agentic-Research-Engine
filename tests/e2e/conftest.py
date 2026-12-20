"""Real-browser acceptance tests. They drive the running application with its real services and models.

    make demo                      # the whole application, with real papers, on this machine
    make test-e2e                  # these tests, against it

No mock answers are used for acceptance. Where a test needs a controlled stream (hostile text arriving over
SSE, a long-conversation fixture), it says so and is a security or performance test, not product evidence.
Set E2E_URL and E2E_TOKEN to point at another installation; E2E_BROWSERS picks engines
(default chromium; chromium,firefox,webkit for all three).
"""

import importlib.util
import os
from collections.abc import Iterator
from typing import Any, cast

import pytest

if importlib.util.find_spec("playwright") is None:
    # The e2e group is not installed (CI's default install): these tests are not collected at all.
    collect_ignore_glob = ["test_*.py"]
else:
    from playwright.sync_api import Browser, BrowserContext, Page, Playwright, sync_playwright

    from e2e.support import URL, sign_in

    def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
        for item in items:
            if "tests/e2e" in str(item.fspath).replace("\\", "/"):
                item.add_marker(pytest.mark.e2e)

    @pytest.fixture(scope="session")
    def pw() -> Iterator[Playwright]:
        with sync_playwright() as p:
            yield p

    @pytest.fixture(scope="session", params=os.environ.get("E2E_BROWSERS", "chromium").split(","))
    def browser(pw: Playwright, request: pytest.FixtureRequest) -> Iterator[Browser]:
        b = getattr(pw, request.param).launch()
        yield b
        b.close()

    @pytest.fixture(scope="session")
    def reachable() -> None:
        import urllib.request

        try:
            urllib.request.urlopen(f"{URL}/health/live", timeout=5)  # noqa: S310
        except OSError:
            pytest.skip(f"the application is not running at {URL} (make demo)")

    @pytest.fixture
    def context(browser: Browser, reachable: None) -> Iterator[BrowserContext]:
        c = browser.new_context(viewport={"width": 1280, "height": 800})
        yield c
        c.close()

    @pytest.fixture
    def page(context: BrowserContext) -> Iterator[Page]:
        p = context.new_page()
        errors: list[str] = []
        p.on("pageerror", lambda e: errors.append(str(e)))
        p.on(
            "console", lambda m: errors.append(m.text) if m.type == "error" and "401" not in m.text else None
        )
        cast(Any, p).allowed = []  # messages a test provokes on purpose
        yield p
        # WebKit reports, against the page's policy, the stylesheet Playwright adds in order to take a screenshot.
        # The page itself logs nothing of the kind (checked: load, sign-in, a wrong token, a question and its
        # answer), so this is excused only for a test that took one.
        taken = getattr(p, "screenshotted", False)
        excused = [*cast(Any, p).allowed, *(["Refused to apply a stylesheet"] if taken else [])]
        unexpected = [e for e in errors if not any(a in e for a in excused)]
        assert unexpected == [], f"the page logged errors: {unexpected}"

    @pytest.fixture
    def signed_in(page: Page) -> Page:
        sign_in(page)
        return page
